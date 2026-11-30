"""OpenLearn free-course catalog provider."""

from __future__ import annotations

import gzip
import io
import re
import urllib.parse
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any, ClassVar

from bs4 import BeautifulSoup
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException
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
    extract_course_candidates,
    extract_open_graph_metadata,
)
from core.manifest import resolve_provider_access_type
from core.quality import is_placeholder_course_title
from schemas.models import AccessType, Course
from utils.logger import get_logger

from .base import ProviderBase

logger = get_logger(__name__)


class OpenLearnProvider(ProviderBase):
    provider_name = "OpenLearn (The Open University)"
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
        if not cls.can_handle(url) or parsed.path.lower().endswith((".xml", ".xml.gz")):
            return False

        path = re.sub(r"/content-section-[^/]+/?$", "", parsed.path.rstrip("/"))
        parts = path.strip("/").split("/")
        if len(parts) < 3 or parts[0].casefold() != "openlearn":
            return False
        if any(part.casefold() in cls._reserved_segments for part in parts[1:]):
            return False
        return not any(part.casefold().startswith("content-section-") for part in parts)

    @staticmethod
    def _parse_sitemap_xml(payload: bytes) -> ET.Element:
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
            raise NetworkError(
                "OpenLearn returned an anti-bot challenge. Automatic challenge "
                "bypass is disabled; request authorized access from the provider."
            )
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
            )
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
                )
            )
            root_name = root.tag.rsplit("}", 1)[-1].casefold()

        if root_name != "urlset":
            raise ParsingError(f"Unexpected OpenLearn sitemap root element: {root_name}")

        urls: list[str] = []
        seen: set[str] = set()
        for location, lastmod in cls._url_entries(root):
            parsed = urllib.parse.urlsplit(location)
            clean_url = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, "", "")
            )
            if (
                cls._is_course_url(clean_url)
                and clean_url not in seen
                and clean_url not in (skip_urls or set())
                and not cls._is_lastmod_before(lastmod, since)
            ):
                seen.add(clean_url)
                urls.append(clean_url)
                if len(urls) >= 50_000:
                    break
        return urls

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
        candidates = extract_course_candidates(html, page_url)
        soup = BeautifulSoup(html, "html.parser")
        page_text = soup.get_text(" ", strip=True)
        detected_access_type = cls._access_type(page_text)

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
    ) -> Iterator[Course]:
        emitted = 0
        consecutive_403 = 0
        self.url_error_count = 0
        self.enumeration_complete = True
        for course_url in course_urls:
            if course_url in (skip_urls or set()):
                continue
            try:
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
        del cache_dir
        with Crawler() as crawler:
            if self._is_course_url(url):
                yield from self._iter_courses(
                    crawler,
                    iter([url]),
                    limit=limit,
                    skip_urls=skip_urls,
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
        del cache_dir
        with Crawler() as crawler:
            if self._is_course_url(url):
                yield from self._iter_courses(
                    crawler,
                    iter([url]),
                    limit=limit,
                    skip_urls=skip_urls,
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
            )

    url_error_count: int = 0
    enumeration_complete: bool = True
