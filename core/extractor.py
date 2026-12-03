"""Semantic course extraction backed by extruct."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urljoin, urlsplit

import extruct
from bs4 import BeautifulSoup

from schemas.models import AccessType
from utils.logger import get_logger

logger = get_logger(__name__)

_TEXT_KEYS = ("name", "targetName", "description", "@value", "alternateName", "headline")
_SCHEMA_NAMESPACES = ("http://schema.org/", "https://schema.org/")
_PRICE_PATTERN = re.compile(
    r"^\s*(?:(?:[A-Z]{3}|[$€£¥])\s*)?"
    r"([+-]?\d[\d\s.,]*)"
    r"(?:\s*(?:[A-Z]{3}|[$€£¥]))?\s*$",
    re.IGNORECASE,
)


def _is_course_type(type_value: Any) -> bool:
    type_values = type_value if isinstance(type_value, list) else [type_value]
    for value in type_values:
        if not isinstance(value, str):
            continue
        normalized = value.strip().rstrip("/").casefold()
        if normalized in {
            "course",
            "schema:course",
            "learningresource",
            "schema:learningresource",
        }:
            return True
        if any(
            normalized == f"{namespace}{type_name}"
            for namespace in _SCHEMA_NAMESPACES
            for type_name in ("course", "learningresource")
        ):
            return True
    return False


def _iter_course_objects(data: Any) -> Iterator[dict[str, Any]]:
    if isinstance(data, list):
        for item in data:
            yield from _iter_course_objects(item)
        return

    if not isinstance(data, dict):
        return

    course_type = data.get("@type")
    if _is_course_type(course_type):
        yield data
    elif _is_course_type(data.get("type")) and isinstance(data.get("properties"), dict):
        properties = dict(data["properties"])
        properties["@type"] = data["type"]
        yield properties

    for value in data.values():
        if isinstance(value, (dict, list)):
            yield from _iter_course_objects(value)


def _text_values(value: Any, keys: tuple[str, ...] = _TEXT_KEYS) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (int, float)):
        return [str(value)]
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_text_values(item, keys))
        return result
    if not isinstance(value, dict):
        return []

    properties = value.get("properties")
    if isinstance(properties, dict):
        return _text_values(properties, keys)
    for key in keys:
        if key in value:
            values = _text_values(value[key], keys)
            if values:
                return values
    return []


def _first_text(value: Any, keys: tuple[str, ...] = _TEXT_KEYS) -> str | None:
    values = _text_values(value, keys)
    return values[0] if values else None


def _first_present(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = data.get(key)
        if value is not None and value != "" and value != [] and value != {}:
            return value
    return None


def _first_text_field(
    data: dict[str, Any],
    keys: tuple[str, ...],
    text_keys: tuple[str, ...] = _TEXT_KEYS,
) -> str | None:
    for key in keys:
        value = _first_text(data.get(key), text_keys)
        if value is not None:
            return value
    return None


def _course_instance_values(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for instance in _as_list(data.get("hasCourseInstance")):
        if not isinstance(instance, dict):
            continue
        properties = instance.get("properties")
        instance_data = properties if isinstance(properties, dict) else instance
        value = _first_present(instance_data, keys)
        if value is not None:
            return value
    return None


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _normalize_language(value: Any) -> str | None:
    if isinstance(value, dict):
        properties = value.get("properties")
        if isinstance(properties, dict):
            value = properties
        if isinstance(value, dict):
            value = _first_present(value, ("alternateName", "name", "code", "identifier"))
    language = _first_text(value)
    if language is None:
        return None
    language = language.strip()
    if "-" in language or "_" in language:
        return re.split(r"[-_]", language, maxsplit=1)[0].lower()
    return language


def _normalize_keywords(value: Any) -> list[str] | None:
    items: list[str] = []
    for item in _as_list(value):
        if isinstance(item, str):
            items.extend(part.strip() for part in re.split(r"[,;]", item) if part.strip())
        else:
            items.extend(_text_values(item))
    return items or None


def _is_explicit_false(value: Any) -> bool:
    if value is False:
        return True
    return isinstance(value, str) and value.strip().casefold() in {"false", "0", "no"}


def _is_explicit_true(value: Any) -> bool:
    if value is True:
        return True
    return isinstance(value, str) and value.strip().casefold() in {"true", "1", "yes"}


def _offer_prices(value: Any) -> list[float]:
    prices: list[float] = []
    for offer in _as_list(value):
        if not isinstance(offer, dict):
            continue
        price = offer.get("price")
        if isinstance(price, dict):
            price = price.get("@value")
        if isinstance(price, (int, float)):
            prices.append(float(price))
            continue
        if isinstance(price, str):
            cleaned = price.strip()
            if cleaned.casefold() in {"free", "gratis", "gratuito"}:
                prices.append(0.0)
                continue
            match = _PRICE_PATTERN.fullmatch(cleaned)
            if match is None:
                continue
            numeric = re.sub(r"\s+", "", match.group(1))
            if "," in numeric and "." in numeric:
                decimal_separator = "," if numeric.rfind(",") > numeric.rfind(".") else "."
                grouping_separator = "." if decimal_separator == "," else ","
                numeric = numeric.replace(grouping_separator, "")
                if decimal_separator == ",":
                    numeric = numeric.replace(",", ".")
            elif "," in numeric:
                if numeric.count(",") == 1 and len(numeric.rsplit(",", 1)[1]) in {1, 2}:
                    numeric = numeric.replace(",", ".")
                else:
                    numeric = numeric.replace(",", "")
            try:
                amount = Decimal(numeric)
            except InvalidOperation:
                continue
            if amount.is_finite():
                prices.append(float(amount))
        else:
            try:
                if price is not None:
                    prices.append(float(price))
            except (TypeError, ValueError):
                continue
    return prices


def _access_type(data: dict[str, Any]) -> AccessType | None:
    for key in (
        "educationalCredentialAwarded",
        "credential",
        "certificate",
        "certification",
    ):
        detected = detect_access_type(data.get(key))
        if detected is not None:
            return detected
    return None


def detect_access_type(value: Any) -> AccessType | None:
    """Infer a credential type only when the supplied text contains explicit evidence."""
    if value is False:
        return AccessType.free_no_certificate
    text = " ".join(_text_values(value)).casefold()
    if not text:
        return None

    credential = (
        r"(?:certificate|certificates|certificado|certificados|badge|insignia|"
        r"statement of participation|constancia de participaci[oó]n|"
        r"credential\s+(?:is\s+)?(?:awarded|provided|included|available))"
    )
    if re.search(
        r"\b(?:paid|for a fee|requires? payment|payment required|chargeable)\b"
        r"|(?:certificate|certificado).{0,40}\b(?:fee|payment|pago|cost)\b",
        text,
    ) and re.search(rf"\b{credential}\b", text):
        return AccessType.free_audit_paid_certificate
    if re.search(
        r"(?:\bno\b|\bwithout\b|\bsin\b|\bnot\s+(?:included|provided|awarded|available)\b)"
        r".{0,40}\b(?:certificate|certificates|certificado|certificados|badge|insignia)\b"
        r"|\b(?:certificate|certificates|certificado|certificados|badge|insignia)\b"
        r".{0,40}\b(?:not\s+(?:included|provided|awarded|available)|unavailable|"
        r"no\s+(?:incluido|proporcionado|otorgado|disponible)|"
        r"no\s+se\s+(?:incluye|proporciona|otorga|emite))\b",
        text,
    ):
        return AccessType.free_no_certificate
    if not re.search(rf"\b{credential}\b", text):
        return None
    return AccessType.free_with_certificate


def detect_access_type_from_html(html: str) -> AccessType | None:
    """Inspect visible page text for explicit credential evidence."""
    return detect_access_type(BeautifulSoup(html, "html.parser").get_text(" ", strip=True))


def _candidate_to_course_data(candidate: dict[str, Any], base_url: str) -> dict[str, Any]:
    name = _first_text_field(candidate, ("name", "headline"))
    description = _first_text_field(candidate, ("description", "abstract"))

    raw_url = _first_present(candidate, ("url", "@id"))
    if isinstance(raw_url, dict):
        raw_url = _first_text(raw_url, ("@id", "url"))
    if not isinstance(raw_url, str) or urlsplit(urljoin(base_url, raw_url)).scheme not in {
        "http",
        "https",
    }:
        raw_url = base_url
    course_url = urljoin(base_url, raw_url)
    if urlsplit(course_url).scheme not in {"http", "https"} or not urlsplit(course_url).netloc:
        course_url = base_url

    provider = _first_text_field(candidate, ("provider", "publisher"), ("name",))

    authors: list[str] = []
    for key in ("author", "creator", "instructor"):
        authors = _text_values(candidate.get(key), ("name",))
        if authors:
            break
    if not authors:
        for key in ("author", "creator", "instructor"):
            instance_value = _course_instance_values(candidate, (key,))
            author_names = _text_values(instance_value, ("name",))
            if author_names:
                authors = author_names
                break

    language_value = _first_present(candidate, ("inLanguage",))
    if language_value is None:
        language_value = _course_instance_values(candidate, ("inLanguage",))

    duration_value = _first_present(candidate, ("timeRequired", "courseWorkload"))
    if duration_value is None:
        duration_value = _course_instance_values(
            candidate,
            ("timeRequired", "courseWorkload"),
        )
    duration = _first_text(duration_value, ("@value", "name"))
    if isinstance(duration_value, (int, float)):
        duration = str(duration_value)

    education_level = _first_text_field(candidate, ("educationalLevel",), ("name",))
    category = _first_text_field(
        candidate,
        ("about", "teaches", "educationalAlignment"),
    )
    prerequisites = _text_values(
        _first_present(candidate, ("coursePrerequisites", "competencyRequired")),
        ("name", "description"),
    )

    image_value = _first_present(candidate, ("image", "thumbnailUrl"))
    image = _first_text(image_value, ("url", "contentUrl", "@id"))

    free_access = candidate.get("isAccessibleForFree")
    prices = _offer_prices(candidate.get("offers"))
    if _is_explicit_false(free_access) or any(price > 0 for price in prices):
        is_accessible_for_free = False
    elif _is_explicit_true(free_access):
        is_accessible_for_free = True
    else:
        is_accessible_for_free = True

    result: dict[str, Any] = {
        "name": name,
        "url": course_url,
        "description": description,
        "provider": provider,
        "authors": authors or None,
        "in_language": _normalize_language(language_value),
        "time_required": duration,
        "educational_level": education_level,
        "category": category,
        "keywords": _normalize_keywords(candidate.get("keywords")),
        "course_prerequisites": prerequisites or None,
        "image": image,
        "is_accessible_for_free": is_accessible_for_free,
    }
    access_type = _access_type(candidate)
    if access_type is not None:
        result["access_type"] = access_type
    return {key: value for key, value in result.items() if value is not None}


def _open_graph_properties(value: Any) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for graph in _as_list(value):
        if not isinstance(graph, dict):
            continue
        pairs = graph.get("properties")
        if not isinstance(pairs, list):
            continue
        for pair in pairs:
            if (
                isinstance(pair, (list, tuple))
                and len(pair) == 2
                and isinstance(pair[0], str)
            ):
                properties.setdefault(pair[0].casefold(), pair[1])
    return properties


def extract_open_graph_metadata(html: str, base_url: str) -> dict[str, Any]:
    """Extract OpenGraph properties without treating them as Course evidence."""
    try:
        extracted = extruct.extract(
            html,
            base_url=base_url,
            syntaxes=["opengraph"],
            uniform=False,
            errors="ignore",
        )
    except Exception as exc:
        logger.debug("OpenGraph extraction failed for %s: %s", base_url, exc)
        return {}
    return _open_graph_properties(extracted.get("opengraph", []))


def _enrich_with_open_graph(
    candidate: dict[str, Any],
    og_properties: dict[str, Any],
) -> dict[str, Any]:
    enriched = dict(candidate)
    for target, source in (
        ("name", "og:title"),
        ("description", "og:description"),
        ("image", "og:image"),
        ("inLanguage", "og:locale"),
    ):
        if not enriched.get(target) and og_properties.get(source):
            enriched[target] = og_properties[source]
    return enriched


def extract_course_candidates(html: str, base_url: str) -> list[dict[str, Any]]:
    """Extract Schema.org Course records, preferring JSON-LD to Microdata."""
    try:
        extracted = extruct.extract(
            html,
            base_url=base_url,
            syntaxes=["microdata", "opengraph"],
            uniform=False,
            errors="ignore",
        )
    except Exception as exc:
        logger.debug("extruct failed for %s: %s", base_url, exc)
        return []

    og_properties = _open_graph_properties(extracted.get("opengraph", []))
    result: list[dict[str, Any]] = []
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script"):
        script_type = str(script.get("type", "")).split(";", 1)[0].strip().casefold()
        if script_type != "application/ld+json":
            continue
        try:
            jsonld = extruct.extract(
                str(script),
                base_url=base_url,
                syntaxes=["json-ld"],
                uniform=False,
                errors="ignore",
            )
        except Exception as exc:
            logger.debug("JSON-LD extraction failed for %s: %s", base_url, exc)
            continue
        for candidate in _iter_course_objects(jsonld.get("json-ld", [])):
            enriched = _enrich_with_open_graph(candidate, og_properties)
            result.append(_candidate_to_course_data(enriched, base_url))

    for candidate in _iter_course_objects(extracted.get("microdata", [])):
        enriched = _enrich_with_open_graph(candidate, og_properties)
        result.append(_candidate_to_course_data(enriched, base_url))
    return result


_SSR_COURSE_CONTEXT_KEYS = {
    "course",
    "courses",
    "coursedata",
    "coursedetail",
    "learningresource",
    "learningresources",
}


def _ssr_course_objects(data: Any, context: str = "") -> Iterator[dict[str, Any]]:
    if isinstance(data, list):
        for item in data:
            yield from _ssr_course_objects(item, context)
        return
    if not isinstance(data, dict):
        return

    if _is_course_type(data.get("@type")) or _is_course_type(data.get("type")):
        yield data
    elif context.casefold().replace("_", "").replace("-", "") in _SSR_COURSE_CONTEXT_KEYS:
        name = _first_present(data, ("name", "title", "headline"))
        description = _first_present(data, ("description", "summary", "excerpt"))
        if isinstance(name, str) and isinstance(description, str):
            yield {
                "@type": "Course",
                "name": name,
                "description": description,
                "url": _first_present(data, ("url", "canonicalUrl", "href", "slug")),
                "provider": _first_present(data, ("provider", "publisher")),
                "author": _first_present(data, ("author", "authors", "instructors")),
                "inLanguage": _first_present(data, ("inLanguage", "language")),
                "timeRequired": _first_present(data, ("timeRequired", "duration")),
                "educationalLevel": _first_present(data, ("educationalLevel", "level")),
                "about": _first_present(data, ("about", "category", "subject")),
                "keywords": _first_present(data, ("keywords", "tags")),
                "image": _first_present(data, ("image", "thumbnail", "thumbnailUrl")),
            }

    for key, value in data.items():
        if isinstance(value, (dict, list)):
            yield from _ssr_course_objects(value, str(key))


def extract_ssr_json_candidates(html: str, base_url: str) -> list[dict[str, Any]]:
    """Extract explicitly scoped course objects from common hydration JSON scripts."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[dict[str, Any]] = []
    for script in soup.find_all("script"):
        script_id = str(script.get("id", "")).casefold()
        script_type = str(script.get("type", "")).split(";", 1)[0].strip().casefold()
        if script_id not in {"__next_data__", "__nuxt_data__"} and script_type != "application/json":
            continue
        raw = script.string or script.get_text()
        if not raw or len(raw) > MAX_SSR_JSON_BYTES:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for candidate in _ssr_course_objects(data):
            candidates.append(_candidate_to_course_data(candidate, base_url))
    return candidates


def _iter_itemlist_objects(data: Any) -> Iterator[dict[str, Any]]:
    if isinstance(data, list):
        for item in data:
            yield from _iter_itemlist_objects(item)
        return
    if not isinstance(data, dict):
        return
    type_value = data.get("@type", data.get("type"))
    type_values = type_value if isinstance(type_value, list) else [type_value]
    normalized_types = {
        str(value)
        .strip()
        .rstrip("/")
        .rsplit("/", 1)[-1]
        .casefold()
        .removeprefix("schema:")
        for value in type_values
        if isinstance(value, str)
    }
    if normalized_types.intersection({"itemlist", "collectionpage"}):
        yield data
    for value in data.values():
        if isinstance(value, (dict, list)):
            yield from _iter_itemlist_objects(value)


def extract_itemlist_entries(
    html: str,
    base_url: str,
    max_entries: int = 50_000,
) -> list[tuple[dict[str, Any] | None, str | None]]:
    """Return full Course items and linked detail URLs from Schema.org ItemLists."""
    if max_entries < 1:
        raise ValueError("max_entries must be positive")
    soup = BeautifulSoup(html, "html.parser")
    roots: list[Any] = []
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            roots.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    try:
        microdata = extruct.extract(
            html,
            base_url=base_url,
            syntaxes=["microdata"],
            uniform=False,
            errors="ignore",
        )
    except Exception as exc:
        logger.debug("Microdata ItemList extraction failed for %s: %s", base_url, exc)
    else:
        roots.append(microdata.get("microdata", []))

    entries: list[tuple[dict[str, Any] | None, str | None]] = []
    seen: set[str] = set()
    for root in roots:
        for item_list in _iter_itemlist_objects(root):
            elements = item_list.get("itemListElement", item_list.get("mainEntity", []))
            for element in _as_list(elements):
                if not isinstance(element, dict):
                    if isinstance(element, str):
                        detail_url = urljoin(base_url, element)
                        if detail_url not in seen:
                            seen.add(detail_url)
                            entries.append((None, detail_url))
                            if len(entries) >= max_entries:
                                return entries
                    continue
                item = element.get("item", element)
                if isinstance(item, dict) and _is_course_type(
                    item.get("@type", item.get("type"))
                ):
                    candidate = _candidate_to_course_data(item, base_url)
                    candidate_url = candidate.get("url")
                    key = str(candidate_url or item.get("@id") or "")
                    if key not in seen:
                        seen.add(key)
                        entries.append((candidate, key or None))
                        if len(entries) >= max_entries:
                            return entries
                    continue
                link_value: Any = item
                if isinstance(item, dict):
                    link_value = _first_present(item, ("url", "@id"))
                if link_value is None:
                    link_value = _first_present(element, ("url", "@id"))
                if isinstance(link_value, dict):
                    link_value = _first_text(link_value, ("@id", "url"))
                if isinstance(link_value, str):
                    detail_url = urljoin(base_url, link_value)
                    if detail_url not in seen:
                        seen.add(detail_url)
                        entries.append((None, detail_url))
                        if len(entries) >= max_entries:
                            return entries
    return entries


MAX_SSR_JSON_BYTES = 1_048_576
