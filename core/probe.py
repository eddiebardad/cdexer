"""Bounded, opt-in diagnostics for public course catalogues."""

from __future__ import annotations

import gzip
import hashlib
import io
import ipaddress
import json
import re
import socket
import time
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any, TypedDict
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from defusedxml import ElementTree as ET

from core.crawler import Crawler, _PinnedHTTPTransport
from core.exceptions import BrowserUnavailableError, NetworkError
from core.extractor import (
    enrich_course_candidate_from_html,
    extract_course_candidates,
    extract_itemlist_entries,
    extract_json_catalog_urls,
    extract_page_language,
    extract_ssr_json_candidates,
)
from core.manifest import ProviderDefinition, load_provider_manifest
from core.parser import (
    CatalogCardHint,
    CoursehoodGate,
    Parser,
    _course_title_from_page,
    _is_course_detail_path,
    _is_institutional_about_path,
    course_info_fallback_url,
)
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
_CHALLENGE_MARKERS = {
    "akamai": ("akamai reference", "akamai bot manager"),
    "cloudflare": ("checking your browser", "just a moment", "turnstile", "challenge-platform"),
    "datadome": ("datadome", "captcha-delivery.com"),
    "imperva": ("incapsula", "imperva captcha"),
}
_DEFAULT_LIMITS = {
    "deadline": 20.0,
    "request_timeout": 8.0,
    "max_response_bytes": 4 * 1024 * 1024,
    "max_redirects": 5,
    "max_requests": 12,
}
_MULTI_LABEL_PUBLIC_SUFFIXES = frozenset(
    {
        "ac.uk",
        "co.ar",
        "co.br",
        "co.co",
        "co.in",
        "co.jp",
        "co.kr",
        "co.nz",
        "co.uk",
        "com.ar",
        "com.br",
        "com.co",
        "com.mx",
        "com.tr",
        "com.tw",
        "edu.ar",
        "edu.br",
        "edu.co",
        "edu.es",
        "edu.in",
        "edu.mx",
        "edu.pe",
        "edu.tr",
        "edu.uk",
        "gob.mx",
        "gov.ar",
        "gov.au",
        "gov.br",
        "gov.co",
        "gov.in",
        "gov.uk",
        "govt.nz",
        "org.ar",
        "org.br",
        "org.co",
        "org.es",
        "org.in",
        "org.mx",
        "org.nz",
        "org.uk",
        "sch.uk",
    }
)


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
    allow_cross_domain_redirects: bool


class _CourseCandidates(TypedDict):
    httpx: Course | None
    jsonld: Course | None
    ssr_json: Course | None
    evidence: str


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


def _promote_seed_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ProbeError("Probe seed must be a valid HTTP(S) URL") from exc
    if parsed.username is not None or parsed.password is not None:
        raise ProbeError("Probe URLs must not contain credentials")
    if parsed.scheme.casefold() not in {"http", "https"} or port not in {
        None,
        80,
        443,
    }:
        raise ProbeError("Probe seeds must use HTTP or HTTPS on a standard port")
    if parsed.scheme.casefold() == "https" and port == 80:
        raise ProbeError("HTTPS probe seeds must use port 443")
    if parsed.scheme.casefold() == "http" and port == 80:
        hostname = (parsed.hostname or "").casefold()
        serialized_host = f"[{hostname}]" if ":" in hostname else hostname
        url = urlunsplit(("https", serialized_host, parsed.path, parsed.query, ""))
    return sanitize_url(url)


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
    if _registrable_domain(host) is None:
        raise ProbeError(f"Host {host!r} is not a registrable public-site domain")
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


def _registrable_domain(host: str) -> str | None:
    normalized = host.casefold().rstrip(".")
    try:
        address = ipaddress.ip_address(normalized.split("%", 1)[0])
    except ValueError:
        address = None
    if address is not None:
        return normalized if address.is_global else None
    if normalized.startswith("www."):
        normalized = normalized[4:]
    labels = normalized.split(".")
    if len(labels) < 2:
        return None
    suffix = ".".join(labels[-2:])
    suffix_length = 2 if suffix in _MULTI_LABEL_PUBLIC_SUFFIXES else 1
    if len(labels) <= suffix_length:
        return None
    return ".".join(labels[-(suffix_length + 1) :])


def _same_site(seed_host: str, candidate_host: str) -> bool:
    seed_domain = _registrable_domain(seed_host)
    candidate_domain = _registrable_domain(candidate_host)
    return seed_domain is not None and seed_domain == candidate_domain


def _host_is_allowed(host: str, allowed_hosts: set[str]) -> bool:
    return any(host == allowed or host.endswith(f".{allowed}") for allowed in allowed_hosts)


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
    allow_cross_domain_redirects: bool,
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
        if (
            not _same_site(seed_host, host)
            and not _host_is_allowed(host, allowed_hosts)
            and not allow_cross_domain_redirects
        ):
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
) -> tuple[bool, list[str], list[str]]:
    text = body[:256_000].decode("utf-8", errors="ignore").casefold()
    server = headers.get("server", "").casefold()
    header_text = " ".join(
        f"{key} {value}" for key, value in headers.items()
    ).casefold()
    cdn_signals: list[str] = []
    if "cloudflare" in server or any(key.startswith("cf-") for key in headers):
        cdn_signals.append("cloudflare")
    if "cloudfront" in header_text or "x-amz-cf-id" in headers:
        cdn_signals.append("cloudfront")
    if "fastly" in header_text or "x-served-by" in headers:
        cdn_signals.append("fastly")
    if "akamai" in server or "akamai" in header_text:
        cdn_signals.append("akamai")

    challenge_signals = [
        vendor
        for vendor, markers in _CHALLENGE_MARKERS.items()
        if any(marker in text or marker in header_text for marker in markers)
    ]
    challenged = headers.get("cf-mitigated", "").casefold() == "challenge"
    if challenged and "cloudflare" not in challenge_signals:
        challenge_signals.append("cloudflare")
    status_signals = [f"http_{status}"] if status in {403, 429, 503} else []
    explicit_challenge = any(
        marker in text
        for marker in (
            "checking your browser",
            "just a moment",
            "attention required!",
        )
    )
    waf_detected = bool(
        challenged
        or explicit_challenge
        or (status in {403, 429, 503} and (challenge_signals or cdn_signals))
    )
    signals = list(
        dict.fromkeys(
            [*(challenge_signals if waf_detected else []), *status_signals]
        )
    )
    return waf_detected, signals, list(dict.fromkeys(cdn_signals))


def _decode_sitemap_payload(payload: bytes) -> bytes:
    if not payload.startswith(b"\x1f\x8b"):
        return payload
    with gzip.GzipFile(fileobj=io.BytesIO(payload)) as compressed:
        expanded = compressed.read(4 * 1024 * 1024 + 1)
    if len(expanded) > 4 * 1024 * 1024:
        raise ProbeError("Decompressed sitemap exceeds the configured byte limit")
    return expanded


_SOCIAL_AND_NON_CATALOG_HOSTS = frozenset(
    {
        "apple.com",
        "facebook.com",
        "github.com",
        "instagram.com",
        "linkedin.com",
        "medium.com",
        "play.google.com",
        "spotify.com",
        "t.me",
        "tiktok.com",
        "twitter.com",
        "vimeo.com",
        "whatsapp.com",
        "x.com",
        "youtube.com",
        "youtu.be",
    }
)
_MAX_RAW_SITEMAP_LOCS = 3500
_MAX_ADDED_SITEMAP_CANDIDATES = 180


def _is_ignored_external_host(host: str) -> bool:
    norm = host.casefold().rstrip(".")
    return any(
        norm == dom or norm.endswith(f".{dom}")
        for dom in _SOCIAL_AND_NON_CATALOG_HOSTS
    )


def _is_catalog_hub(url: str) -> bool:
    parsed = urlsplit(url)
    path = parsed.path.casefold().rstrip("/")
    query_keys = {
        key.casefold()
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    }
    hub_queries = {
        "category",
        "category_ids",
        "categoryid",
        "catid",
        "collection_id",
    }
    return bool(
        query_keys.intersection(hub_queries)
        or path.endswith(
            (
                "/browse",
                "/catalog",
                "/catalog/list",
                "/catalogo",
                "/catalogue",
                "/categoria",
                "/categorias",
                "/collections",
                "/course/index.php",
                "/courses",
                "/courses/index.php",
                "/pathway/index.php",
                "/pathways/index.php",
                "/courses/list",
                "/cursos",
                "/learn",
                "/learning",
                "/learning-journeys",
                "/learning-paths",
                "/paths",
                "/pathways",
                "/programs",
            )
        )
        or (path.startswith("/browse/") and path.count("/") == 2)
        or "/category/" in f"{path}/"
        or "/categoria/" in f"{path}/"
        or "/categorias/" in f"{path}/"
        or "/collections/" in f"{path}/"
        or "/product-category/" in f"{path}/"
    )


def _prioritize_sitemap_urls(urls: list[str]) -> list[str]:
    positive = (
        "course",
        "curso",
        "learn",
        "journey",
        "catalog",
        "path",
        "training",
        "program",
        "product",
        "collection",
    )
    negative = (
        "author",
        "aviso-legal",
        "blog",
        "cookie",
        "event",
        "faq",
        "forum",
        "institution_detail",
        "live-session",
        "mapa-web",
        "news",
        "page-sitemap",
        "podcast",
        "politica-",
        "post-sitemap",
        "/post-",
        "post-tag",
        "privacy",
        "support",
        "tag",
        "terms",
        "user",
        "video",
    )
    taxonomy_penalty = (
        "taxonom",
        "categoria-",
        "category",
        "course_mode",
        "course-mode",
        "course-type",
        "_mode-",
    )
    eligible = [
        url
        for url in urls
        if not any(token in url.casefold() for token in negative)
    ]
    preferred = [
        url
        for url in eligible
        if any(token in url.casefold() for token in positive)
    ]
    pool = preferred if preferred else eligible
    top_tokens = ("course", "curso", "learn", "journey", "path")
    return sorted(
        pool,
        key=lambda u: (
            1 if any(tp in u.casefold() for tp in taxonomy_penalty) else 0,
            0 if any(tok in u.casefold() for tok in top_tokens) else 1,
        ),
    )


def _prioritize_sitemap_loc_entries(locs: list[str]) -> list[str]:
    filtered = _prioritize_sitemap_urls(locs)
    strong_markers = (
        "/course/",
        "/courses/",
        "/curso/",
        "/cursos/",
        "/learn/",
        "/learning-journeys/",
        "/learning-paths/",
        "/paths/",
        "/pathways/",
        "/training/",
        "/mooc/",
        "/ocw/",
        "course-v1:",
        "/course/view.php",
    )

    def _loc_rank(u: str) -> tuple[int, int]:
        low = u.casefold()
        path = urlsplit(u).path.strip("/")
        depth = len([p for p in path.split("/") if p])
        has_strong = any(m in low for m in strong_markers)
        is_hub = _is_catalog_hub(u)
        tier = 0 if (has_strong and not is_hub) else 1 if not is_hub else 2
        return (tier, depth)

    return sorted(filtered, key=_loc_rank)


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
    allowed_hosts: set[str],
    allow_nested_sitemap_bonus: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    candidate_by_url: dict[str, dict[str, Any]] = {}
    validated_sibling_hosts: set[str] = set()
    hub_urls: list[str] = []
    discovered_hub_order: list[str] = []
    discovered_hub_urls: set[str] = set()
    visited_hub_urls: set[str] = set()

    seed_top_seg = next(
        (s.casefold() for s in urlsplit(seed_url).path.strip("/").split("/") if s),
        "",
    )
    unscoped_roots = {
        "",
        "browse",
        "catalog",
        "catalogo",
        "catalogue",
        "course",
        "courses",
        "curso",
        "cursos",
        "de",
        "en",
        "es",
        "fr",
        "home",
        "index.html",
        "index.php",
        "it",
        "pt",
    }

    def _in_seed_subpath(target_url: str) -> bool:
        if seed_top_seg in unscoped_roots:
            return True
        t_first = next(
            (s.casefold() for s in urlsplit(target_url).path.strip("/").split("/") if s),
            "",
        )
        return t_first == seed_top_seg

    def _remember_hub(h_url: str) -> None:
        if h_url not in discovered_hub_urls:
            discovered_hub_urls.add(h_url)
            discovered_hub_order.append(h_url)
    external_hosts: Counter[str] = Counter()

    def add(
        url: str,
        source: str,
        card_hint: CatalogCardHint | None = None,
        itemlist_candidate: dict[str, Any] | None = None,
    ) -> None:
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
            and (_same_site(seed_host, host) or _host_is_allowed(host, allowed_hosts))
            and parsed.scheme == "https"
            and parsed.path not in {"", "/"}
            and not Parser._has_explicit_non_course_segment(candidate)
        ):
            if host != seed_host and _same_site(seed_host, host) and host not in allowed_hosts:
                try:
                    _validate_public_url(candidate, resolver)
                except ProbeError:
                    return
                allowed_hosts.add(host)
                validated_sibling_hosts.add(host)
            if candidate in seen:
                existing = candidate_by_url[candidate]
                source_priority = {"html": 1, "card": 2, "sitemap": 3, "itemlist": 4}
                if source_priority.get(source, 0) > source_priority.get(
                    str(existing.get("source", "")), 0
                ):
                    existing["source"] = source
                if card_hint is not None and "card_hint" not in existing:
                    existing["card_hint"] = card_hint
                if itemlist_candidate is not None:
                    existing["itemlist_candidate"] = itemlist_candidate
                return
            seen.add(candidate)
            item: dict[str, Any] = {"url": candidate, "source": source}
            if card_hint is not None:
                item["card_hint"] = card_hint
            if itemlist_candidate is not None:
                item["itemlist_candidate"] = itemlist_candidate
            candidates.append(item)
            candidate_by_url[candidate] = item

    item_entries = extract_itemlist_entries(seed_html, seed_url)
    for itemlist_candidate, detail_url in item_entries:
        if detail_url:
            add(
                detail_url,
                "itemlist",
                itemlist_candidate=itemlist_candidate,
            )
    seed_soup = Parser.parse_html(seed_html)
    seed_card_hints = {
        hint["url"]: hint
        for hint in Parser.extract_catalog_cards(
            seed_soup,
            seed_url,
            allowed_hosts=allowed_hosts,
            same_site=_same_site,
        )
    }
    for link in Parser.extract_catalog_links(
        seed_soup,
        seed_url,
        allowed_hosts=allowed_hosts,
        same_site=_same_site,
    ):
        if _is_catalog_hub(link) and link != sanitize_url(seed_url):
            hub_urls.append(link)
            _remember_hub(link)
        else:
            card_hint = seed_card_hints.get(link)
            add(link, "card" if card_hint is not None else "html", card_hint)
    base_host = urlsplit(seed_url).hostname or seed_host
    for anchor in seed_soup.find_all("a", href=True):
        link = urljoin(seed_url, str(anchor["href"]))
        host = (urlsplit(link).hostname or "").casefold()
        if (
            host
            and not _is_ignored_external_host(host)
            and not _same_site(base_host, host)
            and not _host_is_allowed(host, allowed_hosts)
        ):
            ext_segs = {
                seg.casefold()
                for seg in urlsplit(link).path.strip("/").split("/")
                if seg
            }
            ext_markers = {
                "course",
                "courses",
                "curso",
                "cursos",
                "learn",
                "learning",
                "path",
                "paths",
                "training",
            }
            if ext_segs.intersection(ext_markers):
                external_hosts[host] += 1

    parsed_seed = urlsplit(seed_url)
    origin = f"https://{parsed_seed.netloc}"
    sitemap_urls: list[str] = []
    validated_sitemaps: list[str] = []
    feed_urls: list[str] = []

    def visit_hubs() -> None:
        pending_hubs = [
            hub_url
            for hub_url in discovered_hub_order
            if hub_url not in visited_hub_urls
        ]
        hub_budget = min(
            max(0, 3 - len(visited_hub_urls)),
            max(0, max_requests - request_count[0]),
        )
        while pending_hubs and len(visited_hub_urls) < 3 and hub_budget > 0:
            hub_url = pending_hubs.pop(0)
            if hub_url in visited_hub_urls:
                continue
            visited_hub_urls.add(hub_url)
            hub_budget -= 1
            if request_count[0] >= max_requests or time.monotonic() >= deadline:
                break
            try:
                hub_status, _, hub_body, hub_final = fetch(hub_url)
                if not 200 <= hub_status < 300:
                    continue
                hub_html = hub_body.decode("utf-8", errors="replace")
                for hub_cand, hub_det_url in extract_itemlist_entries(
                    hub_html, hub_final
                ):
                    if hub_det_url:
                        add(
                            hub_det_url,
                            "itemlist",
                            itemlist_candidate=hub_cand,
                        )
                hub_soup = Parser.parse_html(hub_html)
                hub_card_hints = {
                    hint["url"]: hint
                    for hint in Parser.extract_catalog_cards(
                        hub_soup,
                        hub_final,
                        allowed_hosts=allowed_hosts,
                        same_site=_same_site,
                    )
                }
                for detail_url in Parser.extract_catalog_links(
                    hub_soup,
                    hub_final,
                    allowed_hosts=allowed_hosts,
                    same_site=_same_site,
                ):
                    if _is_catalog_hub(detail_url):
                        _remember_hub(detail_url)
                        if (
                            detail_url != hub_url
                            and detail_url not in visited_hub_urls
                            and detail_url not in pending_hubs
                        ):
                            pending_hubs.append(detail_url)
                        continue
                    card_hint = hub_card_hints.get(detail_url)
                    add(
                        detail_url,
                        "card" if card_hint is not None else "html",
                        card_hint,
                    )
            except (ProbeError, OSError):
                continue

    root_seed = parsed_seed.path in {"", "/"}
    if hub_urls and (root_seed or _is_catalog_hub(seed_url)):
        visit_hubs()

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
            raw_locs: list[str] = []
            for element in root.iter():
                local_name = element.tag.rsplit("}", 1)[-1].casefold()
                value = (element.text or "").strip()
                if local_name == "loc" and value:
                    if value.casefold().split("?", 1)[0].endswith((".xml", ".xml.gz")):
                        nested_url = urljoin(final_url, value)
                        sitemap_urls.append(nested_url)
                        nested_sitemaps.append(nested_url)
                    elif len(raw_locs) < _MAX_RAW_SITEMAP_LOCS:
                        raw_locs.append(value)
            prioritized_top = _prioritize_sitemap_loc_entries(raw_locs)
            for loc_u in prioritized_top[:_MAX_ADDED_SITEMAP_CANDIDATES]:
                if Parser._has_explicit_non_course_segment(loc_u):
                    continue
                if _is_catalog_hub(loc_u):
                    if _in_seed_subpath(loc_u):
                        _remember_hub(sanitize_url(loc_u))
                else:
                    add(loc_u, "sitemap")
            if root_name == "sitemapindex":
                pending_nested = list(_prioritize_sitemap_urls(nested_sitemaps)[:2])
                visited_nested: set[str] = set()
                expanded_second_level = False
                while pending_nested and len(visited_nested) < 3:
                    nested = pending_nested.pop(0)
                    if nested in visited_nested:
                        continue
                    visited_nested.add(nested)
                    nested_ceiling = max_requests + (
                        1 if expanded_second_level and allow_nested_sitemap_bonus else 0
                    )
                    if request_count[0] >= nested_ceiling or time.monotonic() >= deadline:
                        break
                    try:
                        nested_status, _, nested_payload, nested_final = fetch(nested)
                        if not 200 <= nested_status < 300:
                            continue
                        nested_payload = _decode_sitemap_payload(nested_payload)
                        nested_root = ET.fromstring(nested_payload)
                        nested_tag = nested_root.tag.rsplit("}", 1)[-1].casefold()
                        if nested_tag == "sitemapindex":
                            sub_maps = [
                                urljoin(nested_final, item.text.strip())
                                for item in nested_root.iter()
                                if item.tag.rsplit("}", 1)[-1].casefold() == "loc"
                                and item.text
                                and item.text.strip()
                                .casefold()
                                .split("?", 1)[0]
                                .endswith((".xml", ".xml.gz"))
                            ]
                            prioritized_children = [
                                sm
                                for sm in _prioritize_sitemap_urls(sub_maps)[:2]
                                if sm not in visited_nested and sm not in pending_nested
                            ]
                            if prioritized_children:
                                expanded_second_level = True
                                pending_nested = [*prioritized_children, *pending_nested]
                            continue
                        if nested_tag != "urlset":
                            continue
                        validated_sitemaps.append(nested)
                        nested_locs: list[str] = []
                        for item in nested_root.iter():
                            if (
                                item.tag.rsplit("}", 1)[-1].casefold() == "loc"
                                and item.text
                            ):
                                location = item.text.strip()
                                if (
                                    location.casefold()
                                    .split("?", 1)[0]
                                    .endswith((".xml", ".xml.gz"))
                                ):
                                    continue
                                if len(nested_locs) < _MAX_RAW_SITEMAP_LOCS:
                                    nested_locs.append(location)
                        prioritized_sub = _prioritize_sitemap_loc_entries(nested_locs)
                        for loc_u in prioritized_sub[:_MAX_ADDED_SITEMAP_CANDIDATES]:
                            if Parser._has_explicit_non_course_segment(loc_u):
                                continue
                            if _is_catalog_hub(loc_u):
                                if _in_seed_subpath(loc_u):
                                    _remember_hub(sanitize_url(loc_u))
                            else:
                                add(loc_u, "sitemap")
                    except (ProbeError, ET.ParseError):
                        continue
        except (ProbeError, ET.ParseError, OSError, EOFError):
            continue

    if not root_seed or not hub_urls:
        visit_hubs()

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

    strong_route_segments = {
        "activity",
        "asignatura",
        "asignaturas",
        "course",
        "courses",
        "curso",
        "cursos",
        "learn",
        "learning-journeys",
        "learning-paths",
        "mooc",
        "ocw",
        "path",
        "paths",
        "pathway",
        "pathways",
        "training",
    }

    def _has_strong_course_route(c_url: str) -> bool:
        c_segs = {
            seg.casefold()
            for seg in urlsplit(c_url).path.strip("/").split("/")
            if seg
        }
        low_u = c_url.casefold()
        return bool(
            _is_course_detail_path(c_url)
            or c_segs.intersection(strong_route_segments)
            or "course-v1:" in low_u
            or "courseid=" in low_u
        )

    def _candidate_sampling_priority(
        candidate: dict[str, Any],
    ) -> tuple[int, int]:
        c_url = candidate["url"]
        if _is_catalog_hub(c_url):
            return (4, 1)
        scope_rank = 0 if _in_seed_subpath(c_url) else 1
        strong = _has_strong_course_route(c_url)
        if candidate["source"] == "itemlist" or (
            candidate["source"] == "card" and strong
        ):
            return (0, scope_rank)
        if strong:
            return (1, scope_rank)
        if candidate["source"] == "card":
            return (2, scope_rank)
        return (3, scope_rank)

    candidates.sort(key=_candidate_sampling_priority)

    seen_cohort_stems: set[tuple[tuple[int, int], str]] = set()
    seen_series_prefixes: Counter[tuple[tuple[int, int], str]] = Counter()
    generic_prefixes = {
        "course",
        "courses",
        "curso",
        "cursos",
        "learn",
        "learning",
        "lesson",
        "module",
        "modulo",
        "part",
        "path",
        "program",
        "unit",
    }
    non_slug_leaves = {
        "about",
        "detail",
        "details",
        "general_info",
        "info",
        "informacion_general",
        "index",
        "introduction",
        "overview",
        "syllabus",
        "view",
    }
    tiered_candidates: list[tuple[int, int, int, int, dict[str, Any]]] = []
    for idx_cand, cand in enumerate(candidates):
        prio = _candidate_sampling_priority(cand)
        parsed_cand = urlsplit(cand["url"])
        c_segs_list = [
            s.casefold()
            for s in parsed_cand.path.strip("/").split("/")
            if s
        ]
        leaf = c_segs_list[-1] if c_segs_list else ""
        cohort_stem = ""
        series_prefix = ""
        if (
            not parsed_cand.query
            and leaf
            and "." not in leaf
            and not leaf.startswith("course-v1:")
            and leaf not in non_slug_leaves
        ):
            parent_prefix = "/".join(c_segs_list[:-1])
            m_cohort = re.fullmatch(
                r"([a-z][a-z0-9_-]*?[a-z])[0-9]{1,2}", leaf
            )
            if m_cohort is not None and len(m_cohort.group(1)) >= 6:
                cohort_stem = f"{parent_prefix}/{m_cohort.group(1)}"
            else:
                cohort_stem = f"{parent_prefix}/{leaf}"
            if "-" in leaf:
                first_tok = leaf.split("-", 1)[0]
                if (
                    len(first_tok) >= 5
                    and first_tok not in generic_prefixes
                    and any(ch.isdigit() for ch in first_tok)
                ):
                    series_prefix = f"{parent_prefix}:{first_tok}"
        is_dup_cohort = bool(
            cohort_stem and (prio, cohort_stem) in seen_cohort_stems
        )
        is_excess_series = bool(
            series_prefix and seen_series_prefixes[(prio, series_prefix)] >= 1
        )
        defer_rank = 1 if (is_dup_cohort or is_excess_series) else 0
        if defer_rank == 0:
            if cohort_stem:
                seen_cohort_stems.add((prio, cohort_stem))
            if series_prefix:
                seen_series_prefixes[(prio, series_prefix)] += 1
        tiered_candidates.append(
            (prio[0], prio[1], defer_rank, idx_cand, cand)
        )
    tiered_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    candidates = [item[4] for item in tiered_candidates]

    return candidates, {
        "sitemap_urls": list(dict.fromkeys(validated_sitemaps)),
        "feed_urls": feed_urls,
        "external_catalog_hosts": sorted(external_hosts),
        "validated_sibling_hosts": sorted(validated_sibling_hosts),
        "visited_hub_urls": sorted(visited_hub_urls),
        "pending_hub_urls": sorted(discovered_hub_urls - visited_hub_urls),
    }


def _catalog_card_hint(value: Any) -> CatalogCardHint | None:
    if not isinstance(value, dict):
        return None
    string_fields = ("url", "title", "summary")
    if not all(isinstance(value.get(field), str) for field in string_fields):
        return None
    optional_fields = ("duration_hint", "level_hint", "category_hint")
    if any(value.get(field) is not None and not isinstance(value.get(field), str) for field in optional_fields):
        return None
    if not isinstance(value.get("cluster_verified"), bool) or not isinstance(
        value.get("summary_unique"), bool
    ):
        return None
    return {
        "url": value["url"],
        "title": value["title"],
        "summary": value["summary"],
        "duration_hint": value.get("duration_hint"),
        "level_hint": value.get("level_hint"),
        "category_hint": value.get("category_hint"),
        "cluster_verified": value["cluster_verified"],
        "summary_unique": value["summary_unique"],
    }


def _course_candidates(
    html: str,
    url: str,
    provider_name: str,
    url_include: list[str],
    default_language: str | None,
    card_hint: CatalogCardHint | None = None,
) -> _CourseCandidates:
    defaults = {"provider": provider_name}
    if default_language:
        defaults["in_language"] = default_language

    def make_course(candidate: dict[str, Any]) -> Course | None:
        if Parser._has_explicit_non_course_segment(url):
            return None
        enriched = enrich_course_candidate_from_html(candidate, html, url)
        if CoursehoodGate._is_catalog_page(html, url, enriched):
            return None
        enriched = CoursehoodGate._apply_card_hint(enriched, card_hint)
        return CoursehoodGate.make_course(enriched, url, defaults)

    structured = next(
        (
            course
            for candidate in extract_course_candidates(html, url)
            if (course := make_course(candidate)) is not None
        ),
        None,
    )
    ssr = next(
        (
            course
            for candidate in extract_ssr_json_candidates(html, url)
            if (course := make_course(candidate)) is not None
        ),
        None,
    )
    generic = CoursehoodGate.parse_page(
        html,
        url,
        defaults,
        {"url_include": url_include},
        allow_dom_fallback=True,
        card_hint=card_hint,
    )
    return {
        "httpx": generic[0] if generic is not None else structured or ssr,
        "jsonld": structured,
        "ssr_json": ssr,
        "evidence": (
            generic[1]
            if generic is not None
            else "jsonld"
            if structured is not None
            else "ssr_json"
            if ssr is not None
            else "none"
        ),
    }


def _score_courses(
    courses: Sequence[Course | None],
    provider: ProviderDefinition,
) -> tuple[int, list[Course]]:
    valid_courses: list[Course] = []
    seen_urls: set[str] = set()
    for course in courses:
        if course is None or BatchQualityGate._invalid_reason(course, provider) is not None:
            continue
        if course.canonical_url in seen_urls:
            continue
        seen_urls.add(course.canonical_url)
        valid_courses.append(course)

    fingerprints = Counter(
        hashlib.sha256((course.description or "").casefold().encode("utf-8")).hexdigest()
        for course in valid_courses
        if course.description
    )
    total = 0
    for course in valid_courses:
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
        if (
            BatchQualityGate._invalid_reason(course, provider) is None
            and course.name
            and course.canonical_url
            and course.in_language
            and course.description
            and len(course.description) >= 50
        ):
            points = max(points, 65)
        total += points
    score = round(total / len(valid_courses)) if valid_courses else 0
    return min(100, score), valid_courses


def _suggested_include(urls: list[str]) -> list[str]:
    parsed_urls = [
        parsed
        for url in urls
        if (
            (parsed := urlsplit(url)).path not in {"", "/"}
            and not _is_institutional_about_path(parsed.path)
        )
    ]
    if not parsed_urls:
        return []
    moodle_routes = [
        parsed
        for parsed in parsed_urls
        if (
            parsed.path.casefold().endswith(
                ("/course/view.php", "/course/info.php", "/enrol/index.php")
            )
            and any(
                key.casefold() == "id" and value
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            )
        )
    ]
    if len(moodle_routes) == len(parsed_urls):
        return [
            pattern
            for route in (
                "course/view",
                "course/info",
                "enrol/index",
            )
            for pattern in (
                rf"/{route}\.php\?id=",
                rf"/{route}\.php\?[^#]{{0,128}}&id=",
            )
        ]
    paths = [parsed.path for parsed in parsed_urls]
    segments = [path.strip("/").split("/") for path in paths]
    common: list[str] = []
    for group in zip(*segments, strict=False):
        if len(set(group)) != 1:
            break
        common.append(group[0])

    route_markers = {
        "activity",
        "activities",
        "asignatura",
        "asignaturas",
        "catalog",
        "catalogue",
        "catalogo",
        "course",
        "courses",
        "curso",
        "cursos",
        "journey",
        "journeys",
        "learn",
        "learning",
        "learning-journeys",
        "learning-paths",
        "mooc",
        "moocs",
        "ocw",
        "path",
        "paths",
        "pathway",
        "pathways",
        "program",
        "programs",
        "programa",
        "programas",
        "training",
    }
    course_v1_prefixes = []
    for path in paths:
        match = re.search(r"course-v1:", path, re.IGNORECASE)
        if match is None:
            break
        course_v1_prefixes.append(path[: match.start()] + "course-v1:")
    if course_v1_prefixes and len(course_v1_prefixes) == len(paths):
        prefix = course_v1_prefixes[0]
        if all(value.casefold() == prefix.casefold() for value in course_v1_prefixes):
            return [re.escape(prefix)]

    def clustered_route_patterns() -> list[str]:
        routes: dict[str, set[str]] = {}
        course_routes = {
            "activity",
            "asignatura",
            "asignaturas",
            "course",
            "courses",
            "curso",
            "cursos",
            "learn",
            "learning-journeys",
            "learning-paths",
            "mooc",
            "moocs",
            "ocw",
            "path",
            "paths",
            "pathway",
            "pathways",
            "program",
            "programs",
        }
        for parsed in parsed_urls:
            raw_parts = [
                part
                for part in parsed.path.strip("/").split("/")
                if part
            ]
            parts = [part.casefold() for part in raw_parts]
            prefixes: set[str] = set()
            for index, part in enumerate(parts[:-1]):
                tail = parts[index + 1 :]
                if part in course_routes:
                    if tail[0].startswith("course-v1:"):
                        match = re.search(
                            r"course-v1:",
                            parsed.path,
                            re.IGNORECASE,
                        )
                        if match is not None:
                            prefixes.add(
                                parsed.path[: match.start()] + "course-v1:"
                            )
                    elif part in {"curso", "cursos"} and tail[0] == "view" and len(tail) > 1:
                        prefixes.add(
                            "/" + "/".join(raw_parts[: index + 2]) + "/"
                        )
                    elif tail[0] not in {
                        "about",
                        "about-us",
                        "index.php",
                        "view.php",
                    }:
                        prefixes.add("/" + "/".join(raw_parts[: index + 1]) + "/")
                elif (
                    part == "training"
                    and tail[0] in {"module", "modules", "path", "paths"}
                    and len(tail) > 1
                ):
                    prefixes.add("/" + "/".join(raw_parts[: index + 2]) + "/")
            for prefix in prefixes:
                routes.setdefault(prefix, set()).add(parsed.geturl())
        ranked = sorted(
            (
                (len(members), prefix)
                for prefix, members in routes.items()
                if len(members) >= 2
            ),
            key=lambda item: (-item[0], item[1]),
        )
        return [re.escape(prefix) for _, prefix in ranked[:8]]

    clustered_patterns = clustered_route_patterns()
    if clustered_patterns and all(
        any(re.search(pattern, parsed.path, re.IGNORECASE) for pattern in clustered_patterns)
        for parsed in parsed_urls
    ):
        return clustered_patterns

    identity_keys = (
        "id",
        "courseid",
        "course_id",
        "cid",
        "categoryid",
        "path_id",
        "collection_id",
    )
    identity_query_keys = [
        {
            key.casefold()
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if key.casefold() in identity_keys and value.strip()
        }
        for parsed in parsed_urls
    ]
    shared_query_keys = (
        set.intersection(*identity_query_keys) if identity_query_keys else set()
    )
    marker_indexes = [
        index
        for index, segment in enumerate(common)
        if segment.casefold() in route_markers
        or re.match(
            r"^(?:course|curso)[_-]?details?(?:\.php)?$",
            segment,
            re.IGNORECASE,
        )
        is not None
    ]
    if not marker_indexes and not (common and shared_query_keys):
        if all(len(parts) == 1 for parts in segments):
            return list(
                dict.fromkeys(
                    (
                        f"^https://{re.escape(parsed.netloc)}"
                        f"{re.escape(parsed.path.rstrip('/'))}$"
                    )
                    for parsed in parsed_urls
                )
            )
        if len(segments) >= 2 and all(
            len(parts) == 2
            and re.fullmatch(r"[a-z0-9_-]{2,64}", parts[0], re.IGNORECASE)
            is not None
            and re.fullmatch(
                r"[a-z]{2,8}-[0-9]{2,4}[a-z]?", parts[1], re.IGNORECASE
            )
            is not None
            for parts in segments
        ):
            return [r"/[a-zA-Z0-9_-]{2,64}/[a-zA-Z]{2,8}-[0-9]{2,4}$"]
        return clustered_patterns
    is_path_prefix = bool(common) and len(common) < min(map(len, segments))
    prefix = "/" + "/".join(common) + ("/" if is_path_prefix else "")
    if shared_query_keys:
        key = next(name for name in identity_keys if name in shared_query_keys)
        key_is_first = all(
            (pairs := parse_qsl(parsed.query, keep_blank_values=True))
            and pairs[0][0].casefold() == key
            for parsed in parsed_urls
        )
        if key_is_first:
            return [f"{re.escape(prefix)}\\?{re.escape(key)}="]
        return [
            f"{re.escape(prefix)}\\?{re.escape(key)}=",
            f"{re.escape(prefix)}\\?[^#]{{0,128}}&{re.escape(key)}=",
        ]
    return [re.escape(prefix)] if prefix != "/" else []


def _browser_resource_hosts(html: str, base_url: str, *, limit: int = 20) -> list[str]:
    hosts: set[str] = set()
    soup = Parser.parse_html(html)
    resource_urls = [
        str(script["src"])
        for script in soup.find_all("script", src=True)
    ]
    for link in soup.find_all("link", href=True):
        rel = link.attrs.get("rel")
        rel_values = rel if isinstance(rel, list) else [rel]
        if (
            "preload" in rel_values
            and str(link.attrs.get("as", "")).casefold() == "script"
        ):
            resource_urls.append(str(link["href"]))
    for script in soup.find_all("script"):
        script_text = script.string or script.get_text()
        resource_urls.extend(
            re.findall(r"https://[A-Za-z0-9.-]+(?::443)?(?:/[^'\"\\s]*)?", script_text)
        )

    seed_host = (urlsplit(base_url).hostname or "").casefold()
    for raw_url in resource_urls:
        parsed = urlsplit(urljoin(base_url, raw_url))
        host = (parsed.hostname or "").casefold()
        if (
            parsed.scheme.casefold() == "https"
            and host
            and host != seed_host
        ):
            hosts.add(host)
            if len(hosts) >= limit:
                break
    return sorted(hosts)


def _provider_slug(host: str, supplied_id: str | None) -> str:
    slug = supplied_id or re.sub(r"[^a-z0-9]+", "_", host).strip("_")
    if not slug or not slug[0].isalpha():
        slug = f"probe_{slug}"
    return slug


def _existing_provider_match(hosts: set[str]) -> dict[str, Any] | None:
    for provider_id, definition in load_provider_manifest().items():
        if any(
            host == allowed or host.endswith(f".{allowed}")
            for host in hosts
            for allowed in definition.allowed_hosts
        ):
            return {
                "id": provider_id,
                "name": definition.name,
                "drivers": [strategy.driver for strategy in definition.strategies],
            }
    return None


def _is_unrendered_spa_capture(html: str, url: str) -> bool:
    if "<script" not in html[:256_000].casefold():
        return False
    if extract_course_candidates(html, url):
        return False
    soup = Parser.parse_html(html)
    has_js_script = any(
        "ld+json" not in str(sc.attrs.get("type", "")).casefold()
        for sc in soup.find_all("script")
    )
    if not has_js_script or _course_title_from_page(soup, url) is not None:
        return False
    body = soup.body or soup
    content_paragraphs = [
        el.get_text(" ", strip=True)
        for el in body.find_all("p")
        if el.find_parent(["header", "nav", "footer", "aside"]) is None
    ]
    visible_text = " ".join(content_paragraphs).strip()
    return len(visible_text) < 80


def _diagnostic_reason(
    *,
    existing_provider_match: dict[str, Any] | None,
    page_url: str,
    status: int | None,
    waf_detected: bool,
    candidates: list[dict[str, str]],
    external_hosts: list[str],
    sample_count: int,
    compatible: bool,
    html: str,
    error: str | None = None,
    captures: Sequence[tuple[str, str]] = (),
) -> str:
    if waf_detected:
        return "waf_or_bot_challenge"
    if existing_provider_match is not None:
        return "already_covered_by_provider"
    if status == 404:
        return "http_not_found"
    lowered = html[:256_000].casefold()
    if (
        re.search(r"<input\b[^>]*\btype\s*=\s*['\"]?password", lowered) is not None
        or any(
            segment in urlsplit(page_url).path.casefold()
            for segment in ("login", "signin", "auth")
        )
    ):
        return "auth_wall_detected"
    if error and status is None:
        return "network_or_tls_error"
    if external_hosts and not sample_count and len(candidates) < 2:
        return "external_catalog_links"
    if compatible and sample_count:
        return "ok"
    if not candidates:
        if "<script" in lowered and ("application/json" in lowered or "__next" in lowered):
            return "spa_api_only"
        return "no_course_links_found"
    if not sample_count and not compatible and captures:
        detail_pairs: list[tuple[str, str]] = []
        for first, second in captures:
            c_url, c_html = (
                (first, second)
                if first.startswith(("http://", "https://"))
                else (second, first)
            )
            if c_url.rstrip("/") != page_url.rstrip("/"):
                detail_pairs.append((c_url, c_html))
        if len(detail_pairs) >= 2 and all(
            _is_unrendered_spa_capture(c_html, c_url)
            for c_url, c_html in detail_pairs
        ):
            return "spa_api_only"
    return "insufficient_course_metadata"


def _is_empty_spa_shell(html: str) -> bool:
    lowered = html[:256_000].casefold()
    has_spa_marker = any(
        marker in lowered
        for marker in (
            "application/json",
            "__next",
            "__nuxt",
            "data-reactroot",
            "ng-version=",
        )
    )
    return has_spa_marker and "<script" in lowered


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
    deadline = time.monotonic() + min(deadline_seconds, _DEFAULT_LIMITS["deadline"])
    clean_seed = _promote_seed_url(seed_url)
    seed_host, seed_addresses = _validate_public_url(clean_seed, resolver)
    transport = _PinnedHTTPTransport()
    transport.set_pins(seed_host, seed_addresses)
    suggested_id = _provider_slug(seed_host, provider_id)
    request_count = [0]
    allowed_hosts = {seed_host}
    waf_signals: list[str] = []
    cdn_signals: list[str] = []
    waf_detected = False
    seed_waf_detected = False
    sample_waf_block_count = 0
    sample_nonwaf_response_count = 0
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
        "allow_cross_domain_redirects": False,
    }
    browser_reserve = (
        min(
            sample_size + 1,
            max(0, fetch_options["max_requests"] - 1),
            max(2, fetch_options["max_requests"] // 2),
        )
        if try_browser
        else 0
    )
    static_sample_reserve = (
        min(
            sample_size,
            max(0, fetch_options["max_requests"] - 1 - browser_reserve),
            3,
        )
        if try_browser
        else min(sample_size, 4)
    )
    static_request_ceiling = fetch_options["max_requests"] - browser_reserve
    discovery_request_ceiling = max(
        1,
        fetch_options["max_requests"]
        - browser_reserve
        - static_sample_reserve,
    )
    discovery: list[dict[str, Any]] = []
    captures: list[tuple[str, str]] = []
    capture_sources: dict[str, str] = {}
    discovery_sources: dict[str, list[str]] = {}
    status: int | None = None
    response_html = ""
    final_seed = clean_seed
    error_message: str | None = None
    default_language: str | None = None
    with client_factory(
        timeout=min(request_timeout, _DEFAULT_LIMITS["request_timeout"]),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        headers={"User-Agent": "CursodexBot/1.0 (+https://cursodex.com; academic research index)"},
    ) as client:
        def fetch(
            url: str,
            *,
            allow_cross_domain_redirects: bool = False,
        ) -> tuple[int, dict[str, str], bytes, str]:
            nonlocal seed_waf_detected, waf_detected
            fetch_options["allow_cross_domain_redirects"] = allow_cross_domain_redirects
            try:
                response = _fetch_bounded(
                    client,
                    url,
                    transport=transport,
                    **fetch_options,
                )
            finally:
                fetch_options["allow_cross_domain_redirects"] = False
            detected, signals, cdns = _waf_result(
                response[0],
                response[1],
                response[2],
            )
            if allow_cross_domain_redirects:
                seed_waf_detected = seed_waf_detected or detected
                waf_detected = seed_waf_detected
            waf_signals.extend(signals)
            cdn_signals.extend(cdns)
            return response

        def fetch_additional(
            url: str,
            *,
            reserved_requests: int = 0,
        ) -> tuple[int, dict[str, str], bytes, str]:
            additional_transport = _PinnedHTTPTransport()
            with client_factory(
                timeout=min(request_timeout, _DEFAULT_LIMITS["request_timeout"]),
                follow_redirects=False,
                trust_env=False,
                transport=additional_transport,
                headers={
                    "User-Agent": (
                        "CursodexBot/1.0 (+https://cursodex.com; academic research index)"
                    )
                },
            ) as additional_client:
                return _fetch_bounded(
                    additional_client,
                    url,
                    deadline=fetch_options["deadline"],
                    request_timeout=fetch_options["request_timeout"],
                    max_response_bytes=fetch_options["max_response_bytes"],
                    max_redirects=fetch_options["max_redirects"],
                    max_requests=max(
                        0,
                        fetch_options["max_requests"] - reserved_requests,
                    ),
                    request_count=fetch_options["request_count"],
                    seed_host=fetch_options["seed_host"],
                    resolver=fetch_options["resolver"],
                    allowed_hosts=fetch_options["allowed_hosts"],
                    allow_cross_domain_redirects=False,
                    transport=additional_transport,
                )

        try:
            status, _, body, final_seed = fetch(
                clean_seed,
                allow_cross_domain_redirects=True,
            )
            clean_seed = sanitize_url(final_seed)
            seed_host = _probe_url_host(clean_seed)
            suggested_id = _provider_slug(seed_host, provider_id)
            fetch_options["seed_host"] = seed_host
            existing_provider_match = _existing_provider_match(allowed_hosts)
            if status < 200 or status >= 300:
                if not (
                    try_browser
                    and status in {403, 503}
                    and not waf_detected
                ):
                    raise ProbeError(f"Seed returned HTTP {status}")
            seed_html = body.decode("utf-8", errors="replace")
            response_html = seed_html
            captures.append((final_seed, seed_html))
            capture_sources[final_seed] = "html"
            if 200 <= status < 300:
                default_language = extract_page_language(seed_html, final_seed)
        except ProbeError as exc:
            error_message = str(exc)
            existing_provider_match = _existing_provider_match(allowed_hosts)
            reason = _diagnostic_reason(
                existing_provider_match=existing_provider_match,
                page_url=final_seed,
                status=status,
                waf_detected=waf_detected,
                candidates=[],
                external_hosts=[],
                sample_count=0,
                compatible=False,
                html=response_html,
                error=error_message,
            )
            return {
                "probe_version": "1.2.1",
                "final_url": final_seed,
                "score": 0,
                "compatible": False,
                "diagnostic_reason": reason,
                "existing_provider_match": existing_provider_match,
                "discovery_candidates": [],
                "external_catalog_hosts": [],
                "strategies_evaluated": [],
                "waf": {
                    "waf_detected": waf_detected,
                    "waf_signals": list(dict.fromkeys(waf_signals)),
                    "datacenter_waf_sensitive_hint": waf_detected,
                },
                "cdn_detected": list(dict.fromkeys(cdn_signals)),
                "sample_courses": [],
                "sample_count": 0,
                "suggested_provider": None,
                "requests_used": request_count[0],
                "allowed_hosts": sorted(allowed_hosts),
                "error": error_message,
            }

        discovered, source_urls = _collect_discovery(
            clean_seed,
            seed_html,
            fetch=fetch,
            max_requests=discovery_request_ceiling,
            request_count=request_count,
            deadline=deadline,
            resolver=resolver,
            seed_host=seed_host,
            allowed_hosts=allowed_hosts,
            allow_nested_sitemap_bonus=not try_browser,
        )
        discovery = discovered
        discovery_sources = source_urls
        exploratory_patterns = ["^https://"]
        course_name = provider_name or seed_host
        course_defaults: dict[str, Any] = {"provider": course_name}
        if default_language:
            course_defaults["in_language"] = default_language
        provider_definition = ProviderDefinition.model_validate(
            {
                "id": suggested_id,
                "name": course_name,
                "base_url": clean_seed,
                "allowed_hosts": sorted(allowed_hosts),
                "default_language": default_language or "en",
                "recommended_limit": 0,
                "requires_browser": False,
                "datacenter_waf_sensitive": waf_detected,
                "strategies": [
                    {
                        "driver": "html_catalog",
                        "params": {
                            "seed_urls": [clean_seed],
                            "url_include": exploratory_patterns,
                            "allow_dom_fallback": True,
                        },
                    }
                ],
            }
        )
        sample_urls: list[str] = []
        card_hints_by_url: dict[str, CatalogCardHint] = {}
        itemlist_courses: list[Course] = []
        course_info_fallback_hosts: set[str] = set()
        static_attempted_urls: set[str] = set()
        static_success_urls: set[str] = set()
        browser_fallback_urls: set[str] = set()
        attempted_sample_count = 0
        static_attempt_count = 0
        oedx_probed_valid: list[Course] = []
        oedx_probed_score = 0
        oedx_probed_attempted = 0
        oedx_api_checked = False

        def _probe_openedx_api_inside_client() -> None:
            nonlocal oedx_probed_valid, oedx_probed_score, oedx_probed_attempted, oedx_api_checked
            if (
                oedx_api_checked
                or try_browser
                or seed_waf_detected
                or request_count[0] >= static_request_ceiling
                or time.monotonic() >= deadline
            ):
                return
            oedx_api_checked = True
            api_page_size = max(sample_size, 20)
            api_list_url = (
                f"https://{seed_host}/api/courses/v1/courses/?page_size={api_page_size}"
            )
            try:
                o_st, o_hdrs, o_body, _ = fetch(api_list_url)
                o_ct = o_hdrs.get("content-type", "").casefold()
                if o_st != 200 or "json" not in o_ct:
                    return
                o_payload = json.loads(o_body.decode("utf-8", errors="replace"))
                o_results = (
                    o_payload.get("results")
                    if isinstance(o_payload, dict)
                    else None
                )
                if not isinstance(o_results, list) or not o_results:
                    return
                oedx_courses: list[Course | None] = []
                inspected_api = 0
                for rec in o_results:
                    if len(oedx_courses) >= sample_size:
                        break
                    if (
                        not isinstance(rec, dict)
                        or rec.get("hidden") is True
                        or rec.get("invitation_only") is True
                    ):
                        continue
                    cid = str(
                        rec.get("course_id") or rec.get("id") or ""
                    ).strip()
                    cname = str(rec.get("name") or "").strip()
                    if not cid or not cname:
                        continue
                    desc_txt = str(rec.get("short_description") or "").strip()
                    if (
                        len(desc_txt) < 60
                        and request_count[0] < static_request_ceiling
                        and time.monotonic() < deadline
                    ):
                        det_url = (
                            f"https://{seed_host}/api/courses/v1/courses/"
                            f"{quote(cid, safe='')}"
                        )
                        try:
                            d_st, d_hdrs, d_body, _ = fetch(det_url)
                            d_ct = d_hdrs.get("content-type", "").casefold()
                            if d_st == 200 and "json" in d_ct:
                                det_obj = json.loads(
                                    d_body.decode("utf-8", errors="replace")
                                )
                                ov_html = (
                                    str(det_obj.get("overview") or "")
                                    if isinstance(det_obj, dict)
                                    else ""
                                )
                                if ov_html:
                                    ov_soup = Parser.parse_html(ov_html)
                                    ov_ps = [
                                        p.get_text(" ", strip=True)
                                        for p in ov_soup.find_all("p")
                                        if len(p.get_text(" ", strip=True)) >= 40
                                    ]
                                    desc_txt = (
                                        " ".join(ov_ps[:3])
                                        or ov_soup.get_text(" ", strip=True)[:800]
                                    )
                        except (ProbeError, ValueError, OSError):
                            pass
                    if len(desc_txt) < 50:
                        org_txt = str(rec.get("org") or course_name).strip()
                        num_txt = str(rec.get("number") or cid).strip()
                        desc_txt = (
                            f"{cname} ({org_txt} {num_txt}) - open online course "
                            f"published via the Open edX catalog on {seed_host}."
                        )
                    c_url = (
                        f"https://{seed_host}/courses/"
                        f"{quote(cid, safe=':+_-~.')}"
                    )
                    raw_media: object = rec.get("media")
                    media_d: dict[str, Any] = (
                        raw_media if isinstance(raw_media, dict) else {}
                    )
                    img_d: object = media_d.get("image")
                    cimg_d: object = media_d.get("course_image")
                    raw_img: object = (
                        img_d.get("raw") if isinstance(img_d, dict) else None
                    ) or (
                        cimg_d.get("uri") if isinstance(cimg_d, dict) else None
                    )
                    img_u = (
                        urljoin(f"https://{seed_host}/", str(raw_img))
                        if isinstance(raw_img, str) and raw_img.strip()
                        else None
                    )
                    raw_lang: object = rec.get("language")
                    inferred_lang = (
                        raw_lang.strip()
                        if isinstance(raw_lang, str) and raw_lang.strip()
                        else extract_page_language(
                            f"<html><body><h1>{cname}</h1><p>{desc_txt}</p></body></html>",
                            c_url,
                        )
                        or default_language
                        or "en"
                    )
                    cand_dict: dict[str, Any] = {
                        "name": cname,
                        "description": desc_txt[:1500],
                        "url": c_url,
                        "in_language": inferred_lang,
                    }
                    if img_u:
                        cand_dict["image"] = img_u
                    inspected_api += 1
                    built = CoursehoodGate.make_course(
                        cand_dict, c_url, course_defaults
                    )
                    if built is not None:
                        oedx_courses.append(built)
                sc_api, val_api = _score_courses(
                    oedx_courses, provider_definition
                )
                if val_api:
                    oedx_probed_score = sc_api
                    oedx_probed_valid = val_api
                    oedx_probed_attempted = max(len(val_api), inspected_api)
            except (ProbeError, ValueError, OSError):
                return

        seed_low_probe = response_html[:160_000].casefold()
        is_wordpress_shell = (
            "wp-content/" in seed_low_probe or "wp-includes/" in seed_low_probe
        )
        has_same_host_course_v1 = any(
            "course-v1:" in c["url"].casefold() for c in discovery[:40]
        )
        has_openedx_signal = has_same_host_course_v1 or (
            not is_wordpress_shell
            and any(
                tok in seed_low_probe
                for tok in ("edx-platform", "/api/courses/v1/", "openedx")
            )
        )
        if has_openedx_signal:
            _probe_openedx_api_inside_client()

        skip_static_html_sampling = (
            len(oedx_probed_valid) >= min(sample_size, 2)
            and oedx_probed_score >= 60
        )
        for candidate in ([] if skip_static_html_sampling else discovery):
            if (
                candidate["url"].rstrip("/") == clean_seed.rstrip("/")
                or _is_catalog_hub(candidate["url"])
                or len(sample_urls) >= sample_size
            ):
                continue
            if (
                request_count[0] >= static_request_ceiling
                or time.monotonic() >= deadline
                or (
                    try_browser
                    and static_attempt_count >= min(sample_size, 4)
                    and not sample_urls
                )
            ):
                break
            sample_url = candidate["url"]
            static_attempted_urls.add(sample_url)
            attempted_sample_count += 1
            static_attempt_count += 1
            card_hint = _catalog_card_hint(candidate.get("card_hint"))
            try:
                itemlist_candidate = candidate.get("itemlist_candidate")
                if isinstance(itemlist_candidate, dict):
                    hinted_candidate = CoursehoodGate._apply_card_hint(
                        itemlist_candidate,
                        card_hint,
                    )
                    itemlist_course = CoursehoodGate.make_course(
                        hinted_candidate,
                        sample_url,
                        course_defaults,
                    )
                    _, itemlist_valid = _score_courses(
                        [itemlist_course],
                        provider_definition,
                    )
                    if itemlist_valid:
                        sample_urls.append(sample_url)
                        itemlist_courses.extend(itemlist_valid)
                        static_success_urls.add(sample_url)
                        if card_hint is not None:
                            card_hints_by_url[sample_url] = card_hint
                        continue
                fallback_url = course_info_fallback_url(sample_url)
                sample_html = ""
                final_url = sample_url
                fallback_needed = (
                    fallback_url is not None
                    and (urlsplit(sample_url).hostname or "").casefold()
                    in course_info_fallback_hosts
                )
                login_fallback_detected = False
                valid: list[Course] = []
                page_urls = (
                    (fallback_url,)
                    if fallback_needed and fallback_url is not None
                    else (sample_url, fallback_url)
                )
                for page_index, page_url in enumerate(page_urls):
                    if page_url is None:
                        continue
                    if page_index == 1 and not fallback_needed:
                        break
                    sample_status, sample_headers, body, final_url = fetch(page_url)
                    detected, _, _ = _waf_result(sample_status, sample_headers, body)
                    if detected:
                        sample_waf_block_count += 1
                    else:
                        sample_nonwaf_response_count += 1
                    if 200 <= sample_status < 300:
                        sample_html = body.decode("utf-8", errors="replace")
                        extracted = _course_candidates(
                            sample_html,
                            final_url,
                            course_name,
                            exploratory_patterns,
                            default_language,
                            card_hint,
                        )
                        _, valid = _score_courses(
                            [extracted["httpx"]],
                            provider_definition,
                        )
                        if valid:
                            if (
                                page_url == fallback_url
                                and login_fallback_detected
                            ):
                                host = (urlsplit(sample_url).hostname or "").casefold()
                                course_info_fallback_hosts.add(host)
                            break
                        login_fallback_detected = (
                            urlsplit(final_url).path.casefold().startswith("/login/")
                            or CoursehoodGate._is_login_wall(sample_html, sample_url)
                        )
                        fallback_needed = login_fallback_detected
                    else:
                        valid = []
                        fallback_needed = True
                    if (
                        sample_status == 403
                        or (sample_html and _is_empty_spa_shell(sample_html))
                    ):
                        browser_fallback_urls.add(sample_url)
                    if page_url == fallback_url:
                        break
                if not valid:
                    continue
                captures.append((final_url, sample_html))
                capture_sources[final_url] = str(candidate.get("source", "html"))
                sample_urls.append(final_url)
                static_success_urls.add(sample_url)
                if try_browser:
                    static_request_ceiling = max(
                        static_request_ceiling,
                        fetch_options["max_requests"] - 2,
                    )
                if card_hint is not None:
                    card_hints_by_url[final_url] = card_hint
            except ProbeError:
                continue

        if (
            not oedx_api_checked
            and not sample_urls
            and not discovery
            and _is_empty_spa_shell(response_html)
        ):
            _probe_openedx_api_inside_client()

    include_patterns = _suggested_include(sample_urls)
    existing_provider_match = _existing_provider_match(allowed_hosts)
    evaluation_captures = captures[1:] if sample_urls else captures[:1]
    minimum_sample_count = 1 if attempted_sample_count == 1 else 2
    engines: dict[str, list[Course | None]] = {
        "httpx": [],
        "jsonld": [],
        "ssr_json": [],
        "itemlist": list(itemlist_courses),
    }
    engine_sources: dict[str, list[str]] = {
        "httpx": [],
        "jsonld": [],
        "ssr_json": [],
        "itemlist": ["itemlist"] * len(itemlist_courses),
    }
    engine_evidence: dict[str, list[str]] = {
        "httpx": [],
        "jsonld": [],
        "ssr_json": [],
        "itemlist": ["itemlist"] * len(itemlist_courses),
    }
    for url, html in evaluation_captures:
        card_hint = card_hints_by_url.get(url)
        extracted = _course_candidates(
            html,
            url,
            course_name,
            include_patterns,
            default_language,
            card_hint,
        )
        for name in ("httpx", "jsonld", "ssr_json"):
            engines[name].append(extracted[name])
            engine_evidence[name].append(
                extracted["evidence"] if extracted[name] is not None else "none"
            )
            if extracted[name] is not None and _score_courses(
                [extracted[name]],
                provider_definition,
            )[1]:
                engine_sources[name].append(capture_sources.get(url, "html"))
    strategies: list[dict[str, Any]] = []
    scores: dict[str, int] = {}
    valid_courses_by_engine: dict[str, list[Course]] = {}
    hit_rates_by_engine: dict[str, float] = {}
    sample_courses: list[Course] = []
    for engine_name, courses in engines.items():
        filtered_courses = list(
            CoursehoodGate.filter_batch(
                (course, evidence)
                for course, evidence in zip(
                    courses,
                    engine_evidence[engine_name],
                    strict=True,
                )
                if course is not None
            )
        )
        score, valid_courses = _score_courses(filtered_courses, provider_definition)
        scores[engine_name] = score
        valid_courses_by_engine[engine_name] = valid_courses
        hit_rate = min(1.0, len(valid_courses) / max(1, attempted_sample_count))
        hit_rates_by_engine[engine_name] = hit_rate
        strategies.append(
            {
                "transport": "httpx",
                "parser": engine_name,
                "score": score,
                "sample_count": len(valid_courses),
                "attempted_samples": attempted_sample_count,
                "extraction_hit_rate": round(hit_rate, 3),
            }
        )
    best_engine = max(
        scores,
        key=lambda engine: (
            scores[engine],
            {"httpx": 0, "ssr_json": 1, "jsonld": 2, "itemlist": 3}[engine],
        ),
        default="httpx",
    )
    sample_courses = valid_courses_by_engine.get(best_engine, [])
    selected_sources = engine_sources.get(best_engine, [])
    selected_hit_rate = hit_rates_by_engine.get(best_engine, 0.0)
    selected_attempted_count = attempted_sample_count

    browser_score = 0
    browser_attempted_samples = 0
    if (
        try_browser
        and request_count[0] < fetch_options["max_requests"]
        and time.monotonic() < deadline
        and (
            max(scores.values(), default=0) < 60
            or len(sample_courses) < minimum_sample_count
        )
        and not seed_waf_detected
    ):
        browser_courses: list[Course | None] = []
        browser_sources: list[str] = []
        browser_evidence: list[str] = []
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
                deadline=deadline,
            ) as crawler:
                resource_hosts = _browser_resource_hosts(response_html, clean_seed)
                rendered_seed = crawler.get(
                    clean_seed,
                    render=True,
                    expected_format="html",
                    allowed_hosts=allowed_hosts,
                    reject_login_path=True,
                    resource_hosts=resource_hosts,
                )
                browser_navigation_count = 1
                response_html = rendered_seed
                json_responses: list[tuple[str, str]] = getattr(
                    crawler,
                    "drain_browser_json_responses",
                    lambda: [],
                )()
                json_course_urls = extract_json_catalog_urls(
                    json_responses,
                    clean_seed,
                )
                browser_candidates = [
                    candidate
                    for candidate in discovery
                    if candidate["url"] != clean_seed
                    and not _is_catalog_hub(candidate["url"])
                    and candidate["url"] not in static_success_urls
                    and (
                        candidate["url"] in browser_fallback_urls
                        or candidate["url"] not in static_attempted_urls
                    )
                ]
                rendered_soup = Parser.parse_html(rendered_seed)
                rendered_hints = {
                    hint["url"]: hint
                    for hint in Parser.extract_catalog_cards(
                        rendered_soup,
                        clean_seed,
                        allowed_hosts=allowed_hosts,
                        same_site=_same_site,
                    )
                }
                rendered_links = [
                    *Parser.extract_catalog_links(
                        rendered_soup,
                        clean_seed,
                        allowed_hosts=allowed_hosts,
                        same_site=_same_site,
                    ),
                    *json_course_urls,
                ]
                visited_browser_hubs = set(
                    discovery_sources.get("visited_hub_urls", [])
                )
                browser_hub_queue = list(
                    discovery_sources.get("pending_hub_urls", [])
                )
                for link in dict.fromkeys(rendered_links):
                    host = (urlsplit(link).hostname or "").casefold()
                    if (
                        (
                            _same_site(seed_host, host)
                            or _host_is_allowed(host, allowed_hosts)
                        )
                        and link != clean_seed
                    ):
                        if _is_catalog_hub(link):
                            if (
                                link not in visited_browser_hubs
                                and link not in browser_hub_queue
                            ):
                                browser_hub_queue.append(link)
                            continue
                        if link not in {
                            candidate["url"] for candidate in browser_candidates
                        }:
                            rendered_candidate: dict[str, Any] = {
                                "url": link,
                                "source": (
                                    "browser_xhr"
                                    if link in json_course_urls
                                    else "browser_render"
                                ),
                            }
                            if card_hint_found := rendered_hints.get(link):
                                rendered_candidate["card_hint"] = card_hint_found
                            browser_candidates.append(rendered_candidate)
                            discovery.append(rendered_candidate)
                for itemlist_candidate, itemlist_url in extract_itemlist_entries(
                    seed_html,
                    clean_seed,
                ) + extract_itemlist_entries(rendered_seed, clean_seed):
                    if not itemlist_url or not isinstance(itemlist_candidate, dict):
                        continue
                    sanitized_itemlist_url = sanitize_url(itemlist_url)
                    itemlist_host = (
                        urlsplit(sanitized_itemlist_url).hostname or ""
                    ).casefold()
                    if sanitized_itemlist_url == clean_seed or not (
                        _same_site(seed_host, itemlist_host)
                        or _host_is_allowed(itemlist_host, allowed_hosts)
                    ):
                        continue
                    if (
                        itemlist_host != seed_host
                        and _same_site(seed_host, itemlist_host)
                        and itemlist_host not in allowed_hosts
                    ):
                        try:
                            _validate_public_url(sanitized_itemlist_url, resolver)
                        except ProbeError:
                            continue
                        allowed_hosts.add(itemlist_host)
                    if sanitized_itemlist_url not in {
                        candidate["url"] for candidate in browser_candidates
                    }:
                        rendered_candidate = {
                            "url": sanitized_itemlist_url,
                            "source": "itemlist",
                            "itemlist_candidate": itemlist_candidate,
                        }
                        browser_candidates.append(rendered_candidate)
                        discovery.append(rendered_candidate)
                    else:
                        existing_candidate = next(
                            candidate
                            for candidate in browser_candidates
                            if candidate["url"] == sanitized_itemlist_url
                        )
                        existing_candidate["source"] = "itemlist"
                        existing_candidate["itemlist_candidate"] = itemlist_candidate
                browser_hub_budget = min(
                    3,
                    max(0, sample_size - len(browser_candidates)),
                    max(
                        0,
                        fetch_options["max_requests"]
                        - request_count[0]
                        - browser_navigation_count,
                    ),
                )
                while (
                    browser_hub_queue
                    and len(visited_browser_hubs) < browser_hub_budget
                    and time.monotonic() < deadline
                ):
                    hub_url = browser_hub_queue.pop(0)
                    if hub_url in visited_browser_hubs:
                        continue
                    visited_browser_hubs.add(hub_url)
                    if (
                        request_count[0]
                        + browser_navigation_count
                        + min(2, sample_size)
                        + 1
                        > fetch_options["max_requests"]
                    ):
                        break
                    try:
                        hub_status, _, hub_body, hub_final_url = fetch_additional(
                            hub_url,
                            reserved_requests=(
                                browser_navigation_count + min(2, sample_size)
                            ),
                        )
                    except ProbeError:
                        continue
                    hub_html = hub_body.decode("utf-8", errors="replace")
                    if not 200 <= hub_status < 300:
                        if hub_status != 403 and not _is_empty_spa_shell(hub_html):
                            continue
                        if (
                            request_count[0] + browser_navigation_count + 1
                            > fetch_options["max_requests"]
                        ):
                            continue
                        browser_navigation_count += 1
                        try:
                            hub_html = crawler.get(
                                hub_url,
                                render=True,
                                expected_format="html",
                                allowed_hosts=allowed_hosts,
                                resource_hosts=resource_hosts,
                            )
                        except NetworkError:
                            continue
                        hub_final_url = hub_url
                    hub_soup = Parser.parse_html(hub_html)
                    hub_hints = {
                        hint["url"]: hint
                        for hint in Parser.extract_catalog_cards(
                            hub_soup,
                            hub_final_url,
                            allowed_hosts=allowed_hosts,
                            same_site=_same_site,
                        )
                    }
                    for itemlist_candidate, itemlist_url in extract_itemlist_entries(
                        hub_html,
                        hub_final_url,
                    ):
                        if not itemlist_url or not isinstance(itemlist_candidate, dict):
                            continue
                        if itemlist_url not in {
                            item["url"] for item in browser_candidates
                        }:
                            browser_candidates.append(
                                {
                                    "url": itemlist_url,
                                    "source": "itemlist",
                                    "itemlist_candidate": itemlist_candidate,
                                }
                            )
                    for link in Parser.extract_catalog_links(
                        hub_soup,
                        hub_final_url,
                        allowed_hosts=allowed_hosts,
                        same_site=_same_site,
                    ):
                        if _is_catalog_hub(link):
                            if link != hub_url and link not in visited_browser_hubs:
                                browser_hub_queue.append(link)
                            continue
                        if link in {item["url"] for item in browser_candidates}:
                            continue
                        hub_candidate: dict[str, Any] = {
                            "url": link,
                            "source": "card" if link in hub_hints else "html",
                        }
                        if link in hub_hints:
                            hub_candidate["card_hint"] = hub_hints[link]
                        browser_candidates.append(hub_candidate)
                        discovery.append(hub_candidate)
                browser_valid_count = 0
                browser_itemlist_count = 0
                for candidate in browser_candidates:
                    sample_url = candidate["url"]
                    needs_httpx_check = sample_url not in static_attempted_urls
                    if (
                        browser_valid_count >= sample_size
                        or time.monotonic() >= deadline
                    ):
                        break
                    card_hint = _catalog_card_hint(candidate.get("card_hint"))
                    itemlist_candidate = candidate.get("itemlist_candidate")
                    if isinstance(itemlist_candidate, dict):
                        hinted_candidate = CoursehoodGate._apply_card_hint(
                            itemlist_candidate,
                            card_hint,
                        )
                        itemlist_course = CoursehoodGate.make_course(
                            hinted_candidate,
                            sample_url,
                            course_defaults,
                        )
                        _, itemlist_valid = _score_courses(
                            [itemlist_course],
                            provider_definition,
                        )
                        if itemlist_valid:
                            browser_attempted_samples += 1
                            browser_courses.extend(itemlist_valid)
                            browser_sources.append("itemlist")
                            browser_evidence.extend(
                                "itemlist" for _ in itemlist_valid
                            )
                            browser_itemlist_count += 1
                            browser_valid_count += 1
                            if sample_url not in sample_urls:
                                sample_urls.append(sample_url)
                            continue
                    if (
                        request_count[0]
                        + browser_navigation_count
                        + (2 if needs_httpx_check else 1)
                        > fetch_options["max_requests"]
                    ):
                        break
                    browser_attempted_samples += 1
                    if needs_httpx_check:
                        static_attempted_urls.add(sample_url)
                        httpx_url = sample_url
                        host = (urlsplit(sample_url).hostname or "").casefold()
                        if host in course_info_fallback_hosts:
                            httpx_url = course_info_fallback_url(sample_url) or sample_url
                        try:
                            sample_status, sample_headers, body, final_url = (
                                fetch_additional(
                                    httpx_url,
                                    reserved_requests=browser_navigation_count + 1,
                                )
                            )
                        except ProbeError:
                            continue
                        detected, signals, cdns = _waf_result(
                            sample_status,
                            sample_headers,
                            body,
                        )
                        if detected:
                            sample_waf_block_count += 1
                        else:
                            sample_nonwaf_response_count += 1
                        waf_signals.extend(signals)
                        cdn_signals.extend(cdns)
                        sample_html = body.decode("utf-8", errors="replace")
                        if 200 <= sample_status < 300:
                            extracted = _course_candidates(
                                sample_html,
                                final_url,
                                course_name,
                                exploratory_patterns,
                                default_language,
                                card_hint,
                            )
                            _, valid = _score_courses(
                                [extracted["httpx"]],
                                provider_definition,
                            )
                            if valid:
                                browser_courses.append(valid[0])
                                browser_sources.append(str(candidate.get("source", "html")))
                                browser_evidence.append(extracted["evidence"])
                                browser_valid_count += 1
                                if final_url not in sample_urls:
                                    sample_urls.append(final_url)
                                continue
                            login_fallback_detected = (
                                urlsplit(final_url).path.casefold().startswith("/login/")
                                or CoursehoodGate._is_login_wall(
                                    sample_html,
                                    sample_url,
                                )
                            )
                            fallback_url = course_info_fallback_url(sample_url)
                            if login_fallback_detected and fallback_url is not None:
                                try:
                                    (
                                        fallback_status,
                                        fallback_headers,
                                        fallback_body,
                                        fallback_final_url,
                                    ) = fetch_additional(
                                        fallback_url,
                                        reserved_requests=browser_navigation_count + 1,
                                    )
                                except ProbeError:
                                    continue
                                fallback_detected, signals, cdns = _waf_result(
                                    fallback_status,
                                    fallback_headers,
                                    fallback_body,
                                )
                                if fallback_detected:
                                    sample_waf_block_count += 1
                                else:
                                    sample_nonwaf_response_count += 1
                                waf_signals.extend(signals)
                                cdn_signals.extend(cdns)
                                fallback_html = fallback_body.decode(
                                    "utf-8",
                                    errors="replace",
                                )
                                if 200 <= fallback_status < 300:
                                    fallback_extracted = _course_candidates(
                                        fallback_html,
                                        fallback_final_url,
                                        course_name,
                                        exploratory_patterns,
                                        default_language,
                                        card_hint,
                                    )
                                    _, fallback_valid = _score_courses(
                                        [fallback_extracted["httpx"]],
                                        provider_definition,
                                    )
                                    if fallback_valid:
                                        course_info_fallback_hosts.add(host)
                                        browser_courses.append(fallback_valid[0])
                                        browser_sources.append(
                                            str(candidate.get("source", "html"))
                                        )
                                        browser_evidence.append(
                                            fallback_extracted["evidence"]
                                        )
                                        browser_valid_count += 1
                                        if fallback_final_url not in sample_urls:
                                            sample_urls.append(fallback_final_url)
                                        continue
                                sample_status = fallback_status
                                sample_html = fallback_html
                        if sample_status != 403 and not _is_empty_spa_shell(sample_html):
                            continue
                    requested_sample_url = sample_url
                    browser_page_url = sample_url
                    host = (urlsplit(sample_url).hostname or "").casefold()
                    if host in course_info_fallback_hosts:
                        browser_page_url = (
                            course_info_fallback_url(sample_url) or sample_url
                        )
                    if (
                        request_count[0] + browser_navigation_count + 1
                        > fetch_options["max_requests"]
                    ):
                        break
                    browser_navigation_count += 1
                    try:
                        html = crawler.get(
                            browser_page_url,
                            render=True,
                            expected_format="html",
                            allowed_hosts=allowed_hosts,
                            reject_login_path=card_hint is None,
                            resource_hosts=resource_hosts,
                        )
                    except NetworkError:
                        fallback_url = course_info_fallback_url(requested_sample_url)
                        if fallback_url is None or fallback_url == browser_page_url:
                            continue
                        try:
                            (
                                fallback_status,
                                fallback_headers,
                                fallback_body,
                                fallback_final_url,
                            ) = fetch_additional(
                                fallback_url,
                                reserved_requests=browser_navigation_count,
                            )
                        except ProbeError:
                            continue
                        fallback_detected, signals, cdns = _waf_result(
                            fallback_status,
                            fallback_headers,
                            fallback_body,
                        )
                        if fallback_detected:
                            sample_waf_block_count += 1
                        else:
                            sample_nonwaf_response_count += 1
                        waf_signals.extend(signals)
                        cdn_signals.extend(cdns)
                        if not 200 <= fallback_status < 300:
                            continue
                        html = fallback_body.decode(
                            "utf-8",
                            errors="replace",
                        )
                        sample_url = fallback_final_url
                    extracted = _course_candidates(
                        html,
                        sample_url,
                        course_name,
                        exploratory_patterns,
                        default_language,
                        card_hint,
                    )
                    _, valid = _score_courses(
                        [extracted["httpx"]],
                        provider_definition,
                    )
                    if not valid:
                        fallback_url = course_info_fallback_url(requested_sample_url)
                        if (
                            fallback_url is not None
                            and fallback_url != sample_url
                            and fallback_url != browser_page_url
                        ):
                            try:
                                (
                                    fallback_status,
                                    fallback_headers,
                                    fallback_body,
                                    fallback_final_url,
                                ) = fetch_additional(
                                    fallback_url,
                                    reserved_requests=browser_navigation_count,
                                )
                            except ProbeError:
                                continue
                            fallback_detected, signals, cdns = _waf_result(
                                fallback_status,
                                fallback_headers,
                                fallback_body,
                            )
                            if fallback_detected:
                                sample_waf_block_count += 1
                            else:
                                sample_nonwaf_response_count += 1
                            waf_signals.extend(signals)
                            cdn_signals.extend(cdns)
                            if not 200 <= fallback_status < 300:
                                continue
                            html = fallback_body.decode(
                                "utf-8",
                                errors="replace",
                            )
                            sample_url = fallback_final_url
                            extracted = _course_candidates(
                                html,
                                sample_url,
                                course_name,
                                exploratory_patterns,
                                default_language,
                                card_hint,
                            )
                            _, valid = _score_courses(
                                [extracted["httpx"]],
                                provider_definition,
                            )
                    if valid:
                        browser_courses.append(valid[0])
                        browser_sources.append(str(candidate.get("source", "html")))
                        browser_evidence.append(extracted["evidence"])
                        browser_valid_count += 1
                        if sample_url not in sample_urls:
                            sample_urls.append(sample_url)
            filtered_browser_courses = list(
                CoursehoodGate.filter_batch(
                    (course, evidence)
                    for course, evidence in zip(
                        browser_courses,
                        browser_evidence,
                        strict=True,
                    )
                    if course is not None
                )
            )
            browser_score, browser_valid = _score_courses(
                filtered_browser_courses,
                provider_definition,
            )
            browser_hit_rate = min(
                1.0,
                len(browser_valid) / max(1, browser_attempted_samples),
            )
            strategies.append(
                {
                    "transport": "browser",
                    "parser": "httpx",
                    "score": browser_score,
                    "sample_count": len(browser_valid),
                    "attempted_samples": browser_attempted_samples,
                    "extraction_hit_rate": round(browser_hit_rate, 3),
                }
            )
            static_score = max(scores.values(), default=0)
            if browser_score > static_score:
                sample_courses = browser_valid
                selected_sources = browser_sources
                if browser_itemlist_count and browser_itemlist_count == len(browser_valid):
                    best_engine = "itemlist"
                elif browser_itemlist_count:
                    best_engine = "httpx"
                selected_hit_rate = browser_hit_rate
                selected_attempted_count = browser_attempted_samples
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

    openedx_api_detected = False
    if len(oedx_probed_valid) >= 1 and (
        len(oedx_probed_valid) >= len(sample_courses)
        or oedx_probed_score >= max(scores.values(), default=0)
    ):
        openedx_api_detected = True
        scores["openedx_api"] = oedx_probed_score
        sample_courses = oedx_probed_valid
        sample_urls = [c.url for c in oedx_probed_valid]
        attempted_sample_count = max(
            attempted_sample_count, oedx_probed_attempted
        )
        selected_attempted_count = max(
            selected_attempted_count, oedx_probed_attempted
        )
        selected_hit_rate = round(
            min(1.0, len(oedx_probed_valid) / max(1, oedx_probed_attempted)),
            3,
        )
        strategies.append(
            {
                "transport": "httpx",
                "parser": "openedx_api",
                "score": oedx_probed_score,
                "sample_count": len(oedx_probed_valid),
                "attempted_samples": oedx_probed_attempted,
                "extraction_hit_rate": selected_hit_rate,
            }
        )

    selected_sample_urls = {
        sanitize_url(course.url)
        for course in sample_courses
    }
    sample_urls = [
        sample_url
        for sample_url in dict.fromkeys(sample_urls)
        if sanitize_url(sample_url) in selected_sample_urls
    ]

    waf_detected = seed_waf_detected or (
        sample_waf_block_count > 0
        and sample_nonwaf_response_count == 0
        and not sample_courses
    )
    include_patterns = _suggested_include(sample_urls)
    minimum_sample_count = (
        1 if max(attempted_sample_count, browser_attempted_samples) <= 1 else 2
    )
    selected_transport = "httpx"
    if browser_score:
        browser_result = next(
            (strategy for strategy in reversed(strategies) if strategy["transport"] == "browser"),
            None,
        )
        if browser_result and browser_result["score"] > max(scores.values(), default=0):
            selected_transport = "browser"
    provider_slug = suggested_id
    source_counts = Counter(selected_sources)
    suggested_max_pages = min(500, max(250, len(sample_urls) + 1))
    suggested_params: dict[str, Any]
    if openedx_api_detected:
        suggested_driver = "openedx_courses_api"
        allowed_langs = sorted(
            {lang for lang in (default_language, "es", "en") if lang}
        )
        suggested_params = {"allowed_languages": allowed_langs}
    elif best_engine == "itemlist" and source_counts["itemlist"]:
        suggested_driver = "jsonld_itemlist"
        suggested_params = {
            "seed_urls": [clean_seed],
            "max_pages": suggested_max_pages,
            "follow_detail": True,
        }
    elif (
        source_counts["sitemap"]
        and source_counts["sitemap"] >= max(1, (len(selected_sources) + 1) // 2)
    ):
        sitemap_urls = discovery_sources.get("sitemap_urls", [])
        if (
            best_engine == "jsonld"
            and selected_transport == "httpx"
            and len(sitemap_urls) == 1
            and len(include_patterns) <= 1
        ):
            suggested_driver = "sitemap_jsonld"
            suggested_params = {"sitemap_url": sitemap_urls[0]}
            if include_patterns:
                suggested_params["url_pattern"] = include_patterns[0]
        else:
            suggested_driver = "sitemap_html"
            suggested_params = {
                "sitemap_urls": sitemap_urls,
                "url_include": include_patterns,
                "url_exclude": [],
                "allow_dom_fallback": True,
                "max_pages": suggested_max_pages,
            }
    else:
        suggested_driver = "html_catalog"
        suggested_params = {
            "seed_urls": list(dict.fromkeys([clean_seed, *sample_urls])),
            "url_include": include_patterns,
            "url_exclude": [],
            "allow_dom_fallback": True,
            "max_pages": suggested_max_pages,
        }
    if suggested_driver == "html_catalog" and course_info_fallback_hosts:
        suggested_params["course_info_fallback_hosts"] = sorted(
            course_info_fallback_hosts
        )

    suggested_provider = {
        "id": provider_slug,
        "name": course_name,
        "base_url": clean_seed,
        "allowed_hosts": sorted(allowed_hosts),
        "default_language": default_language or "en",
        "recommended_limit": 0,
        "requires_browser": selected_transport == "browser",
        "datacenter_waf_sensitive": waf_detected,
        "strategies": [
            {
                "driver": suggested_driver,
                "transport": selected_transport,
                "params": suggested_params,
            }
        ],
    }
    ProviderDefinition.model_validate(suggested_provider)
    score = max(max(scores.values(), default=0), browser_score)
    compatible = score >= 60 and len(sample_courses) >= minimum_sample_count
    external_hosts = discovery_sources.get("external_catalog_hosts", [])
    reason = _diagnostic_reason(
        existing_provider_match=existing_provider_match,
        page_url=clean_seed,
        status=status,
        waf_detected=waf_detected,
        candidates=discovery,
        external_hosts=external_hosts,
        sample_count=len(sample_courses),
        compatible=compatible,
        html=response_html,
        captures=captures,
    )
    return {
        "probe_version": "1.2.1",
        "final_url": clean_seed,
        "score": score,
        "compatible": compatible,
        "diagnostic_reason": reason,
        "existing_provider_match": existing_provider_match,
        "discovery_candidates": [
            {"url": candidate["url"], "source": candidate["source"]}
            for candidate in discovery[:sample_size * 4]
        ],
        "external_catalog_hosts": external_hosts,
        "strategies_evaluated": strategies,
        "waf": {
            "waf_detected": waf_detected,
            "waf_signals": list(dict.fromkeys(waf_signals)),
            "datacenter_waf_sensitive_hint": waf_detected,
        },
        "cdn_detected": list(dict.fromkeys(cdn_signals)),
        "sample_courses": [
            course.model_dump(mode="json") for course in sample_courses[:sample_size]
        ],
        "sample_count": len(sample_courses),
        "attempted_samples": selected_attempted_count,
        "valid_samples": len(sample_courses),
        "extraction_hit_rate": round(selected_hit_rate, 3),
        "suggested_provider": suggested_provider,
        "requests_used": request_count[0],
        "allowed_hosts": sorted(allowed_hosts),
        "default_language": default_language,
    }
