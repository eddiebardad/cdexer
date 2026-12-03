"""Course-page parsing and safe DOM fallback."""

from __future__ import annotations

import hashlib
import json
import tempfile
import urllib.parse
from collections import Counter
from collections.abc import Iterable, Iterator
from typing import Any

from bs4 import BeautifulSoup
from pydantic import ValidationError

from core.extractor import (
    detect_access_type_from_html,
    extract_course_candidates,
    extract_ssr_json_candidates,
)
from core.manifest import _compile_safe_pattern
from core.quality import is_placeholder_course_title
from schemas.models import Course, clean_text_field
from utils.logger import get_logger

logger = get_logger(__name__)

_NON_COURSE_PATHS = {
    "about",
    "auth",
    "cart",
    "checkout",
    "contact",
    "cookies",
    "faq",
    "help",
    "legal",
    "login",
    "privacy",
    "register",
    "search",
    "signin",
    "signup",
    "terms",
}


class Parser:
    @staticmethod
    def parse_html(html: str) -> BeautifulSoup:
        return BeautifulSoup(html, "html.parser")

    @staticmethod
    def extract_json_ld(soup: BeautifulSoup) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for script in soup.find_all("script", type="application/ld+json"):
            if not script.string:
                continue
            try:
                data = json.loads(script.string)
            except json.JSONDecodeError:
                continue
            if isinstance(data, list):
                results.extend(item for item in data if isinstance(item, dict))
            elif isinstance(data, dict):
                results.append(data)
        return results

    @staticmethod
    def extract_internal_links(soup: BeautifulSoup, base_url: str) -> list[str]:
        parsed_base = urllib.parse.urlsplit(base_url)
        base_domain = parsed_base.netloc.casefold()
        links: list[str] = []
        seen: set[str] = set()

        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"]).strip()
            parsed_href = urllib.parse.urlsplit(href)
            if parsed_href.scheme and parsed_href.scheme.casefold() not in {"http", "https"}:
                continue

            full_url = urllib.parse.urljoin(base_url, href)
            parsed_url = urllib.parse.urlsplit(full_url)
            if parsed_url.scheme.casefold() not in {"http", "https"}:
                continue
            if parsed_url.netloc.casefold() != base_domain:
                continue

            clean_url = urllib.parse.urlunsplit(
                (
                    parsed_url.scheme,
                    parsed_url.netloc,
                    parsed_url.path,
                    parsed_url.query,
                    "",
                )
            )
            if clean_url not in seen:
                seen.add(clean_url)
                links.append(clean_url)
        return links

    @staticmethod
    def detect_course_page(soup: BeautifulSoup) -> bool:
        return bool(
            extract_course_candidates(
                str(soup),
                "https://cursodex.invalid/course",
            )
        )

    @staticmethod
    def _blocked_fallback_path(url: str) -> bool:
        path = urllib.parse.urlsplit(url).path.strip("/")
        if not path:
            return True
        return any(segment.casefold() in _NON_COURSE_PATHS for segment in path.split("/"))

    @staticmethod
    def _meta_content(soup: BeautifulSoup, *, property_name: str, name: bool = False) -> str | None:
        attribute = "name" if name else "property"
        meta = soup.find("meta", attrs={attribute: property_name})
        if not meta:
            return None
        content = meta.get("content")
        return str(content).strip() if content else None

    @staticmethod
    def _parse_dom_fallback(html: str, url: str, defaults: dict[str, Any] | None) -> Course | None:
        if Parser._blocked_fallback_path(url):
            return None

        soup = Parser.parse_html(html)
        heading = soup.find("h1")
        if heading is None:
            return None
        title = heading.get_text(" ", strip=True)
        if not title:
            return None

        description_candidates = [
            Parser._meta_content(soup, property_name="og:description"),
            Parser._meta_content(soup, property_name="description", name=True),
        ]
        main_content = soup.find(["main", "article"]) or soup.body or soup
        description_candidates.extend(
            paragraph.get_text(" ", strip=True)
            for paragraph in main_content.find_all("p")
        )
        description = next(
            (
                candidate
                for candidate in description_candidates
                if candidate and len(candidate.strip()) >= 30
            ),
            None,
        )

        html_element = soup.find("html")
        language = html_element.get("lang") if html_element else None
        if not language:
            language = Parser._meta_content(soup, property_name="og:locale")
        image = Parser._meta_content(soup, property_name="og:image")
        access_type = detect_access_type_from_html(html)

        values: dict[str, Any] = {
            "name": title,
            "url": url,
            "description": description,
            "in_language": language,
            "image": image,
            "review_notes": ["Extraído mediante fallback DOM sin metadatos estructurados Course"],
        }
        if access_type is not None:
            values["access_type"] = access_type
        for key, value in (defaults or {}).items():
            if values.get(key) is None:
                values[key] = value
        try:
            return Course(**values)
        except ValidationError as exc:
            logger.info("DOM fallback did not produce a valid Course for %s: %s", url, exc)
            return None

    @staticmethod
    def parse_course_page(
        html: str,
        url: str,
        allow_dom_fallback: bool = True,
        defaults: dict[str, Any] | None = None,
    ) -> Course | None:
        candidates = extract_course_candidates(html, url)
        detected_access_type = detect_access_type_from_html(html)
        for candidate in candidates:
            values = dict(candidate)
            if values.get("access_type") is None and detected_access_type is not None:
                values["access_type"] = detected_access_type
            for key, value in (defaults or {}).items():
                if values.get(key) is None:
                    values[key] = value
            try:
                return Course(**values)
            except ValidationError as exc:
                logger.info("Structured Course candidate rejected for %s: %s", url, exc)

        if not candidates and allow_dom_fallback:
            return Parser._parse_dom_fallback(html, url, defaults)
        return None


class CoursehoodGate:
    """Require course evidence before accepting declarative catalog pages."""

    _CURRICULUM_SIGNALS = (
        "curriculum",
        "syllabus",
        "lesson",
        "module",
        "unit",
        "learning objective",
        "course content",
        "duration",
        "certificate",
        "enroll",
        "instructor",
    )

    @classmethod
    def parse_page(
        cls,
        html: str,
        url: str,
        defaults: dict[str, Any],
        params: dict[str, Any],
        *,
        allow_dom_fallback: bool,
    ) -> tuple[Course, str] | None:
        for candidate in (
            *extract_course_candidates(html, url),
            *extract_ssr_json_candidates(html, url),
        ):
            course = cls.make_course(candidate, url, defaults)
            if course is not None:
                return course, "structured"

        selectors = params.get("selectors")
        if isinstance(selectors, dict):
            selected = cls._parse_selectors(html, url, defaults, selectors)
            if selected is not None:
                return selected, "selectors"

        if allow_dom_fallback:
            dom_course = cls._parse_heuristic_dom(html, url, defaults, params)
            if dom_course is not None:
                return dom_course, "dom"
        return None

    @staticmethod
    def make_course(
        values: dict[str, Any],
        url: str,
        defaults: dict[str, Any],
    ) -> Course | None:
        course_values = dict(values)
        for key, value in defaults.items():
            if key == "provider" or course_values.get(key) is None:
                course_values[key] = value
        course_values["url"] = values.get("url") or url
        try:
            return Course(**course_values)
        except (ValidationError, ValueError, TypeError):
            return None

    @classmethod
    def _parse_selectors(
        cls,
        html: str,
        url: str,
        defaults: dict[str, Any],
        selectors: dict[str, Any],
    ) -> Course | None:
        title_selector = selectors.get("title")
        description_selector = selectors.get("description")
        if not isinstance(title_selector, str) or not isinstance(description_selector, str):
            return None
        soup = BeautifulSoup(html, "html.parser")
        marker_selector = selectors.get("course_marker")
        if isinstance(marker_selector, str) and soup.select_one(marker_selector) is None:
            return None
        title_element = soup.select_one(title_selector)
        description_element = soup.select_one(description_selector)
        if title_element is None or description_element is None:
            return None
        title = clean_text_field(title_element.get_text(" ", strip=True))
        description = clean_text_field(description_element.get_text(" ", strip=True))
        if (
            title is None
            or is_placeholder_course_title(title)
            or description is None
            or len(description) < 40
        ):
            return None

        values: dict[str, Any] = {
            "name": title,
            "description": description,
            "url": url,
        }
        for source, target in (
            ("language", "in_language"),
            ("level", "educational_level"),
            ("duration", "time_required"),
            ("category", "category"),
            ("author", "authors"),
            ("image", "image"),
        ):
            selector = selectors.get(source)
            if not isinstance(selector, str):
                continue
            element = soup.select_one(selector)
            if element is None:
                continue
            if source == "image":
                value = element.get("src") or element.get("content") or element.get_text(" ", strip=True)
            else:
                value = element.get_text(" ", strip=True)
            if isinstance(value, str) and value.strip():
                values[target] = [value.strip()] if target == "authors" else value.strip()
        return cls.make_course(values, url, defaults)

    @classmethod
    def _parse_heuristic_dom(
        cls,
        html: str,
        url: str,
        defaults: dict[str, Any],
        params: dict[str, Any],
    ) -> Course | None:
        patterns = params.get("url_include")
        if not isinstance(patterns, list) or not patterns:
            return None
        try:
            if not any(
                _compile_safe_pattern(pattern).search(url)
                for pattern in patterns
                if isinstance(pattern, str)
            ):
                return None
        except ValueError:
            return None
        if Parser._blocked_fallback_path(url):
            return None

        soup = BeautifulSoup(html, "html.parser")
        heading = soup.find("h1")
        if heading is None:
            return None
        title = clean_text_field(heading.get_text(" ", strip=True))
        if title is None or is_placeholder_course_title(title):
            return None
        main_content = soup.find(["main", "article"]) or soup.body or soup
        paragraphs = [
            clean_text_field(paragraph.get_text(" ", strip=True))
            for paragraph in main_content.find_all("p")
        ]
        description = next(
            (value for value in paragraphs if value is not None and len(value) >= 60),
            None,
        )
        if description is None:
            meta = Parser._meta_content(soup, property_name="description", name=True)
            description = clean_text_field(meta)
        if description is None or len(description) < 60:
            return None

        visible_text = main_content.get_text(" ", strip=True).casefold()
        if sum(signal in visible_text for signal in cls._CURRICULUM_SIGNALS) < 2:
            return None
        html_element = soup.find("html")
        language = html_element.get("lang") if html_element else None
        image = Parser._meta_content(soup, property_name="og:image")
        values: dict[str, Any] = {
            "name": title,
            "description": description,
            "url": url,
            "in_language": language,
            "image": image,
        }
        return cls.make_course(values, url, defaults)

    @staticmethod
    def _description_fingerprint(course: Course) -> str:
        normalized = " ".join((course.description or "").casefold().split())
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    @classmethod
    def filter_batch(
        cls,
        records: Iterable[tuple[Course, str]],
    ) -> Iterator[Course]:
        counts: Counter[str] = Counter()
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", newline="\n") as stage:
            for course, evidence in records:
                fingerprint = cls._description_fingerprint(course)
                counts[fingerprint] += 1
                stage.write(
                    json.dumps(
                        {
                            "course": course.model_dump(mode="json"),
                            "evidence": evidence,
                            "description": fingerprint,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
            stage.seek(0)
            for line in stage:
                record = json.loads(line)
                if record["evidence"] == "dom" and counts[record["description"]] > 1:
                    continue
                yield Course.model_validate(record["course"])


def parse_course_page(
    html: str,
    url: str,
    allow_dom_fallback: bool = True,
    defaults: dict[str, Any] | None = None,
) -> Course | None:
    return Parser.parse_course_page(
        html,
        url,
        allow_dom_fallback=allow_dom_fallback,
        defaults=defaults,
    )
