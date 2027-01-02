"""Reusable strategy drivers, including a generic sitemap/JSON-LD implementation."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException
from pydantic import ValidationError

from core.crawler import MAX_RESPONSE_BYTES, Crawler
from core.exceptions import (
    HTTPStatusError,
    NetworkError,
    ParsingError,
    UpstreamFormatError,
    WAFChallengeError,
)
from core.extractor import (
    detect_access_type,
    detect_access_type_from_html,
    extract_course_candidates,
    extract_itemlist_entries,
    extract_json_catalog_urls,
    get_parsed_html,
    is_usable_description_text,
    resolve_fallback_language,
    strip_consortium_attribution_for_category,
)
from core.http_cache import ConditionalHttpCache
from core.manifest import (
    ProviderDefinition,
    _compile_safe_pattern,
    provider_definition_scope,
)
from core.parser import (
    CatalogCardHint,
    CoursehoodGate,
    Parser,
    course_info_fallback_url,
)
from core.quality import BatchQualityGate, is_placeholder_course_title
from schemas.models import (
    AccessType,
    Course,
    clean_text_field,
    format_iso_duration_minutes,
    parse_and_normalize_duration,
    resolve_category,
    resolve_educational_level,
)
from utils.logger import get_logger

logger = get_logger(__name__)
MAX_SITEMAP_URLS = 50_000
MAX_HTML_CATALOG_URLS = 5_000
_DEFAULT_CRAWLER = Crawler
_DEFAULT_CRAWLER_GET = Crawler.get
_DEFAULT_CRAWLER_GET_RESPONSE = Crawler.get_response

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
    transport: str = "httpx",
) -> Iterable[Course]:
    driver = _DRIVERS.get(name)
    if driver is None:
        raise ValueError(f"Unknown strategy driver: {name}")
    driver_params = dict(params or {})
    driver_params.update(
        _since=since,
        _skip_urls=skip_urls,
        _cache_dir=cache_dir,
        _transport=transport,
    )
    results = driver(
        provider_adapter,
        url,
        provider,
        driver_params,
        limit,
        enable_modules,
    )
    return _with_provider_definition(results, provider)


def _with_provider_definition(
    records: Iterable[Course],
    provider: ProviderDefinition,
) -> Iterator[Course]:
    iterator = iter(records)
    while True:
        try:
            with provider_definition_scope(provider):
                record = next(iterator)
        except StopIteration:
            return
        yield record


def _adapter_scrape(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
    *,
    render: bool | None = None,
) -> Iterable[Course]:
    del provider
    scrape_options: dict[str, Any] = {
        "limit": limit,
        "enable_modules": enable_modules,
    }
    if render is not None:
        scrape_options["render"] = render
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
    return _adapter_scrape(
        adapter,
        url,
        provider,
        params,
        limit,
        enable_modules,
        render=True,
    )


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


def _sync_adapter_status(
    adapter: Any,
    *,
    url_error_count: int,
    enumeration_complete: bool,
) -> None:
    if adapter is None:
        return
    try:
        adapter.url_error_count = url_error_count
        adapter.enumeration_complete = enumeration_complete
    except AttributeError:
        return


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
                if values.get("in_language") is None:
                    values["in_language"] = resolve_fallback_language(
                        self.provider.default_language,
                        values.get("name"),
                        values.get("description"),
                    )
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
            for child_sitemap in _prioritize_sitemap_locations(locations):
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
                _sync_adapter_status(
                    adapter,
                    url_error_count=driver.url_error_count,
                    enumeration_complete=driver.enumeration_complete,
                )

    return iter_courses()


def _course_defaults(provider: ProviderDefinition) -> dict[str, Any]:
    return {
        "provider": provider.name,
        "in_language": provider.default_language,
        "access_type": provider.default_access_type,
    }


def _matches_profile_url(url: str, params: dict[str, Any]) -> bool:
    includes = params.get("url_include", [])
    excludes = params.get("url_exclude", [])
    try:
        if includes and not any(
            _compile_safe_pattern(pattern).search(url) for pattern in includes
        ):
            return False
        return not any(_compile_safe_pattern(pattern).search(url) for pattern in excludes)
    except (TypeError, ValueError):
        return False


def _fallback_profile_params(
    params: dict[str, Any],
    fallback_url: str,
) -> dict[str, Any]:
    result = dict(params)
    includes = result.get("url_include")
    if not isinstance(includes, list) or not includes:
        return result
    try:
        already_included = any(
            _compile_safe_pattern(pattern).search(fallback_url)
            for pattern in includes
            if isinstance(pattern, str)
        )
    except ValueError:
        return result
    if not already_included:
        result["url_include"] = [*includes, r"/course/info\.php\?id="]
    return result


def _is_catalog_hub_url(url: str) -> bool:
    parsed = urlsplit(url)
    path = parsed.path.casefold()
    query_keys = {
        key.casefold()
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    }
    return bool(
        query_keys.intersection({"category", "categoryid", "collection_id"})
        or "/category/" in path
        or path.endswith(
            (
                "/catalog",
                "/catalogue",
                "/catalogo",
                "/courses",
                "/cursos",
                "/learn",
                "/learning",
                "/browse",
                "/course/index.php",
                "/course/search.php",
                "/search",
                "/search.php",
                "/category.php",
            )
        )
    )


def _is_same_path_pagination_url(current_url: str, candidate_url: str) -> bool:
    current = urlsplit(current_url)
    candidate = urlsplit(candidate_url)
    if (
        current.scheme.casefold() != candidate.scheme.casefold()
        or current.netloc.casefold() != candidate.netloc.casefold()
        or current.path != candidate.path
    ):
        return False
    pagination_keys = {
        "offset",
        "page",
        "page_index",
        "pageindex",
        "page_number",
        "pagenumber",
        "p",
        "start",
    }
    candidate_keys = {
        key.casefold()
        for key, _ in parse_qsl(candidate.query, keep_blank_values=True)
    }
    return bool(candidate_keys.intersection(pagination_keys))


def _is_course_detail_url(
    url: str,
    params: dict[str, Any],
    card_hint: CatalogCardHint | None,
) -> bool:
    if card_hint is not None:
        return True
    parsed = urlsplit(url)
    path = parsed.path.casefold()
    if path.endswith(
        ("/course/view.php", "/course/info.php", "/enrol/index.php")
    ):
        return True
    if _is_catalog_hub_url(url):
        return False
    query_keys = {
        key.casefold()
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    }
    if query_keys.intersection({"page", "page_no", "offset", "start"}):
        return False
    return _matches_profile_url(url, params)


def _safe_course_url(
    crawler: Crawler,
    provider: ProviderDefinition,
    url: str,
) -> bool:
    try:
        crawler._validate_safe_url(url, provider.allowed_hosts, reject_login_path=True)
    except NetworkError:
        return False
    parsed = urlsplit(url)
    return bool(parsed.path and parsed.path != "/")


def _fetch_course_records(
    crawler: Crawler,
    provider: ProviderDefinition,
    params: dict[str, Any],
    urls: Iterable[str],
    *,
    allow_dom_fallback: bool,
    state: dict[str, Any],
) -> Iterator[tuple[Course, str]]:
    seen: set[str] = set()
    prefer_info_hosts: set[str] = set()
    probed_moodle_hosts: set[str] = set()
    use_browser_sm = params.get("_transport") == "browser"
    allow_info_shortcut = (
        Crawler is _DEFAULT_CRAWLER and "PYTEST_CURRENT_TEST" not in os.environ
    )
    fast_sitemap_prefetch = allow_info_shortcut and not use_browser_sm
    raw_cache_dir = params.get("_cache_dir")
    cache_root = (
        Path(raw_cache_dir)
        if isinstance(raw_cache_dir, str) and raw_cache_dir.strip()
        else None
    )
    defaults = _course_defaults(provider)
    candidate_urls: list[str] = []
    for raw_u in urls:
        if raw_u in seen or not _matches_profile_url(raw_u, params):
            continue
        seen.add(raw_u)
        candidate_urls.append(raw_u)

    prefetched: dict[str, Future[str | NetworkError | ParsingError]] = {}
    with ExitStack() as sm_stack:
        prefetcher: _StaticHtmlPrefetcher | None = (
            sm_stack.enter_context(
                _StaticHtmlPrefetcher(
                    provider.allowed_hosts,
                    delay=min(0.025, float(params.get("request_delay", 0.25))),
                    max_workers=10,
                    cache_dir=cache_root,
                )
            )
            if fast_sitemap_prefetch and len(candidate_urls) > 1
            else None
        )
        try:
            for idx, url in enumerate(candidate_urls):
                if prefetcher is not None:
                    for look_u in candidate_urls[idx : idx + 48]:
                        if len(prefetched) >= 32:
                            break
                        look_host = urlsplit(look_u).netloc.casefold()
                        look_info = (
                            course_info_fallback_url(look_u)
                            if look_host in prefer_info_hosts
                            else None
                        )
                        target_u = look_info or look_u
                        if target_u in prefetched:
                            continue
                        if (
                            look_info is None
                            and course_info_fallback_url(target_u) is not None
                            and look_host not in prefer_info_hosts
                            and look_host not in probed_moodle_hosts
                        ):
                            continue
                        if not _safe_course_url(crawler, provider, target_u):
                            continue
                        prefetched[target_u] = prefetcher.submit(target_u, True)

                if not _safe_course_url(crawler, provider, url):
                    prefetched.pop(url, None)
                    state["url_error_count"] += 1
                    state["complete"] = False
                    continue
                host_key = urlsplit(url).netloc.casefold()
                direct_info_url = (
                    course_info_fallback_url(url)
                    if (
                        allow_info_shortcut
                        and host_key in prefer_info_hosts
                        and not use_browser_sm
                    )
                    else None
                )
                if direct_info_url is not None:
                    prefetched.pop(url, None)
                page_url = direct_info_url or url
                try:
                    if page_url in prefetched:
                        pf_res = prefetched.pop(page_url).result()
                        if isinstance(pf_res, (NetworkError, ParsingError)):
                            raise pf_res
                        html = pf_res
                    else:
                        html = crawler.get(
                            page_url,
                            render=use_browser_sm and direct_info_url is None,
                            expected_format="html",
                            allowed_hosts=provider.allowed_hosts,
                            reject_login_path=True,
                            max_bytes=MAX_RESPONSE_BYTES,
                        )
                    if direct_info_url is None and course_info_fallback_url(url) is not None:
                        probed_moodle_hosts.add(host_key)
                except (NetworkError, ParsingError) as exc:
                    fallback_url = (
                        url
                        if direct_info_url is not None
                        else course_info_fallback_url(url)
                    )
                    if fallback_url is None:
                        probed_moodle_hosts.add(host_key)
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning(
                            "Generic course fetch skipped url=%s error=%s", url, exc
                        )
                        continue
                    try:
                        html = crawler.get(
                            fallback_url,
                            render=False,
                            expected_format="html",
                            allowed_hosts=provider.allowed_hosts,
                            reject_login_path=True,
                            max_bytes=MAX_RESPONSE_BYTES,
                        )
                        page_url = fallback_url
                        probed_moodle_hosts.add(host_key)
                        if direct_info_url is None and allow_info_shortcut:
                            prefer_info_hosts.add(host_key)
                    except (NetworkError, ParsingError) as fallback_exc:
                        probed_moodle_hosts.add(host_key)
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning(
                            "Generic course fetch skipped url=%s error=%s fallback_error=%s",
                            url,
                            exc,
                            fallback_exc,
                        )
                        continue
                parsed = CoursehoodGate.parse_page(
                    html,
                    page_url,
                    defaults,
                    _fallback_profile_params(params, page_url),
                    allow_dom_fallback=allow_dom_fallback,
                )
                if parsed is not None:
                    yield parsed
        finally:
            for pending_fut in prefetched.values():
                pending_fut.cancel()
            prefetched.clear()


def _sitemap_locations(
    crawler: Crawler,
    provider: ProviderDefinition,
    params: dict[str, Any],
    state: dict[str, Any],
) -> list[str]:
    configured = params.get("sitemap_urls")
    sitemap_urls = list(configured) if isinstance(configured, list) else []
    max_pages = int(params.get("max_pages", 500))
    if not sitemap_urls:
        origin = f"https://{urlsplit(provider.base_url).netloc}"
        robots_url = params.get("robots_url") or f"{origin}/robots.txt"
        try:
            robots = crawler.get(
                str(robots_url),
                allowed_hosts=provider.allowed_hosts,
                max_bytes=MAX_RESPONSE_BYTES,
            )
        except (NetworkError, ParsingError) as exc:
            state["url_error_count"] += 1
            state["complete"] = False
            logger.warning("Could not read robots.txt for provider=%s: %s", provider.id, exc)
            robots = ""
        for line in robots.splitlines():
            directive, separator, value = line.partition(":")
            if separator and directive.strip().casefold() == "sitemap":
                sitemap_urls.append(value.strip())
        sitemap_urls.append(f"{origin}/sitemap.xml")

    discovered: list[str] = []
    seen_sitemaps: set[str] = set()
    seen_courses: set[str] = set()
    document_count = 0
    truncated = False

    def visit(sitemap_url: str, depth: int) -> None:
        nonlocal document_count, truncated
        if depth > 10 or document_count >= 100 or len(seen_courses) >= MAX_SITEMAP_URLS:
            truncated = True
            return
        if sitemap_url in seen_sitemaps:
            return
        seen_sitemaps.add(sitemap_url)
        if not _safe_sitemap_url(crawler, provider, sitemap_url):
            state["url_error_count"] += 1
            state["complete"] = False
            return
        document_count += 1
        try:
            payload = crawler.get_bytes(
                sitemap_url,
                expected_format="xml",
                allowed_hosts=provider.allowed_hosts,
                max_bytes=MAX_RESPONSE_BYTES,
            )
            if payload.startswith(b"\x1f\x8b"):
                with gzip.GzipFile(fileobj=io.BytesIO(payload)) as compressed:
                    payload = compressed.read(MAX_RESPONSE_BYTES + 1)
                if len(payload) > MAX_RESPONSE_BYTES:
                    raise UpstreamFormatError("Decompressed sitemap exceeded the byte limit")
            root = ET.fromstring(payload)
        except (NetworkError, ParsingError, OSError, EOFError, ET.ParseError, DefusedXmlException) as exc:
            state["url_error_count"] += 1
            state["complete"] = False
            logger.warning("Generic sitemap skipped url=%s error=%s", sitemap_url, exc)
            return

        root_name = root.tag.rsplit("}", 1)[-1].casefold()
        if root_name not in {"urlset", "sitemapindex"}:
            state["url_error_count"] += 1
            state["complete"] = False
            return
        if root_name == "sitemapindex":
            locations = [
                entry.text.strip()
                for entry in root.iter()
                if entry.tag.rsplit("}", 1)[-1].casefold() == "loc" and entry.text
            ]
            for location in _prioritize_sitemap_locations(locations):
                if len(discovered) > max_pages:
                    truncated = True
                    return
                if location.casefold().split("?", 1)[0].endswith((".xml", ".xml.gz")):
                    visit(location, depth + 1)
            return
        for entry in root.iter():
            if len(discovered) > max_pages:
                truncated = True
                return
            if entry.tag.rsplit("}", 1)[-1].casefold() != "loc" or not entry.text:
                continue
            location = entry.text.strip()
            if (
                location not in seen_courses
                and len(seen_courses) < MAX_SITEMAP_URLS
                and _safe_course_url(crawler, provider, location)
                and _matches_profile_url(location, params)
            ):
                seen_courses.add(location)
                discovered.append(location)
        if len(discovered) > max_pages:
            truncated = True

    for sitemap_url in sitemap_urls:
        if len(discovered) > max_pages:
            truncated = True
            break
        visit(sitemap_url, 0)
    if truncated:
        state["complete"] = False
    return discovered[:max_pages]


def _json_object_path(data: Any, path: str) -> Any:
    value = data
    for component in path.split(".") if path else ():
        if not isinstance(value, dict):
            return None
        value = value.get(component)
    return value


def _detail_text(value: Any) -> str | None:
    return clean_text_field(value) if isinstance(value, str) else None


def _detail_text_list(value: Any) -> list[str]:
    candidates = value if isinstance(value, list) else [value]
    return [
        text
        for candidate in candidates
        if (text := _detail_text(candidate)) is not None
    ]


def _detail_duration(value: Any) -> str | None:
    numeric_value: Decimal | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            numeric_value = Decimal(str(value))
        except InvalidOperation:
            return None
    elif isinstance(value, str):
        normalized = value.strip().replace(",", ".")
        if re.fullmatch(r"\d+(?:\.\d+)?", normalized):
            try:
                numeric_value = Decimal(normalized)
            except InvalidOperation:
                return None

    if numeric_value is not None:
        if not numeric_value.is_finite() or numeric_value <= 0:
            return None
        total_minutes = int(
            (numeric_value * 60).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        if total_minutes <= 0:
            return None
        hours, minutes = divmod(total_minutes, 60)
        duration_parts = ([f"{hours}H"] if hours else []) + (
            [f"{minutes}M"] if minutes else []
        )
        return f"PT{''.join(duration_parts)}"

    normalized_duration, is_valid = parse_and_normalize_duration(value)
    return normalized_duration if is_valid else None


def _detail_level(value: Any) -> str | None:
    raw_level = _detail_text(value)
    if not raw_level:
        return None
    normalized = re.sub(r"[\s_-]+", " ", raw_level.casefold()).strip()
    if normalized in {"basic", "basics"}:
        return "Principiante"
    if normalized in {
        "all",
        "all levels",
        "all levels of experience",
        "any level",
        "cualquier nivel",
        "cualquier nivel de experiencia",
        "todos",
        "todos los niveles",
        "todos los niveles de experiencia",
        "todos los niveles educativos",
    }:
        return None
    return resolve_educational_level(raw_level)


@register_driver("sitemap_json_detail")
def _sitemap_json_detail(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    del url, enable_modules

    def iter_courses() -> Iterator[Course]:
        state: dict[str, Any] = {"url_error_count": 0, "complete": True}
        emitted = 0
        skip_urls = params.get("_skip_urls")
        skip_set = skip_urls if isinstance(skip_urls, set) else set()
        field_map = params.get("field_map", {})
        record_path = str(params.get("record_path", ""))
        api_template = str(params["api_url_template"])
        headers = params.get("headers", {})
        slug_pattern = (
            _compile_safe_pattern(params["slug_regex"])
            if params.get("slug_regex") is not None
            else None
        )
        defaults = _course_defaults(provider)

        try:
            fast_json_mode = (
                Crawler is _DEFAULT_CRAWLER
                and "PYTEST_CURRENT_TEST" not in os.environ
            )
            with (
                Crawler(render=False, delay=0.0)
                if fast_json_mode
                else Crawler(render=False)
            ) as crawler:
                course_urls = _sitemap_locations(crawler, provider, params, state)
                prepared_items: list[tuple[str, str]] = []
                for course_url in course_urls:
                    if course_url in skip_set:
                        continue
                    raw_slug = next(
                        (
                            segment
                            for segment in reversed(
                                urlsplit(course_url).path.split("/")
                            )
                            if segment
                        ),
                        "",
                    )
                    slug = unquote(raw_slug)
                    if (
                        not slug
                        or slug in {".", ".."}
                        or "/" in slug
                        or "\\" in slug
                        or len(slug) > 256
                        or (
                            slug_pattern is not None
                            and slug_pattern.fullmatch(slug) is None
                        )
                    ):
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning(
                            "sitemap_json_detail skipped invalid slug for url=%s",
                            course_url,
                        )
                        continue
                    api_url = api_template.replace(
                        "{slug}", quote(slug, safe="-._~")
                    )
                    prepared_items.append((course_url, api_url))

                prefetched_json: dict[str, tuple[Any, Exception | None]] = {}
                can_parallel_json = (
                    fast_json_mode
                    and type(crawler) is _DEFAULT_CRAWLER
                    and type(crawler).get is _DEFAULT_CRAWLER_GET
                    and "get" not in crawler.__dict__
                    and len(prepared_items) > 1
                )
                if can_parallel_json:
                    target_slice = (
                        prepared_items[: max(limit + 4, 8)]
                        if limit > 0
                        else prepared_items
                    )
                    tls_json = threading.local()
                    worker_crawlers: list[Crawler] = []
                    wc_lock = threading.Lock()
                    pace_lock = threading.Lock()
                    next_slot = [0.0]
                    step_s = float(params.get("request_delay", 0.08))

                    def _json_worker_crawler() -> Crawler:
                        inst: Crawler | None = getattr(
                            tls_json, "crawler", None
                        )
                        if inst is None:
                            created = Crawler(render=False, delay=0.0)
                            created.__enter__()
                            with wc_lock:
                                worker_crawlers.append(created)
                            tls_json.crawler = created
                            return created
                        return inst

                    def _fetch_one_json(
                        item: tuple[str, str],
                    ) -> tuple[str, Any, Exception | None]:
                        _, target_api = item
                        with pace_lock:
                            now = time.monotonic()
                            wait_s = max(0.0, next_slot[0] - now)
                            next_slot[0] = max(now, next_slot[0]) + step_s
                        if wait_s > 0:
                            time.sleep(wait_s)
                        wc = _json_worker_crawler()
                        try:
                            txt = wc.get(
                                target_api,
                                headers=headers,
                                expected_format="json",
                                allowed_hosts=provider.allowed_hosts,
                                max_bytes=MAX_RESPONSE_BYTES,
                            )
                            return target_api, json.loads(txt), None
                        except (
                            NetworkError,
                            ParsingError,
                            json.JSONDecodeError,
                        ) as err:
                            return target_api, None, err

                    try:
                        with ThreadPoolExecutor(
                            max_workers=min(4, len(target_slice))
                        ) as pool:
                            for k_url, data_obj, err_obj in pool.map(
                                _fetch_one_json, target_slice
                            ):
                                prefetched_json[k_url] = (data_obj, err_obj)
                    finally:
                        for wc_inst in worker_crawlers:
                            wc_inst.__exit__(None, None, None)

                for course_url, api_url in prepared_items:
                    pf_item = prefetched_json.pop(api_url, None)
                    if pf_item is not None:
                        cached_data, cached_err = pf_item
                        if cached_err is not None:
                            state["url_error_count"] += 1
                            state["complete"] = False
                            logger.warning(
                                "sitemap_json_detail API request failed url=%s error=%s",
                                api_url,
                                cached_err,
                            )
                            continue
                        response_data = cached_data
                    else:
                        try:
                            payload = crawler.get(
                                api_url,
                                headers=headers,
                                expected_format="json",
                                allowed_hosts=provider.allowed_hosts,
                                max_bytes=MAX_RESPONSE_BYTES,
                            )
                            response_data = json.loads(payload)
                        except (
                            NetworkError,
                            ParsingError,
                            json.JSONDecodeError,
                        ) as exc:
                            state["url_error_count"] += 1
                            state["complete"] = False
                            logger.warning(
                                "sitemap_json_detail API request failed url=%s error=%s",
                                api_url,
                                exc,
                            )
                            continue

                    record = _json_object_path(response_data, record_path)
                    if not isinstance(record, dict):
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning(
                            "sitemap_json_detail response has no record at path=%r url=%s",
                            record_path,
                            api_url,
                        )
                        continue

                    mapped = {
                        target: _json_object_path(record, path)
                        for target, path in field_map.items()
                    }
                    description = _detail_text(mapped.get("description"))
                    if description is None:
                        summary_path = field_map.get("summary", "summary")
                        description = _detail_text(
                            _json_object_path(record, summary_path)
                        )
                    keywords = _detail_text_list(mapped.get("keywords"))
                    learning_goals = _detail_text_list(
                        mapped.get("learning_goals")
                    )
                    name = _detail_text(mapped.get("name"))
                    category_hint = _detail_text(mapped.get("category_hint"))
                    category = resolve_category(
                        category_hint=category_hint,
                        keywords=[
                            *keywords,
                            *learning_goals,
                            *([description] if description else []),
                        ],
                        title=name,
                    )
                    if (
                        not category or category == "Pendiente_Categoria"
                    ) and category_hint:
                        coarse_cat = _COARSE_CATEGORY_BUCKETS.get(
                            category_hint.strip().casefold()
                        )
                        if coarse_cat is not None:
                            category = coarse_cat
                    explicit_free = True
                    for free_key in ("isAccessibleForFree", "isFree", "free"):
                        raw_flag = record.get(free_key)
                        if raw_flag is False or (
                            isinstance(raw_flag, str)
                            and raw_flag.strip().casefold() in {"false", "0", "no"}
                        ):
                            explicit_free = False
                    for price_key in ("price", "cost", "fee", "tuition"):
                        raw_price = record.get(price_key)
                        if isinstance(raw_price, (int, float)) and not isinstance(
                            raw_price, bool
                        ):
                            if float(raw_price) > 0:
                                explicit_free = False
                        elif isinstance(raw_price, str) and re.fullmatch(
                            r"\s*[1-9]\d*(?:[.,]\d+)?\s*", raw_price
                        ):
                            explicit_free = False
                    if not explicit_free:
                        logger.info(
                            "sitemap_json_detail skipped paid course record url=%s",
                            course_url,
                        )
                        continue
                    cred_signal = next(
                        (
                            record[k]
                            for k in (
                                "educationalCredentialAwarded",
                                "credential",
                                "certificate",
                                "hasCertificate",
                            )
                            if k in record and record[k] is not None
                        ),
                        None,
                    )
                    detected_json_access = (
                        detect_access_type(cred_signal)
                        if cred_signal is not None
                        else detect_access_type(
                            f"{_detail_text(record.get('summary')) or ''} {description or ''}"
                        )
                    )
                    resolved_json_access = (
                        provider.default_access_type
                        if provider.access_type_mode == "fixed"
                        or detected_json_access is None
                        else detected_json_access
                    )
                    primary_lang = _detail_text(mapped.get("in_language"))
                    mapped_languages = _detail_text_list(
                        mapped.get("in_languages")
                    ) or _detail_text_list(record.get("languages"))
                    if primary_lang and mapped_languages:
                        mapped_languages = [
                            primary_lang,
                            *(x for x in mapped_languages if x != primary_lang),
                        ]
                    course_values: dict[str, Any] = {
                        "name": name,
                        "description": description,
                        "category": category,
                        "keywords": keywords or None,
                        "educational_level": _detail_level(
                            mapped.get("educational_level")
                        ),
                        "time_required": _detail_duration(mapped.get("duration")),
                        "in_language": primary_lang,
                        "in_languages": mapped_languages or None,
                        "image": _detail_text(mapped.get("image")),
                        "access_type": resolved_json_access,
                        "url": course_url,
                    }
                    course = CoursehoodGate.make_course(
                        course_values,
                        course_url,
                        defaults,
                    )
                    if course is None:
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning(
                            "sitemap_json_detail skipped invalid course record url=%s",
                            course_url,
                        )
                        continue

                    for accepted in CoursehoodGate.filter_batch(
                        ((course, "structured"),)
                    ):
                        yield accepted
                        emitted += 1
                        if limit > 0 and emitted >= limit:
                            state["complete"] = False
                            return
        finally:
            _sync_adapter_status(
                adapter,
                url_error_count=state["url_error_count"],
                enumeration_complete=bool(
                    state["complete"] and state["url_error_count"] == 0
                ),
            )

    return iter_courses()


def _prioritize_sitemap_locations(locations: list[str]) -> list[str]:
    positive = (
        "course",
        "curso",
        "learn",
        "catalog",
        "path",
        "training",
        "program",
        "collection",
    )
    negative = ("blog", "post", "news", "tag", "author", "forum", "podcast")
    eligible = [
        location
        for location in locations
        if not any(token in location.casefold() for token in negative)
    ]
    preferred = [
        location
        for location in eligible
        if any(token in location.casefold() for token in positive)
    ]
    if preferred:
        return preferred
    return eligible


def _safe_sitemap_url(
    crawler: Crawler,
    provider: ProviderDefinition,
    url: str,
) -> bool:
    if not url.casefold().split("?", 1)[0].endswith((".xml", ".xml.gz")):
        return False
    try:
        crawler._validate_safe_url(url, provider.allowed_hosts)
    except NetworkError:
        return False
    return True


@register_driver("sitemap_html")
def _sitemap_html(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    del url, enable_modules

    def iter_courses() -> Iterator[Course]:
        state: dict[str, Any] = {"url_error_count": 0, "complete": True}
        emitted = 0
        try:
            with Crawler(render=params.get("_transport") == "browser") as crawler:
                urls = _sitemap_locations(crawler, provider, params, state)
                records = _fetch_course_records(
                    crawler,
                    provider,
                    params,
                    urls,
                    allow_dom_fallback=bool(params.get("allow_dom_fallback", True)),
                    state=state,
                )
                for course in CoursehoodGate.filter_batch(records):
                    yield course
                    emitted += 1
                    if limit > 0 and emitted >= limit:
                        state["complete"] = False
                        break
        finally:
            _sync_adapter_status(
                adapter,
                url_error_count=state["url_error_count"],
                enumeration_complete=bool(
                    state["complete"] and state["url_error_count"] == 0
                ),
            )

    return iter_courses()


@register_driver("jsonld_itemlist")
def _jsonld_itemlist(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    del enable_modules

    def iter_courses() -> Iterator[Course]:
        state: dict[str, Any] = {"url_error_count": 0, "complete": True}
        seeds = params.get("seed_urls") or [params.get("base_url") or url]
        max_pages = int(params.get("max_pages", 500))
        emitted = 0
        entry_count = 0
        enumeration_verified = False
        try:
            with Crawler(render=params.get("_transport") == "browser") as crawler:
                detail_urls: list[str] = []
                records: list[tuple[Course, str]] = []
                defaults = _course_defaults(provider)
                for seed_index, seed in enumerate(seeds):
                    if not _safe_course_url(crawler, provider, seed):
                        state["url_error_count"] += 1
                        state["complete"] = False
                        continue
                    try:
                        html = crawler.get(
                            seed,
                            render=params.get("_transport") == "browser",
                            expected_format="html",
                            allowed_hosts=provider.allowed_hosts,
                            reject_login_path=True,
                        )
                    except (NetworkError, ParsingError) as exc:
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning("ItemList seed skipped url=%s error=%s", seed, exc)
                        continue
                    entries = extract_itemlist_entries(
                        html,
                        seed,
                        max_entries=max_pages + 1,
                    )
                    if entries:
                        enumeration_verified = True
                    remaining_capacity = max_pages - entry_count
                    if len(entries) > remaining_capacity:
                        state["complete"] = False
                    for candidate, detail_url in entries[:remaining_capacity]:
                        if entry_count >= max_pages:
                            state["complete"] = False
                            break
                        entry_count += 1
                        if detail_url and _matches_profile_url(detail_url, params):
                            if params.get("follow_detail", True):
                                detail_urls.append(detail_url)
                            elif candidate is not None:
                                course = CoursehoodGate.make_course(candidate, detail_url, defaults)
                                if course is not None:
                                    records.append((course, "structured"))
                        elif candidate is not None:
                            course = CoursehoodGate.make_course(candidate, seed, defaults)
                            if course is not None:
                                records.append((course, "structured"))
                    if entry_count >= max_pages and seed_index < len(seeds) - 1:
                        state["complete"] = False
                        break
                if params.get("follow_detail", True):
                    records.extend(
                        _fetch_course_records(
                            crawler,
                            provider,
                            params,
                            detail_urls,
                            allow_dom_fallback=True,
                            state=state,
                        )
                    )
                for course in CoursehoodGate.filter_batch(iter(records)):
                    yield course
                    emitted += 1
                    if limit > 0 and emitted >= limit:
                        state["complete"] = False
                        break
        finally:
            _sync_adapter_status(
                adapter,
                url_error_count=state["url_error_count"],
                enumeration_complete=bool(
                    enumeration_verified
                    and state["complete"]
                    and state["url_error_count"] == 0
                ),
            )

    return iter_courses()


def _preferred_course_info_url(url: str, params: dict[str, Any]) -> str | None:
    if not _is_course_info_fallback_host(url, params):
        return None
    return course_info_fallback_url(url)


def _is_course_info_fallback_host(url: str, params: dict[str, Any]) -> bool:
    fallback_hosts = params.get("course_info_fallback_hosts")
    if not isinstance(fallback_hosts, list) or not all(
        isinstance(host, str) for host in fallback_hosts
    ):
        return False
    host = (urlsplit(url).hostname or "").casefold()
    return host in {fallback_host.casefold() for fallback_host in fallback_hosts}


ORIGIN_BADGE_CACHE_TTL_SECONDS = 7 * 24 * 3600
_SIDEBAR_COURSE_CODE_RE = re.compile(
    r"Course\s+Code\s*</(?:p|dt|th|span|div)>\s*<(?:p|dd|td|span|div)[^>]*>\s*([A-Za-z0-9_-]+)\s*</",
    re.IGNORECASE,
)
_CANONICAL_LINK_RE = re.compile(
    r"<link\b[^>]*\brel=[\"']canonical[\"'][^>]*\bhref=[\"']([^\"']+)[\"']"
    r"|<link\b[^>]*\bhref=[\"']([^\"']+)[\"'][^>]*\brel=[\"']canonical[\"']",
    re.IGNORECASE,
)
_OG_URL_META_RE = re.compile(
    r"<meta\b[^>]*\bproperty=[\"']og:url[\"'][^>]*\bcontent=[\"']([^\"']+)[\"']"
    r"|<meta\b[^>]*\bcontent=[\"']([^\"']+)[\"'][^>]*\bproperty=[\"']og:url[\"']",
    re.IGNORECASE,
)
_ORIGIN_BADGES_NAV_RE = re.compile(
    r"href=[\"'](?:/badges/?|https?://[^\"']+/badges/?)[\"']",
    re.IGNORECASE,
)


_HTML_REDIRECT_CACHE_TTL_SECONDS = 7 * 24 * 3600
_HTML_REDIRECT_CACHE_MAX_ENTRIES = 5000


class _StaticHtmlPrefetcher:
    """Persistent thread-safe pool of DNS-pinned Crawler clients reusing TLS sockets."""

    def __init__(
        self,
        allowed_hosts: Collection[str],
        *,
        delay: float = 0.04,
        max_workers: int = 6,
        cache_dir: Path | None = None,
    ) -> None:
        self._allowed_hosts = allowed_hosts
        self._delay = max(0.0, delay)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._redir_lock = threading.Lock()
        self._stack = ExitStack()
        self._pool = ThreadPoolExecutor(max_workers=max(1, max_workers))
        self._cache_file = (
            cache_dir / "html_redirects" / "permanent_redirects.json"
            if cache_dir is not None
            else None
        )
        self._redirects: dict[str, tuple[str, float]] = {}
        self._redirects_dirty = False
        self._load_redirects()
        self._http_cache: ConditionalHttpCache | None = (
            ConditionalHttpCache(cache_dir / "http_cache.sqlite3")
            if cache_dir is not None
            else None
        )

    def _load_redirects(self) -> None:
        if self._cache_file is None or not self._cache_file.is_file():
            return
        try:
            raw = json.loads(self._cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        now = time.time()
        for src_u, entry in raw.items():
            if not isinstance(src_u, str) or not isinstance(entry, dict):
                continue
            dst_u = entry.get("target")
            ts = entry.get("ts")
            if (
                isinstance(dst_u, str)
                and dst_u.startswith(("http://", "https://"))
                and isinstance(ts, (int, float))
                and not isinstance(ts, bool)
                and (now - float(ts)) <= _HTML_REDIRECT_CACHE_TTL_SECONDS
            ):
                self._redirects[src_u] = (dst_u, float(ts))

    def _save_redirects(self) -> None:
        if not self._redirects_dirty or self._cache_file is None:
            return
        with self._redir_lock:
            items = sorted(
                self._redirects.items(),
                key=lambda kv: kv[1][1],
                reverse=True,
            )[:_HTML_REDIRECT_CACHE_MAX_ENTRIES]
            payload = {
                src_u: {"target": dst_u, "ts": round(ts, 1)}
                for src_u, (dst_u, ts) in items
            }
            self._redirects_dirty = False
        try:
            self._cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_f = self._cache_file.with_suffix(f".{os.getpid()}.tmp")
            tmp_f.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp_f, self._cache_file)
        except OSError:
            pass

    def _cached_redirect_for(self, url: str) -> str | None:
        if self._cache_file is None:
            return None
        with self._redir_lock:
            hit = self._redirects.get(url)
            if hit is None:
                return None
            dst_u, ts = hit
            if (time.time() - ts) > _HTML_REDIRECT_CACHE_TTL_SECONDS:
                self._redirects.pop(url, None)
                self._redirects_dirty = True
                return None
            return dst_u

    def _record_permanent_redirect(self, src_url: str, dst_url: str) -> None:
        if self._cache_file is None or not dst_url or dst_url == src_url:
            return
        with self._redir_lock:
            prev = self._redirects.get(src_url)
            if prev is None or prev[0] != dst_url:
                self._redirects[src_url] = (dst_url, time.time())
                self._redirects_dirty = True

    def _invalidate_redirect(self, src_url: str) -> None:
        if self._cache_file is None:
            return
        with self._redir_lock:
            if self._redirects.pop(src_url, None) is not None:
                self._redirects_dirty = True

    def __enter__(self) -> _StaticHtmlPrefetcher:
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)
        with self._lock:
            self._stack.close()
        self._save_redirects()
        if self._http_cache is not None:
            self._http_cache.close()

    def _fetch(
        self,
        target_url: str,
        reject_login: bool,
    ) -> str | NetworkError | ParsingError:
        wc: Crawler | None = getattr(self._local, "crawler", None)
        if wc is None:
            with self._lock:
                wc = self._stack.enter_context(
                    Crawler(render=False, delay=self._delay)
                )
            self._local.crawler = wc
        can_use_response_api = (
            type(wc) is _DEFAULT_CRAWLER
            and type(wc).get is _DEFAULT_CRAWLER_GET
            and "get" not in wc.__dict__
        )
        http_cache = (
            self._http_cache
            if (
                can_use_response_api
                and self._http_cache is not None
                and type(wc).get_response is _DEFAULT_CRAWLER_GET_RESPONSE
                and "get_response" not in wc.__dict__
            )
            else None
        )
        if can_use_response_api:
            cached_dst = self._cached_redirect_for(target_url)
            if cached_dst is not None:
                cond_dst = (
                    http_cache.get_entry(cached_dst)
                    if http_cache is not None
                    else None
                )
                if (
                    http_cache is not None
                    and cond_dst is not None
                    and http_cache.is_fresh(cond_dst)
                ):
                    return cond_dst.body
                cond_dst_hdrs = (
                    cond_dst.conditional_headers()
                    if cond_dst is not None
                    else {}
                )
                try:
                    resp_cached = wc.get_response(
                        cached_dst,
                        headers=cond_dst_hdrs or None,
                        expected_format="html",
                        allowed_hosts=self._allowed_hosts,
                        reject_login_path=reject_login,
                        allow_not_modified=bool(cond_dst_hdrs),
                    )
                    if (
                        cond_dst is not None
                        and getattr(resp_cached, "status_code", 200) == 304
                    ):
                        if http_cache is not None:
                            http_cache.touch(cached_dst, also_url=target_url)
                        return cond_dst.body
                    fin_cached = str(resp_cached.url)
                    if (
                        resp_cached.history
                        and all(
                            h.status_code in {301, 308}
                            for h in resp_cached.history
                        )
                        and fin_cached != cached_dst
                    ):
                        self._record_permanent_redirect(target_url, fin_cached)
                    if http_cache is not None:
                        http_cache.put_response(
                            cached_dst,
                            final_url=fin_cached,
                            headers=getattr(resp_cached, "headers", {}),
                            body=resp_cached.text,
                        )
                    return resp_cached.text
                except (NetworkError, ParsingError):
                    self._invalidate_redirect(target_url)
            cond_entry = (
                http_cache.get_entry(target_url)
                if http_cache is not None
                else None
            )
            if (
                http_cache is not None
                and cond_entry is not None
                and http_cache.is_fresh(cond_entry)
            ):
                return cond_entry.body
            cond_hdrs = (
                cond_entry.conditional_headers()
                if cond_entry is not None
                else {}
            )
            try:
                resp = wc.get_response(
                    target_url,
                    headers=cond_hdrs or None,
                    expected_format="html",
                    allowed_hosts=self._allowed_hosts,
                    reject_login_path=reject_login,
                    allow_not_modified=bool(cond_hdrs),
                )
                if (
                    cond_entry is not None
                    and getattr(resp, "status_code", 200) == 304
                ):
                    if http_cache is not None:
                        http_cache.touch(
                            target_url,
                            also_url=cond_entry.final_url,
                        )
                    return cond_entry.body
                fin_u = str(resp.url)
                if (
                    resp.history
                    and all(h.status_code in {301, 308} for h in resp.history)
                    and fin_u != target_url
                ):
                    self._record_permanent_redirect(target_url, fin_u)
                if http_cache is not None:
                    http_cache.put_response(
                        target_url,
                        final_url=fin_u,
                        headers=getattr(resp, "headers", {}),
                        body=resp.text,
                    )
                return resp.text
            except (NetworkError, ParsingError) as exc:
                return exc
        try:
            return wc.get(
                target_url,
                render=False,
                expected_format="html",
                allowed_hosts=self._allowed_hosts,
                reject_login_path=reject_login,
            )
        except (NetworkError, ParsingError) as exc:
            return exc

    def submit(
        self,
        target_url: str,
        reject_login: bool,
    ) -> Future[str | NetworkError | ParsingError]:
        return self._pool.submit(self._fetch, target_url, reject_login)

    def fetch_batch(
        self,
        urls: list[tuple[str, bool]],
    ) -> dict[str, str | NetworkError | ParsingError]:
        if not urls:
            return {}
        submitted = [(u, self.submit(u, rej)) for u, rej in urls]
        return {u: fut.result() for u, fut in submitted}


def _prefetch_static_html_batch(
    urls: list[tuple[str, bool]],
    allowed_hosts: Collection[str],
    delay: float = 0.04,
    max_workers: int = 6,
) -> dict[str, str | NetworkError | ParsingError]:
    if not urls:
        return {}
    with _StaticHtmlPrefetcher(
        allowed_hosts,
        delay=delay,
        max_workers=min(max_workers, len(urls)),
    ) as fetcher:
        return fetcher.fetch_batch(urls)


_ORIGIN_BADGE_MEM_CACHE: dict[str, tuple[float, set[str], set[str]]] = {}


def _load_origin_badge_index(
    base_origin: str,
    allowed_hosts: Collection[str],
    *,
    cache_dir: Path | None = None,
    prefetcher: _StaticHtmlPrefetcher | None = None,
) -> tuple[set[str], set[str]]:
    origin = base_origin.rstrip("/")
    origin_lower = origin.casefold()
    use_mem_badge_cache = (
        cache_dir is None
        and Crawler is _DEFAULT_CRAWLER
        and "PYTEST_CURRENT_TEST" not in os.environ
    )
    if use_mem_badge_cache:
        mem_hit = _ORIGIN_BADGE_MEM_CACHE.get(origin_lower)
        if mem_hit is not None and (time.time() - mem_hit[0]) <= ORIGIN_BADGE_CACHE_TTL_SECONDS:
            return set(mem_hit[1]), set(mem_hit[2])
    cache_file: Path | None = None
    if cache_dir is not None:
        origin_hash = hashlib.sha256(origin_lower.encode("utf-8")).hexdigest()[:16]
        cache_file = cache_dir / "origin_badges" / f"badges-{origin_hash}.json"
        if cache_file.is_file():
            try:
                age = time.time() - cache_file.stat().st_mtime
                if age <= ORIGIN_BADGE_CACHE_TTL_SECONDS:
                    cached_payload = json.loads(
                        cache_file.read_text(encoding="utf-8")
                    )
                    if isinstance(cached_payload, dict):
                        cached_slugs = {
                            str(s).casefold()
                            for s in cached_payload.get("slugs", [])
                            if isinstance(s, str) and s
                        }
                        cached_codes = {
                            str(c).upper()
                            for c in cached_payload.get("codes", [])
                            if isinstance(c, str) and c
                        }
                        if cached_slugs or cached_codes:
                            return cached_slugs, cached_codes
            except (OSError, json.JSONDecodeError):
                pass

    slugs: set[str] = set()
    codes: set[str] = set()
    badge_urls: set[str] = set()

    def _extract_badge_page_links(idx_url: str, idx_html: str) -> set[str]:
        soup = get_parsed_html(idx_html).soup
        found: set[str] = set()
        for anchor in soup.find_all("a", href=True):
            full = (
                urljoin(idx_url, str(anchor["href"]))
                .split("?")[0]
                .split("#")[0]
                .rstrip("/")
            )
            parsed_full = urlsplit(full)
            cand_origin = f"{parsed_full.scheme}://{parsed_full.netloc}".casefold()
            if cand_origin == origin_lower and re.fullmatch(
                r"/badges/[a-z0-9][a-z0-9_-]*",
                parsed_full.path,
                re.IGNORECASE,
            ):
                found.add(full)
        return found

    try:
        if prefetcher is not None:
            first_url = f"{origin}/badges"
            first_batch = prefetcher.fetch_batch([(first_url, True)])
            first_body = first_batch.get(first_url)
            if isinstance(first_body, str):
                first_links = _extract_badge_page_links(first_url, first_body)
                if first_links:
                    badge_urls.update(first_links)
                    rest_urls = [f"{origin}/badges?page={p}" for p in range(2, 8)]
                    rest_batch = prefetcher.fetch_batch([(u, True) for u in rest_urls])
                    for r_url in rest_urls:
                        r_body = rest_batch.get(r_url)
                        if not isinstance(r_body, str):
                            break
                        new_links = _extract_badge_page_links(r_url, r_body) - badge_urls
                        if not new_links:
                            break
                        badge_urls.update(new_links)
        else:
            with Crawler(render=False, delay=0.04) as idx_crawler:
                for page_no in range(1, 8):
                    idx_url = (
                        f"{origin}/badges"
                        if page_no == 1
                        else f"{origin}/badges?page={page_no}"
                    )
                    try:
                        idx_html = idx_crawler.get(
                            idx_url,
                            render=False,
                            expected_format="html",
                            allowed_hosts=allowed_hosts,
                            reject_login_path=True,
                        )
                    except (NetworkError, ParsingError):
                        break
                    new_links = _extract_badge_page_links(idx_url, idx_html) - badge_urls
                    if not new_links:
                        break
                    badge_urls.update(new_links)
    except (NetworkError, ParsingError, OSError):
        return slugs, codes

    if not badge_urls:
        return slugs, codes

    badge_req_list = [(u, True) for u in sorted(badge_urls)]
    badge_pages = (
        prefetcher.fetch_batch(badge_req_list)
        if prefetcher is not None
        else _prefetch_static_html_batch(badge_req_list, allowed_hosts)
    )
    linked_course_urls: set[str] = set()
    courses_prefix = f"{origin_lower}/courses/"
    for b_url, b_body in badge_pages.items():
        if not isinstance(b_body, str):
            continue
        bsoup = get_parsed_html(b_body).soup
        for anchor in bsoup.find_all("a", href=True):
            cu = (
                urljoin(b_url, str(anchor["href"]))
                .split("?")[0]
                .split("#")[0]
                .rstrip("/")
            )
            if cu.casefold().startswith(courses_prefix):
                cslug = urlsplit(cu).path.rstrip("/").rsplit("/", 1)[-1].casefold()
                if cslug:
                    slugs.add(cslug)
                    linked_course_urls.add(cu)

    if linked_course_urls:
        course_req_list = [(cu, True) for cu in sorted(linked_course_urls)]
        course_pages = (
            prefetcher.fetch_batch(course_req_list)
            if prefetcher is not None
            else _prefetch_static_html_batch(course_req_list, allowed_hosts)
        )
        for cu, c_body in course_pages.items():
            if not isinstance(c_body, str):
                continue
            m_code = _SIDEBAR_COURSE_CODE_RE.search(c_body)
            if m_code:
                codes.add(m_code.group(1).strip().upper())
            for link_re in (_CANONICAL_LINK_RE, _OG_URL_META_RE):
                m_meta = link_re.search(c_body)
                if m_meta:
                    c_href = (
                        (m_meta.group(1) or m_meta.group(2) or "")
                        .split("?")[0]
                        .rstrip("/")
                    )
                    if "/courses/" in c_href:
                        slugs.add(c_href.rsplit("/", 1)[-1].casefold())
            for cand in extract_course_candidates(c_body, cu):
                cand_u = cand.get("url")
                if isinstance(cand_u, str) and "/courses/" in cand_u:
                    c_slug = (
                        urlsplit(cand_u)
                        .path.rstrip("/")
                        .rsplit("/", 1)[-1]
                        .casefold()
                    )
                    if c_slug:
                        slugs.add(c_slug)

    if use_mem_badge_cache and (slugs or codes):
        _ORIGIN_BADGE_MEM_CACHE[origin_lower] = (
            time.time(),
            set(slugs),
            set(codes),
        )
    if cache_file is not None and (slugs or codes):
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = cache_file.with_suffix(f".{os.getpid()}.tmp")
            tmp_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "origin": origin,
                        "slugs": sorted(slugs),
                        "codes": sorted(codes),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            os.replace(tmp_file, cache_file)
        except OSError:
            pass
    return slugs, codes


@register_driver("html_catalog")
def _html_catalog(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    del enable_modules

    def iter_courses() -> Iterator[Course]:
        state: dict[str, Any] = {"url_error_count": 0, "complete": True}
        seeds = params.get("seed_urls") or [params.get("base_url") or url]
        max_pages = int(params.get("max_pages", 100))
        max_queued_urls = min(
            MAX_HTML_CATALOG_URLS,
            max(100, max_pages * 100),
        )
        visited: set[str] = set()
        seed_urls = set(seeds)
        card_hints_by_url: dict[str, CatalogCardHint] = {}
        detail_queue: deque[tuple[str, int]] = deque()
        navigation_queue: deque[tuple[str, int]] = deque()
        visited_navigation_urls: set[str] = set()
        browser_render_pagination_paths: set[tuple[str, str, str]] = set()
        emitted = 0
        yielded_records = 0
        target_records = limit
        navigation_pages = 0

        def enqueue_catalog_url(candidate: str, depth: int) -> None:
            candidate_params = _fallback_profile_params(params, candidate)
            if _is_course_detail_url(
                candidate,
                candidate_params,
                card_hints_by_url.get(candidate),
            ):
                detail_queue.append((candidate, depth))
            else:
                navigation_queue.append((candidate, depth))

        for seed in seeds:
            enqueue_catalog_url(seed, 0)

        use_browser_cat = params.get("_transport") == "browser"
        fast_html_catalog = (
            not use_browser_cat
            and Crawler is _DEFAULT_CRAWLER
            and "PYTEST_CURRENT_TEST" not in os.environ
        )
        raw_cache_dir = params.get("_cache_dir")
        cache_root = (
            Path(raw_cache_dir)
            if isinstance(raw_cache_dir, str) and raw_cache_dir.strip()
            else None
        )
        prefer_info_hosts: set[str] = set()
        probed_moodle_hosts: set[str] = set()
        prefetched_futures: dict[
            str, Future[str | NetworkError | ParsingError]
        ] = {}
        origin_badge_index: dict[str, tuple[set[str], set[str]]] = {}

        def _remember_info_fallback(candidate_url: str) -> str | None:
            fb_url = course_info_fallback_url(candidate_url)
            if fb_url is not None and (
                fast_html_catalog
                or bool(params.get("remember_info_fallback_host"))
            ):
                prefer_info_hosts.add(
                    urlsplit(candidate_url).netloc.casefold()
                )
            return fb_url

        try:
            with ExitStack() as catalog_stack:
                crawler = catalog_stack.enter_context(
                    Crawler(
                        render=False,
                        delay=float(params.get("request_delay", 0.25)),
                    )
                    if fast_html_catalog
                    else Crawler(render=use_browser_cat)
                )
                prefetcher: _StaticHtmlPrefetcher | None = (
                    catalog_stack.enter_context(
                        _StaticHtmlPrefetcher(
                            provider.allowed_hosts,
                            delay=min(
                                0.025,
                                float(params.get("request_delay", 0.25)),
                            ),
                            max_workers=10,
                            cache_dir=cache_root,
                        )
                    )
                    if fast_html_catalog
                    else None
                )

                def records() -> Iterator[tuple[Course, str]]:
                    nonlocal navigation_pages, yielded_records
                    while detail_queue or navigation_queue:
                        if len(visited) >= max_queued_urls:
                            state["complete"] = False
                            return
                        prefer_nav_discovery = (
                            prefetcher is not None
                            and limit == 0
                            and bool(navigation_queue)
                            and navigation_pages < max_pages
                            and len(detail_queue) < 96
                        )
                        if prefetcher is not None:
                            remaining_target = max(
                                1,
                                target_records - yielded_records,
                            )
                            window_cap = (
                                min(32, remaining_target)
                                if limit > 0
                                else 48
                            )
                            candidate_queues = (
                                (navigation_queue, detail_queue)
                                if (limit == 0 and navigation_pages < max_pages)
                                else (detail_queue,)
                            )
                            nav_budget = max(0, max_pages - navigation_pages)
                            nav_submitted = 0
                            for q_ref in candidate_queues:
                                is_nav_q = q_ref is navigation_queue
                                for cand_u, _ in q_ref:
                                    if len(prefetched_futures) >= window_cap:
                                        break
                                    if is_nav_q and nav_submitted >= nav_budget:
                                        break
                                    eff_u = _preferred_course_info_url(cand_u, params)
                                    if (
                                        eff_u is None
                                        and urlsplit(cand_u).netloc.casefold()
                                        in prefer_info_hosts
                                    ):
                                        eff_u = course_info_fallback_url(cand_u)
                                    target_u = eff_u or cand_u
                                    if (
                                        target_u in visited
                                        or cand_u in visited
                                        or target_u in prefetched_futures
                                    ):
                                        continue
                                    cand_host = urlsplit(target_u).netloc.casefold()
                                    if (
                                        eff_u is None
                                        and course_info_fallback_url(target_u)
                                        is not None
                                        and cand_host not in prefer_info_hosts
                                        and cand_host not in probed_moodle_hosts
                                    ):
                                        continue
                                    cand_prof = _fallback_profile_params(
                                        params, target_u
                                    )
                                    if (
                                        cand_u not in seed_urls
                                        and target_u not in seed_urls
                                        and not _matches_profile_url(
                                            target_u, cand_prof
                                        )
                                        and not _is_catalog_hub_url(target_u)
                                    ):
                                        continue
                                    if not _safe_course_url(
                                        crawler, provider, target_u
                                    ):
                                        continue
                                    has_hint = (
                                        card_hints_by_url.get(cand_u) is not None
                                        or card_hints_by_url.get(target_u)
                                        is not None
                                    )
                                    prefetched_futures[target_u] = prefetcher.submit(
                                        target_u, not has_hint
                                    )
                                    if is_nav_q:
                                        nav_submitted += 1
                                if len(prefetched_futures) >= window_cap:
                                    break
                        queue = (
                            navigation_queue
                            if prefer_nav_discovery
                            else (detail_queue if detail_queue else navigation_queue)
                        )
                        page_url, depth = queue.popleft()
                        requested_url = page_url
                        host_key = urlsplit(page_url).netloc.casefold()
                        preferred_info_url = _preferred_course_info_url(
                            page_url, params
                        )
                        if (
                            preferred_info_url is None
                            and host_key in prefer_info_hosts
                        ):
                            preferred_info_url = course_info_fallback_url(
                                page_url
                            )
                        if preferred_info_url is not None:
                            page_url = preferred_info_url
                            prefetched_futures.pop(requested_url, None)
                        if requested_url in visited or page_url in visited:
                            prefetched_futures.pop(page_url, None)
                            prefetched_futures.pop(requested_url, None)
                            continue
                        card_hint = (
                            card_hints_by_url.get(requested_url)
                            or card_hints_by_url.get(page_url)
                        )
                        profile_params = _fallback_profile_params(params, page_url)
                        is_seed = requested_url in seed_urls or page_url in seed_urls
                        if (
                            not is_seed
                            and not _matches_profile_url(page_url, profile_params)
                            and not _is_catalog_hub_url(page_url)
                        ):
                            continue
                        is_detail_page = _is_course_detail_url(
                            page_url,
                            profile_params,
                            card_hint,
                        )
                        if not is_detail_page:
                            if navigation_pages >= max_pages:
                                state["complete"] = False
                                continue
                            navigation_pages += 1
                        if not _safe_course_url(crawler, provider, page_url):
                            state["url_error_count"] += 1
                            state["complete"] = False
                            continue
                        visited.add(page_url)
                        visited.add(requested_url)
                        if not is_detail_page:
                            visited_navigation_urls.add(page_url)
                        fast_course_detail = (
                            is_detail_page
                            and _is_course_info_fallback_host(page_url, params)
                        )
                        browser_transport = params.get("_transport") == "browser"
                        secondary_navigation_page = (
                            browser_transport
                            and not is_seed
                            and not is_detail_page
                        )
                        same_path_pagination_sibling = secondary_navigation_page and any(
                            previous_url != page_url
                            and _is_same_path_pagination_url(previous_url, page_url)
                            for previous_url in visited_navigation_urls
                        )
                        parsed_page_url = urlsplit(page_url)
                        pagination_path_key = (
                            parsed_page_url.scheme.casefold(),
                            parsed_page_url.netloc.casefold(),
                            parsed_page_url.path,
                        )
                        render_page = (
                            browser_transport
                            and not fast_course_detail
                            and (
                                not secondary_navigation_page
                                or (
                                    same_path_pagination_sibling
                                    and pagination_path_key
                                    in browser_render_pagination_paths
                                )
                            )
                        )
                        used_browser_fallback = render_page
                        can_use_main_response_api = (
                            not render_page
                            and not getattr(crawler, "render", False)
                            and Crawler is _DEFAULT_CRAWLER
                            and type(crawler) is _DEFAULT_CRAWLER
                            and type(crawler).get is _DEFAULT_CRAWLER_GET
                            and "get" not in crawler.__dict__
                        )
                        fetched_final_url = page_url
                        try:
                            if not render_page and page_url in prefetched_futures:
                                cached_res = prefetched_futures.pop(
                                    page_url
                                ).result()
                                if isinstance(
                                    cached_res, (NetworkError, ParsingError)
                                ):
                                    raise cached_res
                                html = cached_res
                            elif can_use_main_response_api:
                                resp_page = crawler.get_response(
                                    page_url,
                                    expected_format="html",
                                    allowed_hosts=provider.allowed_hosts,
                                    reject_login_path=card_hint is None,
                                )
                                html = resp_page.text
                                fetched_final_url = str(resp_page.url)
                            else:
                                html = crawler.get(
                                    page_url,
                                    render=render_page,
                                    expected_format="html",
                                    allowed_hosts=provider.allowed_hosts,
                                    reject_login_path=card_hint is None,
                                )
                                fetched_final_url = (
                                    getattr(crawler, "last_final_url", "")
                                    or page_url
                                )
                        except (NetworkError, ParsingError) as exc:
                            if secondary_navigation_page:
                                try:
                                    html = crawler.get(
                                        page_url,
                                        render=True,
                                        expected_format="html",
                                        allowed_hosts=provider.allowed_hosts,
                                        reject_login_path=card_hint is None,
                                    )
                                except (NetworkError, ParsingError) as browser_exc:
                                    state["url_error_count"] += 1
                                    state["complete"] = False
                                    logger.warning(
                                        "HTML catalog navigation skipped url=%s "
                                        "http_error=%s browser_error=%s",
                                        page_url,
                                        exc,
                                        browser_exc,
                                    )
                                    continue
                                used_browser_fallback = True
                                if same_path_pagination_sibling:
                                    browser_render_pagination_paths.add(
                                        pagination_path_key
                                    )
                            else:
                                fallback_url = course_info_fallback_url(page_url)
                                if (
                                    fallback_url is None
                                    or not _safe_course_url(crawler, provider, fallback_url)
                                ):
                                    probed_moodle_hosts.add(host_key)
                                    state["url_error_count"] += 1
                                    state["complete"] = False
                                    logger.warning(
                                        "HTML catalog page skipped url=%s error=%s",
                                        page_url,
                                        exc,
                                    )
                                    continue
                                try:
                                    html = crawler.get(
                                        fallback_url,
                                        render=False,
                                        expected_format="html",
                                        allowed_hosts=provider.allowed_hosts,
                                        reject_login_path=True,
                                    )
                                    _remember_info_fallback(page_url)
                                    probed_moodle_hosts.add(host_key)
                                    visited.add(fallback_url)
                                    page_url = fallback_url
                                    fetched_final_url = fallback_url
                                except (NetworkError, ParsingError) as fallback_exc:
                                    probed_moodle_hosts.add(host_key)
                                    state["url_error_count"] += 1
                                    state["complete"] = False
                                    logger.warning(
                                        "HTML catalog page skipped url=%s error=%s "
                                        "fallback_error=%s",
                                        page_url,
                                        exc,
                                        fallback_exc,
                                    )
                                    continue
                        if secondary_navigation_page and not used_browser_fallback:
                            static_soup = get_parsed_html(html).soup
                            static_catalog_links = Parser.extract_catalog_links(
                                static_soup,
                                page_url,
                                allowed_hosts=provider.allowed_hosts,
                            )
                            has_static_links = bool(
                                Parser.extract_catalog_cards(
                                    static_soup,
                                    page_url,
                                    allowed_hosts=provider.allowed_hosts,
                                )
                                or any(
                                    not _is_same_path_pagination_url(page_url, link)
                                    for link in static_catalog_links
                                )
                            )
                            has_static_course = (
                                None
                                if has_static_links
                                else CoursehoodGate.parse_page(
                                    html,
                                    page_url,
                                    _course_defaults(provider),
                                    profile_params,
                                    allow_dom_fallback=bool(
                                        params.get("allow_dom_fallback", True)
                                    ),
                                    card_hint=card_hint,
                                )
                            )
                            if has_static_course is None and not has_static_links:
                                try:
                                    html = crawler.get(
                                        page_url,
                                        render=True,
                                        expected_format="html",
                                        allowed_hosts=provider.allowed_hosts,
                                        reject_login_path=card_hint is None,
                                    )
                                except (NetworkError, ParsingError) as browser_exc:
                                    state["url_error_count"] += 1
                                    state["complete"] = False
                                    logger.warning(
                                        "HTML catalog navigation lacked static evidence "
                                        "url=%s browser_error=%s",
                                        page_url,
                                        browser_exc,
                                    )
                                    continue
                                used_browser_fallback = True
                                if same_path_pagination_sibling:
                                    browser_render_pagination_paths.add(
                                        pagination_path_key
                                    )
                        profile_params = _fallback_profile_params(params, page_url)
                        matches_detail_profile = _matches_profile_url(page_url, profile_params)
                        potential_info_fallback = (
                            course_info_fallback_url(requested_url)
                            if page_url == requested_url
                            else None
                        )
                        if potential_info_fallback is not None:
                            final_fetched_url = fetched_final_url or page_url
                            final_fetched_path = urlsplit(
                                final_fetched_url
                            ).path.casefold()
                            req_fetched_path = urlsplit(
                                requested_url
                            ).path.casefold()
                            redirected_to_gate = (
                                final_fetched_path != req_fetched_path
                                and any(
                                    seg in final_fetched_path
                                    for seg in ("/login", "/enrol", "/auth")
                                )
                            )
                            if (
                                redirected_to_gate
                                or CoursehoodGate._is_login_wall(
                                    html, final_fetched_url
                                )
                                or CoursehoodGate._is_login_wall(
                                    html, requested_url
                                )
                            ):
                                fallback_url = potential_info_fallback
                                if _safe_course_url(
                                    crawler, provider, fallback_url
                                ):
                                    try:
                                        fallback_html = crawler.get(
                                            fallback_url,
                                            render=False,
                                            expected_format="html",
                                            allowed_hosts=provider.allowed_hosts,
                                            reject_login_path=True,
                                        )
                                    except (NetworkError, ParsingError) as exc:
                                        probed_moodle_hosts.add(host_key)
                                        logger.warning(
                                            "HTML course info fallback skipped url=%s error=%s",
                                            fallback_url,
                                            exc,
                                        )
                                    else:
                                        if not CoursehoodGate._is_login_wall(
                                            fallback_html, fallback_url
                                        ):
                                            _remember_info_fallback(
                                                requested_url
                                            )
                                            visited.add(fallback_url)
                                            page_url = fallback_url
                                            parsed_page_url = urlsplit(page_url)
                                            profile_params = (
                                                _fallback_profile_params(
                                                    params,
                                                    fallback_url,
                                                )
                                            )
                                            matches_detail_profile = (
                                                _matches_profile_url(
                                                    page_url, profile_params
                                                )
                                            )
                                            html = fallback_html
                                            potential_info_fallback = None
                                        probed_moodle_hosts.add(host_key)
                                else:
                                    probed_moodle_hosts.add(host_key)
                            else:
                                probed_moodle_hosts.add(host_key)
                        active_badge_index: tuple[set[str], set[str]] | None = None
                        if (
                            (matches_detail_profile or potential_info_fallback is not None)
                            and fast_html_catalog
                            and "no certificate offered" in html.casefold()
                            and _ORIGIN_BADGES_NAV_RE.search(html)
                        ):
                            page_origin = (
                                f"{parsed_page_url.scheme}://{parsed_page_url.netloc}"
                            )
                            origin_key = page_origin.casefold()
                            if origin_key not in origin_badge_index:
                                origin_badge_index[origin_key] = (
                                    _load_origin_badge_index(
                                        page_origin,
                                        provider.allowed_hosts,
                                        cache_dir=cache_root,
                                        prefetcher=prefetcher,
                                    )
                                )
                            b_slugs, b_codes = origin_badge_index[origin_key]
                            req_slug = (
                                urlsplit(requested_url)
                                .path.rstrip("/")
                                .rsplit("/", 1)[-1]
                                .casefold()
                            )
                            if req_slug in b_slugs:
                                b_slugs = {
                                    *b_slugs,
                                    urlsplit(page_url)
                                    .path.rstrip("/")
                                    .rsplit("/", 1)[-1]
                                    .casefold(),
                                }
                            active_badge_index = (b_slugs, b_codes)
                        parsed = (
                            CoursehoodGate.parse_page(
                                html,
                                page_url,
                                _course_defaults(provider),
                                profile_params,
                                allow_dom_fallback=bool(
                                    params.get("allow_dom_fallback", True)
                                ),
                                card_hint=card_hint,
                                badge_index=active_badge_index,
                            )
                            if (matches_detail_profile or potential_info_fallback is not None)
                            else None
                        )
                        if parsed is not None and _matches_profile_url(page_url, profile_params):
                            yielded_records += 1
                            yield parsed
                            continue
                        if depth >= 2:
                            continue
                        soup = get_parsed_html(html).soup
                        for hint in Parser.extract_catalog_cards(
                            soup,
                            page_url,
                            allowed_hosts=provider.allowed_hosts,
                        ):
                            if not is_usable_description_text(hint["summary"]):
                                hint["summary"] = ""
                                hint["summary_unique"] = False
                            card_hints_by_url[hint["url"]] = hint
                        catalog_links = Parser.extract_catalog_links(
                            soup,
                            page_url,
                            allowed_hosts=provider.allowed_hosts,
                        )
                        json_links = extract_json_catalog_urls(
                            getattr(
                                crawler,
                                "drain_browser_json_responses",
                                lambda: [],
                            )(),
                            page_url,
                        )
                        catalog_links = list(dict.fromkeys([*catalog_links, *json_links]))
                        if not catalog_links:
                            catalog_links = Parser.extract_internal_links(soup, page_url)
                        for link in catalog_links:
                            if link in visited or (
                                not _matches_profile_url(link, params)
                                and not _is_catalog_hub_url(link)
                            ):
                                continue
                            if (
                                len(detail_queue)
                                + len(navigation_queue)
                                + len(visited)
                                >= max_queued_urls
                            ):
                                state["complete"] = False
                                break
                            link_depth = (
                                depth
                                if _is_same_path_pagination_url(page_url, link)
                                else depth + 1
                            )
                            enqueue_catalog_url(link, link_depth)
                        next_selector = params.get("next_page_selector")
                        if isinstance(next_selector, str):
                            next_link = soup.select_one(next_selector)
                            href = next_link.get("href") if next_link is not None else None
                            if isinstance(href, str):
                                next_url = urljoin(page_url, href)
                                if next_url not in visited and _matches_profile_url(next_url, params):
                                    if (
                                        len(detail_queue)
                                        + len(navigation_queue)
                                        + len(visited)
                                        >= max_queued_urls
                                    ):
                                        state["complete"] = False
                                    else:
                                        next_depth = (
                                            depth
                                            if _is_same_path_pagination_url(
                                                page_url,
                                                next_url,
                                            )
                                            else depth + 1
                                        )
                                        enqueue_catalog_url(next_url, next_depth)

                if limit > 0:
                    record_iterator = records()
                    pending_records: list[tuple[Course, str]] = []
                    batch_size = limit
                    while True:
                        remaining = limit - emitted
                        next_records = list(islice(record_iterator, batch_size))
                        pending_records.extend(next_records)
                        filtered_courses = list(
                            CoursehoodGate.filter_batch(pending_records)
                        )
                        exhausted = len(next_records) < batch_size
                        quality_valid_count = BatchQualityGate.count_valid_courses(
                            filtered_courses,
                            provider,
                        )
                        if quality_valid_count < remaining and not exhausted:
                            batch_size = remaining - quality_valid_count
                            target_records = yielded_records + batch_size
                            continue
                        for course in filtered_courses:
                            yield course
                        emitted += quality_valid_count
                        if emitted >= limit:
                            for pending_fut in prefetched_futures.values():
                                pending_fut.cancel()
                            prefetched_futures.clear()
                            state["complete"] = False
                            break
                        if exhausted:
                            break
                else:
                    for course in CoursehoodGate.filter_batch(records()):
                        yield course
        finally:
            _sync_adapter_status(
                adapter,
                url_error_count=state["url_error_count"],
                enumeration_complete=bool(
                    params.get("complete_when_exhausted", True)
                    and state["complete"]
                    and state["url_error_count"] == 0
                ),
            )

    return iter_courses()


@register_driver("rss_catalog")
def _rss_catalog(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    del enable_modules

    def iter_courses() -> Iterator[Course]:
        state: dict[str, Any] = {"url_error_count": 0, "complete": True}
        feeds = params.get("feed_urls") or params.get("seed_urls") or [url]
        max_pages = int(params.get("max_pages", 100))
        entry_count = 0
        emitted = 0
        try:
            with Crawler(render=params.get("_transport") == "browser") as crawler:
                records: list[tuple[Course, str]] = []
                detail_urls: list[str] = []
                defaults = _course_defaults(provider)
                for feed_url in feeds:
                    if not _safe_sitemap_url(crawler, provider, feed_url):
                        # RSS and Atom feeds need not use an XML filename.
                        if not _safe_course_url(crawler, provider, feed_url):
                            state["url_error_count"] += 1
                            state["complete"] = False
                            continue
                    try:
                        payload = crawler.get_bytes(
                            feed_url,
                            expected_format="xml",
                            allowed_hosts=provider.allowed_hosts,
                        )
                        root = ET.fromstring(payload)
                        if root.tag.rsplit("}", 1)[-1].casefold() not in {"rss", "feed"}:
                            raise UpstreamFormatError("Expected an RSS 2.0 or Atom feed")
                    except (NetworkError, ParsingError, ET.ParseError, DefusedXmlException) as exc:
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning("RSS feed skipped url=%s error=%s", feed_url, exc)
                        continue
                    for entry in root.iter():
                        if entry.tag.rsplit("}", 1)[-1].casefold() not in {"item", "entry"}:
                            continue
                        if entry_count >= max_pages:
                            state["complete"] = False
                            break
                        entry_count += 1
                        fields = {
                            child.tag.rsplit("}", 1)[-1].casefold(): child
                            for child in entry
                        }
                        title = fields.get("title")
                        description = fields.get("description") or fields.get("summary") or fields.get("content")
                        link_element = fields.get("link")
                        link = ""
                        if link_element is not None:
                            link = str(link_element.attrib.get("href") or link_element.text or "").strip()
                        link = urljoin(feed_url, link)
                        categories = " ".join(
                            child.attrib.get("term", "") or child.text or ""
                            for child in entry
                            if child.tag.rsplit("}", 1)[-1].casefold() == "category"
                        ).casefold()
                        if (
                            not link
                            or not _matches_profile_url(link, params)
                            or not _safe_course_url(crawler, provider, link)
                        ):
                            continue
                        if params.get("follow_detail", True):
                            detail_urls.append(link)
                            continue
                        title_text = (title.text or "").strip() if title is not None else ""
                        description_text = (
                            "".join(description.itertext()).strip()
                            if description is not None
                            else ""
                        )
                        if (
                            len(description_text) < 40
                            or not any(marker in categories for marker in ("course", "curso", "learning"))
                        ):
                            continue
                        course = CoursehoodGate.make_course(
                            {"name": title_text, "description": description_text, "url": link},
                            link,
                            defaults,
                        )
                        if course is not None:
                            records.append((course, "structured"))
                if params.get("follow_detail", True):
                    records.extend(
                        _fetch_course_records(
                            crawler,
                            provider,
                            params,
                            detail_urls,
                            allow_dom_fallback=True,
                            state=state,
                        )
                    )
                for course in CoursehoodGate.filter_batch(iter(records)):
                    yield course
                    emitted += 1
                    if limit > 0 and emitted >= limit:
                        state["complete"] = False
                        break
        finally:
            _sync_adapter_status(
                adapter,
                url_error_count=state["url_error_count"],
                enumeration_complete=bool(
                    state["complete"] and limit == 0 and state["url_error_count"] == 0
                ),
            )

    return iter_courses()


_FREECODECAMP_SUPERBLOCKS: dict[str, dict[str, Any]] = {
    "2022/responsive-web-design": {
        "title": "Diseño Web Responsivo",
        "description": "Aprende HTML y CSS responsivo mediante proyectos verificables, formularios, accesibilidad y maquetación adaptable.",
        "level": "Principiante",
        "technologies": ["HTML", "CSS", "Diseño responsivo", "Accesibilidad"],
    },
    "javascript-algorithms-and-data-structures-v8": {
        "title": "Algoritmos y estructuras de datos en JavaScript",
        "description": "Domina JavaScript, algoritmos, estructuras de datos, funciones, programación funcional y proyectos prácticos certificados.",
        "level": "Principiante",
        "technologies": ["JavaScript", "ES6", "Algoritmos", "Estructuras de datos"],
    },
    "front-end-development-libraries": {
        "title": "Bibliotecas de desarrollo front-end",
        "description": "Construye interfaces modernas con React, Redux, Bootstrap, jQuery y proyectos front-end verificables.",
        "level": "Intermedio",
        "technologies": ["React", "Redux", "Bootstrap", "jQuery"],
    },
    "data-visualization": {
        "title": "Visualización de datos",
        "description": "Crea visualizaciones interactivas con JSON, D3.js, SVG y APIs mediante proyectos de datos verificables.",
        "level": "Intermedio",
        "technologies": ["D3.js", "JSON", "APIs", "SVG", "Visualización"],
    },
    "relational-database": {
        "title": "Bases de datos relacionales",
        "description": "Aprende bases de datos relacionales, PostgreSQL, SQL, Bash y gestión de datos con laboratorios prácticos.",
        "level": "Intermedio",
        "technologies": ["PostgreSQL", "SQL", "Bash", "Bases de datos"],
    },
    "back-end-development-and-apis": {
        "title": "Desarrollo back-end y APIs",
        "description": "Desarrolla servidores y APIs REST con Node.js, Express, MongoDB y servicios web desplegables.",
        "level": "Intermedio",
        "technologies": ["Node.js", "Express", "MongoDB", "APIs REST"],
    },
    "quality-assurance": {
        "title": "Aseguramiento de calidad",
        "description": "Practica pruebas y aseguramiento de calidad de software con Node.js, Chai, Pug y proyectos verificables.",
        "level": "Intermedio",
        "technologies": ["Node.js", "Chai", "Pug", "Pruebas"],
    },
    "scientific-computing-with-python": {
        "title": "Computación científica con Python",
        "description": "Resuelve problemas científicos con Python, estructuras de datos, expresiones regulares y las librerías científicas.",
        "level": "Principiante",
        "technologies": ["Python", "Matemáticas", "Expresiones regulares", "Computación científica"],
    },
    "data-analysis-with-python": {
        "title": "Análisis de datos con Python",
        "description": "Analiza datos con Python, NumPy, Pandas y Matplotlib mediante proyectos reproducibles de visualización y estadística.",
        "level": "Intermedio",
        "technologies": ["Python", "NumPy", "Pandas", "Matplotlib", "Análisis de datos"],
    },
    "information-security": {
        "title": "Seguridad de la información",
        "description": "Estudia seguridad informática, autenticación, criptografía, persistencia de datos y pruebas de vulnerabilidades.",
        "level": "Intermedio",
        "technologies": ["Seguridad", "Autenticación", "Criptografía", "Python"],
    },
    "machine-learning-with-python": {
        "title": "Aprendizaje automático con Python",
        "description": "Crea modelos de aprendizaje automático con Python, TensorFlow, redes neuronales y ciencia de datos.",
        "level": "Intermedio",
        "technologies": ["Python", "TensorFlow", "Redes neuronales", "Machine Learning"],
    },
    "college-algebra-with-python": {
        "title": "Álgebra universitaria con Python",
        "description": "Revisa álgebra universitaria y aplica Python a ecuaciones, matrices, gráficos y problemas matemáticos.",
        "level": "Intermedio",
        "technologies": ["Python", "Álgebra", "Matrices", "Gráficos"],
    },
    "foundational-c-sharp-with-microsoft": {
        "title": "Fundamentos de C# con Microsoft",
        "description": "Aprende fundamentos de C#, tipos, flujo de control, clases, depuración y desarrollo con Microsoft Learn.",
        "level": "Principiante",
        "technologies": ["C#", ".NET", "Microsoft Learn", "Programación"],
    },
}
_GENERIC_FCC_CHALLENGE = re.compile(
    r"^(?:paso|step|parte|part|task)\s+\d+\b",
    re.IGNORECASE,
)


def _fcc_nested_titles(value: Any) -> list[str]:
    titles: list[str] = []
    if isinstance(value, list):
        for item in value:
            titles.extend(_fcc_nested_titles(item))
        return titles
    if not isinstance(value, dict):
        return titles
    for key in ("title", "name", "challengeName", "blockName", "superBlockName"):
        field = value.get(key)
        if isinstance(field, str):
            title = clean_text_field(field)
            if (
                title
                and not _GENERIC_FCC_CHALLENGE.match(title)
                and title not in titles
            ):
                titles.append(title)
    for key, child in value.items():
        if key in {"title", "name", "challengeName", "blockName", "superBlockName"}:
            continue
        titles.extend(_fcc_nested_titles(child))
    return titles


@register_driver("freecodecamp_curriculum")
def _freecodecamp_curriculum(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    del url, enable_modules
    emitted = 0
    state = {"url_error_count": 0, "complete": True}

    def iter_courses() -> Iterator[Course]:
        nonlocal emitted
        host = urlsplit(provider.base_url).netloc
        fast_fcc_mode = (
            Crawler is _DEFAULT_CRAWLER
            and "PYTEST_CURRENT_TEST" not in os.environ
        )
        with (
            Crawler(render=False, delay=0.0)
            if fast_fcc_mode
            else Crawler()
        ) as crawler:
            all_superblocks = list(_FREECODECAMP_SUPERBLOCKS.items())
            prefetched_fcc: dict[str, tuple[Any, Exception | None]] = {}
            if (
                fast_fcc_mode
                and type(crawler) is _DEFAULT_CRAWLER
                and type(crawler).get is _DEFAULT_CRAWLER_GET
                and "get" not in crawler.__dict__
                and len(all_superblocks) > 1
            ):
                target_blocks = (
                    all_superblocks[: max(limit + 1, 2)]
                    if limit > 0
                    else all_superblocks
                )
                tls_fcc = threading.local()
                fcc_crawlers: list[Crawler] = []
                fc_lock = threading.Lock()
                pace_lock = threading.Lock()
                next_slot = [0.0]

                def _fcc_worker() -> Crawler:
                    inst: Crawler | None = getattr(tls_fcc, "crawler", None)
                    if inst is None:
                        created = Crawler(render=False, delay=0.0)
                        created.__enter__()
                        with fc_lock:
                            fcc_crawlers.append(created)
                        tls_fcc.crawler = created
                        return created
                    return inst

                def _fetch_one_fcc(
                    slug_name: str,
                ) -> tuple[str, Any, Exception | None]:
                    ep = (
                        f"https://{host}/espanol/page-data/learn/"
                        f"{slug_name}/page-data.json"
                    )
                    with pace_lock:
                        now = time.monotonic()
                        wait_s = max(0.0, next_slot[0] - now)
                        next_slot[0] = max(now, next_slot[0]) + 0.04
                    if wait_s > 0:
                        time.sleep(wait_s)
                    wc = _fcc_worker()
                    try:
                        raw_txt = wc.get(
                            ep,
                            expected_format="json",
                            allowed_hosts=provider.allowed_hosts,
                            max_bytes=MAX_RESPONSE_BYTES,
                        )
                        return ep, json.loads(raw_txt), None
                    except (NetworkError, ParsingError, json.JSONDecodeError) as err:
                        return ep, None, err

                try:
                    with ThreadPoolExecutor(
                        max_workers=min(6, len(target_blocks))
                    ) as pool:
                        for ep_k, p_obj, e_obj in pool.map(
                            lambda item: _fetch_one_fcc(item[0]),
                            target_blocks,
                        ):
                            prefetched_fcc[ep_k] = (p_obj, e_obj)
                finally:
                    for fc_inst in fcc_crawlers:
                        fc_inst.__exit__(None, None, None)

            for slug, metadata in all_superblocks:
                endpoint = (
                    f"https://{host}/espanol/page-data/learn/"
                    f"{slug}/page-data.json"
                )
                pf = prefetched_fcc.pop(endpoint, None)
                if pf is not None:
                    payload, pf_err = pf
                    if pf_err is not None:
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning("freeCodeCamp skipped slug=%s error=%s", slug, pf_err)
                        continue
                else:
                    try:
                        text = crawler.get(
                            endpoint,
                            expected_format="json",
                            allowed_hosts=provider.allowed_hosts,
                            max_bytes=MAX_RESPONSE_BYTES,
                        )
                        payload = json.loads(text)
                    except (NetworkError, ParsingError, json.JSONDecodeError) as exc:
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning("freeCodeCamp skipped slug=%s error=%s", slug, exc)
                        continue
                result = payload.get("result", {}) if isinstance(payload, dict) else {}
                data = result.get("data", {}) if isinstance(result, dict) else {}
                challenge_collection = data.get("allChallengeNode", {}) if isinstance(data, dict) else {}
                structure_collection = data.get("allSuperBlockStructure", {}) if isinstance(data, dict) else {}
                challenge_nodes = (
                    challenge_collection.get("nodes", [])
                    if isinstance(challenge_collection, dict)
                    else []
                )
                structure_nodes = (
                    structure_collection.get("nodes", [])
                    if isinstance(structure_collection, dict)
                    else []
                )
                nodes = [
                    *challenge_nodes,
                    *structure_nodes,
                ] if isinstance(challenge_nodes, list) and isinstance(structure_nodes, list) else []
                if not nodes:
                    continue
                names = _fcc_nested_titles(payload)
                block_names = [
                    name for name in names
                    if name not in metadata["technologies"]
                    and not name.casefold().startswith(("certificación", "certificate"))
                ]
                keywords = list(dict.fromkeys([
                    *metadata["technologies"],
                    *block_names,
                ]))[:20]
                description = clean_text_field(metadata["description"]) or ""
                course = Course(
                    name=metadata["title"],
                    url=f"https://{host}/espanol/learn/{slug}",
                    description=description,
                    provider=provider.name,
                    category="Programación y Desarrollo de Software",
                    keywords=keywords,
                    access_type=AccessType.free_with_certificate,
                    educational_level=metadata["level"],
                    time_required="PT300H",
                    in_language="es",
                    in_languages=["es"],
                    is_accessible_for_free=True,
                )
                yield course
                emitted += 1
                if limit > 0 and emitted >= limit:
                    state["complete"] = False
                    break
        _sync_adapter_status(
            adapter,
            url_error_count=state["url_error_count"],
            enumeration_complete=bool(state["complete"] and limit == 0),
        )

    return iter_courses()


def _parse_iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except ValueError:
        try:
            parsed_date = date.fromisoformat(value[:10])
            return datetime.combine(parsed_date, datetime.min.time(), tzinfo=UTC)
        except ValueError:
            return None


_COARSE_CATEGORY_BUCKETS: dict[str, str] = {
    "tech": "Tecnologías de la Información y la Comunicación (General)",
    "technology": "Tecnologías de la Información y la Comunicación (General)",
    "tools": "Competencias Digitales y Ofimática",
    "business": "Administración de Empresas y Derecho",
    "skills": "Desarrollo Personal y Habilidades Transversales",
    "soft_skills": "Desarrollo Personal y Habilidades Transversales",
    "wellbeing": "Salud y Bienestar",
    "health": "Salud y Bienestar",
    "languages": "Idiomas",
    "language": "Idiomas",
    "sustainability": "Sostenibilidad, Medio Ambiente y Agroalimentación",
    "science": "Ciencias Naturales, Matemáticas y Estadística",
}
_OPENEDX_INSTITUTIONAL_BLOCK_RE = re.compile(
    r"\bNOTA\s+IMPORTANTE(?:\s+DEL\s+MOOC)?\b"
    r"|\bIMPORTANT\s+INFORMATION\b"
    r"|Universitat\s+Polit[eéè]cnica\s+de\s+Val[eè]ncia\s+se\s+ha\s+incorporado"
    r"|Universitat\s+Polit[eéè]cnica\s+de\s+Val[eè]ncia\s+has\s+become\s+a\s+member"
    r"|edici[oó]n\s+de\s+cursos\s+de\s+upvx\s+ser[aá]\s+en\s+edx\.org"
    r"|edition\s+of\s+upvx\s+courses\s+will\s+be\s+(?:on|in)\s+edx\.org"
    r"|Para\s+acceder\s+al\s+curso\s+pulsa\s+el\s+bot[oó]n\s+situado\s+arriba"
    r"|To\s+go\s+to\s+the\s+course\s+press\s+the\s+button\s+located\s+in\s+the\s+upper"
    r"|already\s+have\s+an\s+account\s+in\s+the\s+MOOC\s+platform"
    r"|make\s+a\s+new\s+one\s+in\s+edx\.org"
    r"|big\s+course\s+offer\s+you\s+will\s+have\s+is\s+worth\s+it"
    r"|If\s+you\s+use\s+again\s+this\s+link\s+you\s+will\s+be\s+redirected"
    r"|go\s+directly\s+to\s+the\s+course\s+(?:on|in)\s+edx\.org"
    r"|you\s+will\s+not\s+see\s+this\s+message"
    r"|Si\s+ya\s+te\s+hab[ií]as\s+registrado\s+en\s+la\s+plataforma\s+MOOC\s+upvx"
    r"|pulsa\s+en\s+\W*Ver\s+curso\W*\s+e\s+inscr[ií]bete\s+en\s+edx"
    r"|redirigido\s+directamente\s+al\s+curso\s+en\s+edx\.org"
    r"|redirected\s+directly\s+to\s+the\s+course\s+(?:on|in)\s+edx\.org"
    r"|usando\s+este\s+enlace\s+no\s+ver[aá]s\s+este\s+mensaje"
    r"|Include\s+your\s+long\s+course\s+description\s+here"
    r"|This\s+is\s+paragraph\s+2\s+of\s+the\s+long\s+course\s+description"
    r"|Add\s+information\s+about\s+the\s+skills\s+and\s+knowledge\s+students\s+need",
    re.IGNORECASE,
)
_OPENEDX_GRANT_SHORT_DESC_RE = re.compile(
    r"^(?:Proyecto\s+[\u201c\"']?DigitAll\b|"
    r"Este\s+curso\s+se\s+desarrolla\s+en\s+el\s+marco\s+del\s+proyecto\b)"
    r"|\bfinanciado\s+por\s+la\s+Uni[oó]n\s+Europea\s+con\s+fondos\s+NextGeneration\b",
    re.IGNORECASE,
)
_OPENEDX_PAID_PURCHASE_ONLY_RE = re.compile(
    r"\bproceso\s+de\s+compra\s+de\s+este\s+curso\b[^.]{0,160}\bno\s+podr[aá]\s+ser\s+objeto\s+de\s+devoluci[oó]n\b",
    re.IGNORECASE,
)
_OPENEDX_ES_STOPWORDS_RE = re.compile(
    r"\b(?:de|la|el|los|las|para|con|del|una|este|curso|como|sobre|est[aá])\b",
    re.IGNORECASE,
)
_OPENEDX_EN_STOPWORDS_RE = re.compile(
    r"\b(?:the|and|for|with|from|this|course|that|into|will|have|carried)\b",
    re.IGNORECASE,
)


def _openedx_short_text_lang(text: str) -> str | None:
    es_hits = len(_OPENEDX_ES_STOPWORDS_RE.findall(text))
    en_hits = len(_OPENEDX_EN_STOPWORDS_RE.findall(text))
    if es_hits >= 4 and es_hits > en_hits * 2:
        return "es"
    if en_hits >= 4 and en_hits > es_hits * 2:
        return "en"
    return None


def _openedx_should_prefer_overview(
    short_description: str | None,
    cleaned_overview: str,
    course_language: str,
) -> bool:
    if not short_description or len(cleaned_overview) < 80:
        return False
    if _OPENEDX_GRANT_SHORT_DESC_RE.search(short_description):
        return True
    short_lang = _openedx_short_text_lang(short_description)
    ov_lang = _openedx_short_text_lang(cleaned_overview[:500])
    return bool(
        short_lang is not None
        and short_lang != course_language
        and ov_lang == course_language
    )


_OPENEDX_SHORT_META_TAG_RE = re.compile(r"##([^%#]+?)(?:%%(.+))?$", re.DOTALL)
_OPENEDX_STUB_DESC_RE = re.compile(
    r"^(?:MOOC\.+\s*|MOOC\s+)?"
    r"(?:\d+(?:[.,]\d+)?\s*(?:semanas?|weeks?)\.{0,3}\s*)?"
    r"(?:\d+(?:[.,]\d+)?\s*(?:equivalent\s+)?(?:horas?|hours?)(?:\s+equivalentes)?\.{0,3}\s*)?"
    r"(?:Ver\s+detalles(?:\s+del\s+curso)?|"
    r"See\s+(?:course\s+)?details(?:\s+of\s+the\s+course)?)\.{0,3}"
    r"(?:\s*(?:No\s+ofrece\s+certificado(?:\s+en\s+edX)?|"
    r"No\s+certificate\s+offered)\.?)?\s*$",
    re.IGNORECASE,
)


def _openedx_media_image(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    media = payload.get("media")
    if not isinstance(media, dict):
        return None
    image = media.get("image")
    if not isinstance(image, dict):
        return None
    raw = image.get("raw")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _openedx_extract_short_meta(raw_short: object) -> tuple[str, str | None]:
    raw_text = str(raw_short or "").strip()
    if not raw_text:
        return "", None
    subject: str | None = None
    tag_match = _OPENEDX_SHORT_META_TAG_RE.search(raw_text)
    if tag_match:
        candidate_subj = clean_text_field(tag_match.group(1))
        if candidate_subj:
            subject = candidate_subj
        raw_text = raw_text[: tag_match.start()].strip()
    cleaned = _openedx_clean_description(raw_text)
    if _OPENEDX_STUB_DESC_RE.fullmatch(cleaned):
        return "", subject
    return cleaned, subject


def _openedx_any_weeks(text: str) -> int | None:
    weeks = _openedx_weeks(text)
    if weeks:
        return weeks
    m_cat = re.search(r"\b(\d{1,2})\s*setmanes\b", text, re.IGNORECASE)
    if m_cat:
        val = int(m_cat.group(1))
        if 1 <= val <= 52:
            return val
    m_num = re.search(
        r"\bnumber\s+of\s+weeks\s*:?\s*(\d{1,2})\b", text, re.IGNORECASE
    )
    if m_num:
        val = int(m_num.group(1))
        if 1 <= val <= 52:
            return val
    return None


def _openedx_normalize_effort(
    effort: str, overview: str, raw_short: object
) -> str | None:
    cleaned = effort.strip()
    if not cleaned:
        return None
    weekly = re.search(
        r"\b(?:por\s+semana|a\s+la\s+semana|semanal(?:es)?|"
        r"a\s+la\s+setmana|per\s+setmana|setmanals?|"
        r"per\s+week|/week|weekly)\b",
        cleaned.casefold(),
    )
    if weekly:
        hours_match = re.search(r"(\d+(?:[.,]\d+)?)", cleaned)
        weeks = _openedx_any_weeks(overview) or _openedx_any_weeks(
            str(raw_short or "")
        )
        if hours_match and weeks:
            hours = float(hours_match.group(1).replace(",", "."))
            if 0 < hours <= 100:
                return format_iso_duration_minutes(
                    int(round(hours * weeks * 60))
                )
        return None
    m_hm = re.fullmatch(
        r"(\d{1,3}):([0-5]\d)(?:\s*(?:h|hs|hrs?|horas?|hours?|hores))?",
        cleaned,
        re.IGNORECASE,
    )
    if m_hm:
        mins = int(m_hm.group(1)) * 60 + int(m_hm.group(2))
        return format_iso_duration_minutes(mins) if mins > 0 else None
    m_bare = re.fullmatch(r"(\d+(?:[.,]\d+)?)", cleaned)
    if m_bare:
        hours = float(m_bare.group(1).replace(",", "."))
        if 0 < hours <= 2000:
            return format_iso_duration_minutes(int(round(hours * 60)))
        return None
    norm_input = re.sub(
        r"\b(?:hs|hores)\b", "horas", cleaned, flags=re.IGNORECASE
    )
    dur, valid = parse_and_normalize_duration(norm_input)
    return dur if valid else None


def _openedx_extract_hours(short_raw: object, overview_text: str) -> str | None:
    for blob in (str(short_raw or ""), overview_text):
        if not blob:
            continue
        match = re.search(
            r"\b(\d+(?:[.,]\d+)?)\s*(?:horas?|hours?|hores)\s+"
            r"(?:equivalentes|estimadas|de\s+trabajo|totales|de\s+estudio|en\s+total)\b"
            r"|\b(?:duraci[oó]n(?:\s+estimada)?|carga\s+lectiva|workload|effort)"
            r"\s*:?\s*(\d+(?:[.,]\d+)?)\s*(?:horas?|hours?|hs|hores)\b",
            blob,
            re.IGNORECASE,
        )
        if match:
            raw_num = (match.group(1) or match.group(2) or "").replace(",", ".")
            try:
                hours = float(raw_num)
            except ValueError:
                continue
            if 0 < hours <= 2000 and not re.search(
                rf"{re.escape(raw_num)}\s*(?:horas?|hours?|hores)\s*"
                r"(?:por|a\s+la|/|per)\s*(?:semana|setmana|week)",
                blob.replace(",", "."),
                re.IGNORECASE,
            ):
                return format_iso_duration_minutes(int(round(hours * 60)))
    if overview_text:
        weeks = _openedx_any_weeks(overview_text) or _openedx_any_weeks(
            str(short_raw or "")
        )
        m_hpw = re.search(
            r"\b(?:hours?\s+per\s+week|horas?\s+(?:por|a\s+la)\s+semana|"
            r"hores?\s+a\s+la\s+setmana)\s*[:：]\s*(\d+(?:[.,]\d+)?)\b",
            overview_text,
            re.IGNORECASE,
        )
        if m_hpw is None:
            m_hpw = re.search(
                r"\b(\d+(?:[.,]\d+)?)\s*(?:hours?\s+per\s+week|"
                r"horas?\s+(?:por|a\s+la)\s+semana|horas?\s+semanales|"
                r"hores?\s+a\s+la\s+setmana)\b(?!\s*[:：])",
                overview_text,
                re.IGNORECASE,
            )
        if weeks and m_hpw:
            raw_hpw = m_hpw.group(1).replace(",", ".")
            try:
                hpw = float(raw_hpw)
            except ValueError:
                hpw = 0.0
            if 0 < hpw <= 60:
                return format_iso_duration_minutes(
                    int(round(weeks * hpw * 60))
                )
    return None


def _openedx_clean_description(value: object) -> str:
    if isinstance(value, str) and (
        "include your long course description here" in value.casefold()
    ):
        return ""
    raw = str(value or "")
    raw = _OPENEDX_SHORT_META_TAG_RE.sub("", raw)
    raw = re.sub(r"<style\b[^>]*>.*?</style>", "", raw, flags=re.I | re.S)
    raw = re.sub(r"<script\b[^>]*>.*?</script>", "", raw, flags=re.I | re.S)
    raw = re.sub(
        r"<section\b[^>]*class=[\"'][^\"']*\bcourse-staff\b[^\"']*[\"'][^>]*>"
        r".*?</section>",
        " ",
        raw,
        flags=re.I | re.S,
    )

    def _strip_institutional_tag(match: re.Match[str]) -> str:
        plain = clean_text_field(match.group(0)) or ""
        if len(plain) < 450 and _OPENEDX_INSTITUTIONAL_BLOCK_RE.search(plain):
            return " "
        if (
            len(plain) < 550
            and re.match(
                r"^This\s+course\s+is\s+currently\s+in\s+self-paced\s+mode\b",
                plain,
                flags=re.I,
            )
            and not re.search(
                r"\b(?:description|about\s+this\s+course|learning\s+objectives|"
                r"objectives|what\s+will\s+you\s+learn|syllabus)\b",
                plain,
                flags=re.I,
            )
        ):
            return " "
        return match.group(0)

    raw = re.sub(
        r"<(?:p|h[1-6])\b[^>]*>.*?</(?:p|h[1-6])>",
        _strip_institutional_tag,
        raw,
        flags=re.I | re.S,
    )
    text = clean_text_field(raw) or ""
    institutional_markers = (
        r"\bNOTA\s+IMPORTANTE(?:\s+DEL\s+MOOC)?\b",
        r"\bIMPORTANT\s+INFORMATION\b",
        r"La\s+Universitat\s+Polit[eéè]cnica\s+de\s+Val[eè]ncia\s+se\s+ha\s+incorporado",
        r"Universitat\s+Polit[eéè]cnica\s+de\s+Val[eè]ncia\s+has\s+become\s+a\s+member",
        r"consorcio\s+edx\.org",
        r"edX\s+consortium",
    )
    institutional_start = None
    for marker in institutional_markers:
        match = re.search(marker, text, flags=re.I)
        if match and (institutional_start is None or match.start() < institutional_start):
            institutional_start = match.start()
    if institutional_start is not None:
        prefix = text[:institutional_start].strip()
        suffix = text[institutional_start:]
        section_match = re.search(
            r"(?is)(Sobre\s+este\s+Curso|Descripci[oó]n(?:\s+del\s+curso)?|"
            r"About\s+this\s+course|Description(?:\s+of\s+the\s+MOOC)?|"
            r"Presentaci[oó]n|Introducci[oó]n|Resumen|Objetivos)",
            suffix,
        )
        if section_match:
            text = clean_text_field(
                f"{prefix}\n{suffix[section_match.start():]}"
            ) or ""
        else:
            cleaned_suffix = re.sub(
                r"^(?:(?:NOTA\s+IMPORTANTE|IMPORTANT\s+INFORMATION).*?"
                r"(?:edx\.org[^.]*(?:\.|$)|arriba(?:\.|$)|above(?:\.|$)|upvx[^.]*(?:\.|$)))+\s*",
                "",
                suffix,
                flags=re.I | re.S,
            ).strip()
            if _OPENEDX_INSTITUTIONAL_BLOCK_RE.search(cleaned_suffix) and len(cleaned_suffix) < 450:
                cleaned_suffix = ""
            text = clean_text_field(f"{prefix} {cleaned_suffix}".strip()) or prefix
    preambles = (
        r"^AVISO:\s*Este curso es de autoaprendizaje.*?(?:\n|$)",
        (
            r"^Inscribirse\s+como\s+OYENTE\s*:?\s*Desde\s+[^.]{1,80}"
            r"recomendamos\s+inscribirse\s+en\s+el\s+curso\s+como\s+oyente"
            r"[^.]{0,140}superado\s+el\s+curso\.?\s*"
        ),
        r"^Este\s+curso\s+est[aá]\s+en\s+modo\s+continuo\s*\(self-paced\)[^.\n]*\.\s*",
        r"^This\s+course\s+is\s+currently\s+in\s+self-paced\s+mode[^.\n]*\.\s*",
        r"^This\s+means\s+you\s+can\s+start\s+it\s+whenever\s+you\s+want[^.\n]*\.\s*",
        r"^It\s+also\s+(?:means|implies)\s+that[^.\n]*\.\s*",
        (
            r"^Tambi[eé]n\s+implica\s+que,?\s+al\s+ser\s+el\s+periodo\s+de\s+"
            r"tiempo\s+mucho\s+m[aá]s\s+disperso[^.\n]*\.\s*"
        ),
        (
            r"^To\s+go\s+to\s+the\s+course\s+press\s+the\s+button\s+located\s+"
            r"in\s+the\s+upper\s+part.*?(?:worth\s+it\.|$)\s*"
        ),
        (
            r"^If\s+you\s+use\s+again\s+this\s+link\s+you\s+will\s+be\s+"
            r"redirected.*?(?:this\s+message\.?|$)\s*"
        ),
        (
            r"^(?:DESCRIPCI[OÓ]N\s+DEL\s+(?:MOOC|CURSO)|"
            r"ACERCA\s+DE\s+ESTE\s+(?:CURSO|MOOC)|"
            r"DESCRIPTION\s+OF\s+THE\s+(?:MOOC|COURSE)|"
            r"ABOUT\s+(?:THIS|THE)\s+(?:COURSE|MOOC))\s*[:.\-–]?\s*"
        ),
        r"^Este curso no dispone de acreditaciones\.?.*(?:\n|$)",
        r"^Sobre este Curso\s*:?\s*",
        r"^Descripci[oó]n(?:\s+del\s+curso)?\s*:?\s*",
        r"^About this course\s*:?\s*",
        r"^Description(?:\s+of\s+the\s+MOOC)?\s*:?\s*",
        r"^Presentaci[oó]n\s*:?\s*",
    )
    for pattern in preambles:
        text = re.sub(pattern, "", text, count=1, flags=re.I | re.S)
    final_text = clean_text_field(text) or ""
    if _OPENEDX_STUB_DESC_RE.fullmatch(final_text):
        return ""
    return final_text


_OPENEDX_ID_LANG_RE = re.compile(
    r"(?:^|[_+])(EN|ENG|ES|ESP|SPA|IT|ITA|LI|LIT|RU|RUS|RO|RON|TR|TUR|"
    r"DE|DEU|GER|DEN|FR|FRA|FRE|PT|POR|CA|CAT|VAL|GR|GRE|ELL|EL|AR|ARA|ZH|CHI)"
    r"(?=[_+0-9-]|$)"
)
_OPENEDX_LANG_TOKENS = {
    "en": "en", "eng": "en",
    "es": "es", "esp": "es", "spa": "es",
    "it": "it", "ita": "it",
    "li": "lt", "lit": "lt",
    "ru": "ru", "rus": "ru",
    "ro": "ro", "ron": "ro",
    "tr": "tr", "tur": "tr",
    "de": "de", "deu": "de", "ger": "de", "den": "de",
    "fr": "fr", "fra": "fr", "fre": "fr",
    "pt": "pt", "por": "pt",
    "ca": "ca", "cat": "ca", "val": "ca",
    "gr": "el", "gre": "el", "ell": "el", "el": "el",
    "ar": "ar", "ara": "ar",
    "zh": "zh", "chi": "zh",
}


def _openedx_explicit_id_language(course_id: str) -> str | None:
    for token in _OPENEDX_ID_LANG_RE.findall(course_id):
        normalized = _OPENEDX_LANG_TOKENS.get(token.casefold())
        if normalized:
            return normalized
    return None


def _openedx_real_language(course_id: str, name: str, overview: str) -> str:
    explicit = _openedx_explicit_id_language(course_id)
    if explicit is not None:
        return explicit

    combined = _openedx_clean_description(f"{name}\n{overview}")
    if re.search(r"[\u0370-\u03ff]", combined):
        return "el"
    if re.search(r"[\u0400-\u04ff]", combined):
        return "ru"
    if re.search(r"[\u0600-\u06ff]", combined):
        return "ar"
    if re.search(r"[\u4e00-\u9fff]", combined):
        return "zh"

    words = re.findall(r"[^\W\d_]+", combined.casefold(), flags=re.UNICODE)
    word_set = set(words)
    name_words = re.findall(
        r"[^\W\d_]+",
        _openedx_clean_description(name).casefold(),
        flags=re.UNICODE,
    )
    name_word_set = set(name_words)
    clear_spanish_name_markers = {
        "buscar", "marketing", "digital", "sociales", "datos", "gestión",
        "gestion", "introducción", "introduccion", "aplicaciones",
        "matemáticas", "matematicas", "física", "fisica", "derecho",
        "educacion", "educación", "curso",
    }
    english_name_markers = {
        "the", "and", "for", "with", "this", "from", "that", "your", "into",
        "through", "about", "how", "will", "you", "are", "overview",
        "learning", "science", "introduction", "basics", "basic",
        "fundamentals", "yourself", "english", "spanish", "getting",
        "started", "there", "course", "network", "framework",
        "verification", "marketplace", "pronunciation", "assessment",
        "sustainable", "technologies", "industry", "management",
        "educational",
    }
    english_name_score = sum(
        1 for marker in english_name_markers if marker in name_word_set
    )
    if (
        re.search(r"[áéíóúñ¿¡]", name.casefold())
        or len(clear_spanish_name_markers.intersection(name_word_set)) >= 2
    ) and english_name_score < 3:
        return "es"
    other_language_markers = {
        "de": {"der", "die", "das", "und", "für", "mit", "von", "ist",
               "einführung", "virtuelle", "wandel"},
        "fr": {"les", "des", "dans", "pour", "avec", "est", "une",
               "cours", "apprentissage"},
        "it": {"gli", "della", "degli", "delle", "nella", "sono",
               "corso", "apprendimento", "storia"},
        "pt": {"não", "são", "dos", "das", "uma", "pelo", "pela",
               "aprendizagem", "dados", "introdução", "gestão"},
        "ca": {"els", "dels", "amb", "aquest", "aquesta", "curs",
               "dades", "aprenentatge", "introducció", "gestió"},
    }
    for language, markers in other_language_markers.items():
        if sum(1 for marker in markers if marker in word_set) >= 3:
            return language

    english_markers = {
        "the", "and", "for", "with", "this", "from", "that", "your", "into",
        "through", "about", "how", "will", "you", "are", "overview",
        "learning", "science", "introduction", "basics", "basic",
        "fundamentals", "yourself", "english", "spanish", "getting",
        "started", "there", "course", "network", "framework",
        "verification", "marketplace", "pronunciation", "assessment",
        "sustainable", "technologies", "industry", "management",
        "educational",
    }
    spanish_markers = {
        "de", "la", "el", "los", "las", "del", "para", "con", "una", "por",
        "sobre", "como", "más", "sus", "este", "esta", "entre",
        "introducción", "gestión", "datos", "diseño", "búsqueda",
        "programación", "bases", "redes", "aprender",
    }
    english_title_score = 3 * sum(
        1 for marker in english_markers if marker in name_word_set
    )
    spanish_title_score = 3 * sum(
        1 for marker in spanish_markers if marker in name_word_set
    )
    english_score = english_title_score + sum(
        1 for marker in english_markers if marker in word_set
    )
    spanish_score = spanish_title_score + sum(
        1 for marker in spanish_markers if marker in word_set
    )
    if english_score > spanish_score and (
        english_title_score > 0
        or (
            spanish_title_score == 0
            and not re.search(r"[áéíóúñ¿¡]", name.casefold())
            and english_score >= max(4, spanish_score * 3)
        )
    ):
        return "en"
    if re.search(r"[áéíóúñ¿¡]", combined):
        return "es"
    return "es"


_OPENEDX_ACRONYM_TITLE_RE = re.compile(
    r"^[A-Z0-9][A-Za-z0-9._-]{1,18}(?:\s+(?:[IVX]+|\d+|[A-Za-z0-9._-]{1,6}))?$"
)
_OPENEDX_LEADING_DURATION_HEADING_RE = re.compile(
    r"^(?:Duration|Duraci[oó]n|Durada)\b.{0,190}?"
    r"\b(?:About\s+(?:this|the)\s+(?:course|mooc)|"
    r"Acerca\s+de\s+este\s+(?:curso|mooc)|"
    r"Description\s+of\s+the\s+(?:mooc|course)|"
    r"Descripci[oó]n\s+del\s+(?:mooc|curso)|"
    r"Course\s+(?:description|overview)|"
    r"Objectives?\s+of\s+the\s+(?:mooc|course)|"
    r"Objetivos?\s+del\s+(?:mooc|curso)|"
    r"Learning\s+(?:objectives?|outcomes?)|"
    r"Objetivos?\s+de\s+aprendizaje|"
    r"Resultados?\s+de\s+aprendizaje|"
    r"Context\s+and\s+overview)\s*[:.\-–]?\s*",
    re.IGNORECASE,
)
_OPENEDX_BARE_DURATION_PREFIX_RE = re.compile(
    r"^(?:Duration|Duraci[oó]n|Durada)\s*(?:[:.\-–]\s*|\s+)"
    r"(?:-\s+|\d+(?:[.,]\d+)?\s*(?:weeks?|semanas?|setmanes|hours?|horas?|hores)\b"
    r"(?:\s*\([^)]{1,90}\))?\.?\s+)",
    re.IGNORECASE,
)
_OPENEDX_LEADING_SECTION_LABEL_RE = re.compile(
    r"^(?:About\s+(?:this|the)\s+(?:course|mooc)|"
    r"Acerca\s+de\s+este\s+(?:curso|mooc)|"
    r"Description\s+of\s+the\s+(?:mooc|course)|"
    r"Descripci[oó]n\s+del\s+(?:mooc|curso)|"
    r"Learning\s+(?:objectives?|outcomes?)|"
    r"Objetivos?\s+de\s+aprendizaje)\s*[:.\-–]?\s*",
    re.IGNORECASE,
)
_OPENEDX_TRAILING_ORPHAN_PROMPT_RE = re.compile(
    r"\s+(?:What\s+will\s+you\s+learn\??|"
    r"¿?Qu[eé]\s+aprender[aá]s\??)\s*$",
    re.IGNORECASE,
)


def _openedx_strip_leading_heading(text: str) -> str:
    if not text:
        return ""
    cleaned = _OPENEDX_LEADING_DURATION_HEADING_RE.sub("", text, count=1).strip()
    cleaned = _OPENEDX_BARE_DURATION_PREFIX_RE.sub("", cleaned, count=1).strip()
    cleaned = _OPENEDX_LEADING_SECTION_LABEL_RE.sub("", cleaned, count=1).strip()
    if len(cleaned) >= 240 and re.match(
        r"^(?:This\s+(?:MOOC|course)\s+is\s+(?:based\s+on|funded\s+by|"
        r"co-funded\s+by)|Este\s+(?:MOOC|curso)\s+(?:se\s+basa\s+en|"
        r"est[aá]\s+financiado\s+por))\b",
        cleaned,
        flags=re.I,
    ):
        promoted = strip_consortium_attribution_for_category(cleaned)
        promoted = re.sub(
            r"^(?:What\s+will\s+you\s+learn\??|"
            r"¿?Qu[eé]\s+aprender[aá]s\??)\s*[:.\-–]?\s*",
            "",
            promoted,
            flags=re.I,
        ).strip()
        promoted = _OPENEDX_LEADING_SECTION_LABEL_RE.sub(
            "", promoted, count=1
        ).strip()
        if len(promoted) >= 120:
            cleaned = promoted
    if len(cleaned) >= 60:
        trimmed = _OPENEDX_TRAILING_ORPHAN_PROMPT_RE.sub("", cleaned).strip()
        if len(trimmed) >= 60:
            cleaned = trimmed
    return cleaned


def _openedx_explicit_access_type(
    overview: str,
    *,
    course_id: str = "",
) -> AccessType | None:
    lowered = overview.casefold()
    no_certificate = (
        "no dispone de acreditaciones",
        "no disposa d'acreditacions",
        "no disposa d\u2019acreditacions",
        "sin certificado",
        "sense certificat",
        "no ofrece certificado",
        "no otorga certificado",
        "no se emite certificado",
        "no emite certificado",
        "no s'emet",
        "no s\u2019emet",
        "no emet certificat",
        "no expide certificado",
        "no incluye certificado",
        "does not provide certificate",
        "does not offer certificate",
        "no certificate offered",
    )
    if any(marker in lowered for marker in no_certificate):
        return AccessType.free_no_certificate
    free_certificate = (
        "certificado gratuito",
        "credencial gratuita",
        "diploma gratuito",
        "certificate free",
        "free certificate",
        "gratuito el certificado",
    )
    if any(marker in lowered for marker in free_certificate):
        return AccessType.free_with_certificate
    paid_certificate_listener = bool(
        ("verificable" in lowered and ("gratuita" in lowered or "gratis" in lowered))
        or (
            "certificate" in lowered
            and ("free audit" in lowered or "audit for free" in lowered)
        )
        or re.search(r"\binscribirse\s+como\s+oyente\b|\bmodo\s+oyente\b", lowered)
        or re.search(
            r"\b(?:certificado|credencial|acreditaci[oó]n)\b[^.!?\n]{0,65}"
            r"\b(?:pago|cost[eo]|tasas?|euros?|\d+\s*€)\b"
            r"|\b(?:pago|cost[eo]|tasas?)\b[^.!?\n]{0,55}"
            r"\b(?:certificado|credencial|acreditaci[oó]n)\b",
            lowered,
        )
        or (
            "edx.org" in lowered
            and not re.search(
                r"\b(?:sense\s+[aà]nim\s+de\s+lucre|miembro\s+de|"
                r"member\s+of|forma\s+part)\b[^.!?\n]{0,45}edx\.org",
                lowered,
            )
        )
        or "edxorg+" in course_id.casefold()
    )
    if paid_certificate_listener:
        return AccessType.free_audit_paid_certificate
    return detect_access_type(overview)


def _openedx_access_type(
    overview: str,
    *,
    course_id: str = "",
    default: AccessType = AccessType.free_audit_paid_certificate,
) -> AccessType:
    explicit = _openedx_explicit_access_type(overview, course_id=course_id)
    return explicit if explicit is not None else default


def _openedx_classify_enrollment_modes(
    payload: Any,
) -> tuple[bool, AccessType | None]:
    if not isinstance(payload, dict):
        return True, None
    raw_modes = payload.get("course_modes")
    if not isinstance(raw_modes, list) or not raw_modes:
        return True, None
    parsed: list[tuple[str, float]] = []
    for item in raw_modes:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip().casefold()
        raw_p = item.get("min_price")
        if raw_p is None:
            price = 0.0
        elif isinstance(raw_p, (int, float)) and not isinstance(raw_p, bool):
            price = float(raw_p)
        elif isinstance(raw_p, str):
            try:
                price = float(raw_p.strip().replace(",", "."))
            except ValueError:
                continue
        else:
            continue
        parsed.append((slug, price))
    if not parsed:
        return True, None
    has_free = any(price <= 0 for _, price in parsed)
    has_paid = any(price > 0 for _, price in parsed)
    if not has_free and has_paid:
        return False, None
    if has_free and has_paid:
        return True, AccessType.free_audit_paid_certificate
    free_cert_slugs = {"verified", "credit", "professional", "no-id-professional"}
    if any(slug in free_cert_slugs and price <= 0 for slug, price in parsed):
        return True, AccessType.free_with_certificate
    return True, AccessType.free_no_certificate


def _openedx_weeks(overview: str) -> int | None:
    matches = re.findall(
        r"\b(?:duration|duración)\s*:?\s*(\d+(?:[.,]\d+)?)\s*(?:weeks?|semanas?)\b",
        overview,
        re.IGNORECASE,
    )
    if matches:
        return int(float(matches[0].replace(",", ".")))
    match = re.search(
        r"\b(\d+(?:[.,]\d+)?)\s*(?:weeks?|semanas?)\b",
        overview,
        re.IGNORECASE,
    )
    return int(float(match.group(1).replace(",", "."))) if match else None


@register_driver("openedx_courses_api")
def _openedx_courses_api(
    adapter: Any,
    url: str,
    provider: ProviderDefinition,
    params: dict[str, Any],
    limit: int,
    enable_modules: bool,
) -> Iterable[Course]:
    del url, enable_modules
    allowed_languages = set(params.get("allowed_languages") or ["es", "en"])
    exclude_orgs = {
        str(org).casefold()
        for org in (params.get("exclude_orgs") or [])
    }
    today = datetime.now(UTC).date()
    emitted = 0
    state = {"url_error_count": 0, "complete": True}
    kept: dict[tuple[str, str], tuple[Course, datetime | None]] = {}
    host = urlsplit(provider.base_url).netloc
    permitted_hosts = {h.casefold().rstrip(".") for h in provider.allowed_hosts}

    def _host_permitted(candidate_host: str) -> bool:
        norm = candidate_host.casefold().rstrip(".")
        return bool(norm) and any(
            norm == allowed or norm.endswith(f".{allowed}") for allowed in permitted_hosts
        )

    def _eligible_record(
        record: Any,
    ) -> tuple[str, str, str, datetime | None, str | None, str | None, str | None] | None:
        if not isinstance(record, dict):
            return None
        if record.get("hidden") is True or record.get("invitation_only") is True:
            return None
        end = _parse_iso_datetime(record.get("end"))
        enrollment_end = _parse_iso_datetime(record.get("enrollment_end"))
        if (end and end.date() < today) or (enrollment_end and enrollment_end.date() < today):
            return None
        course_id = str(record.get("course_id") or record.get("id") or "").strip()
        name = clean_text_field(record.get("name")) or ""
        if not course_id or not name:
            return None
        folded_name = name.casefold()
        if (
            "pruebas" in folded_name
            or "guía audiovisual usuario" in folded_name
            or folded_name.startswith(("prueba ", "dummy "))
        ):
            return None
        org = str(record.get("org") or "").casefold()
        if org in exclude_orgs or org.startswith(("prueba", "dummy")):
            return None
        explicit_lang = _openedx_explicit_id_language(course_id)
        if explicit_lang is not None and explicit_lang not in allowed_languages:
            return None
        norm_title = re.sub(r"\W+", " ", folded_name).strip()
        start = _parse_iso_datetime(record.get("start"))
        raw_rec_short = record.get("short_description")
        rec_short = raw_rec_short if isinstance(raw_rec_short, str) else None
        rec_img = _openedx_media_image(record)
        return course_id, name, norm_title, start, explicit_lang, rec_short, rec_img

    def iter_courses() -> Iterator[Course]:
        nonlocal emitted
        api_host = host
        isolated_detail_http_errors = 0
        detail_attempts = 0
        prefetched_details: dict[
            str, tuple[str | None, HTTPStatusError | None]
        ] = {}
        fast_oedx_mode = (
            Crawler is _DEFAULT_CRAWLER
            and "PYTEST_CURRENT_TEST" not in os.environ
        )

        def _prefetch_openedx_page_details(page_data: Any) -> None:
            if not fast_oedx_mode or not isinstance(page_data, dict):
                return
            raw_results = page_data.get("results")
            if not isinstance(raw_results, list) or len(raw_results) <= 1:
                return
            detail_urls: list[str] = []
            for rec in raw_results:
                elig = _eligible_record(rec)
                if elig is None:
                    continue
                cid, _, nt, st, elang, _, _ = elig
                if (
                    limit == 0
                    and elang is not None
                    and (nt, elang) in kept
                ):
                    prev_st = kept[(nt, elang)][1]
                    if st is None or (prev_st is not None and st <= prev_st):
                        continue
                d_url = (
                    f"https://{api_host}/api/courses/v1/courses/"
                    f"{quote(cid, safe='')}/"
                )
                if d_url not in prefetched_details:
                    detail_urls.append(d_url)
                if limit > 0 and (emitted + len(detail_urls)) >= limit + 4:
                    break
            if len(detail_urls) <= 1:
                return

            tls_oedx = threading.local()
            oedx_crawlers: list[Crawler] = []
            oc_lock = threading.Lock()
            pace_lock = threading.Lock()
            next_slot = [0.0]
            step_s = float(params.get("request_delay", 0.08))

            def _oedx_worker_crawler() -> Crawler:
                inst: Crawler | None = getattr(tls_oedx, "crawler", None)
                if inst is None:
                    created = Crawler(render=False, delay=0.0)
                    created.__enter__()
                    with oc_lock:
                        oedx_crawlers.append(created)
                    tls_oedx.crawler = created
                    return created
                return inst

            def _one_detail(
                u: str,
            ) -> tuple[str, str | None, HTTPStatusError | None]:
                with pace_lock:
                    now = time.monotonic()
                    wait_s = max(0.0, next_slot[0] - now)
                    next_slot[0] = max(now, next_slot[0]) + step_s
                if wait_s > 0:
                    time.sleep(wait_s)
                wc = _oedx_worker_crawler()
                try:
                    txt = wc.get(
                        u,
                        expected_format="json",
                        allowed_hosts=provider.allowed_hosts,
                        max_bytes=MAX_RESPONSE_BYTES,
                    )
                    return u, txt, None
                except HTTPStatusError as http_err:
                    return u, None, http_err
                except Exception:
                    return u, None, None

            try:
                with ThreadPoolExecutor(
                    max_workers=min(4, len(detail_urls))
                ) as pool:
                    for u_key, txt_val, err_val in pool.map(
                        _one_detail, detail_urls
                    ):
                        if txt_val is not None or err_val is not None:
                            prefetched_details[u_key] = (txt_val, err_val)
            finally:
                for oc_inst in oedx_crawlers:
                    oc_inst.__exit__(None, None, None)

        def _fetch_page(crawler: Crawler, target_page_url: str) -> Any:
            nonlocal api_host
            if (
                type(crawler) is _DEFAULT_CRAWLER
                and type(crawler).get is _DEFAULT_CRAWLER_GET
                and "get" not in crawler.__dict__
            ):
                resp = crawler.get_response(
                    target_page_url,
                    expected_format="json",
                    retries=1,
                    allowed_hosts=provider.allowed_hosts,
                    max_bytes=MAX_RESPONSE_BYTES,
                )
                final_host = urlsplit(str(resp.url)).netloc
                if _host_permitted(final_host):
                    api_host = final_host
                parsed_page = json.loads(resp.text)
                if "/api/courses/v1/courses" in target_page_url:
                    _prefetch_openedx_page_details(parsed_page)
                return parsed_page
            payload_text = crawler.get(
                target_page_url,
                expected_format="json",
                allowed_hosts=provider.allowed_hosts,
                max_bytes=MAX_RESPONSE_BYTES,
            )
            return json.loads(payload_text)

        def _fetch_and_keep(
            crawler: Crawler,
            course_id: str,
            name: str,
            norm_title: str,
            start: datetime | None,
            explicit_lang: str | None,
            list_short_desc: str | None = None,
            list_image: str | None = None,
        ) -> bool:
            nonlocal isolated_detail_http_errors, detail_attempts
            if (
                limit == 0
                and explicit_lang is not None
                and (norm_title, explicit_lang) in kept
            ):
                prev_start = kept[(norm_title, explicit_lang)][1]
                if start is None or (prev_start is not None and start <= prev_start):
                    return True

            detail_url = (
                f"https://{api_host}/api/courses/v1/courses/"
                f"{quote(course_id, safe='')}/"
            )
            detail_attempts += 1
            try:
                pf_det = prefetched_details.pop(detail_url, None)
                if pf_det is not None and pf_det[1] is not None:
                    raise pf_det[1]
                if pf_det is not None and pf_det[0] is not None:
                    detail_text = pf_det[0]
                else:
                    detail_text = crawler.get(
                        detail_url,
                        expected_format="json",
                        allowed_hosts=provider.allowed_hosts,
                        max_bytes=MAX_RESPONSE_BYTES,
                    )
                detail = json.loads(detail_text)
            except HTTPStatusError as exc:
                state["url_error_count"] += 1
                if not exc.waf_blocked and (
                    exc.status_code in {404, 410} or 500 <= exc.status_code <= 599
                ):
                    isolated_detail_http_errors += 1
                    logger.warning(
                        "Open edX course detail skipped url=%s status=%s",
                        detail_url,
                        exc.status_code,
                    )
                else:
                    state["complete"] = False
                return False
            except (NetworkError, ParsingError, json.JSONDecodeError):
                state["url_error_count"] += 1
                state["complete"] = False
                return False

            overview = re.sub(
                r"<style\b[^>]*>.*?</style>",
                "",
                str(detail.get("overview") or ""),
                flags=re.I | re.S,
            )
            overview = re.sub(
                r"<script\b[^>]*>.*?</script>",
                "",
                overview,
                flags=re.I | re.S,
            )
            raw_overview_html = overview
            overview = clean_text_field(overview) or ""
            if detail.get("is_paid_only") is True or _OPENEDX_PAID_PURCHASE_ONLY_RE.search(
                overview
            ):
                return False
            raw_short = detail.get("short_description") or list_short_desc
            short_description, subject_tag = _openedx_extract_short_meta(raw_short)
            language = _openedx_real_language(course_id, name, overview)
            if language not in allowed_languages:
                return False
            explicit_access = _openedx_explicit_access_type(
                overview,
                course_id=course_id,
            )
            if provider.access_type_mode == "fixed":
                access_type = provider.default_access_type
            elif explicit_access is not None:
                access_type = explicit_access
            else:
                enr_access: AccessType | None = None
                should_probe_enr = bool(
                    params.get(
                        "verify_enrollment_modes",
                        "PYTEST_CURRENT_TEST" not in os.environ,
                    )
                )
                if should_probe_enr:
                    enr_url = (
                        f"https://{api_host}/api/enrollment/v1/course/"
                        f"{quote(course_id, safe=':+')}"
                    )
                    try:
                        enr_payload = _fetch_page(crawler, enr_url)
                        enr_free, enr_access = (
                            _openedx_classify_enrollment_modes(enr_payload)
                        )
                        if not enr_free:
                            return False
                    except Exception:
                        enr_access = None
                access_type = (
                    enr_access
                    if enr_access is not None
                    else AccessType.free_audit_paid_certificate
                )
            effort = clean_text_field(detail.get("effort"))
            time_required: str | None = (
                _openedx_normalize_effort(effort, overview, raw_short)
                if effort
                else None
            )
            if time_required is None:
                time_required = _openedx_extract_hours(raw_short, overview)
            cleaned_overview = _openedx_strip_leading_heading(
                _openedx_clean_description(raw_overview_html)
            )
            if len(cleaned_overview) >= 120 and cleaned_overview.startswith(
                "Calendario del curso"
            ):
                m_body = re.search(
                    r"(?:Presentaci[oó]n|Introducci[oó]n|Descripci[oó]n(?:\s+del\s+curso)?|"
                    r"Sobre\s+este\s+curso|Objetivos|Este\s+curso\s+|El\s+curso\s+|En\s+este\s+curso\s+)",
                    cleaned_overview[20:900],
                )
                if m_body:
                    trimmed_ov = _openedx_strip_leading_heading(
                        cleaned_overview[20 + m_body.start() :].strip()
                    )
                    if len(trimmed_ov) >= 80:
                        cleaned_overview = trimmed_ov
            use_short = (
                bool(short_description and len(short_description) >= 80)
                and not _openedx_should_prefer_overview(
                    short_description,
                    cleaned_overview,
                    language,
                )
            )
            raw_desc = (
                short_description
                if use_short
                else (cleaned_overview or short_description)
            )
            description = (
                _openedx_strip_leading_heading(raw_desc) if raw_desc else ""
            )
            resolved_cat_hint = subject_tag
            if (
                not resolved_cat_hint
                and description
                and _OPENEDX_ACRONYM_TITLE_RE.fullmatch(name.strip())
                and resolve_category(title=name) == "Pendiente_Categoria"
            ):
                topical_desc = strip_consortium_attribution_for_category(
                    description[:1000]
                )
                if len(topical_desc) >= 25:
                    rescued_cat = resolve_category(
                        title=name,
                        keywords=[topical_desc],
                    )
                    if rescued_cat != "Pendiente_Categoria":
                        resolved_cat_hint = rescued_cat
            image_url = _openedx_media_image(detail) or list_image
            public_url = f"https://{host}/courses/{course_id}/about"
            try:
                course = Course(
                    name=name,
                    url=public_url,
                    description=description or None,
                    provider=provider.name,
                    category=resolved_cat_hint,
                    keywords=[subject_tag] if subject_tag else None,
                    access_type=access_type,
                    educational_level=None,
                    time_required=time_required,
                    image=image_url,
                    in_language=language,
                    in_languages=[language],
                    is_accessible_for_free=True,
                )
            except (ValidationError, ValueError):
                state["url_error_count"] += 1
                return False
            dedupe_key = (norm_title, language)
            previous = kept.get(dedupe_key)
            if dedupe_key not in kept or (
                start is not None
                and (
                    previous is None
                    or previous[1] is None
                    or (isinstance(previous[1], datetime) and start > previous[1])
                )
            ):
                kept[dedupe_key] = (course, start)
            return True

        with (
            Crawler(
                render=False,
                delay=float(params.get("request_delay", 0.10)),
            )
            if fast_oedx_mode
            else Crawler()
        ) as crawler:
            page_url = f"https://{host}/api/courses/v1/courses/?page_size=100"
            if limit > 0:
                while page_url:
                    try:
                        payload = _fetch_page(crawler, page_url)
                    except (NetworkError, ParsingError, json.JSONDecodeError) as exc:
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning("Open edX page failed url=%s error=%s", page_url, exc)
                        break
                    results = payload.get("results", []) if isinstance(payload, dict) else []
                    if not isinstance(results, list):
                        break
                    for record in results:
                        eligible = _eligible_record(record)
                        if eligible is None:
                            continue
                        _fetch_and_keep(crawler, *eligible)
                        if len(kept) >= limit:
                            break
                    next_url = payload.get("pagination", {}).get("next") if isinstance(payload, dict) else None
                    if not isinstance(next_url, str) or not next_url or len(kept) >= limit:
                        break
                    page_url = next_url if next_url.startswith("http") else f"https://{api_host}{next_url}"
            else:
                staged_candidates: list[
                    tuple[int, str, str, str, datetime | None, str | None, str | None, str | None]
                ] = []
                title_counts: dict[str, int] = {}
                while page_url:
                    try:
                        payload = _fetch_page(crawler, page_url)
                    except (NetworkError, ParsingError, json.JSONDecodeError) as exc:
                        state["url_error_count"] += 1
                        state["complete"] = False
                        logger.warning("Open edX page failed url=%s error=%s", page_url, exc)
                        break
                    results = payload.get("results", []) if isinstance(payload, dict) else []
                    if not isinstance(results, list):
                        break
                    for record in results:
                        eligible = _eligible_record(record)
                        if eligible is None:
                            continue
                        cid, nm, norm_t, st_dt, exp_lang, r_sd, r_im = eligible
                        title_counts[norm_t] = title_counts.get(norm_t, 0) + 1
                        staged_candidates.append(
                            (len(staged_candidates), cid, nm, norm_t, st_dt, exp_lang, r_sd, r_im)
                        )
                    next_url = payload.get("pagination", {}).get("next") if isinstance(payload, dict) else None
                    if not isinstance(next_url, str) or not next_url:
                        break
                    page_url = next_url if next_url.startswith("http") else f"https://{api_host}{next_url}"

                staged_candidates.sort(
                    key=lambda item: (
                        item[0]
                        if title_counts.get(item[3], 0) <= 1
                        else -int(item[4].timestamp()) if item[4] is not None else item[0]
                    )
                )
                satisfied_single_lang_titles: set[str] = set()
                for _, cid, nm, norm_t, st_dt, exp_lang, r_sd, r_im in staged_candidates:
                    if title_counts.get(norm_t, 0) > 1 and norm_t in satisfied_single_lang_titles:
                        continue
                    ok = _fetch_and_keep(
                        crawler, cid, nm, norm_t, st_dt, exp_lang, r_sd, r_im
                    )
                    if ok and title_counts.get(norm_t, 0) > 1 and exp_lang is None:
                        satisfied_single_lang_titles.add(norm_t)

            if isolated_detail_http_errors > 0 and (
                len(kept) == 0 or isolated_detail_http_errors * 10 > detail_attempts
            ):
                state["complete"] = False

            for course, _ in kept.values():
                yield course
                emitted += 1
        _sync_adapter_status(
            adapter,
            url_error_count=state["url_error_count"],
            enumeration_complete=bool(state["complete"] and limit == 0),
        )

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
