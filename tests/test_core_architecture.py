from __future__ import annotations

import gzip
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

import cli
from config import config
from core.crawler import Crawler
from core.drivers import (
    SitemapJsonLdDriver,
    _netacad_playwright,
    available_drivers,
)
from core.exceptions import (
    HTTPStatusError,
    NetworkError,
    QualityGateError,
    UpstreamFormatError,
    WAFChallengeError,
)
from core.manifest import ProviderDefinition, StrategyDefinition, load_provider_manifest
from core.quality import BatchQualityGate, is_placeholder_course_title
from core.strategy import StrategyRunner
from providers import ManifestProvider, get_provider_by_name
from schemas.models import AccessType, Course

runner = CliRunner()
_PROVIDER = ProviderDefinition(
    id="example",
    name="Example Learning",
    base_url="https://courses.example/catalog",
    allowed_hosts=["courses.example"],
    default_language="en",
    recommended_limit=10,
    requires_browser=False,
    datacenter_waf_sensitive=False,
    strategies=[StrategyDefinition(driver="example_first"), StrategyDefinition(driver="example_second")],
)


def _course(
    title: str = "Example course",
    *,
    url: str = "https://courses.example/course/1",
    description: str | None = "A description with enough details for this course.",
    provider: str = "Example Learning",
    language: str | None = "en",
) -> Course:
    return Course(
        name=title,
        url=url,
        description=description,
        provider=provider,
        in_language=language,
    )


def test_provider_manifest_is_valid_and_drivers_are_registered() -> None:
    manifest = load_provider_manifest()

    assert set(manifest) == {
        "ms_learn",
        "openlearn",
        "aprende",
        "netacad",
        "cognitiveclass",
        "academiabid",
        "santander_open_academy",
        "freecodecamp_es",
        "uned_abierta",
        "upvx",
    }
    assert manifest["openlearn"].datacenter_waf_sensitive is True
    assert manifest["openlearn"].requires_browser is True
    assert manifest["netacad"].requires_browser is True
    assert all(
        definition.default_access_type is AccessType.free_with_certificate
        and definition.access_type_mode == "detect"
        for definition in (
            manifest["ms_learn"],
            manifest["openlearn"],
            manifest["aprende"],
            manifest["netacad"],
        )
    )
    assert manifest["academiabid"].enabled is False
    assert manifest["santander_open_academy"].requires_browser is False
    assert manifest["santander_open_academy"].recommended_limit == 100
    assert "sitemap_jsonld" in available_drivers()
    assert "sitemap_json_detail" in available_drivers()
    assert {
        "ms_learn_api",
        "aprende_api",
        "openlearn_sitemap",
        "openlearn_catalogue",
        "openlearn_browser",
        "netacad_playwright",
    }.issubset(available_drivers())

    with pytest.raises(ValueError):
        ProviderDefinition.model_validate(
            {
                **_PROVIDER.model_dump(),
                "base_url": "http://courses.example/catalog",
            }
        )
    with pytest.raises(ValueError):
        ProviderDefinition.model_validate(
            {
                **_PROVIDER.model_dump(),
                "access_type_mode": "infer",
            }
        )


def test_netacad_playwright_driver_passes_render_to_adapter() -> None:
    captured: dict[str, Any] = {}

    class Adapter:
        def scrape(self, url: str, **kwargs: Any) -> Iterator[Course]:
            captured["url"] = url
            captured.update(kwargs)
            yield _course(
                title="Hacker ético",
                url="https://www.netacad.com/es/courses/ethical-hacker?courseLang=es-XL",
                provider="Cisco Networking Academy",
                language="es",
            )

    manifest = load_provider_manifest()
    provider = manifest["netacad"]
    courses = list(
        _netacad_playwright(
            Adapter(),
            provider.base_url,
            provider,
            {},
            2,
            False,
        )
    )

    assert captured["render"] is True
    assert captured["limit"] == 2
    assert courses[0].name == "Hacker ético"
    assert courses[0].in_language == "es"


@pytest.mark.parametrize("output_format", ["json", "table"])
def test_cli_lists_declarative_providers(output_format: str) -> None:
    result = runner.invoke(cli.app, ["providers", "--format", output_format])

    assert result.exit_code == 0
    for field in ("ms_learn", "openlearn", "aprende", "netacad", "recommended_limit"):
        assert field in result.stdout
    if output_format == "json":
        records = json.loads(result.stdout)
        assert records[1]["strategies"] == [
            "openlearn_sitemap",
            "openlearn_catalogue",
            "openlearn_browser",
        ]
        netacad = next(record for record in records if record["id"] == "netacad")
        assert netacad["name"] == "Cisco Networking Academy"


@pytest.mark.parametrize(
    "title",
    [
        "Dummy",
        "Dummy2.0",
        "Dummy 1",
        "dddummy",
        "dummyss",
        "Capacitate Assets",
        "Aprende Assets",
        "Test",
        "Test Alex",
        "Pakini Course",
        "Testing",
        "Prueba",
        "Curso de prueba 2",
        "Sample Course",
        "Sandbox",
        "Lorem Ipsum",
        "Sin título",
        "Untitled",
        "PakiniCourse",
        "Vacante | Cajero",
        "Vacante | Desarrollador Inbursa",
        "Educación Inicial (panel)",
        "Asume panel",
        "MITOPENCOURSEWARE",
        "Videos",
        "Zjuntos",
        "Z ver para Prever",
        "Finder",
    ],
)
def test_placeholder_title_filter_matches_staging_titles(title: str) -> None:
    assert is_placeholder_course_title(title)


@pytest.mark.parametrize(
    "title",
    [
        "Unit Testing en Python",
        "Pruebas automatizadas y QA",
        "Prueba PISA",
        "Pruebas de software",
        "Test-Driven Development",
        "Gestión de Digital Assets y Multimedia",
        "Gestión de Digital Assets",
        "Prevención de la violencia",
        "Ver para Prever",
        "Podcast",
        "Guatemala",
        "Telcel: herramientas digitales",
        "ASUME: prevención de violencia",
    ],
)
def test_placeholder_title_filter_preserves_real_course_titles(title: str) -> None:
    assert not is_placeholder_course_title(title)


def test_batch_quality_gate_rejects_placeholder_as_a_safety_net() -> None:
    with pytest.raises(QualityGateError, match="placeholder or test title"):
        BatchQualityGate.validate([_course("Dummy 1")], _PROVIDER)


def test_cli_all_provider_flag_skips_waf_sensitive_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_iter_all(
        limit: int,
        enable_modules: bool,
        skip_waf_sensitive: bool,
        *args: Any,
        **kwargs: Any,
    ) -> Iterator[Course]:
        captured.update(
            limit=limit,
            enable_modules=enable_modules,
            skip_waf_sensitive=skip_waf_sensitive,
        )
        del args, kwargs
        return iter(())

    monkeypatch.setattr(cli, "_iter_all_providers", fake_iter_all)
    result = runner.invoke(
        cli.app,
        [
            "run",
            "--provider",
            "all",
            "--skip-waf-sensitive",
            "--output",
            "-",
        ],
    )

    assert result.exit_code == 2
    assert captured["skip_waf_sensitive"] is True


def test_cli_keeps_exit_two_for_clean_empty_manifest_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(StrategyRunner, "run_streaming", lambda *args, **kwargs: iter(()))
    result = runner.invoke(
        cli.app,
        ["run", "--provider", "aprende", "--output", "-"],
    )

    assert result.exit_code == 2
    assert '"exit_code": 2' in result.stderr


def test_all_provider_runner_omits_waf_sensitive_manifest_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted: list[str] = []

    def fake_run(
        self: StrategyRunner,
        provider_id: str,
        adapter: object,
        url: str,
        *,
        limit: int = 0,
        enable_modules: bool = False,
    ) -> list[Course]:
        attempted.append(provider_id)
        return []

    monkeypatch.setattr(StrategyRunner, "run", fake_run)

    assert cli._scrape_all_providers(0, False, True) == []
    assert "openlearn" not in attempted
    assert "academiabid" not in attempted
    assert set(attempted) == {
        "ms_learn",
        "aprende",
        "netacad",
        "cognitiveclass",
        "santander_open_academy",
        "freecodecamp_es",
        "uned_abierta",
        "upvx",
    }


@pytest.mark.parametrize("failure", [UpstreamFormatError("bad format"), QualityGateError("bad batch")])
def test_strategy_runner_uses_next_strategy_after_format_or_quality_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    attempted: list[str] = []

    def fake_run_driver(
        driver: str,
        adapter: object,
        url: str,
        provider: ProviderDefinition,
        params: dict[str, Any],
        limit: int,
        enable_modules: bool,
    ) -> list[Course]:
        attempted.append(driver)
        if driver == "example_first":
            raise failure
        return [_course()]

    monkeypatch.setattr("core.strategy.run_driver", fake_run_driver)
    manifest = {"example": _PROVIDER}

    courses = StrategyRunner(manifest).run("example", object(), _PROVIDER.base_url)

    assert [course.name for course in courses] == ["Example course"]
    assert attempted == ["example_first", "example_second"]


def test_streaming_strategy_discards_partial_staging_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    partial = _course("Partial", url="https://courses.example/course/partial")
    fallback = _course("Fallback", url="https://courses.example/course/fallback")

    def fake_run_driver(driver: str, *args: Any) -> Any:
        del args
        if driver == "example_first":
            def failing_stream():
                yield partial
                raise NetworkError("simulated WAF interruption")

            return failing_stream()
        return iter([fallback])

    monkeypatch.setattr("core.strategy.run_driver", fake_run_driver)
    courses = list(
        StrategyRunner({"example": _PROVIDER}).run_streaming(
            "example",
            object(),
            _PROVIDER.base_url,
        )
    )

    assert courses == [fallback]


def test_strategy_runner_does_not_repeat_waf_blocked_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted: list[str] = []

    def fake_run_driver(
        driver: str,
        adapter: object,
        url: str,
        provider: ProviderDefinition,
        params: dict[str, Any],
        limit: int,
        enable_modules: bool,
    ) -> list[Course]:
        attempted.append(driver)
        raise HTTPStatusError(403, "https://courses.example/catalog", waf_blocked=True)

    monkeypatch.setattr("core.strategy.run_driver", fake_run_driver)
    with pytest.raises(HTTPStatusError, match="403"):
        StrategyRunner({"example": _PROVIDER}).run(
            "example",
            object(),
            _PROVIDER.base_url,
        )

    assert attempted == ["example_first"]


def test_strategy_runner_can_fallback_to_a_different_host_after_waf_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted: list[str] = []
    provider = ProviderDefinition(
        **{
            **_PROVIDER.model_dump(),
            "strategies": [
                {"driver": "blocked_host", "params": {"host": "blocked.example"}},
                {"driver": "fallback_host", "params": {"host": "fallback.example"}},
            ],
        }
    )

    def fake_run_driver(
        driver: str,
        adapter: object,
        url: str,
        provider: ProviderDefinition,
        params: dict[str, Any],
        limit: int,
        enable_modules: bool,
    ) -> list[Course]:
        attempted.append(driver)
        if driver == "blocked_host":
            raise HTTPStatusError(
                403,
                "https://blocked.example/catalog",
                waf_blocked=True,
            )
        return [_course()]

    monkeypatch.setattr("core.strategy.run_driver", fake_run_driver)

    courses = StrategyRunner({"example": provider}).run(
        "example",
        object(),
        provider.base_url,
    )

    assert [course.name for course in courses] == ["Example course"]
    assert attempted == ["blocked_host", "fallback_host"]


@pytest.mark.parametrize("streaming", [False, True])
def test_strategy_runner_allows_configured_browser_after_http_waf(
    monkeypatch: pytest.MonkeyPatch,
    streaming: bool,
) -> None:
    attempted: list[str] = []
    provider = ProviderDefinition(
        **{
            **_PROVIDER.model_dump(),
            "strategies": [
                {"driver": "httpx_blocked"},
                {"driver": "browser_fallback", "transport": "browser"},
            ],
        }
    )

    def fake_run_driver(driver: str, *args: Any) -> Any:
        del args
        attempted.append(driver)
        if driver == "httpx_blocked":
            raise HTTPStatusError(
                403,
                "https://courses.example/pluginfile.php/sitemap.xml.gz",
                waf_blocked=True,
            )
        return [_course("Browser fallback")]

    monkeypatch.setattr("core.strategy.run_driver", fake_run_driver)
    strategy_runner = StrategyRunner({"example": provider})
    if streaming:
        courses = list(
            strategy_runner.run_streaming(
                "example",
                object(),
                provider.base_url,
            )
        )
    else:
        courses = strategy_runner.run("example", object(), provider.base_url)

    assert [course.name for course in courses] == ["Browser fallback"]
    assert attempted == ["httpx_blocked", "browser_fallback"]


def test_strategy_runner_stops_after_browser_waf_challenge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted: list[str] = []
    provider = ProviderDefinition(
        **{
            **_PROVIDER.model_dump(),
            "strategies": [
                {"driver": "httpx_blocked"},
                {"driver": "browser_challenge", "transport": "browser"},
                {"driver": "authorized_route", "fallback_on_waf": True},
            ],
        }
    )

    def fake_run_driver(driver: str, *args: Any) -> Any:
        del args
        attempted.append(driver)
        if driver == "httpx_blocked":
            raise HTTPStatusError(
                403,
                "https://courses.example/catalog",
                waf_blocked=True,
            )
        raise WAFChallengeError("https://courses.example/catalog")

    monkeypatch.setattr("core.strategy.run_driver", fake_run_driver)
    with pytest.raises(WAFChallengeError):
        list(
            StrategyRunner({"example": provider}).run_streaming(
                "example",
                object(),
                provider.base_url,
            )
        )

    assert attempted == ["httpx_blocked", "browser_challenge"]


@pytest.mark.parametrize(
    "provider_id",
    ["ms_learn", "openlearn", "aprende", "netacad"],
)
def test_strategy_runner_applies_fixed_provider_access_type_and_rehashes(
    monkeypatch: pytest.MonkeyPatch,
    provider_id: str,
) -> None:
    manifest_provider = load_provider_manifest()[provider_id]
    assert manifest_provider.access_type_mode == "detect"
    provider = manifest_provider.model_copy(update={"access_type_mode": "fixed"})
    original = Course(
        name="Course without explicit credential",
        url=f"https://{provider.allowed_hosts[0]}/course/fixed",
        provider=provider.name,
        in_language=provider.default_language,
        access_type=AccessType.free_no_certificate,
    )

    def fake_run_driver(
        driver: str,
        adapter: object,
        url: str,
        definition: ProviderDefinition,
        params: dict[str, Any],
        limit: int,
        enable_modules: bool,
    ) -> list[Course]:
        del driver, adapter, url, definition, params, limit, enable_modules
        return [original]

    monkeypatch.setattr("core.strategy.run_driver", fake_run_driver)
    course = StrategyRunner({provider_id: provider}).run(
        provider_id,
        object(),
        provider.base_url,
    )[0]

    expected = Course(
        **{
            **original.model_dump(),
            "access_type": provider.default_access_type,
        }
    )
    assert course.access_type is AccessType.free_with_certificate
    assert course.educational_credential_awarded == "Gratis con certificado"
    assert course.content_hash == expected.content_hash
    assert course.content_hash != original.content_hash

    detected_course = StrategyRunner({provider_id: manifest_provider}).run(
        provider_id,
        object(),
        manifest_provider.base_url,
    )[0]
    assert detected_course.access_type is AccessType.free_no_certificate
    assert detected_course.content_hash == original.content_hash


@pytest.mark.parametrize("access_type", list(AccessType))
def test_batch_quality_gate_accepts_every_free_access_type(
    access_type: AccessType,
) -> None:
    course = Course(
        **{
            **_course().model_dump(),
            "access_type": access_type,
        }
    )

    assert BatchQualityGate.validate([course], _PROVIDER) == [course]


def test_strategy_runner_keeps_valid_batch_if_enrichment_strategy_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = [
        _course(
            f"Course {index}",
            url=f"https://courses.example/course/{index}",
            description=None,
        )
        for index in range(5)
    ]

    def fake_run_driver(
        driver: str,
        adapter: object,
        url: str,
        provider: ProviderDefinition,
        params: dict[str, Any],
        limit: int,
        enable_modules: bool,
    ) -> list[Course]:
        if driver == "example_first":
            return original
        raise NetworkError("optional enrichment unavailable")

    monkeypatch.setattr("core.strategy.run_driver", fake_run_driver)

    courses = StrategyRunner({"example": _PROVIDER}).run(
        "example",
        object(),
        _PROVIDER.base_url,
    )

    assert len(courses) == 5
    assert all(course.description is None for course in courses)


def test_generic_sitemap_driver_extracts_jsonld_course_from_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    sitemap_url = "https://courses.example/catalog.xml"
    course_url = "https://courses.example/courses/python"
    sitemap = (
        "<urlset><url><loc>"
        + course_url
        + "</loc></url></urlset>"
    )
    page_html = f"""
    <script type="application/ld+json">
    {json.dumps({"@graph": [{
        "@type": "Course",
        "name": "Python Basics",
        "url": course_url,
        "description": "A complete course about Python fundamentals and practice.",
        "inLanguage": "en",
        "isAccessibleForFree": True,
    }]})}
    </script>
    """
    with respx.mock:
        respx.get(sitemap_url).mock(
            return_value=httpx.Response(200, text=sitemap)
        )
        respx.get(course_url).mock(
            return_value=httpx.Response(200, text=page_html)
        )
        with Crawler() as crawler:
            courses = SitemapJsonLdDriver(
                crawler,
                _PROVIDER,
                {"sitemap_url": sitemap_url, "url_pattern": r"/courses/"},
                limit=1,
            ).scrape()

    assert len(courses) == 1
    assert courses[0].name == "Python Basics"
    assert courses[0].provider == _PROVIDER.name


def test_generic_sitemap_driver_skips_placeholder_before_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    sitemap_url = "https://courses.example/catalog.xml"
    placeholder_url = "https://courses.example/courses/dummy"
    real_course_url = "https://courses.example/courses/real"
    sitemap = (
        "<urlset><url><loc>"
        + placeholder_url
        + "</loc></url><url><loc>"
        + real_course_url
        + "</loc></url></urlset>"
    )
    def page(url: str, title: str) -> str:
        return (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@type": "Course",
                    "name": title,
                    "url": url,
                    "description": "A complete course description for this test.",
                    "inLanguage": "en",
                    "isAccessibleForFree": True,
                }
            )
            + "</script>"
        )

    with respx.mock:
        respx.get(sitemap_url).mock(return_value=httpx.Response(200, text=sitemap))
        respx.get(placeholder_url).mock(
            return_value=httpx.Response(200, text=page(placeholder_url, "Dummy2.0"))
        )
        respx.get(real_course_url).mock(
            return_value=httpx.Response(200, text=page(real_course_url, "Real Course"))
        )
        with Crawler() as crawler:
            courses = SitemapJsonLdDriver(
                crawler,
                _PROVIDER,
                {"sitemap_url": sitemap_url},
                limit=1,
            ).scrape()

    assert [course.name for course in courses] == ["Real Course"]


def test_generic_sitemap_driver_reads_gzip_sitemap_indexes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    index_url = "https://courses.example/sitemap.xml"
    child_url = "https://courses.example/sitemap-courses.xml.gz"
    course_url = "https://courses.example/courses/indexed"
    index = f"<sitemapindex><sitemap><loc>{child_url}</loc></sitemap></sitemapindex>"
    child = gzip.compress(
        f"<urlset><url><loc>{course_url}</loc></url></urlset>".encode()
    )
    page_html = f"""
    <script type="application/ld+json">
    {json.dumps({
        "@type": "Course",
        "name": "Indexed course",
        "url": course_url,
        "description": "A complete course from a gzip sitemap index.",
        "inLanguage": "en",
    })}
    </script>
    """
    with respx.mock:
        respx.get(index_url).mock(return_value=httpx.Response(200, text=index))
        respx.get(child_url).mock(return_value=httpx.Response(200, content=child))
        respx.get(course_url).mock(return_value=httpx.Response(200, text=page_html))
        with Crawler() as crawler:
            courses = SitemapJsonLdDriver(
                crawler,
                _PROVIDER,
                {"sitemap_url": index_url},
            ).scrape()

    assert [course.name for course in courses] == ["Indexed course"]


def test_sitemap_driver_since_skips_only_parseable_older_lastmod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    sitemap_url = "https://courses.example/catalog.xml"
    old_url = "https://courses.example/courses/old"
    recent_url = "https://courses.example/courses/recent"
    missing_url = "https://courses.example/courses/missing-date"
    invalid_url = "https://courses.example/courses/invalid-date"
    sitemap = (
        "<urlset>"
        f"<url><loc>{old_url}</loc><lastmod>2020-01-01</lastmod></url>"
        f"<url><loc>{recent_url}</loc><lastmod>2025-01-01T10:00:00Z</lastmod></url>"
        f"<url><loc>{missing_url}</loc></url>"
        f"<url><loc>{invalid_url}</loc><lastmod>unknown</lastmod></url>"
        "</urlset>"
    )

    def page(url: str, title: str) -> str:
        return (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@type": "Course",
                    "name": title,
                    "url": url,
                    "description": "A complete course description for testing lastmod.",
                    "inLanguage": "en",
                }
            )
            + "</script>"
        )

    with respx.mock:
        sitemap_route = respx.get(sitemap_url).mock(
            return_value=httpx.Response(200, text=sitemap)
        )
        old_route = respx.get(old_url).mock(
            return_value=httpx.Response(200, text=page(old_url, "Old course"))
        )
        recent_route = respx.get(recent_url).mock(
            return_value=httpx.Response(200, text=page(recent_url, "Recent course"))
        )
        missing_route = respx.get(missing_url).mock(
            return_value=httpx.Response(200, text=page(missing_url, "Missing date"))
        )
        invalid_route = respx.get(invalid_url).mock(
            return_value=httpx.Response(200, text=page(invalid_url, "Invalid date"))
        )
        with Crawler() as crawler:
            courses = SitemapJsonLdDriver(
                crawler,
                _PROVIDER,
                {"sitemap_url": sitemap_url},
                since="2024-01-01",
            ).scrape()

    assert [course.name for course in courses] == [
        "Recent course",
        "Missing date",
        "Invalid date",
    ]
    assert sitemap_route.call_count == 1
    assert old_route.call_count == 0
    assert recent_route.call_count == missing_route.call_count == invalid_route.call_count == 1


def test_manifest_only_provider_resolves_and_runs_generic_sitemap_driver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    sitemap_url = "https://courses.example/catalog.xml"
    course_url = "https://courses.example/courses/manifest"
    definition = ProviderDefinition(
        id="manifest_only",
        name="Manifest Only",
        base_url=sitemap_url,
        allowed_hosts=["courses.example"],
        default_language="en",
        recommended_limit=0,
        requires_browser=False,
        datacenter_waf_sensitive=False,
        strategies=[
            StrategyDefinition(
                driver="sitemap_jsonld",
                params={"sitemap_url": sitemap_url, "url_pattern": r"/courses/"},
            )
        ],
    )
    manifest = {"manifest_only": definition}
    monkeypatch.setattr("providers.load_provider_manifest", lambda: manifest)
    monkeypatch.setattr(cli, "_PROVIDER_MANIFEST", manifest)
    adapter = get_provider_by_name("manifest_only")
    assert isinstance(adapter, ManifestProvider)

    page = (
        '<script type="application/ld+json">'
        + json.dumps(
            {
                "@type": "Course",
                "name": "Manifest course",
                "url": course_url,
                "description": "A complete declarative provider course description.",
                "inLanguage": "en",
            }
        )
        + "</script>"
    )
    destination = tmp_path / "manifest.jsonl"
    with respx.mock:
        respx.get(sitemap_url).mock(
            return_value=httpx.Response(
                200,
                text=f"<urlset><url><loc>{course_url}</loc></url></urlset>",
            )
        )
        respx.get(course_url).mock(return_value=httpx.Response(200, text=page))
        result = runner.invoke(
            cli.app,
            [
                "run",
                "--provider",
                "manifest_only",
                "--format",
                "jsonl",
                "--output",
                str(destination),
            ],
        )

    assert result.exit_code == 0, result.stderr
    assert json.loads(destination.read_text(encoding="utf-8").splitlines()[0])[
        "schema:name"
    ][0]["@value"] == "Manifest course"


@pytest.mark.parametrize("status_code", [401, 403, 404, 410])
def test_response_guard_fails_fast_for_definitive_statuses(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    url = "https://courses.example/catalog.json"
    with respx.mock:
        route = respx.get(url).mock(
            return_value=httpx.Response(status_code, text="blocked")
        )
        with Crawler() as crawler:
            crawler.delay = 0
            with pytest.raises(HTTPStatusError):
                crawler.get(url, expected_format="json")

    assert route.call_count == 1


def test_response_guard_rejects_explicit_html_content_type_for_xml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    url = "https://courses.example/catalog.xml"
    with respx.mock:
        respx.get(url).mock(
            return_value=httpx.Response(
                200,
                text="maintenance",
                headers={"content-type": "text/html"},
            )
        )
        with Crawler() as crawler:
            crawler.delay = 0
            with pytest.raises(UpstreamFormatError):
                crawler.get_bytes(url, expected_format="xml")


def test_response_guard_rejects_html_for_json_without_content_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    url = "https://courses.example/catalog.json"
    with respx.mock:
        respx.get(url).mock(
            return_value=httpx.Response(200, text=" \n<html><body>login</body></html>")
        )
        with Crawler() as crawler:
            crawler.delay = 0
            with pytest.raises(UpstreamFormatError, match="received HTML"):
                crawler.get(url, expected_format="json")


def test_response_guard_retries_transient_server_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    monkeypatch.setattr("core.crawler.time.sleep", lambda _: None)
    url = "https://courses.example/catalog.json"
    with respx.mock:
        route = respx.get(url).mock(
            side_effect=[
                httpx.Response(503, text="temporarily unavailable"),
                httpx.Response(200, json={"courses": []}),
            ]
        )
        with Crawler() as crawler:
            crawler.delay = 0
            assert crawler.get(url, expected_format="json") == '{"courses":[]}'

    assert route.call_count == 2


def test_response_guard_fails_fast_on_explicit_503_waf_challenge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    url = "https://courses.example/catalog.json"
    with respx.mock:
        route = respx.get(url).mock(
            return_value=httpx.Response(
                503,
                text="temporary block",
                headers={"cf-mitigated": "challenge"},
            )
        )
        with Crawler() as crawler:
            crawler.delay = 0
            with pytest.raises(HTTPStatusError) as error:
                crawler.get(url, expected_format="json")

    assert error.value.waf_blocked is True
    assert route.call_count == 1


def test_response_guard_marks_200_antibot_challenge_without_browser_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    url = "https://courses.example/catalog.xml"
    with respx.mock:
        route = respx.get(url).mock(
            return_value=httpx.Response(
                200,
                text="<html><title>Just a moment...</title></html>",
            )
        )
        with Crawler() as crawler:
            crawler.delay = 0
            with pytest.raises(WAFChallengeError):
                crawler.get(url, expected_format="xml")

    assert route.call_count == 1


@pytest.mark.parametrize(
    ("title", "url", "description", "expected"),
    [
        (
            "Introducción al lenguaje Python",
            "https://courses.example/course/python",
            None,
            "Programación y Desarrollo de Software",
        ),
        (
            "Programa Impulsa 2026",
            "https://courses.example/programa-impulsa-2026",
            None,
            "Pendiente_Categoria",
        ),
    ],
)
def test_conservative_category_inference_and_language_disambiguation(
    title: str,
    url: str,
    description: str | None,
    expected: str,
) -> None:
    course = Course(
        name=title,
        url=url,
        description=description,
        provider="Example Learning",
        in_language="es",
    )

    assert course.category == expected


def test_category_inference_uses_semantic_url_slug() -> None:
    course = Course(
        name="Operations observability workshop",
        url="https://courses.example/azure-monitor",
        provider="Example Learning",
        in_language="en",
    )

    assert course.category == "Redes, Cloud y Ciberseguridad"


def test_category_inference_uses_description_as_low_weight_last_resort() -> None:
    course = Course(
        name="Programa Impulsa 2026",
        url="https://courses.example/programa-impulsa-2026",
        description="El curso desarrolla competencias para configurar Azure Monitor.",
        provider="Example Learning",
        in_language="es",
    )

    assert course.category == "Redes, Cloud y Ciberseguridad"


def test_batch_quality_gate_keeps_courses_without_descriptions() -> None:
    courses = [
        _course("No description", url="https://courses.example/course/1", description=None),
        _course("Short description", url="https://courses.example/course/2", description="Short."),
    ]

    assert BatchQualityGate.validate(courses, _PROVIDER) == courses


@pytest.mark.parametrize(
    "invalid_course",
    [
        _course("Foreign domain", url="https://other.example/course/1"),
        _course("404 Not Found", url="https://courses.example/course/3"),
    ],
)
def test_batch_quality_gate_prunes_one_invalid_course(
    invalid_course: Course,
) -> None:
    batch = [
        _course("Valid one", url="https://courses.example/course/1"),
        _course("Valid two", url="https://courses.example/course/2"),
        invalid_course,
    ]

    valid = BatchQualityGate.validate(batch, _PROVIDER)

    assert len(valid) == 2
    assert invalid_course not in valid


def test_batch_quality_gate_rejects_when_more_than_half_fail() -> None:
    batch = [
        _course("Valid"),
        _course("404 Not Found"),
        _course("Foreign", url="https://elsewhere.example/course"),
    ]

    with pytest.raises(QualityGateError, match="2/3 rejected"):
        BatchQualityGate.validate(batch, _PROVIDER)


def test_batch_quality_gate_requires_a_valid_language_code() -> None:
    with pytest.raises(QualityGateError, match="missing or invalid language"):
        BatchQualityGate.validate(
            [_course(language=None)],
            _PROVIDER,
        )
