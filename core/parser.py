"""Course-page parsing and safe DOM fallback."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import tempfile
import threading as _parser_threading
import unicodedata
import urllib.parse
import warnings
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import datetime
from typing import Any, TypedDict

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from bs4.element import Tag
from pydantic import ValidationError

from core.extractor import (
    detect_access_type_from_html,
    enrich_course_candidate_from_html,
    extract_course_candidates,
    extract_ssr_json_candidates,
    get_parsed_html,
    has_catalog_primary_type,
    has_explicit_course_badge_evidence,
    is_usable_description_text,
    resolve_fallback_language,
)
from core.manifest import _compile_safe_pattern
from core.quality import is_placeholder_course_title
from schemas.models import AccessType, Course, clean_text_field, resolve_category
from utils.logger import get_logger

_HTML_TREE_PARSER = (
    "lxml" if importlib.util.find_spec("lxml") is not None else "html.parser"
)

logger = get_logger(__name__)


class CatalogCardHint(TypedDict):
    url: str
    title: str
    summary: str
    duration_hint: str | None
    level_hint: str | None
    category_hint: str | None
    cluster_verified: bool
    summary_unique: bool


warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

_NON_HTML_RESOURCE_EXTENSIONS = (
    ".xml",
    ".gz",
    ".pdf",
    ".zip",
    ".rar",
    ".7z",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".mp4",
    ".mp3",
    ".wav",
    ".avi",
    ".mov",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".csv",
    ".rss",
    ".atom",
    ".css",
    ".js",
    ".woff",
    ".woff2",
)

_NON_COURSE_PATHS = {
    "about",
    "auth",
    "aviso-legal",
    "cart",
    "checkout",
    "contact",
    "cookie-policy",
    "cookies",
    "faq",
    "faqs",
    "help",
    "institution_detail",
    "institution-detail",
    "institutions",
    "legal",
    "mapa-web",
    "mapa_web",
    "log-in",
    "log_in",
    "login",
    "politica-cookies",
    "politica-de-cookies",
    "politica-de-privacidad",
    "politica-privacidad",
    "privacy",
    "privacy-policy",
    "register",
    "search",
    "sign-in",
    "sign_in",
    "sign-up",
    "sign_up",
    "signin",
    "signup",
    "support",
    "terms",
    "terms-of-service",
}
_GENERIC_COURSE_TITLES = {
    "about this course",
    "breadcrumb",
    "breadcrumbs",
    "footer",
    "footer navigation",
    "header navigation",
    "main menu",
    "main navigation",
    "navigation",
    "primary navigation",
    "secondary navigation",
    "skip to content",
    "skip to main content",
    "topic outline",
    "topics outline",
    "weekly outline",
    "activity info",
    "activity information",
    "all courses",
    "about us",
    "contact",
    "contact us",
    "contact details",
    "contactenos",
    "browse",
    "browse courses",
    "catalog",
    "catalog of courses",
    "catalogo",
    "catalogo de cursos",
    "catalogue",
    "course",
    "course catalog",
    "course info",
    "course information",
    "course overview",
    "course summary",
    "courses",
    "cursos",
    "duration",
    "length",
    "learning objectives",
    "methodology",
    "structure",
    "info",
    "audience",
    "level",
    "nivel",
    "duracion",
    "duración",
    "durée",
    "duração",
    "learn",
    "learning catalog",
    "dates",
    "guides",
    "home",
    "homepage",
    "home page",
    "inicio",
    "pagina de inicio",
    "pagina inicial",
    "início",
    "página de inicio",
    "página inicial",
    "accueil",
    "training",
    "training courses",
    "recommended curriculum",
    "enrolment options",
    "enrollment options",
    "enrolment information",
    "enrollment information",
    "opciones de matriculacion",
    "opciones de inscripcion",
    "detalles del curso",
    "informacion de la actividad",
    "informacion del curso",
    "resumen del curso",
    "informacao da atividade",
    "informacao do curso",
    "detalhes da atividade",
    "detalhes do curso",
    "informacoes da atividade",
    "informacoes do curso",
    "resumo do curso",
    "opcoes de inscricao",
    "opcoes de matricula",
    "objetivos de aprendizaje",
    "objetivos de aprendizagem",
    "objetivu aprendizajen",
    "durasaun",
    "objetivos",
    "metodologia",
    "metodolojia",
    "estrutura",
    "siganos",
    "follow us",
    "audiência",
    "audiensia",
    "longueur",
    "details du cours",
    "details de l activite",
    "informations de l activite",
    "informations du cours",
    "informations sur le cours",
    "resume de l activite",
    "resume du cours",
}


def _normalized_page_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(
        "".join(
            character
            for character in decomposed
            if not unicodedata.combining(character)
        )
        .replace("'", " ")
        .replace("-", " ")
        .split()
    )


def _is_generic_course_title(title: str | None) -> bool:
    if not title:
        return True
    normalized = _normalized_page_text(title).strip(" .:-–—")
    if normalized in _GENERIC_COURSE_TITLES:
        return True
    return bool(
        re.fullmatch(r"informaci\w*\s+(?:del|de)\s+curso", normalized)
        or
        re.fullmatch(
            r"[^:]{1,100}:\s*(?:learning catalog|catalog|catalogue|course catalog|"
            r"catalog of courses|catalogo(?: de cursos)?)",
            normalized,
        )
        or re.fullmatch(
            r"(?:all\s+)?(?:training\s*(?:&|and)\s*certifications|"
            r"cursos(?:\s+gratuitos)?(?:\s+de\s+.+)?|"
            r"welcome to .{1,80} curriculum)",
            normalized,
        )
        or re.fullmatch(
            r"unlimited access to over \d+ free learning resources(?: on .+)?",
            normalized,
        )
        or re.fullmatch(r"over \d+ free learning resources(?: .+)?", normalized)
    )


_HIDDEN_HEADING_CLASSES = frozenset(
    {
        "accesshide",
        "d-none",
        "hidden",
        "hide",
        "screen-reader-only",
        "screen-reader-text",
        "sr-only",
        "u-visually-hidden",
        "visually-hidden",
        "visuallyhidden",
    }
)


def _is_navigation_or_hidden_heading(tag: Tag) -> bool:
    if str(tag.attrs.get("aria-hidden", "")).casefold() == "true":
        return True
    raw_cls: object = tag.attrs.get("class", [])
    cls_tokens = (
        {str(c).casefold() for c in raw_cls}
        if isinstance(raw_cls, list)
        else set(str(raw_cls).casefold().split())
    )
    if tag.name != "h1" and cls_tokens & _HIDDEN_HEADING_CLASSES:
        return True
    for parent in tag.parents:
        if not isinstance(parent, Tag):
            continue
        role = str(parent.attrs.get("role", "")).casefold()
        if parent.name in {"nav", "footer", "aside"} or role in {
            "navigation",
            "contentinfo",
            "menubar",
            "menu",
        }:
            return True
        if tag.name != "h1" and parent.name == "header":
            return True
    return False


def _clean_heading_candidate(tag: Tag | None) -> str | None:
    if tag is None:
        return None
    title = clean_text_field(tag.get_text(" ", strip=True))
    if title:
        title = re.sub(r"^[^\w]+", "", title)
    return title or None


def _course_title_from_page(
    soup: BeautifulSoup,
    url: str | None = None,
) -> str | None:
    main = soup.find(["main", "article"]) or soup.find(
        id=re.compile("region-main", re.I)
    )
    detail_page = url is not None and _is_course_detail_path(url)

    ordered_headings: list[Tag] = []
    seen_ids: set[int] = set()
    all_h1 = soup.find_all("h1")
    candidates_pool: list[Tag] = []
    if isinstance(main, Tag):
        candidates_pool.extend(main.find_all("h1"))
    candidates_pool.extend(
        h for h in all_h1 if h.find_parent("header") is None
    )
    if isinstance(main, Tag):
        candidates_pool.extend(main.find_all("h2"))
    candidates_pool.extend(all_h1)
    candidates_pool.extend(soup.find_all("h2"))
    for h in candidates_pool:
        if id(h) not in seen_ids and not _is_navigation_or_hidden_heading(h):
            seen_ids.add(id(h))
            ordered_headings.append(h)

    if ordered_headings and not detail_page:
        first_title = _clean_heading_candidate(ordered_headings[0])
        return (
            first_title
            if first_title and not _is_generic_course_title(first_title)
            else None
        )

    if detail_page:
        for h in ordered_headings:
            if h.name != "h1":
                continue
            primary_title = _clean_heading_candidate(h)
            if primary_title and not _is_generic_course_title(primary_title):
                return primary_title

        raw_title = (
            Parser._meta_content(soup, property_name="og:title")
            or Parser._meta_content(
                soup, property_name="twitter:title", name=True
            )
        )
        if not raw_title:
            title_tag = soup.find("title")
            raw_title = (
                title_tag.get_text(" ", strip=True)
                if title_tag is not None
                else None
            )
        title = clean_text_field(raw_title)
        if title:
            pieces = re.split(r"\s+(?:\||·|—|–|-)\s+", title)
            for piece in pieces:
                candidate = piece.strip()
                if ":" in candidate:
                    before, after = (
                        part.strip() for part in candidate.split(":", 1)
                    )
                    if _is_generic_course_title(
                        before
                    ) and not _is_generic_course_title(after):
                        candidate = after
                    elif _is_generic_course_title(
                        after
                    ) and not _is_generic_course_title(before):
                        candidate = before
                if candidate and not _is_generic_course_title(candidate):
                    return candidate

    for heading in ordered_headings:
        title = _clean_heading_candidate(heading)
        if title and not _is_generic_course_title(title):
            return title

    return None


def _same_resource(candidate_url: str | None, page_url: str) -> bool:
    if not candidate_url:
        return False
    try:
        candidate = urllib.parse.urlsplit(urllib.parse.urljoin(page_url, candidate_url))
        page = urllib.parse.urlsplit(page_url)
    except ValueError:
        return False
    candidate_query = tuple(
        sorted(urllib.parse.parse_qsl(candidate.query, keep_blank_values=True))
    )
    page_query = tuple(sorted(urllib.parse.parse_qsl(page.query, keep_blank_values=True)))
    return (
        candidate.scheme.casefold() == page.scheme.casefold()
        and candidate.netloc.casefold() == page.netloc.casefold()
        and candidate.path.rstrip("/") == page.path.rstrip("/")
        and candidate_query == page_query
    )


def _is_institutional_about_path(path: str) -> bool:
    segments = [
        urllib.parse.unquote(segment).casefold()
        for segment in path.strip("/").split("/")
        if segment
    ]
    if not segments or segments[-1] not in {"about", "about-us"}:
        return False
    prefix = segments[:-1]
    return not prefix or (
        len(prefix) == 1
        and re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", prefix[0]) is not None
    )


def _is_course_detail_path(url: str) -> bool:
    parsed_url = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parsed_url.query, keep_blank_values=True)
    path = urllib.parse.unquote(parsed_url.path).casefold()
    if (
        re.search(r"/(?:course/view|course/info|enrol/index)\.php$", path)
        and bool(query.get("id", [""])[0])
    ):
        return True
    if (
        re.search(r"/(?:course|curso)[_-]?details?(?:\.php)?$", path)
        and any(
            bool(query.get(k, [""])[0])
            for k in ("courseid", "course_id", "cid", "id")
        )
    ):
        return True
    segments = [
        urllib.parse.unquote(segment).casefold()
        for segment in parsed_url.path.strip("/").split("/")
        if segment
    ]
    for index, segment in enumerate(segments):
        tail = segments[index + 1 :]
        if segment in {"course", "courses", "curso", "cursos"} and tail:
            if segment in {"cursos"} and len(tail) >= 2 and tail[0] == "view":
                return True
            if tail[0].startswith("course-v1:"):
                return len(tail) == 1 or (len(tail) == 2 and tail[1] == "about")
            if len(tail) == 2 and tail[1] == "about":
                return bool(tail[0] and tail[0] not in {"index.php", "view.php"})
        if (
            segment == "training"
            and len(tail) >= 2
            and tail[0] in {"module", "modules", "path", "paths"}
            and tail[1]
        ):
            return True
        if (
            segment in {
                "activity",
                "learn",
                "learning-journeys",
                "learning-paths",
                "path",
                "paths",
            }
            and len(tail) == 1
            and tail[0]
            and tail[0] not in {"all", "browse", "catalog", "list"}
        ):
            return True
    if (
        len(segments) == 2
        and segments[0] not in _NON_COURSE_PATHS
        and re.fullmatch(r"[a-z]{2,8}-\d{2,4}[a-z]?", segments[1]) is not None
    ):
        return True
    return False


def course_info_fallback_url(url: str) -> str | None:
    parsed = urllib.parse.urlsplit(url)
    if not parsed.path.casefold().endswith("/course/view.php"):
        return None
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if not query.get("id", [""])[0]:
        return None
    path = parsed.path[: -len("view.php")] + "info.php"
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, path, parsed.query, "")
    )


_PASSWORD_INPUT_RE = re.compile(r"password", re.I)
_REGION_MAIN_ID_RE = re.compile("region-main", re.I)


_PARSER_CACHE_LOCAL = _parser_threading.local()


def _freeze_parser_cache_arg(val: object) -> object:
    if isinstance(val, (set, frozenset)):
        return frozenset(str(x).casefold() for x in val)
    if isinstance(val, (list, tuple)):
        return tuple(str(x).casefold() for x in val)
    return val


class Parser:
    @staticmethod
    def parse_html(html: str) -> BeautifulSoup:
        return get_parsed_html(html).soup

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
    def extract_catalog_links(
        soup: BeautifulSoup,
        base_url: str,
        *,
        max_results: int = 200,
        allowed_hosts: Collection[str] | None = None,
        same_site: Callable[[str, str], bool] | None = None,
    ) -> list[str]:
        def _compute_links() -> list[str]:
            """Prioritize likely course/detail links while retaining query identifiers."""
            norm_allowed = (
                tuple(sorted({str(h).casefold().rstrip(".") for h in allowed_hosts}))
                if allowed_hosts is not None
                else None
            )
            same_site_tag: str | None = (
                None
                if same_site is None
                else str(getattr(same_site, "__qualname__", None) or repr(same_site))
            )
            cache_key = (base_url, max_results, norm_allowed, same_site_tag)
            soup_links: (
                dict[tuple[str, int, tuple[str, ...] | None, str | None], list[str]]
                | None
            ) = soup.__dict__.get("_cdexer_links")
            if soup_links is not None and cache_key in soup_links:
                return list(soup_links[cache_key])
            base_host = (urllib.parse.urlsplit(base_url).hostname or "").casefold()
            permitted_hosts = {
                host.casefold().rstrip(".") for host in (allowed_hosts or ())
            }
            route_markers = {
                "activity",
                "asignatura",
                "asignaturas",
                "catalog",
                "catalogue",
                "catalogo",
                "category",
                "collection",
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
                "product-category",
                "program",
                "programs",
                "programa",
                "programas",
                "training",
            }
            query_identifiers = {
                "category_ids",
                "categoryid",
                "cid",
                "collection_id",
                "course_id",
                "courseid",
                "id",
                "path_id",
            }
            blocked_segments = _NON_COURSE_PATHS | {
                "account",
                "admin",
                "about-us",
                "badges",
                "calendar",
                "mod",
                "pricing",
                "tag",
                "theme",
                "themes",
                "user",
            }
            best_by_url: dict[str, tuple[int, int, bool, str]] = {}
            pagination_links: list[tuple[int, str]] = []
            single_segment_cards: dict[str, tuple[int, str, str, bool]] = {}
            card_hints = {
                hint["url"]: hint
                for hint in Parser.extract_catalog_cards(
                    soup,
                    base_url,
                    allowed_hosts=allowed_hosts,
                    same_site=same_site,
                )
            }
            main = soup.find(["main", "article"]) or soup.body

            for position, anchor in enumerate(soup.find_all("a", href=True)):
                href = str(anchor["href"]).strip()
                parsed_href = urllib.parse.urlsplit(href)
                if parsed_href.scheme and parsed_href.scheme.casefold() not in {"http", "https"}:
                    continue
                absolute = urllib.parse.urljoin(base_url, href)
                parsed = urllib.parse.urlsplit(absolute)
                host = (parsed.hostname or "").casefold().rstrip(".")
                if (
                    parsed.scheme.casefold() not in {"http", "https"}
                    or (
                        host != base_host
                        and not any(
                            host == allowed or host.endswith(f".{allowed}")
                            for allowed in permitted_hosts
                        )
                        and not (same_site is not None and same_site(base_host, host))
                    )
                ):
                    continue
                url = urllib.parse.urlunsplit(
                    (parsed.scheme, parsed.netloc, parsed.path, parsed.query, "")
                )
                segments = [
                    part for part in parsed.path.strip("/").split("/") if part
                ]
                lowered_segments = [part.casefold() for part in segments]
                if (
                    not segments
                    or parsed.path.casefold().endswith(_NON_HTML_RESOURCE_EXTENSIONS)
                    or lowered_segments[0] in blocked_segments
                    or any(seg in {"user", "mod"} for seg in lowered_segments[:-1])
                    or _is_institutional_about_path(parsed.path)
                ):
                    continue
                segment_names = {part.casefold() for part in segments}
                query_keys = {
                    key.casefold() for key, _ in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
                }
                query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
                pagination_query_keys = {
                    "offset",
                    "page",
                    "page_index",
                    "pageindex",
                    "page_number",
                    "pagenumber",
                    "p",
                    "start",
                }
                anchor_classes: object = anchor.attrs.get("class", [])
                class_tokens = (
                    {str(value).casefold() for value in anchor_classes}
                    if isinstance(anchor_classes, list)
                    else {str(anchor_classes).casefold()}
                )
                parent_pagination = any(
                    isinstance(parent, Tag)
                    and "pagination"
                    in " ".join(
                        str(value)
                        for value in (
                            parent.attrs.get("class", [])
                            if isinstance(parent.attrs.get("class", []), list)
                            else [parent.attrs.get("class", "")]
                        )
                    ).casefold()
                    for parent in anchor.parents
                )
                relation: object = anchor.attrs.get("rel", [])
                relation_tokens = (
                    {str(value).casefold() for value in relation}
                    if isinstance(relation, list)
                    else {str(relation).casefold()}
                )
                pagination_marker = bool(
                    class_tokens.intersection({"page-link", "pagination", "pager"})
                    or parent_pagination
                    or "next" in relation_tokens
                    or "prev" in relation_tokens
                    or "previous" in relation_tokens
                    or re.search(
                        r"\b(?:next|previous|prev)\s+page\b",
                        str(anchor.attrs.get("aria-label", "")),
                        re.IGNORECASE,
                    )
                )
                same_path_pagination = (
                    host == base_host
                    and parsed.path == urllib.parse.urlsplit(base_url).path
                    and query_keys.intersection(pagination_query_keys)
                    and pagination_marker
                )
                if same_path_pagination:
                    if any(
                        key.casefold() in pagination_query_keys and value.strip()
                        for key, value in query_pairs
                    ):
                        pagination_links.append((position, url))
                    continue
                card_class = False
                class_text = ""
                for depth, parent in enumerate(anchor.parents):
                    if depth >= 5:
                        break
                    if not isinstance(parent, Tag):
                        continue
                    classes = parent.attrs.get("class")
                    class_text = (
                        " ".join(classes).casefold()
                        if isinstance(classes, list)
                        else str(classes or "").casefold()
                    )
                    if (
                        parent.name in {"article", "li"}
                        or any(token in class_text for token in ("course", "card", "views-row", "tile"))
                    ):
                        card_class = True
                        break

                score = 0
                if segment_names.intersection(route_markers) or any(
                    part.casefold().startswith("course-v1:") for part in segments
                ):
                    score += 5
                if query_keys.intersection(query_identifiers):
                    score += 4
                if card_class:
                    score += 2
                if url in card_hints:
                    score += 100
                in_navigation = any(
                    isinstance(parent, Tag)
                    and (
                        parent.name in {"header", "nav", "footer", "aside"}
                        or str(parent.attrs.get("role", "")).casefold() == "navigation"
                    )
                    for parent in anchor.parents
                )
                if (
                    main is not None
                    and main in anchor.parents
                    and not in_navigation
                ):
                    score += 10
                if len(segments) == 1 and card_class:
                    prev_sc = single_segment_cards.get(url)
                    if prev_sc is None or (prev_sc[3] and not in_navigation):
                        single_segment_cards[url] = (
                            position,
                            url,
                            class_text,
                            in_navigation,
                        )
                if score:
                    candidate_item = (score, position, in_navigation, url)
                    prev_item = best_by_url.get(url)
                    if prev_item is None or (
                        (not in_navigation, score, -position)
                        > (not prev_item[2], prev_item[0], -prev_item[1])
                    ):
                        best_by_url[url] = candidate_item

            repeated_card_slugs = len(single_segment_cards) >= 2
            if repeated_card_slugs:
                for position, url, _, in_navigation in single_segment_cards.values():
                    sc_val = 15 if url in card_hints else 3
                    prev_item = best_by_url.get(url)
                    if prev_item is None or (
                        (not in_navigation, sc_val, -position)
                        > (not prev_item[2], prev_item[0], -prev_item[1])
                    ):
                        best_by_url[url] = (sc_val, position, in_navigation, url)
            ranked = list(best_by_url.values())
            content_candidates_exist = any(
                not in_navigation for _, _, in_navigation, _ in ranked
            )
            ranked.sort(
                key=lambda item: (
                    int(content_candidates_exist and item[2]),
                    -item[0],
                    item[1],
                )
            )
            if content_candidates_exist:
                ranked = [item for item in ranked if not item[2]]
            pagination_urls = list(
                dict.fromkeys(url for _, url in sorted(pagination_links))
            )
            pagination_url_set = set(pagination_urls)
            ranked_urls = [
                url
                for _, _, _, url in ranked
                if url not in pagination_url_set
            ]
            regular_limit = max(0, max_results - min(max_results, len(pagination_urls)))
            result_urls = [
                *ranked_urls[:regular_limit],
                *pagination_urls[:max_results],
            ]
            links_store: dict[
                tuple[str, int, tuple[str, ...] | None, str | None], list[str]
            ] = soup.__dict__.setdefault("_cdexer_links", {})
            links_store[cache_key] = result_urls
            return list(result_urls)

        if not isinstance(soup, BeautifulSoup):
            return _compute_links()
        cache_key = (_freeze_parser_cache_arg(base_url), _freeze_parser_cache_arg(max_results), _freeze_parser_cache_arg(allowed_hosts), _freeze_parser_cache_arg(same_site),)
        l_ring: list[tuple[Tag, object, list[str]]] | None = getattr(
            _PARSER_CACHE_LOCAL, 'links_ring', None
        )
        if l_ring is None:
            l_ring = []
            _PARSER_CACHE_LOCAL.links_ring = l_ring
        for idx, (c_soup, c_key, c_val) in enumerate(l_ring):
            if c_soup is soup and c_key == cache_key:
                if idx > 0:
                    l_ring.insert(0, l_ring.pop(idx))
                return list(c_val)
        computed = _compute_links()
        l_ring.insert(0, (soup, cache_key, list(computed)))
        if len(l_ring) > 8:
            l_ring.pop()
        return computed

    @staticmethod
    def extract_catalog_cards(
        soup: BeautifulSoup,
        base_url: str,
        *,
        allowed_hosts: Collection[str] | None = None,
        same_site: Callable[[str, str], bool] | None = None,
    ) -> list[CatalogCardHint]:
        """Return evidence from repeated course-card clusters in the main content."""
        norm_allowed = (
            tuple(sorted({str(h).casefold().rstrip(".") for h in allowed_hosts}))
            if allowed_hosts is not None
            else None
        )
        same_site_tag: str | None = (
            None
            if same_site is None
            else str(getattr(same_site, "__qualname__", None) or repr(same_site))
        )
        cards_key = (base_url, norm_allowed, same_site_tag)
        soup_cards: (
            dict[
                tuple[str, tuple[str, ...] | None, str | None],
                list[CatalogCardHint],
            ]
            | None
        ) = soup.__dict__.get("_cdexer_cards")
        if soup_cards is not None and cards_key in soup_cards:
            return [
                CatalogCardHint(
                    url=item["url"],
                    title=item["title"],
                    summary=item["summary"],
                    duration_hint=item["duration_hint"],
                    level_hint=item["level_hint"],
                    category_hint=item["category_hint"],
                    cluster_verified=item["cluster_verified"],
                    summary_unique=item["summary_unique"],
                )
                for item in soup_cards[cards_key]
            ]
        base_host = (urllib.parse.urlsplit(base_url).hostname or "").casefold()
        permitted_hosts = {
            host.casefold().rstrip(".") for host in (allowed_hosts or ())
        }
        main = soup.find(["main", "article"]) or soup.body or soup
        cards: list[tuple[tuple[str, tuple[str, ...]], str, str, str, str | None,
                          str | None, str | None]] = []
        seen_urls: set[str] = set()

        for anchor in main.find_all("a", href=True):
            container: Tag | None = None
            for parent in anchor.parents:
                if not isinstance(parent, Tag):
                    continue
                classes: list[str] | str = parent.attrs.get("class", [])
                class_text = (
                    " ".join(str(item) for item in classes).casefold()
                    if isinstance(classes, list)
                    else str(classes).casefold()
                )
                if parent.name in {"article", "li"} or any(
                    marker in class_text
                    for marker in ("card", "course", "tile", "views-row")
                ):
                    container = parent
                    break
                if parent is main:
                    break
            if container is None:
                continue
            if any(
                isinstance(parent, Tag)
                and (
                    parent.name in {"header", "nav", "footer", "aside"}
                    or str(parent.attrs.get("role", "")).casefold() == "navigation"
                )
                for parent in (container, *container.parents)
            ):
                continue

            href = str(anchor.get("href", "")).strip()
            parsed_href = urllib.parse.urlsplit(href)
            if parsed_href.scheme and parsed_href.scheme.casefold() not in {"http", "https"}:
                continue
            parsed = urllib.parse.urlsplit(urllib.parse.urljoin(base_url, href))
            host = (parsed.hostname or "").casefold().rstrip(".")
            if (
                parsed.scheme.casefold() not in {"http", "https"}
                or (
                    host != base_host
                    and not any(
                        host == allowed or host.endswith(f".{allowed}")
                        for allowed in permitted_hosts
                    )
                    and not (same_site is not None and same_site(base_host, host))
                )
            ):
                continue
            segments = [part for part in parsed.path.strip("/").split("/") if part]
            if (
                not segments
                or segments[0].casefold() in _NON_COURSE_PATHS
                or _is_institutional_about_path(parsed.path)
            ):
                continue
            url = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, parsed.query, "")
            )
            if url in seen_urls:
                continue
            title_element = container.find(["h2", "h3", "h4", "h5", "h6"])
            title = clean_text_field(
                title_element.get_text(" ", strip=True)
                if title_element is not None
                else anchor.get_text(" ", strip=True)
            )
            if not title or _is_generic_course_title(title):
                continue
            summary_element = container.find("p")
            if summary_element is None:
                summary_element = container.select_one(
                    "[class*='summary'], [class*='description'], [class*='excerpt']"
                )
            summary = (
                clean_text_field(summary_element.get_text(" ", strip=True))
                if summary_element is not None
                else None
            )
            card_text = " ".join(
                paragraph.get_text(" ", strip=True)
                for paragraph in container.find_all("p")
            ) or container.get_text(" ", strip=True)
            duration_match = re.search(
                r"(?:duration|length|time estimated|duraci[oó]n|tiempo estimado|"
                r"carga hor[aá]ria)\s*[:\-]?\s*([^|•·,;]{1,60})",
                card_text,
                re.IGNORECASE,
            )
            level_match = re.search(
                r"(?:level|difficulty|nivel|dificultad)\s*[:\-]?\s*([^|•·,;]{1,40})",
                card_text,
                re.IGNORECASE,
            )
            category_element = container.select_one(
                "[class*='category'], [class*='subject'], [class*='topic'], [class*='tag']"
            )
            category_hint = (
                clean_text_field(category_element.get_text(" ", strip=True))
                if category_element is not None
                else None
            )
            has_metadata = bool(
                duration_match
                or level_match
                or category_hint
                or container.select_one(
                    "time, [itemprop], [class*='meta'], [class*='date']"
                )
            )
            if not summary and not has_metadata:
                continue
            classes = container.attrs.get("class", [])
            class_signature = (
                tuple(sorted(str(item).casefold() for item in classes))
                if isinstance(classes, list)
                else (str(classes).casefold(),)
            )
            signature = (container.name, class_signature)
            cards.append(
                (
                    signature,
                    url,
                    title,
                    summary or "",
                    clean_text_field(duration_match.group(1)) if duration_match else None,
                    clean_text_field(level_match.group(1)) if level_match else None,
                    category_hint,
                )
            )
            seen_urls.add(url)

        clusters: dict[tuple[str, tuple[str, ...]], list[tuple[
            tuple[str, tuple[str, ...]], str, str, str, str | None, str | None, str | None
        ]]] = {}
        for card in cards:
            clusters.setdefault(card[0], []).append(card)

        hints: list[CatalogCardHint] = []
        for cluster in clusters.values():
            if len(cluster) < 3:
                continue
            summary_counts = Counter(
                " ".join(card[3].casefold().split())
                for card in cluster
                if card[3]
            )
            for _, url, title, summary, duration, level, category in cluster:
                hints.append(
                    {
                        "url": url,
                        "title": title,
                        "summary": summary,
                        "duration_hint": duration,
                        "level_hint": level,
                        "category_hint": category,
                        "cluster_verified": True,
                        "summary_unique": bool(
                            summary
                            and summary_counts[" ".join(summary.casefold().split())] == 1
                        ),
                    }
                )
        cards_store: dict[
            tuple[str, tuple[str, ...] | None, str | None],
            list[CatalogCardHint],
        ] = soup.__dict__.setdefault("_cdexer_cards", {})
        cards_store[cards_key] = hints
        return [
            CatalogCardHint(
                url=item["url"],
                title=item["title"],
                summary=item["summary"],
                duration_hint=item["duration_hint"],
                level_hint=item["level_hint"],
                category_hint=item["category_hint"],
                cluster_verified=item["cluster_verified"],
                summary_unique=item["summary_unique"],
            )
            for item in hints
        ]

    @staticmethod
    def detect_course_page(soup: BeautifulSoup) -> bool:
        return bool(
            extract_course_candidates(
                str(soup),
                "https://cursodex.invalid/course",
            )
        )

    @staticmethod
    def _has_explicit_non_course_segment(url: str) -> bool:
        raw_path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
        if raw_path.casefold().endswith(_NON_HTML_RESOURCE_EXTENSIONS):
            return True
        path = raw_path.strip("/")
        if not path:
            return False
        if _is_institutional_about_path(path):
            return True
        segs = [segment.casefold() for segment in path.split("/") if segment]
        if any(segment in (_NON_COURSE_PATHS - {"about"}) for segment in segs):
            return True
        return any(
            seg in {"user", "mod", "theme", "themes"} for seg in segs[:-1]
        )

    @staticmethod
    def _blocked_fallback_path(url: str) -> bool:
        path = urllib.parse.urlsplit(url).path.strip("/")
        if not path:
            return True
        return Parser._has_explicit_non_course_segment(url)

    @staticmethod
    def _meta_content(soup: BeautifulSoup, *, property_name: str, name: bool = False) -> str | None:
        attribute = "name" if name else "property"
        root: Tag = soup
        while isinstance(root.parent, Tag):
            root = root.parent
        ring: list[tuple[Tag, dict[tuple[str, str], str | None]]] | None = getattr(
            _PARSER_CACHE_LOCAL, "meta_ring", None
        )
        if ring is None:
            ring = []
            _PARSER_CACHE_LOCAL.meta_ring = ring
        meta_map: dict[tuple[str, str], str | None] | None = None
        for idx, (cached_root, cached_map) in enumerate(ring):
            if cached_root is root:
                if idx > 0:
                    ring.insert(0, ring.pop(idx))
                meta_map = cached_map
                break
        if meta_map is None:
            meta_map = {}
            for tag in root.find_all("meta"):
                if not isinstance(tag, Tag):
                    continue
                raw_content = tag.get("content")
                val = str(raw_content).strip() if raw_content else None
                for attr_key in ("property", "name"):
                    raw_attr = tag.get(attr_key)
                    if isinstance(raw_attr, str) and raw_attr:
                        meta_map.setdefault((attr_key, raw_attr), val)
            ring.insert(0, (root, meta_map))
            if len(ring) > 8:
                ring.pop()
        return meta_map.get((attribute, property_name))

    @staticmethod
    def _parse_dom_fallback(html: str, url: str, defaults: dict[str, Any] | None) -> Course | None:
        if Parser._blocked_fallback_path(url):
            return None

        soup = Parser.parse_html(html)
        title = _course_title_from_page(soup, url)
        if not title or _is_generic_course_title(title):
            return None

        description_candidates = [
            Parser._meta_content(soup, property_name="og:description"),
            Parser._meta_content(soup, property_name="description", name=True),
        ]
        main_content = (
            soup.find(["main", "article"])
            or soup.find(id=re.compile("region-main", re.I))
            or soup.body
            or soup
        )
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

        image = Parser._meta_content(soup, property_name="og:image")
        access_type = detect_access_type_from_html(html)

        values = enrich_course_candidate_from_html(
            {
                "name": title,
                "url": url,
                "description": description,
                "image": image,
                "review_notes": [
                    "Extraído mediante fallback DOM sin metadatos estructurados Course"
                ],
            },
            html,
            url,
        )
        if access_type is not None:
            values["access_type"] = access_type
        for key, value in (defaults or {}).items():
            if values.get(key) is None:
                values[key] = value
        if CoursehoodGate._is_catalog_page(html, url, values):
            return None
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
        if Parser._has_explicit_non_course_segment(url):
            return None
        candidates = extract_course_candidates(html, url)
        detected_access_type = detect_access_type_from_html(html)
        for candidate in candidates:
            values = dict(candidate)
            if _is_generic_course_title(values.get("name")):
                continue
            if CoursehoodGate._is_catalog_page(html, url, values):
                continue
            if values.get("access_type") is None and detected_access_type is not None:
                values["access_type"] = detected_access_type
            for key, value in (defaults or {}).items():
                if values.get(key) is None:
                    values[key] = value
            values = enrich_course_candidate_from_html(values, html, url)
            try:
                return Course(**values)
            except ValidationError as exc:
                logger.info("Structured Course candidate rejected for %s: %s", url, exc)

        if not candidates and allow_dom_fallback:
            return Parser._parse_dom_fallback(html, url, defaults)
        return None


_COURSE_CODE_PAIR_RE = re.compile(
    r"Course\s+Code\s*</(?:p|dt|th|span|div)>\s*<(?:p|dd|td|span|div)[^>]*>\s*([A-Za-z0-9_-]+)\s*</",
    re.IGNORECASE,
)


class CoursehoodGate:
    """Require course evidence before accepting declarative catalog pages."""

    _CURRICULUM_SIGNALS = (
        "asignatura",
        "assignment",
        "assignments",
        "assessment",
        "bibliografia",
        "bibliography",
        "chapter",
        "chapters",
        "courseware",
        "ejercicio",
        "ejercicios",
        "exam",
        "exams",
        "lecture",
        "lectures",
        "reading",
        "readings",
        "subject",
        "subjects",
        "aula",
        "badge",
        "capitulo",
        "certificate",
        "certificado",
        "certification",
        "certificacao",
        "carga horaria",
        "course content",
        "contenido del curso",
        "conteudo do curso",
        "constancia",
        "curriculum",
        "docente",
        "duration",
        "duracion",
        "durée",
        "ementa",
        "enroll",
        "hours",
        "horas",
        "horas",
        "inscreva se",
        "inscribete",
        "inscribirse",
        "inscription",
        "inscrivez vous",
        "instructor",
        "lesson",
        "leccion",
        "lecciones",
        "lecon",
        "lecons",
        "learning objective",
        "matriculate",
        "matricularse",
        "module",
        "modulo",
        "modulos",
        "nivel",
        "objectifs d apprentissage",
        "objetivos de aprendizaje",
        "objectivos de aprendizaje",
        "objectivos de aprendizagem",
        "pathway",
        "plan de estudios",
        "programme",
        "programme du cours",
        "programa",
        "professeur",
        "profesor",
        "professor",
        "quiz",
        "que aprenderas",
        "que aprendera",
        "requirements",
        "requisitos",
        "self paced",
        "semanas",
        "skills",
        "syllabus",
        "temario",
        "training",
        "unit",
        "unidad",
        "unidades",
        "weeks",
        "what you ll learn",
        "what you will learn",
        "gratuito",
        "gratis",
    )

    @classmethod
    def _curriculum_signal_hits(cls, text: str) -> set[str]:
        normalized = _normalized_page_text(text)
        return {
            signal
            for signal in cls._CURRICULUM_SIGNALS
            if re.search(
                rf"(?<![a-z0-9]){re.escape(_normalized_page_text(signal))}(?![a-z0-9])",
                normalized,
            )
        }

    @classmethod
    def _has_individual_course_evidence(
        cls,
        html: str,
        candidate: dict[str, Any] | Course | None = None,
    ) -> bool:
        doc = get_parsed_html(html)
        if doc.curriculum_hits is None:
            soup = doc.soup
            main = soup.find(["main", "article"]) or soup.body or soup
            doc.curriculum_hits = len(cls._curriculum_signal_hits(main.get_text(" ", strip=True)))
        if doc.curriculum_hits >= 2:
            return True
        if isinstance(candidate, Course):
            candidate_url = candidate.url
            return bool(
                candidate.time_required
                or candidate.course_prerequisites
                or _is_course_detail_path(candidate_url)
            )
        if isinstance(candidate, dict):
            if (
                candidate.get("time_required")
                or candidate.get("course_prerequisites")
                or (
                    isinstance(candidate.get("url"), str)
                    and _is_course_detail_path(candidate["url"])
                )
            ):
                return True
            name = clean_text_field(candidate.get("name"))
            description = clean_text_field(candidate.get("description"))
            return bool(
                name
                and not _is_generic_course_title(name)
                and description
                and len(description) >= 60
            )
        return False

    @classmethod
    def _is_catalog_page(
        cls,
        html: str,
        url: str,
        candidate: dict[str, Any] | Course | None = None,
    ) -> bool:
        soup = get_parsed_html(html).soup
        title = (
            candidate.name if isinstance(candidate, Course)
            else candidate.get("name") if isinstance(candidate, dict)
            else None
        ) or _course_title_from_page(soup)
        if _is_generic_course_title(title):
            return True

        is_primary_catalog_type = has_catalog_primary_type(html)
        if is_primary_catalog_type:
            candidate_url = (
                candidate.canonical_url if isinstance(candidate, Course)
                else candidate.get("url") if isinstance(candidate, dict)
                else None
            )
            if not _same_resource(candidate_url, url) or not cls._has_individual_course_evidence(
                html, candidate
            ):
                return True

        links = Parser.extract_catalog_links(
            soup,
            url,
            max_results=200,
        )
        detail_links = {
            link
            for link in links
            if not _same_resource(link, url)
        }
        if len(detail_links) >= 2:
            main = soup.find(["main", "article"]) or soup.body or soup
            page_text = _normalized_page_text(main.get_text(" ", strip=True))
            headings = main.find_all(["h1", "h2"])
            page_path = urllib.parse.urlsplit(url).path.casefold().rstrip("/")
            is_catalog_route = (
                page_path.endswith(
                    (
                        "/browse",
                        "/catalog",
                        "/catalogue",
                        "/catalogo",
                        "/course",
                        "/course/index.php",
                        "/courses",
                        "/courses/index.php",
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
                or "/browse/" in f"{page_path}/"
                or "/programs/" in f"{page_path}/"
            )
            has_collection_cues = bool(
                re.search(
                    r"\b(?:browse catalog|filter by|all available courses|"
                    r"\d+\s+(?:of\s+\d+\s+)?results)\b",
                    page_text,
                )
            )
            learning_path_listing = (
                "/learn/" in page_path
                and "learning path" in page_text
                and bool(re.search(r"\b\d+\s+(?:courses|cursos)\b", page_text))
            )
            repeated_card_cluster = (
                len(Parser.extract_catalog_cards(soup, url)) >= 3
            )
            repeated_course_grid = (
                len(headings) >= 15
                and len(
                    soup.select(
                        "article, [class*='course'], [class*='card'], .views-row"
                    )
                )
                >= 5
            )
            if (
                len(soup.find_all("h1")) >= 3
                or repeated_course_grid
                or (
                    repeated_card_cluster
                    and (is_catalog_route or page_path in {"", "/"})
                )
                or (is_catalog_route and has_collection_cues)
                or learning_path_listing
                or not cls._has_individual_course_evidence(html, candidate)
            ):
                return True
        return False

    @staticmethod
    def _apply_card_hint(
        candidate: dict[str, Any],
        hint: CatalogCardHint | None,
    ) -> dict[str, Any]:
        if hint is None or not hint["cluster_verified"]:
            return candidate
        enriched = dict(candidate)
        description = clean_text_field(enriched.get("description"))
        hint_summary = clean_text_field(hint["summary"])
        if (
            (
                not description
                or len(description) < 60
                or not is_usable_description_text(description)
            )
            and is_usable_description_text(hint_summary)
            and hint["summary_unique"]
            and len(hint_summary or "") >= 60
        ):
            enriched["description"] = hint_summary
        if not enriched.get("time_required") and hint["duration_hint"]:
            enriched["time_required"] = hint["duration_hint"]
        if not enriched.get("educational_level") and hint["level_hint"]:
            enriched["educational_level"] = hint["level_hint"]
        if not enriched.get("category") and hint["category_hint"]:
            category = resolve_category(
                category_hint=hint["category_hint"],
                keywords=[hint["category_hint"]],
                title=hint["title"],
            )
            if category != "Pendiente_Categoria":
                enriched["category"] = category
        return enriched

    @classmethod
    def _is_login_wall(cls, html: str, url: str | None = None) -> bool:
        soup = get_parsed_html(html).soup
        text = _normalized_page_text(soup.get_text(" ", strip=True))
        has_login_copy = bool(
            re.search(
                r"\b(?:login required|please log in|sign in to continue|"
                r"sign in to access|log in to access|inicia sesion para continuar|"
                r"inicia sesion para acceder|inicie sesion para continuar)\b",
                text,
            )
        )
        has_password = soup.find("input", attrs={"type": _PASSWORD_INPUT_RE})
        if not has_password and not has_login_copy:
            return False
        main = (
            soup.find(["main", "article"])
            or soup.find(id=_REGION_MAIN_ID_RE)
        )
        title = _course_title_from_page(soup, url)
        paragraphs = (
            [
                clean_text_field(paragraph.get_text(" ", strip=True))
                for paragraph in main.find_all("p")
                if not paragraph.find_parent("form")
            ]
            if isinstance(main, Tag)
            else []
        )
        summaries = (
            [
                clean_text_field(element.get_text(" ", strip=True))
                for element in main.select(".summary, [class*='description']")
                if not element.find_parent("form")
            ]
            if isinstance(main, Tag)
            else []
        )
        description = (
            Parser._meta_content(soup, property_name="og:description")
            or Parser._meta_content(soup, property_name="description", name=True)
            or " ".join(value for value in [*paragraphs, *summaries] if value)
        )
        if (
            url is not None
            and _is_course_detail_path(url)
            and title
            and not _is_generic_course_title(title)
            and description
            and len(description) >= 60
        ):
            return False
        return True

    @classmethod
    def _course_from_card_hint(
        cls,
        html: str,
        url: str,
        defaults: dict[str, Any],
        hint: CatalogCardHint | None,
    ) -> Course | None:
        if (
            hint is None
            or not hint["cluster_verified"]
            or not hint["summary_unique"]
            or len(hint["summary"]) < 80
            or not is_usable_description_text(hint["summary"])
            or _is_generic_course_title(hint["title"])
            or is_placeholder_course_title(hint["title"])
            or not cls._is_login_wall(html, url)
        ):
            return None
        if not _same_resource(hint["url"], url) or cls._is_catalog_page(html, url):
            return None
        if len(cls._curriculum_signal_hits(hint["summary"])) < 2:
            return None
        candidate = cls._apply_card_hint(
            {"name": hint["title"], "url": url},
            hint,
        )
        return cls.make_course(candidate, url, defaults)

    @staticmethod
    def _matches_badge_index(
        html: str,
        page_url: str,
        candidate_url: Any,
        badge_index: tuple[set[str], set[str]] | None,
    ) -> bool:
        if badge_index is None:
            return False
        b_slugs, b_codes = badge_index
        if not b_slugs and not b_codes:
            return False
        for raw_u in (page_url, candidate_url):
            if isinstance(raw_u, str) and raw_u:
                slug = (
                    urllib.parse.urlsplit(raw_u)
                    .path.rstrip("/")
                    .rsplit("/", 1)[-1]
                    .casefold()
                )
                if slug and slug in b_slugs:
                    return True
        if b_codes:
            m_code = _COURSE_CODE_PAIR_RE.search(html)
            if m_code and m_code.group(1).strip().upper() in b_codes:
                return True
        return False

    @classmethod
    def _rescue_badge_access_in_values(
        cls,
        values: dict[str, Any],
        html: str,
        page_url: str,
        badge_index: tuple[set[str], set[str]] | None = None,
    ) -> dict[str, Any]:
        current_access = values.get("access_type")
        if current_access not in {
            AccessType.free_no_certificate,
            AccessType.free_no_certificate.value,
        }:
            return values
        if has_explicit_course_badge_evidence(html, page_url=page_url) or cls._matches_badge_index(
            html,
            page_url,
            values.get("url") or values.get("canonical_url"),
            badge_index,
        ):
            updated = dict(values)
            updated["access_type"] = AccessType.free_with_certificate
            updated.pop("content_hash", None)
            return updated
        return values

    @classmethod
    def parse_page(
        cls,
        html: str,
        url: str,
        defaults: dict[str, Any],
        params: dict[str, Any],
        *,
        allow_dom_fallback: bool,
        card_hint: CatalogCardHint | None = None,
        badge_index: tuple[set[str], set[str]] | None = None,
    ) -> tuple[Course, str] | None:
        if _is_institutional_about_path(urllib.parse.urlsplit(url).path):
            return None
        for extractor_fn in (extract_course_candidates, extract_ssr_json_candidates):
            for candidate in extractor_fn(html, url):
                if _is_generic_course_title(candidate.get("name")):
                    continue
                if cls._is_catalog_page(html, url, candidate):
                    continue
                enriched = enrich_course_candidate_from_html(candidate, html, url)
                if enriched.get("is_accessible_for_free") is False:
                    return None
                merged_values = cls._rescue_badge_access_in_values(
                    cls._apply_card_hint(enriched, card_hint),
                    html,
                    url,
                    badge_index,
                )
                course = cls.make_course(
                    merged_values,
                    url,
                    defaults,
                )
                if course is not None:
                    return course, "structured"

        selectors = params.get("selectors")
        if isinstance(selectors, dict):
            selected = cls._parse_selectors(
                html,
                url,
                defaults,
                selectors,
                card_hint,
            )
            if selected is not None and not cls._is_catalog_page(html, url, selected):
                values = cls._rescue_badge_access_in_values(
                    cls._apply_card_hint(selected.model_dump(), card_hint),
                    html,
                    url,
                    badge_index,
                )
                parsed_course = cls.make_course(values, url, defaults)
                if parsed_course is not None:
                    return parsed_course, "selectors"

        if allow_dom_fallback:
            dom_course = cls._parse_heuristic_dom(
                html,
                url,
                defaults,
                params,
                card_hint,
            )
            if dom_course is not None:
                needs_badge_upgrade = (
                    dom_course.access_type is AccessType.free_no_certificate
                    and (
                        has_explicit_course_badge_evidence(html, page_url=url)
                        or cls._matches_badge_index(
                            html,
                            url,
                            dom_course.canonical_url,
                            badge_index,
                        )
                    )
                )
                if (
                    card_hint is None or not card_hint["cluster_verified"]
                ) and not needs_badge_upgrade:
                    return dom_course, "dom"
                values = cls._rescue_badge_access_in_values(
                    cls._apply_card_hint(dom_course.model_dump(), card_hint),
                    html,
                    url,
                    badge_index,
                )
                parsed_course = cls.make_course(values, url, defaults)
                if parsed_course is not None:
                    return parsed_course, "dom"
        card_course = cls._course_from_card_hint(html, url, defaults, card_hint)
        return (card_course, "card_hint") if card_course is not None else None

    @staticmethod
    def make_course(
        values: dict[str, Any],
        url: str,
        defaults: dict[str, Any],
    ) -> Course | None:
        course_values = dict(values)
        for key, value in defaults.items():
            if key == "in_language" and course_values.get(key) is None:
                course_values[key] = resolve_fallback_language(
                    value,
                    course_values.get("name"),
                    course_values.get("description"),
                )
            elif key == "provider" or course_values.get(key) is None:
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
        card_hint: CatalogCardHint | None = None,
    ) -> Course | None:
        title_selector = selectors.get("title")
        description_selector = selectors.get("description")
        if not isinstance(title_selector, str) or not isinstance(description_selector, str):
            return None
        soup = get_parsed_html(html).soup
        marker_selector = selectors.get("course_marker")
        if isinstance(marker_selector, str) and soup.select_one(marker_selector) is None:
            return None
        title_element = soup.select_one(title_selector)
        description_element = soup.select_one(description_selector)
        if title_element is None:
            return None
        title = clean_text_field(title_element.get_text(" ", strip=True))
        description = (
            clean_text_field(description_element.get_text(" ", strip=True))
            if description_element is not None
            else None
        )
        if (
            not description
            and card_hint is not None
            and card_hint["cluster_verified"]
            and card_hint["summary_unique"]
            and len(card_hint["summary"]) >= 60
        ):
            description = clean_text_field(card_hint["summary"])
        if (
            title is None
            or is_placeholder_course_title(title)
            or _is_generic_course_title(title)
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
        values = enrich_course_candidate_from_html(values, html, url)
        if cls._is_catalog_page(html, url, values):
            return None
        return cls.make_course(values, url, defaults)

    @classmethod
    def _parse_heuristic_dom(
        cls,
        html: str,
        url: str,
        defaults: dict[str, Any],
        params: dict[str, Any],
        card_hint: CatalogCardHint | None = None,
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
        if cls._is_login_wall(html, url):
            return None

        soup = get_parsed_html(html).soup
        title = _course_title_from_page(soup, url)
        if (
            title is None
            or is_placeholder_course_title(title)
            or _is_generic_course_title(title)
        ):
            return None
        main_content = soup.find(["main", "article"]) or soup.body or soup
        description = (
            Parser._meta_content(soup, property_name="og:description")
            or Parser._meta_content(soup, property_name="description", name=True)
        )
        if (
            not description
            and card_hint is not None
            and card_hint["cluster_verified"]
            and card_hint["summary_unique"]
            and len(card_hint["summary"]) >= 60
        ):
            description = card_hint["summary"]
        enriched = enrich_course_candidate_from_html(
            {"name": title, "description": description, "url": url},
            html,
            url,
        )
        description = clean_text_field(enriched.get("description"))
        if description is None or len(description) < 60:
            return None

        visible_text = main_content.get_text(" ", strip=True)
        if (
            len(cls._curriculum_signal_hits(visible_text)) < 2
            and not _is_course_detail_path(url)
        ):
            return None
        if enriched.get("is_accessible_for_free") is False:
            return None
        image = Parser._meta_content(soup, property_name="og:image")
        values = {
            **enriched,
            "name": title,
            "description": description,
            "url": url,
            "image": image or enriched.get("image"),
        }
        if cls._is_catalog_page(html, url, values):
            return None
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
        if isinstance(records, (list, tuple)):
            if len(records) <= 1:
                for course, _ in records:
                    yield course
                return
            mem_counts: Counter[str] = Counter()
            mem_fps: list[str] = []
            for course, _ in records:
                fp = cls._description_fingerprint(course)
                mem_counts[fp] += 1
                mem_fps.append(fp)
            for (course, evidence), fp in zip(records, mem_fps, strict=True):
                if evidence == "dom" and mem_counts[fp] > 1:
                    continue
                yield course
            return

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
                course_data = record["course"]
                access_val = course_data.get("access_type")
                seen_val = course_data.get("last_seen_at")
                if isinstance(access_val, str) and isinstance(seen_val, str):
                    course_data["access_type"] = AccessType(access_val)
                    course_data["last_seen_at"] = datetime.fromisoformat(
                        seen_val.replace("Z", "+00:00")
                    )
                    yield Course.model_construct(**course_data)
                else:
                    yield Course.model_validate(course_data)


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
