"""
tests/test_exporters_and_cli.py
==============================================================================
Suite exhaustiva de pruebas para:
1. JSONLDExporter (compatibilidad Omeka S v4+, OAI-PMH, propiedades privadas, stdout).
2. CSVExporter (UTF-8 sin BOM, separador ';', cabeceras canónicas, stdout).
3. cli.py (contrato Unix stdout/stderr, códigos de salida 0/1/2, límites y flags).
==============================================================================
"""

import errno
import gzip
import io
import json
import os
import subprocess
import sys
import tracemalloc
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

import core.drivers as drivers
from cli import app
from core.exceptions import NetworkError
from core.manifest import clear_provider_manifest_cache
from exporters.csv_exporter import CSVExporter
from exporters.jsonl_exporter import (
    JSONLExporter,
    load_resume_records,
    verify_jsonl_batch,
)
from exporters.jsonld_exporter import JSONLDExporter
from providers import get_provider_by_name
from providers.base import ProviderBase
from schemas.models import AccessType, Course

runner = CliRunner()


def _create_sample_courses() -> list[Course]:
    return [
        Course(
            name="Programación en Python Avanzado",
            url="https://ejemplo.com/cursos/python-avanzado",
            provider="Universidad Virtual",
            authors=["Dra. Elena Gómez", "Ing. Carlos Ruiz"],
            description="Curso intensivo con diseño de arquitecturas escalables y pruebas unitarias.",
            in_language="es",
            category="Programación y Desarrollo de Software",
            keywords=["Python", "FastAPI", "Testing"],
            access_type=AccessType.free_with_certificate,
            educational_level="Avanzado",
            time_required="PT20H",
            course_prerequisites=["Fundamentos de Python", "Bases de datos relacionales"],
            image="https://ejemplo.com/img/python.jpg",
        ),
        Course(
            name="Cloud Computing Básico",
            url="https://ejemplo.com/cursos/cloud-intro",
            provider="Cloud Academy",
            description="Fundamentos de infraestructura en la nube sin prerrequisitos previos.",
            in_language=None,  # Para comprobar que NO genera @language: null
            access_type=AccessType.free_no_certificate,
        ),
    ]


# ==============================================================================
# 1. Pruebas de JSONLDExporter
# ==============================================================================
def test_jsonld_exporter_file(tmp_path: Path):
    courses = _create_sample_courses()
    dest = tmp_path / "output.jsonld"

    exporter = JSONLDExporter()
    exporter.export(courses, str(dest))

    assert dest.exists()
    content = dest.read_text(encoding="utf-8")
    data = json.loads(content)

    assert isinstance(data, list)
    assert len(data) == 2

    c1 = data[0]
    # Validación raíz Omeka S v4+
    assert c1["@type"] == ["o:Item", "schema:Course"]
    assert c1["o:is_public"] is False

    # Cada propiedad RDF debe incluir property_id: "auto"
    assert c1["schema:name"][0]["property_id"] == "auto"
    assert c1["schema:name"][0]["@value"] == "Programación en Python Avanzado"
    assert c1["schema:name"][0]["@language"] == "es"

    # URIs
    assert c1["schema:url"][0]["type"] == "uri"
    assert c1["schema:url"][0]["@id"] == "https://ejemplo.com/cursos/python-avanzado"
    assert c1["schema:image"][0]["type"] == "uri"
    assert c1["schema:image"][0]["@id"] == "https://ejemplo.com/img/python.jpg"

    # Propiedades privadas de Omeka S
    assert c1["schema:identifier"][0]["is_public"] is False
    assert c1["schema:identifier"][0]["@value"].startswith("urn:cursodex:sha256:")
    assert c1["schema:dateModified"][0]["is_public"] is False

    # Espejo Dublin Core
    assert c1["dcterms:title"][0]["@value"] == "Programación en Python Avanzado"
    assert c1["dcterms:identifier"][0]["@value"] == "https://ejemplo.com/cursos/python-avanzado"
    assert c1["dcterms:publisher"][0]["@value"] == "Universidad Virtual"
    assert len(c1["dcterms:creator"]) == 2

    # Metadatos privados para n8n
    meta = c1["_cursodex_meta"]
    assert meta["canonical_url"] == "https://ejemplo.com/cursos/python-avanzado"
    assert meta["access_type"] == "free_with_certificate"
    assert meta["needs_review"] is False

    # Curso 2 sin idioma: NO debe existir "@language": null en ningún punto
    c2 = data[1]
    raw_c2 = json.dumps(c2)
    assert '"@language": null' not in raw_c2
    assert "inLanguage" not in c2


@pytest.mark.parametrize("compressed", [False, True])
def test_jsonl_exporter_writes_lf_terminated_verified_batch(
    tmp_path: Path,
    compressed: bool,
) -> None:
    suffix = ".jsonl.gz" if compressed else ".jsonl"
    destination = tmp_path / f"courses{suffix}"

    JSONLExporter(provider="example").export(_create_sample_courses(), str(destination))

    footer = verify_jsonl_batch(destination)
    assert footer["provider"] == "example"
    assert footer["schema_version"] == "1.0.0"
    assert footer["record_count"] == 2
    content = gzip.decompress(destination.read_bytes()) if compressed else destination.read_bytes()
    assert b"\r\n" not in content
    assert all(line.endswith(b"\n") for line in content.splitlines(keepends=True))
    assert len(content.splitlines()) == 3


def test_jsonl_verifier_rejects_modified_batch(tmp_path: Path) -> None:
    destination = tmp_path / "courses.jsonl"
    JSONLExporter().export(_create_sample_courses(), str(destination))
    destination.write_bytes(destination.read_bytes().replace(b'"record_count":2', b'"record_count":3'))

    with pytest.raises(ValueError, match="record_count"):
        verify_jsonl_batch(destination)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("missing_footer", "footer"),
        ("duplicate_footer", "final record"),
        ("record_count", "record_count"),
        ("sha256", "sha256"),
        ("enumeration_complete", "incomplete"),
    ],
)
def test_jsonl_verifier_rejects_invalid_footer(
    tmp_path: Path,
    mutation: str,
    message: str,
) -> None:
    destination = tmp_path / "batch.jsonl"
    JSONLExporter().export(_create_sample_courses(), str(destination))
    lines = destination.read_bytes().splitlines(keepends=True)
    if mutation == "missing_footer":
        lines = lines[:-1]
    elif mutation == "duplicate_footer":
        lines.append(lines[-1])
    else:
        footer = json.loads(lines[-1])
        if mutation == "record_count":
            footer["record_count"] += 1
        elif mutation == "sha256":
            footer["sha256"] = "0" * 64
        else:
            footer["enumeration_complete"] = False
        lines[-1] = (json.dumps(footer, separators=(",", ":")) + "\n").encode()
    destination.write_bytes(b"".join(lines))

    with pytest.raises(ValueError, match=message):
        verify_jsonl_batch(destination)


def test_jsonl_verifier_rejects_truncated_gzip(tmp_path: Path) -> None:
    destination = tmp_path / "batch.jsonl.gz"
    JSONLExporter().export(_create_sample_courses(), str(destination))
    destination.write_bytes(destination.read_bytes()[:-4])

    with pytest.raises(ValueError):
        verify_jsonl_batch(destination)


def test_jsonl_resume_truncates_incomplete_tail_and_publishes_once(
    tmp_path: Path,
) -> None:
    courses = _create_sample_courses()
    destination = tmp_path / "resumed.jsonl.gz"
    resume_path = tmp_path / "resumed.jsonl.gz.resume.jsonl"
    interrupted_exporter = JSONLExporter(resume_path=resume_path)

    def interrupted():
        yield courses[0]
        raise RuntimeError("simulated interruption")

    with pytest.raises(RuntimeError, match="simulated interruption"):
        interrupted_exporter.export(interrupted(), str(destination))
    with resume_path.open("ab") as staging:
        staging.write(b'{"truncated":')

    assert load_resume_records(resume_path) == {courses[0].canonical_url}
    JSONLExporter(resume_path=resume_path).export(courses, str(destination))

    footer = verify_jsonl_batch(destination)
    assert footer["record_count"] == 2
    assert not resume_path.exists()
    assert len(gzip.decompress(destination.read_bytes()).splitlines()) == 3


def _synthetic_courses(count: int):
    template = _create_sample_courses()[0]
    for index in range(count):
        url = f"https://example.org/courses/{index}"
        yield template.model_copy(
            update={
                "name": f"Synthetic course {index}",
                "url": url,
                "canonical_url": url,
                "content_hash": f"{index:064x}",
            }
        )


def test_jsonl_exporter_streams_fifty_thousand_courses_with_bounded_memory(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "large.jsonl.gz"
    tracemalloc.start()
    JSONLExporter(provider="stress").export(_synthetic_courses(50_000), str(destination))
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert peak_bytes < 40 * 1024 * 1024
    assert verify_jsonl_batch(destination)["record_count"] == 50_000


def test_jsonld_exporter_stdout(monkeypatch):
    courses = _create_sample_courses()
    fake_stdout = io.StringIO()
    monkeypatch.setattr("sys.stdout", fake_stdout)

    exporter = JSONLDExporter()
    exporter.export(courses, "-")

    output = fake_stdout.getvalue()
    data = json.loads(output)
    assert len(data) == 2


def test_jsonld_exporter_empty_stdout(monkeypatch):
    fake_stdout = io.StringIO()
    monkeypatch.setattr("sys.stdout", fake_stdout)

    exporter = JSONLDExporter()
    exporter.export([], "-")

    output = fake_stdout.getvalue()
    assert output == "[]\n"


@pytest.mark.parametrize(
    ("exporter_type", "visible_record"),
    [
        (JSONLDExporter, "Programación en Python Avanzado"),
        (CSVExporter, "Programación en Python Avanzado"),
    ],
)
def test_tabular_and_jsonld_stdout_are_written_before_input_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
    exporter_type: type[JSONLDExporter] | type[CSVExporter],
    visible_record: str,
) -> None:
    stdout = io.StringIO()
    monkeypatch.setattr("sys.stdout", stdout)
    courses = _create_sample_courses()

    def source():
        yield courses[0]
        assert visible_record in stdout.getvalue()
        yield courses[1]

    exporter_type().export(source(), "-")


@pytest.mark.parametrize(
    ("exporter_type", "suffix"),
    [
        (CSVExporter, ".csv"),
        (JSONLDExporter, ".jsonld"),
        (JSONLExporter, ".jsonl"),
    ],
)
def test_export_write_failure_preserves_existing_destination_and_cleans_part(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exporter_type: type[CSVExporter] | type[JSONLDExporter] | type[JSONLExporter],
    suffix: str,
) -> None:
    destination = tmp_path / f"existing{suffix}"
    destination.write_bytes(b"previous output")
    original_open = Path.open

    class FailingWriter:
        def __init__(self, stream: Any) -> None:
            self.stream = stream

        def __enter__(self) -> "FailingWriter":
            return self

        def __exit__(self, *_: object) -> None:
            self.stream.close()

        def write(self, _: object) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        def __getattr__(self, name: str) -> Any:
            return getattr(self.stream, name)

    def fail_part_open(
        path: Path,
        mode: str = "r",
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        stream = original_open(path, mode, *args, **kwargs)
        if path.name.endswith(".part") and mode.startswith("w"):
            return FailingWriter(stream)
        return stream

    monkeypatch.setattr(Path, "open", fail_part_open)

    with pytest.raises(OSError, match="No space left"):
        exporter_type().export(_create_sample_courses(), str(destination))

    assert destination.read_bytes() == b"previous output"
    assert not Path(f"{destination}.part").exists()


# ==============================================================================
# 2. Pruebas de CSVExporter
# ==============================================================================
def test_csv_exporter_file(tmp_path: Path):
    courses = _create_sample_courses()
    dest = tmp_path / "output.csv"

    exporter = CSVExporter()
    exporter.export(courses, str(dest))

    assert dest.exists()
    raw_bytes = dest.read_bytes()
    # Confirmar ausencia de BOM UTF-8 (\ufeff)
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    content = dest.read_text(encoding="utf-8")
    lines = [ln for ln in content.split("\n") if ln.strip()]

    # Cabeceras
    header = lines[0]
    assert "dcterms:title" in header
    assert "dcterms:identifier" in header
    assert "dcterms:creator" in header
    assert "schema:author" in header
    assert "schema:image" in header
    assert "canonical_url" in header
    assert "content_hash" in header

    # Fila 1: lista separada por ';' sin espacios
    row1 = lines[1]
    assert "Dra. Elena Gómez;Ing. Carlos Ruiz" in row1
    assert "Python;FastAPI;Testing" in row1
    assert "https://ejemplo.com/cursos/python-avanzado" in row1


def test_csv_exporter_stdout(monkeypatch):
    courses = _create_sample_courses()
    fake_stdout = io.StringIO()
    monkeypatch.setattr("sys.stdout", fake_stdout)

    exporter = CSVExporter()
    exporter.export(courses, "-")

    output = fake_stdout.getvalue()
    assert "dcterms:title" in output
    assert "Programación en Python Avanzado" in output


# ==============================================================================
# 3. Pruebas de cli.py (Contrato Unix y Códigos de Salida)
# ==============================================================================
class MockSampleProvider(ProviderBase):
    provider_name = "MockSample"
    default_url = "https://mock.example.com/catalog"

    @classmethod
    def can_handle(cls, url: str) -> bool:
        return "mock.example.com" in url

    def scrape(
        self,
        url: str,
        render: bool = False,
        limit: int = 0,
        enable_modules: bool = False,
    ) -> Iterator[Course]:
        courses = _create_sample_courses()
        yield from courses


class MockEmptyProvider(ProviderBase):
    provider_name = "MockEmpty"
    default_url = "https://empty.example.com/catalog"

    @classmethod
    def can_handle(cls, url: str) -> bool:
        return "empty.example.com" in url

    def scrape(
        self,
        url: str,
        render: bool = False,
        limit: int = 0,
        enable_modules: bool = False,
    ) -> Iterator[Course]:
        return
        yield  # generator vacío


def test_cli_output_stdout_jsonld_clean():
    """--output - sin --format debe inferir jsonld y dejar stdout 100% puro."""
    result = runner.invoke(
        app,
        ["run", "--provider", "MockSample", "--output", "-"],
    )
    assert result.exit_code == 0

    # stdout debe parsearse como JSON sin ninguna contaminación de texto
    parsed = json.loads(result.stdout)
    assert isinstance(parsed, list)
    assert len(parsed) == 2
    assert parsed[0]["schema:name"][0]["@value"] == "Programación en Python Avanzado"

    # stderr debe contener el resumen de ejecución
    assert "run_summary" in result.stderr
    assert '"exit_code": 0' in result.stderr


def test_cli_streams_jsonl_to_file_with_verified_footer(tmp_path: Path) -> None:
    destination = tmp_path / "sample.jsonl"
    result = runner.invoke(
        app,
        [
            "run",
            "--provider",
            "MockSample",
            "--format",
            "jsonl",
            "--output",
            str(destination),
        ],
    )

    assert result.exit_code == 0, result.stderr
    footer = verify_jsonl_batch(destination)
    assert footer["record_count"] == 2
    assert footer["provider"] == "MockSample"
    assert not Path(f"{destination}.part").exists()


def _catalog_manifest(path: Path, seed_url: str, *, max_pages: int = 10) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "providers": [
                    {
                        "id": "test_catalog",
                        "name": "Test Catalog",
                        "base_url": seed_url,
                        "allowed_hosts": ["catalog.example.test"],
                        "default_language": "en",
                        "recommended_limit": 0,
                        "requires_browser": False,
                        "datacenter_waf_sensitive": False,
                        "strategies": [
                            {
                                "driver": "html_catalog",
                                "params": {
                                    "seed_urls": [seed_url],
                                    "url_include": [r"/courses/"],
                                    "max_pages": max_pages,
                                },
                            }
                        ],
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    clear_provider_manifest_cache()


def _catalog_course_html(url: str, title: str) -> str:
    course = {
        "@context": "https://schema.org",
        "@type": "Course",
        "name": title,
        "description": (
            "A complete course with structured lessons, practical activities, "
            "and a curriculum for independent learners."
        ),
        "url": url,
        "inLanguage": "en",
    }
    return (
        '<script type="application/ld+json">'
        + json.dumps(course)
        + "</script>"
    )


class _MemoryCatalogCrawler:
    pages: dict[str, str] = {}
    fail_seed = False
    fail_urls: set[str] = set()

    def __init__(self, **kwargs: Any) -> None:
        del kwargs

    def __enter__(self) -> "_MemoryCatalogCrawler":
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def _validate_safe_url(self, url: str, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        assert url.startswith("https://catalog.example.test/")

    def get(self, url: str, **kwargs: Any) -> str:
        del kwargs
        if self.fail_seed and url.endswith("/catalog"):
            raise NetworkError("simulated catalog failure")
        if url in self.fail_urls:
            raise NetworkError("simulated course failure")
        return self.pages[url]


def _run_declarative_catalog_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    limit: int | None,
    fail_seed: bool = False,
    course_count: int = 7,
    max_pages: int = 10,
    failed_course_indices: set[int] | None = None,
) -> tuple[Any, Path]:
    seed_url = "https://catalog.example.test/catalog"
    failed_indices = failed_course_indices or set()
    course_urls = {
        index: f"https://catalog.example.test/courses/{index}"
        for index in range(1, course_count + 1)
    }
    _MemoryCatalogCrawler.pages = {
        seed_url: "".join(
            f'<a href="/courses/{index}">Course {index}</a>'
            for index in range(1, course_count + 1)
        ),
        **{
            url: _catalog_course_html(url, f"Catalog Course {index}")
            for index, url in course_urls.items()
            if index not in failed_indices
        },
    }
    _MemoryCatalogCrawler.fail_seed = fail_seed
    _MemoryCatalogCrawler.fail_urls = {
        url for index, url in course_urls.items() if index in failed_indices
    }
    monkeypatch.setattr(drivers, "Crawler", _MemoryCatalogCrawler)

    manifest_path = tmp_path / "providers.yml"
    _catalog_manifest(manifest_path, seed_url, max_pages=max_pages)
    destination = tmp_path / "catalog.jsonl"
    args = [
        "run",
        "--provider",
        "test_catalog",
        "--providers-file",
        str(manifest_path),
        "--output",
        str(destination),
        "--format",
        "jsonl",
    ]
    if limit is not None:
        args.extend(["--limit", str(limit)])
    result = runner.invoke(app, args)
    return result, destination


def test_cli_publishes_intentionally_limited_jsonl_with_incomplete_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, destination = _run_declarative_catalog_cli(
        tmp_path,
        monkeypatch,
        limit=5,
    )

    assert result.exit_code == 0, result.stderr
    assert destination.exists()
    lines = destination.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert len(records) == 6
    footer = records[-1]
    assert footer["_cursodex_batch_eof"] is True
    assert footer["record_count"] == 5
    assert footer["enumeration_complete"] is False
    assert footer["full_catalog"] is False
    assert verify_jsonl_batch(destination, allow_incomplete=True) == footer


@pytest.mark.parametrize(
    ("limit", "course_count"),
    [(25, 40), (100, 120)],
)
def test_cli_html_catalog_max_pages_only_caps_navigation_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
    course_count: int,
) -> None:
    result, destination = _run_declarative_catalog_cli(
        tmp_path,
        monkeypatch,
        limit=limit,
        course_count=course_count,
        max_pages=20,
    )

    assert result.exit_code == 0, result.stderr
    footer = verify_jsonl_batch(destination, allow_incomplete=True)
    assert footer["record_count"] == limit
    assert footer["enumeration_complete"] is False
    assert footer["full_catalog"] is False


def test_cli_publishes_nonempty_incomplete_limited_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, destination = _run_declarative_catalog_cli(
        tmp_path,
        monkeypatch,
        limit=100,
        course_count=19,
        failed_course_indices={19},
    )

    assert result.exit_code == 0, result.stderr
    footer = verify_jsonl_batch(destination, allow_incomplete=True)
    assert footer["record_count"] == 18
    assert footer["enumeration_complete"] is False
    assert footer["full_catalog"] is False


def test_cli_does_not_publish_empty_limited_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, destination = _run_declarative_catalog_cli(
        tmp_path,
        monkeypatch,
        limit=100,
        course_count=0,
    )

    assert result.exit_code == 2
    assert not destination.exists()
    assert not Path(f"{destination}.part").exists()


@pytest.mark.parametrize(
    ("limit", "full_catalog"),
    [(None, True), (9, False)],
)
def test_cli_publishes_complete_html_catalog_before_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: int | None,
    full_catalog: bool,
) -> None:
    result, destination = _run_declarative_catalog_cli(
        tmp_path,
        monkeypatch,
        limit=limit,
    )

    assert result.exit_code == 0, result.stderr
    footer = verify_jsonl_batch(destination)
    assert footer["record_count"] == 7
    assert footer["enumeration_complete"] is True
    assert footer["full_catalog"] is full_catalog


def test_cli_does_not_publish_failed_unlimited_catalog_as_complete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, destination = _run_declarative_catalog_cli(
        tmp_path,
        monkeypatch,
        limit=None,
        fail_seed=True,
    )

    assert result.exit_code == 1
    assert not destination.exists()
    assert not Path(f"{destination}.part").exists()


def test_cli_does_not_publish_nonempty_incomplete_unlimited_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, destination = _run_declarative_catalog_cli(
        tmp_path,
        monkeypatch,
        limit=None,
        course_count=19,
        failed_course_indices={19},
    )

    assert result.exit_code == 1
    assert not destination.exists()
    assert not Path(f"{destination}.part").exists()


def test_cli_exit_code_2_when_zero_courses():
    """Código 2 cuando no hay cursos extraídos, con [] en stdout si --output -."""
    result = runner.invoke(
        app,
        ["run", "--provider", "MockEmpty", "--output", "-"],
    )
    assert result.exit_code == 2
    assert result.stdout == "[]\n"
    assert "run_summary" in result.stderr
    assert '"exit_code": 2' in result.stderr


def test_cli_exit_code_1_unknown_url_without_bfs():
    """Código 1 cuando la URL no tiene proveedor y --enable-bfs es False."""
    result = runner.invoke(
        app,
        ["run", "--url", "https://unsupported-domain.com/courses"],
    )
    assert result.exit_code == 1
    assert "crawler genérico BFS está desactivado por defecto" in result.stderr
    assert "run_summary" in result.stderr
    assert '"exit_code": 1' in result.stderr


def test_cli_limit_parameter():
    """El parámetro --limit debe recortar con precisión los resultados."""
    result = runner.invoke(
        app,
        ["run", "--provider", "MockSample", "--limit", "1", "--output", "-"],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.stdout)
    assert len(parsed) == 1


def test_cli_forwards_provider_options_and_normalizes_provider_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_options: dict[str, object] = {}

    def scrape(
        _self: MockSampleProvider,
        url: str,
        render: bool = False,
        limit: int = 0,
        enable_modules: bool = False,
    ) -> Iterator[Course]:
        captured_options.update(
            url=url,
            render=render,
            limit=limit,
            enable_modules=enable_modules,
        )
        yield from _create_sample_courses()

    monkeypatch.setattr(MockSampleProvider, "scrape", scrape)

    result = runner.invoke(
        app,
        [
            "run",
            "--provider",
            "MOCK_SAMPLE",
            "--limit",
            "1",
            "--enable-modules",
            "--output",
            "-",
        ],
    )

    assert result.exit_code == 0
    assert captured_options == {
        "url": MockSampleProvider.default_url,
        "render": False,
        "limit": 1,
        "enable_modules": True,
    }


def test_provider_name_lookup_ignores_case_spaces_and_separators() -> None:
    aprende = get_provider_by_name(" APRENDE ")
    netacad = get_provider_by_name("net_acad")

    assert aprende is not None
    assert aprende.provider_name == "Aprende"
    assert netacad is not None
    assert netacad.provider_name == "Cisco Networking Academy"
    assert get_provider_by_name("NETACAD") is not None
    result = runner.invoke(app, ["providers", "--format", "json"])
    providers = json.loads(result.stdout)
    netacad_record = next(record for record in providers if record["id"] == "netacad")
    assert netacad_record["name"] == "Cisco Networking Academy"


def test_cli_no_args_exits_code_1():
    """Sin URL ni Provider debe salir con código 1."""
    result = runner.invoke(app, ["run"])
    assert result.exit_code == 1
    assert "Debe especificar al menos una URL" in result.stderr


# ==============================================================================
# 4. Pruebas de Omisión de Pendiente_Categoria y Escapado en CSV
# ==============================================================================
def test_omission_of_pendiente_categoria_in_public_rdf_and_csv():
    c_unmapped = Course(
        name="Curso Esotérico Sin Categoría Mapeable",
        url="https://ejemplo.com/cursos/esoterico",
        description="Contenido que no coincide con ninguna regla del vocabulario controlado.",
        in_language="es",
    )
    assert c_unmapped.category == "Pendiente_Categoria"

    # 1. En JSON-LD
    exporter_ld = JSONLDExporter()
    buffer_ld = io.StringIO()
    import sys
    old_stdout = sys.stdout
    sys.stdout = buffer_ld
    try:
        exporter_ld.export([c_unmapped], "-")
    finally:
        sys.stdout = old_stdout

    data_ld = json.loads(buffer_ld.getvalue())[0]
    assert "schema:about" not in data_ld
    assert "dcterms:subject" not in data_ld
    # Pero sí debe conservarse en los metadatos privados para n8n
    assert data_ld["_cursodex_meta"]["category"] == "Pendiente_Categoria"

    # 2. En CSV
    exporter_csv = CSVExporter()
    buffer_csv = io.StringIO()
    sys.stdout = buffer_csv
    try:
        exporter_csv.export([c_unmapped], "-")
    finally:
        sys.stdout = old_stdout

    import csv
    reader = csv.DictReader(io.StringIO(buffer_csv.getvalue()))
    row = next(reader)
    assert row["schema:about"] == ""
    assert row["dcterms:subject"] == ""


def test_csv_semicolon_escaping_in_lists():
    c = Course(
        name="Curso con punto y coma en keywords",
        url="https://ejemplo.com/cursos/keywords-semicolon",
        description="Descripción adecuada para comprobar la sustitución de punto y coma.",
        in_language="es",
        keywords=["SQL; Bases de Datos", "Python"],
        authors=["Doe; Jane", "Smith, John"],
    )
    exporter_csv = CSVExporter()
    buffer_csv = io.StringIO()
    import sys
    old_stdout = sys.stdout
    sys.stdout = buffer_csv
    try:
        exporter_csv.export([c], "-")
    finally:
        sys.stdout = old_stdout

    import csv
    reader = csv.DictReader(io.StringIO(buffer_csv.getvalue()))
    row = next(reader)
    # Los puntos y comas internos deben haber sido convertidos a comas
    assert row["schema:keywords"] == "SQL, Bases de Datos;Python"
    assert row["schema:author"] == "Doe, Jane;Smith, John"


# ==============================================================================
# 5. Pruebas Reales de Subproceso en Sistema Operativo (Contrato Unix)
# ==============================================================================
def test_cli_subprocess_invalid_limit():
    res = subprocess.run(
        [sys.executable, "cli.py", "--limit", "invalido", "--output", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 1
    assert res.stdout == ""
    assert "exit_code" in res.stderr
    assert "\x1b[" not in res.stderr  # Cero secuencias ANSI de Rich


def test_cli_subprocess_unknown_flag():
    res = subprocess.run(
        [sys.executable, "cli.py", "--flag-inexistente"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 1
    assert res.stdout == ""
    assert "exit_code" in res.stderr


def test_cli_subprocess_no_args():
    res = subprocess.run(
        [sys.executable, "cli.py"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 1
    assert res.stdout == ""  # Exactamente 0 bytes en stdout
    assert "Debe especificar al menos una URL" in res.stderr
    assert "exit_code" in res.stderr


def test_cli_subprocess_help():
    res = subprocess.run(
        [sys.executable, "cli.py", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 0
    assert "cdexer" in res.stdout
    assert res.stderr == ""


@pytest.mark.parametrize("version_flag", ["--version", "-V"])
def test_cli_subprocess_version_is_clean(version_flag: str) -> None:
    res = subprocess.run(
        [sys.executable, "cli.py", version_flag],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 0
    assert res.stdout == "cdexer 1.2.10\n"
    assert res.stderr == ""
    assert "run_summary" not in res.stderr


def test_installed_console_script_help_commands_and_no_arguments() -> None:
    executable_suffix = ".exe" if os.name == "nt" else ""
    cdexer_script = Path(sys.executable).with_name(f"cdexer{executable_suffix}")
    cursodex_script = Path(sys.executable).with_name(f"cursodex{executable_suffix}")
    assert cdexer_script.is_file()
    assert cursodex_script.is_file()

    top_level_help = subprocess.run(
        [str(cdexer_script), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    run_help = subprocess.run(
        [str(cdexer_script), "run", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    no_arguments = subprocess.run(
        [str(cdexer_script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    versions = [
        subprocess.run(
            [str(script), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        for script in (cdexer_script, cursodex_script)
    ]

    assert top_level_help.returncode == 0
    assert "cdexer" in top_level_help.stdout
    assert "extracción" in top_level_help.stdout
    assert top_level_help.stderr == ""
    for version in versions:
        assert version.returncode == 0
        assert version.stdout == "cdexer 1.2.10\n"
        assert version.stderr == ""
    assert run_help.returncode == 0
    assert "run" in run_help.stdout
    assert no_arguments.returncode == 1
    assert no_arguments.stdout == ""
    assert "run_summary" in no_arguments.stderr
