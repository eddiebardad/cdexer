from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from core import crawler as crawler_module
from core import drivers, probe
from core.crawler import Crawler
from core.exceptions import NetworkError
from core.extractor import (
    enrich_course_candidate_from_html,
    extract_course_candidates,
    extract_json_catalog_urls,
    extract_page_language,
    extract_ssr_json_candidates,
)
from core.manifest import ProviderDefinition
from core.parser import CoursehoodGate, Parser
from core.quality import BatchQualityGate
from core.strategy import StrategyRunner
from schemas.models import Course, resolve_language

_NEW_CORPUS_HOSTS = (
    "cognitiveclass.ai",
    "knowledge.iadb.org",
    "agora.unicef.org",
    "moodle.dgb.cultura.gob.mx",
    "nonprofitready.org",
    "open.hpi.de",
    "iep.edu.es",
    "gobiernodigital.mintic.gov.co",
    "codeiot.org.br",
    "futurelearn.com",
    "help.elearning.ext.coe.int",
    "academy.hubspot.com",
    "learndigital.withgoogle.com",
    "skillshop.exceedlms.com",
    "openwho.org",
    "iedra.uned.es",
    "upvx.es",
    "anthropic.skilljar.com",
    "learn.mongodb.com",
    "developers.cloudflare.com",
    "freecodecamp.org",
    "kaggle.com",
    "huggingface.co",
    "web.dev",
    "ocw.mit.edu",
    "learn.saylor.org",
    "miriadax.net",
)

_DESCRIPTION = (
    "A practical curriculum introduces foundational concepts, guided lessons, "
    "and applied exercises for learners."
)


class _Response:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status
        self.headers = headers or {}
        self.body = body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def iter_bytes(self):
        yield self.body


class _Client:
    def __init__(
        self,
        responses: dict[str, _Response],
        *,
        requested_urls: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        del kwargs
        self.responses = responses
        self.requested_urls = requested_urls

    def __enter__(self) -> _Client:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def stream(self, method: str, url: str, **kwargs: Any) -> _Response:
        del kwargs
        assert method == "GET"
        if self.requested_urls is not None:
            self.requested_urls.append(url)
        return self.responses.get(url, _Response(status=404))


def _client_factory(
    responses: dict[str, _Response],
    requested_urls: list[str] | None = None,
):
    return lambda **kwargs: _Client(
        responses,
        requested_urls=requested_urls,
        **kwargs,
    )


def _resolver(host: str) -> list[str]:
    if host in {"127.0.0.1", "localhost"} or host.startswith("private."):
        return ["127.0.0.1"]
    return ["93.184.216.34"]


def test_no_new_corpus_hosts_are_hardcoded_in_runtime_modules() -> None:
    root = Path(__file__).resolve().parents[1]
    source_paths = [
        root / "cli.py",
        *root.joinpath("core").rglob("*.py"),
        *root.joinpath("providers").rglob("*.py"),
        *root.joinpath("schemas").rglob("*.py"),
        *root.joinpath("exporters").rglob("*.py"),
    ]
    violations = [
        f"{path.relative_to(root)} contains {host}"
        for path in source_paths
        for host in _NEW_CORPUS_HOSTS
        if host in path.read_text(encoding="utf-8").casefold()
    ]
    assert violations == []


def test_http_seed_is_promoted_and_standard_port_is_removed() -> None:
    assert (
        probe._promote_seed_url("http://catalog.example.test:80/courses?id=2")
        == "https://catalog.example.test/courses?id=2"
    )


def test_passive_cdn_is_not_reported_as_waf_but_challenge_is() -> None:
    passive = probe._waf_result(
        200,
        {"server": "cloudflare", "cf-ray": "abc"},
        b"<html><title>Course catalog</title><script src='/challenge-platform.js'>"
        b"</script><main>Useful course catalog content</main></html>",
    )
    challenge = probe._waf_result(
        403,
        {"server": "cloudflare", "cf-mitigated": "challenge"},
        b"challenge-platform",
    )

    assert passive[0] is False
    assert passive[2] == ["cloudflare"]
    assert challenge[0] is True
    assert "cloudflare" in challenge[1]


def test_probe_follows_public_cross_domain_seed_redirect_and_matches_provider() -> None:
    course_url = "https://www.netacad.com/es/courses/a-course"
    course_html = (
        '<html lang="en"><script type="application/ld+json">'
        + json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "Course",
                "name": "A Practical Course",
                "description": _DESCRIPTION,
                "url": course_url,
                "isAccessibleForFree": True,
                "inLanguage": "en",
                "educationalLevel": "Beginner",
                "timeRequired": "PT3H",
                "keywords": ["learning"],
            }
        )
        + "</script><a href='/es/courses/a-course'>Course</a></html>"
    ).encode()
    result = probe.probe_site(
        "https://skills.example.test/catalog",
        resolver=_resolver,
        client_factory=_client_factory(
            {
                "https://skills.example.test/catalog": _Response(
                    status=302,
                    headers={"location": "https://www.netacad.com/es/"},
                ),
                "https://www.netacad.com/es/": _Response(body=course_html),
                course_url: _Response(body=course_html),
            }
        ),
    )

    assert result["final_url"] == "https://www.netacad.com/es/"
    assert result["existing_provider_match"]["id"] == "netacad"
    assert result["diagnostic_reason"] == "already_covered_by_provider"
    assert result["compatible"] is True
    assert result["score"] >= 60
    assert result["sample_count"] >= 1


def test_catalog_links_keep_query_ids_and_repeated_single_segment_cards() -> None:
    html = """
    <article class="course-card"><a href="/intro">Introduction</a></article>
    <article class="course-card"><a href="/advanced">Advanced</a></article>
    <a href="/course/view.php?id=42">Moodle course</a>
    """
    links = Parser.extract_catalog_links(
        Parser.parse_html(html),
        "https://catalog.example.test/course/index.php",
    )

    assert "https://catalog.example.test/course/view.php?id=42" in links
    assert "https://catalog.example.test/intro" in links
    assert "https://catalog.example.test/advanced" in links


def test_suggested_url_pattern_preserves_course_identity_query_keys() -> None:
    pattern = probe._suggested_include(
        [
            "https://catalog.example.test/course/view.php?id=12",
            "https://catalog.example.test/course/view.php?id=34",
        ]
    )[0]

    assert re.search(pattern, "https://catalog.example.test/course/view.php?id=12")
    assert not re.search(
        pattern,
        "https://catalog.example.test/course/view.php?categoryid=12",
    )


def test_sitemap_index_prioritizes_course_maps_and_drops_blog_maps() -> None:
    sitemap_urls = [
        *(f"https://example.test/sitemap-blog-{index}.xml" for index in range(50)),
        "https://example.test/sitemap-courses.xml",
    ]

    prioritized = probe._prioritize_sitemap_urls(sitemap_urls)

    assert prioritized == ["https://example.test/sitemap-courses.xml"]
    assert drivers._prioritize_sitemap_locations(sitemap_urls) == [
        "https://example.test/sitemap-courses.xml"
    ]


def test_sitemap_jsonld_skips_irrelevant_child_maps_before_fetching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    index_url = f"{root}/sitemap-index.xml"
    course_map = f"{root}/sitemap-courses.xml"
    sitemap_index = (
        "<sitemapindex>"
        + "".join(
            f"<sitemap><loc>{root}/sitemap-blog-{number}.xml</loc></sitemap>"
            for number in range(50)
        )
        + f"<sitemap><loc>{course_map}</loc></sitemap></sitemapindex>"
    ).encode()
    course_sitemap = (
        f"<urlset><url><loc>{root}/course</loc></url></urlset>"
    ).encode()
    fetched: list[str] = []

    def get_bytes(url: str, **kwargs: Any) -> bytes:
        del kwargs
        fetched.append(url)
        return {
            index_url: sitemap_index,
            course_map: course_sitemap,
        }[url]

    def validate_safe_url(
        url: str,
        allowed_hosts: Any = None,
        reject_login_path: bool = False,
    ) -> None:
        del allowed_hosts, reject_login_path
        assert urlsplit(url).hostname == "catalog.example.test"

    provider = ProviderDefinition.model_validate(
        {
            "id": "test_sitemap",
            "name": "Test Sitemap",
            "base_url": f"{root}/",
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [
                {"driver": "sitemap_jsonld", "params": {"sitemap_url": index_url}}
            ],
        }
    )
    with Crawler() as crawler:
        monkeypatch.setattr(crawler, "get_bytes", get_bytes)
        monkeypatch.setattr(crawler, "_validate_safe_url", validate_safe_url)
        driver = drivers.SitemapJsonLdDriver(
            crawler,
            provider,
            {"sitemap_url": index_url},
        )

        assert driver._sitemap_urls(index_url) == [f"{root}/course"]
        assert fetched == [index_url, course_map]


def test_next_flight_payload_can_supply_scoped_course_json() -> None:
    flight_json = json.dumps(
        {
            "course": {
                "name": "Hydrated Course",
                "description": _DESCRIPTION,
                "url": "/courses/hydrated",
            }
        }
    )
    flight_string = json.dumps([1, flight_json])
    html = f"<script>self.__next_f.push({flight_string});</script>"

    candidates = extract_ssr_json_candidates(
        html,
        "https://catalog.example.test/",
    )

    assert any(candidate["name"] == "Hydrated Course" for candidate in candidates)


def test_browser_resource_hosts_are_extracted_without_fetching_assets() -> None:
    html = """
    <script src="https://cdn.example.test/app.js"></script>
    <script>fetch("https://api.example.test/courses")</script>
    <img src="https://images.example.test/banner.jpg">
    """

    hosts = probe._browser_resource_hosts(
        html,
        "https://catalog.example.test/",
    )

    assert hosts == ["api.example.test", "cdn.example.test"]


def test_html_catalog_two_hop_cycle_terminates_without_revisiting_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    pages = {
        f"{root}/catalog": '<a href="/category/hub?categoryid=2">Hub</a>',
        f"{root}/category/hub?categoryid=2": (
            '<a href="/catalog">Back</a>'
            '<a href="/course/view.php?id=42">Course</a>'
        ),
        f"{root}/course/view.php?id=42": (
            '<a href="/category/hub?categoryid=2">Back to hub</a>'
        ),
    }

    class MemoryCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> MemoryCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, url: str, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            assert urlsplit(url).hostname == "catalog.example.test"

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            fetched.append(url)
            return pages[url]

    fetched: list[str] = []
    monkeypatch.setattr(drivers, "Crawler", MemoryCrawler)
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_catalog",
            "name": "Test Catalog",
            "base_url": f"{root}/catalog",
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": "html_catalog"}],
        }
    )
    adapter = type("Adapter", (), {"url_error_count": 0, "enumeration_complete": True})()
    list(
        drivers.run_driver(
            "html_catalog",
            adapter,
            f"{root}/catalog",
            provider,
            {
                "seed_urls": [f"{root}/catalog"],
                "url_include": [r"/course/view\.php[\?&]id="],
                "max_pages": 5,
            },
            limit=0,
            enable_modules=False,
        )
    )

    assert fetched == [
        f"{root}/catalog",
        f"{root}/category/hub?categoryid=2",
        f"{root}/course/view.php?id=42",
    ]


def test_html_catalog_browser_uses_http_for_known_course_info_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/course/index.php"
    info_url = f"{root}/course/info.php?id=42"
    course_html = """
    <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"Course",
       "name":"Public Course","description":"A substantive public course description.",
       "inLanguage":"en"}
    </script>
    """
    pages = {
        seed_url: '<a href="/course/view.php?id=42">Course</a>',
        info_url: course_html,
    }
    fetched: list[tuple[str, bool]] = []

    class MemoryCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> MemoryCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, url: str, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            assert urlsplit(url).hostname == "catalog.example.test"

        def get(self, url: str, **kwargs: Any) -> str:
            fetched.append((url, kwargs.get("render", False)))
            return pages[url]

    monkeypatch.setattr(drivers, "Crawler", MemoryCrawler)
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_catalog",
            "name": "Test Catalog",
            "base_url": seed_url,
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": True,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": "html_catalog"}],
        }
    )
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=False)
    courses = list(
        drivers.run_driver(
            "html_catalog",
            adapter,
            seed_url,
            provider,
            {
                "seed_urls": [seed_url],
                "url_include": [r"/course/view\.php[\?&]id="],
                "course_info_fallback_hosts": ["catalog.example.test"],
                "max_pages": 1,
            },
            limit=0,
            enable_modules=False,
            transport="browser",
        )
    )

    assert [course.name for course in courses] == ["Public Course"]
    assert fetched == [(seed_url, True), (info_url, False)]
    assert adapter.enumeration_complete is True


def test_html_catalog_navigation_cap_does_not_block_queued_course_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/catalog"
    first_category = f"{root}/category/first?categoryid=1"
    second_category = f"{root}/category/second?categoryid=2"
    course_url = f"{root}/courses/one"
    course_html = """
    <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"Course","name":"Queued Course",
       "description":"A substantive course description with clear learning outcomes.",
       "inLanguage":"en"}
    </script>
    """
    pages = {
        seed_url: (
            '<a href="/category/first?categoryid=1">First</a>'
            '<a href="/category/second?categoryid=2">Second</a>'
        ),
        first_category: '<a href="/courses/one">Course</a>',
        second_category: "",
        course_url: course_html,
    }
    fetched: list[tuple[str, bool]] = []

    class MemoryCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> MemoryCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, url: str, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            assert urlsplit(url).hostname == "catalog.example.test"

        def get(self, url: str, **kwargs: Any) -> str:
            fetched.append((url, kwargs.get("render", False)))
            return pages[url]

    monkeypatch.setattr(drivers, "Crawler", MemoryCrawler)
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_catalog",
            "name": "Test Catalog",
            "base_url": seed_url,
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": True,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": "html_catalog"}],
        }
    )
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=True)
    courses = list(
        drivers.run_driver(
            "html_catalog",
            adapter,
            seed_url,
            provider,
            {
                "seed_urls": [seed_url],
                "url_include": [r"/courses/"],
                "course_info_fallback_hosts": ["catalog.example.test"],
                "max_pages": 2,
            },
            limit=0,
            enable_modules=False,
            transport="browser",
        )
    )

    assert [course.name for course in courses] == ["Queued Course"]
    assert fetched == [
        (seed_url, True),
        (first_category, False),
        (course_url, False),
    ]
    assert adapter.enumeration_complete is False


def test_html_catalog_follows_generic_query_pagination_in_browser_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/course/index.php"
    listing_urls = [
        seed_url,
        f"{seed_url}?page=2",
        f"{seed_url}?page=3",
    ]
    course_ids_by_page = (
        range(1, 13),
        range(13, 25),
        range(25, 37),
    )
    pages: dict[str, str] = {}
    for index, (listing_url, course_ids) in enumerate(
        zip(listing_urls, course_ids_by_page, strict=True)
    ):
        course_links = "".join(
            f'<a href="/course/view.php?id={course_id}">Course {course_id}</a>'
            for course_id in course_ids
        )
        next_page = (
            f'<nav class="pagination"><a class="page-link" '
            f'aria-label="Next page" href="{listing_urls[index + 1]}">'
            "Next page</a></nav>"
            if index + 1 < len(listing_urls)
            else ""
        )
        pages[listing_url] = f"<main>{course_links}{next_page}</main>"
    for course_id in range(1, 37):
        info_url = f"{root}/course/info.php?id={course_id}"
        structured_course = {
            "@context": "https://schema.org",
            "@type": "Course",
            "name": f"Public Course {course_id}",
            "url": info_url,
            "description": (
                "A substantive public course description with clear learning "
                "outcomes and practical activities."
            ),
            "inLanguage": "en",
        }
        pages[info_url] = f"""
        <script type="application/ld+json">
          {json.dumps(structured_course)}
        </script>
        """
    fetched: list[tuple[str, bool]] = []

    class MemoryCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> MemoryCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, url: str, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            assert urlsplit(url).hostname == "catalog.example.test"

        def get(self, url: str, **kwargs: Any) -> str:
            fetched.append((url, kwargs.get("render", False)))
            return pages[url]

    monkeypatch.setattr(drivers, "Crawler", MemoryCrawler)
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_catalog",
            "name": "Test Catalog",
            "base_url": seed_url,
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": True,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": "html_catalog"}],
        }
    )
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=True)
    courses = list(
        drivers.run_driver(
            "html_catalog",
            adapter,
            seed_url,
            provider,
            {
                "seed_urls": [seed_url],
                "url_include": [r"/course/view\.php[\?&]id="],
                "course_info_fallback_hosts": ["catalog.example.test"],
                "max_pages": 3,
            },
            limit=25,
            enable_modules=False,
            transport="browser",
        )
    )

    listing_requests = [request_url for request_url, _ in fetched if request_url in listing_urls]
    assert listing_requests == listing_urls
    course_requests = [
        request_url for request_url, _ in fetched if "/course/info.php?" in request_url
    ]
    assert len(courses) == 25, course_requests[-5:]
    assert [course.name for course in courses] == [
        f"Public Course {course_id}" for course_id in range(1, 26)
    ]
    assert fetched[0] == (seed_url, True)
    assert all(not render for url, render in fetched if url != seed_url)
    assert adapter.enumeration_complete is False


def test_html_catalog_renders_secondary_page_with_pagination_only_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/course/index.php"
    second_page = f"{seed_url}?page=2"
    course_urls = [
        f"{root}/course/info.php?id={course_id}"
        for course_id in (1, 2)
    ]

    def course_listing(course_id: int, *, include_next: bool) -> str:
        next_link = (
            f'<nav class="pagination"><a class="page-link" '
            f'aria-label="Next page" href="{seed_url}?page={course_id + 1}">'
            "Next page</a></nav>"
            if include_next
            else ""
        )
        return (
            f'<main><a href="{course_urls[course_id - 1]}">'
            f"Course {course_id}</a>{next_link}</main>"
        )

    course_pages = {
        url: _jsonld_course_page(
            url,
            f"Public Course {course_id}",
            "A substantive public course description with clear learning "
            "outcomes and practical activities.",
        )
        for course_id, url in enumerate(course_urls, start=1)
    }
    static_shell = (
        f'<nav class="pagination"><a class="page-link" '
        f'href="{seed_url}?page=">Current page</a>'
        f'<a class="page-link" aria-label="Next page" '
        f'href="{seed_url}?page=3">Next page</a></nav>'
    )
    assert Parser.extract_catalog_links(
        Parser.parse_html(static_shell),
        second_page,
        allowed_hosts=["catalog.example.test"],
    ) == [f"{seed_url}?page=3"]
    fetched: list[tuple[str, bool]] = []

    class MemoryCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> MemoryCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, url: str, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            assert urlsplit(url).hostname == "catalog.example.test"

        def get(self, url: str, **kwargs: Any) -> str:
            render = kwargs.get("render", False)
            fetched.append((url, render))
            if url == seed_url:
                return course_listing(1, include_next=True)
            if url == second_page and render:
                return course_listing(2, include_next=False)
            if url == second_page:
                return static_shell
            return course_pages[url]

    monkeypatch.setattr(drivers, "Crawler", MemoryCrawler)
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_catalog",
            "name": "Test Catalog",
            "base_url": seed_url,
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": True,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": "html_catalog"}],
        }
    )
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=True)
    courses = list(
        drivers.run_driver(
            "html_catalog",
            adapter,
            seed_url,
            provider,
            {
                "seed_urls": [seed_url],
                "url_include": [r"/course/info\.php[\?&]id="],
                "course_info_fallback_hosts": ["catalog.example.test"],
                "max_pages": 10,
            },
            limit=2,
            enable_modules=False,
            transport="browser",
        )
    )

    assert [course.name for course in courses] == ["Public Course 1", "Public Course 2"]
    assert (second_page, False) in fetched
    assert (second_page, True) in fetched
    assert adapter.enumeration_complete is False


def test_html_catalog_prioritizes_details_before_twenty_page_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/course/index.php"
    listing_urls = [
        seed_url,
        *(f"{seed_url}?page={page_number}" for page_number in range(2, 21)),
    ]
    listings: dict[str, str] = {}
    course_pages: dict[str, str] = {}
    for page_number, listing_url in enumerate(listing_urls, start=1):
        first_course_id = (page_number - 1) * 10 + 1
        links = "".join(
            f'<a href="/course/info.php?id={course_id}">'
            f"Public Course {course_id}</a>"
            for course_id in range(first_course_id, first_course_id + 10)
        )
        next_link = (
            f'<nav class="pagination"><a class="page-link" '
            f'aria-label="Next page" href="{listing_urls[page_number]}">'
            "Next page</a></nav>"
            if page_number < len(listing_urls)
            else ""
        )
        listings[listing_url] = f"<main>{links}{next_link}</main>"
        for course_id in range(first_course_id, first_course_id + 10):
            info_url = f"{root}/course/info.php?id={course_id}"
            course_pages[info_url] = _jsonld_course_page(
                info_url,
                f"Public Course {course_id}",
                "A substantive public course description with clear learning "
                "outcomes and practical activities.",
            )

    second_page = listing_urls[1]
    static_shell = (
        f'<nav class="pagination"><a class="page-link" '
        f'aria-label="Next page" href="{listing_urls[2]}">'
        "Next page</a></nav>"
    )
    fetched: list[tuple[str, bool]] = []

    class MemoryCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> MemoryCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, url: str, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            assert urlsplit(url).hostname == "catalog.example.test"

        def get(self, url: str, **kwargs: Any) -> str:
            render = kwargs.get("render", False)
            fetched.append((url, render))
            if url == second_page and not render:
                return static_shell
            if url in listings:
                assert render or url == second_page
                return listings[url]
            return course_pages[url]

    monkeypatch.setattr(drivers, "Crawler", MemoryCrawler)
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_catalog",
            "name": "Test Catalog",
            "base_url": seed_url,
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": True,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": "html_catalog"}],
        }
    )
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=True)
    courses = list(
        drivers.run_driver(
            "html_catalog",
            adapter,
            seed_url,
            provider,
            {
                "seed_urls": [seed_url],
                "url_include": [r"/course/info\.php[\?&]id="],
                "course_info_fallback_hosts": ["catalog.example.test"],
                "max_pages": 100,
            },
            limit=25,
            enable_modules=False,
            transport="browser",
        )
    )

    listing_requests = [
        (request_url, render)
        for request_url, render in fetched
        if request_url in listings
    ]
    assert listing_requests == [
        (seed_url, True),
        (second_page, False),
        (second_page, True),
        (listing_urls[2], True),
    ]
    assert len(courses) == 25
    assert [course.name for course in courses] == [
        f"Public Course {course_id}" for course_id in range(1, 26)
    ]
    assert adapter.enumeration_complete is False


def test_quality_gate_accepts_tetum_iso6393_language_code() -> None:
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_catalog",
            "name": "Test Catalog",
            "base_url": "https://catalog.example.test/course/index.php",
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": "html_catalog"}],
        }
    )
    course = Course(
        name="Kursu E-Learning ASEAN nian kona-ba Protesaun Labarik sira",
        url="https://catalog.example.test/course/info.php?id=75085",
        description=(
            "Kursu auto-didátiku kona-ba protesaun labarik sira iha kontestu "
            "migrasaun iha rejiaun ASEAN."
        ),
        provider=provider.name,
        in_language="tet",
    )

    assert BatchQualityGate.validate([course], provider) == [course]


def test_html_catalog_limit_continues_after_quality_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/course/index.php"
    course_specs = [
        ("1000", "404 Not Found", "en"),
        (
            "75085",
            "Kursu E-Learning ASEAN nian kona-ba Protesaun Labarik sira iha Kontestu Migrasaun",
            "tet",
        ),
        ("1001", "Valid Course 1", "en"),
        ("1002", "Valid Course 2", "en"),
        ("1003", "Valid Course 3", "en"),
        ("1004", "Valid Course 4", "en"),
    ]
    descriptions = {
        "75085": (
            "Kursu auto-didátiku kona-ba protesaun labarik sira iha kontestu "
            "migrasaun iha rejiaun ASEAN."
        ),
    }
    links = "".join(
        f'<a href="/course/info.php?id={course_id}">{title}</a>'
        for course_id, title, _ in course_specs
    )
    pages = {seed_url: f"<main>{links}</main>"}
    for course_id, title, language in course_specs:
        detail_url = f"{root}/course/info.php?id={course_id}"
        description = descriptions.get(
            course_id,
            "A practical curriculum introduces useful concepts, guided lessons, "
            "and applied learning activities for course participants.",
        )
        structured_course = {
            "@context": "https://schema.org",
            "@type": "Course",
            "name": title,
            "description": description,
            "url": detail_url,
            "isAccessibleForFree": True,
            "inLanguage": language,
        }
        language_field = (
            "<div><span>Language:</span><span>Tetum</span></div>"
            if course_id == "75085"
            else ""
        )
        pages[detail_url] = (
            '<html lang="en"><head><script type="application/ld+json">'
            + json.dumps(structured_course)
            + f"</script></head><body><main>{language_field}</main></body></html>"
        )

    fetched: list[str] = []

    class MemoryCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> MemoryCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, url: str, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            assert urlsplit(url).hostname == "catalog.example.test"

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            fetched.append(url)
            return pages[url]

    monkeypatch.setattr(drivers, "Crawler", MemoryCrawler)
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_catalog",
            "name": "Test Catalog",
            "base_url": seed_url,
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": True,
            "datacenter_waf_sensitive": False,
            "strategies": [
                {
                    "driver": "html_catalog",
                    "transport": "browser",
                    "params": {
                        "seed_urls": [seed_url],
                        "url_include": [r"/course/info\.php[\?&]id="],
                        "course_info_fallback_hosts": ["catalog.example.test"],
                    },
                }
            ],
        }
    )
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=True)

    courses = list(
        StrategyRunner({provider.id: provider}).run_streaming(
            provider.id,
            adapter,
            seed_url,
            limit=5,
        )
    )

    assert len(courses) == 5
    assert courses[0].in_language == "tet"
    assert "404 Not Found" not in {course.name for course in courses}
    assert "Valid Course 4" in {course.name for course in courses}
    assert fetched[-1] == f"{root}/course/info.php?id=1004"
    assert adapter.enumeration_complete is False


def test_probe_stops_when_a_response_exceeds_the_byte_budget() -> None:
    client = _Client(
        {"https://catalog.example.test/": _Response(body=b"12345")}
    )
    transport = probe._PinnedHTTPTransport()
    request_count = [0]
    with pytest.raises(probe.ProbeError, match="byte limit"):
        probe._fetch_bounded(
            client,  # type: ignore[arg-type]
            "https://catalog.example.test/",
            deadline=probe.time.monotonic() + 5,
            request_timeout=1,
            max_response_bytes=4,
            max_redirects=1,
            max_requests=1,
            request_count=request_count,
            seed_host="catalog.example.test",
            resolver=_resolver,
            allowed_hosts={"catalog.example.test"},
            allow_cross_domain_redirects=False,
            transport=transport,
        )


@pytest.mark.parametrize(
    ("html", "url"),
    [
        (
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@graph":['
            '{"@type":"CollectionPage","name":"Learning Catalog"},'
            '{"@type":"WebSite","name":"Example"}]}'
            "</script><main><h1>Learning Catalog</h1></main>",
            "https://catalog.example.test/catalog",
        ),
        (
            "<main><h2>Learn</h2><p>Browse all the available learning resources.</p>"
            '<a href="/courses/one">One</a><a href="/courses/two">Two</a></main>',
            "https://catalog.example.test/",
        ),
        (
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"Course",'
            '"name":"Example Brand: Learning Catalog",'
            '"description":"Browse all available courses."}'
            "</script>",
            "https://catalog.example.test/courses",
        ),
        (
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"Course",'
            '"name":"Inicio","description":"Sitio institucional para información general."}'
            "</script>",
            "https://catalog.example.test/portal/inicio",
        ),
    ],
)
def test_catalog_and_generic_titles_are_rejected_with_dom_fallback(
    html: str,
    url: str,
) -> None:
    parsed = CoursehoodGate.parse_page(
        html,
        url,
        {},
        {"url_include": [r".*"]},
        allow_dom_fallback=True,
    )

    assert parsed is None


def test_openedx_about_course_routes_pass_without_accepting_institutional_about(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    course_url = f"{root}/courses/course-v1:ORG+101+2026/about"
    second_course_url = f"{root}/courses/course-v1:ORG+102+2026/about"
    course_html = (
        "<main><h1>Introduction to Sensor Networks</h1>"
        "<p>Explore foundational concepts for connected systems with clear "
        "explanations and practical examples for learners in several contexts.</p></main>"
    )
    params = {
        "url_include": probe._suggested_include([course_url, second_course_url]),
        "allow_dom_fallback": True,
    }
    mixed_patterns = probe._suggested_include(
        [
            f"{root}/cursos/view/100213",
            f"{root}/cursos/view/182",
            f"{root}/centro-estudios/1456",
            f"{root}/es/about-us",
        ]
    )
    training_patterns = probe._suggested_include(
        [
            f"{root}/es-es/training/modules/module-one",
            f"{root}/es-es/training/modules/module-two",
            f"{root}/es-es/training/paths/path-one",
            f"{root}/es-es/training/paths/path-two",
        ]
    )

    parsed = CoursehoodGate.parse_page(
        course_html,
        course_url,
        {"provider": "Test Provider"},
        params,
        allow_dom_fallback=True,
    )
    rejected_about = CoursehoodGate.parse_page(
        course_html,
        f"{root}/about",
        {"provider": "Test Provider"},
        {"url_include": [r".*"]},
        allow_dom_fallback=True,
    )
    structured_about = CoursehoodGate.parse_page(
        '<script type="application/ld+json">'
        + json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "Course",
                "name": "Introduction to Sensor Networks",
                "description": (
                    "Explore foundational concepts for connected systems with clear "
                    "explanations and practical examples for learners."
                ),
                "url": f"{root}/es/about-us",
                "isAccessibleForFree": True,
            }
        )
        + "</script>",
        f"{root}/es/about-us",
        {"provider": "Test Provider"},
        {"url_include": [r".*"]},
        allow_dom_fallback=True,
    )
    links = Parser.extract_catalog_links(
        Parser.parse_html(
            f'<main><a href="{course_url}">Course details</a>'
            '<a href="/about">Institution</a>'
            '<a href="/es/about-us">Localized institution</a></main>'
        ),
        root,
    )

    provider = ProviderDefinition.model_validate(
        {
            "id": "openedx_about",
            "name": "Test Provider",
            "base_url": root,
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [
                {
                    "driver": "html_catalog",
                    "params": {
                        **params,
                        "seed_urls": [course_url],
                    },
                }
            ],
        }
    )

    class _OfflineCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> _OfflineCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            assert url == course_url
            return course_html

    monkeypatch.setattr(drivers, "Crawler", _OfflineCrawler)
    courses = StrategyRunner({provider.id: provider}).run(
        provider.id,
        SimpleNamespace(url_error_count=0, enumeration_complete=False),
        root,
    )

    assert parsed is not None
    assert parsed[0].name == "Introduction to Sensor Networks"
    assert rejected_about is None
    assert structured_about is None
    assert links == [course_url]
    assert any(re.search(pattern, f"{root}/cursos/view/100213") for pattern in mixed_patterns)
    assert not any(re.search(pattern, f"{root}/centro-estudios/1456") for pattern in mixed_patterns)
    assert len(training_patterns) == 2
    assert all("/training/" in pattern for pattern in training_patterns)
    assert not any(pattern.endswith("/training/") for pattern in training_patterns)
    assert len(courses) == 1
    assert courses[0].canonical_url == course_url


def test_dom_fallback_rescues_a_curriculum_detail_without_h1() -> None:
    html = (
        '<main><h2>Applied Data Analysis</h2>'
        "<p>This course introduces practical methods for interpreting real-world data "
        "and building clear analytical reports for professional teams.</p>"
        "<p>Temario: módulos de análisis, visualización y comunicación de resultados.</p>"
        "<p>Duración: 3 horas. Inscríbete para empezar.</p></main>"
    )
    parsed = CoursehoodGate.parse_page(
        html,
        "https://catalog.example.test/cursos/view/analysis",
        {},
        {"url_include": [r"/cursos/view/"]},
        allow_dom_fallback=True,
    )

    assert parsed is not None
    course, evidence = parsed
    assert evidence == "dom"
    assert course.name == "Applied Data Analysis"
    assert len(course.description or "") >= 60


def test_enrichment_uses_explicit_language_and_labeled_curriculum_fields() -> None:
    values = probe.enrich_course_candidate_from_html(
        {"name": "Introductory Programming", "url": "/courses/programming"},
        """
        <html lang="pt-BR"><main>
          <dl><dt>Duration</dt><dd>3 hours</dd>
              <dt>Level</dt><dd>Beginner</dd></dl>
          <nav class="breadcrumb"><a>Technology</a></nav>
          <meta name="keywords" content="programming, software">
        </main></html>
        """,
        "https://catalog.example.test/courses/programming",
    )

    assert values["in_language"] == "pt"
    assert values["time_required"] == "PT3H"
    assert values["educational_level"] is not None


def test_inline_duration_and_level_labels_are_normalized() -> None:
    values = probe.enrich_course_candidate_from_html(
        {"name": "Applied Security", "url": "/courses/security"},
        "<main><p>Duración 5h · Dificultad Avanzado</p></main>",
        "https://catalog.example.test/courses/security",
    )

    assert values["time_required"] == "PT5H"
    assert values["educational_level"] == "Avanzado"


@pytest.mark.parametrize(
    ("label", "value", "expected"),
    [
        ("Duration", "about 45 minutes", "PT45M"),
        ("Duración", "aproximadamente 30 minutos", "PT30M"),
        ("Duração", "cerca de 2 horas", "PT2H"),
        ("Durée", "environ 90 minutes", "PT1H30M"),
    ],
)
def test_nested_labeled_duration_values_normalize_across_languages(
    label: str,
    value: str,
    expected: str,
) -> None:
    html = (
        "<main><section class='details'><div class='label-column'>"
        f"<div><h3>{label}</h3></div></div><div class='value-column'>"
        f"<div><p>{value}</p></div></div></section></main>"
    )
    enriched = probe.enrich_course_candidate_from_html(
        {"name": "A sufficiently specific course title", "url": "/courses/example"},
        html,
        "https://catalog.example.test/courses/example",
    )

    assert enriched["time_required"] == expected


def test_catalog_gate_enriches_structured_course_with_nested_duration() -> None:
    html = """
    <html><body>
      <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "Course",
          "name": "Foundations of Applied Mathematics",
          "description": "A structured course description with guided lessons and practical exercises for learners.",
          "inLanguage": "en"
        }
      </script>
      <main>
        <section><div><h3>Duration</h3></div>
          <div class="value"><p>approximately 2 hours</p></div>
        </section>
      </main>
    </body></html>
    """
    parsed = CoursehoodGate.parse_page(
        html,
        "https://catalog.example.test/courses/mathematics",
        {},
        {"url_include": [r"/courses/"]},
        allow_dom_fallback=True,
    )

    assert parsed is not None
    assert parsed[0].name == "Foundations of Applied Mathematics"
    assert parsed[0].time_required == "PT2H"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Temario y objetivos de aprendizaje. Inscríbete.", {"temario", "objetivos de aprendizaje", "inscribete"}),
        ("Syllabus, assessment, and what you'll learn.", {"syllabus", "assessment", "what you ll learn"}),
        ("Ementa, carga horária e inscreva-se.", {"ementa", "carga horaria", "inscreva se"}),
        ("Durée, programme du cours et objectifs d'apprentissage.", {"durée", "programme du cours"}),
    ],
)
def test_curriculum_signal_vocabulary_covers_supported_languages(
    text: str,
    expected: set[str],
) -> None:
    assert expected.issubset(CoursehoodGate._curriculum_signal_hits(text))


def test_page_language_uses_locale_path_and_confident_visible_text() -> None:
    assert extract_page_language("<main>Course curriculum</main>", "https://example.test/es-es/course") == "es"
    assert extract_page_language(
        '<html><meta property="og:locale" content="pt_BR"></html>',
        "https://example.test/course",
    ) == "pt"
    assert extract_page_language(
        "<main>Aprende el curso y completa sus módulos con certificado gratuito.</main>",
        "https://example.test/course",
    ) == "es"


def test_explicit_tetum_language_overrides_english_lms_shell() -> None:
    html = """
    <html lang="en"><head>
      <meta property="og:title" content="Kursu E-Learning ASEAN nian kona-ba Protesaun Labarik sira iha Kontestu Migrasaun">
      <meta property="og:description" content="Kursu auto-didátiku kona-ba protesaun labarik sira iha kontestu migrasaun iha rejiaun ASEAN.">
    </head><body><main>
      <div><span>Language:</span><span>Tetum</span></div>
    </main></body></html>
    """
    enriched = enrich_course_candidate_from_html(
        {"name": "Kursu E-Learning ASEAN nian kona-ba Protesaun Labarik sira"},
        html,
        "https://agora.example.test/course/info.php?id=75085",
    )

    assert enriched["in_language"] == "tet"


def test_empty_language_field_does_not_consume_the_next_labeled_row() -> None:
    html = """
    <html lang="en"><head>
      <meta property="og:title" content="Kursu E-Learning ASEAN nian kona-ba Protesaun Labarik sira iha Kontestu Migrasaun">
      <meta property="og:description" content="Kursu auto-didátiku kona-ba protesaun labarik sira iha kontestu migrasaun iha rejiaun ASEAN.">
    </head><body><main>
      <div><div>Language:</div><div>Hide course from catalogue: No</div></div>
    </main></body></html>
    """

    assert extract_page_language(
        html,
        "https://agora.example.test/course/info.php?id=75085",
    ) == "tet"


def test_other_language_label_never_inherits_english_lms_shell() -> None:
    html = """
    <html lang="en"><head>
      <meta property="og:title" content="Pelatihan kesehatan masyarakat">
      <meta property="og:description" content="Program ini dirancang untuk membantu peserta memahami kesehatan dan layanan masyarakat dengan pendekatan yang tepat.">
    </head><body><main>
      <div><span>Language:</span><span>Other</span></div>
    </main></body></html>
    """
    enriched = enrich_course_candidate_from_html(
        {"name": "Pelatihan kesehatan masyarakat"},
        html,
        "https://agora.example.test/course/info.php?id=75086",
    )

    assert enriched["in_language"] == "und"


def test_english_course_keeps_english_lms_shell_language() -> None:
    html = """
    <html lang="en"><head>
      <meta property="og:title" content="Community Learning Foundations">
      <meta property="og:description" content="This course introduces practical skills through guided lessons and activities. Learners will complete an assessment with support from instructors.">
    </head><body></body></html>
    """

    assert extract_page_language(
        html,
        "https://agora.example.test/course/info.php?id=75087",
    ) == "en"


def test_provider_default_language_is_checked_against_course_text() -> None:
    course = CoursehoodGate.make_course(
        {
            "name": "Kursu E-Learning ASEAN nian kona-ba Protesaun Labarik sira",
            "description": (
                "Kursu auto-didátiku kona-ba protesaun labarik sira iha kontestu "
                "migrasaun iha rejiaun ASEAN."
            ),
        },
        "https://agora.example.test/course/info.php?id=75085",
        {"provider": "Agora", "in_language": "en"},
    )

    assert course is not None
    assert course.in_language == "tet"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Tetum", "tet"),
        ("Tetun", "tet"),
        ("Bahasa Indonesia", "id"),
        ("Arabic", "ar"),
        ("Portuguese", "pt"),
        ("Español", "es"),
        ("Français", "fr"),
        ("Slovak", "sk"),
        ("Malay", "ms"),
        ("Tagalog", "tl"),
        ("Vietnamese", "vi"),
        ("Thai", "th"),
        ("Khmer", "km"),
        ("Burmese", "my"),
        ("Lao", "lo"),
        ("Swahili", "sw"),
        ("Ukrainian", "uk"),
        ("Russian", "ru"),
        ("Chinese", "zh"),
        ("Hindi", "hi"),
        ("Bengali", "bn"),
        ("Urdu", "ur"),
        ("Persian", "fa"),
        ("Turkish", "tr"),
        ("Dutch", "nl"),
        ("Polish", "pl"),
        ("Japanese", "ja"),
        ("Korean", "ko"),
        ("Amharic", "am"),
        ("Somali", "so"),
        ("Hausa", "ha"),
        ("Yoruba", "yo"),
        ("Other", "und"),
        ("Autre", "und"),
        ("Outro", "und"),
        ("Unknown", "und"),
    ],
)
def test_explicit_language_names_normalize_to_bcp47_primary_subtags(
    raw: str,
    expected: str,
) -> None:
    assert resolve_language(raw) == expected


def test_explicit_free_access_allows_an_optional_paid_certificate() -> None:
    url = "https://catalog.example.test/courses/free-audit"
    html = (
        '<script type="application/ld+json">'
        + json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "Course",
                "name": "Free Audit Course",
                "description": _DESCRIPTION,
                "url": url,
                "isAccessibleForFree": True,
                "offers": {
                    "@type": "Offer",
                    "price": "25",
                    "name": "Optional certificate fee",
                },
            }
        )
        + "</script>"
    )

    [candidate] = extract_course_candidates(html, url)

    assert candidate["is_accessible_for_free"] is True
    assert candidate["access_type"] == "free_audit_paid_certificate"


def test_same_site_respects_compound_suffixes_and_rejects_suffix_seeds() -> None:
    assert probe._same_site("www.upvx.es", "cursos.upvx.es")
    assert probe._same_site("www.open.edu", "api.open.edu")
    assert probe._same_site("www.a.edu.es", "lms.a.edu.es")
    assert probe._same_site("www.codeiot.org.br", "ava.codeiot.org.br")
    assert probe._same_site("www.a.coe.int", "lms.a.coe.int")
    assert not probe._same_site("a.edu.es", "b.edu.es")
    assert not probe._same_site("edu.es", "school.edu.es")
    assert not probe._same_site("org.br", "school.org.br")
    with pytest.raises(probe.ProbeError, match="registrable"):
        probe._validate_public_url("https://edu.es/", _resolver)
    with pytest.raises(probe.ProbeError, match="registrable"):
        probe._validate_public_url("https://org.br/", _resolver)


def test_catalog_discovery_accepts_validated_sibling_hosts() -> None:
    html = '<a href="https://lms.a.edu.es/courses/intro">Course</a>'
    links = Parser.extract_catalog_links(
        Parser.parse_html(html),
        "https://www.a.edu.es/catalog",
        same_site=probe._same_site,
    )

    assert links == ["https://lms.a.edu.es/courses/intro"]


@pytest.mark.parametrize(
    "pattern",
    [
        r"/course/view\.php\?id=",
        r"/courses/course-v1:Organization\+Course",
        r"/cursos/view/",
    ],
)
def test_escaped_moodle_open_edx_and_detail_patterns_are_safe(pattern: str) -> None:
    from core.manifest import _compile_safe_pattern

    assert _compile_safe_pattern(pattern)


def test_suggested_include_uses_specific_detail_routes_and_ids() -> None:
    moodle = probe._suggested_include(
        [
            "https://catalog.example.test/course/view.php?id=12",
            "https://catalog.example.test/course/view.php?id=34",
        ]
    )[0]
    open_edx = probe._suggested_include(
        [
            "https://catalog.example.test/courses/course-v1:Org+Course+2024",
            "https://catalog.example.test/courses/course-v1:Org+Course+2025",
        ]
    )[0]
    paths = probe._suggested_include(
        [
            "https://catalog.example.test/cursos/view/analysis",
            "https://catalog.example.test/cursos/view/statistics",
        ]
    )[0]
    query_later = probe._suggested_include(
        [
            "https://catalog.example.test/course/view.php?lang=es&id=12",
            "https://catalog.example.test/course/view.php?lang=en&id=34",
        ]
    )

    assert re.search(moodle, "https://catalog.example.test/course/view.php?id=12")
    assert not re.search(
        moodle,
        "https://catalog.example.test/course/view.php?categoryid=12",
    )
    assert re.search(open_edx, "https://catalog.example.test/courses/course-v1:Org+Course+2024")
    assert re.search(paths, "https://catalog.example.test/cursos/view/analysis")
    assert any(
        re.search(pattern, "https://catalog.example.test/course/view.php?lang=es&id=12")
        for pattern in query_later
    )
    assert probe._suggested_include(
        [
            "https://catalog.example.test/portal/one",
            "https://catalog.example.test/portal/two",
        ]
    ) == []


def test_safe_url_patterns_allow_only_literal_or_bounded_wildcards() -> None:
    from core.manifest import _compile_safe_pattern

    assert _compile_safe_pattern(".*")
    assert _compile_safe_pattern(r"/course/view\.php\?[^#]{0,128}&id=")
    with pytest.raises(ValueError):
        _compile_safe_pattern(r"/course/.*id=.*")


def test_probe_score_is_not_diluted_by_unparsed_candidates() -> None:
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_score",
            "name": "Test Provider",
            "base_url": "https://catalog.example.test/",
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": "html_catalog"}],
        }
    )
    courses = [
        Course(
            name=f"Applied Data Analysis {number}",
            url=f"https://catalog.example.test/courses/{number}",
            description=f"{_DESCRIPTION} Example set {number}.",
            provider="Test Provider",
            in_language="en",
            educational_level="Beginner",
            time_required="PT3H",
            keywords=["technology"],
            is_accessible_for_free=True,
        )
        for number in range(3)
    ]

    score, valid = probe._score_courses([*courses, None], provider)

    assert score >= 60
    assert len(valid) == 3


def test_probe_reports_quality_and_hit_rate_separately() -> None:
    root = "https://catalog.example.test"
    urls = [f"{root}/courses/course-{index}" for index in range(3)]
    seed_html = "<html lang='es'><body>" + "".join(
        f'<article class="course-card"><a href="/courses/course-{index}">'
        f"Course {index}</a></article>"
        for index in range(3)
    ) + "</body></html>"
    seed_body = seed_html.encode()
    responses: dict[str, _Response] = {
        f"{root}/catalog": _Response(body=seed_body),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
    }
    for index, url in enumerate(urls):
        if index < 2:
            course = {
                "@context": "https://schema.org",
                "@type": "Course",
                "name": f"Practical Course {index}",
                "description": _DESCRIPTION,
                "url": url,
                "isAccessibleForFree": True,
                "educationalLevel": "Beginner",
                "timeRequired": "PT3H",
                "keywords": ["technology"],
            }
            body = (
                '<script type="application/ld+json">'
                + json.dumps(course)
                + "</script>"
            ).encode()
        else:
            body = (
                b'<main><h1>Courses</h1><a href="/courses/course-0">One</a>'
                b'<a href="/courses/course-1">Two</a></main>'
            )
        responses[url] = _Response(body=body)

    result = probe.probe_site(
        f"{root}/catalog",
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=3,
    )

    assert result["score"] >= 60
    assert result["compatible"] is True
    assert result["attempted_samples"] == 3
    assert result["valid_samples"] == 2
    assert result["extraction_hit_rate"] == pytest.approx(2 / 3, abs=0.01)
    assert result["default_language"] == "es"
    assert result["sample_courses"][0]["in_language"] == "en"


def _course_card_catalog(root: str) -> str:
    cards = []
    for slug, title, summary in (
        (
            "course-one",
            "Applied Data Analysis",
            "A practical curriculum covers data analysis lessons, exercises, assessment, and professional reporting.",
        ),
        (
            "course-two",
            "Foundations of Programming",
            "This training syllabus introduces programming modules, guided practice, coding skills, and a final assessment.",
        ),
        (
            "course-three",
            "Cybersecurity Essentials",
            "The course includes security lessons, threat analysis, hands-on exercises, and a completion assessment.",
        ),
    ):
        cards.append(
            f'<article class="course-card"><h2>{title}</h2>'
            f'<p>{summary}</p><p>Duration: 3 hours · Level: Beginner</p>'
            f'<a href="{root}/courses/{slug}">View course</a></article>'
        )
    return (
        '<header><a href="/courses/menu">Menu course link</a></header>'
        '<nav><a href="/courses/navigation">Navigation course link</a></nav>'
        f"<main>{''.join(cards)}</main>"
    )


def test_course_card_clusters_rank_above_navigation_and_export_unique_hints() -> None:
    root = "https://catalog.example.test"
    soup = Parser.parse_html(_course_card_catalog(root))

    hints = Parser.extract_catalog_cards(soup, f"{root}/catalog")
    links = Parser.extract_catalog_links(soup, f"{root}/catalog")
    poison = CoursehoodGate.parse_page(
        _course_card_catalog(root),
        f"{root}/catalog",
        {"provider": "Test Provider"},
        {"url_include": [r".*"]},
        allow_dom_fallback=True,
    )

    assert len(hints) == 3
    assert all(hint["cluster_verified"] and hint["summary_unique"] for hint in hints)
    assert hints[0]["duration_hint"] == "3 hours"
    assert hints[0]["level_hint"] == "Beginner"
    assert links[:3] == [hint["url"] for hint in hints]
    assert f"{root}/courses/navigation" not in links
    assert poison is None


def test_card_hint_enriches_valid_detail_and_rescues_unique_login_wall() -> None:
    root = "https://catalog.example.test"
    hints = Parser.extract_catalog_cards(
        Parser.parse_html(_course_card_catalog(root)),
        f"{root}/catalog",
    )
    hint = hints[0]
    detail_url = hint["url"]
    detail_html = (
        '<script type="application/ld+json">'
        + json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "Course",
                "name": hint["title"],
                "url": detail_url,
                "isAccessibleForFree": True,
            }
        )
        + "</script>"
    )
    enriched = CoursehoodGate.parse_page(
        detail_html,
        detail_url,
        {"provider": "Test Provider"},
        {"url_include": [r"/courses/"]},
        allow_dom_fallback=True,
        card_hint=hint,
    )
    dom_enriched = CoursehoodGate.parse_page(
        f"<main><h1>{hint['title']}</h1>"
        "<p>Temario con módulos, lecciones y objetivos de aprendizaje.</p></main>",
        detail_url,
        {"provider": "Test Provider"},
        {"url_include": [r"/courses/"]},
        allow_dom_fallback=True,
        card_hint=hint,
    )

    login_rescue = CoursehoodGate.parse_page(
        '<main><h1>Sign in</h1><form><input type="password"></form></main>',
        detail_url,
        {"provider": "Test Provider"},
        {"url_include": [r"/courses/"]},
        allow_dom_fallback=True,
        card_hint=hint,
    )

    assert enriched is not None
    assert enriched[0].description == hint["summary"]
    assert enriched[0].time_required == "PT3H"
    assert enriched[0].educational_level == "Principiante"
    assert dom_enriched is not None
    assert dom_enriched[0].description == hint["summary"]
    assert dom_enriched[0].time_required == "PT3H"
    assert dom_enriched[0].educational_level == "Principiante"
    assert login_rescue is not None
    assert login_rescue[1] == "card_hint"
    assert login_rescue[0].name == hint["title"]
    assert login_rescue[0].description == hint["summary"]


def test_card_hint_does_not_rescue_repeated_boilerplate_or_catalog_pages() -> None:
    root = "https://catalog.example.test"
    html = _course_card_catalog(root).replace(
        "A practical curriculum covers data analysis lessons, exercises, assessment, and professional reporting.",
        "The same introductory course description is repeated for every course in this learning catalog.",
    ).replace(
        "This training syllabus introduces programming modules, guided practice, coding skills, and a final assessment.",
        "The same introductory course description is repeated for every course in this learning catalog.",
    ).replace(
        "The course includes security lessons, threat analysis, hands-on exercises, and a completion assessment.",
        "The same introductory course description is repeated for every course in this learning catalog.",
    )
    hints = Parser.extract_catalog_cards(Parser.parse_html(html), f"{root}/catalog")
    login_html = '<main><h1>Sign in</h1><input type="password"></main>'

    assert len(hints) == 3
    assert all(not hint["summary_unique"] for hint in hints)
    for hint in hints:
        assert CoursehoodGate.parse_page(
            login_html,
            hint["url"],
            {"provider": "Test Provider"},
            {"url_include": [r"/courses/"]},
            allow_dom_fallback=True,
            card_hint=hint,
        ) is None


def test_probe_replaces_failed_candidates_until_sample_size_or_budget() -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/catalog"
    urls = [f"{root}/courses/course-{index}" for index in range(4)]
    cards = "".join(
        f'<article class="course-card"><h2>Course {index}</h2>'
        f'<p>A unique curriculum has lessons, guided exercises, and assessment {index}.</p>'
        f'<a href="{url}">View course</a></article>'
        for index, url in enumerate(urls)
    )
    responses: dict[str, _Response] = {
        seed_url: _Response(body=f"<main>{cards}</main>".encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
        urls[0]: _Response(status=404),
        urls[1]: _Response(
            body=b'<main><h1>Courses</h1><a href="/courses/one">One</a></main>'
        ),
    }
    for index, url in enumerate(urls[2:], start=2):
        body = (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@context": "https://schema.org",
                    "@type": "Course",
                    "name": f"Practical Course {index}",
                    "description": f"{_DESCRIPTION} Module {index} includes assessment.",
                    "url": url,
                    "isAccessibleForFree": True,
                    "educationalLevel": "Beginner",
                    "timeRequired": "PT3H",
                    "keywords": ["technology"],
                }
            )
            + "</script>"
        ).encode()
        responses[url] = _Response(body=body)

    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=2,
    )

    assert result["valid_samples"] == 2
    assert result["attempted_samples"] == 4
    assert result["requests_used"] <= 12


def test_probe_provider_round_trip_runs_suggested_html_driver_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/catalog"
    catalog = _course_card_catalog(root)
    pages = {
        seed_url: catalog,
        f"{root}/robots.txt": "",
        f"{root}/sitemap.xml": "",
    }
    responses: dict[str, _Response] = {
        seed_url: _Response(body=catalog.encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
    }
    for index, slug in enumerate(("course-one", "course-two", "course-three")):
        url = f"{root}/courses/{slug}"
        page = (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@context": "https://schema.org",
                    "@type": "Course",
                    "name": f"Practical Course {index}",
                    "description": f"{_DESCRIPTION} Unit {index} includes assessment.",
                    "url": url,
                    "isAccessibleForFree": True,
                    "educationalLevel": "Beginner",
                    "timeRequired": "PT3H",
                    "keywords": ["technology"],
                }
            )
            + "</script>"
        )
        pages[url] = page
        responses[url] = _Response(body=page.encode())

    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=2,
    )

    assert result["compatible"] is True
    suggested = ProviderDefinition.model_validate(result["suggested_provider"])
    strategy = suggested.strategies[0]
    assert strategy.driver == "html_catalog"
    assert strategy.params["allow_dom_fallback"] is True
    assert strategy.params["seed_urls"][:1] == [seed_url]
    assert strategy.transport == "httpx"

    class _OfflineCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> _OfflineCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            return pages[url]

    monkeypatch.setattr(drivers, "Crawler", _OfflineCrawler)
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=False)
    courses = StrategyRunner({suggested.id: suggested}).run(
        suggested.id,
        adapter,
        suggested.base_url,
    )

    assert len(courses) >= result["sample_count"]
    assert {
        course["canonical_url"] for course in result["sample_courses"]
    }.issubset({course.canonical_url for course in courses})


def _jsonld_course_page(url: str, title: str, description: str) -> str:
    course = {
        "@context": "https://schema.org",
        "@type": "Course",
        "name": title,
        "description": description,
        "url": url,
        "isAccessibleForFree": True,
        "inLanguage": "en",
    }
    return (
        '<script type="application/ld+json">'
        + json.dumps(course)
        + "</script>"
    )


def test_probe_escalates_to_browser_after_four_empty_static_samples_and_uses_itemlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://spa.example.test"
    seed_url = f"{root}/catalog"
    course_urls = [f"{root}/courses/course-{index}" for index in range(4)]
    static_seed = "<main>" + "".join(
        f'<article class="course-card"><a href="{url}">Course {index}</a></article>'
        for index, url in enumerate(course_urls)
    ) + "</main>"
    itemlist = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": index + 1,
                "item": {
                    "@type": "Course",
                    "name": f"Practical Course {index}",
                    "description": f"{_DESCRIPTION} Module {index} includes assessment.",
                    "url": url,
                    "isAccessibleForFree": True,
                    "inLanguage": "en",
                },
            }
            for index, url in enumerate(course_urls)
        ],
    }
    rendered_seed = (
        '<script type="application/ld+json">'
        + json.dumps(itemlist)
        + "</script>"
    )
    responses: dict[str, _Response] = {
        seed_url: _Response(body=static_seed.encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
        **{url: _Response(body=b"<main>Loading course...</main>") for url in course_urls},
    }
    crawler_options: list[dict[str, Any]] = []

    class _OfflineBrowser:
        def __init__(self, **kwargs: Any) -> None:
            crawler_options.append(kwargs)

        def __enter__(self) -> _OfflineBrowser:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            assert url == seed_url
            return rendered_seed

    monkeypatch.setattr(probe, "Crawler", _OfflineBrowser)
    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        try_browser=True,
        sample_size=4,
    )

    assert result["compatible"] is True
    assert result["valid_samples"] == 4
    assert result["attempted_samples"] == 4
    assert result["requests_used"] == 7
    assert crawler_options[0]["max_requests"] == 5
    assert result["requests_used"] + crawler_options[0]["max_requests"] == 12
    assert any(
        strategy["transport"] == "browser" and strategy["sample_count"] == 4
        for strategy in result["strategies_evaluated"]
    )
    suggested = ProviderDefinition.model_validate(result["suggested_provider"])
    assert suggested.strategies[0].driver == "jsonld_itemlist"

    static_itemlist_html = (
        '<script type="application/ld+json">'
        + json.dumps(itemlist)
        + "</script>"
    )
    static_itemlist_responses = {
        seed_url: _Response(body=static_itemlist_html.encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
    }
    static_itemlist_result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(static_itemlist_responses),
        sample_size=4,
    )
    static_itemlist_provider = ProviderDefinition.model_validate(
        static_itemlist_result["suggested_provider"]
    )
    assert static_itemlist_result["compatible"] is True
    assert static_itemlist_provider.strategies[0].driver == "jsonld_itemlist"

    round_trip_pages = {
        seed_url: rendered_seed,
        **{
            url: _jsonld_course_page(
                url,
                f"Practical Course {index}",
                f"{_DESCRIPTION} Module {index} includes assessment.",
            )
            for index, url in enumerate(course_urls)
        },
    }

    class _OfflineRoundTripCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> _OfflineRoundTripCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            return round_trip_pages[url]

    monkeypatch.setattr(drivers, "Crawler", _OfflineRoundTripCrawler)
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=False)
    courses = StrategyRunner({suggested.id: suggested}).run(
        suggested.id,
        adapter,
        suggested.base_url,
    )
    assert len(courses) == 4


def test_root_slug_catalog_round_trips_through_suggested_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/"
    course_urls = [
        f"{root}/grant-writing-101",
        f"{root}/nonprofit-budgeting",
    ]
    seed_html = "<main>" + "".join(
        f'<article class="course-card"><a href="{url}">Course {index}</a></article>'
        for index, url in enumerate(course_urls)
    ) + "</main>"
    pages = {
        seed_url: seed_html,
        **{
            url: _jsonld_course_page(
                url,
                f"Practical Course {index}",
                f"{_DESCRIPTION} Unit {index} covers a unique assessment.",
            )
            for index, url in enumerate(course_urls)
        },
    }
    responses = {
        url: _Response(body=html.encode())
        for url, html in pages.items()
    }
    responses[f"{root}/robots.txt"] = _Response(status=404)
    responses[f"{root}/sitemap.xml"] = _Response(status=404)
    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=2,
    )

    assert result["compatible"] is True
    suggested = ProviderDefinition.model_validate(result["suggested_provider"])
    strategy = suggested.strategies[0]
    assert strategy.driver == "html_catalog"
    assert len(strategy.params["url_include"]) == 2
    assert all(
        any(re.search(pattern, url) for pattern in strategy.params["url_include"])
        for url in course_urls
    )

    class _OfflineCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> _OfflineCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            return pages[url]

    monkeypatch.setattr(drivers, "Crawler", _OfflineCrawler)
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=False)
    courses = StrategyRunner({suggested.id: suggested}).run(
        suggested.id,
        adapter,
        suggested.base_url,
    )

    assert {
        course["canonical_url"] for course in result["sample_courses"]
    }.issubset({course.canonical_url for course in courses})


def test_sitemap_courses_survive_auxiliary_403_and_suggest_sitemap_html_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/search/"
    sitemap_url = f"{root}/sitemap.xml"
    course_urls = [
        f"{root}/courses/course-{index}"
        for index in range(2)
    ]
    sitemap = (
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>{url}</loc></url>" for url in course_urls)
        + "</urlset>"
    )
    course_pages = {
        url: (
            '<html lang="en"><head><meta name="description" content="'
            + (
                "A free course curriculum includes structured lessons, learning "
                f"modules, guided practice, and a final assessment for learner {index}."
            )
            + '"></head><main><h1>Practical Course '
            + str(index)
            + "</h1><p>Course content includes a curriculum, lessons, assessment, "
            "and free learning resources.</p></main></html>"
        )
        for index, url in enumerate(course_urls)
    }
    responses: dict[str, _Response] = {
        seed_url: _Response(body=b"<main>Search courses</main>"),
        f"{root}/robots.txt": _Response(
            status=403,
            headers={"server": "cloudflare", "cf-mitigated": "challenge"},
            body=b"challenge-platform",
        ),
        sitemap_url: _Response(body=sitemap.encode()),
        **{
            url: _Response(body=html.encode())
            for url, html in course_pages.items()
        },
    }
    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=2,
    )

    assert result["compatible"] is True
    assert result["waf"]["waf_detected"] is False
    suggested = ProviderDefinition.model_validate(result["suggested_provider"])
    assert suggested.strategies[0].driver == "sitemap_html"
    assert suggested.strategies[0].params["sitemap_urls"] == [sitemap_url]

    class _OfflineCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> _OfflineCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            if url.endswith("/robots.txt"):
                return ""
            return course_pages[url]

        def get_bytes(self, url: str, **kwargs: Any) -> bytes:
            del kwargs
            assert url == sitemap_url
            return sitemap.encode()

    monkeypatch.setattr(drivers, "Crawler", _OfflineCrawler)
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=False)
    courses = StrategyRunner({suggested.id: suggested}).run(
        suggested.id,
        adapter,
        suggested.base_url,
    )

    assert len(courses) == 2


def test_probe_four_valid_samples_have_a_minimum_quality_score() -> None:
    root = "https://catalog.example.test"
    seed_url = f"{root}/catalog"
    course_urls = [f"{root}/courses/course-{index}" for index in range(4)]
    seed_html = "<main>" + "".join(
        f'<a href="{url}">Course {index}</a>'
        for index, url in enumerate(course_urls)
    ) + "</main>"
    duplicate_description = (
        "A practical curriculum covers lessons and modules with a guided "
        "assessment for learners in this free course."
    )
    responses: dict[str, _Response] = {
        seed_url: _Response(body=seed_html.encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
        **{
            url: _Response(
                body=_jsonld_course_page(
                    url,
                    f"Practical Course {index}",
                    duplicate_description,
                ).encode()
            )
            for index, url in enumerate(course_urls)
        },
    }

    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=4,
    )

    assert result["valid_samples"] == 4
    assert result["score"] >= 65
    assert result["compatible"] is True


def test_probe_does_not_count_identical_dom_pages_as_distinct_samples() -> None:
    root = "https://campus.example.test"
    seed_url = f"{root}/course/index.php"
    course_urls = [
        f"{root}/course/info.php?id={index}"
        for index in range(1, 5)
    ]
    seed_html = "<main>" + "".join(
        f'<a href="{url}">Course {index}</a>'
        for index, url in enumerate(course_urls)
    ) + "</main>"
    duplicate_page = (
        "<html lang='en'><main><h1>Community Learning Foundations</h1>"
        "<p>This course introduces practical learning through guided lessons, "
        "structured activities, group reflection, and a final assessment "
        "for participants.</p></main></html>"
    )
    responses = {
        seed_url: _Response(body=seed_html.encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
        **{
            url: _Response(body=duplicate_page.encode())
            for url in course_urls
        },
    }

    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=4,
    )

    assert result["attempted_samples"] == 4
    assert result["valid_samples"] == 0
    assert result["compatible"] is False


def test_course_text_language_overrides_english_lms_interface() -> None:
    html = """
    <html lang="en"><head>
      <meta property="og:title" content="Curso de alfabetización digital">
      <meta property="og:description" content="Aprende los módulos del curso. Este curso ofrece lecciones para estudiantes que completan actividades y una evaluación para obtener certificado.">
    </head><body><main><h1>Curso de alfabetización digital</h1></main></body></html>
    """

    assert extract_page_language(html, "https://campus.example.test/course/info.php?id=12") == "es"


def test_generic_lms_heading_uses_real_title_and_adjacent_metadata() -> None:
    html = """
    <html lang="en"><head>
      <title>Practical Project Planning | Learning Campus</title>
      <meta name="description" content="A practical curriculum introduces planning methods, guided lessons, applied exercises, and a final assessment for learners.">
    </head><body><div id="region-main">
      <h1>Activity info</h1>
      <h3>Duration</h3><div>3 weeks</div>
      <h3>Level</h3><div>Intermediate</div>
    </div></body></html>
    """
    parsed = CoursehoodGate.parse_page(
        html,
        "https://campus.example.test/course/info.php?id=12",
        {"provider": "Learning Campus"},
        {"url_include": [r"/course/info\.php\?id="]},
        allow_dom_fallback=True,
    )

    assert parsed is not None
    course, _ = parsed
    assert course.name == "Practical Project Planning"
    assert course.time_required == "P3W"
    assert course.educational_level == "Intermedio"


def test_public_enrol_summary_is_not_rejected_for_side_login_form() -> None:
    html = """
    <html lang="en"><body>
      <div id="region-main">
        <h1>Community Health Foundations</h1>
        <p>This course introduces community health practice through structured lessons,
        practical activities, guided reflection, and a final assessment for learners.</p>
      </div>
      <form><label>Sign in</label><input type="password"></form>
    </body></html>
    """
    parsed = CoursehoodGate.parse_page(
        html,
        "https://campus.example.test/enrol/index.php?id=23",
        {"provider": "Learning Campus"},
        {"url_include": [r"/enrol/index\.php\?id="]},
        allow_dom_fallback=True,
    )

    assert parsed is not None
    assert parsed[0].name == "Community Health Foundations"


def test_json_catalog_urls_keep_only_same_origin_course_links() -> None:
    urls = extract_json_catalog_urls(
        [
            (
                "https://catalog.example.test/ajax",
                json.dumps(
                    {
                        "courses": [
                            {
                                "title": "Course",
                                "course_url": "/course/view.php?id=4&session=synthetic",
                            },
                            {"title": "External", "url": "https://other.example/course"},
                            {"title": "Root", "url": "/"},
                        ]
                    }
                ),
            )
        ],
        "https://catalog.example.test/course/index.php",
    )

    assert urls == ["https://catalog.example.test/course/view.php?id=4"]


def test_moodle_info_fallback_round_trips_through_suggested_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://campus.example.test"
    seed_url = f"{root}/course/index.php"
    view_url = f"{root}/course/view.php?id=42"
    second_view_url = f"{root}/course/view.php?id=43"
    info_url = f"{root}/course/info.php?id=42"
    second_info_url = f"{root}/course/info.php?id=43"
    description = (
        "A practical curriculum introduces planning methods, guided lessons, "
        "applied exercises, and a final assessment for learners."
    )
    seed_html = (
        f'<main><a href="{view_url}">Course details</a>'
        f'<a href="{second_view_url}">Second course</a></main>'
    )
    login_html = '<html><form><input type="password"></form><p>Please log in.</p></html>'
    info_html = f"""
    <html lang="en"><head>
      <title>Practical Planning | Learning Campus</title>
    </head><body><div id="region-main">
      <h1>Activity info</h1><p>{description}</p>
      <h3>Duration</h3><div>3 weeks</div>
    </div></body></html>
    """
    second_description = (
        "Community planning teaches local organizers to identify shared needs, "
        "build action plans, coordinate volunteers, and evaluate outcomes."
    )
    second_info_html = (
        info_html.replace("Practical Planning", "Community Planning")
        .replace(description, second_description)
    )
    requests: list[str] = []

    responses = {
        seed_url: _Response(body=seed_html.encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
        view_url: _Response(body=login_html.encode()),
        info_url: _Response(body=info_html.encode()),
        second_info_url: _Response(body=second_info_html.encode()),
    }

    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses, requests),
        sample_size=2,
    )

    assert result["compatible"] is True
    assert result["valid_samples"] == 2
    assert result["attempted_samples"] == 2
    assert view_url in requests
    assert second_view_url not in requests
    assert second_info_url in requests
    suggested = ProviderDefinition.model_validate(result["suggested_provider"])
    assert suggested.strategies[0].driver == "html_catalog"
    assert r"/course/info\.php\?id=" in suggested.strategies[0].params["url_include"]
    assert suggested.strategies[0].params["max_pages"] >= 250
    assert suggested.strategies[0].params["course_info_fallback_hosts"] == [
        "campus.example.test"
    ]

    class _OfflineCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> _OfflineCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            if url == seed_url:
                return seed_html
            if url == info_url:
                return info_html
            if url == second_info_url:
                return second_info_html
            if url in {view_url, second_view_url}:
                raise AssertionError("Learned info.php route must skip view.php")
            raise AssertionError("Unexpected offline URL")

    monkeypatch.setattr(drivers, "Crawler", _OfflineCrawler)
    suggested_params = dict(suggested.strategies[0].params)
    suggested_params["seed_urls"] = [seed_url]
    suggested = suggested.model_copy(
        update={
            "strategies": [
                suggested.strategies[0].model_copy(update={"params": suggested_params})
            ]
        }
    )
    adapter = type(
        "Adapter",
        (),
        {"url_error_count": 0, "enumeration_complete": False},
    )()
    courses = StrategyRunner({suggested.id: suggested}).run(
        suggested.id,
        adapter,
        seed_url,
    )

    assert {course.canonical_url for course in courses} == {
        info_url,
        second_info_url,
    }
    assert {course.name for course in courses} == {
        "Practical Planning",
        "Community Planning",
    }


def test_probe_stops_discovery_when_global_deadline_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_url = "https://catalog.example.test/catalog"
    seed_html = (
        '<main><a href="/training/one">One</a>'
        '<a href="/training/two">Two</a></main>'
    )
    clock = [0.0]
    requested_urls: list[str] = []

    def fake_fetch(
        _client: Any,
        url: str,
        **options: Any,
    ) -> tuple[int, dict[str, str], bytes, str]:
        requested_urls.append(url)
        options["request_count"][0] += 1
        clock[0] = 1.0
        return 200, {}, seed_html.encode(), url

    monkeypatch.setattr(probe.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(probe, "_fetch_bounded", fake_fetch)

    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory({}),
        try_browser=True,
        deadline_seconds=0.5,
    )

    assert requested_urls == [seed_url]
    assert result["requests_used"] == 1
    assert result["attempted_samples"] == 0
    assert result["compatible"] is False


def test_probe_visits_category_hubs_from_moodle_index_before_sampling() -> None:
    root = "https://campus.example.test"
    seed_url = f"{root}/course/index.php"
    category_urls = [
        f"{seed_url}?categoryid=2",
        f"{seed_url}?categoryid=3",
    ]
    course_urls = [
        f"{root}/course/view.php?id=42",
        f"{root}/course/view.php?id=43",
    ]
    seed_html = "<main>" + "".join(
        f'<a href="{url}">Category {index}</a>'
        for index, url in enumerate(category_urls)
    ) + "</main>"
    nested_category_url = f"{seed_url}?categoryid=85"
    category_pages = {
        category_urls[0]: f'<main><a href="{nested_category_url}">Subcategory</a></main>',
        category_urls[1]: "<main><p>No courses in this category.</p></main>",
        nested_category_url: "<main>"
        + "".join(
            f'<article class="coursebox"><a href="{url}">Course {index}</a></article>'
            for index, url in enumerate(course_urls)
        )
        + "</main>",
    }
    description = (
        "A practical curriculum introduces guided lessons, applied exercises, "
        "learning objectives, and an assessment for participants."
    )
    responses = {
        seed_url: _Response(body=seed_html.encode()),
        **{
            url: _Response(body=html.encode())
            for url, html in category_pages.items()
        },
        **{
            url: _Response(
                body=_jsonld_course_page(
                    url,
                    f"Practical Course {index}",
                    f"{description} Module {index} covers a distinct topic.",
                ).encode()
            )
            for index, url in enumerate(course_urls)
        },
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
    }
    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=2,
    )

    assert result["valid_samples"] == 2
    assert result["compatible"] is True
    assert all(url in {candidate["url"] for candidate in result["discovery_candidates"]}
               for url in course_urls)


def test_crawler_browser_subresources_do_not_consume_document_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crawler = Crawler(render=True, max_requests=1, delay=0)
    main_frame = object()
    handler: dict[str, Any] = {}
    page = SimpleNamespace(
        main_frame=main_frame,
        url="https://catalog.example.test/catalog",
        content=Mock(return_value="<html><body>Static</body></html>"),
        close=Mock(),
        on=Mock(),
    )
    context = SimpleNamespace(new_page=Mock(return_value=page))

    class _Request:
        def __init__(self, resource_type: str, is_navigation: bool = False) -> None:
            self.url = "https://catalog.example.test/catalog"
            self.resource_type = resource_type
            self.frame = main_frame
            self.redirected_from = None
            self._is_navigation = is_navigation

        def is_navigation_request(self) -> bool:
            return self._is_navigation

    class _Route:
        def __init__(self, request: _Request) -> None:
            self.request = request
            self.aborted = False
            self.continued = False

        def abort(self) -> None:
            self.aborted = True

        def continue_(self) -> None:
            self.continued = True

    routes: list[_Route] = []

    def navigate(*args: Any, **kwargs: Any) -> SimpleNamespace:
        del args, kwargs
        requests = [_Request("document", True)] + [
            _Request("script") for _ in range(81)
        ]
        for request in requests:
            route = _Route(request)
            routes.append(route)
            handler["route"](route)
        return SimpleNamespace(status=200, headers={})

    page.goto = Mock(side_effect=navigate)
    page.route = Mock(side_effect=lambda pattern, callback: handler.update(route=callback))

    monkeypatch.setattr(
        crawler,
        "_browser_pins_for",
        lambda url, hosts: {"catalog.example.test": ("93.184.216.34",)},
    )
    monkeypatch.setattr(crawler, "_validate_safe_url", lambda *args, **kwargs: None)

    def ensure_context(host_pins: dict[str, tuple[str, ...]]) -> Any:
        crawler._browser_host_pins = host_pins
        return context

    monkeypatch.setattr(crawler, "_ensure_browser_context", ensure_context)
    with crawler.open_page("https://catalog.example.test/catalog"):
        pass

    assert crawler._browser_request_count == 1
    assert sum(route.continued for route in routes) == 81
    assert sum(route.aborted for route in routes) == 1
    page.close.assert_called_once()


def test_crawler_hydrates_dynamic_catalog_without_waiting_on_static_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crawler = Crawler(render=True, max_requests=1, delay=0)
    state = {"hydrated": False}
    initial_html = (
        '<html><div id="region-main"></div><script src="/amd/src/require.js">'
        "</script><script>M.cfg = {};</script><main>"
        + "".join(
            '<article class="course-card">'
            f'<a href="/course/index.php?categoryid={index}">Category</a>'
            "</article>"
            for index in range(4)
        )
        + "</main></html>"
    )
    hydrated_html = (
        '<html><main><a href="/course/view.php?id=1">One</a>'
        '<a href="/course/view.php?id=2">Two</a>'
        '<a href="/course/view.php?id=3">Three</a></main></html>'
    )
    page = Mock()
    page.main_frame = object()
    page.url = "https://catalog.example.test/course/index.php"
    page.content.side_effect = lambda: hydrated_html if state["hydrated"] else initial_html
    page.wait_for_timeout.side_effect = lambda _milliseconds: state.update(hydrated=True)
    handlers: dict[str, Any] = {}

    def navigate(*args: Any, **kwargs: Any) -> SimpleNamespace:
        del args, kwargs
        response = SimpleNamespace(
            request=SimpleNamespace(resource_type="xhr"),
            url="https://catalog.example.test/ajax/catalog",
            headers={
                "content-type": "application/json",
                "content-length": "53",
            },
            body=lambda: b'{"courses":[{"url":"/course/view.php?id=4"}]}',
        )
        handlers["response"](response)
        return SimpleNamespace(status=200, headers={})

    page.goto.side_effect = navigate
    page.route = Mock()
    page.on.side_effect = lambda event, callback: handlers.update({event: callback})
    page.close = Mock()
    context = SimpleNamespace(new_page=Mock(return_value=page))

    monkeypatch.setattr(
        crawler,
        "_browser_pins_for",
        lambda url, hosts: {"catalog.example.test": ("93.184.216.34",)},
    )
    monkeypatch.setattr(crawler, "_validate_safe_url", lambda *args, **kwargs: None)

    def ensure_context(host_pins: dict[str, tuple[str, ...]]) -> Any:
        crawler._browser_host_pins = host_pins
        return context

    monkeypatch.setattr(crawler, "_ensure_browser_context", ensure_context)

    html = crawler.get(
        "https://catalog.example.test/course/index.php",
        render=True,
        allowed_hosts={"catalog.example.test"},
    )

    assert "/course/view.php?id=3" in html
    page.wait_for_timeout.assert_called_once_with(200)
    assert crawler.drain_browser_json_responses() == [
        (
            "https://catalog.example.test/ajax/catalog",
            '{"courses":[{"url":"/course/view.php?id=4"}]}',
        )
    ]

    static_crawler = Crawler(render=True, max_requests=1, delay=0)
    static_page = Mock()
    static_page.main_frame = object()
    static_page.url = "https://catalog.example.test/catalog"
    static_page.content.return_value = (
        '<main><a href="/courses/one">One</a>'
        '<a href="/courses/two">Two</a><a href="/courses/three">Three</a></main>'
    )
    static_page.goto.return_value = SimpleNamespace(status=200, headers={})
    static_page.close = Mock()
    static_context = SimpleNamespace(new_page=Mock(return_value=static_page))
    monkeypatch.setattr(
        static_crawler,
        "_browser_pins_for",
        lambda url, hosts: {"catalog.example.test": ("93.184.216.34",)},
    )
    monkeypatch.setattr(
        static_crawler,
        "_validate_safe_url",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        static_crawler,
        "_ensure_browser_context",
        lambda _pins: static_context,
    )
    static_crawler.get(
        "https://catalog.example.test/catalog",
        render=True,
        allowed_hosts={"catalog.example.test"},
    )
    static_page.wait_for_timeout.assert_not_called()


def test_crawler_caps_browser_navigation_to_absolute_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    crawler = Crawler(
        render=True,
        timeout=10,
        max_request_duration=20,
        max_requests=1,
        delay=0,
        deadline=1.5,
    )
    page = Mock()
    page.main_frame = object()
    page.url = "https://catalog.example.test/catalog"
    page.close = Mock()
    page.goto.side_effect = lambda *args, **kwargs: (
        clock.__setitem__(0, 1.6),
        SimpleNamespace(status=200, headers={}),
    )[1]
    context = SimpleNamespace(new_page=Mock(return_value=page))

    monkeypatch.setattr(crawler_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        crawler,
        "_browser_pins_for",
        lambda _url, _hosts: {"catalog.example.test": ("93.184.216.34",)},
    )
    monkeypatch.setattr(crawler, "_validate_safe_url", lambda *args, **kwargs: None)
    monkeypatch.setattr(crawler, "_ensure_browser_context", lambda _pins: context)

    with pytest.raises(NetworkError, match="time budget"):
        with crawler.open_page(
            "https://catalog.example.test/catalog",
            allowed_hosts={"catalog.example.test"},
        ):
            pass

    assert page.goto.call_args.kwargs["timeout"] == 1500
    page.close.assert_called_once()


@pytest.mark.parametrize(
    ("driver_name", "limit"),
    [
        ("sitemap_html", 0),
        ("sitemap_html", 3),
        ("jsonld_itemlist", 0),
        ("jsonld_itemlist", 3),
    ],
)
def test_generic_drivers_mark_clean_exact_page_cap_complete(
    monkeypatch: pytest.MonkeyPatch,
    driver_name: str,
    limit: int,
) -> None:
    seed_url = "https://catalog.example.test/catalog"
    sitemap_url = "https://catalog.example.test/sitemap.xml"
    course_urls = [
        f"https://catalog.example.test/courses/{index}"
        for index in (1, 2)
    ]
    description = (
        "A practical curriculum with structured lessons, guided exercises, "
        "and resources for independent learners."
    )
    course_pages = {
        url: (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@context": "https://schema.org",
                    "@type": "Course",
                    "name": f"Course {index}",
                    "description": description,
                    "url": url,
                    "inLanguage": "en",
                }
            )
            + "</script>"
        )
        for index, url in enumerate(course_urls, start=1)
    }
    itemlist = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "item": {
                    "@type": "Course",
                    "name": f"Course {index}",
                    "description": description,
                    "url": url,
                    "inLanguage": "en",
                },
            }
            for index, url in enumerate(course_urls, start=1)
        ],
    }
    seed_html = (
        '<script type="application/ld+json">'
        + json.dumps(itemlist)
        + "</script>"
    )
    sitemap_xml = (
        "<urlset>"
        + "".join(f"<url><loc>{url}</loc></url>" for url in course_urls)
        + "</urlset>"
    ).encode()

    class MemoryCrawler:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> MemoryCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def _validate_safe_url(
            self,
            url: str,
            *args: Any,
            **kwargs: Any,
        ) -> None:
            del args, kwargs
            assert urlsplit(url).hostname == "catalog.example.test"

        def get(self, url: str, **kwargs: Any) -> str:
            del kwargs
            if url == seed_url:
                return seed_html
            return course_pages[url]

        def get_bytes(self, url: str, **kwargs: Any) -> bytes:
            del kwargs
            assert url == sitemap_url
            return sitemap_xml

    monkeypatch.setattr(drivers, "Crawler", MemoryCrawler)
    params: dict[str, Any] = {
        "url_include": [r"/courses/"],
        "max_pages": 2,
    }
    if driver_name == "sitemap_html":
        params["sitemap_urls"] = [sitemap_url]
    else:
        params["seed_urls"] = [seed_url]
    provider = ProviderDefinition.model_validate(
        {
            "id": "test_catalog",
            "name": "Test Catalog",
            "base_url": seed_url,
            "allowed_hosts": ["catalog.example.test"],
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": driver_name, "params": params}],
        }
    )
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=False)

    courses = list(
        drivers.run_driver(
            driver_name,
            adapter,
            seed_url,
            provider,
            params,
            limit=limit,
            enable_modules=False,
        )
    )

    assert len(courses) == 2
    assert adapter.url_error_count == 0
    assert adapter.enumeration_complete is True



def test_stage3_r1_nav_links_do_not_shadow_main_cards_and_hidden_nav_headings_ignored() -> None:
    html = """
    <html lang="en">
      <head>
        <meta name="description" content="Global learning platform empowering developers around the world for free.">
      </head>
      <body>
        <header>
          <nav role="navigation">
            <h2 class="visually-hidden">Main navigation</h2>
            <a href="/learn/html-fundamentals">HTML</a>
            <a href="/learn/css-architecture">CSS</a>
          </nav>
        </header>
        <main>
          <article class="course-card">
            <a href="/learn/html-fundamentals"><h3>HTML Fundamentals</h3></a>
            <p>Master semantic markup, accessibility landmarks, and forms through structured lessons.</p>
          </article>
          <article class="course-card">
            <a href="/learn/css-architecture"><h3>CSS Architecture</h3></a>
            <p>Build resilient layouts with Grid, Flexbox, cascade layers, and responsive modules.</p>
          </article>
        </main>
      </body>
    </html>
    """
    soup = Parser.parse_html(html)
    links = Parser.extract_catalog_links(
        soup, "https://academy.example.test/learn"
    )
    assert "https://academy.example.test/learn/html-fundamentals" in links
    assert "https://academy.example.test/learn/css-architecture" in links

    detail_html = """
    <html lang="en">
      <head>
        <meta name="description" content="Global learning platform empowering developers around the world for free.">
      </head>
      <body>
        <nav role="navigation"><h2 class="visually-hidden">Breadcrumb</h2></nav>
        <h1 class="page-title">Distributed Systems Engineering</h1>
        <main>
          <p>This work is licensed under a Creative Commons Attribution 4.0 International License.</p>
          <h2>Syllabus</h2>
          <p>Distributed Systems Engineering explores consensus protocols, fault tolerance, replication lessons, and practical module assessments for software engineers.</p>
        </main>
      </body>
    </html>
    """
    parsed = CoursehoodGate.parse_page(
        detail_html,
        "https://academy.example.test/astronomy/cs-410",
        {"provider": "Example University", "in_language": "en"},
        {
            "url_include": [
                r"^https://academy\.example\.test/[a-zA-Z0-9_-]{2,64}/[a-zA-Z]{2,8}-[0-9]{2,4}"
            ]
        },
        allow_dom_fallback=True,
    )
    assert parsed is not None
    course, _ = parsed
    assert course.name == "Distributed Systems Engineering"
    assert "consensus protocols" in (course.description or "")
    assert "Creative Commons" not in (course.description or "")


def test_stage3_r1_probe_autodetects_openedx_courses_api_on_spa_shell() -> None:
    root = "https://edx-spa.example.test"
    seed_url = f"{root}/"
    spa_html = (
        '<!doctype html><html lang="es"><body><div id="root"></div>'
        '<script type="application/json">{"app":"mfe"}</script></body></html>'
    )
    api_list = {
        "pagination": {"count": 2},
        "results": [
            {
                "course_id": "course-v1:Uni+DS101+2027",
                "name": "Ciencia de Datos Aplicada",
                "org": "Uni",
                "number": "DS101",
                "short_description": (
                    "Curso práctico de análisis exploratorio, modelado estadístico "
                    "y visualización de datos con ejercicios guiados."
                ),
                "media": {
                    "image": {
                        "raw": "/asset-v1:Uni+DS101+2027+type@asset+block@cover.png"
                    }
                },
            },
            {
                "course_id": "course-v1:Uni+AI202+2027",
                "name": "Redes Neuronales Profundas",
                "org": "Uni",
                "number": "AI202",
                "short_description": (
                    "Fundamentos de aprendizaje profundo, arquitecturas "
                    "convolucionales y evaluación práctica con proyectos abiertos."
                ),
                "media": {
                    "image": {
                        "raw": "/asset-v1:Uni+AI202+2027+type@asset+block@cover2.png"
                    }
                },
            },
        ],
    }
    responses = {
        seed_url: _Response(body=spa_html.encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
        f"{root}/api/courses/v1/courses/?page_size=20": _Response(
            headers={"content-type": "application/json"},
            body=json.dumps(api_list).encode(),
        ),
    }
    base_factory = _client_factory(responses)

    class _ClosingClientProxy:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self._closed = False

        def __enter__(self) -> _ClosingClientProxy:
            self._inner.__enter__()
            return self

        def __exit__(self, *args: object) -> Any:
            self._closed = True
            return self._inner.__exit__(*args)

        def stream(self, *args: Any, **kwargs: Any) -> Any:
            if self._closed:
                raise RuntimeError(
                    "Cannot send a request, as the client has been closed."
                )
            return self._inner.stream(*args, **kwargs)

    def strict_closing_factory(**kwargs: Any) -> Any:
        return _ClosingClientProxy(base_factory(**kwargs))

    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=strict_closing_factory,
        sample_size=4,
    )
    assert result["compatible"] is True
    assert result["valid_samples"] == 2
    suggested = ProviderDefinition.model_validate(result["suggested_provider"])
    assert suggested.strategies[0].driver == "openedx_courses_api"



def test_stage3_r2_pre_h1_banner_and_series_meta_do_not_hide_course_summary() -> None:
    html = """
    <html lang="de">
      <head>
        <meta name="description" content="Das Digitalkolleg bietet kostenlose digitale Workshops für Jugendliche rund um Zukunftsthemen.">
      </head>
      <body>
        <main>
          <p>get access to the augmented documentation experience across all chapters</p>
          <h1>Digitalkolleg: Gamedesign Grundlagen</h1>
          <p>Im Kurs Gamedesign Grundlagen entwickeln Teilnehmende eigene Spielmechaniken, Level-Architekturen und interaktive Prototypen mit strukturierten Übungen.</p>
          <p>Alle Lektionen schließen mit einem Quiz und einem Zertifikat ab.</p>
        </main>
      </body>
    </html>
    """
    enriched = enrich_course_candidate_from_html(
        {
            "name": "Digitalkolleg: Gamedesign Grundlagen",
            "description": "Das Digitalkolleg bietet kostenlose digitale Workshops für Jugendliche rund um Zukunftsthemen.",
            "url": "https://academy.example.test/learn/gamedesign-101",
        },
        html,
        "https://academy.example.test/learn/gamedesign-101",
    )
    assert "Spielmechaniken" in (enriched.get("description") or "")
    assert "augmented documentation" not in (enriched.get("description") or "")


def test_stage3_r2_suggested_include_handles_courseid_and_academic_dept_codes() -> None:
    courseid_patterns = probe._suggested_include(
        [
            "https://portal.example.test/lms/course_details.php?courseid=700",
            "https://portal.example.test/lms/course_details.php?courseid=590",
        ]
    )
    assert courseid_patterns
    assert any(
        re.search(
            pat,
            "https://portal.example.test/lms/course_details.php?courseid=700",
        )
        for pat in courseid_patterns
    )

    dept_patterns = probe._suggested_include(
        [
            "https://ocw.example.test/astronomy/astr-160",
            "https://ocw.example.test/american-studies/amst-246",
        ]
    )
    assert dept_patterns
    assert any(
        re.search(pat, "https://ocw.example.test/astronomy/astr-160")
        for pat in dept_patterns
    )



def test_stage3_r3_subheading_after_short_cta_fragment_reads_real_course_paragraphs() -> None:
    html = """
    <html lang="en">
      <head>
        <meta name="description" content="We are on a journey to advance open source artificial intelligence across the community.">
      </head>
      <body>
        <main>
          <h1>LLM Course</h1>
          <p>and get access to the augmented documentation experience</p>
          <p>to get started</p>
          <h1>Introduction</h1>
          <h2>Welcome to the Course</h2>
          <p>This course will teach you about large language models (LLMs) and natural language processing with hands-on exercises and module assessments.</p>
          <p>Learners build practical transformer pipelines and earn a certificate upon completion.</p>
        </main>
      </body>
    </html>
    """
    enriched = enrich_course_candidate_from_html(
        {
            "name": "LLM Course",
            "description": "We are on a journey to advance open source artificial intelligence across the community.",
            "url": "https://academy.example.test/learn/llm-course",
        },
        html,
        "https://academy.example.test/learn/llm-course",
    )
    desc = enriched.get("description") or ""
    assert "large language models" in desc
    assert "augmented documentation" not in desc


def test_stage3_r3_series_blurb_promotes_course_specific_second_paragraph() -> None:
    html = """
    <html lang="de">
      <body>
        <main>
          <h1>Digitalkolleg: KI-Einsteiger Dienstag</h1>
          <p>Du bist ein Digital Native und willst wissen, wie du die Digitale Zukunft selbst gestalten kannst? Das Digitalkolleg bietet Jugendlichen kostenlose Einblicke in moderne Technologien und digitale Kompetenzen mit spannenden Praxisprojekten.</p>
          <p>Der KI-Einsteiger Kurs richtet sich an Jugendliche ab 13 Jahren, die neuronale Netze, maschinelles Lernen und praktische Übungen mit Zertifikat kennenlernen möchten.</p>
        </main>
      </body>
    </html>
    """
    enriched = enrich_course_candidate_from_html(
        {
            "name": "Digitalkolleg: KI-Einsteiger Dienstag",
            "url": "https://academy.example.test/learn/dk2627-ki-einsteiger",
        },
        html,
        "https://academy.example.test/learn/dk2627-ki-einsteiger",
    )
    built = CoursehoodGate.make_course(
        enriched,
        "https://academy.example.test/learn/dk2627-ki-einsteiger",
        {"provider": "Example Academy", "in_language": "de"},
    )
    assert built is not None
    assert "KI-Einsteiger Kurs" in (built.description or "")


def test_stage3_r3_probe_diversifies_cohort_slugs_and_prioritizes_course_routes_over_generic_cards() -> None:
    root = "https://catalog-r3.example.test"
    seed_url = f"{root}/learn"
    seed_html = """
    <html lang="en"><body><main>
      <div class="card"><a href="/products"><h3>Products</h3></a><p>Explore enterprise products and tools.</p></div>
      <div class="card"><a href="/videos"><h3>Videos</h3></a><p>Watch short promotional product clips.</p></div>
      <a href="/learn/dk2627-gamedesign2">Gamedesign Thu</a>
      <a href="/learn/dk2627-gamedesign">Gamedesign Mon</a>
      <a href="/learn/data-structures">Data Structures</a>
    </main></body></html>
    """
    c1 = """
    <html lang="en"><body><main>
      <h1>Gamedesign Foundations</h1>
      <p>Design interactive levels, game loops, mechanics, and player feedback systems through guided lessons and a final project certificate.</p>
    </main></body></html>
    """
    c2 = """
    <html lang="en"><body><main>
      <h1>Data Structures</h1>
      <p>Master trees, hash tables, graphs, algorithmic complexity, and coding assessments in this self-paced computer science curriculum.</p>
    </main></body></html>
    """
    responses = {
        seed_url: _Response(body=seed_html.encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
        f"{root}/learn/dk2627-gamedesign2": _Response(body=c1.encode()),
        f"{root}/learn/data-structures": _Response(body=c2.encode()),
    }
    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=2,
    )
    assert result["compatible"] is True
    assert result["valid_samples"] == 2



def test_stage3_r31_query_php_endpoints_do_not_collide_in_cohort_diversification() -> None:
    root = "https://moodle-r31.example.test"
    seed_url = f"{root}/"
    seed_html = """
    <html lang="en"><body><main>
      <a href="/course/view.php?id=101">Course 101</a>
      <a href="/course/view.php?id=102">Course 102</a>
      <a href="/general/announcements">Announcements</a>
      <a href="/general/calendar-info">Calendar Info</a>
    </main></body></html>
    """
    c1 = """
    <html lang="en"><body><main>
      <h1> Environmental Governance 101 </h1>
      <p>Learn international environmental treaties, climate governance frameworks, guided lessons, and final module assessments with a free certificate.</p>
    </main></body></html>
    """
    c2 = """
    <html lang="en"><body><main>
      <h1> Biodiversity Policy 102 </h1>
      <p>Explore ecosystem conservation strategies, biodiversity indicators, practical case exercises, and self-paced quizzes for policy practitioners.</p>
    </main></body></html>
    """
    non_course = "<html lang='en'><body><main><h1>Portal Page</h1><p>Short note.</p></main></body></html>"
    responses = {
        seed_url: _Response(body=seed_html.encode()),
        f"{root}/robots.txt": _Response(status=404),
        f"{root}/sitemap.xml": _Response(status=404),
        f"{root}/course/view.php?id=101": _Response(body=c1.encode()),
        f"{root}/course/view.php?id=102": _Response(body=c2.encode()),
        f"{root}/general/announcements": _Response(body=non_course.encode()),
        f"{root}/general/calendar-info": _Response(body=non_course.encode()),
    }
    result = probe.probe_site(
        seed_url,
        resolver=_resolver,
        client_factory=_client_factory(responses),
        sample_size=2,
    )
    assert result["compatible"] is True
    assert result["valid_samples"] == 2
