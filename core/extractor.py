"""Semantic course extraction backed by extruct."""

from __future__ import annotations

import html as _html_lib
import importlib
import importlib.util
import json
import re
import threading
import unicodedata
import warnings
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from urllib.parse import (
    quote as _url_quote,
)
from urllib.parse import (
    unquote as _url_unquote,
)
from urllib.parse import (
    urljoin as _url_join,
)
from urllib.parse import (
    urlsplit as _url_split,
)

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from bs4.element import Tag

from schemas.models import (
    AccessType,
    clean_text_field,
    parse_and_normalize_duration,
    resolve_category,
    resolve_educational_level,
    resolve_language,
)
from utils.logger import get_logger

logger = get_logger(__name__)


class _LazyExtructModule:
    def __init__(self) -> None:
        self._module: Any = None

    def _load(self) -> Any:
        if self._module is None:
            self._module = importlib.import_module("extruct")
        return self._module

    def __getattr__(self, name: str) -> Any:
        return getattr(self._load(), name)


extruct: Any = _LazyExtructModule()

_TEXT_KEYS = ("name", "targetName", "description", "@value", "alternateName", "headline")
_SCHEMA_NAMESPACES = ("http://schema.org/", "https://schema.org/")
_PRICE_PATTERN = re.compile(
    r"^\s*(?:(?:[A-Z]{3}|[$€£¥])\s*)?"
    r"([+-]?\d[\d\s.,]*)"
    r"(?:\s*(?:[A-Z]{3}|[$€£¥]))?\s*$",
    re.IGNORECASE,
)
_CATALOG_PAGE_TYPES = {
    "collectionpage",
    "datacatalog",
    "itemlist",
    "searchresultspage",
    "website",
}
_SENSITIVE_CATALOG_QUERY_KEYS = {
    "access_token",
    "api_key",
    "auth",
    "code",
    "csrf",
    "jwt",
    "nonce",
    "password",
    "session",
    "sig",
    "signature",
    "ticket",
    "token",
}
_LANGUAGE_MARKERS = {
    "es": {
        "aprende", "aprenderas", "certificado", "curso", "cursos", "duracion",
        "el", "la", "las", "los", "modulo", "modulos", "para", "semanas",
        "temario", "una", "unidades", "lecciones", "inscribete", "gratuito",
    },
    "en": {
        "and", "assessment", "certificate", "course", "courses", "for", "from",
        "hours", "learn", "learning", "lessons", "module", "of", "skills",
        "the", "weeks", "what", "with", "you", "your",
    },
    "pt": {
        "aula", "aulas", "aprenda", "certificado", "com", "curso", "cursos",
        "da", "das", "de", "do", "dos", "duracao", "horaria", "inscrevase",
        "modulo", "para", "semanas", "uma",
    },
    "fr": {
        "apprentissage", "avec", "certificat", "cours", "dans", "des", "du",
        "formation", "la", "le", "les", "niveau", "objectifs", "pour",
        "competences", "une",
    },
    "id": {
        "adalah", "anda", "bisa", "dalam", "dengan", "ini", "mereka",
        "pada", "untuk", "yang",
    },
    "ms": {
        "adalah", "anda", "boleh", "dalam", "dengan", "ini", "mereka",
        "pada", "untuk", "yang",
    },
    "tet": {"iha", "kona", "nian", "sira"},
    "de": {"aber", "auf", "das", "der", "die", "ein", "eine", "und", "werden"},
    "it": {"che", "con", "della", "delle", "dello", "gli", "sono", "una"},
    "nl": {"de", "een", "het", "niet", "van", "voor", "zijn"},
    "pl": {"jest", "oraz", "przez", "sie", "to", "w", "z"},
    "sw": {"hii", "katika", "kwa", "na", "ni", "za"},
    "tl": {"ang", "at", "mga", "ng", "para", "sa"},
    "ha": {"da", "domin", "kuma", "ne", "yana"},
    "yo": {"ati", "fun", "ni", "pelu", "ti"},
}
_DURATION_LABEL = re.compile(
    r"\b(?:duraci[oó]n|dura[cç][aã]o|duration|dur[eé]e|length|longueur|"
    r"tiempo estimado|temps estim[eé]|carga hor[aá]ria|workload|"
    r"effort|esfuerzo|esfor[cç]o|dedicaci[oó]n|"
    r"estimated time|estimated duration|duraci[oó]n estimada|"
    r"dura[cç][aã]o estimada|horas|hours|heures|semanas|weeks)\b",
    re.IGNORECASE,
)
_INLINE_EFFORT_DURATION = re.compile(
    r"(?:^|\n)\s*(?:required\s+effort|estimated\s+effort|effort|"
    r"esfuerzo(?:\s+requerido|\s+estimado)?|"
    r"esfor[cç]o(?:\s+necess[aá]rio|\s+requerido|\s+estimado)?|"
    r"dedicaci[oó]n(?:\s+estimada)?)\s*[:：\-]\s*([^\n|•·]{1,60})",
    re.IGNORECASE,
)
_EXPLICIT_INLINE_EFFORT_FALLBACK_RE = re.compile(
    r"\b(?:esfuerzo\s+(?:requerido|estimado)|required\s+effort|estimated\s+effort|"
    r"esfor[cç]o\s+(?:necess[aá]rio|requerido|estimado)|duraci[oó]n\s+estimada|"
    r"dedicaci[oó]n\s+estimada)\s*[:：\-]\s*"
    r"(\d{1,3}(?:[.,]\d+)?\s*(?:horas?|hours?|hrs?|minutos?|minutes?|mins?))\b",
    re.IGNORECASE,
)
_MOODLE_OVERVIEWFILE_IMAGE_RE = re.compile(
    r"((?:https?://[^/\"'()<>\s]+)?/pluginfile\.php/\d+/"
    r"(?:course/overviewfiles|course/section|coursecat)/"
    r"[^\"'()<>\r\n;]+?\.(?:png|jpe?g|webp|gif|svg)(?:\?[^\s\"'();<>]+)?)",
    re.IGNORECASE,
)
_LEVEL_LABEL = re.compile(
    r"\b(?:nivel|niveau|level|difficulty|dificultad)\b",
    re.IGNORECASE,
)
_LANGUAGE_LABEL = re.compile(
    r"^(?:language|course language|language of instruction|idioma|idioma do curso|"
    r"langue|langue du cours|l[ií]ngua|l[ií]ngua do curso)$",
    re.IGNORECASE,
)
_TOPIC_LABEL = re.compile(
    r"\b(?:topic|subject(?:\s+area)?|theme|thematic area|tema|assunto|"
    r"sujet|th[eè]me|mati[eè]re)\b",
    re.IGNORECASE,
)
_PRICE_LABEL = re.compile(
    r"^(?:price|course\s+price|cost|course\s+cost|tuition|fee|course\s+fee|"
    r"precio|precio\s+del\s+curso|costo|coste|matr[ií]cula|tarifa|inversi[oó]n)$",
    re.IGNORECASE,
)
_CERTIFICATE_LABEL = re.compile(
    r"^(?:certificate|certificates|certification|credential|accreditation|badge|"
    r"certificado|certificados|certificaci[oó]n|credencial|acreditaci[oó]n|"
    r"diploma|constancia|insignia)$",
    re.IGNORECASE,
)
_HTML_TREE_PARSER = (
    "lxml" if importlib.util.find_spec("lxml") is not None else "html.parser"
)
_STANDALONE_LEVEL_BADGE_VALUES = frozenset(
    {
        "beginner",
        "intermediate",
        "advanced",
        "principiante",
        "intermedio",
        "avanzado",
    }
)
_LEVEL_BADGE_CLASS_RE = re.compile(
    r"(?:badge|pill|chip|tag|level|difficulty|rounded|inline-flex)",
    re.IGNORECASE,
)
_ACRONYM_TITLE_FALLBACK_RE = re.compile(
    r"^[A-Z0-9][A-Za-z0-9._-]{1,18}(?:\s+(?:[IVX]+|\d+|[A-Za-z0-9._-]{1,6}))?$"
)
_CONSORTIUM_BOILERPLATE_SENTENCE_RE = re.compile(
    r"(?:^|(?<=[.?!])\s+)"
    r"[^.?!]{0,90}\b(?:"
    r"(?:based\s+on|funded\s+by|co-funded\s+by|supported\s+by|"
    r"developed\s+(?:within|under|as\s+part\s+of)|financiado\s+por|"
    r"en\s+el\s+marco\s+del?)\b[^.?!]{0,160}"
    r"\b(?:strategic\s+partnership|erasmus\+?|horizon\s+2020|"
    r"project|proyecto|consortium|consorcio)\b"
    r"|coordinated\s+by\b[^.?!]{0,320}\b(?:university|universitat|"
    r"universidad|instituto|institute)\b"
    r")[^.?!]*[.?!]?",
    re.IGNORECASE,
)
_ORPHAN_TRAILING_LEARN_PROMPT_RE = re.compile(
    r"(?:^|\s+)(?:What\s+will\s+you\s+learn\??|"
    r"¿?Qu[eé]\s+aprender[aá]s\??)\s*$",
    re.IGNORECASE,
)
_INTRODUCTORY_TITLE_LEVEL_CUES = re.compile(
    r"\b(?:101|intro(?:duction)?|introductory|fundamentals?|basics?|beginner|"
    r"getting\s+started|essentials?|primer|first\s+steps|"
    r"introducci[oó]n|fundamentos|b[aá]sic[oa]s?|iniciaci[oó]n|primeros\s+pasos)\b",
    re.IGNORECASE,
)
_EXPLICIT_COURSE_BADGE_RE = re.compile(
    r"\b(?:"
    r"earn(?:s|ing)?\s+(?:a\s+|an\s+|their\s+|your\s+|this\s+|the\s+)?"
    r"(?:[\w\x27\u2018\u2019\u201c\u201d\".-]+\s+){0,6}badge\b"
    r"|badge\s+(?:earner|credential|assessment|quiz|issued)\b"
    r"|eligible\s+to\s+earn\b[^.!?\n]{0,85}\bbadge\b"
    r"|enables\s+a\s+badge\s+credential\b"
    r")",
    re.IGNORECASE,
)
_NEGATED_BADGE_RE = re.compile(
    r"\b(?:"
    r"no\s+(?:digital\s+|course\s+)?badges?\s+"
    r"(?:is\s+|are\s+)?(?:offered|available|included|provided|awarded|issued)"
    r"|without\s+(?:a\s+|an\s+|any\s+)?(?:digital\s+)?badges?"
    r"|(?:does\s+not|doesn't|do\s+not|will\s+not)\s+"
    r"(?:offer|provide|include|award|issue)\s+(?:a\s+|an\s+|any\s+)?"
    r"(?:digital\s+)?badges?"
    r")\b",
    re.IGNORECASE,
)
_SPECIFIC_BADGE_PATH_RE = re.compile(
    r"(?:^|/)badges/[a-z0-9][a-z0-9_-]+/?$",
    re.IGNORECASE,
)
_CONFLICTING_TITLE_LEVEL_CUES: dict[str, re.Pattern[str]] = {
    "Principiante": re.compile(
        r"\b(?:intermediate|advanced|expert|"
        r"intermedi[oa]|avanzad[oa]|experto)\b",
        re.IGNORECASE,
    ),
    "Intermedio": re.compile(
        r"\b(?:beginner|introductory|advanced|"
        r"principiante|avanzad[oa])\b",
        re.IGNORECASE,
    ),
    "Avanzado": re.compile(
        r"\b(?:beginner|introductory|fundamentals?|"
        r"principiante|b[aá]sic[oa])\b",
        re.IGNORECASE,
    ),
}
_STANDALONE_P_LABEL_RE = re.compile(
    r"^(?:estimated\s+effort|effort|duration|estimated\s+duration|estimated\s+time|"
    r"course\s+duration|workload|time\s+required|duraci[oó]n(?:\s+estimada)?|"
    r"esfuerzo(?:\s+estimado|\s+requerido)?|dedicaci[oó]n(?:\s+estimada)?|"
    r"carga\s+hor[aá]ria|tiempo\s+estimado|level|skill\s+level|difficulty|"
    r"educational\s+level|nivel(?:\s+educativo)?|dificultad|certificate|certificates|"
    r"certification|credential|certificado|acreditaci[oó]n|price|cost|precio|costo|coste)$",
    re.IGNORECASE,
)
_FREE_VALUE_RE = re.compile(
    r"\b(?:gratis|gratuit[oa]s?|free|sin\s+cost[eo]|sin\s+cargo|acceso\s+libre|"
    r"abiert[oa]|subvencionad[oa]|100\s*%\s*(?:gratis|becad[oa]|subvencionad[oa]))\b"
    r"|^\s*(?:[$€£]\s*)?0(?:[.,]0+)?(?:\s*(?:[$€£]|usd|eur))?\s*$",
    re.IGNORECASE,
)
_POSITIVE_CURRENCY_RE = re.compile(
    r"(?:(?:usd|eur|gbp|mxn|cop|ars|clp|pen|us\$|[$€£])\s*([1-9]\d*(?:[.,]\d+)?))"
    r"|(?:\b([1-9]\d*(?:[.,]\d+)?)\s*(?:usd|eur|gbp|euros?|d[oó]lares?|[$€£]))",
    re.IGNORECASE,
)
_THEMATIC_PAYMENT_NOISE_RE = re.compile(
    r"\bpago\s+de\s+(?:tus?\s+|las?\s+|los?\s+|sus?\s+)?"
    r"(?:deudas?|impuestos?|n[oó]minas?|facturas?|proveedores|servicios|cuotas?|tasas?|tributos?)\b"
    r"|\b(?:medios?|pasarelas?|sistemas?|formas?|m[eé]todos?|flujos?)\s+de\s+pago\b"
    r"|\bpaid\s+(?:media|ads?|advertising|search|social|traffic|campaigns?|leave)\b"
    r"|\bget\s+paid\b",
    re.IGNORECASE,
)
_PREREQ_CERT_NOISE_RE = re.compile(
    r"\b(?:no|sin|without)\s+(?:prior\s+|previous\s+|necesidad\s+de\s+)?"
    r"(?:experience\s+or\s+)?(?:certificate|certification|certificado|titulaci[oó]n)"
    r"\s+(?:is\s+)?(?:required|needed|necessary|previo|previa|requerid[oa])\b"
    r"|\bno\s+(?:requiere|necesita|exige)\s+(?:experiencia\s+ni\s+)?certificado\b"
    r"|\bno\s+es\s+una?\s+(?:acreditaci[oó]n|certificaci[oó]n)(?:\s+oficial)?\s+de\b"
    r"|\bcertificados?\s+(?:ssl|tls|https|x\.?509|ra[ií]z|energ[eé]ticos?|m[eé]dicos?|"
    r"electr[oó]nicos?\s+de\s+firma|digital(?:es)?\s+de\s+(?:persona|usuario|ciudadano|fnmt))\b",
    re.IGNORECASE,
)
_STRUCTURED_ZERO_PRICE_RE = re.compile(
    r'"isAccessibleForFree"\s*:\s*true'
    r'|"price"\s*:\s*(?:"?(?:0(?:\.0+)?|free|gratis|gratuito)"?)\b',
    re.IGNORECASE,
)
_EXCLUDED_ACCESS_TAGS = frozenset(
    {"script", "style", "noscript", "nav", "footer", "aside"}
)
_IMAGE_CREDIT_PREFIX = re.compile(
    r"^(?:cover\s+image|image|photo(?:\s+credit)?|imagen(?:\s+de\s+portada)?|"
    r"imajen\s+kapa|foto|cr[eé]dito)\s*[:：]",
    re.IGNORECASE,
)
_CMS_KEYWORDS = {"canvas", "drupal", "joomla", "moodle", "open edx", "wordpress"}
_UI_KEYWORDS = {
    "accueil",
    "activity info",
    "course info",
    "courses",
    "home",
    "informacion del curso",
    "inicio",
    "learning objectives",
    "pagina inicial",
    "pagina principal",
    "resume",
    "resumen",
    "resumo",
    "summary",
    "objetivos de aprendizaje",
    "objetivos de aprendizagem",
    "objetivu aprendizajen",
    "objectifs d apprentissage",
    "cursos",
}
_INLINE_DURATION = re.compile(
    r"\b(?:duraci[oó]n(?:\s+del\s+curso)?|dura[cç][aã]o(?:\s+do\s+curso)?|"
    r"duration(?:\s+of\s+the\s+course)?|dur[eé]e|length|longueur|"
    r"estimated time|estimated duration|temps estim[eé]|tiempo estimado|"
    r"carga hor[aá]ria|time required)\s*[:\-]?\s*([^\n.;]{1,100})",
    re.IGNORECASE,
)
_PROSE_DURATION = re.compile(
    r"\b(?:about|approximately|approx\.?|around|roughly|"
    r"aproximadamente|aprox\.?|cerca de|por volta de|environ|"
    r"self[- ]paced\s*\(?|a\s+son\s+rythme)\s*"
    r"(?P<duration>\d+(?:[.,]\d+)?"
    r"(?:\s*(?:to|through|and|y|e|et|a|hasta|à|[-–—])\s*"
    r"\d+(?:[.,]\d+)?)?\s*"
    r"(?:hours?|hrs?|horas?|heures?|minutes?|mins?|minutos?|"
    r"jours?|days?|dias?|d[ií]as?|weeks?|semanas?|semaines?|w|d)\b)",
    re.IGNORECASE,
)
_INLINE_LEVEL = re.compile(
    r"\b(?:nivel|level|difficulty|dificultad)\s*[:\-]?\s*"
    r"([a-záéíóúüñ0-9 -]{1,32})",
    re.IGNORECASE,
)
_INLINE_LANGUAGE = re.compile(
    r"\b(?:language|idioma|langue|l[ií]ngua)[ \t]*[:：][ \t]*([^\n.;]{1,60})",
    re.IGNORECASE,
)
_REVERSE_LEVEL = re.compile(
    r"\b(beginner|introductory|novice|principiante|introductorio|"
    r"intermediate|intermedio|advanced|avanzado|expert|experto|"
    r"basic|b[aá]sico)\s+(?:level|nivel)\b",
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
            "learningpath",
            "educationaloccupationalprogram",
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
    language = re.split(r"[-_]", language, maxsplit=1)[0].lower()
    return resolve_language(language) or (
        language if re.fullmatch(r"[a-z]{2,3}", language) else None
    )


def _infer_language_from_text(text: str) -> str | None:
    folded = text.casefold()
    normalized = unicodedata.normalize("NFKD", folded)
    normalized = "".join(
        character for character in normalized if not unicodedata.combining(character)
    )
    normalized = re.sub(r"[^a-z]+", " ", normalized)
    words = set(normalized.split())
    scores = {
        language: len(words.intersection(markers))
        for language, markers in _LANGUAGE_MARKERS.items()
    }
    if "ñ" in folded:
        scores["es"] += 2
    if "ã" in folded or "õ" in folded:
        scores["pt"] += 2
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    if ranked[0][1] >= 4 and ranked[0][1] - ranked[1][1] >= 2:
        return ranked[0][0]
    return _infer_language_from_script(text)


def _infer_language_from_script(text: str) -> str | None:
    """Identify scripts with a strong language association; otherwise return und."""
    script_counts = {
        "th": len(re.findall(r"[\u0e00-\u0e7f]", text)),
        "km": len(re.findall(r"[\u1780-\u17ff]", text)),
        "my": len(re.findall(r"[\u1000-\u109f]", text)),
        "lo": len(re.findall(r"[\u0e80-\u0eff]", text)),
        "ja": len(re.findall(r"[\u3040-\u30ff]", text)),
        "ko": len(re.findall(r"[\uac00-\ud7af]", text)),
    }
    strongest = max(script_counts, key=lambda language: script_counts[language])
    if script_counts[strongest] >= 4:
        return strongest

    cyrillic = len(re.findall(r"[\u0400-\u04ff]", text))
    if cyrillic >= 4:
        if re.search(r"[ієїґ]", text, re.IGNORECASE):
            return "uk"
        if re.search(r"[ыэёъ]", text, re.IGNORECASE):
            return "ru"
        return "und"

    ambiguous_scripts = (
        r"[\u0600-\u06ff]",  # Arabic, Persian, and Urdu share this script.
        r"[\u4e00-\u9fff]",  # Han is used by Chinese and Japanese.
        r"[\u0900-\u097f]",  # Devanagari is shared by several languages.
        r"[\u0980-\u09ff]",  # Bengali script is not exclusive to Bengali.
        r"[\u1200-\u137f]",  # Ethiopic is shared by several languages.
    )
    if any(len(re.findall(pattern, text)) >= 4 for pattern in ambiguous_scripts):
        return "und"
    return None


def resolve_fallback_language(
    language: str | None,
    name: Any = None,
    description: Any = None,
) -> str | None:
    """Validate a shell/provider language fallback against sufficiently rich text."""
    normalized_language = _normalize_language(language)
    if normalized_language is None:
        return None

    text = " ".join(
        value for value in (clean_text_field(name), clean_text_field(description)) if value
    )
    words = re.findall(r"[^\W_]+", text, flags=re.UNICODE)
    if len(words) < 8:
        return normalized_language

    inferred = _infer_language_from_text(text)
    if inferred:
        return inferred

    ascii_text = unicodedata.normalize("NFKD", text.casefold())
    ascii_text = "".join(
        character for character in ascii_text if not unicodedata.combining(character)
    )
    ascii_words = set(re.sub(r"[^a-z]+", " ", ascii_text).split())
    markers = _LANGUAGE_MARKERS.get(normalized_language)
    if markers and ascii_words.intersection(markers):
        return normalized_language
    return "und"


_DEFAULT_EXTRUCT_EXTRACT = extruct.extract
_REGION_MAIN_RE = re.compile("region-main", re.I)
_COLON_PREFIX_RE = re.compile(r"^[^:\n]{1,48}:\s*\S")
_SSR_QUICK_MARKERS = (
    "__next_data__",
    "__nuxt_data__",
    "drupal-settings-json",
    "application/json",
    "self.__next_f.push",
    "drupalsettings",
    "drupal.settings",
)
_HTML_CACHE_LOCAL = threading.local()


class _ParsedHtml:
    __slots__ = (
        "_html_lower",
        "_inline_pairs",
        "_labeled_pairs",
        "_meta_topics", "_open_graph", "_json_ld_items", "_full_text",
        "_soup",
        "curriculum_hits",
        "detected_access",
        "explicit_lang",
        "has_catalog_type",
        "html",
        "page_lang_by_url",
    )

    def __init__(self, html: str) -> None:
        self.html = html
        self._html_lower: str | None = None
        self._soup: BeautifulSoup | None = None
        self._labeled_pairs: list[tuple[str, str]] | None = None
        self._inline_pairs: list[tuple[str, str]] | None = None
        self._meta_topics: tuple[str | None, list[str]] | None = None
        self._open_graph: dict[str, Any] | None = None
        self._json_ld_items: list[Any] | None = None
        self._full_text: str | None = None
        self.explicit_lang: tuple[bool, str | None] = (False, None)
        self.has_catalog_type: bool | None = None
        self.detected_access: tuple[bool, AccessType | None] = (False, None)
        self.page_lang_by_url: dict[str, str | None] = {}
        self.curriculum_hits: int | None = None

    @property
    def full_text(self) -> str:
        if self._full_text is None:
            self._full_text = self.soup.get_text(" ", strip=True)
        return self._full_text

    @property
    def html_lower(self) -> str:
        if self._html_lower is None:
            self._html_lower = self.html.casefold()
        return self._html_lower

    @property
    def soup(self) -> BeautifulSoup:
        if self._soup is None:
            self._soup = BeautifulSoup(self.html, _HTML_TREE_PARSER)
        return self._soup

    @property
    def labeled_pairs(self) -> list[tuple[str, str]]:
        if self._labeled_pairs is None:
            self._labeled_pairs = _labeled_values(self.soup)
        return self._labeled_pairs

    @property
    def inline_pairs(self) -> list[tuple[str, str]]:
        if self._inline_pairs is None:
            self._inline_pairs = _inline_labeled_values(self.soup)
        return self._inline_pairs

    @property
    def meta_topics(self) -> tuple[str | None, list[str]]:
        if self._meta_topics is None:
            soup = self.soup
            p_title = (
                clean_text_field(soup.title.get_text(" ", strip=True))
                if soup.title is not None
                else None
            )
            m_kws: list[str] = []
            for meta in soup.find_all("meta"):
                key = str(meta.get("name") or meta.get("property") or "").casefold()
                if key not in {"keywords", "article:section"}:
                    continue
                raw_content = meta.attrs.get("content")
                value = clean_text_field(raw_content if isinstance(raw_content, str) else None)
                if value:
                    m_kws.extend(_split_delimited_values(value))
            self._meta_topics = (p_title, m_kws)
        return self._meta_topics


def get_parsed_html(html: str) -> _ParsedHtml:
    ring: list[_ParsedHtml] | None = getattr(_HTML_CACHE_LOCAL, "ring", None)
    if ring is None:
        ring = []
        _HTML_CACHE_LOCAL.ring = ring
    html_len = len(html)
    for idx, entry in enumerate(ring):
        if entry.html is html or (len(entry.html) == html_len and entry.html == html):
            if idx > 0:
                ring.insert(0, ring.pop(idx))
            return entry
    created = _ParsedHtml(html)
    ring.insert(0, created)
    if len(ring) > 6:
        ring.pop()
    return created


def _bounded_tag_text(tag: Tag, max_chars: int = 96) -> str | None:
    parts: list[str] = []
    total = 0
    for chunk in tag.stripped_strings:
        total += len(chunk) + (1 if parts else 0)
        if total > max_chars:
            return None
        parts.append(chunk)
    return " ".join(parts)


def _is_relevant_label(label_text: str) -> bool:
    stripped = label_text.strip()
    if not stripped:
        return False
    clean_key = stripped.rstrip(":：").strip()
    return bool(
        stripped in {"duration", "level"}
        or _DURATION_LABEL.search(stripped)
        or _LEVEL_LABEL.search(stripped)
        or _TOPIC_LABEL.search(stripped)
        or _LANGUAGE_LABEL.fullmatch(clean_key)
        or _PRICE_LABEL.fullmatch(clean_key)
        or _CERTIFICATE_LABEL.fullmatch(clean_key)
    )


def extract_page_language(html: str, url: str) -> str | None:
    """Prefer clear course-text language evidence over the LMS interface locale."""
    doc = get_parsed_html(html)
    if url in doc.page_lang_by_url:
        return doc.page_lang_by_url[url]
    computed = _extract_page_language_from_doc(doc, url)
    doc.page_lang_by_url[url] = computed
    return computed


def _extract_page_language_from_doc(doc: _ParsedHtml, url: str) -> str | None:
    soup = doc.soup
    explicit_language = _explicit_labeled_language_from_doc(doc)
    if explicit_language is not None:
        return explicit_language

    html_tag = soup.find("html")
    interface_language: str | None = None
    if isinstance(html_tag, Tag):
        interface_language = _normalize_language(
            html_tag.get("lang") or html_tag.get("xml:lang")
        )
    title = ""
    title_meta = soup.find("meta", property="og:title")
    if isinstance(title_meta, Tag):
        content = title_meta.get("content")
        if isinstance(content, str):
            title = content
    if not title:
        heading = soup.find(["h1", "h2"])
        title = heading.get_text(" ", strip=True) if heading is not None else ""
    if not title and soup.title is not None:
        title = soup.title.get_text(" ", strip=True)
    description = ""
    for selector in ('meta[property="og:description"]', 'meta[name="description"]'):
        metadata = soup.select_one(selector)
        if isinstance(metadata, Tag):
            content = metadata.get("content")
            if isinstance(content, str) and content.strip():
                description = content
                break
    course_text = " ".join(value for value in (title, description) if value)
    if not description:
        main = soup.find(["main", "article"]) or soup.find(id=_REGION_MAIN_RE)
        if isinstance(main, Tag):
            paragraphs = [
                clean_text_field(paragraph.get_text(" ", strip=True))
                for paragraph in main.find_all("p")
                if not paragraph.find_parent("form")
            ]
            course_text = " ".join(
                [course_text, *(value for value in paragraphs[:3] if value)]
            )
    meta_languages: list[str] = []
    for meta in soup.find_all("meta"):
        key = str(
            meta.get("property")
            or meta.get("http-equiv")
            or meta.get("name")
            or ""
        ).casefold()
        if key in {"og:locale", "content-language", "language"}:
            language = _normalize_language(meta.get("content"))
            if language:
                meta_languages.append(language)

    path_languages: list[str] = []
    for segment in urlsplit(url).path.split("/"):
        normalized = segment.casefold()
        if re.fullmatch(r"(?:es|en|pt|fr)(?:-[a-z]{2})?", normalized):
            language = _normalize_language(normalized)
            if language:
                path_languages.append(language)

    content_language = _infer_language_from_text(course_text)
    if content_language and content_language != "und":
        return content_language
    if meta_languages and (
        interface_language is None or meta_languages[0] != interface_language
    ):
        return meta_languages[0]
    if interface_language:
        return resolve_fallback_language(interface_language, course_text)
    if meta_languages:
        return meta_languages[0]
    if path_languages:
        return resolve_fallback_language(path_languages[0], course_text)
    if content_language:
        return content_language
    main = soup.find(["main", "article"]) or soup.body or soup
    return _infer_language_from_text(main.get_text(" ", strip=True))


def _explicit_labeled_language_from_doc(doc: _ParsedHtml) -> str | None:
    computed, cached = doc.explicit_lang
    if computed:
        return cached
    result: str | None = None
    for label, value in (*doc.labeled_pairs, *doc.inline_pairs):
        if not _LANGUAGE_LABEL.fullmatch(label.strip().rstrip(":：")):
            continue
        if value.strip():
            result = _normalize_language(value) or "und"
            break
    doc.explicit_lang = (True, result)
    return result


def _explicit_labeled_language(soup: BeautifulSoup) -> str | None:
    for label, value in [*_labeled_values(soup), *_inline_labeled_values(soup)]:
        if not _LANGUAGE_LABEL.fullmatch(label.strip().rstrip(":：")):
            continue
        if value.strip():
            return _normalize_language(value) or "und"
    return None


def _labeled_values(soup: BeautifulSoup) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []

    def adjacent_value(label: Tag) -> Tag | None:
        current: Tag | None = label
        for _ in range(3):
            if current is None:
                break
            for sibling in current.find_next_siblings():
                if sibling.name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                    continue
                sibling_text = sibling.get_text(" ", strip=True)
                sibling_classes: Any = sibling.attrs.get("class", [])
                if (
                    not sibling_text.strip(" :-\u2013—")
                    or _COLON_PREFIX_RE.match(sibling_text)
                    or (
                        isinstance(sibling_classes, list)
                        and any("separator" in str(name).casefold() for name in sibling_classes)
                    )
                ):
                    continue
                return sibling
            current = current.parent if isinstance(current.parent, Tag) else None
        return None

    for definition in soup.find_all("dt"):
        def_text = definition.get_text(" ", strip=True)
        if not _is_relevant_label(def_text):
            continue
        value_element = definition.find_next_sibling("dd")
        if value_element is not None:
            pairs.append((def_text, value_element.get_text(" ", strip=True)))
    for row in soup.find_all("tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) >= 2:
            cell_label = cells[0].get_text(" ", strip=True)
            if _is_relevant_label(cell_label):
                pairs.append((cell_label, cells[1].get_text(" ", strip=True)))
    for item in soup.find_all(["li", "div", "p"]):
        label_element = item.find(["strong", "b", "label"])
        if label_element is not None:
            label_text = label_element.get_text(" ", strip=True)
            if not _is_relevant_label(label_text):
                continue
            item_text = item.get_text(" ", strip=True)
            if item.name == "p" and (
                not item_text.startswith(label_text)
                or len(item_text) > 160
                or not (
                    label_text.rstrip().endswith((":", "："))
                    or item_text[len(label_text) :].lstrip().startswith((":", "："))
                )
            ):
                continue
            remainder = item_text.replace(label_text, "", 1).strip(" :-\u2013")
            if remainder:
                pairs.append((label_text, remainder))
        elif item.name == "li":
            text = item.get_text(" ", strip=True)
            label_text, separator, raw_value = text.partition(":")
            if separator and _is_relevant_label(label_text):
                pairs.append((label_text, raw_value.strip()))
    for label in soup.find_all(["h2", "h3", "h4"]):
        h_text = label.get_text(" ", strip=True)
        if not _is_relevant_label(h_text):
            continue
        value_element = adjacent_value(label)
        if value_element is not None:
            pairs.append((h_text, value_element.get_text(" ", strip=True)))
    for label in soup.find_all(["strong", "span"]):
        short_text = _bounded_tag_text(label, 96)
        if short_text is None or not _is_relevant_label(short_text):
            continue
        value_element = adjacent_value(label)
        if value_element is not None:
            pairs.append((short_text, value_element.get_text(" ", strip=True)))
    for p_label in soup.find_all("p"):
        short_p = _bounded_tag_text(p_label, 64)
        if short_p is None:
            continue
        clean_p = short_p.strip().rstrip(":：").strip()
        if not _STANDALONE_P_LABEL_RE.fullmatch(clean_p):
            continue
        sib = p_label.find_next_sibling(["p", "div", "span", "strong", "dd"])
        if isinstance(sib, Tag):
            sib_text = sib.get_text(" ", strip=True)
            if sib_text and not _STANDALONE_P_LABEL_RE.fullmatch(
                sib_text.strip().rstrip(":：").strip()
            ):
                pairs.append((clean_p, sib_text))
    for label in soup.find_all(True):
        short_lang = _bounded_tag_text(label, 64)
        if short_lang is not None:
            stripped_lang = short_lang.strip().rstrip(":：")
            if _LANGUAGE_LABEL.fullmatch(stripped_lang):
                value_element = adjacent_value(label)
                if value_element is not None:
                    pairs.append((stripped_lang, value_element.get_text(" ", strip=True)))
        classes: list[str] | str = label.attrs.get("class", [])
        if not classes:
            continue
        class_names = classes if isinstance(classes, list) else [classes]
        if not any("label" in str(name).casefold() for name in class_names):
            continue
        cls_label_text = label.get_text(" ", strip=True)
        if not _is_relevant_label(cls_label_text):
            continue
        value_element = adjacent_value(label)
        if value_element is not None:
            pairs.append((cls_label_text, value_element.get_text(" ", strip=True)))
    return pairs


def _inline_labeled_values(soup: BeautifulSoup) -> list[tuple[str, str]]:
    scope = (
        soup.find(["main", "article"])
        or soup.find(id=_REGION_MAIN_RE)
        or soup.body
        or soup
    )
    text = scope.get_text(" \n", strip=True)
    values = [
        ("duration", match.group(1).strip())
        for match in _INLINE_DURATION.finditer(text)
    ]
    values.extend(
        ("duration", match.group(1).strip())
        for match in _INLINE_EFFORT_DURATION.finditer(text)
    )
    values.extend(
        ("duration", match.group("duration").strip())
        for match in _PROSE_DURATION.finditer(text)
    )
    values.extend(
        ("level", match.group(1).strip())
        for match in _INLINE_LEVEL.finditer(text)
    )
    values.extend(
        ("level", match.group(1).strip())
        for match in _REVERSE_LEVEL.finditer(text)
    )
    values.extend(
        ("language", match.group(1).strip())
        for match in _INLINE_LANGUAGE.finditer(text)
    )
    return values


def _normalize_keyword_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    without_marks = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    return " ".join(re.sub(r"[^a-z0-9]+", " ", without_marks).split())


def _split_delimited_values(value: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    for index, character in enumerate(value):
        if character == "(":
            depth += 1
        elif character == ")" and depth:
            depth -= 1
        elif character in ",;" and depth == 0:
            part = clean_text_field(value[start:index])
            if part:
                parts.append(part)
            start = index + 1
    part = clean_text_field(value[start:])
    if part:
        parts.append(part)
    return parts


def _is_image_credit_caption(value: str) -> bool:
    text = value.strip()
    return bool(
        text.startswith("©")
        or re.match(r"^copyright\b", text, re.IGNORECASE)
        or _IMAGE_CREDIT_PREFIX.match(text)
    )


def _is_truncated_description(value: str) -> bool:
    return "..." in value or "…" in value


def is_usable_description_text(value: Any) -> bool:
    text = clean_text_field(value)
    return bool(
        text
        and not _is_image_credit_caption(text)
        and not _is_truncated_description(text)
    )


def _is_learning_objectives_marker(value: str) -> bool:
    text = _normalize_keyword_text(value)
    if text in {
        "objective",
        "objectives",
        "learning objective",
        "learning objectives",
        "objetivo",
        "objetivos",
        "objectivo",
        "objectivos",
        "objetivu",
        "objectifs",
        "objectives of learning",
        "objetivos de aprendizaje",
        "objetivos de aprendizagem",
        "objectivos de aprendizagem",
        "objetivu aprendizajen",
    }:
        return True
    return text.startswith(
        (
            "learning objective",
            "objectives ",
            "objetivos ",
            "objectivos ",
            "objetivu ",
            "objectifs ",
            "what you will learn",
            "what youll learn",
            "through this course you will",
            "through this online course you will",
            "at the end of this course",
            "at the end of this online course",
            "at the end of the course",
            "by the end of this course",
            "by the end of this online course",
            "in this course you will be able",
            "after completing this course",
            "upon completion of this course",
            "al final de este curso",
            "al final del curso",
            "al finalizar este curso",
            "apos a conclusao",
            "ao final deste curso",
            "ao concluir este curso",
            "ao final do curso",
            "no final do curso",
        )
    )


warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

_LICENSE_OR_COOKIE_BOILERPLATE_RE = re.compile(
    r"(?:creative\s+commons(?:\s+license)?|licencia\s+(?:de\s+)?creative\s+commons|"
    r"licensed\s+under\s+a?\s*creative\s+commons|litzentziapean|"
    r"utilizamos\s+cookies|we\s+use\s+cookies\s+to\s+ensure)",
    re.IGNORECASE,
)
_GENERIC_SECTION_HEADINGS = frozenset(
    {
        "avisos",
        "announcements",
        "bibliography",
        "bibliografia",
        "calendario",
        "evaluacion",
        "evaluation",
        "foro",
        "forum",
        "general",
        "information",
        "informacion",
        "introduction",
        "introduccion",
        "news",
        "noticias",
        "presentacion",
        "resources",
        "recursos",
        "syllabus",
        "temario",
        "topic outline",
        "weekly outline",
    }
)
_TITLE_STOPWORDS = frozenset(
    {
        "about",
        "course",
        "courses",
        "curso",
        "cursos",
        "de",
        "del",
        "der",
        "des",
        "die",
        "el",
        "en",
        "for",
        "free",
        "from",
        "fundamentals",
        "guide",
        "introduccion",
        "introduction",
        "la",
        "las",
        "learn",
        "learning",
        "les",
        "los",
        "online",
        "para",
        "part",
        "por",
        "the",
        "und",
        "una",
        "with",
    }
)


def _is_license_or_cookie_boilerplate(text: str) -> bool:
    return len(text) < 200 and bool(_LICENSE_OR_COOKIE_BOILERPLATE_RE.search(text))


_FRAGMENT_CTA_LEAD_RE = re.compile(
    r"^(?:and|or|to)\s+(?:get\s+access|get\s+started|start\s+learning|continue|join\s+the)\b",
    re.IGNORECASE,
)
_TECH_ACRONYM_TOKENS = frozenset(
    {"3d", "5g", "ai", "bi", "ci", "cv", "db", "dl", "ia", "js", "ki", "ml", "qa", "rl", "ui", "ux"}
)


def _topical_title_tokens(text: str | None) -> set[str]:
    if not text:
        return set()
    norm = _normalize_keyword_text(text)
    tokens = {
        tok
        for tok in re.findall(r"[a-zA-ZÀ-ÿ0-9]{3,}", norm)
        if tok not in _TITLE_STOPWORDS and not tok.isdigit()
    }
    for short_tok in re.findall(r"\b[a-z0-9]{2}\b", norm):
        if short_tok in _TECH_ACRONYM_TOKENS:
            tokens.add(short_tok)
    return tokens


def _specific_course_title_tokens(course_name: Any) -> set[str]:
    if not isinstance(course_name, str) or not course_name.strip():
        return set()
    if ":" in course_name:
        _, subtitle = course_name.split(":", 1)
        sub_tokens = _topical_title_tokens(subtitle)
        if sub_tokens:
            return sub_tokens
    return _topical_title_tokens(course_name)


def _tokens_match_loosely(a: str, b: str) -> bool:
    if a == b:
        return True
    a_sing = a.rstrip("s")
    b_sing = b.rstrip("s")
    if len(a_sing) >= 3 and a_sing == b_sing:
        return True
    if len(a) >= 6 and len(b) >= 6 and a.replace("s", "") == b.replace("s", ""):
        return True
    return False


def _title_token_overlap_count(
    title_tokens: set[str],
    candidate_tokens: set[str],
) -> int:
    if not title_tokens or not candidate_tokens:
        return 0
    return sum(
        1
        for t_tok in title_tokens
        if any(_tokens_match_loosely(t_tok, c_tok) for c_tok in candidate_tokens)
    )


def _detail_summary_paragraphs(
    main: Tag,
    course_name: Any,
) -> list[str]:
    course_name_key = _normalize_keyword_text(
        course_name if isinstance(course_name, str) else ""
    )
    has_main_h1 = main.find("h1") is not None
    seen_h1 = not has_main_h1
    pre_h1_paragraphs: list[str] = []
    short_lead_paragraphs: list[str] = []
    paragraphs: list[str] = []
    seen: set[str] = set()
    for element in main.find_all(["h1", "h2", "h3", "h4", "p"]):
        if element.name != "p":
            if element.name == "h1":
                seen_h1 = True
            heading_txt = clean_text_field(element.get_text(" ", strip=True)) or ""
            if _is_learning_objectives_marker(heading_txt) and seen_h1 and (
                paragraphs or short_lead_paragraphs
            ):
                break
            if paragraphs:
                if sum(len(p) for p in paragraphs) >= 60:
                    break
                short_lead_paragraphs = list(paragraphs)
                paragraphs = []
            continue
        text = clean_text_field(element.get_text(" ", strip=True))
        if not text:
            continue
        text_key = _normalize_keyword_text(text)
        if _is_learning_objectives_marker(text):
            if seen_h1:
                break
            continue
        if (
            len(text) < 30
            or (len(text) < 90 and _FRAGMENT_CTA_LEAD_RE.search(text) is not None)
            or _is_image_credit_caption(text)
            or _is_license_or_cookie_boilerplate(text)
            or (course_name_key and text_key == course_name_key)
            or text_key in seen
        ):
            continue
        seen.add(text_key)
        if seen_h1:
            paragraphs.append(text)
        else:
            pre_h1_paragraphs.append(text)

    if not paragraphs and short_lead_paragraphs:
        paragraphs = short_lead_paragraphs
    if not paragraphs and pre_h1_paragraphs:
        paragraphs = pre_h1_paragraphs

    if len(paragraphs) >= 2 and len(paragraphs[0]) >= 180:
        specific_tokens = _specific_course_title_tokens(course_name)
        first_tokens = _topical_title_tokens(paragraphs[0])
        if (
            specific_tokens
            and _title_token_overlap_count(specific_tokens, first_tokens) == 0
        ):
            for idx_p, cand_p in enumerate(paragraphs[1:4], start=1):
                if len(cand_p) >= 60 and (
                    _title_token_overlap_count(
                        specific_tokens, _topical_title_tokens(cand_p)
                    )
                    > 0
                ):
                    paragraphs = [
                        cand_p,
                        *paragraphs[:idx_p],
                        *paragraphs[idx_p + 1 :],
                    ]
                    break

    if sum(len(p) for p in paragraphs) < 60:
        for element in main.select(
            "[class*='summary'], [class*='description'], [class*='excerpt'], .no-overflow"
        ):
            if element.find_parent("form") or element.find_parent(["nav", "footer"]):
                continue
            text = clean_text_field(element.get_text(" ", strip=True))
            if not text:
                continue
            text_key = _normalize_keyword_text(text)
            if (
                30 <= len(text) <= 2400
                and not _is_image_credit_caption(text)
                and not _is_license_or_cookie_boilerplate(text)
                and not _is_learning_objectives_marker(text)
                and (not course_name_key or text_key != course_name_key)
                and text_key not in seen
            ):
                seen.add(text_key)
                paragraphs.append(text)
                if sum(len(p) for p in paragraphs) >= 320:
                    break

    if sum(len(p) for p in paragraphs) < 60:
        section_titles: list[str] = []
        for sec in main.select(
            ".sectionname, .section-title, .course-section-header h3, li.section h3"
        ):
            sec_txt = clean_text_field(sec.get_text(" ", strip=True))
            if not sec_txt or len(sec_txt) < 4 or len(sec_txt) > 120:
                continue
            sec_key = _normalize_keyword_text(sec_txt)
            numbered_unit = re.fullmatch(
                r"(?:tema|topic|unit|unidad|modulo|module|week|semana)\s*\d+",
                sec_key,
            )
            if (
                sec_key in _GENERIC_SECTION_HEADINGS
                or sec_key == course_name_key
                or numbered_unit is not None
                or sec_key in seen
            ):
                continue
            seen.add(sec_key)
            section_titles.append(sec_txt)
            if len(section_titles) >= 8:
                break
        if len(section_titles) >= 3:
            joined_sections = "; ".join(section_titles)
            if len(joined_sections) >= 55:
                paragraphs.append(joined_sections)
    return paragraphs


def _keyword_is_noise(
    value: str,
    course_title: str | None,
    page_title: str | None,
) -> bool:
    text = value.strip()
    normalized = _normalize_keyword_text(text)
    if not normalized:
        return True
    if normalized in _CMS_KEYWORDS or normalized in _UI_KEYWORDS:
        return True
    if (
        (course_title and normalized == _normalize_keyword_text(course_title))
        or (page_title and normalized == _normalize_keyword_text(page_title))
        or "|" in text
        or text.endswith((":", "："))
        or len(text) > 80
        or _is_learning_objectives_marker(text)
        or len(re.findall(r"[.!?](?=\s|$)", text)) > 1
    ):
        return True
    return False


def _page_keywords_and_category(
    soup: BeautifulSoup,
    title: str | None,
    existing_keywords: list[str] | None,
    existing_category: str | None,
    *,
    doc: _ParsedHtml | None = None,
) -> tuple[list[str] | None, str | None]:
    keywords = _normalize_keywords(existing_keywords) or []
    if doc is not None:
        page_title, meta_kws = doc.meta_topics
        keywords.extend(meta_kws)
        pairs = doc.labeled_pairs
    else:
        page_title = (
            clean_text_field(soup.title.get_text(" ", strip=True))
            if soup.title is not None
            else None
        )
        for meta in soup.find_all("meta"):
            key = str(meta.get("name") or meta.get("property") or "").casefold()
            raw_content = meta.attrs.get("content")
            value = clean_text_field(raw_content if isinstance(raw_content, str) else None)
            if not value:
                continue
            if key in {"keywords", "article:section"}:
                keywords.extend(_split_delimited_values(value))
        pairs = _labeled_values(soup)
    keywords.extend(
        part
        for label, value in pairs
        if _TOPIC_LABEL.search(label)
        for part in _split_delimited_values(value)
    )
    deduped: list[str] = []
    seen_keywords: set[str] = set()
    for value in keywords:
        if _keyword_is_noise(value, title, page_title):
            continue
        key = _normalize_keyword_text(value)
        if key not in seen_keywords:
            deduped.append(value)
            seen_keywords.add(key)
    category = existing_category
    if not category:
        resolved = resolve_category(
            keywords=deduped or None,
            title=title,
        )
        if resolved != "Pendiente_Categoria":
            category = resolved
    return deduped or None, category


def enrich_course_candidate_from_html(
    candidate: dict[str, Any],
    html: str,
    base_url: str,
) -> dict[str, Any]:
    """Enrich candidates with clean detail summaries and explicit labeled values."""
    enriched = dict(candidate)
    doc = get_parsed_html(html)
    soup = doc.soup
    explicit_language = _explicit_labeled_language_from_doc(doc)
    if explicit_language is not None:
        enriched["in_language"] = explicit_language
    elif not enriched.get("in_language"):
        language = extract_page_language(html, base_url)
        if language:
            enriched["in_language"] = language

    pairs = [*doc.labeled_pairs, *doc.inline_pairs]
    if not enriched.get("time_required"):
        for label, value in pairs:
            if label == "duration" or _DURATION_LABEL.search(label):
                duration, valid = parse_and_normalize_duration(value)
                if valid and duration:
                    enriched["time_required"] = duration
                    break
    if not enriched.get("educational_level"):
        for label, value in pairs:
            if label == "level" or _LEVEL_LABEL.search(label):
                level = resolve_educational_level(value)
                if level:
                    enriched["educational_level"] = level
                    break
    if not enriched.get("educational_level"):
        badge_lvl = _standalone_level_badge_fallback(
            soup, title=enriched.get("name")
        )
        if badge_lvl is not None:
            enriched["educational_level"] = badge_lvl
    contextual_keywords = [
        part
        for label, value in pairs
        if _TOPIC_LABEL.search(label) and value
        for part in _split_delimited_values(value)
    ]
    if contextual_keywords:
        enriched["keywords"] = [*(enriched.get("keywords") or []), *contextual_keywords]

    if not enriched.get("time_required") and '"duration"' in html:
        jld_dur = _jsonld_course_duration_fallback(doc.soup)
        if jld_dur is not None:
            enriched["time_required"] = jld_dur

    if not enriched.get("time_required"):
        m_eff = _EXPLICIT_INLINE_EFFORT_FALLBACK_RE.search(
            doc.full_text
        )
        if m_eff:
            eff_dur, eff_ok = parse_and_normalize_duration(m_eff.group(1))
            if eff_ok and eff_dur:
                enriched["time_required"] = eff_dur

    if not enriched.get("image") and "pluginfile.php/" in doc.html_lower:
        m_ov_img = _MOODLE_OVERVIEWFILE_IMAGE_RE.search(_html_lib.unescape(html))
        if m_ov_img:
            abs_img = _url_join(base_url, m_ov_img.group(1).strip())
            sp_img = _url_split(abs_img)
            base_host = (
                (_url_split(base_url).hostname or "")
                .casefold()
                .removeprefix("www.")
            )
            img_host = (sp_img.hostname or "").casefold().removeprefix("www.")
            if (
                sp_img.scheme in {"http", "https"}
                and img_host
                and (
                    not base_host
                    or img_host == base_host
                    or img_host.endswith(f".{base_host}")
                )
            ):
                norm_img_path = _url_quote(
                    _url_unquote(sp_img.path),
                    safe="/:@!$&'()*+,;=-._~",
                )
                query_suffix = f"?{sp_img.query}" if sp_img.query else ""
                enriched["image"] = (
                    f"{sp_img.scheme}://{sp_img.netloc}"
                    f"{norm_img_path}{query_suffix}"
                )

    is_free_from_pairs, access_from_pairs = _evaluate_labeled_access_and_price(pairs)
    if (
        access_from_pairs is AccessType.free_no_certificate
        and _has_explicit_course_badge_evidence(soup, page_url=base_url)
    ):
        access_from_pairs = AccessType.free_with_certificate
    if is_free_from_pairs is False and not _STRUCTURED_ZERO_PRICE_RE.search(html):
        enriched["is_accessible_for_free"] = False
    elif (
        enriched.get("is_accessible_for_free") is False
        and is_free_from_pairs is not False
        and re.search(
            r"\b(?:register|enroll|sign\s*up)\s*\|\s*free\b",
            doc.full_text,
            re.IGNORECASE,
        )
        is not None
    ):
        enriched["is_accessible_for_free"] = True
    if not enriched.get("access_type"):
        if access_from_pairs is not None:
            enriched["access_type"] = access_from_pairs
        else:
            detected_html_access = detect_access_type_from_html(html)
            if detected_html_access is not None:
                enriched["access_type"] = detected_html_access
    elif (
        enriched.get("access_type")
        in {AccessType.free_no_certificate, AccessType.free_no_certificate.value}
        and _has_explicit_course_badge_evidence(soup, page_url=base_url)
    ):
        enriched["access_type"] = AccessType.free_with_certificate

    description = clean_text_field(enriched.get("description"))
    invalid_description = bool(
        description
        and (
            _is_image_credit_caption(description)
            or _is_truncated_description(description)
        )
    )
    if invalid_description:
        description = None
    main = (
        soup.find(["main", "article"])
        or soup.find(id=_REGION_MAIN_RE)
        or soup.body
        or soup
    )
    paragraphs = _detail_summary_paragraphs(main, enriched.get("name"))
    summary = clean_text_field(" ".join(paragraphs))
    summary_is_prefix = bool(
        description
        and summary
        and len(_normalize_keyword_text(summary))
        > len(_normalize_keyword_text(description)) + 20
        and _normalize_keyword_text(summary).startswith(
            _normalize_keyword_text(description)
        )
    )
    title_tokens = _topical_title_tokens(
        enriched.get("name") if isinstance(enriched.get("name"), str) else None
    )
    desc_tokens = _topical_title_tokens(description)
    summary_tokens = _topical_title_tokens(summary)
    specific_tokens = _specific_course_title_tokens(enriched.get("name"))
    desc_overlap = _title_token_overlap_count(title_tokens, desc_tokens)
    summary_overlap = _title_token_overlap_count(title_tokens, summary_tokens)
    spec_desc_overlap = _title_token_overlap_count(specific_tokens, desc_tokens)
    spec_summary_overlap = _title_token_overlap_count(
        specific_tokens, summary_tokens
    )
    meta_looks_generic_slogan = bool(
        description
        and summary
        and len(summary) >= 120
        and title_tokens
        and (
            (
                desc_overlap == 0
                and (
                    summary_overlap > 0
                    or len(summary) >= max(240, len(description) * 2)
                )
            )
            or (
                summary_overlap > desc_overlap
                and len(summary) >= max(180, int(len(description) * 1.4))
            )
            or (
                spec_desc_overlap == 0
                and spec_summary_overlap > 0
                and len(summary) >= 140
            )
        )
    )
    should_replace_description = bool(
        not description
        or len(description) < 60
        or summary_is_prefix
        or meta_looks_generic_slogan
    )
    if summary and len(summary) >= 60 and should_replace_description:
        enriched["description"] = summary
    elif invalid_description:
        enriched["description"] = None

    keywords, category = _page_keywords_and_category(
        soup,
        enriched.get("name"),
        enriched.get("keywords"),
        enriched.get("category"),
        doc=doc,
    )
    if keywords:
        enriched["keywords"] = keywords
    else:
        enriched.pop("keywords", None)
    if category:
        enriched["category"] = category
    cur_cat = enriched.get("category")
    raw_name = str(enriched.get("name") or "").strip()
    raw_desc = str(enriched.get("description") or "").strip()
    if (
        (not cur_cat or cur_cat == "Pendiente_Categoria")
        and raw_desc
        and _ACRONYM_TITLE_FALLBACK_RE.fullmatch(raw_name)
    ):
        topical_desc = strip_consortium_attribution_for_category(
            raw_desc[:1200]
        )
        if len(topical_desc) >= 25:
            rescued = resolve_category(
                title=raw_name,
                keywords=[topical_desc],
            )
            if rescued != "Pendiente_Categoria":
                enriched["category"] = rescued
    return enriched


def has_catalog_primary_type(html: str) -> bool:
    """Detect page-level JSON-LD types that describe indexes rather than a course."""
    doc = get_parsed_html(html)
    if doc.has_catalog_type is not None:
        return doc.has_catalog_type
    if "ld+json" not in doc.html_lower:
        doc.has_catalog_type = False
        return False
    computed = _compute_has_catalog_primary_type(doc.soup)
    doc.has_catalog_type = computed
    return computed


def _compute_has_catalog_primary_type(soup: BeautifulSoup) -> bool:
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            roots = json.loads(raw)
        except json.JSONDecodeError:
            continue
        pending = list(_as_list(roots))
        visited = 0
        while pending and visited < 256:
            root = pending.pop()
            visited += 1
            if not isinstance(root, dict):
                continue
            types = root.get("@type", root.get("type", []))
            for value in _as_list(types):
                if not isinstance(value, str):
                    continue
                normalized = value.strip().rstrip("/").rsplit("/", 1)[-1].casefold()
                if normalized.startswith("schema:"):
                    normalized = normalized.split(":", 1)[1]
                if normalized in _CATALOG_PAGE_TYPES:
                    return True
            graph = root.get("@graph")
            if isinstance(graph, list):
                pending.extend(graph[:256 - visited])
    return False


def _normalize_keywords(value: Any) -> list[str] | None:
    items: list[str] = []
    for item in _as_list(value):
        if isinstance(item, str):
            items.extend(_split_delimited_values(item))
        else:
            for text in _text_values(item):
                items.extend(_split_delimited_values(text))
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


def _is_paid_certificate_offer(offer: dict[str, Any]) -> bool:
    return bool(
        any(price > 0 for price in _offer_prices(offer))
        and re.search(
            r"\b(?:certificate|certification|credential|badge|certificado|insignia)\b",
            " ".join(_text_values(offer)).casefold(),
        )
    )


def _has_only_paid_certificate_offers(data: dict[str, Any]) -> bool:
    positive_offers = [
        offer
        for offer in _as_list(data.get("offers"))
        if isinstance(offer, dict) and any(price > 0 for price in _offer_prices(offer))
    ]
    return bool(positive_offers) and all(
        _is_paid_certificate_offer(offer) for offer in positive_offers
    )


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
    if (
        _is_explicit_true(data.get("isAccessibleForFree"))
        and _has_only_paid_certificate_offers(data)
    ):
        return AccessType.free_audit_paid_certificate
    return None


def strip_consortium_attribution_for_category(text: str) -> str:
    if not text:
        return ""
    cleaned = _CONSORTIUM_BOILERPLATE_SENTENCE_RE.sub(" ", text)
    cleaned = _ORPHAN_TRAILING_LEARN_PROMPT_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


_BADGE_BASE_EXCLUDED_TAGS: frozenset[str] = frozenset(
    {
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "nav",
        "footer",
        "form",
        "aside",
        "table",
        "select",
        "button",
    }
)
_BADGE_LIST_CONTAINER_TAGS: frozenset[str] = frozenset({"li", "ul", "ol"})


def _get_indexed_badge_candidates(
    scope: Tag,
) -> list[tuple[frozenset[int], bool, str | None]]:
    root: Tag = scope
    while isinstance(root.parent, Tag):
        root = root.parent
    badge_ring: list[
        tuple[Tag, list[tuple[frozenset[int], bool, str | None]]]
    ] | None = getattr(_HTML_CACHE_LOCAL, "badge_ring", None)
    if badge_ring is None:
        badge_ring = []
        _HTML_CACHE_LOCAL.badge_ring = badge_ring
    for idx, (cached_root, cached_cands) in enumerate(badge_ring):
        if cached_root is root:
            if idx > 0:
                badge_ring.insert(0, badge_ring.pop(idx))
            return cached_cands

    candidates: list[tuple[frozenset[int], bool, str | None]] = []
    for sp in root.find_all("span"):
        if not isinstance(sp, Tag):
            continue
        sp_txt = _bounded_tag_text(sp, 32)
        if sp_txt is None:
            continue
        cleaned = sp_txt.strip()
        if not cleaned or cleaned.casefold() not in _STANDALONE_LEVEL_BADGE_VALUES:
            continue

        excluded = False
        in_list = False
        in_header = False
        anc_ids: set[int] = set()
        for parent in sp.parents:
            anc_ids.add(id(parent))
            pname = parent.name
            if pname in _BADGE_BASE_EXCLUDED_TAGS:
                excluded = True
                break
            if pname in _BADGE_LIST_CONTAINER_TAGS:
                in_list = True
            elif pname == "header":
                in_header = True
        if excluded:
            continue

        raw_cls: Any = sp.attrs.get("class", [])
        cls_items = raw_cls if isinstance(raw_cls, list) else [raw_cls]
        sp_cls = " ".join(str(c) for c in cls_items)
        has_badge_cls = bool(_LEVEL_BADGE_CLASS_RE.search(sp_cls))
        if in_list and (not has_badge_cls or in_header):
            continue

        has_path_sib = False
        if in_list or not has_badge_cls:
            has_path_sib = bool(
                sp.parent
                and any(
                    isinstance(ch, Tag)
                    and ch is not sp
                    and "learning path" in ch.get_text(" ", strip=True).casefold()
                    for ch in sp.parent.children
                )
            )
        if in_list:
            if not has_path_sib:
                continue
        elif not has_badge_cls and not has_path_sib:
            continue

        lvl = resolve_educational_level(cleaned)
        candidates.append((frozenset(anc_ids), in_list, lvl))

    badge_ring.insert(0, (root, candidates))
    if len(badge_ring) > 8:
        badge_ring.pop()
    return candidates


def _scan_badge_levels(
    scope: Tag, *, allow_learning_path_list: bool = False
) -> tuple[list[str], int]:
    scope_id = id(scope)
    resolved_levels: list[str] = []
    matched_spans = 0
    for anc_ids, in_list, lvl in _get_indexed_badge_candidates(scope):
        if scope_id not in anc_ids:
            continue
        if in_list and not allow_learning_path_list:
            continue
        matched_spans += 1
        if lvl and lvl not in resolved_levels:
            resolved_levels.append(lvl)
    return resolved_levels, matched_spans


def _collect_badge_levels(
    scope: Tag, *, allow_learning_path_list: bool = False
) -> list[str]:
    levels, _ = _scan_badge_levels(
        scope, allow_learning_path_list=allow_learning_path_list
    )
    return levels


def _count_badge_spans(
    scope: Tag, *, allow_learning_path_list: bool = False
) -> int:
    _, count = _scan_badge_levels(
        scope, allow_learning_path_list=allow_learning_path_list
    )
    return count


def _standalone_level_badge_fallback(
    soup: BeautifulSoup, title: Any = None
) -> str | None:
    if not _get_indexed_badge_candidates(soup):
        return None
    h1 = soup.find("h1")
    if isinstance(h1, Tag):
        hero: Tag | None = h1.parent if isinstance(h1.parent, Tag) else None
        for _ in range(4):
            if hero is None or hero.name in {"body", "html", "main"}:
                if hero is not None and hero.name == "main" and h1.parent is hero:
                    hero_lvls, hero_cnt = _scan_badge_levels(hero)
                    if len(hero_lvls) == 1 and hero_cnt == 1:
                        return hero_lvls[0]
                break
            hero_lvls, hero_cnt = _scan_badge_levels(hero)
            if len(hero_lvls) == 1 and hero_cnt == 1:
                return hero_lvls[0]
            if len(hero_lvls) > 1 or hero_cnt > 1:
                break
            hero = hero.parent if isinstance(hero.parent, Tag) else None
    root_scope = soup.body if isinstance(soup.body, Tag) else soup
    if isinstance(root_scope, Tag):
        all_lvls, span_cnt = _scan_badge_levels(root_scope)
        if len(all_lvls) == 1 and span_cnt == 1:
            return all_lvls[0]
        if len(all_lvls) > 1 or span_cnt > 1:
            return None
    main_scope = soup.find(["main", "article"]) or soup.find(
        id=_REGION_MAIN_RE
    )
    if isinstance(main_scope, Tag):
        path_lvls, path_cnt = _scan_badge_levels(
            main_scope, allow_learning_path_list=True
        )
        if len(path_lvls) == 1 and path_cnt == 1:
            cand_lvl = path_lvls[0]
            h1_txt = h1.get_text(" ", strip=True) if isinstance(h1, Tag) else ""
            title_blob = f"{title or ''} {h1_txt}".strip()
            conflict_re = _CONFLICTING_TITLE_LEVEL_CUES.get(cand_lvl)
            if conflict_re is not None and conflict_re.search(title_blob):
                return None
            if (
                cand_lvl == "Principiante"
                and not _INTRODUCTORY_TITLE_LEVEL_CUES.search(title_blob)
            ):
                return None
            return cand_lvl
    return None


def _jsonld_course_duration_fallback(soup: BeautifulSoup) -> str | None:
    for script in soup.find_all("script"):
        if not isinstance(script, Tag):
            continue
        s_type = str(script.get("type") or "")
        if "ld+json" not in s_type.casefold():
            continue
        raw = script.string or script.get_text()
        if not raw or "duration" not in raw:
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        stack: list[Any] = [payload]
        while stack:
            curr = stack.pop()
            if isinstance(curr, list):
                stack.extend(curr)
            elif isinstance(curr, dict):
                raw_t = curr.get("@type")
                types = (
                    [str(x).casefold() for x in raw_t]
                    if isinstance(raw_t, list)
                    else [str(raw_t or "").casefold()]
                )
                if any(t.endswith(("course", "courseinstance")) for t in types):
                    dur = curr.get("duration") or curr.get("timeRequired")
                    if isinstance(dur, str) and dur.strip():
                        norm, ok = parse_and_normalize_duration(dur)
                        if ok and norm:
                            return norm
                for val in curr.values():
                    if isinstance(val, (dict, list)):
                        stack.append(val)
    return None


def _iter_content_text(node: Tag) -> Iterator[str]:
    for child in node.children:
        if isinstance(child, Tag):
            if child.name not in _EXCLUDED_ACCESS_TAGS:
                yield from _iter_content_text(child)
        else:
            chunk = str(child).strip()
            if chunk:
                yield chunk


def _evaluate_labeled_access_and_price(
    pairs: list[tuple[str, str]],
) -> tuple[bool | None, AccessType | None]:
    is_free: bool | None = None
    access_type: AccessType | None = None
    for raw_label, raw_val in pairs:
        clean_key = raw_label.rstrip(":：").strip()
        val = (raw_val or "").strip()
        if not clean_key or not val:
            continue
        lowered = val.casefold()
        if _PRICE_LABEL.fullmatch(clean_key):
            has_free_word = bool(_FREE_VALUE_RE.search(val))
            has_cert_word = bool(
                re.search(
                    r"\b(?:certificad[oa]s?|certificate|diploma|credencial|opcional|optional)\b",
                    lowered,
                )
            )
            has_pos_price = bool(
                any(p > 0 for p in _offer_prices({"price": val}))
                or _POSITIVE_CURRENCY_RE.search(val)
                or re.search(
                    r"^(?:de\s+pago|paid|paid\s+only|requiere\s+suscripci[oó]n|subscription\s+required)$",
                    lowered,
                )
            )
            if has_free_word:
                is_free = True
                if has_pos_price and has_cert_word and access_type is None:
                    access_type = AccessType.free_audit_paid_certificate
            elif re.search(r"\b(?:oyente|audit)\b", lowered) and has_pos_price:
                is_free = True
                access_type = AccessType.free_audit_paid_certificate
            elif (
                has_pos_price
                and not has_cert_word
                and "valorado" not in lowered
                and "beca" not in lowered
                and is_free is not True
            ):
                is_free = False
        elif _CERTIFICATE_LABEL.fullmatch(clean_key):
            if re.search(
                r"^(?:no|none|sin\s+certificado|no\s+disponible|no\s+incluido|"
                r"not\s+(?:offered|included|provided|available)|no\s+certificate\s+offered)$",
                lowered,
            ):
                access_type = AccessType.free_no_certificate
            elif (
                any(p > 0 for p in _offer_prices({"price": val}))
                or _POSITIVE_CURRENCY_RE.search(val)
                or re.search(
                    r"\b(?:de\s+pago|previo\s+pago|for\s+a\s+fee|paid|opcional\s+de\s+pago|cost[eo])\b",
                    lowered,
                )
            ):
                access_type = AccessType.free_audit_paid_certificate
            elif re.search(
                r"\b(?:s[ií]|yes|included|incluido|offered|disponible|gratuit[oa]|free|"
                r"digital|badge|insignia|constancia|diploma|certificate\s+offered)\b",
                lowered,
            ):
                if access_type is None:
                    access_type = AccessType.free_with_certificate
            else:
                inferred = detect_access_type(val)
                if inferred is not None and access_type is None:
                    access_type = inferred
    return is_free, access_type


def detect_access_type(value: Any) -> AccessType | None:
    """Infer a credential type only when the supplied text contains explicit evidence."""
    if value is False:
        return AccessType.free_no_certificate
    raw_text = " ".join(_text_values(value)).casefold()
    if not raw_text:
        return None
    text = _THEMATIC_PAYMENT_NOISE_RE.sub(" ", raw_text)
    text = _PREREQ_CERT_NOISE_RE.sub(" ", text)

    credential = (
        r"(?:certificate|certificates|certificado|certificados|badge|insignia|"
        r"statement of participation|constancia de participaci[oó]n|"
        r"diploma\s+de\s+(?:este\s+)?curso|"
        r"including\s+assessment\s+and\s+certification|"
        r"(?:incluye|otorga|emite|entrega|obt[eé]n|earn|receive|awarded)\s+"
        r"(?:a\s+|tu\s+|un\s+|una\s+)?(?:certification|certificaci[oó]n)|"
        r"credential\s+(?:is\s+)?(?:awarded|provided|included|available))"
    )
    fee_terms = (
        r"(?:for\s+a\s+fee|requires?\s+payment|payment\s+required|chargeable|"
        r"optional\s+paid|paid\s+verified|de\s+pago|con\s+cost[eo]|previo\s+pago|"
        r"opcional\s+de\s+pago|verificable\s+de\s+pago|verificad[oa]\s+de\s+pago)"
    )
    if (
        re.search(
            rf"\b{credential}\b[^.!?\n]{{0,75}}\b(?:{fee_terms}|fee|payment|pago|cost[eo]|paid)\b",
            text,
        )
        or re.search(
            rf"\b(?:{fee_terms}|paid)\b[^.!?\n]{{0,55}}\b{credential}\b",
            text,
        )
        or re.search(
            rf"\b(?:free\s+(?:to\s+)?audit|audit\s+for\s+free|"
            rf"matricularse\s+gratis\s+como\s+oyente|inscribirse\s+como\s+oyente)\b"
            rf"[^.!?\n]{{0,90}}\b{credential}\b",
            text,
        )
    ):
        return AccessType.free_audit_paid_certificate
    if re.search(
        r"\b(?:no\s+certificate\s+offered|no\s+dispone\s+de\s+acreditaciones)\b"
        r"|\bsin\s+(?:opci[oó]n\s+(?:a|de)\s+|emisi[oó]n\s+de\s+|derecho\s+a\s+)?"
        r"(?:certificados?|acreditaci[oó]n|constancia|diploma|insignia)\b"
        r"|\bwithout\s+(?:a\s+|an\s+|any\s+|course\s+)?"
        r"(?:certificates?|certification|credential|badge)\b"
        r"|\bno\s+(?:course\s+|completion\s+)?(?:certificates?|badges?|credentials?)"
        r"(?:\s+(?:is|are|will\s+be))?\s+(?:offered|provided|included|awarded|available|issued)\b"
        r"|^\s*no\s+(?:certificates?|badges?)\s*$"
        r"|\b(?:does\s+not|doesn't|do\s+not|will\s+not|won't)\s+"
        r"(?:provide|offer|include|award|issue)\s+(?:a\s+|an\s+|any\s+)?"
        r"(?:certificates?|certification|credential|badge)\b"
        r"|\bno\s+(?:se\s+)?(?:incluye|proporciona|otorga|emite|ofrece|entrega|expide)\s+"
        r"(?:ning[uú]n\s+|un\s+|el\s+)?(?:certificados?|acreditaci[oó]n|constancia|diploma|insignia)\b"
        r"|\b(?:not\s+(?:included|provided|awarded|available|offered))\s*[:\-]?\s*"
        r"(?:certificates?|certificados?|badge|insignia)\b"
        r"|\b(?:certificate|certificates|certificado|certificados|badge|insignia)\b"
        r"[^.!?\n]{0,40}\b(?:not\s+(?:included|provided|awarded|available|offered)|unavailable|"
        r"no\s+(?:incluido|proporcionado|otorgado|disponible|ofrecido)|"
        r"no\s+se\s+(?:incluye|proporciona|otorga|emite|ofrece))\b",
        text,
    ):
        return AccessType.free_no_certificate
    if not re.search(rf"\b{credential}\b", text):
        return None
    return AccessType.free_with_certificate


def _normalize_badge_origin_host(host: str | None) -> str:
    return (host or "").strip().casefold().rstrip(".").removeprefix("www.")


def _infer_soup_origin_host(soup: BeautifulSoup) -> str:
    canon = soup.find("link", rel=lambda v: bool(v and "canonical" in str(v).casefold()))
    if isinstance(canon, Tag) and isinstance(canon.get("href"), str):
        h = _normalize_badge_origin_host(urlsplit(str(canon["href"])).hostname)
        if h:
            return h
    og_u = soup.find("meta", property="og:url")
    if isinstance(og_u, Tag) and isinstance(og_u.get("content"), str):
        h = _normalize_badge_origin_host(urlsplit(str(og_u["content"])).hostname)
        if h:
            return h
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw_j = script.string or script.get_text() or ""
        m_u = re.search(r'"url"\s*:\s*"(https?://[^"\\]+)"', raw_j)
        if m_u:
            h = _normalize_badge_origin_host(urlsplit(m_u.group(1)).hostname)
            if h:
                return h
    return ""


def _has_explicit_course_badge_evidence(
    soup: BeautifulSoup,
    page_url: str | None = None,
) -> bool:
    chunks = list(_iter_content_text(soup))
    main_region = soup.find(["main", "article"]) or soup
    button_chunks = [
        btn.get_text(" ", strip=True)
        for btn in main_region.find_all("button")
        if isinstance(btn, Tag)
        and not btn.find_parent(["nav", "header", "footer", "aside", "form"])
    ]
    content_text = " ".join([*chunks, *button_chunks]).strip()
    if content_text and _NEGATED_BADGE_RE.search(content_text):
        return False
    if content_text and _EXPLICIT_COURSE_BADGE_RE.search(content_text):
        return True
    page_host = (
        _normalize_badge_origin_host(urlsplit(page_url).hostname)
        if isinstance(page_url, str) and page_url
        else ""
    ) or _infer_soup_origin_host(soup)
    for anchor in soup.find_all("a", href=True):
        if not isinstance(anchor, Tag):
            continue
        if anchor.find_parent(list(_EXCLUDED_ACCESS_TAGS)):
            continue
        parsed_href = urlsplit(str(anchor.get("href") or ""))
        if parsed_href.hostname:
            href_host = _normalize_badge_origin_host(parsed_href.hostname)
            if not page_host or href_host != page_host:
                continue
        if _SPECIFIC_BADGE_PATH_RE.search(parsed_href.path):
            return True
    return False


def has_explicit_course_badge_evidence(
    html_or_soup: str | BeautifulSoup,
    page_url: str | None = None,
) -> bool:
    soup = (
        get_parsed_html(html_or_soup).soup
        if isinstance(html_or_soup, str)
        else html_or_soup
    )
    return _has_explicit_course_badge_evidence(soup, page_url=page_url)


def detect_access_type_from_html(html: str) -> AccessType | None:
    """Inspect labeled metadata and visible content text for explicit credential evidence."""
    doc = get_parsed_html(html)
    computed, cached = doc.detected_access
    if computed:
        return cached
    _, pair_access = _evaluate_labeled_access_and_price(
        [*doc.labeled_pairs, *doc.inline_pairs]
    )
    if pair_access is not None:
        if (
            pair_access is AccessType.free_no_certificate
            and _has_explicit_course_badge_evidence(doc.soup)
        ):
            doc.detected_access = (True, AccessType.free_with_certificate)
            return AccessType.free_with_certificate
        doc.detected_access = (True, pair_access)
        return pair_access
    chunks = list(_iter_content_text(doc.soup))
    content_text = " ".join(chunks) if chunks else doc.soup.get_text(" ", strip=True)
    result = detect_access_type(content_text)
    doc.detected_access = (True, result)
    return result


def _candidate_to_course_data(candidate: dict[str, Any], base_url: str) -> dict[str, Any]:
    name = _first_text_field(candidate, ("name", "headline", "title"))
    description = _first_text_field(candidate, ("description", "abstract", "summary"))

    raw_url = _first_present(candidate, ("url", "canonicalUrl", "href", "slug", "@id"))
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
    if _is_explicit_false(free_access):
        is_accessible_for_free = False
    elif _is_explicit_true(free_access):
        is_accessible_for_free = (
            not any(price > 0 for price in prices)
            or _has_only_paid_certificate_offers(candidate)
        )
    elif any(price > 0 for price in prices):
        is_accessible_for_free = False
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


_KNOWN_OPENGRAPH_PREFIXES: frozenset[str] = frozenset(
    {"og", "music", "video", "article", "book", "profile", "fb", "website"}
)


def _extract_doc_open_graph(doc: _ParsedHtml, base_url: str) -> dict[str, Any]:
    if doc._open_graph is not None:
        return doc._open_graph
    lower = doc.html_lower
    if "og:" not in lower and "opengraph" not in lower and "ogp.me/ns" not in lower:
        doc._open_graph = {}
        return doc._open_graph
    if "ogp.me/ns" in lower and "prefix=" in lower:
        try:
            extracted = extruct.extract(
                doc.html,
                base_url=base_url,
                syntaxes=["opengraph"],
                uniform=False,
                errors="ignore",
            )
            doc._open_graph = _open_graph_properties(
                extracted.get("opengraph", [])
            )
        except Exception:
            doc._open_graph = {}
        return doc._open_graph

    props: dict[str, Any] = {}
    for meta in doc.soup.find_all("meta"):
        if not isinstance(meta, Tag):
            continue
        raw_prop = meta.attrs.get("property")
        raw_content = meta.attrs.get("content")
        if not isinstance(raw_prop, str) or not isinstance(raw_content, str):
            continue
        if not raw_content:
            continue
        prop_norm = raw_prop.strip().casefold()
        prefix, sep, _ = prop_norm.partition(":")
        if sep and prefix in _KNOWN_OPENGRAPH_PREFIXES:
            props.setdefault(prop_norm, raw_content)
    doc._open_graph = props
    return props


def _strip_jsonld_wrappers(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if cleaned.startswith("<!--") and cleaned.endswith("-->"):
        cleaned = cleaned[4:-3].strip()
    if cleaned.startswith("//<![CDATA[") and cleaned.endswith("//]]>"):
        cleaned = cleaned[11:-5].strip()
    elif cleaned.startswith("/*<![CDATA[*/") and cleaned.endswith("/*]]>*/"):
        cleaned = cleaned[13:-7].strip()
    return cleaned


def _extract_doc_jsonld_items(doc: _ParsedHtml, base_url: str) -> list[Any]:
    if doc._json_ld_items is not None:
        return doc._json_ld_items
    if "ld+json" not in doc.html_lower:
        doc._json_ld_items = []
        return doc._json_ld_items

    items: list[Any] = []
    for script in doc.soup.find_all("script"):
        if not isinstance(script, Tag):
            continue
        script_type = (
            str(script.get("type", "")).split(";", 1)[0].strip().casefold()
        )
        if script_type != "application/ld+json":
            continue
        raw_js = (
            script.string
            if isinstance(script.string, str)
            else script.get_text()
        )
        cleaned_js = _strip_jsonld_wrappers(raw_js)
        if not cleaned_js:
            continue
        try:
            parsed_ld = json.loads(cleaned_js, strict=False)
        except json.JSONDecodeError:
            try:
                fallback_ld = extruct.extract(
                    str(script),
                    base_url=base_url,
                    syntaxes=["json-ld"],
                    uniform=False,
                    errors="ignore",
                )
            except Exception as exc:
                logger.debug(
                    "JSON-LD extraction failed for %s: %s", base_url, exc
                )
                continue
            items.extend(fallback_ld.get("json-ld", []))
        else:
            if isinstance(parsed_ld, list):
                items.extend(parsed_ld)
            else:
                items.append(parsed_ld)
    doc._json_ld_items = items
    return items


def extract_open_graph_metadata(html: str, base_url: str) -> dict[str, Any]:
    """Extract OpenGraph properties without treating them as Course evidence."""
    if extruct.extract is not _DEFAULT_EXTRUCT_EXTRACT:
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
    return dict(_extract_doc_open_graph(get_parsed_html(html), base_url))


def _enrich_with_open_graph(
    candidate: dict[str, Any],
    og_properties: dict[str, Any],
) -> dict[str, Any]:
    enriched = dict(candidate)
    for target, source in (
        ("name", "og:title"),
        ("description", "og:description"),
        ("image", "og:image"),
    ):
        if not enriched.get(target) and og_properties.get(source):
            enriched[target] = og_properties[source]
    return enriched


def extract_course_candidates(html: str, base_url: str) -> list[dict[str, Any]]:
    """Extract Schema.org Course records, preferring JSON-LD to Microdata."""
    doc = get_parsed_html(html)
    if extruct.extract is not _DEFAULT_EXTRUCT_EXTRACT:
        try:
            extracted_mock = extruct.extract(
                html,
                base_url=base_url,
                syntaxes=["microdata", "opengraph"],
                uniform=False,
                errors="ignore",
            )
        except Exception as exc:
            logger.debug("extruct failed for %s: %s", base_url, exc)
            return []
        og_mock = _open_graph_properties(extracted_mock.get("opengraph", []))
        result_mock: list[dict[str, Any]] = []
        for script in doc.soup.find_all("script"):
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
                enriched = _enrich_with_open_graph(candidate, og_mock)
                course_data = _candidate_to_course_data(enriched, base_url)
                result_mock.append(enrich_course_candidate_from_html(course_data, html, base_url))
        for candidate in _iter_course_objects(extracted_mock.get("microdata", [])):
            enriched = _enrich_with_open_graph(candidate, og_mock)
            course_data = _candidate_to_course_data(enriched, base_url)
            result_mock.append(enrich_course_candidate_from_html(course_data, html, base_url))
        return result_mock

    microdata_items: list[Any] = []
    if "itemscope" in doc.html_lower:
        try:
            extracted_md = extruct.extract(
                html,
                base_url=base_url,
                syntaxes=["microdata"],
                uniform=False,
                errors="ignore",
            )
        except Exception as exc:
            logger.debug("extruct failed for %s: %s", base_url, exc)
            return []
        microdata_items = extracted_md.get("microdata", [])

    og_properties: dict[str, Any] | None = None
    result: list[dict[str, Any]] = []
    for candidate in _iter_course_objects(_extract_doc_jsonld_items(doc, base_url)):
        if og_properties is None:
            og_properties = _extract_doc_open_graph(doc, base_url)
        enriched = _enrich_with_open_graph(candidate, og_properties)
        course_data = _candidate_to_course_data(enriched, base_url)
        result.append(enrich_course_candidate_from_html(course_data, html, base_url))

    for candidate in _iter_course_objects(microdata_items):
        if og_properties is None:
            og_properties = _extract_doc_open_graph(doc, base_url)
        enriched = _enrich_with_open_graph(candidate, og_properties)
        course_data = _candidate_to_course_data(enriched, base_url)
        result.append(enrich_course_candidate_from_html(course_data, html, base_url))
    return result


_SSR_COURSE_CONTEXT_KEYS = {
    "course",
    "courses",
    "coursedata",
    "coursedetail",
    "learningpath",
    "learningpaths",
    "learningresource",
    "learningresources",
    "program",
    "programs",
    "educationaloccupationalprogram",
    "training",
    "trainings",
}
MAX_SSR_JSON_BYTES = 2 * 1024 * 1024
MAX_SSR_JSON_SCRIPTS = 32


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


def _next_flight_json_roots(raw: str) -> Iterator[Any]:
    decoder = json.JSONDecoder()
    decoded_count = 0
    for match in re.finditer(r"self\.__next_f\.push\s*\(", raw):
        try:
            payload, _ = decoder.raw_decode(raw, match.end())
        except json.JSONDecodeError:
            continue
        pending: list[Any] = [payload]
        processed_count = 0
        while pending and decoded_count < 64 and processed_count < 256:
            processed_count += 1
            value = pending.pop()
            if isinstance(value, (dict, list)):
                yield value
                decoded_count += 1
                children = value.values() if isinstance(value, dict) else value
                for child in children:
                    if len(pending) >= 64:
                        break
                    pending.append(child)
                continue
            if not isinstance(value, str):
                continue
            possible_json = [value.strip()]
            possible_json.extend(
                line.partition(":")[2].strip()
                for line in value.splitlines()
                if ":" in line
            )
            for candidate in possible_json:
                if not candidate.startswith(("{", "[")):
                    continue
                try:
                    nested, _ = decoder.raw_decode(candidate)
                except json.JSONDecodeError:
                    continue
                pending.append(nested)


def extract_ssr_json_candidates(html: str, base_url: str) -> list[dict[str, Any]]:
    """Extract explicitly scoped course objects from common hydration JSON scripts."""
    doc = get_parsed_html(html)
    lower = doc.html_lower
    if not any(marker in lower for marker in _SSR_QUICK_MARKERS):
        return []
    candidates: list[dict[str, Any]] = []
    scripts = doc.soup.find_all("script", limit=MAX_SSR_JSON_SCRIPTS)
    for script in scripts:
        script_id = str(script.get("id", "")).casefold()
        script_type = str(script.get("type", "")).split(";", 1)[0].strip().casefold()
        if (
            script_id not in {"__next_data__", "__nuxt_data__", "drupal-settings-json"}
            and script_type != "application/json"
        ):
            continue
        raw = script.string or script.get_text()
        if not raw or len(raw) > MAX_SSR_JSON_BYTES:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for candidate in _ssr_course_objects(data):
            course_data = _candidate_to_course_data(candidate, base_url)
            candidates.append(enrich_course_candidate_from_html(course_data, html, base_url))

    for script in scripts:
        raw = script.string or script.get_text()
        if not raw or len(raw) > MAX_SSR_JSON_BYTES or "self.__next_f.push" not in raw:
            continue
        for root in _next_flight_json_roots(raw):
            for candidate in _ssr_course_objects(root):
                course_data = _candidate_to_course_data(candidate, base_url)
                candidates.append(enrich_course_candidate_from_html(course_data, html, base_url))

    for script in scripts:
        raw = script.string or script.get_text()
        if not raw or len(raw) > MAX_SSR_JSON_BYTES:
            continue
        folded = raw.casefold()
        marker_positions = [
            position
            for marker in ("drupalsettings", "drupal.settings")
            if (position := folded.find(marker)) >= 0
        ]
        for marker_position in marker_positions:
            equals_position = raw.find("=", marker_position)
            if equals_position < 0:
                continue
            decoder = json.JSONDecoder()
            start = equals_position + 1
            while start < len(raw) and raw[start].isspace():
                start += 1
            try:
                data, _ = decoder.raw_decode(raw, start)
            except json.JSONDecodeError:
                continue
            for candidate in _ssr_course_objects(data):
                course_data = _candidate_to_course_data(candidate, base_url)
                candidates.append(enrich_course_candidate_from_html(course_data, html, base_url))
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
    doc = get_parsed_html(html)
    soup = doc.soup
    roots: list[Any] = []
    if "ld+json" in doc.html_lower:
        for script in soup.find_all("script", type="application/ld+json"):
            raw = script.string or script.get_text()
            if not raw:
                continue
            try:
                roots.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
    if extruct.extract is not _DEFAULT_EXTRUCT_EXTRACT or "itemscope" in doc.html_lower:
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
                    candidate = enrich_course_candidate_from_html(
                        _candidate_to_course_data(item, base_url),
                        html,
                        base_url,
                    )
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


def extract_json_catalog_urls(
    responses: list[tuple[str, str]],
    base_url: str,
    max_urls: int = 200,
) -> list[str]:
    """Collect bounded same-origin detail links exposed by JSON catalog responses."""
    if max_urls < 1:
        raise ValueError("max_urls must be positive")
    origin = urlsplit(base_url)
    url_keys = {
        "url",
        "href",
        "link",
        "courseurl",
        "detailurl",
        "canonicalurl",
    }
    results: list[str] = []
    seen: set[str] = set()
    for _, payload in responses:
        if len(results) >= max_urls:
            break
        try:
            root = json.loads(payload)
        except json.JSONDecodeError:
            continue
        pending: list[Any] = [root]
        visited = 0
        while pending and visited < 20_000 and len(results) < max_urls:
            value = pending.pop()
            visited += 1
            if isinstance(value, dict):
                for key, child in value.items():
                    normalized_key = re.sub(r"[_-]", "", str(key).casefold())
                    if normalized_key in url_keys and isinstance(child, str):
                        candidate = urlsplit(urljoin(base_url, child.strip()))
                        if (
                            candidate.scheme.casefold() == origin.scheme.casefold()
                            and candidate.netloc.casefold() == origin.netloc.casefold()
                            and candidate.path not in {"", "/"}
                        ):
                            query_items = parse_qsl(
                                candidate.query,
                                keep_blank_values=True,
                            )
                            safe_query = [
                                (name, value)
                                for name, value in query_items
                                if name.casefold() not in _SENSITIVE_CATALOG_QUERY_KEYS
                            ]
                            candidate_url = candidate._replace(
                                query=urlencode(safe_query),
                                fragment="",
                            ).geturl()
                            if candidate_url not in seen:
                                seen.add(candidate_url)
                                results.append(candidate_url)
                                if len(results) >= max_urls:
                                    break
                    elif isinstance(child, (dict, list)):
                        pending.append(child)
            elif isinstance(value, list):
                pending.extend(value[:20_000 - visited])
    return results
