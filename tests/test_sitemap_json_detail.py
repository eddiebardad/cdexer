from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest

import core.drivers as drivers
from core.manifest import ProviderDefinition
from schemas.models import Course

_SITEMAP_URL = "https://catalog.example.test/sitemap.xml"
_COURSE_URL = "https://catalog.example.test/courses/python-programming"
_API_URL = "https://api.example.test/courses/python-programming"
_FIELD_MAP = {
    "name": "name",
    "description": "description",
    "summary": "summary",
    "learning_goals": "learningGoals",
    "keywords": "keywords",
    "category_hint": "categoryHint",
    "duration": "duration",
    "educational_level": "level",
    "in_language": "language",
}


def _provider(
    *,
    api_url_template: str = "https://api.example.test/courses/{slug}",
    allowed_hosts: list[str] | None = None,
    params: dict[str, Any] | None = None,
) -> ProviderDefinition:
    hosts = allowed_hosts or ["catalog.example.test", "api.example.test"]
    strategy_params: dict[str, Any] = {
        "sitemap_urls": [_SITEMAP_URL],
        "api_url_template": api_url_template,
        "record_path": "data",
        "field_map": _FIELD_MAP,
        "headers": {"Accept": "application/json", "Accept-Language": "es"},
        "slug_regex": "[A-Za-z0-9-]{1,128}",
    }
    if params:
        strategy_params.update(params)
    return ProviderDefinition.model_validate(
        {
            "id": "test_source",
            "name": "Test Source",
            "base_url": _COURSE_URL,
            "allowed_hosts": hosts,
            "default_language": "en",
            "recommended_limit": 5,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [
                {
                    "driver": "sitemap_json_detail",
                    "params": strategy_params,
                }
            ],
        }
    )


class _FakeCrawler:
    def __init__(self, sitemap_xml: bytes, api_payload: dict[str, Any]) -> None:
        self.sitemap_xml = sitemap_xml
        self.api_payload = api_payload
        self.api_calls: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self) -> _FakeCrawler:
        return self

    def __exit__(self, *exc_info: object) -> None:
        del exc_info

    def _validate_safe_url(
        self,
        url: str,
        allowed_hosts: list[str],
        **kwargs: Any,
    ) -> None:
        del kwargs
        parsed = urlsplit(url)
        assert parsed.scheme == "https"
        assert parsed.hostname in allowed_hosts

    def get_bytes(self, url: str, **kwargs: Any) -> bytes:
        assert url == _SITEMAP_URL
        assert kwargs["expected_format"] == "xml"
        return self.sitemap_xml

    def get(self, url: str, **kwargs: Any) -> str:
        self.api_calls.append((url, kwargs))
        assert kwargs["expected_format"] == "json"
        assert kwargs["allowed_hosts"] == [
            "catalog.example.test",
            "api.example.test",
        ]
        return json.dumps(self.api_payload)


def test_sitemap_json_detail_interpolates_slug_maps_fields_and_keeps_canonical_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xml = (
        "<urlset><url><loc>"
        f"{_COURSE_URL}"
        "</loc></url></urlset>"
    ).encode()
    payload = {
        "data": {
            "name": "Foundations",
            "description": "<p></p>",
            "summary": "<p>Learn to build software with Python programming.</p>",
            "learningGoals": ["Write Python programs"],
            "keywords": ["Python"],
            "categoryHint": "",
            "duration": 8,
            "level": "BEGINNER",
            "language": "es",
        }
    }
    fake_crawler = _FakeCrawler(xml, payload)
    monkeypatch.setattr(drivers, "Crawler", lambda **kwargs: fake_crawler)
    provider = _provider()

    courses = list(
        drivers.run_driver(
            "sitemap_json_detail",
            SimpleNamespace(),
            provider.base_url,
            provider,
            provider.strategies[0].params,
        )
    )

    assert len(courses) == 1
    course = courses[0]
    assert isinstance(course, Course)
    assert fake_crawler.api_calls[0][0] == _API_URL
    assert fake_crawler.api_calls[0][1]["headers"] == {
        "Accept": "application/json",
        "Accept-Language": "es",
    }
    assert course.canonical_url == _COURSE_URL
    assert course.canonical_url != fake_crawler.api_calls[0][0]
    assert course.description == "Learn to build software with Python programming."
    assert course.educational_level == "Principiante"
    assert course.time_required == "PT8H"
    assert course.in_language == "es"
    assert course.category == "Programación y Desarrollo de Software"
    assert course.keywords == ["Python"]


def test_sitemap_json_detail_uses_category_hint_for_canonical_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xml = (
        "<urlset><url><loc>"
        f"{_COURSE_URL}"
        "</loc></url></urlset>"
    ).encode()
    payload = {
        "data": {
            "name": "Foundations",
            "summary": "Learn practical skills through this foundational course.",
            "categoryHint": "Marketing Digital y Comercio Electrónico",
            "language": "es",
        }
    }
    fake_crawler = _FakeCrawler(xml, payload)
    monkeypatch.setattr(drivers, "Crawler", lambda **kwargs: fake_crawler)
    provider = _provider()

    courses = list(
        drivers.run_driver(
            "sitemap_json_detail",
            SimpleNamespace(),
            provider.base_url,
            provider,
            provider.strategies[0].params,
        )
    )

    assert len(courses) == 1
    assert courses[0].category == "Marketing Digital y Comercio Electrónico"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (8, "PT8H"),
        (1.5, "PT1H30M"),
        ("2", "PT2H"),
        ("2 hours", "PT2H"),
        ("PT3H", "PT3H"),
    ],
)
def test_sitemap_json_detail_normalizes_duration_hours(
    value: Any,
    expected: str,
) -> None:
    assert drivers._detail_duration(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("basic", "Principiante"),
        ("principiante", "Principiante"),
        ("intermediate", "Intermedio"),
        ("advanced", "Avanzado"),
        ("all levels", None),
        ("ALL_LEVELS", None),
        ("todos los niveles", None),
        (None, None),
    ],
)
def test_sitemap_json_detail_normalizes_educational_levels(
    value: Any,
    expected: str | None,
) -> None:
    assert drivers._detail_level(value) == expected


def test_sitemap_json_detail_rejects_api_host_outside_allowed_hosts() -> None:
    with pytest.raises(ValueError, match="api_url_template host"):
        _provider(
            api_url_template="https://untrusted.example.test/courses/{slug}",
            allowed_hosts=["catalog.example.test"],
        )


def test_sitemap_json_detail_validates_template_field_map_and_slug_pattern() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        _provider(api_url_template="https://api.example.test/courses/{id}")

    with pytest.raises(ValueError, match="name field"):
        _provider(params={"field_map": {"description": "summary"}})

    with pytest.raises(ValueError, match="bounded subset"):
        _provider(params={"slug_regex": "[a-z]+"})
