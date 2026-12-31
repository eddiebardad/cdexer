"""Cisco Networking Academy provider for its rendered public catalog."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, ClassVar

import httpx
from bs4 import BeautifulSoup, Tag
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright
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
_DEFAULT_CRAWLER = Crawler
_DEFAULT_OPEN_PAGE = Crawler.open_page
_DEFAULT_HTTPX_POST = httpx.post
_NETACAD_LANG_PICKER_RE = re.compile(
    r"\((?:Arabic|Bengali|Bosnian|Bulgarian|Catalan|Chinese[^)]*|Croatian|Czech|"
    r"Danish|Dutch|English|Estonian|Filipino|Finnish|French|Georgian|German|Greek|"
    r"Hebrew|Hindi|Hungarian|Indonesian|Italian|Japanese|Kazakh|Korean|Latvian|"
    r"Lithuanian|Macedonian|Malay|Mongolian|Norwegian|Persian|Polish|Portuguese[^)]*|"
    r"Romanian|Russian|Serbian|Slovak|Slovenian|Spanish|Swahili|Swedish|Thai|"
    r"Turkish|Ukrainian|Urdu|Uzbek|Vietnamese)\)",
    re.IGNORECASE,
)

_CATALOG_URL = "https://www.netacad.com/catalogs/learn?category=course"
_COURSE_LINK_WAIT = """() => [...document.querySelectorAll('a[href]')].some(anchor => {
    const path = new URL(anchor.href).pathname;
    const parts = path.split('/').filter(Boolean);
    return parts.length === 2 && parts[0] === 'courses' && parts[1] !== 'all-courses';
})"""
_RESOURCE_HOSTS = (
    "api.netacad.com",
    "auth.netacad.com",
    "cdn.netacad.com",
    "static.netacad.com",
    "skillsforall.com",
    "www.skillsforall.com",
)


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
            and (
                (len(parts) == 2 and parts[0].casefold() == "courses"
                 and parts[1].casefold() != "all-courses")
                or (len(parts) == 3 and parts[0].casefold() in {"es", "en", "pt", "fr", "ar", "de", "it"}
                    and parts[1].casefold() == "courses"
                    and parts[2].casefold() != "all-courses")
            )
        )

    @staticmethod
    def _is_explicitly_free(text: str) -> bool:
        normalized = re.sub(r"\s+", " ", text).casefold()
        markers = (
            "sin cargo",
            "free",
            "gratis",
            "price: free",
            "price : free",
        )
        return any(marker in normalized for marker in markers)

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
            if not _NETACAD_LANG_PICKER_RE.search(value):
                result.append(value)
        elif isinstance(value, list):
            for item in value:
                result.extend(NetacadProvider._flat_strings(item))
        elif isinstance(value, dict):
            tag_type = str(value.get("tagTypeName") or "").strip().casefold()
            if "lang" in tag_type or tag_type == "locale":
                return result
            for key, item in value.items():
                if key.casefold() in {
                    "supportedlanguages",
                    "servicecatalogvisibilitymapping",
                    "technicalservicedetails",
                    "language",
                    "languages",
                    "locale",
                    "languagecode",
                    "languagecodeid",
                }:
                    continue
                if key.casefold() in {
                    "title", "name", "description", "summary", "skill", "skills",
                    "recognition", "recognitions", "modules", "outline",
                }:
                    result.extend(NetacadProvider._flat_strings(item))
                elif isinstance(item, (dict, list)):
                    result.extend(NetacadProvider._flat_strings(item))
        return result

    NETACAD_GRAPHQL_CACHE_TTL_SECONDS: ClassVar[int] = 7 * 24 * 3600

    @staticmethod
    def _graphql_cache_path(
        slug: str,
        card: Course | None,
        cache_root: Path | None,
    ) -> Path | None:
        if cache_root is None or not slug:
            return None
        safe_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", slug)
        fp_payload = {
            "slug": slug,
            "name": card.name if card is not None else "",
            "description": card.description if card is not None else "",
            "time_required": card.time_required if card is not None else "",
            "level": card.educational_level if card is not None else "",
        }
        fp = hashlib.sha256(
            json.dumps(
                fp_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:16]
        return cache_root / f"netacad-{safe_slug}-{fp}.json"

    @classmethod
    def _cached_structured_metadata(
        cls,
        slug: str,
        *,
        card: Course | None = None,
        cache_root: Path | None = None,
        language: str = "es-XL",
        client: httpx.Client | None = None,
    ) -> dict:
        if not slug:
            return {}
        cpath = cls._graphql_cache_path(slug, card, cache_root)
        if cpath is not None and cpath.is_file():
            try:
                age = time.time() - cpath.stat().st_mtime
                if age <= cls.NETACAD_GRAPHQL_CACHE_TTL_SECONDS:
                    cached = json.loads(cpath.read_text(encoding="utf-8"))
                    if isinstance(cached, dict) and cached.get("getServiceBySlugCS"):
                        return cached
            except (OSError, json.JSONDecodeError):
                pass

        fetched = cls._fetch_structured_metadata(
            slug,
            language=language,
            client=client,
        )
        if (
            cpath is not None
            and isinstance(fetched, dict)
            and fetched.get("getServiceBySlugCS")
        ):
            try:
                cpath.parent.mkdir(parents=True, exist_ok=True)
                safe_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", slug)
                for old_file in cpath.parent.glob(f"netacad-{safe_slug}-*.json"):
                    if old_file != cpath:
                        try:
                            old_file.unlink()
                        except OSError:
                            pass
                tmp_file = cpath.with_suffix(f".{os.getpid()}.tmp")
                tmp_file.write_text(
                    json.dumps(fetched, ensure_ascii=False),
                    encoding="utf-8",
                )
                os.replace(tmp_file, cpath)
            except OSError:
                pass
        return fetched

    @classmethod
    def _fetch_structured_metadata(
        cls,
        slug: str,
        language: str = "es-XL",
        locale: str | None = None,
        *,
        client: httpx.Client | None = None,
    ) -> dict:
        base = "https://api.netacad.com/api"
        payload: dict = {}
        lang_param = locale or language
        use_client = client is not None and httpx.post is _DEFAULT_HTTPX_POST
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/json",
            "orgname": "skillsforall",
            "device": "DESKTOP",
            "origin": "https://www.netacad.com",
            "referer": "https://www.netacad.com/",
        }

        def _graphql_post(body: dict[str, Any]) -> httpx.Response:
            if use_client and client is not None:
                return client.post(base, json=body, timeout=12, headers=headers)
            return httpx.post(
                base,
                json=body,
                timeout=12,
                follow_redirects=True,
                headers=headers,
            )
        service_query = """query getServiceBySlugCS($slug: String!, $published: Boolean, $language: String) {
  getServiceBySlugCS(slug: $slug, published: $published, language: $language) {
    id name slug displayName description
    attributes { groupName attributes }
    supportedLanguages { name }
    bundledTagTerms { name displayName tagTypeName }
    marketingContents {
      displayName language description shortDescription
      blocks { name value device }
    }
    technicalServiceDetails {
      id deliveryType languages attributes courseWorkOutlineEnabled
    }
    serviceGroup {
      id displayName
      attributes { groupName attributes }
      supportedLanguages { name }
      bundledTagTerms { name displayName tagTypeName }
      marketingContents {
        displayName language description shortDescription
        blocks { name value device }
      }
      technicalServiceDetails {
        id deliveryType languages attributes courseWorkOutlineEnabled
      }
    }
  }
}"""
        try:
            response = _graphql_post(
                {
                    "operationName": "getServiceBySlugCS",
                    "variables": {"slug": slug, "published": True, "language": lang_param},
                    "query": service_query,
                }
            )
            if response.status_code == 200:
                payload["getServiceBySlugCS"] = response.json()
        except (httpx.HTTPError, json.JSONDecodeError, ValueError):
            pass

        if (
            locale is None
            and lang_param == "es-XL"
            and payload
            and "es" not in cls._metadata_languages(payload)
        ):
            lang_param = "en-US"
            if cls._localized_text(payload, "en") == (None, None):
                try:
                    en_resp = _graphql_post(
                        {
                            "operationName": "getServiceBySlugCS",
                            "variables": {"slug": slug, "published": True, "language": "en-US"},
                            "query": service_query,
                        }
                    )
                    if en_resp.status_code == 200:
                        payload["getServiceBySlugCS"] = en_resp.json()
                except (httpx.HTTPError, json.JSONDecodeError, ValueError):
                    pass

        service: dict[str, Any] = {}
        wrapped = payload.get("getServiceBySlugCS")
        if isinstance(wrapped, dict):
            data = wrapped.get("data")
            if isinstance(data, dict):
                service = data.get("getServiceBySlugCS") or {}
        service_groups = service.get("serviceGroup") if isinstance(service, dict) else None
        course_id = None
        technical = service.get("technicalServiceDetails") if isinstance(service, dict) else None
        if isinstance(technical, dict):
            course_id = technical.get("id")
        if not course_id and isinstance(service_groups, list):
            for group in service_groups:
                if not isinstance(group, dict):
                    continue
                group_technical = group.get("technicalServiceDetails")
                if isinstance(group_technical, dict) and group_technical.get("id"):
                    course_id = group_technical.get("id")
                    break
        if course_id:
            outline_query = """query getCourseOutline($courseId: ID!, $language: String!, $outlineType: OutlineType!, $isDraft: Boolean) {
  getCourseOutline(courseId: $courseId, language: $language, outlineType: $outlineType, isDraft: $isDraft) {
    root
    components
  }
}"""
            try:
                response = _graphql_post(
                    {
                        "operationName": "getCourseOutline",
                        "variables": {
                            "courseId": str(course_id),
                            "language": lang_param,
                            "outlineType": "CURRICULUM_OUTLINE",
                            "isDraft": False,
                        },
                        "query": outline_query,
                    }
                )
                if response.status_code == 200:
                    payload["getCourseOutline"] = response.json()
            except (httpx.HTTPError, json.JSONDecodeError, ValueError):
                pass

        s_id = service.get("id") if isinstance(service, dict) else None
        if isinstance(service_groups, list) and service_groups:
            if isinstance(service_groups[0], dict):
                s_id = service_groups[0].get("id") or s_id
        if s_id:
            recognition_query = """query getCourseRecognitions($type: [RecognitionType]!, $sId: [ID], $lang: String) {
  getCourseRecognitions(type: $type, sId: $sId, lang: $lang) {
    content {
      id
      badge { id displayName name description }
      category
    }
  }
}"""
            try:
                response = _graphql_post(
                    {
                        "operationName": "getCourseRecognitions",
                        "variables": {
                            "type": ["SERVICE"],
                            "sId": [str(s_id)],
                            "lang": lang_param,
                        },
                        "query": recognition_query,
                    }
                )
                if response.status_code == 200:
                    payload["getCourseRecognitions"] = response.json()
            except (httpx.HTTPError, json.JSONDecodeError, ValueError):
                pass
        return payload

    @staticmethod
    def _capture_graphql_metadata(
        page: Page | None,
        url: str,
        *,
        render: bool = True,
        capture_context: Any | None = None,
        capture_page: Any | None = None,
    ) -> dict:
        payload: dict = {}
        if (
            not render
            or Crawler is not _DEFAULT_CRAWLER
            or Crawler.open_page is not _DEFAULT_OPEN_PAGE
        ):
            return payload
        if page is not None and not hasattr(page, "context"):
            return payload
        try:
            standalone_playwright = None
            standalone_browser = None
            if capture_context is None or capture_page is None:
                standalone_playwright = sync_playwright()
                playwright = standalone_playwright.__enter__()
                standalone_browser = playwright.chromium.launch(headless=True)
                capture_context = standalone_browser.new_context()
                capture_page = capture_context.new_page()
            cdp = capture_context.new_cdp_session(capture_page)
            cdp.send("Network.setCacheDisabled", {"cacheDisabled": True})
            def on_response(response):
                if "api.netacad.com/api" not in response.url:
                    return
                try:
                    post = response.request.post_data or ""
                    request = json.loads(post) if post else {}
                    operation = request.get("operationName")
                    if operation in {
                        "getServiceBySlugCS",
                        "getCourseOutline",
                        "getCourseRecognitions",
                    }:
                        payload[operation] = response.json()
                except (json.JSONDecodeError, ValueError):
                    return
            capture_page.on("response", on_response)
            slug = NetacadProvider._slug(url)
            initial_url = (
                f"https://www.netacad.com/es/courses/{slug}?courseLang=es-XL"
                if slug
                else url
            )
            capture_page.goto(initial_url, wait_until="domcontentloaded", timeout=30_000)
            for _ in range(30):
                if len(payload) >= 3:
                    break
                capture_page.wait_for_timeout(250)
            if hasattr(capture_page, "remove_listener"):
                capture_page.remove_listener("response", on_response)
            if standalone_browser is not None:
                standalone_browser.close()
            if standalone_playwright is not None:
                standalone_playwright.__exit__(None, None, None)
        except Exception:
            return payload
        return payload

    @staticmethod
    def _metadata_languages(metadata: dict) -> list[str]:
        service: dict[str, Any] = {}
        get_service = metadata.get("getServiceBySlugCS")
        if isinstance(get_service, dict):
            data = get_service.get("data")
            if isinstance(data, dict):
                service = data.get("getServiceBySlugCS") or {}
        if isinstance(service, dict):
            supported = service.get("supportedLanguages")
            if isinstance(supported, list):
                found = []
                for entry in supported:
                    name = entry.get("name") if isinstance(entry, dict) else None
                    if isinstance(name, str):
                        code = name.split("-", 1)[0].lower()
                        if code and code not in found:
                            found.append(code)
                if "es" in found:
                    found.remove("es")
                    found.insert(0, "es")
                if found:
                    return found
        text = json.dumps(metadata, ensure_ascii=False).casefold()
        text_found: list[str] = []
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
                text_found.append(code)
        if "es" in text_found:
            text_found.remove("es")
            text_found.insert(0, "es")
        return text_found or ["en"]

    @staticmethod
    def _clean_html_text(value: str) -> str:
        return re.sub(r"\s+", " ", BeautifulSoup(value, "html.parser").get_text(" ", strip=True)).strip()

    @classmethod
    def _localized_text(cls, metadata: dict, language: str) -> tuple[str | None, str | None]:
        get_service = metadata.get("getServiceBySlugCS")
        if isinstance(get_service, dict):
            data = get_service.get("data")
            service = data.get("getServiceBySlugCS") if isinstance(data, dict) else None
            if isinstance(service, dict):
                locale = "es-XL" if language == "es" else "en-US"
                candidates: list[dict[str, Any]] = []
                candidates.extend(service.get("marketingContents") or [])
                for group in service.get("serviceGroup") or []:
                    if isinstance(group, dict):
                        candidates.extend(group.get("marketingContents") or [])
                for content in candidates:
                    if not isinstance(content, dict):
                        continue
                    if content.get("language") not in (locale, language):
                        continue
                    localized_title = content.get("displayName")
                    localized_description = content.get("shortDescription")
                    block_values = []
                    for block in content.get("blocks") or []:
                        if isinstance(block, dict) and isinstance(block.get("value"), str):
                            block_values.append(block["value"])
                    if block_values:
                        localized_description = block_values[0]
                    if isinstance(localized_title, str) or isinstance(localized_description, str):
                        cleaned_desc = (
                            cls._clean_html_text(localized_description)
                            if isinstance(localized_description, str)
                            else None
                        )
                        if cleaned_desc:
                            stripped_banner = re.sub(
                                r"^(?:Versi[oó]n dirigida por un instructor\s+"
                                r"Aprenda de un educador para enriquecer y personalizar "
                                r"su experiencia de aprendizaje\.?\s*"
                                r"|Instructor-led\s+Learn from an educator to enrich "
                                r"and personalize your learning experience\.?\s*"
                                r"|A su propio ritmo\s+Aprenda a su propio ritmo[^.]*\.?\s*)",
                                "",
                                cleaned_desc,
                                flags=re.IGNORECASE,
                            ).strip()
                            if len(stripped_banner) >= 40:
                                cleaned_desc = stripped_banner
                        return (
                            cls._clean_html_text(localized_title)
                            if isinstance(localized_title, str)
                            else None,
                            cleaned_desc,
                        )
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
            display_name = item.get("displayName")
            if isinstance(display_name, str) and display_name.strip() and title is None:
                title = display_name.strip()
            for key in ("title", "name", "courseTitle", "courseName"):
                value = item.get(key)
                if isinstance(value, str) and value.strip() and title is None:
                    internal_code = (
                        len(value) <= 6
                        and value == value.strip().lower()
                        and " " not in value
                    )
                    if not internal_code:
                        title = value.strip()
            for key in ("description", "summary", "courseDescription", "overview"):
                value = item.get(key)
                if isinstance(value, str) and value.strip() and description is None:
                    description = value.strip()
            if title and description:
                break
        return title, description

    @classmethod
    def _raw_structured_keywords(cls, metadata: dict, language: str) -> list[str]:
        candidates: list[str] = []
        recognitions = metadata.get("getCourseRecognitions")
        if isinstance(recognitions, dict):
            data = recognitions.get("data")
            root = data.get("getCourseRecognitions") if isinstance(data, dict) else None
            if isinstance(root, dict):
                for content in root.get("content") or []:
                    if not isinstance(content, dict):
                        continue
                    badge = content.get("badge")
                    if isinstance(badge, dict):
                        name = badge.get("displayName") or badge.get("name")
                        if isinstance(name, str):
                            candidates.append(name)
        service = metadata.get("getServiceBySlugCS")
        if isinstance(service, dict):
            data = service.get("data")
            root = data.get("getServiceBySlugCS") if isinstance(data, dict) else None
            if isinstance(root, dict):
                for tag in root.get("bundledTagTerms") or []:
                    if isinstance(tag, dict):
                        name = tag.get("displayName") or tag.get("name")
                        if isinstance(name, str):
                            candidates.append(name)
        outline = metadata.get("getCourseOutline")
        if isinstance(outline, dict):
            data = outline.get("data")
            root = data.get("getCourseOutline") if isinstance(data, dict) else None
            if isinstance(root, dict):
                components = root.get("components") or {}
                if isinstance(components, dict):
                    for component in components.values():
                        if isinstance(component, dict):
                            name = component.get("displayName") or component.get("name")
                            if isinstance(name, str):
                                candidates.append(name)
        service = metadata.get("getServiceBySlugCS")
        if isinstance(service, dict):
            data = service.get("data")
            root = data.get("getServiceBySlugCS") if isinstance(data, dict) else None
            if isinstance(root, dict):
                for tag in root.get("bundledTagTerms") or []:
                    if isinstance(tag, dict):
                        tag_type = str(tag.get("tagTypeName") or "").strip().casefold()
                        if "lang" in tag_type or tag_type == "locale":
                            continue
                        name = tag.get("displayName") or tag.get("name")
                        if isinstance(name, str) and not _NETACAD_LANG_PICKER_RE.search(
                            name
                        ):
                            candidates.append(name)
        for operation in ("getCourseRecognitions", "getCourseOutline", "getServiceBySlugCS"):
            candidates.extend(cls._flat_strings(metadata.get(operation)))
        cleaned: list[str] = []
        seen: set[str] = set()
        generic = {
            "public", "pre-login", "course", "courses", "student", "instructor",
            "beginner", "intermediate", "advanced", "english", "spanish",
            "english (english)", "español (spanish)", "português (brazilian portuguese)",
            "français (french)", "العربية (arabic)",
        }
        for raw in candidates:
            value = re.sub(r"\s+", " ", raw).strip(" .,:;-")
            value = re.sub(r"\{\{[^}]+\}\}", "", value).strip()
            value = re.sub(r"^\.\d+\.\s*", "", value).strip()
            key = value.casefold()
            if not value or key in generic or key in seen or len(value) > 80:
                continue
            seen.add(key)
            cleaned.append(value)
            if len(cleaned) >= 15:
                break
        if len(cleaned) < 8:
            return cleaned
        return cleaned[:15]

    @classmethod
    def _structured_keywords(cls, metadata: dict, language: str) -> list[str]:
        cleaned_meta = dict(metadata)
        svc_wrap = cleaned_meta.get("getServiceBySlugCS")
        if isinstance(svc_wrap, dict):
            svc_data = svc_wrap.get("data")
            if isinstance(svc_data, dict):
                svc_obj = svc_data.get("getServiceBySlugCS")
                if isinstance(svc_obj, dict):
                    clean_svc = dict(svc_obj)
                    clean_svc.pop("supportedLanguages", None)
                    clean_svc.pop("technicalServiceDetails", None)
                    if isinstance(clean_svc.get("bundledTagTerms"), list):
                        clean_svc["bundledTagTerms"] = [
                            t
                            for t in clean_svc["bundledTagTerms"]
                            if isinstance(t, dict)
                            and "lang" not in str(t.get("tagTypeName") or "").casefold()
                            and str(t.get("tagTypeName") or "").strip().casefold() != "locale"
                            and not _NETACAD_LANG_PICKER_RE.search(
                                str(t.get("displayName") or t.get("name") or "")
                            )
                        ]
                    cleaned_meta["getServiceBySlugCS"] = {
                        **svc_wrap,
                        "data": {**svc_data, "getServiceBySlugCS": clean_svc},
                    }
        metadata = cleaned_meta
        return [
            kw
            for kw in cls._raw_structured_keywords(metadata, language)
            if not _NETACAD_LANG_PICKER_RE.search(kw)
        ]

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

    @staticmethod
    def _structured_attributes(
        metadata: dict,
    ) -> tuple[str | None, str | None, bool, AccessType | None]:
        get_service = metadata.get("getServiceBySlugCS")
        data = get_service.get("data") if isinstance(get_service, dict) else None
        service = data.get("getServiceBySlugCS") if isinstance(data, dict) else None
        if not isinstance(service, dict):
            return None, None, True, None
        attr_groups: list[Any] = list(service.get("attributes") or [])
        for grp in service.get("serviceGroup") or []:
            if isinstance(grp, dict):
                attr_groups.extend(grp.get("attributes") or [])
        duration: str | None = None
        level: str | None = None
        prices_found: list[float] = []
        has_cert: bool | None = None
        for entry in attr_groups:
            if not isinstance(entry, dict):
                continue
            attrs = entry.get("attributes")
            if not isinstance(attrs, dict):
                continue
            raw_dur = attrs.get("courseDuration")
            if duration is None and isinstance(raw_dur, (int, float, str)):
                dur_text = str(raw_dur).strip()
                if re.fullmatch(r"\d+(?:\.\d+)?", dur_text) and float(dur_text) > 0:
                    duration = f"{dur_text} hours"
            raw_lvl = attrs.get("courseLevel")
            if level is None and isinstance(raw_lvl, str) and raw_lvl.strip():
                level = raw_lvl.strip()
            for p_key in ("price", "total"):
                raw_p = attrs.get(p_key)
                if isinstance(raw_p, (int, float, str)):
                    p_str = str(raw_p).strip()
                    if re.fullmatch(r"\d+(?:\.\d+)?", p_str):
                        prices_found.append(float(p_str))
            raw_cert = attrs.get("hasCertificate")
            if has_cert is None and isinstance(raw_cert, (bool, str)):
                c_str = str(raw_cert).strip().casefold()
                if c_str in {"true", "1", "yes"}:
                    has_cert = True
                elif c_str in {"false", "0", "no"}:
                    has_cert = False
        is_free = not (prices_found and all(p > 0 for p in prices_found))
        detected_access: AccessType | None = None
        if has_cert is False:
            detected_access = AccessType.free_no_certificate
        elif has_cert is True:
            detected_access = AccessType.free_with_certificate
        else:
            recog = (
                ((metadata.get("getCourseRecognitions") or {}).get("data") or {})
                .get("getCourseRecognitions")
                or {}
            ).get("content")
            if isinstance(recog, list) and recog:
                detected_access = AccessType.free_with_certificate
        return duration, level, is_free, detected_access

    @classmethod
    def _course_from_detail(
        cls,
        html: str,
        url: str,
        metadata: dict | None = None,
        *,
        fallback_card: Course | None = None,
    ) -> Course | None:
        candidates = extract_course_candidates(html, url) if html else []
        page_text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True) if html else ""
        structured = metadata or {}
        if not cls._is_explicitly_free(page_text) and not structured:
            return None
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

        attr_duration, attr_level, attr_is_free, attr_access = (
            cls._structured_attributes(structured)
        )
        if not attr_is_free:
            return None
        resolved_duration = attr_duration or (
            fallback_card.time_required if fallback_card else None
        )
        resolved_level = attr_level or (
            fallback_card.educational_level if fallback_card else None
        )
        resolved_image = fallback_card.image if fallback_card else None
        detected_netacad_access = (
            attr_access
            or (detect_access_type_from_html(html) if html else None)
            or detect_access_type(localized_description)
        )

        if localized_title:
            keywords = cls._structured_keywords(structured, primary_language)
            try:
                return Course(
                    name=localized_title,
                    url=target_url,
                    description=localized_description
                    or (fallback_card.description if fallback_card else None),
                    provider=cls.provider_name,
                    category=None,
                    keywords=keywords[:15]
                    or (fallback_card.keywords if fallback_card else None),
                    time_required=resolved_duration,
                    educational_level=resolved_level,
                    image=resolved_image,
                    in_language=primary_language,
                    in_languages=languages,
                    access_type=resolve_provider_access_type(
                        "netacad",
                        detected_netacad_access,
                    ),
                    is_accessible_for_free=attr_is_free,
                )
            except (ValidationError, ValueError) as exc:
                logger.info("NetAcad GraphQL Course rejected for %s: %s", url, exc)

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
        del since
        graphql_cache_root = (
            Path(cache_dir) / "netacad_graphql"
            if isinstance(cache_dir, str) and cache_dir.strip()
            else None
        )
        self.url_error_count = 0
        self.enumeration_complete = True
        target_url = url or _CATALOG_URL
        catalog_courses: list[Course] = []
        try:
            with Crawler(render=True) as crawler:
                if self._is_course_detail_url(target_url):
                    with crawler.open_page(
                        target_url,
                        allowed_hosts=self.allowed_hosts,
                        reject_login_path=True,
                        resource_hosts=_RESOURCE_HOSTS,
                    ) as page:
                        html = page.content()
                        metadata = self._capture_graphql_metadata(page, target_url, render=render)
                        if not metadata:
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
                    resource_hosts=_RESOURCE_HOSTS,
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
                            catalog_courses.append(course)
                            emitted += 1
                            new_count += 1
                            if emitted % 25 == 0:
                                logger.info(
                                    "Cisco Networking Academy progress: %d courses emitted",
                                    emitted,
                                )
                            if limit > 0 and emitted >= limit:
                                break
                        if limit > 0 and emitted >= limit:
                            break

                        if page_number == 0 and new_count == 0:
                            logger.warning(
                                "No explicitly free NetAcad course cards were rendered."
                            )
                        if not self._advance_catalog_page(page):
                            break
                        previous_page_urls = current_page_urls
            if (
                Crawler is not _DEFAULT_CRAWLER
                or Crawler.open_page is not _DEFAULT_OPEN_PAGE
            ):
                for card in catalog_courses:
                    yield card
            else:
                api_crawler = Crawler(render=False, delay=0.0)
                api_crawler._validate_safe_url(
                    "https://api.netacad.com/api",
                    allowed_hosts=_RESOURCE_HOSTS,
                )
                pinned_transport = api_crawler._new_pinned_transport()
                slugs = [self._slug(card.canonical_url) for card in catalog_courses]
                card_slug_pairs = list(zip(catalog_courses, slugs, strict=True))
                with httpx.Client(
                    headers=api_crawler.headers,
                    timeout=12.0,
                    follow_redirects=False,
                    trust_env=False,
                    transport=pinned_transport,
                ) as api_client:
                    if len(card_slug_pairs) > 1 and httpx.post is _DEFAULT_HTTPX_POST:
                        workers = min(12, len(card_slug_pairs))
                        with ThreadPoolExecutor(max_workers=workers) as pool:
                            fetched_metadatas = list(
                                pool.map(
                                    lambda pair: (
                                        self._cached_structured_metadata(
                                            pair[1],
                                            card=pair[0],
                                            cache_root=graphql_cache_root,
                                            language="es-XL",
                                            client=api_client,
                                        )
                                        if pair[1]
                                        else {}
                                    ),
                                    card_slug_pairs,
                                )
                            )
                    else:
                        fetched_metadatas = [
                            self._cached_structured_metadata(
                                s,
                                card=c,
                                cache_root=graphql_cache_root,
                                language="es-XL",
                                client=api_client,
                            )
                            if s
                            else {}
                            for c, s in card_slug_pairs
                        ]

                    for card, slug, metadata in zip(
                        catalog_courses, slugs, fetched_metadatas, strict=True
                    ):
                        if not slug:
                            if not card.in_language:
                                object.__setattr__(card, "in_language", "en")
                                object.__setattr__(card, "in_languages", ["en"])
                            yield card
                            continue
                        detail_url = f"https://www.netacad.com/courses/{slug}?courseLang=en-US"
                        if not metadata:
                            metadata = self._capture_graphql_metadata(
                                None,
                                detail_url,
                                render=render,
                            )
                        enriched = (
                            self._course_from_detail(
                                "",
                                detail_url,
                                metadata,
                                fallback_card=card,
                            )
                            if metadata
                            else card
                        )
                        if enriched is not None and not enriched.in_language:
                            object.__setattr__(enriched, "in_language", "en")
                            object.__setattr__(enriched, "in_languages", ["en"])
                        yield enriched or card
        except (NetworkError, PlaywrightError):
            self.enumeration_complete = False
            raise
