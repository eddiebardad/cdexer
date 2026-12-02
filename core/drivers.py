"""Reusable strategy drivers, including a generic sitemap/JSON-LD implementation."""

from __future__ import annotations

import gzip
import io
import re
from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from core.crawler import MAX_RESPONSE_BYTES, Crawler
from core.exceptions import (
    HTTPStatusError,
    NetworkError,
    ParsingError,
    UpstreamFormatError,
    WAFChallengeError,
)
from core.extractor import detect_access_type_from_html, extract_course_candidates
from core.manifest import ProviderDefinition
from core.quality import is_placeholder_course_title
from schemas.models import Course
from utils.logger import get_logger

logger = get_logger(__name__)
MAX_SITEMAP_URLS = 50_000

Driver = Callable[
    [Any, str, ProviderDefinition, dict[str, Any], int, bool],
    Iterable[Course],
]
_DRIVERS: dict[str, Driver] = {}


def register_driver(name: str) -> Callable[[Driver], Driver]:
    def decorator(driver: Driver) -> Driver:
        if name in _DRIVERS:
            raise ValueError(f"Driver already registered: {name}")
        _DRIVERS[name] = driver
        return driver

    return decorator


def available_drivers() -> tuple[str, ...]:
    return tuple(sorted(_DRIVERS))


def run_driver(
    name: str,
    provider_adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any] | None = None,
    limit: int = 0,
    enable_modules: bool = False,
    since: str | None = None,
    skip_urls: set[str] | None = None,
    cache_dir: str | None = None,
) -> Iterable[Course]:
    driver = _DRIVERS.get(name)
    if driver is None:
        raise ValueError(f"Unknown strategy driver: {name}")
    driver_params = dict(params or {})
    driver_params.update(
        _since=since,
        _skip_urls=skip_urls,
        _cache_dir=cache_dir,
    )
    return driver(
        provider_adapter,
        url,
        provider,
        driver_params,
        limit,
        enable_modules,
    )


def _adapter_scrape(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    del provider
    scrape_options: dict[str, Any] = {
        "limit": limit,
        "enable_modules": enable_modules,
    }
    for option in ("_since", "_skip_urls", "_cache_dir"):
        value = params.get(option)
        if value is not None:
            scrape_options[option.removeprefix("_")] = value
    return adapter.scrape(url, **scrape_options)


@register_driver("ms_learn_api")
def _ms_learn_api(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    return _adapter_scrape(adapter, url, provider, params, limit, enable_modules)


@register_driver("aprende_api")
def _aprende_api(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    return _adapter_scrape(adapter, url, provider, params, limit, enable_modules)


@register_driver("netacad_playwright")
def _netacad_playwright(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    return _adapter_scrape(adapter, url, provider, params, limit, enable_modules)


def _openlearn_strategy(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
    strategy: str,
) -> Iterable[Course]:
    del provider, enable_modules
    scrape_options: dict[str, Any] = {
        "strategy": strategy,
        "limit": limit,
    }
    for option in ("_since", "_skip_urls", "_cache_dir"):
        value = params.get(option)
        if value is not None:
            scrape_options[option.removeprefix("_")] = value
    return adapter.scrape_strategy(url, **scrape_options)


@register_driver("openlearn_sitemap")
def _openlearn_sitemap(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    return _openlearn_strategy(
        adapter,
        url,
        provider,
        params,
        limit,
        enable_modules,
        "sitemap",
    )


@register_driver("openlearn_catalogue")
def _openlearn_catalogue(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    return _openlearn_strategy(
        adapter,
        url,
        provider,
        params,
        limit,
        enable_modules,
        "catalogue",
    )


@register_driver("openlearn_browser")
def _openlearn_browser(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    return _openlearn_strategy(
        adapter,
        url,
        provider,
        params,
        limit,
        enable_modules,
        "browser",
    )


class SitemapJsonLdDriver:
    """Fetch Course records from sitemap URLs and their JSON-LD pages."""

    def __init__(
        self,
        crawler: Crawler,
        provider: ProviderDefinition,
        params: dict[str, Any],
        limit: int = 0,
        since: str | None = None,
        skip_urls: set[str] | None = None,
    ) -> None:
        sitemap_url = params.get("sitemap_url")
        if not isinstance(sitemap_url, str) or not sitemap_url.strip():
            raise ValueError("sitemap_jsonld requires params.sitemap_url")
        self.crawler = crawler
        self.provider = provider
        self.sitemap_url = sitemap_url
        self.url_pattern = params.get("url_pattern")
        self.limit = limit
        self.since = _parse_since(since)
        self.skip_urls = skip_urls or set()
        self._seen_sitemaps: set[str] = set()
        self._discovered_course_urls: set[str] = set()
        self.url_error_count = 0
        self.enumeration_complete = True

    def scrape(self) -> list[Course]:
        return list(self.iter_scrape())

    def iter_scrape(self) -> Iterator[Course]:
        try:
            course_urls = self._sitemap_urls(self.sitemap_url)
        except (NetworkError, UpstreamFormatError):
            self.enumeration_complete = False
            raise
        emitted = 0
        consecutive_403 = 0
        for course_url in course_urls:
            if course_url in self.skip_urls:
                continue
            try:
                html = self.crawler.get(
                    course_url,
                    expected_format="html",
                    allowed_hosts=self.provider.allowed_hosts,
                    reject_login_path=True,
                    max_bytes=MAX_RESPONSE_BYTES,
                )
            except WAFChallengeError:
                self.enumeration_complete = False
                raise
            except HTTPStatusError as exc:
                if exc.status_code == 403:
                    self.url_error_count += 1
                    if exc.waf_blocked:
                        self.enumeration_complete = False
                        raise
                    consecutive_403 += 1
                    logger.warning("sitemap_jsonld skipped URL %s: %s", course_url, exc)
                    if consecutive_403 >= 3:
                        self.enumeration_complete = False
                        raise HTTPStatusError(403, exc.url, waf_blocked=True) from exc
                else:
                    consecutive_403 = 0
                    self.url_error_count += 1
                    logger.warning("sitemap_jsonld skipped URL %s: %s", course_url, exc)
                continue
            except (NetworkError, ParsingError) as exc:
                if isinstance(exc, WAFChallengeError):
                    self.enumeration_complete = False
                    raise
                self.url_error_count += 1
                logger.warning("sitemap_jsonld skipped URL %s: %s", course_url, exc)
                continue
            consecutive_403 = 0
            for candidate in extract_course_candidates(html, course_url):
                values = dict(candidate)
                title = values.get("name")
                if isinstance(title, str) and is_placeholder_course_title(title):
                    logger.debug(
                        "sitemap_jsonld skipped placeholder course title=%r url=%s",
                        title,
                        course_url,
                    )
                    continue
                values.setdefault("provider", self.provider.name)
                values.setdefault("in_language", self.provider.default_language)
                if self.provider.access_type_mode == "fixed":
                    values["access_type"] = self.provider.default_access_type
                elif values.get("access_type") is None:
                    values["access_type"] = (
                        detect_access_type_from_html(html)
                        or self.provider.default_access_type
                    )
                try:
                    course = Course(**values)
                except (TypeError, ValueError) as exc:
                    logger.warning(
                        "sitemap_jsonld skipped invalid Course at %s: %s",
                        course_url,
                        exc,
                    )
                    continue
                yield course
                emitted += 1
                if emitted % 25 == 0:
                    logger.info("sitemap_jsonld progress: %d courses emitted", emitted)
                if self.limit > 0 and emitted >= self.limit:
                    return

    def _sitemap_urls(self, sitemap_url: str, depth: int = 0) -> list[str]:
        if not self._allowed_sitemap_url(sitemap_url):
            raise UpstreamFormatError(f"Untrusted sitemap URL: {sitemap_url}")
        sitemap_url = self._normalize_sitemap_url(sitemap_url)
        if sitemap_url in self._seen_sitemaps:
            return []
        if depth >= 10 or len(self._seen_sitemaps) >= 100:
            raise UpstreamFormatError("Sitemap index exceeded recursion or document limits")
        self._seen_sitemaps.add(sitemap_url)
        payload = self.crawler.get_bytes(
            sitemap_url,
            expected_format="xml",
            allowed_hosts=self.provider.allowed_hosts,
            max_bytes=MAX_RESPONSE_BYTES,
        )
        if payload.startswith(b"\x1f\x8b"):
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(payload)) as compressed:
                    payload = compressed.read(MAX_RESPONSE_BYTES + 1)
                if len(payload) > MAX_RESPONSE_BYTES:
                    raise UpstreamFormatError(
                        f"Decompressed sitemap exceeded {MAX_RESPONSE_BYTES} bytes"
                    )
            except (OSError, EOFError) as exc:
                raise UpstreamFormatError(f"Invalid compressed sitemap {sitemap_url}: {exc}") from exc
        try:
            root = ET.fromstring(payload)
        except (ET.ParseError, DefusedXmlException) as exc:
            raise UpstreamFormatError(f"Invalid sitemap XML from {sitemap_url}: {exc}") from exc

        root_name = root.tag.rsplit("}", 1)[-1].casefold()
        locations = [
            (element.text or "").strip()
            for element in root.iter()
            if element.tag.rsplit("}", 1)[-1].casefold() == "loc" and element.text
        ]
        if root_name == "sitemapindex":
            nested_urls: list[str] = []
            for child_sitemap in locations:
                if len(self._discovered_course_urls) >= MAX_SITEMAP_URLS:
                    self.enumeration_complete = False
                    break
                if not self._allowed_sitemap_url(child_sitemap):
                    logger.warning(
                        "sitemap_jsonld skipped untrusted nested sitemap: %s",
                        child_sitemap,
                    )
                    continue
                nested_urls.extend(self._sitemap_urls(child_sitemap, depth + 1))
            return nested_urls
        if root_name != "urlset":
            raise UpstreamFormatError(
                f"Expected urlset or sitemapindex from {sitemap_url}, got {root_name!r}"
            )

        pattern: re.Pattern[str] | None = None
        if self.url_pattern is not None:
            if not isinstance(self.url_pattern, str):
                raise ValueError("url_pattern must be a string")
            try:
                pattern = re.compile(self.url_pattern)
            except re.error as exc:
                raise ValueError(f"Invalid sitemap url_pattern: {exc}") from exc

        result: list[str] = []
        if root_name == "urlset":
            for entry in root.iter():
                if entry.tag.rsplit("}", 1)[-1].casefold() != "url":
                    continue
                location = ""
                lastmod: str | None = None
                for child in entry:
                    child_name = child.tag.rsplit("}", 1)[-1].casefold()
                    if child_name == "loc":
                        location = (child.text or "").strip()
                    elif child_name == "lastmod":
                        lastmod = (child.text or "").strip()
                if (
                    location
                    and self._allowed_course_url(location)
                    and (pattern is None or pattern.search(location))
                    and not self._lastmod_is_old(lastmod)
                    and location not in self._discovered_course_urls
                ):
                    if len(self._discovered_course_urls) >= MAX_SITEMAP_URLS:
                        self.enumeration_complete = False
                        break
                    self._discovered_course_urls.add(location)
                    result.append(location)
                    if len(self._discovered_course_urls) >= MAX_SITEMAP_URLS:
                        self.enumeration_complete = False
                        break
        return result

    def _lastmod_is_old(self, value: str | None) -> bool:
        if self.since is None or not value:
            return False
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00")).date()
        except ValueError:
            try:
                parsed = date.fromisoformat(value[:10])
            except ValueError:
                return False
        return parsed < self.since

    def _allowed_course_url(self, url: str) -> bool:
        try:
            validator = getattr(
                self.crawler,
                "_validate_safe_url",
                getattr(self.crawler, "validate_safe_url", Crawler.validate_safe_url),
            )
            validator(
                url,
                self.provider.allowed_hosts,
                reject_login_path=True,
            )
        except NetworkError:
            return False
        parsed = urlsplit(url)
        return bool(parsed.path and parsed.path != "/")

    def _allowed_sitemap_url(self, url: str) -> bool:
        try:
            validator = getattr(
                self.crawler,
                "_validate_safe_url",
                getattr(self.crawler, "validate_safe_url", Crawler.validate_safe_url),
            )
            validator(url, self.provider.allowed_hosts)
        except NetworkError:
            return False
        path = urlsplit(url).path.casefold()
        return path.endswith(".xml") or path.endswith(".xml.gz")

    @staticmethod
    def _normalize_sitemap_url(url: str) -> str:
        parsed = urlsplit(url)
        return parsed._replace(
            scheme=parsed.scheme.casefold(),
            netloc=(parsed.hostname or "").casefold().rstrip("."),
            fragment="",
        ).geturl()


@register_driver("sitemap_jsonld")
def _sitemap_jsonld(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    del url, enable_modules
    since_value = params.get("_since")
    since = since_value if isinstance(since_value, str) else None
    skip_urls_value = params.get("_skip_urls")
    skip_urls = skip_urls_value if isinstance(skip_urls_value, set) else None

    def iter_courses() -> Iterator[Course]:
        with Crawler() as crawler:
            driver = SitemapJsonLdDriver(
                crawler,
                provider,
                params,
                limit,
                since=since,
                skip_urls=skip_urls,
            )
            try:
                yield from driver.iter_scrape()
            finally:
                adapter.url_error_count = driver.url_error_count
                adapter.enumeration_complete = driver.enumeration_complete

    return iter_courses()


def _parse_since(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("--since must be an ISO-8601 date or datetime") from exc
