"""Bounded, opt-in diagnostics for public course catalogues."""

from __future__ import annotations

import gzip
import hashlib
import io
import ipaddress
import re
import socket
import time
from collections import Counter
from collections.abc import Callable
from typing import Any, TypedDict
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from defusedxml import ElementTree as ET

from core.crawler import Crawler, _PinnedHTTPTransport
from core.exceptions import BrowserUnavailableError, NetworkError
from core.extractor import (
    extract_course_candidates,
    extract_itemlist_entries,
    extract_ssr_json_candidates,
)
from core.manifest import ProviderDefinition
from core.parser import CoursehoodGate, Parser
from core.quality import BatchQualityGate, is_placeholder_course_title
from schemas.models import MAX_COURSE_TITLE_LENGTH, Course

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_SENSITIVE_QUERY_KEYS = {
    "bearer",
    "access_token",
    "api_key",
    "auth",
    "code",
    "csrf",
    "credential",
    "jwt",
    "key",
    "nonce",
    "oauth",
    "password",
    "passwd",
    "secret",
    "session",
    "sig",
    "signature",
    "state",
    "ticket",
    "token",
}
_WAF_MARKERS = {
    "akamai": ("akamai", "reference #"),
    "cloudflare": ("cloudflare", "cf-ray", "checking your browser"),
    "datadome": ("datadome", "captcha-delivery.com"),
    "imperva": ("imperva", "incapsula"),
}
_DEFAULT_LIMITS = {
    "deadline": 20.0,
    "request_timeout": 8.0,
    "max_response_bytes": 4 * 1024 * 1024,
    "max_redirects": 5,
    "max_requests": 12,
}


class _FetchOptions(TypedDict):
    deadline: float
    request_timeout: float
    max_response_bytes: int
    max_redirects: int
    max_requests: int
    request_count: list[int]
    seed_host: str
    resolver: Callable[[str], list[str]]
    allowed_hosts: set[str]


class ProbeError(ValueError):
    """Raised when a probe URL or a hard resource budget is invalid."""


def sanitize_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    hostname = (parsed.hostname or "").casefold().rstrip(".")
    if not hostname:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    serialized_host = f"[{hostname}]" if ":" in hostname else hostname
    netloc = serialized_host if port in {None, 443} else f"{serialized_host}:{port}"
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not _is_sensitive_query_key(key)
        ]
    )
    return urlunsplit(("https", netloc, parsed.path, query, ""))


def _is_sensitive_query_key(key: str) -> bool:
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).casefold()
    parts = set(re.split(r"[^a-z0-9]+", normalized))
    return bool(parts.intersection(_SENSITIVE_QUERY_KEYS))


def _resolve_public_ips(host: str) -> list[str]:
    try:
        records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ProbeError(f"Could not resolve public host {host!r}") from exc
    address_values = {
        record[4][0].split("%", 1)[0]
        for record in records
        if isinstance(record[4][0], str)
    }
    addresses = sorted(address_values)
    if not addresses:
        raise ProbeError(f"Host {host!r} has no DNS addresses")
    return addresses


def _probe_url_host(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ProbeError("Probe URLs must be valid HTTPS URLs on port 443") from exc
    host = (parsed.hostname or "").casefold().rstrip(".")
    if (
        parsed.scheme.casefold() != "https"
        or port not in {None, 443}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ProbeError("Probe requires HTTPS on port 443 with no credentials or fragment")
    return host


def _validate_public_url(
    url: str,
    resolver: Callable[[str], list[str]],
) -> tuple[str, tuple[str, ...]]:
    host = _probe_url_host(url)
    addresses = resolver(host)
    if not addresses:
        raise ProbeError(f"Host {host!r} has no DNS addresses")
    validated_addresses: list[str] = []
    for address in addresses:
        try:
            resolved_ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError as exc:
            raise ProbeError(f"Host {host!r} resolved to an invalid IP address") from exc
        if not resolved_ip.is_global:
            raise ProbeError(f"Host {host!r} resolves to a non-public IP address")
        normalized = str(resolved_ip)
        if normalized not in validated_addresses:
            validated_addresses.append(normalized)
    return host, tuple(validated_addresses)


def _same_site(seed_host: str, candidate_host: str) -> bool:
    return (
        candidate_host == seed_host
        or candidate_host.endswith(f".{seed_host}")
        or seed_host.endswith(f".{candidate_host}")
    )


def _fetch_bounded(
    client: httpx.Client,
    url: str,
    *,
    deadline: float,
    request_timeout: float,
    max_response_bytes: int,
    max_redirects: int,
    max_requests: int,
    request_count: list[int],
    seed_host: str,
    resolver: Callable[[str], list[str]],
    allowed_hosts: set[str],
    transport: _PinnedHTTPTransport,
) -> tuple[int, dict[str, str], bytes, str]:
    current = url
    redirects = 0
    while True:
        if request_count[0] >= max_requests:
            raise ProbeError("Probe request budget exhausted")
        if time.monotonic() >= deadline:
            raise ProbeError("Probe deadline exceeded")
        host = _probe_url_host(current)
        if not _same_site(seed_host, host):
            raise ProbeError("Redirect or candidate host is outside the seed site")
        _, addresses = _validate_public_url(current, resolver)
        transport.set_pins(host, addresses)
        allowed_hosts.add(host)
        request_count[0] += 1
        timeout = min(request_timeout, max(0.1, deadline - time.monotonic()))
        try:
            with client.stream(
                "GET",
                current,
                timeout=timeout,
                follow_redirects=False,
            ) as response:
                status = response.status_code
                headers = {key.casefold(): value for key, value in response.headers.items()}
                if status in _REDIRECT_STATUSES:
                    location = headers.get("location")
                    if not location:
                        raise ProbeError("Redirect response did not contain a Location header")
                    if redirects >= max_redirects:
                        raise ProbeError("Maximum redirect count exceeded")
                    current = urljoin(current, location)
                    redirects += 1
                    continue
                body = bytearray()
                length = headers.get("content-length")
                if length is not None:
                    try:
                        content_length = int(length)
                    except ValueError:
                        content_length = -1
                    if content_length > max_response_bytes:
                        raise ProbeError("Response exceeds the configured byte limit")
                for chunk in response.iter_bytes():
                    if time.monotonic() >= deadline:
                        raise ProbeError("Probe deadline exceeded while reading response")
                    body.extend(chunk)
                    if len(body) > max_response_bytes:
                        raise ProbeError("Response exceeds the configured byte limit")
                return status, headers, bytes(body), current
        except httpx.HTTPError as exc:
            raise ProbeError(f"HTTP probe request failed: {exc}") from exc


def _waf_result(
    status: int,
    headers: dict[str, str],
    body: bytes,
) -> tuple[bool, list[str], bool]:
    text = body[:256_000].decode("utf-8", errors="ignore").casefold()
    server = headers.get("server", "").casefold()
    header_text = " ".join(
        f"{key} {value}" for key, value in headers.items()
    ).casefold()
    signals: list[str] = []
    if status in {403, 429, 503}:
        signals.append(f"http_{status}")
    for vendor, markers in _WAF_MARKERS.items():
        if any(
            marker in text or marker in server or marker in header_text
            for marker in markers
        ):
            signals.append(vendor)
    signals = list(dict.fromkeys(signals))
    return bool(signals), signals, bool(signals)


def _decode_sitemap_payload(payload: bytes) -> bytes:
    if not payload.startswith(b"\x1f\x8b"):
        return payload
    with gzip.GzipFile(fileobj=io.BytesIO(payload)) as compressed:
        expanded = compressed.read(4 * 1024 * 1024 + 1)
    if len(expanded) > 4 * 1024 * 1024:
        raise ProbeError("Decompressed sitemap exceeds the configured byte limit")
    return expanded


def _collect_discovery(
    seed_url: str,
    seed_html: str,
    *,
    fetch: Callable[[str], tuple[int, dict[str, str], bytes, str]],
    max_requests: int,
    request_count: list[int],
    deadline: float,
    resolver: Callable[[str], list[str]],
    seed_host: str,
) -> tuple[list[dict[str, str]], dict[str, list[str]]]:
    candidates: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(url: str, source: str) -> None:
        candidate = sanitize_url(url)
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            return
        host = (parsed.hostname or "").casefold()
        try:
            _probe_url_host(candidate)
        except ProbeError:
            return
        if (
            candidate
            and _same_site(seed_host, host)
            and parsed.scheme == "https"
            and parsed.path not in {"", "/"}
            and candidate not in seen
        ):
            seen.add(candidate)
            candidates.append({"url": candidate, "source": source})

    item_entries = extract_itemlist_entries(seed_html, seed_url)
    for _, detail_url in item_entries:
        if detail_url:
            add(detail_url, "jsonld_itemlist")
    for link in Parser.extract_internal_links(Parser.parse_html(seed_html), seed_url):
        add(link, "html_links")

    parsed_seed = urlsplit(seed_url)
    origin = f"https://{parsed_seed.netloc}"
    sitemap_urls: list[str] = []
    validated_sitemaps: list[str] = []
    feed_urls: list[str] = []
    if request_count[0] < max_requests and time.monotonic() < deadline:
        try:
            robots_status, _, robots_body, _ = fetch(f"{origin}/robots.txt")
            if not 200 <= robots_status < 300:
                robots_body = b""
            for line in robots_body.decode("utf-8", errors="ignore").splitlines():
                key, separator, value = line.partition(":")
                if separator and key.strip().casefold() == "sitemap":
                    sitemap_urls.append(urljoin(origin, value.strip()))
        except (ProbeError, OSError):
            pass
    sitemap_urls.append(f"{origin}/sitemap.xml")
    for sitemap_url in list(dict.fromkeys(sitemap_urls))[:3]:
        if request_count[0] >= max_requests or time.monotonic() >= deadline:
            break
        try:
            sitemap_status, _, payload, final_url = fetch(sitemap_url)
            if not 200 <= sitemap_status < 300:
                continue
            payload = _decode_sitemap_payload(payload)
            root = ET.fromstring(payload)
            root_name = root.tag.rsplit("}", 1)[-1].casefold()
            if root_name not in {"urlset", "sitemapindex"}:
                continue
            validated_sitemaps.append(sitemap_url)
            nested_sitemaps: list[str] = []
            for element in root.iter():
                local_name = element.tag.rsplit("}", 1)[-1].casefold()
                value = (element.text or "").strip()
                if local_name == "loc" and value:
                    if value.casefold().split("?", 1)[0].endswith((".xml", ".xml.gz")):
                        nested_url = urljoin(final_url, value)
                        sitemap_urls.append(nested_url)
                        nested_sitemaps.append(nested_url)
                    else:
                        add(value, "sitemap")
            if root_name == "sitemapindex":
                for nested in nested_sitemaps[:2]:
                    if request_count[0] >= max_requests or time.monotonic() >= deadline:
                        break
                    try:
                        nested_status, _, nested_payload, _ = fetch(nested)
                        if not 200 <= nested_status < 300:
                            continue
                        nested_payload = _decode_sitemap_payload(nested_payload)
                        nested_root = ET.fromstring(nested_payload)
                        if nested_root.tag.rsplit("}", 1)[-1].casefold() != "urlset":
                            continue
                        validated_sitemaps.append(nested)
                        for item in nested_root.iter():
                            if item.tag.rsplit("}", 1)[-1].casefold() == "loc" and item.text:
                                location = item.text.strip()
                                if location.casefold().split("?", 1)[0].endswith((".xml", ".xml.gz")):
                                    continue
                                add(location, "sitemap")
                    except (ProbeError, ET.ParseError):
                        continue
        except (ProbeError, ET.ParseError, OSError, EOFError):
            continue

    soup = Parser.parse_html(seed_html)
    for link_tag in soup.find_all("link", rel="alternate", href=True):
        feed_type = str(link_tag.get("type", "")).casefold()
        if "rss" in feed_type or "atom" in feed_type:
            feed_urls.append(urljoin(seed_url, str(link_tag["href"])))
    for feed_url in feed_urls[:2]:
        if request_count[0] >= max_requests or time.monotonic() >= deadline:
            break
        try:
            feed_status, _, payload, _ = fetch(feed_url)
            if not 200 <= feed_status < 300:
                continue
            root = ET.fromstring(payload)
            for element in root.iter():
                if element.tag.rsplit("}", 1)[-1].casefold() == "link" and element.text:
                    add(urljoin(feed_url, element.text.strip()), "rss")
        except (ProbeError, ET.ParseError, OSError):
            continue

    return candidates, {
        "sitemap_urls": list(dict.fromkeys(validated_sitemaps)),
        "feed_urls": feed_urls,
    }


def _course_candidates(
    html: str,
    url: str,
    provider_name: str,
    url_include: list[str],
) -> dict[str, Course | None]:
    defaults = {"provider": provider_name}
    structured = next(
        (
            course
            for candidate in extract_course_candidates(html, url)
            if (course := CoursehoodGate.make_course(candidate, url, defaults)) is not None
        ),
        None,
    )
    ssr = next(
        (
            course
            for candidate in extract_ssr_json_candidates(html, url)
            if (course := CoursehoodGate.make_course(candidate, url, defaults)) is not None
        ),
        None,
    )
    generic = CoursehoodGate.parse_page(
        html,
        url,
        defaults,
        {"url_include": url_include},
        allow_dom_fallback=True,
    )
    return {
        "httpx": generic[0] if generic is not None else structured or ssr,
        "jsonld": structured,
        "ssr_json": ssr,
    }


def _score_courses(
    courses: list[Course | None],
    provider: ProviderDefinition,
) -> tuple[int, list[Course]]:
    fingerprints = Counter(
        hashlib.sha256((course.description or "").casefold().encode("utf-8")).hexdigest()
        for course in courses
        if course is not None and course.description
    )
    total = 0
    samples: list[Course] = []
    for course in courses:
        if course is None:
            continue
        points = 0
        if (
            course.name
            and len(course.name) <= MAX_COURSE_TITLE_LENGTH
            and not is_placeholder_course_title(course.name)
        ):
            points += 15
        if course.canonical_url:
            points += 10
        if course.description and len(course.description) >= 60:
            fingerprint = hashlib.sha256(course.description.casefold().encode("utf-8")).hexdigest()
            if fingerprints[fingerprint] == 1:
                points += 25
        if BatchQualityGate._invalid_reason(course, provider) is None:
            points += 10
        if course.in_language:
            points += 10
        if course.educational_level:
            points += 8
        if course.time_required:
            points += 8
        if course.category != "Pendiente_Categoria" or course.keywords:
            points += 8
        if course.authors or course.image:
            points += 6
        total += points
        if points >= 50:
            samples.append(course)
    return min(100, round(total / max(1, len(courses))),), samples


def _suggested_include(urls: list[str]) -> list[str]:
    paths = [urlsplit(url).path for url in urls if urlsplit(url).path not in {"", "/"}]
    if not paths:
        return []
    segments = [path.strip("/").split("/") for path in paths]
    common: list[str] = []
    for group in zip(*segments, strict=False):
        if len(set(group)) != 1:
            break
        common.append(group[0])
    prefix = "/" + "/".join(common) + ("/" if common else "")
    return [re.escape(prefix)] if prefix != "/" else []


def _provider_slug(host: str, supplied_id: str | None) -> str:
    slug = supplied_id or re.sub(r"[^a-z0-9]+", "_", host).strip("_")
    if not slug or not slug[0].isalpha():
        slug = f"probe_{slug}"
    return slug


def probe_site(
    seed_url: str,
    *,
    provider_id: str | None = None,
    provider_name: str | None = None,
    sample_size: int = 4,
    try_browser: bool = False,
    deadline_seconds: float = 20.0,
    request_timeout: float = 8.0,
    max_response_bytes: int = 4 * 1024 * 1024,
    max_redirects: int = 5,
    max_requests: int = 12,
    resolver: Callable[[str], list[str]] = _resolve_public_ips,
    client_factory: Callable[..., httpx.Client] = httpx.Client,
) -> dict[str, Any]:
    """Inspect one public catalogue using strict time, byte, redirect, and request budgets."""
    if not 1 <= sample_size <= 8:
        raise ProbeError("sample_size must be between 1 and 8")
    limits = (
        deadline_seconds,
        request_timeout,
        max_response_bytes,
        max_redirects,
        max_requests,
    )
    if any(value <= 0 for value in limits):
        raise ProbeError("Probe budgets must be positive")
    seed_host, seed_addresses = _validate_public_url(seed_url, resolver)
    transport = _PinnedHTTPTransport()
    transport.set_pins(seed_host, seed_addresses)
    clean_seed = sanitize_url(seed_url)
    suggested_id = _provider_slug(seed_host, provider_id)
    deadline = time.monotonic() + min(deadline_seconds, _DEFAULT_LIMITS["deadline"])
    request_count = [0]
    allowed_hosts = {seed_host}
    waf_signals: list[str] = []
    fetch_options: _FetchOptions = {
        "deadline": deadline,
        "request_timeout": min(request_timeout, _DEFAULT_LIMITS["request_timeout"]),
        "max_response_bytes": min(
            max_response_bytes,
            int(_DEFAULT_LIMITS["max_response_bytes"]),
        ),
        "max_redirects": min(max_redirects, int(_DEFAULT_LIMITS["max_redirects"])),
        "max_requests": min(max_requests, int(_DEFAULT_LIMITS["max_requests"])),
        "request_count": request_count,
        "seed_host": seed_host,
        "resolver": resolver,
        "allowed_hosts": allowed_hosts,
    }
    discovery: list[dict[str, str]] = []
    captures: list[tuple[str, str]] = []
    discovery_sources: dict[str, list[str]] = {}
    with client_factory(
        timeout=min(request_timeout, _DEFAULT_LIMITS["request_timeout"]),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        headers={"User-Agent": "CursodexBot/1.0 (+https://cursodex.com; academic research index)"},
    ) as client:
        def fetch(url: str) -> tuple[int, dict[str, str], bytes, str]:
            response = _fetch_bounded(client, url, transport=transport, **fetch_options)
            _, signals, _ = _waf_result(response[0], response[1], response[2])
            waf_signals.extend(signals)
            return response

        try:
            status, headers, body, final_seed = fetch(clean_seed)
            _, signals, _ = _waf_result(status, headers, body)
            waf_signals.extend(signals)
            if status < 200 or status >= 400:
                raise ProbeError(f"Seed returned HTTP {status}")
            seed_html = body.decode("utf-8", errors="replace")
            captures.append((final_seed, seed_html))
        except ProbeError as exc:
            waf_detected = bool(waf_signals)
            return {
                "probe_version": "1.0",
                "compatible": False,
                "discovery_candidates": [],
                "strategies_evaluated": [],
                "waf": {
                    "waf_detected": waf_detected,
                    "waf_signals": list(dict.fromkeys(waf_signals)),
                    "datacenter_waf_sensitive_hint": waf_detected,
                },
                "sample_courses": [],
                "suggested_provider": None,
                "error": str(exc),
            }

        discovered, source_urls = _collect_discovery(
            clean_seed,
            seed_html,
            fetch=fetch,
            max_requests=fetch_options["max_requests"],
            request_count=request_count,
            deadline=deadline,
            resolver=resolver,
            seed_host=seed_host,
        )
        discovery = discovered
        discovery_sources = source_urls
        sample_urls = [
            candidate["url"]
            for candidate in discovery
            if candidate["url"] != clean_seed
        ][:sample_size]
        for sample_url in sample_urls:
            if request_count[0] >= fetch_options["max_requests"] or time.monotonic() >= deadline:
                break
            try:
                status, headers, body, final_url = fetch(sample_url)
                _, signals, _ = _waf_result(status, headers, body)
                waf_signals.extend(signals)
                if status < 200 or status >= 400:
                    continue
                captures.append((final_url, body.decode("utf-8", errors="replace")))
            except ProbeError:
                continue

    include_patterns = _suggested_include([url for url, _ in captures[1:]])
    course_name = provider_name or seed_host
    provider_definition = ProviderDefinition.model_validate(
        {
            "id": suggested_id,
            "name": course_name,
            "base_url": clean_seed,
            "allowed_hosts": sorted(allowed_hosts),
            "default_language": "en",
            "recommended_limit": 0,
            "requires_browser": False,
            "datacenter_waf_sensitive": bool(waf_signals),
            "strategies": [{"driver": "sitemap_html"}],
        }
    )
    engines: dict[str, list[Course | None]] = {
        "httpx": [],
        "jsonld": [],
        "ssr_json": [],
    }
    for url, html in captures:
        extracted = _course_candidates(html, url, course_name, include_patterns)
        for name in engines:
            engines[name].append(extracted[name])
    strategies: list[dict[str, Any]] = []
    scores: dict[str, int] = {}
    sample_courses: list[Course] = []
    for engine_name, courses in engines.items():
        score, valid_courses = _score_courses(courses, provider_definition)
        scores[engine_name] = score
        strategies.append(
            {"transport": "httpx", "parser": engine_name, "score": score, "sample_count": len(valid_courses)}
        )
        if engine_name == "httpx":
            sample_courses = valid_courses

    if try_browser and (max(scores.values(), default=0) < 60 or scores.get("httpx", 0) < 60):
        browser_courses: list[Course | None] = []
        try:
            with Crawler(
                render=True,
                timeout=min(request_timeout, _DEFAULT_LIMITS["request_timeout"]),
                max_response_bytes=fetch_options["max_response_bytes"],
                max_request_duration=max(0.1, deadline - time.monotonic()),
                max_redirects=fetch_options["max_redirects"],
                max_requests=max(
                    1,
                    fetch_options["max_requests"] - request_count[0],
                ),
                revalidate_dns=True,
                delay=0,
            ) as crawler:
                for sample_url in sample_urls[:sample_size]:
                    if time.monotonic() >= deadline:
                        break
                    html = crawler.get(
                        sample_url,
                        render=True,
                        expected_format="html",
                        allowed_hosts=allowed_hosts,
                        reject_login_path=True,
                    )
                    extracted = _course_candidates(html, sample_url, course_name, include_patterns)
                    browser_courses.append(extracted["httpx"])
            browser_score, browser_valid = _score_courses(browser_courses, provider_definition)
            strategies.append(
                {"transport": "browser", "parser": "httpx", "score": browser_score, "sample_count": len(browser_valid)}
            )
            httpx_score = scores.get("httpx", 0)
            if browser_score > httpx_score and not (
                httpx_score >= 60 and httpx_score >= browser_score * 0.9
            ):
                sample_courses = browser_valid
        except BrowserUnavailableError as exc:
            strategies.append(
                {
                    "transport": "browser",
                    "parser": "httpx",
                    "score": 0,
                    "sample_count": 0,
                    "warning": str(exc),
                }
            )
        except NetworkError as exc:
            strategies.append(
                {
                    "transport": "browser",
                    "parser": "httpx",
                    "score": 0,
                    "sample_count": 0,
                    "warning": str(exc),
                }
            )

    best_engine = max(scores, key=lambda engine: scores[engine], default="httpx")
    selected_transport = "httpx"
    if try_browser:
        browser_result = next(
            (strategy for strategy in reversed(strategies) if strategy["transport"] == "browser"),
            None,
        )
        if browser_result and browser_result["score"] > scores.get("httpx", 0):
            if not (
                scores.get("httpx", 0) >= 60
                and scores["httpx"] >= browser_result["score"] * 0.9
            ):
                selected_transport = "browser"
    if best_engine not in {"httpx", "jsonld", "ssr_json"}:
        best_engine = "httpx"

    provider_slug = suggested_id
    suggested_params: dict[str, Any] = {
        "url_include": include_patterns,
        "url_exclude": [],
        "allow_dom_fallback": True,
    }
    selected_driver = "sitemap_html"
    if discovery_sources["feed_urls"]:
        selected_driver = "rss_catalog"
        suggested_params["feed_urls"] = [sanitize_url(url) for url in discovery_sources["feed_urls"][:2]]
    elif any(candidate["source"] == "jsonld_itemlist" for candidate in discovery):
        selected_driver = "jsonld_itemlist"
        suggested_params["seed_urls"] = [clean_seed]
        suggested_params["follow_detail"] = True
    elif discovery_sources["sitemap_urls"]:
        selected_driver = "sitemap_html"
        suggested_params["sitemap_urls"] = [
            sanitize_url(url) for url in discovery_sources["sitemap_urls"][:3]
        ]
        suggested_params["max_pages"] = min(100, max(1, len(discovery)))
    else:
        selected_driver = "html_catalog"
        suggested_params["seed_urls"] = [clean_seed]
        suggested_params["max_pages"] = 20

    suggested_provider = {
        "id": provider_slug,
        "name": course_name,
        "base_url": clean_seed,
        "allowed_hosts": sorted(allowed_hosts),
        "default_language": "en",
        "recommended_limit": 0,
        "requires_browser": selected_transport == "browser",
        "datacenter_waf_sensitive": bool(waf_signals),
        "strategies": [
            {
                "driver": selected_driver,
                "transport": selected_transport,
                "params": suggested_params,
            }
        ],
    }
    return {
        "probe_version": "1.0",
        "compatible": max(scores.values(), default=0) >= 60,
        "discovery_candidates": discovery[:sample_size * 4],
        "strategies_evaluated": strategies,
        "waf": {
            "waf_detected": bool(waf_signals),
            "waf_signals": list(dict.fromkeys(waf_signals)),
            "datacenter_waf_sensitive_hint": bool(waf_signals),
        },
        "sample_courses": [
            course.model_dump(mode="json") for course in sample_courses[:sample_size]
        ],
        "suggested_provider": suggested_provider,
        "requests_used": request_count[0],
        "allowed_hosts": sorted(allowed_hosts),
    }
