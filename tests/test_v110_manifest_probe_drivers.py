from __future__ import annotations

import json
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml
from typer.testing import CliRunner

import cli
import core.drivers as drivers
import core.probe as probe
from core.crawler import Crawler
from core.exceptions import BrowserUnavailableError
from core.manifest import (
    ProviderDefinition,
    clear_provider_manifest_cache,
    load_provider_manifest,
    validate_provider_manifest_data,
)
from core.parser import CoursehoodGate
from providers import get_provider_by_name, get_provider_for_url

runner = CliRunner()
_DESCRIPTION = (
    "This course introduces practical concepts through structured lessons, "
    "guided activities, and a complete curriculum for independent learners."
)
_COURSE_HTML = (
    '<html lang="en"><script type="application/ld+json">'
    '{"@context":"https://schema.org","@type":"Course",'
    '"name":"Example Course","description":"'
    + _DESCRIPTION
    + '","url":"https://example.test/courses/one","inLanguage":"en",'
    '"educationalLevel":"Beginner","timeRequired":"PT3H",'
    '"keywords":["programming"],"provider":"Example Academy"}'
    "</script></html>"
)


def _raw_provider(
    provider_id: str = "example",
    host: str = "example.test",
    driver: str = "sitemap_html",
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": provider_id,
        "name": f"{provider_id.title()} Provider",
        "base_url": f"https://{host}/catalog",
        "allowed_hosts": [host],
        "default_language": "en",
        "recommended_limit": 10,
        "requires_browser": False,
        "datacenter_waf_sensitive": False,
        "enabled": True,
        "strategies": [{"driver": driver, "params": params or {}}],
    }


def _provider(
    driver: str,
    params: dict[str, Any] | None = None,
) -> ProviderDefinition:
    return ProviderDefinition.model_validate(
        _raw_provider("example", "example.test", driver, params)
    )


def test_manifest_default_language_accepts_and_roundtrips_primary_subtags() -> None:
    for language, expected in (
        ("en", "en"),
        ("es", "es"),
        ("tet", "tet"),
        ("TET", "tet"),
        ("und", "und"),
    ):
        raw = _raw_provider()
        raw["default_language"] = language
        provider = ProviderDefinition.model_validate(raw)

        assert provider.default_language == expected
        assert (
            ProviderDefinition.model_validate(provider.model_dump()).default_language
            == expected
        )

    for language in ("", " ", "a", "abcd", "en-US", "e1"):
        raw = _raw_provider()
        raw["default_language"] = language
        with pytest.raises(ValueError, match="default_language"):
            ProviderDefinition.model_validate(raw)


def _write_manifest(path: Path, providers: list[dict[str, Any]]) -> None:
    path.write_text(
        yaml.safe_dump({"providers": providers}, sort_keys=False),
        encoding="utf-8",
    )
    clear_provider_manifest_cache()


def test_manifest_file_precedence_and_no_builtin_ghosts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_path = tmp_path / "environment.yml"
    explicit_path = tmp_path / "explicit.yml"
    _write_manifest(env_path, [_raw_provider("environment", "environment.test")])
    _write_manifest(explicit_path, [_raw_provider("explicit", "explicit.test")])
    monkeypatch.setenv("CDEXER_PROVIDERS_FILE", str(env_path))

    assert set(load_provider_manifest()) == {"environment"}
    assert set(load_provider_manifest(explicit_path)) == {"explicit"}

    seed = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "mappings" / "providers.yml").read_text(
            encoding="utf-8"
        )
    )
    seed["providers"] = [
        item for item in seed["providers"] if item["id"] != "openlearn"
    ]
    custom_path = tmp_path / "without-openlearn.yml"
    _write_manifest(custom_path, seed["providers"])
    manifest = load_provider_manifest(custom_path)

    assert get_provider_by_name("openlearn", manifest) is None
    assert get_provider_for_url("https://www.open.edu/openlearn/course", manifest) is None
    result = runner.invoke(
        cli.app,
        [
            "run",
            "--provider",
            "openlearn",
            "--providers-file",
            str(custom_path),
            "--output",
            "-",
        ],
    )
    assert result.exit_code == 1


def test_disabled_providers_require_explicit_permission(tmp_path: Path) -> None:
    raw = _raw_provider()
    raw["enabled"] = False
    path = tmp_path / "disabled.yml"
    _write_manifest(path, [raw])
    manifest = load_provider_manifest(path)

    assert get_provider_by_name("example", manifest) is None
    assert get_provider_by_name("example", manifest, allow_disabled=True) is not None
    assert get_provider_for_url("https://example.test/course", manifest) is None


@pytest.mark.parametrize(
    "second",
    [
        _raw_provider("example", "different.test"),
        {
            **_raw_provider("other", "different.test"),
            "name": _raw_provider()["name"],
        },
        _raw_provider("other", "example.test"),
        _raw_provider("other", "sub.example.test"),
        _raw_provider("other", "different.test", driver="unknown_driver"),
    ],
)
def test_manifest_rejects_host_and_driver_conflicts(second: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        validate_provider_manifest_data(
            {"providers": [_raw_provider(), second]}
        )


def test_coursehood_gate_rejects_open_graph_only_and_duplicate_dom_boilerplate() -> None:
    og_only = (
        '<html><head><meta property="og:title" content="A course">'
        '<meta property="og:description" content="'
        + _DESCRIPTION
        + '"></head><body></body></html>'
    )
    params = {"url_include": [r"/courses/"]}
    assert (
        CoursehoodGate.parse_page(
            og_only,
            "https://example.test/courses/one",
            {"provider": "Example"},
            params,
            allow_dom_fallback=True,
        )
        is None
    )

    dom_page = (
        "<html><body><main><h1>Course One</h1><p>"
        + _DESCRIPTION
        + " The curriculum contains lessons and course content.</p></main></body></html>"
    )
    first = CoursehoodGate.parse_page(
        dom_page,
        "https://example.test/courses/one",
        {"provider": "Example", "in_language": "en"},
        params,
        allow_dom_fallback=True,
    )
    second = CoursehoodGate.parse_page(
        dom_page,
        "https://example.test/courses/two",
        {"provider": "Example", "in_language": "en"},
        params,
        allow_dom_fallback=True,
    )
    assert first is not None and second is not None
    assert list(CoursehoodGate.filter_batch([first, second])) == []


class _MemoryCrawler:
    html: dict[str, str] = {}
    byte_data: dict[str, bytes] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    def __enter__(self) -> _MemoryCrawler:
        return self

    def __exit__(self, *args: Any) -> None:
        del args

    def _validate_safe_url(self, url: str, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        assert urlsplit(url).hostname == "example.test"

    def get_bytes(self, url: str, **kwargs: Any) -> bytes:
        del kwargs
        return self.byte_data[url]

    def get(self, url: str, **kwargs: Any) -> str:
        del kwargs
        return self.html[url]


@pytest.mark.parametrize(
    ("driver_name", "params", "seed_url"),
    [
        (
            "sitemap_html",
            {
                "sitemap_urls": ["https://example.test/sitemap.xml"],
                "max_pages": 10,
            },
            "https://example.test/catalog",
        ),
        (
            "jsonld_itemlist",
            {"seed_urls": ["https://example.test/catalog"]},
            "https://example.test/catalog",
        ),
        (
            "html_catalog",
            {
                "seed_urls": ["https://example.test/catalog"],
                "url_include": ["/"],
                "max_pages": 5,
            },
            "https://example.test/catalog",
        ),
        (
            "rss_catalog",
            {"feed_urls": ["https://example.test/feed"]},
            "https://example.test/catalog",
        ),
    ],
)
def test_declarative_drivers_extract_offline(
    monkeypatch: pytest.MonkeyPatch,
    driver_name: str,
    params: dict[str, Any],
    seed_url: str,
) -> None:
    detail_url = "https://example.test/courses/one"
    _MemoryCrawler.html = {
        "https://example.test/catalog": (
            '<html><body><a href="/courses/one">Course</a></body></html>'
            if driver_name == "html_catalog"
            else (
                '<html><script type="application/ld+json">'
                '{"@context":"https://schema.org","@type":"ItemList",'
                '"itemListElement":[{"@type":"ListItem","url":"'
                + detail_url
                + '"}]}</script></html>'
                if driver_name == "jsonld_itemlist"
                else _COURSE_HTML
            )
        ),
        detail_url: _COURSE_HTML,
    }
    _MemoryCrawler.byte_data = {
        "https://example.test/sitemap.xml": (
            b"<urlset><url><loc>https://example.test/courses/one</loc></url></urlset>"
        ),
        "https://example.test/feed": (
            b"<rss><channel><item><title>Course</title><link>"
            b"https://example.test/courses/one</link><category>course</category>"
            b"</item></channel></rss>"
        ),
    }
    monkeypatch.setattr(drivers, "Crawler", _MemoryCrawler)
    provider = _provider(driver_name, params)
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=True)

    courses = list(
        drivers.run_driver(
            driver_name,
            adapter,
            seed_url,
            provider,
            params,
            limit=0,
            enable_modules=False,
        )
    )

    assert courses
    assert all(course.provider == provider.name for course in courses)
    if driver_name == "html_catalog":
        assert adapter.enumeration_complete is True


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status
        self.headers = headers or {}
        self.body = body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        del args

    def iter_bytes(self):
        yield self.body


class _FakeHttpClient:
    def __init__(self, responses: dict[str, _FakeResponse], **kwargs: Any) -> None:
        self.responses = responses
        self.requests: list[str] = []
        self.transport = kwargs.get("transport")

    def __enter__(self) -> _FakeHttpClient:
        return self

    def __exit__(self, *args: Any) -> None:
        del args

    def stream(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        del kwargs
        assert method == "GET"
        self.requests.append(url)
        return self.responses.get(url, _FakeResponse(status=404))


def _factory_for(
    responses: dict[str, _FakeResponse],
    seen: list[_FakeHttpClient] | None = None,
):
    def factory(**kwargs: Any) -> _FakeHttpClient:
        client = _FakeHttpClient(responses, **kwargs)
        if seen is not None:
            seen.append(client)
        return client

    return factory


def _public_resolver(host: str) -> list[str]:
    if host == "127.0.0.1" or host.startswith("private."):
        return ["127.0.0.1"]
    return ["93.184.216.34"]


def test_probe_rejects_private_redirect_and_reports_waf_offline() -> None:
    redirect_response = _FakeResponse(
        status=302,
        headers={"location": "https://private.example.test/admin"},
    )
    result = probe.probe_site(
        "https://example.test/catalog",
        resolver=_public_resolver,
        client_factory=_factory_for(
            {"https://example.test/catalog": redirect_response}
        ),
    )
    assert "non-public" in result["error"]

    blocked_result = probe.probe_site(
        "https://example.test/catalog",
        resolver=_public_resolver,
        client_factory=_factory_for(
            {
                "https://example.test/catalog": _FakeResponse(
                    status=403,
                    body=b"Cloudflare checking your browser",
                    headers={"server": "cloudflare"},
                )
            }
        ),
    )
    assert blocked_result["waf"]["waf_detected"] is True
    assert "http_403" in blocked_result["waf"]["waf_signals"]
    assert "cloudflare" in blocked_result["waf"]["waf_signals"]


def test_probe_http_transport_pins_the_validated_ip() -> None:
    seen: list[_FakeHttpClient] = []
    probe.probe_site(
        "https://example.test/catalog",
        resolver=_public_resolver,
        client_factory=_factory_for(
            {"https://example.test/catalog": _FakeResponse(body=b"<html></html>")},
            seen,
        ),
    )

    assert len(seen) == 1
    assert seen[0].transport is not None
    assert seen[0].transport.get_pins()["example.test"] == ("93.184.216.34",)


def test_probe_prefers_sufficient_httpx_score_and_sanitizes_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        probe,
        "Crawler",
        lambda **kwargs: pytest.fail("browser should not run after a sufficient HTTPX score"),
    )
    html = (
        '<html lang="en"><script type="application/ld+json">'
        '{"@context":"https://schema.org","@type":"Course",'
        '"name":"Example Course","description":"'
        + _DESCRIPTION
        + '","url":"https://example.test/courses/one","inLanguage":"en",'
        '"educationalLevel":"Beginner","timeRequired":"PT3H",'
        '"keywords":["programming"],"author":"Example Author"}'
        "</script><a href=\"/courses/one\">One</a></html>"
    ).encode()
    responses = {
        "https://example.test/catalog": _FakeResponse(body=html),
        "https://example.test/robots.txt": _FakeResponse(status=404),
        "https://example.test/sitemap.xml": _FakeResponse(status=404),
        "https://example.test/courses/one": _FakeResponse(body=html),
    }
    result = probe.probe_site(
        "https://example.test/catalog?token=hidden",
        try_browser=True,
        resolver=_public_resolver,
        client_factory=_factory_for(responses),
    )

    assert result["compatible"] is True
    assert max(item["score"] for item in result["strategies_evaluated"] if item["transport"] == "httpx") >= 60
    assert all("token=hidden" not in item["url"] for item in result["discovery_candidates"])
    assert "token=hidden" not in result["suggested_provider"]["base_url"]
    assert probe.sanitize_url("https://example.test/catalog?api_key=secret&lang=en").endswith(
        "?lang=en"
    )


def test_probe_degrades_when_browser_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    class UnavailableCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> UnavailableCrawler:
            raise BrowserUnavailableError("Chromium is unavailable")

        def __exit__(self, *args: Any) -> None:
            del args

    monkeypatch.setattr(probe, "Crawler", UnavailableCrawler)
    result = probe.probe_site(
        "https://example.test/catalog",
        try_browser=True,
        resolver=_public_resolver,
        client_factory=_factory_for(
            {"https://example.test/catalog": _FakeResponse(body=b"<html></html>")}
        ),
    )
    browser = next(
        item for item in result["strategies_evaluated"] if item["transport"] == "browser"
    )
    assert browser["warning"] == "Chromium is unavailable"
    assert result["compatible"] is False


def test_ssr_hydration_json_extracts_course_candidate() -> None:
    html = (
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"course":{"name":"Hydrated Course",'
        '"description":"'
        + _DESCRIPTION
        + '","url":"/courses/hydrated","language":"en"}}}}</script>'
    )
    from core.extractor import extract_ssr_json_candidates

    candidates = extract_ssr_json_candidates(html, "https://example.test/catalog")
    assert candidates
    assert candidates[0]["name"] == "Hydrated Course"
    assert candidates[0]["url"] == "https://example.test/courses/hydrated"


def test_provider_commands_write_and_remove_atomically(tmp_path: Path) -> None:
    manifest_path = tmp_path / "providers.yml"
    seed = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "mappings" / "providers.yml").read_text(
            encoding="utf-8"
        )
    )
    _write_manifest(manifest_path, seed["providers"])
    provider_file = tmp_path / "provider.json"
    provider_file.write_text(
        json.dumps(
            _raw_provider(
                "new_provider",
                "new-provider.example.test",
                params={
                    "sitemap_urls": [
                        "https://new-provider.example.test/sitemap.xml"
                    ]
                },
            )
        ),
        encoding="utf-8",
    )

    added = runner.invoke(
        cli.app,
        [
            "providers",
            "set",
            "--from-json",
            str(provider_file),
            "--providers-file",
            str(manifest_path),
        ],
    )
    assert added.exit_code == 0, added.stderr
    assert "new_provider" in load_provider_manifest(manifest_path)
    assert not list(tmp_path.glob("*.part"))

    edited = dict(_raw_provider("new_provider", "new-provider.example.test"))
    edited["name"] = "Updated Provider"
    provider_file.write_text(json.dumps(edited), encoding="utf-8")
    updated = runner.invoke(
        cli.app,
        [
            "providers",
            "set",
            "--from-json",
            str(provider_file),
            "--providers-file",
            str(manifest_path),
        ],
    )
    assert updated.exit_code == 0, updated.stderr
    assert load_provider_manifest(manifest_path)["new_provider"].name == "Updated Provider"

    validation = runner.invoke(
        cli.app,
        [
            "providers",
            "validate",
            "--providers-file",
            str(manifest_path),
            "--format",
            "json",
        ],
    )
    assert validation.exit_code == 0, validation.stderr
    assert json.loads(validation.stdout)["valid"] is True

    removed = runner.invoke(
        cli.app,
        [
            "providers",
            "remove",
            "new_provider",
            "--providers-file",
            str(manifest_path),
        ],
    )
    assert removed.exit_code == 0, removed.stderr
    assert "new_provider" not in load_provider_manifest(manifest_path)
    assert not list(tmp_path.glob("*.part"))


def test_provider_set_preserves_previous_manifest_on_replace_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest_path = tmp_path / "providers.yml"
    seed = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "mappings" / "providers.yml").read_text(
            encoding="utf-8"
        )
    )
    _write_manifest(manifest_path, seed["providers"])
    original = manifest_path.read_bytes()
    provider_file = tmp_path / "provider.json"
    provider_file.write_text(
        json.dumps(_raw_provider("atomic_test", "atomic.example.test")),
        encoding="utf-8",
    )

    def fail_replace(_source: Path, _destination: Path) -> None:
        raise OSError("simulated disk-full/replace failure")

    monkeypatch.setattr(cli.os, "replace", fail_replace)
    result = runner.invoke(
        cli.app,
        [
            "providers",
            "set",
            "--from-json",
            str(provider_file),
            "--providers-file",
            str(manifest_path),
        ],
    )

    assert result.exit_code == 1
    assert manifest_path.read_bytes() == original
    assert not list(tmp_path.glob("*.part"))


def test_probe_cli_json_is_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli,
        "probe_site",
        lambda *args, **kwargs: {
            "probe_version": "1.0",
            "compatible": True,
            "discovery_candidates": [],
            "strategies_evaluated": [],
            "waf": {
                "waf_detected": False,
                "waf_signals": [],
                "datacenter_waf_sensitive_hint": False,
            },
            "sample_courses": [],
            "suggested_provider": None,
        },
    )
    result = runner.invoke(
        cli.app,
        ["probe", "https://example.test/catalog", "--json"],
    )
    assert result.exit_code == 0
    assert json.loads(result.stdout)["probe_version"] == "1.0"


def test_browser_transport_uses_fixed_public_dns_pins_and_blocks_unknown_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launches: list[dict[str, Any]] = []
    route_results: list[str] = []

    class FakeRoute:
        def __init__(self, url: str, page: Any, navigation: bool) -> None:
            self.request = SimpleNamespace(
                url=url,
                is_navigation_request=lambda: navigation,
                frame=page.main_frame,
            )

        def abort(self) -> None:
            route_results.append("abort")

        def continue_(self) -> None:
            route_results.append("continue")

    class FakePage:
        def __init__(self) -> None:
            self.main_frame = object()
            self.url = "https://courses.example/catalog"
            self.route_handler: Any = None

        def route(self, pattern: str, handler: Any) -> None:
            assert pattern == "**/*"
            self.route_handler = handler

        def goto(self, url: str, **kwargs: Any) -> SimpleNamespace:
            del kwargs
            self.route_handler(FakeRoute(url, self, True))
            self.route_handler(
                FakeRoute("https://unmapped.example/tracker.js", self, False)
            )
            return SimpleNamespace(status=200, headers={})

        def content(self) -> str:
            return "<html></html>"

        def close(self) -> None:
            pass

    class FakeContext:
        def new_page(self) -> FakePage:
            return FakePage()

        def close(self) -> None:
            pass

    class FakeBrowser:
        def new_context(self, **kwargs: Any) -> FakeContext:
            del kwargs
            return FakeContext()

        def close(self) -> None:
            pass

    class FakeChromium:
        def launch(self, **kwargs: Any) -> FakeBrowser:
            launches.append(kwargs)
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        def start(self) -> FakePlaywright:
            return self

        def stop(self) -> None:
            pass

    monkeypatch.setattr(
        "core.crawler.socket.getaddrinfo",
        lambda *args, **kwargs: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("93.184.216.34", 443),
            )
        ],
    )
    monkeypatch.setattr("core.crawler.sync_playwright", FakePlaywright)
    crawler = Crawler(delay=0)

    with crawler.open_page(
        "https://courses.example/catalog",
        allowed_hosts=("courses.example",),
    ):
        pass

    launch_args = launches[0]["args"]
    assert "--no-proxy-server" in launch_args
    assert any(
        arg == "--host-resolver-rules=MAP courses.example 93.184.216.34,MAP * ~NOTFOUND"
        for arg in launch_args
    )
    assert route_results == ["continue", "abort"]



def test_declarative_drivers_tolerate_none_and_slotted_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from core.exceptions import HTTPStatusError
    from core.manifest import ProviderDefinition

    root = "https://declarative-none.example.test"
    seed_url = f"{root}/catalog"
    good_url = f"{root}/learn/intro-data"
    broken_url = f"{root}/learn/broken-item"
    pages = {
        seed_url: (
            f'<html><body><main>'
            f'<a href="{good_url}">Intro Data</a>'
            f'<a href="{broken_url}">Broken</a>'
            f'</main></body></html>'
        ),
        good_url: (
            '<html lang="en"><body><main>'
            '<h1>Intro to Data Engineering</h1>'
            '<p>Build reliable ETL pipelines, data warehouses, guided exercises, '
            'and module quizzes with a free completion certificate.</p>'
            '</main></body></html>'
        ),
    }

    class _PartialCrawler:
        def __init__(self, **kwargs: object) -> None:
            del kwargs
            self.last_final_url = ""
            self.last_redirect_history: list[str] = []

        def __enter__(self) -> _PartialCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(
            self,
            url: str,
            allowed_hosts: object = None,
            **kwargs: object,
        ) -> str:
            del allowed_hosts, kwargs
            return url

        def get(self, url: str, **kwargs: object) -> str:
            del kwargs
            self.last_final_url = url
            self.last_redirect_history = []
            if url not in pages:
                raise HTTPStatusError(404, url)
            return pages[url]

        def get_bytes(self, url: str, **kwargs: object) -> bytes:
            return self.get(url, **kwargs).encode("utf-8")

    monkeypatch.setattr(drivers, "Crawler", _PartialCrawler)
    provider = ProviderDefinition.model_validate(
        {
            "id": "stateless_test",
            "name": "Stateless Test",
            "base_url": seed_url,
            "allowed_hosts": ["declarative-none.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [
                {
                    "driver": "html_catalog",
                    "params": {
                        "seed_urls": [seed_url],
                        "url_include": ["/learn/"],
                        "allow_dom_fallback": True,
                    },
                }
            ],
        }
    )
    for stateless_adapter in (None, object()):
        extracted = list(
            drivers.run_driver(
                "html_catalog",
                stateless_adapter,
                seed_url,
                provider,
                provider.strategies[0].params,
                limit=5,
                enable_modules=False,
            )
        )
        assert len(extracted) == 1
        assert extracted[0].name == "Intro to Data Engineering"

    mutable_adapter = SimpleNamespace(url_error_count=0, enumeration_complete=True)
    extracted_mut = list(
        drivers.run_driver(
            "html_catalog",
            mutable_adapter,
            seed_url,
            provider,
            provider.strategies[0].params,
            limit=5,
            enable_modules=False,
        )
    )
    assert len(extracted_mut) == 1
    assert mutable_adapter.url_error_count == 1
    assert mutable_adapter.enumeration_complete is False



def test_level1_parser_parse_html_shares_extractor_cached_soup() -> None:
    from core.extractor import get_parsed_html
    from core.parser import Parser

    html = (
        '<html lang="en"><head><title>Shared Tree</title></head>'
        '<body><main><h1>Distributed Systems</h1>'
        '<p>Consensus protocols, replication, and fault tolerance exercises.</p>'
        '</main></body></html>'
    )
    soup_from_parser = Parser.parse_html(html)
    soup_from_extractor = get_parsed_html(html).soup
    assert soup_from_parser is soup_from_extractor


def test_level1_html_catalog_remembers_info_host_only_after_login_wall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re
    from types import SimpleNamespace

    from core.manifest import ProviderDefinition
    from schemas.models import Course

    locked_root = "https://locked-moodle.example.test"
    enrol_root = "https://enrol-moodle.example.test"
    public_root = "https://public-moodle.example.test"

    def _run_moodle_case(
        root: str,
        *,
        mode: str,
    ) -> tuple[list[str], list[Course]]:
        seed_url = f"{root}/course/index.php?categoryid=1"
        v1 = f"{root}/course/view.php?id=101"
        v2 = f"{root}/course/view.php?id=102"
        i1 = f"{root}/course/info.php?id=101"
        i2 = f"{root}/course/info.php?id=102"
        login_html = (
            '<html><body><form action="/login/index.php">'
            '<input type="password" name="password" /></form></body></html>'
        )
        enrol_sso_html = (
            '<html><body><main><h1>Enrolment options</h1>'
            '<a href="/auth/oidc/">Continue with institutional SSO</a>'
            '</main></body></html>'
        )
        c1_html = (
            '<html lang="en"><body><main><h1>Climate Policy 101</h1>'
            '<p>Study international climate agreements, emissions accounting, '
            'practical policy modules, and self-paced assessments.</p></main></body></html>'
        )
        c2_html = (
            '<html lang="en"><body><main><h1>Urban Resilience 102</h1>'
            '<p>Design resilient infrastructure, flood risk adaptation plans, '
            'guided case studies, and final quizzes.</p></main></body></html>'
        )
        seed_html = (
            f'<html><body><main>'
            f'<div class="coursebox"><h3><a href="{v1}">Climate Policy 101</a></h3>'
            f'<div class="summary"><p>Card summary for climate policy course with modules and quizzes.</p></div></div>'
            f'<div class="coursebox"><h3><a href="{v2}">Urban Resilience 102</a></h3>'
            f'<div class="summary"><p>Card summary for urban resilience course with case studies.</p></div></div>'
            f'</main></body></html>'
        )
        pages = {
            seed_url: seed_html,
            v1: login_html if mode == "inline_login" else (enrol_sso_html if mode == "enrol_redirect" else c1_html),
            v2: login_html if mode == "inline_login" else (enrol_sso_html if mode == "enrol_redirect" else c2_html),
            i1: c1_html,
            i2: c2_html,
        }
        requested: list[str] = []

        class _MoodleCrawler:
            def __init__(self, **kwargs: object) -> None:
                del kwargs
                self.last_final_url = ""
                self.last_redirect_history: list[str] = []

            def __enter__(self) -> _MoodleCrawler:
                return self

            def __exit__(self, *args: object) -> None:
                del args

            def _validate_safe_url(
                self,
                url: str,
                allowed_hosts: object = None,
                **kwargs: object,
            ) -> str:
                del allowed_hosts, kwargs
                return url

            def get(self, url: str, **kwargs: object) -> str:
                del kwargs
                requested.append(url)
                if mode == "enrol_redirect" and url in {v1, v2}:
                    cid = url.rsplit("=", 1)[-1]
                    self.last_final_url = f"{root}/enrol/index.php?id={cid}"
                    self.last_redirect_history = [url]
                else:
                    self.last_final_url = url
                    self.last_redirect_history = []
                return pages[url]

        monkeypatch.setattr(drivers, "Crawler", _MoodleCrawler)
        host = root.split("://", 1)[1]
        escaped_root = re.escape(root)
        provider = ProviderDefinition.model_validate(
            {
                "id": "moodle_probe_test",
                "name": "Moodle Probe Test",
                "base_url": seed_url,
                "allowed_hosts": [host],
                "default_language": "en",
                "recommended_limit": 0,
                "requires_browser": False,
                "datacenter_waf_sensitive": False,
                "strategies": [
                    {
                        "driver": "html_catalog",
                        "params": {
                            "seed_urls": [seed_url],
                            "url_include": [
                                rf"^{escaped_root}/course/view\.php\?id="
                            ],
                        },
                    }
                ],
            }
        )
        runtime_params = {
            **provider.strategies[0].params,
            "remember_info_fallback_host": True,
        }
        adapter = SimpleNamespace(url_error_count=0, enumeration_complete=True)
        out = list(
            drivers.run_driver(
                "html_catalog",
                adapter,
                seed_url,
                provider,
                runtime_params,
                limit=2,
                enable_modules=False,
            )
        )
        assert len(out) == 2
        return requested, out

    locked_reqs, locked_out = _run_moodle_case(locked_root, mode="inline_login")
    assert f"{locked_root}/course/view.php?id=101" in locked_reqs
    assert f"{locked_root}/course/info.php?id=101" in locked_reqs
    assert f"{locked_root}/course/view.php?id=102" not in locked_reqs
    assert f"{locked_root}/course/info.php?id=102" in locked_reqs
    assert [str(c.canonical_url) for c in locked_out] == [
        f"{locked_root}/course/info.php?id=101",
        f"{locked_root}/course/info.php?id=102",
    ]

    enrol_reqs, enrol_out = _run_moodle_case(enrol_root, mode="enrol_redirect")
    assert f"{enrol_root}/course/view.php?id=101" in enrol_reqs
    assert f"{enrol_root}/course/info.php?id=101" in enrol_reqs
    assert f"{enrol_root}/course/view.php?id=102" not in enrol_reqs
    assert f"{enrol_root}/course/info.php?id=102" in enrol_reqs
    assert [str(c.canonical_url) for c in enrol_out] == [
        f"{enrol_root}/course/info.php?id=101",
        f"{enrol_root}/course/info.php?id=102",
    ]

    public_reqs, public_out = _run_moodle_case(public_root, mode="public")
    assert f"{public_root}/course/view.php?id=101" in public_reqs
    assert f"{public_root}/course/view.php?id=102" in public_reqs
    assert f"{public_root}/course/info.php?id=101" not in public_reqs
    assert f"{public_root}/course/info.php?id=102" not in public_reqs
    assert [str(c.canonical_url) for c in public_out] == [
        f"{public_root}/course/view.php?id=101",
        f"{public_root}/course/view.php?id=102",
    ]


def test_level1_openlearn_chunked_parallel_prefetch_bounds_requests_with_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from types import SimpleNamespace

    import providers.openlearn as ol_mod
    from providers.openlearn import OpenLearnProvider

    fetched: list[str] = []
    lock = threading.Lock()

    class _FastFakeCrawler:
        def __init__(self, **kwargs: object) -> None:
            del kwargs

        def __enter__(self) -> _FastFakeCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def get_response(self, url: str, **kwargs: object) -> SimpleNamespace:
            del kwargs
            with lock:
                fetched.append(url)
            slug = url.rsplit("/", 2)[-2]
            body = (
                f'<html lang="en"><head><title>{slug}</title></head><body><main>'
                f'<h1>Course {slug}</h1>'
                f'<p>Comprehensive OpenLearn free course covering {slug} concepts, '
                f'learning outcomes, activities, and statement of participation.</p>'
                f'</main></body></html>'
            )
            return SimpleNamespace(text=body, url=url)

        def get(self, url: str, **kwargs: object) -> str:
            return str(self.get_response(url, **kwargs).text)

    monkeypatch.setattr(ol_mod, "Crawler", _FastFakeCrawler)
    prov = OpenLearnProvider()
    prov._force_parallel_prefetch = True  # type: ignore[attr-defined]
    urls = [
        f"https://www.open.edu/openlearn/science/course-topic-{i}/content-section-0"
        for i in range(1, 21)
    ]
    with _FastFakeCrawler() as main_crawler:
        courses = list(
            prov._iter_courses(
                main_crawler,  # type: ignore[arg-type]
                iter(urls),
                limit=3,
                skip_urls=None,
            )
        )
    assert len(courses) == 3
    assert len(fetched) == 3



def test_phase_a_indexed_level_badges_preserve_hero_and_learning_path_rules() -> None:
    from core.extractor import (
        _collect_badge_levels,
        _count_badge_spans,
        _standalone_level_badge_fallback,
    )
    from core.parser import Parser

    hero_html = (
        '<html lang="en"><body><main>'
        '<div class="course-hero"><h1>Cloud Security</h1>'
        '<span class="level-badge">Intermediate</span></div>'
        "<section>" + ("<span>noise</span>" * 120) + "</section>"
        "</main></body></html>"
    )
    hero_soup = Parser.parse_html(hero_html)
    assert _standalone_level_badge_fallback(hero_soup, "Cloud Security") == "Intermedio"
    assert _collect_badge_levels(hero_soup) == ["Intermedio"]
    assert _count_badge_spans(hero_soup) == 1

    ambiguous_html = (
        '<html lang="en"><body><main>'
        "<h1>Full Stack Track</h1>"
        '<span class="badge-level">Beginner</span>'
        '<span class="badge-level">Advanced</span>'
        "</main></body></html>"
    )
    ambiguous_soup = Parser.parse_html(ambiguous_html)
    assert _standalone_level_badge_fallback(ambiguous_soup, "Full Stack Track") is None
    assert _count_badge_spans(ambiguous_soup) == 2


def test_phase_a_native_jsonld_and_opengraph_match_and_fallback() -> None:
    from core.extractor import extract_course_candidates, extract_open_graph_metadata

    html = (
        '<html lang="en"><head>'
        '<meta property="og:title" content="OG Fallback Course Title" />'
        '<meta property="og:description" content="Hands-on distributed systems course '
        'with labs, quizzes, and free completion certificate." />'
        '<meta property="og:image" content="https://courses.example.test/cover.png" />'
        '<script type="application/ld+json">'
        "<!--\n"
        '{"@context":"https://schema.org","@type":"Course",'
        '"isAccessibleForFree":true,"inLanguage":"en"}'
        "\n-->"
        "</script></head>"
        "<body><main><h1>OG Fallback Course Title</h1></main></body></html>"
    )
    og = extract_open_graph_metadata(html, "https://courses.example.test/c1")
    assert og["og:title"] == "OG Fallback Course Title"
    assert og["og:image"] == "https://courses.example.test/cover.png"

    cands = extract_course_candidates(html, "https://courses.example.test/c1")
    assert len(cands) == 1
    assert cands[0]["name"] == "OG Fallback Course Title"
    assert cands[0]["image"] == "https://courses.example.test/cover.png"


def test_phase_a_parsed_html_ring_retains_six_documents() -> None:
    from core.extractor import get_parsed_html

    docs = [f"<html><body><h1>Doc {i}</h1></body></html>" for i in range(6)]
    soups_first = [get_parsed_html(h).soup for h in docs]
    soups_second = [get_parsed_html(h).soup for h in docs]
    for s1, s2 in zip(soups_first, soups_second, strict=True):
        assert s1 is s2



def test_phase_b_sqlite_conditional_http_cache_304_and_200_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from core.drivers import _StaticHtmlPrefetcher

    url = "https://cache-course.example.test/courses/distributed-ai"
    html_v1 = "<html><body><h1>Distributed AI v1</h1></body></html>"
    html_v2 = "<html><body><h1>Distributed AI v2 Updated</h1></body></html>"
    etag_box: list[str] = ['"v1-tag"']
    body_box: list[str] = [html_v1]
    counts: dict[str, int] = {"c200": 0, "c304": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        inm = request.headers.get("if-none-match")
        if inm == etag_box[0]:
            counts["c304"] += 1
            return httpx.Response(304, headers={"ETag": etag_box[0]})
        counts["c200"] += 1
        return httpx.Response(
            200,
            text=body_box[0],
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "ETag": etag_box[0],
            },
        )

    monkeypatch.setattr(
        "core.crawler.Crawler._validate_safe_url",
        lambda self, target, *a, **kw: target,
    )
    monkeypatch.setattr(
        "core.crawler.Crawler._new_pinned_transport",
        lambda self: httpx.MockTransport(_handler),
    )

    with _StaticHtmlPrefetcher(
        ["cache-course.example.test"],
        delay=0.0,
        max_workers=2,
        cache_dir=tmp_path,
    ) as pf1:
        assert pf1.fetch_batch([(url, True)])[url] == html_v1
    assert counts == {"c200": 1, "c304": 0}
    assert (tmp_path / "http_cache.sqlite3").is_file()

    with _StaticHtmlPrefetcher(
        ["cache-course.example.test"],
        delay=0.0,
        max_workers=2,
        cache_dir=tmp_path,
    ) as pf2:
        assert pf2.fetch_batch([(url, True)])[url] == html_v1
    assert counts == {"c200": 1, "c304": 1}

    etag_box[0] = '"v2-tag"'
    body_box[0] = html_v2
    with _StaticHtmlPrefetcher(
        ["cache-course.example.test"],
        delay=0.0,
        max_workers=2,
        cache_dir=tmp_path,
    ) as pf3:
        assert pf3.fetch_batch([(url, True)])[url] == html_v2
    assert counts == {"c200": 2, "c304": 1}


def test_phase_b_concurrent_all_providers_preserves_manifest_order_and_serializes_browsers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re
    import threading
    import time
    from collections.abc import Iterator
    from types import SimpleNamespace

    import cli
    from core.manifest import ProviderDefinition
    from core.strategy import StrategyRunner
    from schemas.models import AccessType, Course

    provider_specs = (
        ("p_http_1", "p-http-1.example.test", False),
        ("p_browser_a", "p-browser-a.example.test", True),
        ("p_http_2", "p-http-2.example.test", False),
        ("p_browser_b", "p-browser-b.example.test", True),
        ("p_http_3", "p-http-3.example.test", False),
    )
    host_by_pid = {pid: host for pid, host, _ in provider_specs}
    manifest = {
        pid: ProviderDefinition.model_validate(
            {
                "id": pid,
                "name": f"Prov {pid}",
                "base_url": f"https://{host}/catalog",
                "allowed_hosts": [host],
                "default_language": "en",
                "recommended_limit": 0,
                "requires_browser": is_browser,
                "datacenter_waf_sensitive": False,
                "strategies": [
                    {
                        "driver": "html_catalog",
                        "transport": "browser" if is_browser else "httpx",
                        "params": {
                            "seed_urls": [f"https://{host}/catalog"],
                            "url_include": [rf"^https://{re.escape(host)}/c/"],
                        },
                    }
                ],
            }
        )
        for pid, host, is_browser in provider_specs
    }

    monkeypatch.setattr(
        cli,
        "get_provider_by_name",
        lambda pid, defs=None: SimpleNamespace(
            default_url=f"https://{host_by_pid[pid]}/catalog",
            url_error_count=0,
            enumeration_complete=True,
        ),
    )

    active_browsers = 0
    max_concurrent_browsers = 0
    lock = threading.Lock()

    def _fake_stream(
        self: StrategyRunner,
        provider_id: str,
        adapter: object,
        url: str,
        **kwargs: object,
    ) -> Iterator[Course]:
        nonlocal active_browsers, max_concurrent_browsers
        del self, adapter, url, kwargs
        is_br = manifest[provider_id].requires_browser
        host = host_by_pid[provider_id]
        if is_br:
            with lock:
                active_browsers += 1
                max_concurrent_browsers = max(
                    max_concurrent_browsers, active_browsers
                )
        try:
            time.sleep(0.08 if is_br else 0.20)
            course_url = f"https://{host}/c/101"
            return iter(
                [
                    Course.model_validate(
                        {
                            "provider": f"Prov {provider_id}",
                            "name": f"Course from {provider_id}",
                            "description": (
                                f"Detailed curriculum for {provider_id} covering distributed "
                                "algorithms, practical labs, and self-paced assessments."
                            ),
                            "url": course_url,
                            "canonical_url": course_url,
                            "in_language": "en",
                            "access_type": AccessType.free_with_certificate,
                        }
                    )
                ]
            )
        finally:
            if is_br:
                with lock:
                    active_browsers -= 1

    monkeypatch.setattr(StrategyRunner, "run_streaming", _fake_stream)
    t0 = time.perf_counter()
    emitted = list(
        cli._iter_all_providers(
            0,
            False,
            False,
            manifest=manifest,
        )
    )
    elapsed = time.perf_counter() - t0

    assert [str(c.canonical_url) for c in emitted] == [
        "https://p-http-1.example.test/c/101",
        "https://p-browser-a.example.test/c/101",
        "https://p-http-2.example.test/c/101",
        "https://p-browser-b.example.test/c/101",
        "https://p-http-3.example.test/c/101",
    ]
    assert max_concurrent_browsers == 1
    assert elapsed < 0.55


def test_phase_b_indexed_meta_content_matches_first_tag_and_empty_semantics() -> None:
    from core.parser import Parser

    html = (
        "<html><head>"
        '<meta property="og:description" content="  First OG description  " />'
        '<meta property="og:description" content="Second ignored description" />'
        '<meta name="description" content="" />'
        '<meta name="description" content="Fallback ignored because first was empty" />'
        "</head><body><p>Body</p></body></html>"
    )
    soup = Parser.parse_html(html)
    assert (
        Parser._meta_content(soup, property_name="og:description")
        == "First OG description"
    )
    assert Parser._meta_content(soup, property_name="description", name=True) is None
    assert Parser._meta_content(soup, property_name="og:image") is None
