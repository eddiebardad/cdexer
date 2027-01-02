"""OpenLearn free-course catalog provider."""

from __future__ import annotations

import base64
import gzip
import io
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any, ClassVar

from bs4 import BeautifulSoup
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page
from pydantic import ValidationError

from core.crawler import MAX_RESPONSE_BYTES, Crawler
from core.exceptions import (
    HTTPStatusError,
    NetworkError,
    ParsingError,
    WAFChallengeError,
)
from core.extractor import (
    detect_access_type,
    detect_access_type_from_html,
    extract_course_candidates,
    extract_open_graph_metadata,
    get_parsed_html,
)
from core.http_cache import ConditionalHttpCache
from core.manifest import resolve_provider_access_type
from core.quality import is_placeholder_course_title
from schemas.models import AccessType, Course
from utils.logger import get_logger

from .base import ProviderBase

logger = get_logger(__name__)
_DEFAULT_OPENLEARN_CRAWLER = Crawler
_DEFAULT_OPENLEARN_CRAWLER_GET = Crawler.get
_DEFAULT_OPENLEARN_CRAWLER_GET_RESPONSE = Crawler.get_response

_BROWSER_FETCH_SCRIPT = """async ({url, timeoutMs, maxBytes}) => {
  const controller = new AbortController();
  let reader;
  const timeoutId = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, {
      credentials: "include",
      signal: controller.signal
    });
    const headers = {};
    for (const name of ["cf-mitigated", "content-type", "location"]) {
      const value = response.headers.get(name);
      if (value) headers[name] = value;
    }
    const contentLength = Number(response.headers.get("content-length"));
    if (Number.isFinite(contentLength) && contentLength > maxBytes) {
      controller.abort();
      return {
        status: response.status,
        headers,
        finalUrl: response.url,
        error: "response_too_large"
      };
    }

    reader = response.body ? response.body.getReader() : null;
    const chunks = [];
    let totalBytes = 0;
    if (reader) {
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        totalBytes += value.byteLength;
        if (totalBytes > maxBytes) {
          controller.abort();
          return {
            status: response.status,
            headers,
            finalUrl: response.url,
            error: "response_too_large"
          };
        }
        chunks.push(value);
      }
    }

    const bytes = new Uint8Array(totalBytes);
    let offset = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, offset);
      offset += chunk.byteLength;
    }
    if (bytes[0] === 31 && bytes[1] === 139) {
      let binary = "";
      for (let offset = 0; offset < bytes.length; offset += 32768) {
        binary += String.fromCharCode(...bytes.subarray(offset, offset + 32768));
      }
      return {
        status: response.status,
        headers,
        finalUrl: response.url,
        body_base64: btoa(binary)
      };
    }
    return {
      status: response.status,
      headers,
      finalUrl: response.url,
      body: new TextDecoder("utf-8").decode(bytes)
    };
  } catch (error) {
    return {
      status: 0,
      headers: {},
      finalUrl: url,
      error: controller.signal.aborted ? "timeout" : "request_failed",
      message: String(error)
    };
  } finally {
    clearTimeout(timeoutId);
    if (reader) reader.releaseLock();
  }
}"""


class OpenLearnProvider(ProviderBase):
    provider_name = "OpenLearn (The Open University)"
    provider_id = "openlearn"
    provider_aliases: ClassVar[tuple[str, ...]] = ("openlearn", "open_learn", "OpenLearn")
    default_url = "https://www.open.edu/openlearn/free-courses/full-catalogue"
    allowed_hosts: ClassVar[tuple[str, ...]] = ("open.edu", "www.open.edu")
    course_sitemap_url = (
        "https://www.open.edu/openlearn/pluginfile.php/1/local_ocwsitemap/"
        "sitemap/0/courses_sitemap.xml.gz"
    )
    sitemap_index_url = (
        "https://www.open.edu/openlearn/pluginfile.php/1/local_ocwsitemap/"
        "sitemap/0/sitemap.xml"
    )
    _reserved_segments: ClassVar[set[str]] = {
        "about-openlearn",
        "badged-courses",
        "free-courses",
        "local",
        "podcasts",
        "profiles",
        "search-results",
        "subject-information",
        "study-skills",
        "theme",
        "work-skills",
    }

    @classmethod
    def can_handle(cls, url: str) -> bool:
        parsed = urllib.parse.urlsplit(url)
        hostname = (parsed.hostname or "").casefold()
        return hostname in {"open.edu", "www.open.edu"} and (
            parsed.path == "/openlearn" or parsed.path.startswith("/openlearn/")
        )

    @classmethod
    def _is_course_url(cls, url: str) -> bool:
        parsed = urllib.parse.urlsplit(url)
        if not cls.can_handle(url) or parsed.path.lower().endswith(
            (".xml", ".xml.gz", ".php")
        ):
            return False

        path = re.sub(r"/content-section-[^/]+/?$", "", parsed.path.rstrip("/"))
        parts = path.strip("/").split("/")
        if len(parts) < 3 or parts[0].casefold() != "openlearn":
            return False
        if any(part.casefold() in cls._reserved_segments for part in parts[1:]):
            return False
        return not any(part.casefold().startswith("content-section-") for part in parts)

    @staticmethod
    def _parse_sitemap_xml(
        payload: bytes,
        source_url: str | None = None,
    ) -> ET.Element:
        if len(payload) > MAX_RESPONSE_BYTES:
            raise ParsingError(
                f"OpenLearn sitemap exceeded {MAX_RESPONSE_BYTES} downloaded bytes"
            )
        if payload.startswith(b"\x1f\x8b"):
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(payload)) as compressed:
                    payload = compressed.read(MAX_RESPONSE_BYTES + 1)
                if len(payload) > MAX_RESPONSE_BYTES:
                    raise ParsingError(
                        f"OpenLearn sitemap exceeded {MAX_RESPONSE_BYTES} bytes after decompression"
                    )
            except (OSError, EOFError) as exc:
                raise ParsingError(f"OpenLearn returned invalid gzip sitemap: {exc}") from exc
        response_text = payload[:4096].decode("utf-8", errors="ignore").casefold()
        if "just a moment" in response_text or "cf-mitigated" in response_text:
            raise WAFChallengeError(source_url or "https://www.open.edu")
        try:
            return ET.fromstring(payload)
        except (ET.ParseError, DefusedXmlException) as exc:
            raise ParsingError(f"OpenLearn returned invalid sitemap XML: {exc}") from exc

    @staticmethod
    def _locations(root: ET.Element) -> list[str]:
        return [
            (element.text or "").strip()
            for element in root.iter()
            if element.tag.rsplit("}", 1)[-1].casefold() == "loc" and element.text
        ]

    @staticmethod
    def _url_entries(root: ET.Element) -> list[tuple[str, str | None]]:
        entries: list[tuple[str, str | None]] = []
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1].casefold() != "url":
                continue
            location: str | None = None
            lastmod: str | None = None
            for child in element:
                child_name = child.tag.rsplit("}", 1)[-1].casefold()
                if child_name == "loc":
                    location = (child.text or "").strip()
                elif child_name == "lastmod":
                    lastmod = (child.text or "").strip()
            if location:
                entries.append((location, lastmod))
        return entries

    @classmethod
    def _course_urls_from_sitemap(
        cls,
        crawler: Crawler,
        sitemap_url: str,
        since: str | None = None,
        skip_urls: set[str] | None = None,
    ) -> list[str]:
        root = cls._parse_sitemap_xml(
            crawler.get_bytes(
                sitemap_url,
                expected_format="xml",
                retries=0,
                allowed_hosts=cls.allowed_hosts,
            ),
            sitemap_url,
        )
        root_name = root.tag.rsplit("}", 1)[-1].casefold()

        if root_name == "sitemapindex":
            course_sitemap = next(
                (
                    location
                    for location in cls._locations(root)
                    if "courses_sitemap" in urllib.parse.urlsplit(location).path.casefold()
                    and cls.can_handle(location)
                ),
                None,
            )
            if course_sitemap is None:
                return []
            root = cls._parse_sitemap_xml(
                crawler.get_bytes(
                    course_sitemap,
                    expected_format="xml",
                    retries=0,
                    allowed_hosts=cls.allowed_hosts,
                ),
                course_sitemap,
            )
            root_name = root.tag.rsplit("}", 1)[-1].casefold()

        if root_name != "urlset":
            raise ParsingError(f"Unexpected OpenLearn sitemap root element: {root_name}")

        return cls._filter_course_entries(
            cls._url_entries(root),
            since=since,
            skip_urls=skip_urls,
        )

    @classmethod
    def _filter_course_entries(
        cls,
        entries: list[tuple[str, str | None]],
        *,
        since: str | None,
        skip_urls: set[str] | None,
    ) -> list[str]:
        urls: list[str] = []
        seen: set[str] = set()
        skipped = skip_urls or set()
        for location, lastmod in entries:
            parsed = urllib.parse.urlsplit(location)
            clean_url = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, "", "")
            )
            if (
                cls._is_course_url(clean_url)
                and clean_url not in seen
                and clean_url not in skipped
                and not cls._is_lastmod_before(lastmod, since)
            ):
                seen.add(clean_url)
                urls.append(clean_url)
                if len(urls) >= 50_000:
                    break
        return urls

    @staticmethod
    def _browser_challenge(
        status: int,
        headers: dict[str, str],
        body: bytes,
    ) -> bool:
        if headers.get("cf-mitigated", "").casefold() == "challenge":
            return True
        text = body[:4096].decode("utf-8", errors="ignore").casefold()
        return any(
            signature in text
            for signature in (
                "just a moment",
                "attention required!",
                "cf-mitigated",
                "captcha",
                "verify you are human",
            )
        )

    @classmethod
    def _browser_fetch(
        cls,
        crawler: Crawler,
        page: Page,
        url: str,
    ) -> tuple[int, dict[str, str], bytes]:
        validate_safe_url = getattr(
            crawler,
            "_validate_safe_url",
            getattr(crawler, "validate_safe_url", Crawler.validate_safe_url),
        )
        validate_safe_url(url, cls.allowed_hosts, reject_login_path=True)
        timeout_ms = max(1, int(float(getattr(crawler, "timeout", 25.0)) * 1000))
        for attempt in range(2):
            crawler._wait_for_courtesy_delay()
            try:
                result = page.evaluate(
                    _BROWSER_FETCH_SCRIPT,
                    {
                        "url": url,
                        "timeoutMs": timeout_ms,
                        "maxBytes": MAX_RESPONSE_BYTES,
                    },
                )
            except PlaywrightError as exc:
                if attempt == 0:
                    continue
                raise NetworkError(f"OpenLearn browser request failed for {url}: {exc}") from exc
            if not isinstance(result, dict):
                raise ParsingError(f"Invalid browser response while requesting {url}")
            status = result.get("status")
            headers = result.get("headers")
            if not isinstance(status, int) or not isinstance(headers, dict):
                raise ParsingError(f"Invalid browser response metadata for {url}")
            final_url = result.get("finalUrl")
            if final_url is not None:
                if not isinstance(final_url, str):
                    raise ParsingError(f"Invalid final browser URL for {url}")
                validate_safe_url(
                    final_url,
                    cls.allowed_hosts,
                    reject_login_path=True,
                )
            if result.get("error") == "response_too_large":
                raise ParsingError(f"OpenLearn browser response exceeded 64 MiB from {url}")
            if result.get("error"):
                error = result.get("error")
                if error == "timeout":
                    raise NetworkError(f"OpenLearn browser request timed out for {url}")
                raise NetworkError(
                    f"OpenLearn browser request failed for {url}: {result.get('message', error)}"
                )
            if status == 429 or 500 <= status <= 599:
                if attempt == 0:
                    continue
            body = cls._browser_fetch_bytes(result, url)
            normalized_headers = {
                str(key).casefold(): str(value)
                for key, value in headers.items()
            }
            return status, normalized_headers, body
        raise NetworkError(f"OpenLearn browser request failed for {url}")

    @staticmethod
    def _browser_fetch_bytes(result: dict[str, Any], url: str) -> bytes:
        encoded = result.get("body_base64")
        text = result.get("body")
        if isinstance(encoded, str):
            if len(encoded) > 4 * ((MAX_RESPONSE_BYTES + 2) // 3):
                raise ParsingError(f"OpenLearn browser response exceeded 64 MiB from {url}")
            try:
                body = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise ParsingError(f"Invalid base64 browser response from {url}") from exc
        elif isinstance(text, str):
            if len(text) > MAX_RESPONSE_BYTES:
                raise ParsingError(f"OpenLearn browser response exceeded 64 MiB from {url}")
            body = text.encode("utf-8")
        else:
            raise ParsingError(f"Missing browser response body from {url}")
        if len(body) > MAX_RESPONSE_BYTES:
            raise ParsingError(f"OpenLearn browser response exceeded 64 MiB from {url}")
        return body

    @classmethod
    def _browser_response_body(
        cls,
        url: str,
        status: int,
        headers: dict[str, str],
        body: bytes,
    ) -> bytes:
        if cls._browser_challenge(status, headers, body):
            raise WAFChallengeError(url)
        if status >= 400:
            raise HTTPStatusError(status, url)
        return body

    def _browser_sitemap_course_urls(
        self,
        crawler: Crawler,
        page: Page,
        since: str | None,
        skip_urls: set[str] | None,
    ) -> list[str]:
        robots_url = "https://www.open.edu/robots.txt"
        sitemap_urls: list[str] = []
        try:
            status, headers, body = self._browser_fetch(crawler, page, robots_url)
            body = self._browser_response_body(robots_url, status, headers, body)
            sitemap_urls = [
                line.split(":", 1)[1].strip()
                for line in body.decode("utf-8", errors="replace").splitlines()
                if line.casefold().startswith("sitemap:")
            ]
        except WAFChallengeError:
            raise
        except (HTTPStatusError, NetworkError, ParsingError) as exc:
            logger.warning("Could not read OpenLearn robots.txt in browser: %s", exc)

        if not sitemap_urls:
            sitemap_urls = [self.sitemap_index_url, self.course_sitemap_url]

        for sitemap_url in sitemap_urls:
            if not self.can_handle(sitemap_url):
                continue
            try:
                status, headers, payload = self._browser_fetch(crawler, page, sitemap_url)
                payload = self._browser_response_body(sitemap_url, status, headers, payload)
                root = self._parse_sitemap_xml(payload, sitemap_url)
                root_name = root.tag.rsplit("}", 1)[-1].casefold()
                if root_name == "urlset":
                    urls = self._filter_course_entries(
                        self._url_entries(root),
                        since=since,
                        skip_urls=skip_urls,
                    )
                    if urls:
                        return urls
                    continue
                if root_name != "sitemapindex":
                    raise ParsingError(f"Unexpected OpenLearn sitemap root element: {root_name}")

                course_sitemaps = [
                    location
                    for location in self._locations(root)
                    if "courses_sitemap" in urllib.parse.urlsplit(location).path.casefold()
                    and self.can_handle(location)
                ]
                for course_sitemap in course_sitemaps:
                    status, headers, payload = self._browser_fetch(
                        crawler,
                        page,
                        course_sitemap,
                    )
                    payload = self._browser_response_body(
                        course_sitemap,
                        status,
                        headers,
                        payload,
                    )
                    course_root = self._parse_sitemap_xml(payload, course_sitemap)
                    if course_root.tag.rsplit("}", 1)[-1].casefold() != "urlset":
                        raise ParsingError("OpenLearn course sitemap did not contain a urlset")
                    urls = self._filter_course_entries(
                        self._url_entries(course_root),
                        since=since,
                        skip_urls=skip_urls,
                    )
                    if urls:
                        return urls
            except WAFChallengeError:
                raise
            except (HTTPStatusError, NetworkError, ParsingError, OSError, EOFError) as exc:
                logger.warning("Could not read OpenLearn sitemap %s in browser: %s", sitemap_url, exc)
        return []

    def _iter_browser_catalog_urls(
        self,
        crawler: Crawler,
        page: Page,
        catalog_url: str,
    ) -> Iterator[str]:
        current_url = catalog_url
        visited_pages: set[str] = set()
        seen_courses: set[str] = set()
        for _ in range(100):
            if current_url in visited_pages:
                return
            visited_pages.add(current_url)
            status, headers, body = self._browser_fetch(crawler, page, current_url)
            body = self._browser_response_body(current_url, status, headers, body)
            html = body.decode("utf-8", errors="replace")
            course_urls = self._catalog_course_urls(html, current_url)
            for course_url in course_urls:
                if course_url not in seen_courses:
                    seen_courses.add(course_url)
                    yield course_url
                    if len(seen_courses) >= 50_000:
                        return

            soup = BeautifulSoup(html, "html.parser")
            next_url = None
            for anchor in soup.find_all("a", href=True):
                label = anchor.get_text(" ", strip=True).casefold()
                rel = anchor.get("rel")
                if (
                    label.startswith("next")
                    or (
                        isinstance(rel, list)
                        and any(str(value).casefold() == "next" for value in rel)
                    )
                ):
                    candidate = urllib.parse.urljoin(current_url, str(anchor["href"]))
                    if self.can_handle(candidate):
                        next_url = candidate
                        break
            if next_url is None:
                return
            current_url = next_url

    def _iter_browser_courses(
        self,
        crawler: Crawler,
        page: Page,
        course_urls: Iterator[str],
        *,
        limit: int,
        skip_urls: set[str] | None,
    ) -> Iterator[Course]:
        emitted = 0
        consecutive_403 = 0
        self.url_error_count = 0
        self.enumeration_complete = True
        for course_url in course_urls:
            if course_url in (skip_urls or set()):
                continue
            try:
                status, headers, html = self._browser_fetch(crawler, page, course_url)
                if self._browser_challenge(status, headers, html):
                    self.enumeration_complete = False
                    raise WAFChallengeError(course_url)
                if status >= 400:
                    self.url_error_count += 1
                    if status == 403:
                        consecutive_403 += 1
                        logger.warning("OpenLearn browser skipped URL %s: HTTP 403", course_url)
                        if consecutive_403 >= 3:
                            self.enumeration_complete = False
                            raise WAFChallengeError(course_url)
                    else:
                        consecutive_403 = 0
                        logger.warning(
                            "OpenLearn browser skipped URL %s: HTTP %s",
                            course_url,
                            status,
                        )
                    continue
            except WAFChallengeError:
                self.enumeration_complete = False
                raise
            except (NetworkError, HTTPStatusError, ParsingError) as exc:
                self.url_error_count += 1
                consecutive_403 = 0
                logger.warning("OpenLearn browser skipped URL %s: %s", course_url, exc)
                continue

            consecutive_403 = 0
            course = self._course_from_page(html.decode("utf-8", errors="replace"), course_url)
            if course is None:
                continue
            yield course
            emitted += 1
            if emitted % 25 == 0:
                logger.info("OpenLearn browser progress: %d courses emitted", emitted)
            if limit > 0 and emitted >= limit:
                return

    def _scrape_browser_strategy(
        self,
        url: str,
        *,
        limit: int,
        since: str | None,
        skip_urls: set[str] | None,
    ) -> Iterator[Course]:
        self.url_error_count = 0
        self.enumeration_complete = True
        start_url = (
            self.default_url
            if not self._is_course_url(url)
            else url
        )
        with Crawler(render=True) as crawler:
            with crawler.open_page(
                start_url,
                allowed_hosts=self.allowed_hosts,
                reject_login_path=True,
            ) as page:
                if self._is_course_url(start_url):
                    course_urls: Iterator[str] = iter([start_url])
                else:
                    sitemap_urls = self._browser_sitemap_course_urls(
                        crawler,
                        page,
                        since,
                        skip_urls,
                    )
                    course_urls = (
                        iter(sitemap_urls)
                        if sitemap_urls
                        else self._iter_browser_catalog_urls(
                            crawler,
                            page,
                            start_url,
                        )
                    )
                yield from self._iter_browser_courses(
                    crawler,
                    page,
                    course_urls,
                    limit=limit,
                    skip_urls=skip_urls,
                )

    @staticmethod
    def _is_lastmod_before(lastmod: str | None, since: str | None) -> bool:
        if not since or not lastmod:
            return False
        try:
            cutoff = datetime.fromisoformat(since.replace("Z", "+00:00")).date()
        except ValueError:
            try:
                cutoff = date.fromisoformat(since)
            except ValueError as exc:
                raise ValueError("--since must be an ISO-8601 date or datetime") from exc
        try:
            modified = datetime.fromisoformat(lastmod.replace("Z", "+00:00")).date()
        except ValueError:
            try:
                modified = date.fromisoformat(lastmod[:10])
            except ValueError:
                return False
        return modified < cutoff

    @classmethod
    def _sitemap_course_urls(
        cls,
        crawler: Crawler,
        requested_url: str,
        since: str | None = None,
        skip_urls: set[str] | None = None,
    ) -> list[str]:
        requested_path = urllib.parse.urlsplit(requested_url).path.casefold()
        sitemap_urls = (
            [requested_url]
            if requested_path.endswith((".xml", ".xml.gz"))
            else [cls.course_sitemap_url, cls.sitemap_index_url]
        )
        for sitemap_url in sitemap_urls:
            try:
                course_urls = cls._course_urls_from_sitemap(
                    crawler,
                    sitemap_url,
                    since=since,
                    skip_urls=skip_urls,
                )
            except NetworkError as exc:
                logger.warning("Could not read OpenLearn sitemap %s: %s", sitemap_url, exc)
                if (
                    isinstance(exc, HTTPStatusError)
                    and exc.status_code == 403
                ) or "anti-bot challenge" in str(exc):
                    raise
                continue
            except (ParsingError, OSError, EOFError) as exc:
                logger.warning("Could not read OpenLearn sitemap %s: %s", sitemap_url, exc)
                continue
            if course_urls:
                return course_urls
        return []

    @classmethod
    def _catalog_course_urls(cls, html: str, catalog_url: str) -> list[str]:
        soup = BeautifulSoup(html, "html.parser")
        urls: list[str] = []
        seen: set[str] = set()
        for anchor in soup.find_all("a", href=True):
            href = urllib.parse.urljoin(catalog_url, str(anchor["href"]))
            parsed = urllib.parse.urlsplit(href)
            path = re.sub(r"/content-section-[^/]+/?$", "", parsed.path.rstrip("/"))
            clean_url = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, path, "", "")
            )
            if cls._is_course_url(clean_url) and clean_url not in seen:
                seen.add(clean_url)
                urls.append(clean_url)
        return urls

    @staticmethod
    def _catalog_page_url(catalog_url: str, page_number: int) -> str:
        parsed = urllib.parse.urlsplit(catalog_url)
        query = urllib.parse.urlencode({"page": page_number})
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, query, "")
        )

    @staticmethod
    def _text_from_meta(soup: BeautifulSoup, property_name: str) -> str | None:
        meta = soup.find("meta", attrs={"property": property_name})
        if meta is None:
            meta = soup.find("meta", attrs={"name": property_name})
        if meta is None:
            return None
        content = meta.get("content")
        return str(content).strip() if content else None

    @classmethod
    def _subject_signal(
        cls,
        soup: BeautifulSoup,
        url: str,
        title: str,
    ) -> str | None:
        breadcrumb = soup.find(
            "nav",
            attrs={"aria-label": re.compile("breadcrumb", re.IGNORECASE)},
        )
        if breadcrumb:
            parts = [
                part.strip()
                for part in re.split(
                    r"\s*[>›]\s*",
                    breadcrumb.get_text(" > ", strip=True),
                )
                if part.strip()
            ]
            if parts and parts[0].casefold() == "subjects":
                subject = next(
                    (
                        part
                        for part in parts[1:]
                        if part.casefold() not in {"free courses", title.casefold()}
                    ),
                    None,
                )
                if subject:
                    return subject

        parts = urllib.parse.urlsplit(url).path.strip("/").split("/")
        if len(parts) >= 3:
            return parts[1].replace("-", " ")
        return None

    @staticmethod
    def _time_required(text: str) -> str | None:
        match = re.search(
            r"\b(\d+(?:[.,]\d+)?)\s*(hours?|hrs?)\b",
            text,
            flags=re.IGNORECASE,
        )
        if not match:
            return None
        return f"{match.group(1).replace(',', '.')} {match.group(2)}"

    @staticmethod
    def _educational_level(text: str) -> str | None:
        match = re.search(
            r"\bLevel\s*[123]\s*:\s*(Introductory|Intermediate|Advanced)\b",
            text,
            flags=re.IGNORECASE,
        )
        return match.group(1).title() if match else None

    @staticmethod
    def _access_type(text: str) -> AccessType | None:
        return detect_access_type(text)

    @classmethod
    def _course_from_page(cls, html: str, page_url: str) -> Course | None:
        if "hidecourse.php" in page_url.casefold():
            return None
        candidates = extract_course_candidates(html, page_url)
        soup = get_parsed_html(html).soup
        page_text = soup.get_text(" ", strip=True)
        if (
            "this course had been around for some time and there are now some much more topical"
            in page_text.casefold()
        ):
            return None
        detected_access_type = detect_access_type_from_html(html) or cls._access_type(page_text)

        if candidates:
            for candidate in candidates:
                course_values = dict(candidate)
                title = course_values.get("name")
                if isinstance(title, str) and is_placeholder_course_title(title):
                    logger.debug(
                        "OpenLearn skipped placeholder course title=%r url=%s",
                        title,
                        page_url,
                    )
                    continue
                course_values["provider"] = "OpenLearn (The Open University)"
                course_values["access_type"] = resolve_provider_access_type(
                    "openlearn",
                    course_values.get("access_type", detected_access_type),
                )
                course_values.setdefault("is_accessible_for_free", True)
                try:
                    return Course(**course_values)
                except (ValidationError, ValueError) as exc:
                    logger.info("OpenLearn Course metadata rejected for %s: %s", page_url, exc)
            return None

        if not cls._is_course_url(page_url):
            return None

        heading = soup.find("h1")
        if heading is None:
            return None
        heading_text = heading.get_text(" ", strip=True)
        if not heading_text:
            return None

        open_graph = extract_open_graph_metadata(html, page_url)
        title = open_graph.get("og:title") or heading_text
        if is_placeholder_course_title(str(title)):
            logger.debug(
                "OpenLearn skipped placeholder course title=%r url=%s",
                title,
                page_url,
            )
            return None
        description = (
            open_graph.get("og:description")
            or cls._text_from_meta(soup, "og:description")
            or cls._text_from_meta(soup, "description")
        )
        if not description:
            main_content = soup.find(["main", "article"]) or soup.body or soup
            description = next(
                (
                    paragraph.get_text(" ", strip=True)
                    for paragraph in main_content.find_all("p")
                    if len(paragraph.get_text(" ", strip=True)) >= 30
                ),
                None,
            )

        html_element = soup.find("html")
        language = html_element.get("lang") if html_element else None
        if not language:
            language = open_graph.get("og:locale")
        subject = cls._subject_signal(soup, page_url, str(title))
        image = open_graph.get("og:image") or cls._text_from_meta(soup, "og:image")
        values: dict[str, Any] = {
            "name": title,
            "url": page_url,
            "description": description,
            "provider": "OpenLearn (The Open University)",
            "in_language": language,
            "time_required": cls._time_required(page_text),
            "educational_level": cls._educational_level(page_text),
            "category": subject,
            "keywords": [subject] if subject else None,
            "access_type": resolve_provider_access_type(
                "openlearn",
                detected_access_type,
            ),
            "is_accessible_for_free": True,
            "image": image,
        }
        try:
            return Course(**values)
        except (ValidationError, ValueError) as exc:
            logger.info("OpenLearn DOM metadata rejected for %s: %s", page_url, exc)
            return None

    @classmethod
    def _iter_catalog_urls(
        cls,
        crawler: Crawler,
        catalog_url: str,
    ) -> Iterator[str]:
        seen: set[str] = set()
        for page_number in range(100):
            page_url = cls._catalog_page_url(catalog_url, page_number)
            html = crawler.get(
                page_url,
                expected_format="html",
                allowed_hosts=cls.allowed_hosts,
                reject_login_path=True,
            )
            page_course_urls = cls._catalog_course_urls(html, page_url)
            new_urls = [url for url in page_course_urls if url not in seen]
            if not new_urls and page_number > 0:
                return
            seen.update(new_urls)
            yield from new_urls
            if len(seen) >= 50_000:
                return

    def _iter_courses(
        self,
        crawler: Crawler,
        course_urls: Iterator[str],
        *,
        limit: int,
        skip_urls: set[str] | None,
        cache_dir: str | None = None,
    ) -> Iterator[Course]:
        emitted = 0
        consecutive_403 = 0
        self.url_error_count = 0
        self.enumeration_complete = True
        from itertools import islice

        skip_set = skip_urls or set()
        can_parallel_ol = bool(
            getattr(self, "_force_parallel_prefetch", False)
        ) or (
            Crawler is _DEFAULT_OPENLEARN_CRAWLER
            and type(crawler) is _DEFAULT_OPENLEARN_CRAWLER
            and type(crawler).get is _DEFAULT_OPENLEARN_CRAWLER_GET
            and "get" not in crawler.__dict__
            and "PYTEST_CURRENT_TEST" not in os.environ
        )
        ol_crawlers: list[Crawler] = []
        ol_pool: ThreadPoolExecutor | None = None
        ol_http_cache: ConditionalHttpCache | None = (
            ConditionalHttpCache(Path(cache_dir) / "http_cache.sqlite3")
            if (
                isinstance(cache_dir, str)
                and cache_dir.strip()
                and Crawler is _DEFAULT_OPENLEARN_CRAWLER
                and Crawler.get_response is _DEFAULT_OPENLEARN_CRAWLER_GET_RESPONSE
            )
            else None
        )

        def _iter_ol_entries() -> Iterator[
            tuple[str, tuple[str | None, str | None, Exception | None] | None]
        ]:
            nonlocal ol_pool
            filtered_iter = (u for u in course_urls if u not in skip_set)
            if not can_parallel_ol:
                for u in filtered_iter:
                    yield u, None
                return
            first_cap = (
                min(36, max(1, limit - emitted))
                if limit > 0
                else 48
            )
            chunk = list(islice(filtered_iter, first_cap))
            if len(chunk) <= 1:
                for u in chunk:
                    yield u, None
                return
            tls_ol = threading.local()
            olc_lock = threading.Lock()
            pace_lock = threading.Lock()
            next_slot = [0.0]

            def _ol_worker() -> Crawler:
                inst: Crawler | None = getattr(tls_ol, "crawler", None)
                if inst is None:
                    created = Crawler(render=False, delay=0.0)
                    created.__enter__()
                    with olc_lock:
                        ol_crawlers.append(created)
                    tls_ol.crawler = created
                    return created
                return inst

            def _fetch_one_ol(
                target_u: str,
            ) -> tuple[str, str | None, str | None, Exception | None]:
                with pace_lock:
                    now = time.monotonic()
                    wait_s = max(0.0, next_slot[0] - now)
                    next_slot[0] = max(now, next_slot[0]) + 0.09
                if wait_s > 0:
                    time.sleep(wait_s)
                wc = _ol_worker()
                cond_entry = (
                    ol_http_cache.get_entry(target_u)
                    if ol_http_cache is not None
                    else None
                )
                cond_hdrs = (
                    cond_entry.conditional_headers()
                    if cond_entry is not None
                    else {}
                )
                try:
                    resp = wc.get_response(
                        target_u,
                        headers=cond_hdrs or None,
                        expected_format="html",
                        retries=2,
                        allowed_hosts=self.allowed_hosts,
                        reject_login_path=True,
                        allow_not_modified=bool(cond_hdrs),
                    )
                    if (
                        cond_entry is not None
                        and getattr(resp, "status_code", 200) == 304
                    ):
                        if ol_http_cache is not None:
                            ol_http_cache.touch(target_u)
                        return target_u, cond_entry.body, cond_entry.final_url, None
                    fin_u = str(resp.url)
                    if ol_http_cache is not None:
                        ol_http_cache.put_response(
                            target_u,
                            final_url=fin_u,
                            headers=getattr(resp, "headers", {}),
                            body=resp.text,
                        )
                    return target_u, resp.text, fin_u, None
                except Exception as err:
                    return target_u, None, None, err

            ol_pool = ThreadPoolExecutor(max_workers=min(6, len(chunk)))
            while chunk:
                for k_u, txt_v, fin_u, err_v in ol_pool.map(
                    _fetch_one_ol, chunk
                ):
                    yield k_u, (txt_v, fin_u, err_v)
                if limit > 0 and emitted >= limit:
                    break
                next_cap = (
                    min(36, max(2, limit - emitted))
                    if limit > 0
                    else 48
                )
                chunk = list(islice(filtered_iter, next_cap))

        try:
            for course_url, pf_entry in _iter_ol_entries():
                try:
                    if pf_entry is not None:
                        pf_html, pf_final, pf_err = pf_entry
                        if pf_err is not None:
                            raise pf_err
                        if pf_final and "hidecourse.php" in pf_final.casefold():
                            continue
                        html = pf_html or ""
                    else:
                        html = crawler.get(
                            course_url,
                            expected_format="html",
                            allowed_hosts=self.allowed_hosts,
                            reject_login_path=True,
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
                        logger.warning("OpenLearn skipped URL %s: %s", course_url, exc)
                        if consecutive_403 >= 3:
                            self.enumeration_complete = False
                            raise HTTPStatusError(403, exc.url, waf_blocked=True) from exc
                    else:
                        consecutive_403 = 0
                        self.url_error_count += 1
                        logger.warning("OpenLearn skipped URL %s: %s", course_url, exc)
                    continue
                except (NetworkError, ParsingError) as exc:
                    if isinstance(exc, WAFChallengeError):
                        self.enumeration_complete = False
                        raise
                    self.url_error_count += 1
                    logger.warning("OpenLearn skipped URL %s: %s", course_url, exc)
                    continue
                consecutive_403 = 0
                course = self._course_from_page(html, course_url)
                if course is None:
                    continue
                yield course
                emitted += 1
                if emitted % 25 == 0:
                    logger.info("OpenLearn progress: %d courses emitted", emitted)
                if limit > 0 and emitted >= limit:
                    return
        finally:
            if ol_pool is not None:
                ol_pool.shutdown(wait=True, cancel_futures=True)
            for ol_inst in ol_crawlers:
                ol_inst.__exit__(None, None, None)
            if ol_http_cache is not None:
                ol_http_cache.close()

    def scrape(
        self,
        url: str,
        render: bool = False,
        limit: int = 0,
        enable_modules: bool = False,
        since: str | None = None,
        skip_urls: set[str] | None = None,
        cache_dir: str | None = None,
    ) -> Iterator[Course]:
        with Crawler() as crawler:
            if self._is_course_url(url):
                yield from self._iter_courses(
                    crawler,
                    iter([url]),
                    limit=limit,
                    skip_urls=skip_urls,
                    cache_dir=cache_dir,
                )
                return

            sitemap_urls = self._sitemap_course_urls(
                crawler,
                url,
                since=since,
                skip_urls=skip_urls,
            )
            requested_path = urllib.parse.urlsplit(url).path.casefold()
            catalog_url = (
                self.default_url
                if requested_path.endswith((".xml", ".xml.gz"))
                else url
            )
            course_urls = (
                iter(sitemap_urls)
                if sitemap_urls
                else self._iter_catalog_urls(crawler, catalog_url)
            )
            yield from self._iter_courses(
                crawler,
                course_urls,
                limit=limit,
                skip_urls=skip_urls,
                cache_dir=cache_dir,
            )

    def scrape_strategy(
        self,
        url: str,
        *,
        strategy: str,
        limit: int = 0,
        since: str | None = None,
        skip_urls: set[str] | None = None,
        cache_dir: str | None = None,
    ) -> Iterator[Course]:
        """Run one OpenLearn discovery strategy without hiding its fallback boundary."""
        if strategy == "browser":
            yield from self._scrape_browser_strategy(
                url,
                limit=limit,
                since=since,
                skip_urls=skip_urls,
            )
            return

        with Crawler() as crawler:
            if self._is_course_url(url):
                yield from self._iter_courses(
                    crawler,
                    iter([url]),
                    limit=limit,
                    skip_urls=skip_urls,
                    cache_dir=cache_dir,
                )
                return

            if strategy == "sitemap":
                course_urls: Iterator[str] = iter(
                    self._sitemap_course_urls(
                        crawler,
                        url,
                        since=since,
                        skip_urls=skip_urls,
                    )
                )
            elif strategy == "catalogue":
                requested_path = urllib.parse.urlsplit(url).path.casefold()
                catalog_url = (
                    self.default_url
                    if requested_path.endswith((".xml", ".xml.gz"))
                    else url
                )
                course_urls = self._iter_catalog_urls(crawler, catalog_url)
            else:
                raise ValueError(f"Unknown OpenLearn strategy: {strategy}")

            yield from self._iter_courses(
                crawler,
                course_urls,
                limit=limit,
                skip_urls=skip_urls,
                cache_dir=cache_dir,
            )

    url_error_count: int = 0
    enumeration_complete: bool = True
