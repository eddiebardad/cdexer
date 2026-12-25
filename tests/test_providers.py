from __future__ import annotations

import base64
import gzip
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
import respx

from config import config
from core.crawler import Crawler
from core.exceptions import NetworkError, ParsingError
from providers import get_provider_by_name
from providers.aprende import AprendeProvider
from providers.ms_learn import MicrosoftLearnProvider
from providers.netacad import NetacadProvider
from providers.openlearn import OpenLearnProvider
from schemas.models import AccessType

_APRENDE_CATALOG_URL = (
    "https://besvc.capacitateparaelempleo.org/api/Courses?platformId=2"
)


def _course_item(
    title: str,
    url: str,
    *,
    duration: int = 90,
    level: str = "beginner",
    locale: str = "es-es",
    products: list[str] | None = None,
    roles: list[str] | None = None,
    subjects: list[str] | None = None,
) -> dict[str, object]:
    return {
        "title": title,
        "url": url,
        "summary": "A complete course description with practical learning objectives.",
        "duration_in_minutes": duration,
        "levels": [level],
        "products": products if products is not None else ["azure"],
        "roles": roles if roles is not None else ["cloud-admin"],
        "subjects": subjects if subjects is not None else ["cloud-computing"],
        "locale": locale,
        "icon_url": "/images/course.svg",
    }


def _sitemap_urlset(urls: list[str]) -> str:
    locations = "".join(f"<url><loc>{url}</loc></url>" for url in urls)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locations}</urlset>'


def _openlearn_course_html(
    title: str = "OpenLearn Course",
    *,
    credential: str = "Free statement of participation on completion",
) -> str:
    return f"""<!doctype html>
    <html lang="en">
      <head>
        <meta property="og:title" content="{title}">
        <meta property="og:description" content="A free course description with useful learning outcomes and details.">
        <meta property="og:image" content="/images/openlearn-course.jpg">
      </head>
      <body>
        <nav aria-label="Breadcrumb">
          <a>Subjects</a> &gt; <a>Health, Sports &amp; Psychology</a> &gt;
          <a>Free courses</a> &gt; <span>{title}</span>
        </nav>
        <h1>{title}</h1>
        <div>8 hours study</div>
        <h4>Level 1: Introductory</h4>
        <div class="free-statement-block">{credential}</div>
      </body>
    </html>"""


def _aprende_item(
    course_id: int,
    *,
    description: str | None = "Descripción completa para probar los objetivos de aprendizaje.",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": course_id,
        "name": f"Curso Aprende {course_id}",
        "imageUrl": "/images/aprende.jpg",
        "difficultyId": 2,
        "sector": {"name": "Agropecuario"},
        "competences": [{"name": "Cultivo"}],
        "catalogs": [],
        "linkCourses": [],
    }
    if description is not None:
        item["description"] = description
    return item


def _aprende_live_item(course_id: int = 20) -> dict[str, Any]:
    return {
        "id": course_id,
        "platformId": 1,
        "sectorId": 1,
        "subsectorId": 16,
        "courseTypeId": 1,
        "difficultyId": 1,
        "name": "Jardinero a gran escala",
        "active": True,
        "comingSoon": False,
        "hide": False,
        "description": (
            "<p>&iexcl;Bienvenido!</p><p>En este curso aprender&aacute;s "
            "a dise&ntilde;ar, mantener y cuidar jardines.</p>"
        ),
        "imageUrl": "https://cdn.example.org/course.png",
        "keywords": "<p>jardines,jardiner&iacute;a,cuidado de plantas</p>",
        "sector": {"id": 1, "name": "Agropecuario", "colorTheme": "green"},
        "competences": [{"name": "Cultivo"}],
        "catalogs": [],
        "storages": [],
        "videos": [],
        "inscriptions": [],
    }


def _netacad_card(
    slug: str,
    title: str,
    *,
    price: str | None,
    duration: str = "6 Hours",
    level: str = "Beginner",
    credential: str = "",
) -> str:
    price_html = f"<span>Price:<span>{price}</span></span>" if price is not None else ""
    return f"""
    <a class="cardContainer card" href="/courses/{slug}?courseLang=en-US"
       aria-label="{title}. A useful description of the course content.">
      <div role="heading" aria-level="3">{title}</div>
      <div class="description--card" title="A useful description of the course content.">
        A useful description of the course content.
      </div>
      <span>Duration:<span>{duration}</span></span>
      {price_html}
      <span>Difficulty level:<span>{level}</span></span>
      <span>{credential}</span>
    </a>"""


class _FakePage:
    url = "https://www.netacad.com/catalogs/learn?category=course"

    def __init__(self, html: str, wait_timeouts: list[int]) -> None:
        self.html = html
        self.wait_timeouts = wait_timeouts

    def wait_for_function(self, expression: str, timeout: int) -> None:
        self.wait_timeouts.append(timeout)

    def content(self) -> str:
        return self.html


class _FakePaginationControl:
    def __init__(self, page: _PaginatedFakePage, selector: str) -> None:
        self.page = page
        self.selector = selector
        self.first = self

    def is_visible(self) -> bool:
        return (
            self.selector == 'a[rel="next"]'
            and self.page.index < len(self.page.pages) - 1
        )

    def is_disabled(self) -> bool:
        return False

    def click(self, timeout: int) -> None:
        del timeout
        self.page.index += 1


class _PaginatedFakePage:
    def __init__(self, pages: list[str]) -> None:
        self.pages = pages
        self.index = 0
        self.url = "https://www.netacad.com/catalogs/learn?category=course"

    def wait_for_function(self, expression: str, timeout: int) -> None:
        del expression, timeout

    def content(self) -> str:
        return self.pages[self.index]

    def locator(self, selector: str) -> _FakePaginationControl:
        return _FakePaginationControl(self, selector)

    def wait_for_load_state(self, state: str, timeout: int) -> None:
        del state, timeout

    def evaluate(self, expression: str) -> None:
        del expression

    def wait_for_timeout(self, timeout: int) -> None:
        del timeout


def _mock_netacad_page(
    monkeypatch: pytest.MonkeyPatch,
    html: str,
) -> tuple[list[str], list[int], list[tuple[str, ...]]]:
    opened_urls: list[str] = []
    wait_timeouts: list[int] = []
    resource_hosts_seen: list[tuple[str, ...]] = []

    @contextmanager
    def fake_open_page(
        crawler: Crawler,
        url: str,
        wait_until: str = "domcontentloaded",
        allowed_hosts: tuple[str, ...] | None = None,
        reject_login_path: bool = False,
        resource_hosts: tuple[str, ...] | None = None,
    ) -> Iterator[_FakePage]:
        del allowed_hosts, reject_login_path
        opened_urls.append(url)
        resource_hosts_seen.append(resource_hosts or ())
        yield _FakePage(html, wait_timeouts)

    monkeypatch.setattr(Crawler, "open_page", fake_open_page)
    return opened_urls, wait_timeouts, resource_hosts_seen


def test_provider_aliases_resolve_all_four_active_providers() -> None:
    assert isinstance(get_provider_by_name("ms_learn"), MicrosoftLearnProvider)
    assert isinstance(get_provider_by_name("mslearn"), MicrosoftLearnProvider)
    assert isinstance(get_provider_by_name("OpenLearn"), OpenLearnProvider)
    assert isinstance(get_provider_by_name("open_learn"), OpenLearnProvider)
    assert isinstance(get_provider_by_name("aprende"), AprendeProvider)
    assert isinstance(get_provider_by_name("netacad"), NetacadProvider)
    assert get_provider_by_name("hubspot") is None


def test_ms_learn_defaults_to_learning_paths_and_maps_course_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    payload = {
        "learningPaths": [
            _course_item(
                "Azure Cloud Administration",
                "https://learn.microsoft.com/es-es/training/paths/azure-admin",
            )
        ],
        "modules": [
            _course_item(
                "Ignored Module",
                "https://learn.microsoft.com/es-es/training/modules/ignored-module",
            )
        ],
    }

    with respx.mock:
        route = respx.get("https://learn.microsoft.com/api/catalog/").mock(
            return_value=httpx.Response(200, json=payload)
        )
        provider = MicrosoftLearnProvider()
        courses = list(provider.scrape(provider.default_url or ""))

    assert len(courses) == 1
    course = courses[0]
    assert course.name == "Azure Cloud Administration"
    assert course.provider == "Microsoft Learn"
    assert course.time_required == "PT1H30M"
    assert course.educational_level == "Principiante"
    assert course.in_language == "es"
    assert course.access_type is AccessType.free_with_certificate
    assert course.keywords == ["cloud computing", "azure", "cloud admin"]
    assert course.category == "Redes, Cloud y Ciberseguridad"
    assert route.call_count == 1
    request = route.calls[0].request
    assert request.url.params["locale"] == "es-es"
    assert request.url.params["type"] == "learningPaths"


def test_ms_learn_prioritizes_cloud_products_over_generic_roles() -> None:
    item = _course_item(
        "Migración de datos y cargas de trabajo de aplicación a Azure",
        "https://learn.microsoft.com/es-es/training/paths/azure-migration",
        products=["azure", "azure-sql-database"],
        roles=["data-engineer", "solution-architect"],
        subjects=[],
    )

    course = MicrosoftLearnProvider._map_to_course(item, "es-es")

    assert course is not None
    assert course.category == "Redes, Cloud y Ciberseguridad"


def test_ms_learn_uses_most_specific_windows_content_signal() -> None:
    category = MicrosoftLearnProvider._category_for_signals(
        subjects=[],
        products=["m365 business", "microsoft 365 copilot", "intune"],
        roles=["administrator", "business owner", "technology manager"],
        title="Windows 11 Pro Acreditación 2026",
    )

    assert category == "Tecnologías de la Información y la Comunicación (General)"


def test_ms_learn_cloud_observability_content_overrides_data_analytics() -> None:
    category = MicrosoftLearnProvider._category_for_signals(
        subjects=["data analytics"],
        products=["Azure"],
        roles=["analytics"],
        title="Observar y solucionar problemas de aplicaciones en Azure",
    )

    assert category == "Redes, Cloud y Ciberseguridad"


def test_ms_learn_business_course_keeps_business_category() -> None:
    category = MicrosoftLearnProvider._category_for_signals(
        subjects=[],
        products=["m365 business"],
        roles=[],
        title="Introducción a Microsoft 365 Business para pymes",
    )

    assert category == "Administración de Empresas y Derecho"


def test_ms_learn_uses_roles_only_when_content_signals_are_unclassified() -> None:
    category = MicrosoftLearnProvider._category_for_signals(
        subjects=[],
        products=[],
        roles=["business owner"],
        title="General professional learning",
    )

    assert category == "Administración de Empresas y Derecho"


@pytest.mark.parametrize(
    ("title", "expected_category"),
    [
        ("Azure Cosmos DB", "Programación y Desarrollo de Software"),
        ("SQL", "Programación y Desarrollo de Software"),
        ("Conceptos sobre los datos", "Ciencia de Datos e Inteligencia Artificial"),
        ("Linux", "Redes, Cloud y Ciberseguridad"),
    ],
)
def test_ms_learn_technical_titles_override_generic_business_roles(
    title: str,
    expected_category: str,
) -> None:
    category = MicrosoftLearnProvider._category_for_signals(
        subjects=[],
        products=[],
        roles=[
            "business owner",
            "business user",
            "business applications",
            "data management",
        ],
        title=title,
    )

    assert category == expected_category


def test_ms_learn_can_include_modules_and_uses_duration_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    payload = {
        "learningPaths": [
            _course_item(
                "Learning Path",
                "https://learn.microsoft.com/es-es/training/paths/path",
            )
        ],
        "modules": [
            {
                **_course_item(
                    "Module",
                    "https://learn.microsoft.com/es-es/training/modules/module",
                    duration=0,
                ),
                "duration_in_minutes": None,
                "durationInMinutes": 45,
            }
        ],
    }

    with respx.mock:
        route = respx.get("https://learn.microsoft.com/api/catalog/").mock(
            return_value=httpx.Response(200, json=payload)
        )
        provider = MicrosoftLearnProvider()
        courses = list(
            provider.scrape(
                provider.default_url or "",
                enable_modules=True,
            )
        )

    assert [course.name for course in courses] == ["Learning Path", "Module"]
    assert courses[1].time_required == "PT45M"
    assert route.calls[0].request.url.params["type"] == "learningPaths,modules"


def test_ms_learn_limit_counts_only_valid_courses_and_stops_yielding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    payload = {
        "learningPaths": [
            _course_item("", "https://learn.microsoft.com/es-es/training/paths/invalid"),
            _course_item("Dummy 1", "https://learn.microsoft.com/es-es/training/paths/dummy"),
            _course_item(
                "Capacitate Assets",
                "https://learn.microsoft.com/es-es/training/paths/assets",
            ),
            _course_item("First Path", "https://learn.microsoft.com/es-es/training/paths/first"),
            _course_item("Second Path", "https://learn.microsoft.com/es-es/training/paths/second"),
            _course_item("Third Path", "https://learn.microsoft.com/es-es/training/paths/third"),
        ]
    }
    provider = MicrosoftLearnProvider()

    with respx.mock:
        route = respx.get("https://learn.microsoft.com/api/catalog/").mock(
            return_value=httpx.Response(200, json=payload)
        )
        courses = list(provider.scrape(provider.default_url or "", limit=2))

    assert [course.name for course in courses] == ["First Path", "Second Path"]
    assert route.call_count == 1


def test_ms_learn_preserves_explicit_locale_and_type_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    provider = MicrosoftLearnProvider()
    request_url = "https://learn.microsoft.com/api/catalog/?locale=en-us&type=learningPaths"
    payload = {
        "learningPaths": [
            _course_item(
                "English Path",
                "https://learn.microsoft.com/en-us/training/paths/english",
                locale="en-us",
            )
        ],
        "modules": [
            _course_item(
                "Module",
                "https://learn.microsoft.com/en-us/training/modules/module",
                locale="en-us",
            )
        ],
    }

    with respx.mock:
        route = respx.get("https://learn.microsoft.com/api/catalog/").mock(
            return_value=httpx.Response(200, json=payload)
        )
        courses = list(provider.scrape(request_url, enable_modules=True))

    assert len(courses) == 2
    assert courses[0].in_language == "en"
    assert route.calls[0].request.url.params["locale"] == "en-us"
    assert route.calls[0].request.url.params["type"] == "learningPaths"


def test_ms_learn_propagates_http_errors_as_network_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    with respx.mock:
        respx.get("https://learn.microsoft.com/api/catalog/").mock(
            return_value=httpx.Response(503, text="Unavailable")
        )
        provider = MicrosoftLearnProvider()
        with pytest.raises(NetworkError, match="503"):
            list(provider.scrape(provider.default_url or ""))


def test_openlearn_decompresses_gzip_and_maps_real_course_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    course_url = (
        "https://www.open.edu/openlearn/health-sports-psychology/openlearn-course"
    )
    sitemap = gzip.compress(_sitemap_urlset([course_url]).encode("utf-8"))

    with respx.mock:
        sitemap_route = respx.get(OpenLearnProvider.course_sitemap_url).mock(
            return_value=httpx.Response(200, content=sitemap)
        )
        course_route = respx.get(course_url).mock(
            return_value=httpx.Response(200, text=_openlearn_course_html())
        )
        provider = OpenLearnProvider()
        courses = list(provider.scrape(provider.default_url, limit=1))

    assert len(courses) == 1
    course = courses[0]
    assert course.name == "OpenLearn Course"
    assert course.provider == "OpenLearn (The Open University)"
    assert course.description == "A free course description with useful learning outcomes and details."
    assert course.time_required == "PT8H"
    assert course.educational_level == "Principiante"
    assert course.in_language == "en"
    assert course.category == "Salud y Bienestar"
    assert course.access_type is AccessType.free_with_certificate
    assert "fallback DOM" not in " ".join(course.review_notes)
    assert sitemap_route.call_count == 1
    assert course_route.call_count == 1


@pytest.mark.parametrize(
    ("title", "expected_category"),
    [
        ("Learning from major cyber security incidents", "Redes, Cloud y Ciberseguridad"),
        ("Simple coding", "Programación y Desarrollo de Software"),
        (
            "Introduction to computers and computer systems",
            "Tecnologías de la Información y la Comunicación (General)",
        ),
    ],
)
def test_openlearn_title_specific_category_overrides_digital_computing_breadcrumb(
    title: str,
    expected_category: str,
) -> None:
    html = _openlearn_course_html(title).replace(
        "Health, Sports &amp; Psychology",
        "Digital &amp; Computing",
    )
    url = "https://www.open.edu/openlearn/digital-computing/course"

    course = OpenLearnProvider._course_from_page(html, url)

    assert course is not None
    assert course.category == expected_category
    assert course.keywords == ["Digital & Computing"]


def test_openlearn_resolves_course_sitemap_from_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    child_sitemap = (
        "https://www.open.edu/openlearn/pluginfile.php/1/local_ocwsitemap/"
        "sitemap/0/courses_sitemap.xml.gz"
    )
    course_url = "https://www.open.edu/openlearn/health-sports-psychology/index-course"
    index = (
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<sitemap><loc>{child_sitemap}</loc></sitemap></sitemapindex>"
    )

    with respx.mock:
        child_route = respx.get(OpenLearnProvider.course_sitemap_url).mock(
            side_effect=[
                httpx.Response(503, text="Unavailable"),
                httpx.Response(
                    200,
                    content=gzip.compress(_sitemap_urlset([course_url]).encode("utf-8")),
                ),
            ]
        )
        index_route = respx.get(OpenLearnProvider.sitemap_index_url).mock(
            return_value=httpx.Response(200, text=index)
        )
        course_route = respx.get(course_url).mock(
            return_value=httpx.Response(200, text=_openlearn_course_html("Indexed Course"))
        )
        courses = list(OpenLearnProvider().scrape(OpenLearnProvider.default_url, limit=1))

    assert [course.name for course in courses] == ["Indexed Course"]
    assert child_route.call_count == 2
    assert index_route.call_count == 1
    assert course_route.call_count == 1


def test_openlearn_sitemap_since_preserves_missing_or_invalid_lastmod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    sitemap_url = OpenLearnProvider.course_sitemap_url
    old_url = "https://www.open.edu/openlearn/health/old-course"
    recent_url = "https://www.open.edu/openlearn/health/recent-course"
    missing_url = "https://www.open.edu/openlearn/health/missing-date"
    sitemap = (
        "<urlset>"
        f"<url><loc>{old_url}</loc><lastmod>2020-01-01</lastmod></url>"
        f"<url><loc>{recent_url}</loc><lastmod>2025-01-01</lastmod></url>"
        f"<url><loc>{missing_url}</loc><lastmod>not-a-date</lastmod></url>"
        "</urlset>"
    )
    with respx.mock:
        route = respx.get(sitemap_url).mock(
            return_value=httpx.Response(200, text=sitemap)
        )
        with Crawler() as crawler:
            urls = OpenLearnProvider._course_urls_from_sitemap(
                crawler,
                sitemap_url,
                since="2024-01-01",
            )

    assert urls == [recent_url, missing_url]
    assert route.call_count == 1


def test_openlearn_falls_back_to_paginated_catalog_and_stops_at_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    catalog_url = OpenLearnProvider.default_url
    first_url = "https://www.open.edu/openlearn/health-sports-psychology/first-course"
    second_url = "https://www.open.edu/openlearn/science-maths-technology/second-course"
    catalog_page = (
        '<a href="/openlearn/health-sports-psychology/first-course/content-section-0?active-tab=description-tab">First</a>'
        '<a href="/openlearn/science-maths-technology/second-course/content-section-overview">Second</a>'
    )
    page_zero = OpenLearnProvider._catalog_page_url(catalog_url, 0)
    page_one = OpenLearnProvider._catalog_page_url(catalog_url, 1)

    with respx.mock:
        respx.get(OpenLearnProvider.course_sitemap_url).mock(
            return_value=httpx.Response(503, text="Unavailable")
        )
        respx.get(OpenLearnProvider.sitemap_index_url).mock(
            return_value=httpx.Response(503, text="Unavailable")
        )
        catalog_route = respx.get(page_zero).mock(
            return_value=httpx.Response(200, text=catalog_page)
        )
        unused_page_route = respx.get(page_one).mock(
            return_value=httpx.Response(200, text="")
        )
        first_route = respx.get(first_url).mock(
            return_value=httpx.Response(200, text=_openlearn_course_html("First Course"))
        )
        second_route = respx.get(second_url).mock(
            return_value=httpx.Response(200, text=_openlearn_course_html("Second Course"))
        )
        courses = list(OpenLearnProvider().scrape(catalog_url, limit=1))

    assert [course.name for course in courses] == ["First Course"]
    assert catalog_route.call_count == 1
    assert unused_page_route.call_count == 0
    assert first_route.call_count == 1
    assert second_route.call_count == 0


def test_openlearn_browser_fallback_uses_one_page_and_respects_since_and_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_url = OpenLearnProvider.default_url
    index_url = OpenLearnProvider.sitemap_index_url
    course_sitemap_url = OpenLearnProvider.course_sitemap_url
    old_url = "https://www.open.edu/openlearn/health-sports-psychology/old-course"
    first_url = "https://www.open.edu/openlearn/health-sports-psychology/first-course"
    second_url = "https://www.open.edu/openlearn/science-maths-technology/second-course"
    resumed_url = "https://www.open.edu/openlearn/science-maths-technology/already-done"
    index = (
        "<sitemapindex>"
        f"<sitemap><loc>{course_sitemap_url}</loc></sitemap>"
        "</sitemapindex>"
    )
    course_sitemap = (
        "<urlset>"
        f"<url><loc>{old_url}</loc><lastmod>2020-01-01</lastmod></url>"
        f"<url><loc>{first_url}</loc><lastmod>2025-01-01</lastmod></url>"
        f"<url><loc>{second_url}</loc></url>"
        f"<url><loc>{resumed_url}</loc><lastmod>2025-02-01</lastmod></url>"
        "</urlset>"
    )

    class FakePage:
        def __init__(self) -> None:
            self.requested: list[str] = []
            self.fetch_limits: list[tuple[int, int]] = []
            self.responses: dict[str, dict[str, object]] = {
                "https://www.open.edu/robots.txt": {
                    "status": 200,
                    "headers": {"content-type": "text/plain"},
                    "body": f"Sitemap: {index_url}\n",
                },
                index_url: {
                    "status": 200,
                    "headers": {"content-type": "application/xml"},
                    "body": index,
                },
                course_sitemap_url: {
                    "status": 200,
                    "headers": {"content-type": "application/gzip"},
                    "body_base64": base64.b64encode(
                        gzip.compress(course_sitemap.encode("utf-8"))
                    ).decode("ascii"),
                },
                first_url: {
                    "status": 200,
                    "headers": {"content-type": "text/html"},
                    "body": _openlearn_course_html("First Browser Course"),
                },
                second_url: {
                    "status": 200,
                    "headers": {"content-type": "text/html"},
                    "body": _openlearn_course_html("Second Browser Course"),
                },
            }

        def evaluate(
            self,
            script: str,
            argument: dict[str, Any],
        ) -> dict[str, object]:
            del script
            url = argument["url"]
            timeout_ms = argument["timeoutMs"]
            max_bytes = argument["maxBytes"]
            assert isinstance(url, str)
            assert isinstance(timeout_ms, int)
            assert isinstance(max_bytes, int)
            self.requested.append(url)
            self.fetch_limits.append((timeout_ms, max_bytes))
            return self.responses[url]

    page = FakePage()

    class FakeCrawler:
        instances: list[FakeCrawler] = []

        def __init__(self, render: bool = False) -> None:
            assert render is True
            self.open_page_calls = 0
            self.delay_calls = 0
            self.timeout = 3.5
            self.instances.append(self)

        def __enter__(self) -> FakeCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        @staticmethod
        def validate_safe_url(
            url: str,
            allowed_hosts: tuple[str, ...],
            reject_login_path: bool = False,
        ) -> None:
            assert urlsplit(url).hostname in allowed_hosts
            assert reject_login_path is True

        @contextmanager
        def open_page(
            self,
            url: str,
            allowed_hosts: tuple[str, ...],
            reject_login_path: bool,
        ) -> Iterator[Any]:
            assert url == catalog_url
            assert allowed_hosts == OpenLearnProvider.allowed_hosts
            assert reject_login_path is True
            self.open_page_calls += 1
            yield page

        def _wait_for_courtesy_delay(self) -> None:
            self.delay_calls += 1

    monkeypatch.setattr("providers.openlearn.Crawler", FakeCrawler)
    FakeCrawler.instances.clear()
    provider = OpenLearnProvider()
    courses = list(
        provider.scrape_strategy(
            catalog_url,
            strategy="browser",
            limit=2,
            since="2024-01-01",
            skip_urls={resumed_url},
        )
    )

    assert [course.name for course in courses] == [
        "First Browser Course",
        "Second Browser Course",
    ]
    assert all(course.access_type is AccessType.free_with_certificate for course in courses)
    assert all(course.time_required == "PT8H" for course in courses)
    assert page.requested == [
        "https://www.open.edu/robots.txt",
        index_url,
        course_sitemap_url,
        first_url,
        second_url,
    ]
    assert len(FakeCrawler.instances) == 1
    assert FakeCrawler.instances[0].open_page_calls == 1
    assert FakeCrawler.instances[0].delay_calls == len(page.requested)
    assert page.fetch_limits == [
        (3500, 64 * 1024 * 1024),
    ] * len(page.requested)
    assert provider.url_error_count == 0
    assert provider.enumeration_complete is True


def test_openlearn_browser_fetch_script_uses_bounded_streaming() -> None:
    from providers.openlearn import _BROWSER_FETCH_SCRIPT

    assert "AbortController" in _BROWSER_FETCH_SCRIPT
    assert "response.body.getReader()" in _BROWSER_FETCH_SCRIPT
    assert "totalBytes > maxBytes" in _BROWSER_FETCH_SCRIPT
    assert "arrayBuffer" not in _BROWSER_FETCH_SCRIPT


def test_openlearn_browser_fetch_bytes_rejects_oversized_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("providers.openlearn.MAX_RESPONSE_BYTES", 4)

    with pytest.raises(ParsingError, match="browser response exceeded"):
        OpenLearnProvider._browser_fetch_bytes(
            {"body": "12345"},
            "https://www.open.edu/openlearn/course",
        )


def test_openlearn_skips_placeholder_before_applying_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    catalog_url = OpenLearnProvider.default_url
    placeholder_url = "https://www.open.edu/openlearn/health-sports-psychology/dummy"
    course_url = "https://www.open.edu/openlearn/science-maths-technology/real-course"
    catalog_page = (
        '<a href="/openlearn/health-sports-psychology/dummy">Dummy</a>'
        '<a href="/openlearn/science-maths-technology/real-course">Real</a>'
    )
    page_url = OpenLearnProvider._catalog_page_url(catalog_url, 0)

    with respx.mock:
        respx.get(page_url).mock(return_value=httpx.Response(200, text=catalog_page))
        placeholder_route = respx.get(placeholder_url).mock(
            return_value=httpx.Response(200, text=_openlearn_course_html("Dummy 1"))
        )
        course_route = respx.get(course_url).mock(
            return_value=httpx.Response(200, text=_openlearn_course_html("Real Course"))
        )
        courses = list(
            OpenLearnProvider().scrape_strategy(
                catalog_url,
                strategy="catalogue",
                limit=1,
            )
        )

    assert [course.name for course in courses] == ["Real Course"]
    assert placeholder_route.call_count == 1
    assert course_route.call_count == 1


def test_openlearn_individual_course_does_not_fetch_sitemaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    url = "https://www.open.edu/openlearn/health-sports-psychology/single-course"

    with respx.mock:
        course_route = respx.get(url).mock(
            return_value=httpx.Response(
                200,
                text=_openlearn_course_html(
                    "Single Course",
                    credential="No credential information on this page.",
                ),
            )
        )
        sitemap_route = respx.get(OpenLearnProvider.course_sitemap_url).mock(
            return_value=httpx.Response(500)
        )
        courses = list(OpenLearnProvider().scrape(url))

    assert [course.name for course in courses] == ["Single Course"]
    assert courses[0].access_type is AccessType.free_with_certificate
    assert course_route.call_count == 1
    assert sitemap_route.call_count == 0


@pytest.mark.parametrize(
    "payload",
    [
        [_aprende_live_item()],
        {"courses": [_aprende_live_item()]},
        {"data": [_aprende_live_item()]},
        {"items": [_aprende_live_item()]},
    ],
)
def test_aprende_accepts_live_root_list_and_container_shapes(
    monkeypatch: pytest.MonkeyPatch,
    payload: Any,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)

    with respx.mock:
        route = respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        courses = list(AprendeProvider().scrape(AprendeProvider.default_url))

    assert len(courses) == 1
    course = courses[0]
    assert course.name == "Jardinero a gran escala"
    assert course.description is not None
    assert len(course.description) >= 20
    assert "<p>" not in course.description
    assert course.url == "https://aprende.org/cursos/view/20"
    assert course.canonical_url == "https://aprende.org/cursos/view/20"
    assert course.in_language == "es"
    assert course.time_required is None
    assert course.keywords is not None
    assert "jardinería" in course.keywords
    assert "Cultivo" in course.keywords
    assert route.call_count == 1


@pytest.mark.parametrize(
    ("status_code", "body", "error"),
    [
        (403, "Just a moment...", "HTTP error 403"),
        (200, "<html><title>Just a moment...</title></html>", "anti-bot challenge"),
    ],
)
def test_openlearn_reports_waf_challenge_without_browser_bypass(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    body: str,
    error: str,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)

    def forbidden_browser_fallback(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("OpenLearn WAF responses must not trigger browser bypass")

    monkeypatch.setattr(Crawler, "open_page", forbidden_browser_fallback)
    with respx.mock:
        sitemap_route = respx.get(OpenLearnProvider.course_sitemap_url).mock(
            return_value=httpx.Response(status_code, text=body)
        )
        with pytest.raises(NetworkError, match=error):
            list(OpenLearnProvider().scrape(OpenLearnProvider.default_url))

    assert sitemap_route.call_count == 1


def test_aprende_maps_catalog_course_and_uses_repository_user_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    payload = {"courses": [_aprende_item(101)], "links": []}

    with respx.mock:
        route = respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        courses = list(AprendeProvider().scrape(AprendeProvider.default_url))

    assert len(courses) == 1
    course = courses[0]
    assert course.name == "Curso Aprende 101"
    assert course.provider == "Aprende.org (Fundación Carlos Slim)"
    assert course.in_language == "es"
    assert course.access_type is AccessType.free_with_certificate
    assert course.educational_level == "Intermedio"
    assert course.description == "Descripción completa para probar los objetivos de aprendizaje."
    assert course.keywords == ["Cultivo", "Agropecuario"]
    assert route.calls[0].request.headers["user-agent"] == config.USER_AGENT


@pytest.mark.parametrize(
    "changes",
    [
        {"courseTypeId": 8},
        {"courseTypeId": 9},
        {"courseTypeId": "8"},
        {"sector": {"name": "pAnEl"}},
        {"description": " Panel estadístico mensual de indicadores."},
        {"name": "Vacante | Cajero"},
        {"name": "Vacante: Desarrollador Inbursa"},
        {"name": "Educación Inicial (panel)"},
        {"name": "Asume panel"},
        {"name": "PakiniCourse"},
        {"name": "MITOPENCOURSEWARE"},
        {"name": "Zjuntos"},
        {"name": "Z ver para Prever"},
        {"name": "Videos"},
        {"name": "Finder"},
    ],
)
def test_aprende_rejects_non_course_catalog_records(
    changes: dict[str, Any],
) -> None:
    item = _aprende_item(104)
    item.update(changes)

    assert AprendeProvider()._map_to_course(item) is None


@pytest.mark.parametrize(
    "title",
    [
        "Prevención de la violencia",
        "Ver para Prever",
        "Podcast",
        "Guatemala",
        "Telcel: herramientas digitales",
        "ASUME: prevención de violencia",
    ],
)
def test_aprende_keeps_legitimate_titles_outside_panel_and_vacancy_filters(
    title: str,
) -> None:
    item = _aprende_item(105)
    item["name"] = title
    item["courseTypeId"] = 1

    assert AprendeProvider()._map_to_course(item) is not None


def test_aprende_filters_non_course_records_before_applying_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    records = []
    excluded: list[dict[str, Any]] = [
        {"courseTypeId": 8, "name": "Vacante | Cajero"},
        {"courseTypeId": 9, "name": "Panel de indicadores"},
        {"sector": {"name": "Panel"}, "name": "Curso estadístico"},
        {"description": "Panel estadístico mensual", "name": "Curso de datos"},
        {"name": "MITOPENCOURSEWARE"},
        {"name": "PakiniCourse"},
    ]
    for course_id, overrides in enumerate(excluded, start=106):
        item = _aprende_item(course_id)
        item.update(overrides)
        records.append(item)
    for course_id, title in enumerate(
        ("Prevención de la violencia", "Ver para Prever", "Podcast"),
        start=112,
    ):
        item = _aprende_item(course_id)
        item["name"] = title
        item["courseTypeId"] = 1
        records.append(item)

    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=records)
        )
        courses = list(AprendeProvider().scrape(AprendeProvider.default_url, limit=3))

    assert [course.name for course in courses] == [
        "Prevención de la violencia",
        "Ver para Prever",
        "Podcast",
    ]


@pytest.mark.parametrize(
    "detail",
    [
        {"courseTypeId": 9},
        {"sector": {"name": "Panel"}},
        {"description": "Panel estadístico de seguimiento"},
    ],
)
def test_aprende_discards_non_course_detail_instead_of_falling_back(
    monkeypatch: pytest.MonkeyPatch,
    detail: dict[str, Any],
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    item = _aprende_item(118, description=None)
    item["courseTypeId"] = 1
    detail_url = "https://besvc.capacitateparaelempleo.org/api/Courses/118?platformId=2"
    detail_payload = {
        "id": 118,
        "description": "A complete detail description.",
        **detail,
    }

    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=[item])
        )
        respx.get(detail_url).mock(
            return_value=httpx.Response(200, json=detail_payload)
        )
        courses = list(AprendeProvider().scrape(AprendeProvider.default_url))

    assert courses == []


@pytest.mark.parametrize(
    ("sector_name", "expected_category"),
    [
        ("Docentes", "Educación y Pedagogía"),
        ("Docentes vintage", "Educación y Pedagogía"),
        ("Maestro innovador", "Educación y Pedagogía"),
        ("¿Qué es aprender?", "Educación y Pedagogía"),
        ("Ser digital", "Competencias Digitales y Ofimática"),
        ("Digitalízate", "Competencias Digitales y Ofimática"),
        ("Desarrollo multimedia", "Competencias Digitales y Ofimática"),
        ("Transportes", "Hostelería, Turismo y Servicios"),
        ("Seguridad vial", "Hostelería, Turismo y Servicios"),
        ("Alimentos", "Hostelería, Turismo y Servicios"),
        ("Moda y belleza", "Hostelería, Turismo y Servicios"),
        ("Servicio al cliente", "Administración de Empresas y Derecho"),
        ("Autoempléate", "Administración de Empresas y Derecho"),
        ("Civismo", "Ciencias Sociales, Periodismo e Información"),
        ("Cultura cívica", "Ciencias Sociales, Periodismo e Información"),
        ("Sociedad global", "Ciencias Sociales, Periodismo e Información"),
        ("Enfermedades", "Salud y Bienestar"),
        ("Cuidado social", "Salud y Bienestar"),
        ("Donación y trasplante de órganos", "Salud y Bienestar"),
        ("Cuidados paliativos", "Salud y Bienestar"),
        ("Sustentabilidad", "Sostenibilidad, Medio Ambiente y Agroalimentación"),
        ("Energía", "Sostenibilidad, Medio Ambiente y Agroalimentación"),
        ("Mario Molina Premio Nobel", "Sostenibilidad, Medio Ambiente y Agroalimentación"),
        ("Industria", "Ingeniería, Industria y Construcción"),
        ("Museo Soumaya", "Artes, Diseño y Humanidades"),
        ("Crecimiento integral", "Desarrollo Personal y Habilidades Transversales"),
        ("Vida y familia", "Desarrollo Personal y Habilidades Transversales"),
        ("Formación humana", "Desarrollo Personal y Habilidades Transversales"),
        ("Formación Humana (Aprende)", "Desarrollo Personal y Habilidades Transversales"),
        ("Formación Humana Aprende", "Desarrollo Personal y Habilidades Transversales"),
        ("Líderes del Siglo XXI", "Desarrollo Personal y Habilidades Transversales"),
        ("Voluntarios", "Desarrollo Personal y Habilidades Transversales"),
    ],
)
def test_aprende_preserves_and_maps_structured_sector(
    sector_name: str,
    expected_category: str,
) -> None:
    item = _aprende_item(980)
    item["name"] = "Curso sin tema específico"
    item["sector"] = {"name": f" <b>{sector_name}</b> "}

    course = AprendeProvider()._map_to_course(item)

    assert course is not None
    assert course.category == expected_category
    assert course.keywords is not None
    assert sector_name in course.keywords


@pytest.mark.parametrize(
    ("title", "sector_name", "expected_category"),
    [
        (
            "Ciberseguridad en redes",
            "Ser digital",
            "Redes, Cloud y Ciberseguridad",
        ),
        (
            "Simple coding",
            "Crecimiento integral",
            "Programación y Desarrollo de Software",
        ),
    ],
)
def test_aprende_specific_title_precedes_structured_sector(
    title: str,
    sector_name: str,
    expected_category: str,
) -> None:
    item = _aprende_item(983)
    item["name"] = title
    item["sector"] = {"name": sector_name}

    course = AprendeProvider()._map_to_course(item)

    assert course is not None
    assert course.category == expected_category


@pytest.mark.parametrize(
    "sector_name",
    [
        "Nearshoring",
        "Superior",
        "Profesionalización",
        "Cursos prácticos",
        "Cursos en línea",
        "Alianzas",
        "Formación",
        "Podcast",
        "Académica Labs",
        "Formación para personas con discapacidad intelectual",
        "Zjuntos",
        "Guatemala",
        "MITOPENCOURSEWARE",
        "Asume panel",
    ],
)
def test_aprende_ambiguous_sectors_are_preserved_without_forcing_category(
    sector_name: str,
) -> None:
    item = _aprende_item(981)
    item["name"] = "Curso sin tema específico"
    item["sector"] = {"name": sector_name}

    course = AprendeProvider()._map_to_course(item)

    assert course is not None
    assert course.category == "Pendiente_Categoria"
    assert course.keywords is not None
    assert sector_name in course.keywords


def test_aprende_detail_fallback_preserves_listing_sector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    item = _aprende_item(982, description=None)
    item["name"] = "Curso sin tema específico"
    item["sector"] = {"name": "Docentes"}
    detail_url = (
        "https://besvc.capacitateparaelempleo.org/api/Courses/982?platformId=2"
    )

    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=[item])
        )
        respx.get(detail_url).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": 982,
                    "description": "A complete detailed course description from the fallback endpoint.",
                    "sector": {},
                },
            )
        )
        courses = list(AprendeProvider().scrape(AprendeProvider.default_url))

    assert len(courses) == 1
    assert courses[0].category == "Educación y Pedagogía"
    assert courses[0].keywords is not None
    assert "Docentes" in courses[0].keywords


def test_aprende_detail_is_lazy_and_missing_description_stays_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    detail_one = "https://besvc.capacitateparaelempleo.org/api/Courses/201?platformId=2"
    detail_two = "https://besvc.capacitateparaelempleo.org/api/Courses/202?platformId=2"
    payload = {"courses": [_aprende_item(201, description=None), _aprende_item(202, description=None)]}

    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        detail_one_route = respx.get(detail_one).mock(
            return_value=httpx.Response(200, json={"id": 201, "name": "Curso Aprende 201"})
        )
        detail_two_route = respx.get(detail_two).mock(
            return_value=httpx.Response(200, json={"id": 202, "name": "Curso Aprende 202"})
        )
        courses = list(AprendeProvider().scrape(AprendeProvider.default_url, limit=1))

    assert len(courses) == 1
    assert courses[0].description is None
    assert courses[0].needs_review is True
    assert detail_one_route.call_count == 1
    assert detail_two_route.call_count == 0


def test_aprende_fetches_detail_to_rescue_unmapped_category(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    item = _aprende_item(901)
    item["sector"] = {"name": "Unmapped sector"}
    detail_url = (
        "https://besvc.capacitateparaelempleo.org/api/Courses/901?platformId=2"
    )

    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=[item])
        )
        detail_route = respx.get(detail_url).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": 901,
                    "sector": {
                        "name": "Programación y Desarrollo de Software",
                    },
                },
            )
        )
        courses = list(AprendeProvider().scrape(AprendeProvider.default_url))

    assert len(courses) == 1
    assert courses[0].category == "Programación y Desarrollo de Software"
    assert detail_route.call_count == 1


def test_aprende_detail_failure_keeps_catalog_course(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    item = _aprende_item(902)
    item["sector"] = {"name": "Unmapped sector"}
    detail_url = (
        "https://besvc.capacitateparaelempleo.org/api/Courses/902?platformId=2"
    )

    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=[item])
        )
        respx.get(detail_url).mock(
            return_value=httpx.Response(503, text="Unavailable")
        )
        courses = list(AprendeProvider().scrape(AprendeProvider.default_url))

    assert len(courses) == 1
    assert courses[0].name == "Curso Aprende 902"
    assert courses[0].category == "Pendiente_Categoria"


def test_aprende_detail_cache_hits_and_invalidates_on_listing_change(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    original = _aprende_item(903, description=None)
    updated = {**original, "name": "Curso Aprende actualizado"}
    catalog_responses = [
        httpx.Response(200, json=[original]),
        httpx.Response(200, json=[original]),
        httpx.Response(200, json=[updated]),
    ]
    detail_url = (
        "https://besvc.capacitateparaelempleo.org/api/Courses/903?platformId=2"
    )
    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(side_effect=catalog_responses)
        detail_route = respx.get(detail_url).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": 903,
                    "description": (
                        "A detailed description restored from the Aprende course API."
                    ),
                },
            )
        )
        provider = AprendeProvider()
        runs = [
            list(
                provider.scrape(
                    provider.default_url,
                    cache_dir=str(tmp_path),
                )
            )
            for _ in range(3)
        ]

    assert runs[0][0].description == runs[1][0].description
    assert runs[2][0].name == "Curso Aprende actualizado"
    assert detail_route.call_count == 2


@pytest.mark.parametrize(
    ("raw_description", "expected"),
    [
        (
            "¡Bienvenido! Aprende a cultivar hortalizas. ¡Éxito en tu capacitación!",
            "Aprende a cultivar hortalizas.",
        ),
        (
            "¡Bienvenida! Finanzas básicas. ¡Te deseamos mucho éxito!",
            "Finanzas básicas.",
        ),
        ("¡Bienvenido! ¡Mucho éxito!", None),
    ],
)
def test_aprende_removes_template_greeting_and_closing(
    raw_description: str,
    expected: str | None,
) -> None:
    item = _aprende_item(950, description=raw_description)
    course = AprendeProvider()._map_to_course(item)

    assert course is not None
    assert course.description == expected


@pytest.mark.parametrize(
    "greeting",
    [
        "¡Bienvenido!",
        "¡Bienvenida!",
        "¡Bienvenidos!",
        "Bienvenido(a).",
        "¡Bienvenido(a)!",
        "¡Bienvenido a este curso!",
        "¡Bienvenido a tu capacitación!",
    ],
)
def test_aprende_removes_each_supported_leading_greeting(greeting: str) -> None:
    course = AprendeProvider()._map_to_course(
        _aprende_item(952, description=f"{greeting} Texto legítimo de la descripción.")
    )

    assert course is not None
    assert course.description == "Texto legítimo de la descripción."


@pytest.mark.parametrize(
    "closing",
    [
        "¡Éxito en tu capacitación!",
        "¡Te deseamos mucho éxito!",
        "¡Te deseamos éxito en tu capacitación!",
        "¡Mucho éxito en tu capacitación!",
        "¡Mucho éxito en tu aprendizaje!",
        "¡Mucho éxito!",
    ],
)
def test_aprende_removes_each_supported_trailing_closing(closing: str) -> None:
    course = AprendeProvider()._map_to_course(
        _aprende_item(953, description=f"Texto legítimo de la descripción. {closing}")
    )

    assert course is not None
    assert course.description == "Texto legítimo de la descripción."


def test_aprende_does_not_remove_template_phrases_from_the_middle() -> None:
    raw_description = "El ejemplo muestra ¡Bienvenido! dentro de una lección."
    course = AprendeProvider()._map_to_course(
        _aprende_item(951, description=raw_description)
    )

    assert course is not None
    assert course.description == raw_description


def test_aprende_skips_placeholders_before_applying_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    records = []
    for course_id, title in (
        (960, "Dummy2.0"),
        (961, "Capacitate Assets"),
        (962, "Curso Real 1"),
        (963, "Curso Real 2"),
    ):
        item = _aprende_item(course_id)
        item["name"] = title
        records.append(item)

    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=records)
        )
        courses = list(
            AprendeProvider().scrape(AprendeProvider.default_url, limit=2)
        )

    assert [course.name for course in courses] == ["Curso Real 1", "Curso Real 2"]


def test_aprende_skips_audited_placeholders_without_rejecting_real_test_courses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    records = []
    for course_id, title in (
        (965, "dddummy"),
        (966, "dummyss"),
        (967, "Test Alex"),
        (968, "Pakini Course"),
        (969, "Aprende Assets"),
        (970, "Prueba PISA"),
        (971, "Pruebas de software"),
    ):
        item = _aprende_item(course_id)
        item["name"] = title
        records.append(item)

    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=records)
        )
        courses = list(
            AprendeProvider().scrape(AprendeProvider.default_url, limit=2)
        )

    assert [course.name for course in courses] == [
        "Prueba PISA",
        "Pruebas de software",
    ]


def test_aprende_keeps_legitimate_titles_containing_test_or_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    records = []
    for course_id, title in (
        (970, "Unit Testing en Python"),
        (971, "Gestión de Digital Assets"),
    ):
        item = _aprende_item(course_id)
        item["name"] = title
        records.append(item)

    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, json=records)
        )
        courses = list(
            AprendeProvider().scrape(AprendeProvider.default_url, limit=2)
        )

    assert [course.name for course in courses] == [
        "Unit Testing en Python",
        "Gestión de Digital Assets",
    ]


@pytest.mark.parametrize("status_code", [401, 403, 503])
def test_aprende_http_errors_propagate_as_network_errors(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(status_code, text="Unavailable")
        )
        with pytest.raises(NetworkError, match=str(status_code)):
            list(AprendeProvider().scrape(AprendeProvider.default_url))


def test_aprende_invalid_json_raises_parsing_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    with respx.mock:
        respx.get(_APRENDE_CATALOG_URL).mock(
            return_value=httpx.Response(200, text="{invalid")
        )
        with pytest.raises(ParsingError, match="invalid JSON"):
            list(AprendeProvider().scrape(AprendeProvider.default_url))


def test_netacad_uses_rendered_catalog_filters_paid_items_and_honors_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    html = f"""<!doctype html>
    <html lang="en"><body>
      <h2>Cybersecurity</h2>
      {_netacad_card("free-one", "Free One", price="Free", credential="Free digital badge")}
      {_netacad_card("paid", "Paid Course", price="$49")}
      {_netacad_card("unknown-price", "Unknown Price", price=None)}
      {_netacad_card("free-two", "Free Two", price="Gratis", duration="30 Minutes", level="Intermediate")}
    </body></html>"""
    opened_urls, wait_timeouts, resource_hosts_seen = _mock_netacad_page(
        monkeypatch,
        html,
    )

    courses = list(
        NetacadProvider().scrape(
            NetacadProvider.default_url,
            render=False,
            limit=2,
        )
    )

    assert [course.name for course in courses] == ["Free One", "Free Two"]
    assert courses[0].time_required == "PT6H"
    assert courses[0].educational_level == "Principiante"
    assert courses[0].in_language == "en"
    assert courses[0].category == "Redes, Cloud y Ciberseguridad"
    assert courses[0].provider == "Cisco Networking Academy"
    assert courses[0].access_type is AccessType.free_with_certificate
    assert courses[1].time_required == "PT30M"
    assert courses[1].educational_level == "Intermedio"
    assert courses[1].access_type is AccessType.free_with_certificate
    assert opened_urls == [NetacadProvider.default_url]
    assert wait_timeouts == [15_000]
    assert resource_hosts_seen == [(
        "api.netacad.com", "auth.netacad.com", "cdn.netacad.com",
        "static.netacad.com", "skillsforall.com", "www.skillsforall.com",
    )]


@pytest.mark.parametrize(
    ("title", "expected_category"),
    [
        ("Learning from major cyber security incidents", "Redes, Cloud y Ciberseguridad"),
        (
            "Introduction to computers and computer systems",
            "Tecnologías de la Información y la Comunicación (General)",
        ),
    ],
)
def test_netacad_specific_title_overrides_professional_skills_section(
    title: str,
    expected_category: str,
) -> None:
    html = (
        "<html lang='en'><body><h2>Professional Skills</h2>"
        + _netacad_card("specific", title, price="Free")
        + "</body></html>"
    )

    courses = NetacadProvider._courses_from_catalog(html, NetacadProvider.default_url)

    assert len(courses) == 1
    assert courses[0].category == expected_category


def test_netacad_follows_multiple_catalog_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_page = (
        "<html lang='en'><body>"
        + _netacad_card("page-one", "Page One Course", price="Free")
        + "</body></html>"
    )
    second_page = (
        "<html lang='en'><body>"
        + _netacad_card("page-two", "Page Two Course", price="Free")
        + "</body></html>"
    )
    page = _PaginatedFakePage([first_page, second_page])
    opened_urls: list[str] = []
    resource_hosts_seen: list[tuple[str, ...]] = []

    @contextmanager
    def fake_open_page(
        crawler: Crawler,
        url: str,
        wait_until: str = "domcontentloaded",
        allowed_hosts: tuple[str, ...] | None = None,
        reject_login_path: bool = False,
        resource_hosts: tuple[str, ...] | None = None,
    ):
        del crawler, wait_until, allowed_hosts, reject_login_path
        opened_urls.append(url)
        resource_hosts_seen.append(resource_hosts or ())
        yield page

    monkeypatch.setattr(Crawler, "open_page", fake_open_page)
    courses = list(NetacadProvider().scrape(NetacadProvider.default_url, limit=0))

    assert [course.name for course in courses] == ["Page One Course", "Page Two Course"]
    assert page.index == 1
    assert opened_urls == [NetacadProvider.default_url]
    assert resource_hosts_seen == [(
        "api.netacad.com", "auth.netacad.com", "cdn.netacad.com",
        "static.netacad.com", "skillsforall.com", "www.skillsforall.com",
    )]


def test_netacad_skips_placeholder_before_applying_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    html = f"""<!doctype html>
    <html lang="en"><body>
      {_netacad_card("dummy", "Dummy2.0", price="Free")}
      {_netacad_card("real", "Real Course", price="Free")}
    </body></html>"""
    _mock_netacad_page(monkeypatch, html)

    courses = list(
        NetacadProvider().scrape(
            NetacadProvider.default_url,
            limit=1,
        )
    )

    assert [course.name for course in courses] == ["Real Course"]
    assert courses[0].provider == "Cisco Networking Academy"


def test_netacad_individual_detail_uses_extruct_and_requires_free_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    def forbidden_sync_playwright(*args: object, **kwargs: object) -> object:
        raise AssertionError("pytest NetAcad must not launch sync_playwright")
    monkeypatch.setattr("providers.netacad.sync_playwright", forbidden_sync_playwright)
    url = "https://www.netacad.com/courses/python-essentials-1?courseLang=en-US"
    structured = {
        "@context": "https://schema.org",
        "@type": "Course",
        "name": "Python Essentials 1",
        "url": url,
        "description": "A complete Python course description with learning outcomes.",
        "inLanguage": "en",
    }
    html = (
        f'<script type="application/ld+json">{json.dumps(structured)}</script>'
        "<h1>Python Essentials 1</h1><p>Price: Free</p>"
    )
    opened_urls, _, _ = _mock_netacad_page(monkeypatch, html)

    courses = list(NetacadProvider().scrape(url, limit=1))

    assert [course.name for course in courses] == ["Python Essentials 1"]
    assert courses[0].access_type is AccessType.free_with_certificate
    assert courses[0].in_language == "en"
    assert courses[0].provider == "Cisco Networking Academy"
    assert opened_urls == [url]


def test_netacad_fetch_structured_metadata_uses_graphql_post(monkeypatch) -> None:
    calls: list[dict[str, Any]] = []

    def fake_post(url, *, json, timeout, follow_redirects, headers):
        calls.append(json)
        operation = json["operationName"]
        if operation == "getServiceBySlugCS":
            return httpx.Response(200, json={"data": {"getServiceBySlugCS": {
                "id": "service-1",
                "marketingContents": [{
                    "language": "es-XL",
                    "displayName": "Hacker ético",
                }],
                "attributes": [{
                    "groupName": "default_grp",
                    "attributes": {
                        "courseDuration": "70",
                        "labs": "34",
                        "courseLevel": "Intermediate",
                        "hasCertificate": "true",
                    },
                }],
                "technicalServiceDetails": {
                    "id": "course-1",
                    "attributes": '[{"groupName":"module_numbers","attributes":{"module-uuid":"2"}}]',
                },
                "bundledTagTerms": [{
                    "name": "Pentesting",
                    "displayName": "Pentesting",
                    "tagTypeName": "SKILL",
                }],
                "supportedLanguages": [{"name": "es-XL"}],
            }}})
        if operation == "getCourseOutline":
            outline = {
                "root": "course@course-1",
                "components": {
                    "course@course-1": {
                        "displayName": "Curso",
                        "descendants": ["module@module-uuid"],
                    },
                    "module@module-uuid": {
                        "id": "module-uuid",
                        "displayName": "{{_globals._moduleNumber}} Fundamentos",
                        "deleted": False,
                        "descendants": [],
                    },
                },
            }
            return httpx.Response(200, json={"data": {"getCourseOutline": outline}})
        return httpx.Response(200, json={"data": {"getCourseRecognitions": {"content": []}}})

    monkeypatch.setattr("providers.netacad.httpx.post", fake_post)
    metadata = NetacadProvider._fetch_structured_metadata(
        "ethical-hacker",
        language="es-XL",
    )
    assert metadata["getServiceBySlugCS"]["data"]["getServiceBySlugCS"]["technicalServiceDetails"]["id"] == "course-1"
    assert {call["operationName"] for call in calls} == {
        "getServiceBySlugCS",
        "getCourseOutline",
        "getCourseRecognitions",
    }
    title, _description = NetacadProvider._localized_text(metadata, "es")
    assert title == "Hacker ético"


def test_netacad_real_graphql_supported_languages_marketing_and_tags() -> None:
    metadata = {
        "getServiceBySlugCS": {
            "data": {
                "getServiceBySlugCS": {
                    "supportedLanguages": [
                        {"name": "ar-SA"},
                        {"name": "en-US"},
                        {"name": "es-XL"},
                        {"name": "fr-FR"},
                        {"name": "pt-BR"},
                    ],
                    "marketingContents": [{
                        "language": "es-XL",
                        "displayName": "Hacker ético",
                        "blocks": [{"name": "description", "value": "<div>Aprende técnicas de evaluación de vulnerabilidades.</div>"}],
                    }],
                }
            }
        }
    }
    assert NetacadProvider._metadata_languages(metadata) == ["es", "ar", "en", "fr", "pt"]
    title, description = NetacadProvider._localized_text(metadata, "es")
    assert title == "Hacker ético"
    assert "vulnerabilidades" in (description or "")


def test_netacad_real_graphql_supported_languages_marketing_and_keywords() -> None:
    metadata = {
        "getServiceBySlugCS": {
            "data": {
                "getServiceBySlugCS": {
                    "supportedLanguages": [
                        {"name": "ar-SA"},
                        {"name": "en-US"},
                        {"name": "es-XL"},
                        {"name": "fr-FR"},
                        {"name": "pt-BR"},
                    ],
                    "marketingContents": [
                        {
                            "language": "es-XL",
                            "displayName": "Hacker ético",
                            "blocks": [{
                                "name": "description",
                                "value": "<div><span>Aprende técnicas de evaluación de vulnerabilidades y pruebas de penetración en entornos autorizados.</span></div>",
                            }],
                        }
                    ],
                    "bundledTagTerms": [
                        {"displayName": "Vulnerability Assessment"},
                        {"displayName": "Pentesting Tools"},
                    ],
                }
            }
        },
    }
    assert NetacadProvider._metadata_languages(metadata) == ["es", "ar", "en", "fr", "pt"]
    title, description = NetacadProvider._localized_text(metadata, "es")
    assert title == "Hacker ético"
    assert "vulnerabilidades" in (description or "")
    assert NetacadProvider._is_course_detail_url(
        "https://www.netacad.com/es/courses/ethical-hacker?courseLang=es-XL"
    )


def test_netacad_real_graphql_supported_languages_and_localized_marketing() -> None:
    metadata = {
        "getServiceBySlugCS": {
            "data": {
                "getServiceBySlugCS": {
                    "supportedLanguages": [
                        {"name": "ar-SA"},
                        {"name": "en-US"},
                        {"name": "es-XL"},
                        {"name": "fr-FR"},
                        {"name": "pt-BR"},
                    ],
                    "marketingContents": [
                        {
                            "language": "es-XL",
                            "displayName": "Hacker ético",
                            "shortDescription": "Resumen corto",
                            "blocks": [
                                {
                                    "name": "description",
                                    "value": "<div><span>Aprende técnicas de evaluación de vulnerabilidades y pruebas de penetración en entornos autorizados.</span></div>",
                                }
                            ],
                        }
                    ],
                    "bundledTagTerms": [
                        {"displayName": "Vulnerability Assessment"},
                        {"displayName": "Pentesting Tools"},
                        {"displayName": "Reporting"},
                    ],
                }
            }
        },
        "getCourseOutline": {
            "data": {
                "getCourseOutline": {
                    "components": {
                        "module@1": {"displayName": "Evaluación de vulnerabilidades"},
                        "module@2": {"displayName": "Explotación de redes"},
                        "module@3": {"displayName": "Informes de seguridad"},
                    }
                }
            }
        },
    }

    assert NetacadProvider._metadata_languages(metadata) == [
        "es",
        "ar",
        "en",
        "fr",
        "pt",
    ]
    title, description = NetacadProvider._localized_text(metadata, "es")
    assert title == "Hacker ético"
    assert "vulnerabilidades" in (description or "")
    assert NetacadProvider._is_course_detail_url(
        "https://www.netacad.com/es/courses/ethical-hacker?courseLang=es-XL"
    )
