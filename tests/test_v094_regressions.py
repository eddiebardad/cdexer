from __future__ import annotations

import hashlib
import json
import socket
import ssl
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from typer.testing import CliRunner

import cli
import core.strategy as strategy_module
import providers.netacad as netacad_module
from core.exceptions import NetworkError
from core.manifest import ProviderDefinition
from core.strategy import StrategyRunner
from exporters.csv_exporter import _clean_cell
from exporters.jsonl_exporter import (
    JSONLExporter,
    verify_jsonl_batch,
)
from providers.aprende import DETAIL_CACHE_TTL_SECONDS, AprendeProvider
from providers.netacad import NetacadProvider
from providers.openlearn import OpenLearnProvider
from schemas import models
from schemas.models import AccessType, Course, canonicalize_url, get_vocab_map


def _course(
    name: str = "Curso de Python",
    url: str = "https://open.edu/openlearn/course/python",
    **overrides: Any,
) -> Course:
    values: dict[str, Any] = {
        "name": name,
        "url": url,
        "provider": "The Open University",
        "description": "A practical course description.",
        "in_language": "en",
    }
    values.update(overrides)
    return Course(**values)


def test_vocab_has_no_normalized_duplicates_or_cross_category_collisions() -> None:
    owners: dict[str, int] = {}
    for category_index, category in enumerate(get_vocab_map()["categories"]):
        local: set[str] = set()
        for synonym in category["synonyms"]:
            normalized = models.normalize_text_for_matching(synonym)
            assert normalized not in local
            assert normalized not in owners
            local.add(normalized)
            owners[normalized] = category_index


def test_vocab_index_rebuilds_when_map_object_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_map = {
        "categories": [{"canonical": "Custom Category", "synonyms": ["widget"]}],
        "non_classifying_sectors": [],
    }
    monkeypatch.setattr(models, "get_vocab_map", lambda: custom_map)
    assert models.resolve_category(title="A widget course") == "Custom Category"


def test_resolve_category_2000_calls_under_performance_budget() -> None:
    started = time.perf_counter()
    for _ in range(2_000):
        models.resolve_category(
            title="Curso de programación en Python",
            keywords=["Python", "desarrollo de software"],
        )
    assert time.perf_counter() - started < 2.5


def test_nfc_normalization_preserves_hash_and_repeated_url_slashes() -> None:
    nfd_name = unicodedata.normalize("NFD", "Programación y diseño")
    nfd_description = unicodedata.normalize("NFD", "Descripción práctica")
    nfc_course = _course(
        name="Programación y diseño",
        description="Descripción práctica",
    )
    nfd_course = _course(name=nfd_name, description=nfd_description)
    assert nfd_course.content_hash == nfc_course.content_hash
    assert canonicalize_url("https://open.edu//openlearn///course/python//") == (
        "https://open.edu/openlearn/course/python"
    )


@pytest.mark.parametrize(
    ("limit", "since", "expected"),
    [(0, None, True), (3, None, False), (0, "2025-01-01", False)],
)
def test_jsonl_footer_full_catalog_tracks_request_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
    since: str | None,
    expected: bool,
) -> None:
    provider = OpenLearnProvider()

    class FakeRunner:
        def __init__(self, *_: Any) -> None:
            pass

        def run_streaming(self, *_: Any, **__: Any):
            yield _course()

    monkeypatch.setattr(cli, "StrategyRunner", FakeRunner)
    monkeypatch.setattr(cli, "get_provider_by_name", lambda _: provider)
    destination = tmp_path / f"catalog-{limit}-{bool(since)}.jsonl"
    args = [
        "run",
        "--provider",
        "openlearn",
        "--format",
        "jsonl",
        "--output",
        str(destination),
        "--limit",
        str(limit),
    ]
    if since is not None:
        args.extend(["--since", since])
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert verify_jsonl_batch(destination)["full_catalog"] is expected


def test_jsonl_verifier_accepts_historical_footer_without_full_catalog(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "historical.jsonl"
    JSONLExporter().export([_course()], str(destination))
    lines = destination.read_text(encoding="utf-8").splitlines()
    footer = json.loads(lines[-1])
    footer.pop("full_catalog")
    destination.write_bytes(
        (
            "\n".join(
                [*lines[:-1], json.dumps(footer, separators=(",", ":"))]
            )
            + "\n"
        ).encode("utf-8")
    )
    assert "full_catalog" not in verify_jsonl_batch(destination)


def test_jsonl_full_catalog_is_false_for_waf_filtered_all_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenLearnProvider()

    class FakeRunner:
        def __init__(self, *_: Any) -> None:
            pass

        def run_streaming(self, *_: Any, **__: Any):
            yield _course()

    monkeypatch.setattr(cli, "StrategyRunner", FakeRunner)
    monkeypatch.setattr(cli, "get_provider_by_name", lambda _: provider)
    destination = tmp_path / "filtered-all.jsonl"
    result = CliRunner().invoke(
        cli.app,
        [
            "run",
            "--provider",
            "all",
            "--skip-waf-sensitive",
            "--format",
            "jsonl",
            "--output",
            str(destination),
        ],
    )
    assert result.exit_code == 0, result.output
    assert verify_jsonl_batch(destination)["full_catalog"] is False


@pytest.mark.parametrize(
    ("courses", "incomplete", "expected_exit"),
    [([], False, 2), ([_course()], True, 1)],
)
def test_cli_does_not_replace_destination_with_empty_or_incomplete_jsonl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    courses: list[Course],
    incomplete: bool,
    expected_exit: int,
) -> None:
    provider = OpenLearnProvider()

    class FakeRunner:
        def __init__(self, *_: Any) -> None:
            pass

        def run_streaming(self, *_: Any, **__: Any):
            provider.enumeration_complete = not incomplete
            yield from courses

    monkeypatch.setattr(cli, "StrategyRunner", FakeRunner)
    monkeypatch.setattr(cli, "get_provider_by_name", lambda _: provider)
    destination = tmp_path / "existing.jsonl"
    destination.write_text("original", encoding="utf-8")
    result = CliRunner().invoke(
        cli.app,
        [
            "run",
            "--provider",
            "openlearn",
            "--format",
            "jsonl",
            "--output",
            str(destination),
        ],
    )
    assert result.exit_code == expected_exit, result.output
    assert destination.read_text(encoding="utf-8") == "original"
    assert not Path(f"{destination}.part").exists()


def test_resume_exporter_does_not_reload_preloaded_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resume = tmp_path / "batch.jsonl.resume.jsonl"
    resume.write_text("", encoding="utf-8")
    exporter = JSONLExporter(resume_path=resume)
    exporter.processed_urls = set()
    exporter.resume_loaded = True
    monkeypatch.setattr(
        "exporters.jsonl_exporter.load_resume_records",
        lambda _: pytest.fail("resume file was loaded more than once"),
    )
    destination = tmp_path / "batch.jsonl"
    exporter.export([_course()], str(destination))
    assert verify_jsonl_batch(destination)["record_count"] == 1


def test_cli_resume_loads_staging_file_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenLearnProvider()
    course = _course()
    generated = tmp_path / "generated.jsonl"
    JSONLExporter().export([course], str(generated))
    resume_path = tmp_path / "resumed.jsonl.resume.jsonl"
    resume_path.write_bytes(
        (generated.read_text(encoding="utf-8").splitlines()[0] + "\n").encode(
            "utf-8"
        )
    )
    destination = tmp_path / "resumed.jsonl"
    original_loader = cli.load_resume_records
    load_count = 0

    def counted_loader(path: Path) -> set[str]:
        nonlocal load_count
        load_count += 1
        return original_loader(path)

    class FakeRunner:
        def __init__(self, *_: Any) -> None:
            pass

        def run_streaming(self, *args: Any, **kwargs: Any):
            skip_urls = kwargs["skip_urls"]
            assert course.canonical_url in skip_urls
            yield from ()

    monkeypatch.setattr(cli, "StrategyRunner", FakeRunner)
    monkeypatch.setattr(cli, "get_provider_by_name", lambda _: provider)
    monkeypatch.setattr(cli, "load_resume_records", counted_loader)
    result = CliRunner().invoke(
        cli.app,
        [
            "run",
            "--provider",
            "openlearn",
            "--format",
            "jsonl",
            "--output",
            str(destination),
            "--resume",
        ],
    )
    assert result.exit_code == 0, result.output
    assert load_count == 1
    assert verify_jsonl_batch(destination)["record_count"] == 1


def _test_provider_definition() -> ProviderDefinition:
    return ProviderDefinition.model_validate(
        {
            "id": "test_source",
            "name": "Test Source",
            "base_url": "https://catalog.example/",
            "allowed_hosts": ["catalog.example"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [
                {"driver": "primary"},
                {"driver": "fallback"},
            ],
        }
    )


def test_resume_quality_gate_counts_valid_prior_courses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _test_provider_definition()
    previous_urls = {
        f"https://catalog.example/courses/previous-{index}" for index in range(100)
    }
    valid = _course(url="https://catalog.example/courses/new")
    invalid = [
        _course(url="https://other.example/courses/bad-one"),
        _course(url="https://other.example/courses/bad-two"),
    ]
    calls: list[str] = []

    def fake_run_driver(driver: str, *args: Any, **__: Any):
        calls.append(driver)
        if driver == "primary":
            skip_urls = args[7]
            assert skip_urls is not None
            assert next(iter(previous_urls)) in skip_urls
            return iter([valid, *invalid])
        return iter([])

    monkeypatch.setattr(strategy_module, "run_driver", fake_run_driver)
    results = list(
        StrategyRunner({"test_source": provider}).run_streaming(
            "test_source",
            object(),
            provider.base_url,
            skip_urls=previous_urls,
        )
    )
    assert [course.canonical_url for course in results] == [valid.canonical_url]
    assert calls == ["primary"]
    assert isinstance(results[0].access_type, AccessType)


def test_resume_of_already_seen_catalog_does_not_run_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _test_provider_definition()
    previous_url = "https://catalog.example/courses/previous"
    calls: list[str] = []

    def fake_run_driver(driver: str, *args: Any, **__: Any):
        calls.append(driver)
        if driver == "primary":
            skip_urls = args[7]
            assert previous_url in skip_urls
        return iter([])

    monkeypatch.setattr(strategy_module, "run_driver", fake_run_driver)
    results = list(
        StrategyRunner({"test_source": provider}).run_streaming(
            "test_source",
            object(),
            provider.base_url,
            skip_urls={previous_url},
        )
    )
    assert results == []
    assert calls == ["primary"]


def test_resume_without_discovering_prior_urls_uses_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _test_provider_definition()
    fallback_course = _course(url="https://catalog.example/courses/fallback")
    invalid_course = _course(url="https://other.example/courses/invalid")
    calls: list[str] = []

    def fake_run_driver(driver: str, *_: Any, **__: Any):
        calls.append(driver)
        return iter(
            [invalid_course] if driver == "primary" else [fallback_course]
        )

    monkeypatch.setattr(strategy_module, "run_driver", fake_run_driver)
    results = list(
        StrategyRunner({"test_source": provider}).run_streaming(
            "test_source",
            object(),
            provider.base_url,
            skip_urls={"https://catalog.example/courses/old"},
        )
    )
    assert [course.canonical_url for course in results] == [
        fallback_course.canonical_url
    ]
    assert calls == ["primary", "fallback"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("=1+1", "'=1+1"),
        ("  +SUM(A1:A2)", "'+SUM(A1:A2)"),
        ("-1+2", "'-1+2"),
        ("@cmd", "'@cmd"),
        ("https://example.test/course", "https://example.test/course"),
        ("PT2H", "PT2H"),
        ("123.45", "123.45"),
    ],
)
def test_csv_cells_neutralize_formula_prefixes(value: str, expected: str) -> None:
    assert _clean_cell(value) == expected


def test_openlearn_browser_rejects_cross_host_final_redirect() -> None:
    class FakeCrawler:
        def _wait_for_courtesy_delay(self) -> None:
            pass

        @staticmethod
        def _validate_safe_url(url: str, allowed_hosts: tuple[str, ...], **_: Any) -> None:
            if (urlsplit(url).hostname or "") not in allowed_hosts:
                raise NetworkError("URL host is not allowed")

    class FakePage:
        @staticmethod
        def evaluate(*_: Any) -> dict[str, Any]:
            return {
                "status": 200,
                "headers": {"content-type": "text/html"},
                "body": "",
                "finalUrl": "https://attacker.example/course",
            }

    with pytest.raises(NetworkError, match="not allowed"):
        OpenLearnProvider._browser_fetch(FakeCrawler(), FakePage(), "https://www.open.edu/course")  # type: ignore[arg-type]


def test_crawler_caches_public_dns_validation_per_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def fake_getaddrinfo(*_: Any, **__: Any):
        nonlocal calls
        calls += 1
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("8.8.8.8", 443),
            )
        ]

    monkeypatch.setattr("core.crawler.socket.getaddrinfo", fake_getaddrinfo)
    from core.crawler import Crawler

    crawler = Crawler()
    crawler._validate_safe_url("https://courses.example/a")
    crawler._validate_safe_url("https://courses.example/b")
    assert calls == 1
    assert crawler._validated_public_hosts["courses.example"] == ("8.8.8.8",)


def test_pinned_backend_connects_to_validated_ip_and_keeps_hostname_for_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpcore
    from httpcore._backends.sync import SyncBackend

    calls: list[str] = []
    tls_hosts: list[str | None] = []
    tls_contexts: list[ssl.SSLContext] = []

    class FakeStream:
        def start_tls(
            self,
            ssl_context: object,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> FakeStream:
            del timeout
            assert isinstance(ssl_context, ssl.SSLContext)
            tls_contexts.append(ssl_context)
            tls_hosts.append(server_hostname)
            return self

        def get_extra_info(self, info: str) -> None:
            del info
            return None

    stream = FakeStream()

    def connect_tcp(
        self: SyncBackend,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> FakeStream:
        del self, port, timeout, local_address, socket_options
        calls.append(host)
        return stream

    monkeypatch.setattr(SyncBackend, "connect_tcp", connect_tcp)
    from core.crawler import _PinnedSyncBackend

    backend = _PinnedSyncBackend()
    backend.set_pins("courses.example", ["93.184.216.34"])
    connection = httpcore.HTTPConnection(
        origin=httpcore.URL("https://courses.example").origin,
        network_backend=backend,
    )
    request = httpcore.Request("GET", "https://courses.example/catalog")

    connection._connect(request)

    assert calls == ["93.184.216.34"]
    assert tls_hosts == ["courses.example"]
    assert tls_contexts[0].check_hostname is True
    assert tls_contexts[0].verify_mode == ssl.CERT_REQUIRED


def test_crawler_rejects_dns_rebinding_before_http_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = iter(
        [
            [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("93.184.216.34", 443),
                )
            ],
            [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("127.0.0.1", 443),
                )
            ],
        ]
    )
    monkeypatch.setattr(
        "core.crawler.socket.getaddrinfo",
        lambda *args, **kwargs: next(answers),
    )
    from core.crawler import Crawler

    crawler = Crawler(revalidate_dns=True)
    crawler._validate_safe_url("https://courses.example/catalog")
    transport = crawler._new_pinned_transport()

    with pytest.raises(NetworkError, match="non-public IP"):
        crawler._validate_safe_url("https://courses.example/next")

    assert transport.get_pins()["courses.example"] == ("93.184.216.34",)


def test_aprende_detail_cache_expires_and_removes_old_fingerprints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = {"id": 72, "name": "Curso pendiente"}
    fingerprint = hashlib.sha256(
        json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    expired = tmp_path / f"aprende-72-{fingerprint}.json"
    expired.write_text('{"description":"stale"}', encoding="utf-8")
    old_time = time.time() - DETAIL_CACHE_TTL_SECONDS - 10
    import os

    os.utime(expired, (old_time, old_time))
    sibling = tmp_path / "aprende-72-old-fingerprint.json"
    sibling.write_text("{}", encoding="utf-8")
    provider = AprendeProvider()
    monkeypatch.setattr(provider, "_fetch_detail", lambda *_: {"description": "fresh"})
    assert provider._cached_detail(object(), 72, record, tmp_path) == {  # type: ignore[arg-type]
        "description": "fresh"
    }
    assert json.loads(expired.read_text(encoding="utf-8")) == {"description": "fresh"}
    assert not sibling.exists()
    assert (tmp_path / f"aprende-72-{fingerprint}.json").exists()


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        ("$49", [49.0]),
        ("$49.99", [49.99]),
        ("49.99 USD", [49.99]),
        ("EUR 29,90", [29.9]),
        ("29,90 €", [29.9]),
        ("£15", [15.0]),
        ("$0", [0.0]),
        ("0.00 USD", [0.0]),
        ("0,00 €", [0.0]),
        ("free", [0.0]),
        ("gratis", [0.0]),
        ("gratuito", [0.0]),
    ],
)
def test_offer_prices_parse_currency_symbols_and_codes(
    price: str,
    expected: list[float],
) -> None:
    from core.extractor import _offer_prices

    assert _offer_prices({"price": price}) == expected


def test_netacad_marks_timeout_and_stops_repeated_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    course = _course(
        name="Cisco Course",
        url="https://www.netacad.com/courses/cisco-course",
        provider="Cisco Networking Academy",
    )
    advance_calls = 0

    class FakePage:
        url = NetacadProvider.default_url

        def __enter__(self) -> FakePage:
            return self

        def __exit__(self, *_: Any) -> None:
            pass

        @staticmethod
        def wait_for_function(*_: Any, **__: Any) -> None:
            raise PlaywrightTimeoutError("timed out")

        @staticmethod
        def content() -> str:
            return "<html></html>"

    class FakeCrawler:
        def __init__(self, **_: Any) -> None:
            pass

        def __enter__(self) -> FakeCrawler:
            return self

        def __exit__(self, *_: Any) -> None:
            pass

        @staticmethod
        def open_page(*_: Any, **__: Any) -> FakePage:
            return FakePage()

    monkeypatch.setattr(netacad_module, "Crawler", FakeCrawler)
    monkeypatch.setattr(
        NetacadProvider,
        "_courses_from_catalog",
        classmethod(lambda cls, *_: [course]),
    )

    def advance(_: NetacadProvider, __: Any) -> bool:
        nonlocal advance_calls
        advance_calls += 1
        return True

    monkeypatch.setattr(NetacadProvider, "_advance_catalog_page", advance)
    provider = NetacadProvider()
    assert list(provider.scrape(NetacadProvider.default_url)) == [course]
    assert provider.enumeration_complete is False
    assert advance_calls == 1
