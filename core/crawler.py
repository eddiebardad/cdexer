"""HTTP and browser clients with courtesy delays and bounded BFS crawling."""

from __future__ import annotations

import collections
import ipaddress
import re
import socket
import threading
import time
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx
from bs4.element import Tag
from httpcore._backends.base import SOCKET_OPTION
from httpcore._backends.sync import SyncBackend

from config import config
from core.exceptions import (
    BrowserUnavailableError,
    HTTPStatusError,
    NetworkError,
    UpstreamFormatError,
    WAFChallengeError,
)
from schemas.models import Course
from utils.logger import get_logger

if TYPE_CHECKING:
    from playwright.sync_api import Page

logger = get_logger(__name__)

WaitUntil = Literal["commit", "domcontentloaded", "load"]
ExpectedFormat = Literal["json", "xml", "html"]
_NON_HTML_EXTENSIONS = {
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".bmp",
    ".css",
    ".js",
    ".mjs",
    ".map",
    ".json",
    ".xml",
    ".rss",
    ".zip",
    ".tar",
    ".gz",
    ".rar",
    ".7z",
    ".mp4",
    ".mp3",
    ".wav",
    ".avi",
    ".mov",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".csv",
    ".xls",
    ".xlsx",
    ".doc",
    ".docx",
    ".ppt",
    ".pptx",
}
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_REQUEST_DURATION_SECONDS = 240.0
MAX_RETRIES = 2
_MAX_RETRY_AFTER_SECONDS = 15.0
_MAX_REDIRECTS = 10
_MAX_BROWSER_SUBRESOURCE_REQUESTS = 80
_MAX_BROWSER_JSON_RESPONSE_BYTES = 1_048_576
_LOGIN_SEGMENTS = {"login", "signin", "auth"}


def _normalize_hostname(host: str) -> str:
    value = host.casefold().rstrip(".")
    try:
        return str(ipaddress.ip_address(value.split("%", 1)[0]))
    except ValueError:
        try:
            return value.encode("idna").decode("ascii")
        except UnicodeError:
            return value


def _candidate_detail_link_count(html: str, page_url: str) -> int:
    from core.parser import Parser

    page_origin = urlsplit(page_url)
    count = 0
    seen: set[str] = set()
    for anchor in Parser.parse_html(html).find_all("a", href=True):
        candidate = urlsplit(urljoin(page_url, str(anchor["href"])))
        if (
            candidate.scheme.casefold() != page_origin.scheme.casefold()
            or candidate.netloc.casefold() != page_origin.netloc.casefold()
            or candidate.path in {"", "/"}
        ):
            continue
        path = candidate.path.casefold()
        query_keys = {
            key.casefold()
            for key, _ in httpx.QueryParams(candidate.query).multi_items()
        }
        segments = [part for part in path.strip("/").split("/") if part]
        card_context = False
        for depth, parent in enumerate(anchor.parents):
            if depth >= 5:
                break
            if not isinstance(parent, Tag):
                continue
            classes: list[str] | str = parent.attrs.get("class", [])
            class_text = (
                " ".join(str(value) for value in classes)
                if isinstance(classes, list)
                else str(classes)
            ).casefold()
            if any(marker in class_text for marker in ("course", "card", "tile", "catalog")):
                card_context = True
                break
        is_moodle_detail = (
            path.endswith(("/course/view.php", "/course/info.php", "/enrol/index.php"))
            and "id" in query_keys
        )
        is_openedx_detail = bool(
            re.search(r"/courses/[^/]+/about/?$", path)
            or re.search(r"/course-v1:[^/]+(?:/about)?$", path)
        )
        is_course_path = (
            len(segments) >= 2
            and segments[0] in {"course", "courses", "curso", "cursos", "learning", "training"}
            and segments[-1] not in {"index.php", "catalog", "courses"}
        )
        is_catalog_hub = (
            path.endswith(("/course/index.php", "/courses/index.php"))
            or bool(query_keys.intersection({"category", "categoryid", "collection_id"}))
            or path.endswith("/search.php")
        )
        if (
            (
                is_moodle_detail
                or is_openedx_detail
                or is_course_path
                or (card_context and not is_catalog_hub)
            )
            and candidate.geturl() not in seen
        ):
            seen.add(candidate.geturl())
            count += 1
    return count


def _has_dynamic_catalog_signals(html: str, xhr_seen: bool) -> bool:
    lowered = html[:1_000_000].casefold()
    return bool(
        xhr_seen
        or re.search(r"requirejs|require\(\s*\[|define\(\s*\[|\bm\.cfg\b", lowered)
        or re.search(
            r"(?:id|class)\s*=\s*['\"][^'\"]*(?:catalog|region-main|__next|__nuxt|"
            r"react-root|ng-app|app-root)[^'\"]*['\"]",
            lowered,
        )
    )


def _is_course_detail_document(url: str) -> bool:
    parsed = urlsplit(url)
    path = parsed.path.casefold()
    query = httpx.QueryParams(parsed.query)
    return bool(
        path.endswith(("/course/view.php", "/course/info.php", "/enrol/index.php"))
        and query.get("id")
    )


class _PinnedSyncBackend(SyncBackend):
    def __init__(self) -> None:
        self._pins: dict[str, tuple[str, ...]] = {}
        self._lock = threading.Lock()

    def set_pins(self, host: str, addresses: Collection[str]) -> None:
        normalized_host = _normalize_hostname(host)
        public_addresses: list[str] = []
        for value in addresses:
            address = ipaddress.ip_address(value.split("%", 1)[0])
            if not address.is_global:
                raise ValueError("Pinned connection addresses must be globally routable")
            normalized = str(address)
            if normalized not in public_addresses:
                public_addresses.append(normalized)
        if not public_addresses:
            raise ValueError("At least one validated public IP address is required")
        with self._lock:
            self._pins[normalized_host] = tuple(public_addresses)

    def get_pins(self) -> dict[str, tuple[str, ...]]:
        with self._lock:
            return dict(self._pins)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        normalized_host = _normalize_hostname(host)
        with self._lock:
            addresses = self._pins.get(normalized_host)
        if not addresses:
            raise httpcore.ConnectError(
                f"No validated public IP is pinned for {normalized_host}"
            )
        last_error: httpcore.ConnectError | httpcore.ConnectTimeout | None = None
        for address in addresses:
            try:
                return super().connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        if last_error is None:
            raise httpcore.ConnectError(f"No usable public IP is pinned for {normalized_host}")
        raise last_error


class _PinnedHTTPTransport(httpx.HTTPTransport):
    def __init__(self) -> None:
        super().__init__(trust_env=False)
        self._pinned_backend = _PinnedSyncBackend()
        self._pool._network_backend = self._pinned_backend

    def set_pins(self, host: str, addresses: Collection[str]) -> None:
        self._pinned_backend.set_pins(host, addresses)

    def get_pins(self) -> dict[str, tuple[str, ...]]:
        return self._pinned_backend.get_pins()


def sync_playwright() -> Any:
    from playwright.sync_api import sync_playwright as load_sync_playwright

    return load_sync_playwright()


class Crawler:
    def __init__(
        self,
        render: bool = False,
        *,
        timeout: float | None = None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        max_request_duration: float = MAX_REQUEST_DURATION_SECONDS,
        max_redirects: int = _MAX_REDIRECTS,
        max_requests: int | None = None,
        revalidate_dns: bool = False,
        delay: float | None = None,
        deadline: float | None = None,
    ) -> None:
        self.headers = {"User-Agent": config.USER_AGENT}
        self.timeout = min(max(timeout if timeout is not None else config.HTTP_TIMEOUT, 0.1), 25.0)
        self.max_response_bytes = max(1, max_response_bytes)
        self.max_request_duration = max(0.1, max_request_duration)
        self.max_redirects = max(0, max_redirects)
        self.max_requests = max_requests
        self.deadline = deadline
        self._browser_request_count = 0
        self._browser_json_responses: list[tuple[str, str]] = []
        self.revalidate_dns = revalidate_dns
        self.delay = config.COURTESY_DELAY if delay is None else max(0.0, delay)
        self.render = render
        self._last_request_time: float = 0.0
        self._client: httpx.Client | None = None
        self._playwright: Any | None = None
        self._browser: Any | None = None
        self._browser_context: Any | None = None
        self._validated_public_hosts: dict[str, tuple[str, ...]] = {}
        self._http_transport: _PinnedHTTPTransport | None = None
        self._browser_host_pins: dict[str, tuple[str, ...]] = {}

    def drain_browser_json_responses(self) -> list[tuple[str, str]]:
        responses = self._browser_json_responses
        self._browser_json_responses = []
        return responses

    def __enter__(self) -> Crawler:
        if self._client is None:
            self._http_transport = self._new_pinned_transport()
            self._client = httpx.Client(
                headers=self.headers,
                timeout=self.timeout,
                follow_redirects=False,
                trust_env=False,
                transport=self._http_transport,
            )
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def close(self) -> None:
        self._close_browser()
        client = self._client
        self._client = None
        self._http_transport = None
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                logger.warning("Failed to close crawler resource %s: %s", "close", exc)

    def _close_browser(self) -> None:
        context = self._browser_context
        browser = self._browser
        playwright = self._playwright
        self._browser_context = None
        self._browser = None
        self._playwright = None
        self._browser_host_pins = {}

        for resource, close_method in (
            (context, "close"),
            (browser, "close"),
            (playwright, "stop"),
        ):
            if resource is None:
                continue
            try:
                getattr(resource, close_method)()
            except Exception as exc:
                logger.warning("Failed to close crawler resource %s: %s", close_method, exc)

    def _wait_for_courtesy_delay(self, deadline: float | None = None) -> None:
        if self._last_request_time > 0 and self.delay > 0:
            elapsed = time.monotonic() - self._last_request_time
            if elapsed < self.delay:
                delay = self.delay - elapsed
                if deadline is not None:
                    delay = min(delay, max(0.0, deadline - time.monotonic()))
                time.sleep(delay)
        self._last_request_time = time.monotonic()

    def _request_deadline(self) -> float:
        deadline = time.monotonic() + self.max_request_duration
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        return deadline

    def _ensure_browser_context(self, host_pins: dict[str, tuple[str, ...]]) -> Any:
        if (
            self._browser_context is not None
            and all(
                self._browser_host_pins.get(host) == ips
                for host, ips in host_pins.items()
            )
        ):
            return self._browser_context
        if self._browser_context is not None:
            self._close_browser()
        try:
            from playwright.sync_api import Error as PlaywrightError
        except ImportError as exc:
            raise BrowserUnavailableError(
                "Browser transport requires the Playwright Python package."
            ) from exc
        try:
            deadline = self._request_deadline()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetworkError("Browser request exceeded its time budget")
            self._playwright = sync_playwright().start()
            resolver_rules = [
                f"MAP {host} {addresses[0]}"
                for host, addresses in sorted(host_pins.items())
                if not _is_ip_address(host)
            ]
            resolver_rules.append("MAP * ~NOTFOUND")
            self._browser = self._playwright.chromium.launch(
                headless=True,
                timeout=max(1, int(remaining * 1000)),
                args=[
                    "--no-proxy-server",
                    f"--host-resolver-rules={','.join(resolver_rules)}",
                ],
            )
            self._browser_context = self._browser.new_context(user_agent=config.USER_AGENT)
            self._browser_host_pins = dict(host_pins)
        except PlaywrightError as exc:
            self._close_browser()
            raise BrowserUnavailableError(
                "Could not start Chromium. Install the Playwright browser with "
                "'uv run playwright install chromium'."
            ) from exc
        return self._browser_context

    @contextmanager
    def open_page(
        self,
        url: str,
        wait_until: WaitUntil = "domcontentloaded",
        allowed_hosts: Collection[str] | None = None,
        reject_login_path: bool = False,
        resource_hosts: Collection[str] | None = None,
    ) -> Iterator[Page]:
        try:
            from playwright.sync_api import Error as PlaywrightError
        except ImportError as exc:
            raise BrowserUnavailableError(
                "Browser transport requires the Playwright Python package."
            ) from exc
        self._validate_safe_url(url, allowed_hosts, reject_login_path)
        browser_hosts = tuple(dict.fromkeys([*(allowed_hosts or ()), *(resource_hosts or ())]))
        host_pins = self._browser_pins_for(url, browser_hosts)
        request_deadline = self._request_deadline()
        self._wait_for_courtesy_delay(request_deadline)
        if time.monotonic() >= request_deadline:
            raise NetworkError(f"Browser request exceeded its time budget for {url}")
        context = self._ensure_browser_context(host_pins)
        page = context.new_page()
        blocked_requests: list[str] = []
        navigation_count = 0
        subresource_count = 0
        request_budget_exceeded = False
        xhr_seen = False

        def guard_route(route: Any) -> None:
            nonlocal navigation_count, request_budget_exceeded, subresource_count, xhr_seen
            request = route.request
            request_url = request.url
            main_navigation = False
            if getattr(request, "resource_type", "") in {"image", "media", "font"}:
                route.abort()
                return
            try:
                request_host = _normalize_hostname(urlsplit(request_url).hostname or "")
                main_navigation = (
                    request.is_navigation_request() and request.frame == page.main_frame
                )
                if getattr(request, "resource_type", "") in {"xhr", "fetch"}:
                    xhr_seen = True
                if main_navigation:
                    navigation_count += 1
                    if navigation_count > self.max_redirects + 1:
                        blocked_requests.append(request_url)
                        route.abort()
                        return
                    if getattr(request, "redirected_from", None) is None:
                        self._browser_request_count += 1
                        if (
                            self.max_requests is not None
                            and self._browser_request_count > self.max_requests
                        ):
                            request_budget_exceeded = True
                            blocked_requests.append(request_url)
                            route.abort()
                            return
                else:
                    subresource_count += 1
                    if subresource_count > _MAX_BROWSER_SUBRESOURCE_REQUESTS:
                        route.abort()
                        return
                if request_host not in self._browser_host_pins:
                    raise NetworkError(
                        f"Browser request host has no pinned public IP: {request_host}"
                    )
                self._validate_safe_url(
                    request_url,
                    allowed_hosts if main_navigation else browser_hosts,
                    reject_login_path and main_navigation,
                )
            except NetworkError:
                blocked_requests.append(request_url)
                route.abort()
            except PlaywrightError:
                route.abort()
            else:
                route.continue_()

        def observe_response(response: Any) -> None:
            request = response.request
            if getattr(request, "resource_type", "") not in {"xhr", "fetch"}:
                return
            response_url = response.url
            parsed_response = urlsplit(response_url)
            parsed_origin = urlsplit(url)
            if (
                parsed_response.scheme.casefold() != parsed_origin.scheme.casefold()
                or parsed_response.netloc.casefold() != parsed_origin.netloc.casefold()
            ):
                return
            content_type = response.headers.get("content-type", "").casefold()
            if "json" not in content_type:
                return
            try:
                content_length = int(response.headers.get("content-length", "0"))
            except ValueError:
                return
            if not 0 < content_length <= _MAX_BROWSER_JSON_RESPONSE_BYTES:
                return
            try:
                body = response.body()
            except PlaywrightError:
                return
            if len(body) <= _MAX_BROWSER_JSON_RESPONSE_BYTES:
                self._browser_json_responses.append(
                    (response_url, body.decode("utf-8", errors="replace"))
                )

        try:
            page.route("**/*", guard_route)
            register_response_handler = getattr(page, "on", None)
            if callable(register_response_handler):
                register_response_handler("response", observe_response)
            try:
                remaining = request_deadline - time.monotonic()
                if remaining <= 0:
                    raise NetworkError(
                        f"Browser request exceeded its time budget for {url}"
                    )
                response = page.goto(
                    url,
                    timeout=max(1, int(min(self.timeout, remaining) * 1000)),
                    wait_until=wait_until,
                )
            except PlaywrightError as exc:
                if blocked_requests:
                    raise NetworkError(
                        f"Browser navigation blocked unsafe URL: {blocked_requests[-1]}"
                    ) from exc
                if time.monotonic() >= request_deadline:
                    raise NetworkError(
                        f"Browser request exceeded its time budget for {url}"
                    ) from exc
                raise
            final_url = page.url if isinstance(page.url, str) else url
            if request_budget_exceeded:
                raise NetworkError("Browser request budget exceeded")
            self._validate_safe_url(final_url, allowed_hosts, reject_login_path)
            status = getattr(response, "status", None)
            if response is not None and isinstance(status, int) and status >= 400:
                challenged = (
                    status == 403
                    or response.headers.get("cf-mitigated", "").casefold() == "challenge"
                )
                raise HTTPStatusError(
                    status,
                    final_url,
                    waf_blocked=challenged,
                )
            if time.monotonic() >= request_deadline:
                raise NetworkError(f"Browser request exceeded its time budget for {url}")
            page_html = page.content()
            if (
                wait_until == "domcontentloaded"
                and not _is_course_detail_document(final_url)
                and _candidate_detail_link_count(page_html, final_url) < 3
                and _has_dynamic_catalog_signals(page_html, xhr_seen)
            ):
                waited_ms = 0
                while waited_ms < 3500 and time.monotonic() < request_deadline:
                    remaining_ms = int((request_deadline - time.monotonic()) * 1000)
                    if remaining_ms <= 0:
                        break
                    wait_ms = min(200, 3500 - waited_ms, remaining_ms)
                    page.wait_for_timeout(wait_ms)
                    waited_ms += wait_ms
                    page_html = page.content()
                    if _candidate_detail_link_count(page_html, final_url) >= 3:
                        break
            if time.monotonic() >= request_deadline:
                raise NetworkError(f"Browser request exceeded its time budget for {url}")
            lowered_html = page_html[:4096].casefold()
            if (
                "just a moment" in lowered_html
                or "attention required!" in lowered_html
                or "cf-mitigated" in lowered_html
            ):
                raise WAFChallengeError(final_url)
            yield page
        finally:
            page.close()

    def get(
        self,
        url: str,
        render: bool | None = None,
        headers: dict[str, str] | None = None,
        expected_format: ExpectedFormat | None = None,
        retries: int = 1,
        max_bytes: int | None = None,
        allowed_hosts: Collection[str] | None = None,
        reject_login_path: bool = False,
        resource_hosts: Collection[str] | None = None,
        **kwargs: Any,
    ) -> str:
        byte_limit = self.max_response_bytes if max_bytes is None else max_bytes
        use_render = self.render if render is None else render
        if use_render:
            with self.open_page(
                url,
                allowed_hosts=allowed_hosts,
                reject_login_path=reject_login_path,
                resource_hosts=resource_hosts,
            ) as page:
                body = page.content()
                if len(body.encode("utf-8")) > byte_limit:
                    raise UpstreamFormatError(
                        f"Response exceeded the {byte_limit}-byte limit from {page.url}"
                    )
                return body

        return self._get_http_response(
            url,
            headers,
            expected_format=expected_format,
            retries=retries,
            max_bytes=byte_limit,
            allowed_hosts=allowed_hosts,
            reject_login_path=reject_login_path,
            **kwargs,
        ).text

    def get_bytes(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        expected_format: ExpectedFormat | None = None,
        retries: int = 1,
        max_bytes: int | None = None,
        allowed_hosts: Collection[str] | None = None,
        reject_login_path: bool = False,
        **kwargs: Any,
    ) -> bytes:
        """Fetch response bytes using the shared HTTP client and request policy."""
        byte_limit = self.max_response_bytes if max_bytes is None else max_bytes
        return self._get_http_response(
            url,
            headers,
            expected_format=expected_format,
            retries=retries,
            max_bytes=byte_limit,
            allowed_hosts=allowed_hosts,
            reject_login_path=reject_login_path,
            **kwargs,
        ).content

    def get_response(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        expected_format: ExpectedFormat | None = None,
        retries: int = 0,
        max_bytes: int | None = None,
        allowed_hosts: Collection[str] | None = None,
        reject_login_path: bool = False,
        allow_not_modified: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        """Return a bounded HTTP response, including its validated final URL."""
        byte_limit = self.max_response_bytes if max_bytes is None else max_bytes
        if allow_not_modified:
            return self._get_http_response(
                url,
                headers,
                expected_format=expected_format,
                retries=retries,
                max_bytes=byte_limit,
                allowed_hosts=allowed_hosts,
                reject_login_path=reject_login_path,
                allow_not_modified=True,
                **kwargs,
            )
        return self._get_http_response(
            url,
            headers,
            expected_format=expected_format,
            retries=retries,
            max_bytes=byte_limit,
            allowed_hosts=allowed_hosts,
            reject_login_path=reject_login_path,
            **kwargs,
        )

    def _get_http_response(
        self,
        url: str,
        headers: dict[str, str] | None,
        expected_format: ExpectedFormat | None = None,
        retries: int = 1,
        max_bytes: int | None = None,
        allowed_hosts: Collection[str] | None = None,
        reject_login_path: bool = False,
        allow_not_modified: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        max_bytes = self.max_response_bytes if max_bytes is None else max_bytes
        merged_headers = {**self.headers, **(headers or {})}
        attempt_limit = min(max(0, retries), MAX_RETRIES)
        deadline = self._request_deadline()
        for attempt in range(attempt_limit + 1):
            if time.monotonic() >= deadline:
                raise NetworkError(f"Request exceeded its time budget for {url}")
            request_url = url
            try:
                if self._client is None:
                    transport = self._new_pinned_transport()
                    with httpx.Client(
                        headers=merged_headers,
                        timeout=self.timeout,
                        follow_redirects=False,
                        trust_env=False,
                        transport=transport,
                    ) as client:
                        response = self._request_limited(
                            client,
                            request_url,
                            merged_headers,
                            max_bytes,
                            allowed_hosts,
                            reject_login_path,
                            kwargs,
                            deadline,
                        )
                else:
                    response = self._request_limited(
                        self._client,
                        request_url,
                        merged_headers,
                        max_bytes,
                        allowed_hosts,
                        reject_login_path,
                        kwargs,
                        deadline,
                    )
            except httpx.RequestError as exc:
                if time.monotonic() >= deadline:
                    raise NetworkError(f"Request exceeded its time budget for {url}") from exc
                if attempt < attempt_limit:
                    delay = 0.25 * (2**attempt)
                    if delay < deadline - time.monotonic():
                        time.sleep(delay)
                        continue
                raise NetworkError(f"Request failed for {url}: {exc}") from exc
            finally:
                if self._client is None:
                    self._http_transport = None

            challenge = ResponseGuard.is_waf_challenge(response)
            retryable = response.status_code == 429 or 500 <= response.status_code <= 599
            if retryable and not challenge and attempt < attempt_limit:
                delay = 0.25 * (2**attempt)
                retry_after = response.headers.get("retry-after")
                if response.status_code in {429, 503} and retry_after is not None:
                    parsed_delay = self._parse_retry_after(retry_after)
                    if parsed_delay is not None:
                        remaining = deadline - time.monotonic()
                        if (
                            parsed_delay <= _MAX_RETRY_AFTER_SECONDS
                            and parsed_delay < remaining
                        ):
                            delay = parsed_delay
                        else:
                            delay = -1.0
                if delay >= 0 and delay < deadline - time.monotonic():
                    time.sleep(delay)
                    continue
            if allow_not_modified:
                ResponseGuard.validate(
                    response,
                    expected_format=expected_format,
                    allow_not_modified=True,
                )
            else:
                ResponseGuard.validate(response, expected_format=expected_format)
            return response

        raise NetworkError(f"Request failed for {url}")

    @staticmethod
    def _parse_retry_after(value: str) -> float | None:
        try:
            seconds = int(value.strip())
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())
        return float(seconds) if seconds >= 0 else None

    def _request_limited(
        self,
        client: httpx.Client,
        url: str,
        headers: dict[str, str],
        max_bytes: int,
        allowed_hosts: Collection[str] | None,
        reject_login_path: bool,
        kwargs: dict[str, Any],
        deadline: float,
    ) -> httpx.Response:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")

        current_url = url
        redirect_history: list[httpx.Response] = []
        for redirect_count in range(self.max_redirects + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetworkError(f"Request exceeded its time budget for {url}")
            self._validate_safe_url(current_url, allowed_hosts, reject_login_path)
            if redirect_count == 0:
                self._wait_for_courtesy_delay(deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetworkError(f"Request exceeded its time budget for {url}")
            request_kwargs = {**kwargs, "timeout": min(self.timeout, remaining)}
            with client.stream(
                "GET",
                current_url,
                headers=headers,
                follow_redirects=False,
                **request_kwargs,
            ) as response:
                self._validate_safe_url(
                    str(response.url),
                    allowed_hosts,
                    reject_login_path,
                )
                if response.status_code in {301, 302, 303, 307, 308} and config.FOLLOW_REDIRECTS:
                    location = response.headers.get("location")
                    if not location:
                        break
                    if redirect_count == self.max_redirects:
                        raise NetworkError(f"Too many redirects while requesting {url}")
                    redirect_history.append(
                        httpx.Response(
                            status_code=response.status_code,
                            headers=dict(response.headers),
                            request=response.request,
                        )
                    )
                    current_url = urljoin(str(response.url), location)
                    self._validate_safe_url(current_url, allowed_hosts, reject_login_path)
                    continue

                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        if int(content_length) > max_bytes:
                            raise UpstreamFormatError(
                                f"Response exceeded the {max_bytes}-byte limit from {response.url}"
                            )
                    except ValueError as exc:
                        raise UpstreamFormatError(
                            f"Invalid Content-Length from {response.url}"
                        ) from exc

                content = bytearray()
                for chunk in response.iter_bytes(chunk_size=min(8192, max_bytes + 1)):
                    if time.monotonic() >= deadline:
                        raise NetworkError(f"Request exceeded its time budget for {url}")
                    if len(content) + len(chunk) > max_bytes:
                        raise UpstreamFormatError(
                            f"Response exceeded the {max_bytes}-byte limit from {response.url}"
                        )
                    content.extend(chunk)
                if time.monotonic() >= deadline:
                    raise NetworkError(f"Request exceeded its time budget for {url}")
                response_headers = dict(response.headers)
                response_headers.pop("content-encoding", None)
                response_headers["content-length"] = str(len(content))
                return httpx.Response(
                    status_code=response.status_code,
                    headers=response_headers,
                    content=bytes(content),
                    request=response.request,
                    history=redirect_history,
                )

        raise NetworkError(f"Could not follow redirect while requesting {url}")

    @staticmethod
    def validate_safe_url(
        url: str,
        allowed_hosts: Collection[str] | None = None,
        reject_login_path: bool = False,
    ) -> None:
        Crawler._validate_url(url, allowed_hosts, reject_login_path)

    def _validate_safe_url(
        self,
        url: str,
        allowed_hosts: Collection[str] | None = None,
        reject_login_path: bool = False,
    ) -> None:
        addresses = Crawler._validate_url(
            url,
            allowed_hosts,
            reject_login_path,
            None if self.revalidate_dns else self._validated_public_hosts,
        )
        host = _normalize_hostname(urlsplit(url).hostname or "")
        self._validated_public_hosts[host] = addresses
        if self._http_transport is not None:
            self._http_transport.set_pins(host, addresses)

    def _new_pinned_transport(self) -> _PinnedHTTPTransport:
        transport = _PinnedHTTPTransport()
        for host, addresses in self._validated_public_hosts.items():
            transport.set_pins(host, addresses)
        self._http_transport = transport
        return transport

    def _browser_pins_for(
        self,
        url: str,
        allowed_hosts: Collection[str] | None,
    ) -> dict[str, tuple[str, ...]]:
        requested_host = _normalize_hostname(urlsplit(url).hostname or "")
        pins = {requested_host: self._validated_public_hosts[requested_host]}
        for allowed_host in allowed_hosts or ():
            normalized = _normalize_hostname(allowed_host)
            if normalized in pins:
                continue
            try:
                addresses = Crawler._validate_url(
                    f"https://{allowed_host}/",
                    allowed_hosts,
                    False,
                    self._validated_public_hosts if not self.revalidate_dns else None,
                )
            except NetworkError:
                logger.warning(
                    "Browser host %s could not be pinned and will be blocked",
                    allowed_host,
                )
                continue
            self._validated_public_hosts[normalized] = addresses
            pins[normalized] = addresses
        return pins

    @staticmethod
    def _validate_url(
        url: str,
        allowed_hosts: Collection[str] | None,
        reject_login_path: bool,
        validated_public_hosts: dict[str, tuple[str, ...]] | None = None,
    ) -> tuple[str, ...]:
        try:
            parsed = urlsplit(url)
            host = _normalize_hostname(parsed.hostname or "")
            port = parsed.port
        except ValueError as exc:
            raise NetworkError(f"Invalid URL: {url}") from exc

        if parsed.scheme.casefold() != "https" or not host:
            raise NetworkError(f"Only absolute HTTPS URLs are allowed: {url}")
        if parsed.username is not None or parsed.password is not None:
            raise NetworkError(f"Credentials in URLs are not allowed: {url}")
        if port not in {None, 443}:
            raise NetworkError(f"Non-standard HTTPS ports are not allowed: {url}")
        if host == "localhost" or host.endswith((".localhost", ".local")):
            raise NetworkError(f"Local destinations are not allowed: {url}")
        try:
            address = ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise NetworkError(f"Non-public IP destinations are not allowed: {url}")

        if allowed_hosts is not None:
            permitted = {_normalize_hostname(entry) for entry in allowed_hosts}
            if not any(
                host == allowed or host.endswith(f".{allowed}")
                for allowed in permitted
            ):
                raise NetworkError(f"URL host is not allowed: {host}")
        addresses: tuple[str, ...]
        if address is not None:
            addresses = (str(address),)
        elif validated_public_hosts is not None and host in validated_public_hosts:
            addresses = validated_public_hosts[host]
        else:
            try:
                records = socket.getaddrinfo(
                    host,
                    port or 443,
                    type=socket.SOCK_STREAM,
                )
            except socket.gaierror as exc:
                raise NetworkError(f"Could not resolve URL host: {host}") from exc
            resolved_addresses: list[str] = []
            for entry in records:
                resolved_host_value = entry[4][0]
                if not isinstance(resolved_host_value, str):
                    raise NetworkError(
                        f"Host resolution returned an invalid IP address: {host}"
                    )
                resolved_host = resolved_host_value.split("%", 1)[0]
                try:
                    resolved_address = ipaddress.ip_address(resolved_host)
                except ValueError as exc:
                    raise NetworkError(
                        f"Host resolution returned an invalid IP address: {host}"
                    ) from exc
                if not resolved_address.is_global:
                    raise NetworkError(
                        f"URL host resolves to a non-public IP address: {host}"
                    )
                normalized_address = str(resolved_address)
                if normalized_address not in resolved_addresses:
                    resolved_addresses.append(normalized_address)
            addresses = tuple(resolved_addresses)
            if not addresses:
                raise NetworkError(f"URL host has no public IP addresses: {host}")
            if validated_public_hosts is not None:
                validated_public_hosts[host] = addresses
        if reject_login_path and any(
            segment.casefold() in _LOGIN_SEGMENTS
            for segment in parsed.path.split("/")
        ):
            raise NetworkError(f"Login URLs are not allowed: {url}")
        return addresses


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class ResponseGuard:
    """Validate HTTP status and prevent HTML error pages from masquerading as data."""

    @staticmethod
    def is_waf_challenge(response: httpx.Response) -> bool:
        if response.headers.get("cf-mitigated", "").casefold() == "challenge":
            return True
        body = response.text[:4096].casefold()
        return (
            "just a moment" in body
            or "attention required!" in body
            or "cf-mitigated" in body
        )

    @staticmethod
    def validate(
        response: httpx.Response,
        *,
        expected_format: ExpectedFormat | None = None,
        allow_not_modified: bool = False,
    ) -> None:
        status = response.status_code
        if allow_not_modified and status == 304:
            return
        challenge = ResponseGuard.is_waf_challenge(response)
        if challenge and status < 400:
            raise WAFChallengeError(str(response.url))
        if status >= 400 or 300 <= status < 400:
            raise HTTPStatusError(
                status,
                str(response.url),
                waf_blocked=challenge,
            )

        if expected_format not in {"json", "xml"}:
            return

        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().casefold()
        body = response.content.lstrip().lower()
        html_body = (
            body.startswith(b"<!doctype html")
            or body.startswith(b"<html")
        )
        if content_type == "text/html" or html_body:
            raise UpstreamFormatError(
                f"Expected {expected_format.upper()} from {response.url}, received HTML"
            )


def _is_non_html_asset(url: str) -> bool:
    path = urlsplit(url).path.casefold()
    return any(path.endswith(extension) for extension in _NON_HTML_EXTENSIONS)


def crawl_site(
    start_url: str,
    max_pages: int = 100,
    render: bool = False,
    limit: int = 0,
) -> list[Course]:
    """Crawl a site breadth-first, accepting only structured Course records."""
    from core.parser import Parser, parse_course_page

    queue = collections.deque([start_url])
    visited = {start_url}
    courses: list[Course] = []
    pages_crawled = 0
    start_host = urlsplit(start_url).hostname
    allowed_hosts = [start_host] if start_host else []

    with Crawler(render=render) as crawler:
        while queue and pages_crawled < max_pages:
            url = queue.popleft()
            try:
                logger.info("Crawling %s", url)
                html = crawler.get(
                    url,
                    render=render,
                    allowed_hosts=allowed_hosts,
                    reject_login_path=True,
                )
            except NetworkError as exc:
                logger.error("%s", exc)
                continue

            pages_crawled += 1
            course = parse_course_page(html, url, allow_dom_fallback=False)
            if course is not None:
                courses.append(course)
                if limit > 0 and len(courses) >= limit:
                    break

            soup = Parser.parse_html(html)
            for link in Parser.extract_internal_links(soup, url):
                if link in visited or _is_non_html_asset(link):
                    continue
                visited.add(link)
                queue.append(link)
    return courses
