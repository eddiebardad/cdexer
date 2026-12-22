"""Cisco Networking Academy provider for its rendered public catalog."""

from __future__ import annotations

import re
import urllib.parse
import json
from collections.abc import Iterator
from typing import ClassVar

from bs4 import BeautifulSoup, Tag
import httpx
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from pydantic import ValidationError

from core.crawler import Crawler
from core.exceptions import NetworkError
from core.extractor import (
    detect_access_type,
    detect_access_type_from_html,
    extract_course_candidates,
)
from core.manifest import resolve_provider_access_type
from core.parser import parse_course_page
from core.quality import is_placeholder_course_title
from schemas.models import AccessType, Course
from utils.logger import get_logger

from .base import ProviderBase

logger = get_logger(__name__)

_CATALOG_URL = "https://www.netacad.com/catalogs/learn?category=course"
_COURSE_LINK_WAIT = """() => [...document.querySelectorAll('a[href]')].some(anchor => {
    const path = new URL(anchor.href).pathname;
    const parts = path.split('/').filter(Boolean);
    return parts.length === 2 && parts[0] === 'courses' && parts[1] !== 'all-courses';
})"""


class NetacadProvider(ProviderBase):
    provider_name = "Cisco Networking Academy"
    provider_id = "netacad"
    provider_aliases: ClassVar[tuple[str, ...]] = ("netacad", "cisco", "cisco netacad")
    allowed_hosts: ClassVar[tuple[str, ...]] = ("netacad.com", "www.netacad.com")
    default_url = "https://www.netacad.com/courses/all-courses"

    @classmethod
    def can_handle(cls, url: str) -> bool:
        hostname = (urllib.parse.urlsplit(url).hostname or "").casefold()
        return hostname in {"netacad.com", "www.netacad.com"}

    def should_crawl(self, url: str) -> bool:
        return False

    @staticmethod
    def _is_course_detail_url(url: str) -> bool:
        parsed = urllib.parse.urlsplit(url)
        parts = parsed.path.strip("/").split("/")
        return (
            (parsed.hostname or "").casefold() in {"netacad.com", "www.netacad.com"}
            and len(parts) == 2
            and parts[0].casefold() == "courses"
            and parts[1].casefold() != "all-courses"
        )

    @staticmethod
    def _is_explicitly_free(text: str) -> bool:
        return bool(
            re.search(r"\bPrice\s*:\s*(?:Free|Gratis)\b", text, flags=re.IGNORECASE)
        )

    @staticmethod
    def _access_type(text: str) -> AccessType | None:
        return detect_access_type(text)

    @staticmethod
    def _slug(url: str) -> str:
        parts = [part for part in urllib.parse.urlsplit(url).path.strip("/").split("/") if part]
        if len(parts) == 2 and parts[0].casefold() == "courses":
            return parts[1]
        if len(parts) == 3 and parts[1].casefold() == "courses":
            return parts[2]
        return ""

    @staticmethod
    def _flat_strings(value: object) -> list[str]:
        result: list[str] = []
        if isinstance(value, str):
            result.append(value)
        elif isinstance(value, list):
            for item in value:
                result.extend(NetacadProvider._flat_strings(item))
        elif isinstance(value, dict):
            for key, item in value.items():
                if key.casefold() in {
                    "title", "name", "description", "summary", "skill", "skills",
                    "recognition", "recognitions", "language", "languages",
                    "locale", "languagecode", "languagecodeid", "duration",
                    "level", "difficulty", "modules", "outline",
                }:
                    result.extend(NetacadProvider._flat_strings(item))
                elif isinstance(item, (dict, list)):
                    result.extend(NetacadProvider._flat_strings(item))
        return result

    @classmethod
    def _fetch_structured_metadata(cls, slug: str) -> dict:
        base = "https://api.netacad.com/api"
        params = {"slug": slug}
        payload: dict = {}
        for operation in ("getServiceBySlugCS", "getCourseOutline", "getCourseRecognitions"):
            try:
                response = httpx.get(
                    f"{base}/{operation}",
                    params=params,
                    timeout=12,
                    follow_redirects=True,
                    headers={"Accept": "application/json"},
                )
                if response.status_code == 200:
                    data = response.json()
                    payload[operation] = data
            except (httpx.HTTPError, json.JSONDecodeError, ValueError):
                continue
        return payload

    @staticmethod
    def _metadata_languages(metadata: dict) -> list[str]:
        text = json.dumps(metadata, ensure_ascii=False).casefold()
        found: list[str] = []
        patterns = {
            "es": (r"(?:es-?xl|es_es|español|spanish)",),
            "en": (r"(?:en-us|en_us|english|inglés|ingles)",),
            "pt": (r"(?:pt-br|pt_pt|portuguese|portugués|portugues)",),
            "fr": (r"(?:fr-fr|french|français|francés|frances)",),
            "ar": (r"(?:ar-sa|arabic|árabe|arabe)",),
            "de": (r"(?:de-de|german|alemán|alemán)",),
            "it": (r"(?:it-it|italian|italiano)",),
            "zh": (r"(?:zh-cn|zh_tw|chinese|chino)",),
            "ja": (r"(?:ja-jp|japanese|japonés|japones)",),
            "uk": (r"(?:uk-ua|ukrainian|ucraniano)",),
        }
        for code, alternatives in patterns.items():
            if any(re.search(pattern, text) for pattern in alternatives):
                found.append(code)
        if "es" in found:
            found.remove("es")
            found.insert(0, "es")
        return found

    @classmethod
    def _localized_text(cls, metadata: dict, language: str) -> tuple[str | None, str | None]:
        def walk(value: object) -> Iterator[dict]:
            if isinstance(value, dict):
                yield value
                for child in value.values():
                    if isinstance(child, (dict, list)):
                        yield from walk(child)
            elif isinstance(value, list):
                for child in value:
                    if isinstance(child, (dict, list)):
                        yield from walk(child)

        title: str | None = None
        description: str | None = None
        localized = [
            item for item in walk(metadata)
            if language in str(json.dumps(item, ensure_ascii=False)).casefold()
        ]
        candidates = localized or list(walk(metadata))
        for item in candidates:
            for key in ("title", "name", "courseTitle", "courseName"):
                value = item.get(key)
                if isinstance(value, str) and value.strip() and title is None:
                    title = value.strip()
            for key in ("description", "summary", "courseDescription", "overview"):
                value = item.get(key)
                if isinstance(value, str) and value.strip() and description is None:
                    description = value.strip()
            if title and description:
                break
        return title, description

    @classmethod
    def _structured_keywords(cls, metadata: dict, language: str) -> list[str]:
        candidates: list[str] = []
        for operation in ("getCourseRecognitions", "getCourseOutline", "getServiceBySlugCS"):
            candidates.extend(cls._flat_strings(metadata.get(operation)))
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in candidates:
            value = re.sub(r"\s+", " ", raw).strip(" .,:;-")
            key = value.casefold()
            if not value or key in seen or len(value) > 80:
                continue
            seen.add(key)
            cleaned.append(value)
            if len(cleaned) >= 15:
                break
        if len(cleaned) < 8:
            return cleaned
        return cleaned[:15]

    @staticmethod
    def _page_language(url: str, fallback: str | None) -> str | None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        course_language = next(
            (values[0] for key, values in query.items() if key.casefold() == "courselang" and values),
            None,
        )
        if course_language:
            return course_language
        return fallback

    @staticmethod
    def _card_description(card: Tag, name: str) -> str | None:
        description = card.find(
            lambda tag: isinstance(tag, Tag)
            and "description" in str(tag.get("class")).casefold()
        )
        if isinstance(description, Tag):
            title = description.get("title")
            value = str(title).strip() if title else description.get_text(" ", strip=True)
            if value:
                return value

        aria_label = card.get("aria-label")
        if isinstance(aria_label, str):
            label = aria_label.strip()
            if label.casefold().startswith(name.casefold()):
                remainder = label[len(name) :].lstrip(" .:-")
                return remainder or None
        return None

    @staticmethod
    def _card_section(card: Tag) -> str | None:
        for heading in card.find_all_previous(["h2", "h3", "h4"], limit=8):
            label = heading.get_text(" ", strip=True)
            if label and label.casefold() not in {
                "learning catalog",
                "courses",
                "course",
                "home",
            }:
                return label
        return None

    @classmethod
    def _course_from_card(
        cls,
        card: Tag,
        url: str,
        page_language: str | None,
    ) -> Course | None:
        card_text = card.get_text(" ", strip=True)
        if not cls._is_explicitly_free(card_text):
            return None

        heading = card.select_one('[role="heading"]')
        name = heading.get_text(" ", strip=True) if isinstance(heading, Tag) else ""
        if not name:
            aria_label = card.get("aria-label")
            name = str(aria_label).split(".", maxsplit=1)[0].strip() if aria_label else ""
        if not name:
            return None
        if is_placeholder_course_title(name):
            logger.debug("Cisco Networking Academy skipped placeholder title=%r url=%s", name, url)
            return None

        description = cls._card_description(card, name)
        duration_match = re.search(
            r"\bDuration\s*:\s*(\d+(?:[.,]\d+)?\s*(?:hours?|hrs?|minutes?|mins?))",
            card_text,
            flags=re.IGNORECASE,
        )
        level_match = re.search(
            r"\bDifficulty\s+level\s*:\s*(Beginner|Intermediate|Advanced|Expert)\b",
            card_text,
            flags=re.IGNORECASE,
        )
        section = cls._card_section(card)
        category_hint = section or f"{name} {description or ''}"
        image_tag = card.find("img", src=True)
        image = str(image_tag.get("src")) if isinstance(image_tag, Tag) else None
        language = cls._page_language(url, page_language)

        try:
            return Course(
                name=name,
                url=url,
                description=description,
                provider=cls.provider_name,
                category=category_hint,
                keywords=[section] if section else None,
                time_required=duration_match.group(1) if duration_match else None,
                educational_level=level_match.group(1) if level_match else None,
                in_language=language,
                image=image,
                access_type=resolve_provider_access_type(
                    "netacad",
                    cls._access_type(card_text),
                ),
                is_accessible_for_free=True,
            )
        except (ValidationError, ValueError) as exc:
            logger.info("NetAcad card rejected for %s: %s", url, exc)
            return None

    @classmethod
    def _courses_from_catalog(cls, html: str, catalog_url: str) -> list[Course]:
        soup = BeautifulSoup(html, "html.parser")
        html_element = soup.find("html")
        page_language = (
            str(html_element.get("lang"))
            if html_element and html_element.get("lang")
            else None
        )
        courses: list[Course] = []
        seen_urls: set[str] = set()
        for anchor in soup.find_all("a", href=True):
            href = urllib.parse.urljoin(catalog_url, str(anchor["href"]))
            parsed = urllib.parse.urlsplit(href)
            if (parsed.hostname or "").casefold() not in {"netacad.com", "www.netacad.com"}:
                continue
            parts = parsed.path.strip("/").split("/")
            if len(parts) != 2 or parts[0].casefold() != "courses":
                continue
            course_url = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, parsed.query, "")
            )
            if course_url in seen_urls:
                continue
            seen_urls.add(course_url)

            course = cls._course_from_card(anchor, course_url, page_language)
            if course is not None:
                courses.append(course)
        return courses

    def _advance_catalog_page(self, page: Page) -> bool:
        if not hasattr(page, "locator"):
            return False
        selectors = (
            'a[rel="next"]',
            'button[aria-label*="next" i]',
            'a[aria-label*="next" i]',
            'button:has-text("Next")',
            'a:has-text("Next")',
            'button:has-text("Load more")',
            'button:has-text("Show more")',
        )
        for selector in selectors:
            control = page.locator(selector).first
            try:
                if not control.is_visible() or control.is_disabled():
                    continue
                control.click(timeout=5_000)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=5_000)
                except PlaywrightTimeoutError:
                    self.enumeration_complete = False
                return True
            except PlaywrightError:
                self.enumeration_complete = False
                continue

        try:
            before = page.content()
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(1_000)
            return page.content() != before
        except (AttributeError, PlaywrightError):
            self.enumeration_complete = False
            return False

    @classmethod
    def _course_from_detail(
        cls,
        html: str,
        url: str,
        metadata: dict | None = None,
    ) -> Course | None:
        candidates = extract_course_candidates(html, url)
        soup = BeautifulSoup(html, "html.parser")
        page_text = soup.get_text(" ", strip=True)
        if not cls._is_explicitly_free(page_text):
            return None
        structured = metadata or {}
        languages = cls._metadata_languages(structured)
        if "es" in languages:
            localized_title, localized_description = cls._localized_text(structured, "es")
            target_url = f"https://www.netacad.com/es/courses/{cls._slug(url)}?courseLang=es-XL"
            primary_language = "es"
        else:
            localized_title, localized_description = cls._localized_text(structured, "en")
            target_url = f"https://www.netacad.com/courses/{cls._slug(url)}?courseLang=en-US"
            primary_language = "en"
        if not languages:
            languages = [primary_language]

        defaults = {
            "provider": cls.provider_name,
            "access_type": resolve_provider_access_type(
                "netacad",
                detect_access_type_from_html(html),
            ),
            "is_accessible_for_free": True,
        }
        for candidate in candidates:
            title = candidate.get("name")
            if isinstance(title, str) and is_placeholder_course_title(title):
                logger.debug(
                    "Cisco Networking Academy skipped placeholder title=%r url=%s",
                    title,
                    url,
                )
                continue
            values = {**defaults, **candidate}
            values["provider"] = cls.provider_name
            if localized_title:
                values["name"] = localized_title
            if localized_description:
                values["description"] = localized_description
            keywords = cls._structured_keywords(structured, primary_language)
            if keywords:
                values["keywords"] = keywords
            values["url"] = target_url
            values["canonical_url"] = target_url
            values["in_language"] = primary_language
            values["in_languages"] = languages
            values["access_type"] = resolve_provider_access_type(
                "netacad",
                candidate.get("access_type")
                if isinstance(candidate.get("access_type"), AccessType)
                else detect_access_type_from_html(html),
            )
            values.setdefault("is_accessible_for_free", True)
            try:
                return Course(**values)
            except (ValidationError, ValueError) as exc:
                logger.info("NetAcad structured Course rejected for %s: %s", url, exc)
        if candidates:
            return None
        course = parse_course_page(html, url, defaults=defaults)
        if course is not None and is_placeholder_course_title(course.name):
            logger.debug(
                "Cisco Networking Academy skipped placeholder title=%r url=%s",
                course.name,
                url,
            )
            return None
        return course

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
        del since, cache_dir
        self.url_error_count = 0
        self.enumeration_complete = True
        target_url = url or _CATALOG_URL
        try:
            with Crawler(render=True) as crawler:
                if self._is_course_detail_url(target_url):
                    with crawler.open_page(
                        target_url,
                        allowed_hosts=self.allowed_hosts,
                        reject_login_path=True,
                    ) as page:
                        html = page.content()
                        metadata = self._fetch_structured_metadata(self._slug(target_url))
                        course = self._course_from_detail(html, target_url, metadata)
                        if course is not None:
                            yield course
                    return

                emitted = 0
                seen_urls: set[str] = set()
                previous_page_urls: set[str] | None = None
                with crawler.open_page(
                    target_url,
                    allowed_hosts=self.allowed_hosts,
                    reject_login_path=True,
                    resource_hosts=("api.netacad.com", "auth.netacad.com"),
                ) as page:
                    try:
                        page.wait_for_function(_COURSE_LINK_WAIT, timeout=15_000)
                    except PlaywrightTimeoutError:
                        self.enumeration_complete = False
                        logger.warning(
                            "NetAcad catalog did not render course links within 15 seconds."
                        )
                    for page_number in range(500):
                        page_url_value = getattr(page, "url", target_url)
                        page_url = (
                            page_url_value
                            if isinstance(page_url_value, str)
                            else target_url
                        )
                        courses = self._courses_from_catalog(page.content(), page_url)
                        current_page_urls = {course.canonical_url for course in courses}
                        if (
                            previous_page_urls is not None
                            and current_page_urls == previous_page_urls
                        ):
                            logger.warning(
                                "NetAcad catalog stopped because pagination repeated "
                                "the same course URLs."
                            )
                            break
                        new_count = 0
                        for course in courses:
                            if course.canonical_url in seen_urls:
                                continue
                            seen_urls.add(course.canonical_url)
                            if skip_urls and course.canonical_url in skip_urls:
                                continue
                            yield course
                            emitted += 1
                            new_count += 1
                            if emitted % 25 == 0:
                                logger.info(
                                    "Cisco Networking Academy progress: %d courses emitted",
                                    emitted,
                                )
                            if limit > 0 and emitted >= limit:
                                return

                        if page_number == 0 and new_count == 0:
                            logger.warning(
                                "No explicitly free NetAcad course cards were rendered."
                            )
                        if not self._advance_catalog_page(page):
                            break
                        previous_page_urls = current_page_urls
        except (NetworkError, PlaywrightError):
            self.enumeration_complete = False
            raise
