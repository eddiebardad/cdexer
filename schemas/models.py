"""
schemas/models.py
==============================================================================
Modelo estático Pydantic v2 para Cursodex.

Cumple estrictamente los contratos de normalización semántica, detección de cambios
(content_hash SHA-256), canonización de URLs (anti-redirección de portada),
filtro contra falsos gratis, normalización ISO 8601 de duraciones y mapeo
declarativo de 17 categorías CINE-F 2013 y marcos europeos JRC.
==============================================================================
"""

from __future__ import annotations

import functools
import hashlib
import html
import json
import re
import unicodedata
import urllib.parse
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


# ==============================================================================
# Enum de Tipos de Acceso / Certificación
# ==============================================================================
class AccessType(StrEnum):
    free_with_certificate = "free_with_certificate"
    free_audit_paid_certificate = "free_audit_paid_certificate"
    free_no_certificate = "free_no_certificate"

    @classmethod
    def _missing_(cls, value: object) -> AccessType | None:
        if not isinstance(value, str):
            return None
        labels = {
            "gratis con certificado": cls.free_with_certificate,
            "certificado gratuito": cls.free_with_certificate,
            "gratis con certificado de pago": cls.free_audit_paid_certificate,
            "acceso gratuito (certificado de pago)": cls.free_audit_paid_certificate,
            "gratis sin certificado": cls.free_no_certificate,
            "curso gratuito (sin certificado)": cls.free_no_certificate,
        }
        return labels.get(value.strip().casefold())

    @property
    def credential_label_es(self) -> str:
        """Etiqueta normalizada en español para schema:educationalCredentialAwarded."""
        mapping = {
            AccessType.free_with_certificate: "Gratis con certificado",
            AccessType.free_audit_paid_certificate: "Gratis con certificado de pago",
            AccessType.free_no_certificate: "Gratis sin certificado",
        }
        return mapping[self]


# ==============================================================================
# Carga y caché del vocabulario controlado (vocab_map.yml)
# ==============================================================================
@functools.lru_cache(maxsize=1)
def get_vocab_map() -> dict[str, Any]:
    """Carga mappings/vocab_map.yml relativo a la raíz del paquete instalable."""
    vocab_path = Path(__file__).resolve().parent.parent / "mappings" / "vocab_map.yml"
    if not vocab_path.exists():
        raise FileNotFoundError(f"Archivo de vocabulario no encontrado en {vocab_path}")
    loader_cls: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    with open(vocab_path, encoding="utf-8") as f:
        data = yaml.load(f, Loader=loader_cls)
    return data or {}


# ==============================================================================
# Helpers de normalización de texto y matching con límites de palabra
# ==============================================================================
_QUOTED_HTML_TAG_RE = re.compile(r"""<(?:[a-zA-Z!?/](?:"[^"]*"|'[^']*'|[^>"'])*)>""")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_DOTTED_ACRONYM_RE = re.compile(r"(?<![a-z0-9])(?:[a-z]\.\s*)+[a-z]\.?(?![a-z0-9])")
_DOT_SPACE_RE = re.compile(r"[.\s]")
_NON_MATCH_CHARS_RE = re.compile(r"[^a-z0-9+#&]+")


def clean_text_field(text: str | None) -> str | None:
    """
    Limpia entidades HTML, retira etiquetas HTML y colapsa espacios en blanco.
    Devuelve None si el resultado está vacío.
    """
    if not text:
        return None
    raw = str(text)
    if not raw.strip():
        return None
    if "<" in raw:
        raw = _QUOTED_HTML_TAG_RE.sub(" ", raw)
    unescaped = html.unescape(raw) if "&" in raw else raw
    t = unescaped if unescaped.isascii() else unicodedata.normalize("NFC", unescaped)
    if "<" in t:
        t = _QUOTED_HTML_TAG_RE.sub(" ", t)
        if "<" in t:
            t = _HTML_TAG_RE.sub(" ", t)
    t = _WHITESPACE_RE.sub(" ", t).strip()
    return t if t else None


def clean_and_dedup_list(items: list[str] | None) -> list[str] | None:
    """
    Limpia cada elemento de una lista de texto, retira duplicados respetando
    el orden (comparación case-insensitive) y omite vacíos.
    """
    if not items:
        return None
    seen_lower: set[str] = set()
    deduped: list[str] = []
    for raw in items:
        cleaned = clean_text_field(raw)
        if not cleaned:
            continue
        lower_key = cleaned.lower()
        if lower_key not in seen_lower:
            seen_lower.add(lower_key)
            deduped.append(cleaned)
    return deduped if deduped else None


@functools.lru_cache(maxsize=8192)
def normalize_text_for_matching(text: str) -> str:
    """Normalize accents, dotted initials, and punctuation for lexical matching."""
    lowered = text.lower()
    if lowered.isascii():
        normalized = lowered
    else:
        nfkd = unicodedata.normalize("NFKD", lowered)
        normalized = "".join(c for c in nfkd if not unicodedata.combining(c))
    if "." in normalized:
        normalized = _DOTTED_ACRONYM_RE.sub(
            lambda match: _DOT_SPACE_RE.sub("", match.group()),
            normalized,
        )
    return _NON_MATCH_CHARS_RE.sub(" ", normalized).strip()


def match_synonym_boundary(synonym: str, text: str) -> bool:
    """
    Comprueba si synonym coincide con text usando límites estrictos de palabra
    (caracteres no alfanuméricos). Evita colisiones de palabras cortas
    (ej. 'ia', 'ai', 'it', 'ti', 'r', 'c') dentro de palabras como
    'historia', 'literatura' o 'arquitectura'.
    """
    return bool(_compiled_synonym_pattern(synonym).search(normalize_text_for_matching(text)))


@functools.lru_cache(maxsize=4096)
def _compiled_normalized_pattern(normalized: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])")


@functools.lru_cache(maxsize=4096)
def _compiled_synonym_pattern(synonym: str) -> re.Pattern[str]:
    return _compiled_normalized_pattern(normalize_text_for_matching(synonym))


class _LazySynonymPattern:
    __slots__ = ("_compiled", "_normalized")

    def __init__(self, normalized: str) -> None:
        self._normalized = normalized
        self._compiled: re.Pattern[str] | None = None

    @property
    def pattern(self) -> str:
        return rf"(?<![a-z0-9]){re.escape(self._normalized)}(?![a-z0-9])"

    def search(self, string: str) -> re.Match[str] | None:
        compiled = self._compiled
        if compiled is None:
            compiled = _compiled_normalized_pattern(self._normalized)
            self._compiled = compiled
        return compiled.search(string)


_SynonymPattern = re.Pattern[str] | _LazySynonymPattern


def _category_match_index(
    vocab: dict[str, Any],
) -> tuple[tuple[str, str, int, _SynonymPattern], ...]:
    global _CATEGORY_INDEX_SOURCE, _CATEGORY_INDEX
    if _CATEGORY_INDEX_SOURCE is vocab:
        return _CATEGORY_INDEX

    entries: list[tuple[str, str, int, _SynonymPattern]] = []
    for category in vocab.get("categories", []):
        canonical = category.get("canonical")
        if not isinstance(canonical, str) or not canonical:
            continue
        synonyms = category.get("synonyms", [])
        lead_in_terms = category.get("lead_in_terms", {})
        if isinstance(lead_in_terms, dict):
            synonyms = [
                *synonyms,
                *(
                    term
                    for terms in lead_in_terms.values()
                    if isinstance(terms, list)
                    for term in terms
                ),
            ]
        for synonym in synonyms:
            if not isinstance(synonym, str):
                continue
            normalized = normalize_text_for_matching(synonym)
            if normalized:
                entries.append(
                    (canonical, normalized, len(normalized), _LazySynonymPattern(normalized))
                )
    _CATEGORY_INDEX_SOURCE = vocab
    _CATEGORY_INDEX = tuple(entries)
    return _CATEGORY_INDEX


def _category_token_index(
    vocab: dict[str, Any],
) -> dict[str, tuple[tuple[str, str, int, _SynonymPattern, tuple[str, ...], int], ...]]:
    global _CATEGORY_TOKEN_SOURCE, _CATEGORY_TOKEN_INDEX
    if _CATEGORY_TOKEN_SOURCE is vocab:
        return _CATEGORY_TOKEN_INDEX

    token_entries: dict[
        str, list[tuple[str, str, int, _SynonymPattern, tuple[str, ...], int]]
    ] = {}
    for order, (canonical, normalized, specificity, pattern) in enumerate(
        _category_match_index(vocab)
    ):
        tokens = tuple(normalized.split())
        if tokens:
            token_entries.setdefault(tokens[0], []).append(
                (canonical, normalized, specificity, pattern, tokens, order)
            )
    _CATEGORY_TOKEN_SOURCE = vocab
    _CATEGORY_TOKEN_INDEX = {
        first: tuple(entries) for first, entries in token_entries.items()
    }
    return _CATEGORY_TOKEN_INDEX


_CATEGORY_INDEX_SOURCE: dict[str, Any] | None = None
_CATEGORY_INDEX: tuple[tuple[str, str, int, _SynonymPattern], ...] = ()
_CATEGORY_TOKEN_SOURCE: dict[str, Any] | None = None
_CATEGORY_TOKEN_INDEX: dict[
    str, tuple[tuple[str, str, int, _SynonymPattern, tuple[str, ...], int], ...]
] = {}


def _has_boundary_match(pattern: _SynonymPattern, normalized_text: str) -> bool:
    return bool(pattern.search(normalized_text))


def _matching_category_entries(
    normalized_text: str,
    token_index: dict[
        str, tuple[tuple[str, str, int, _SynonymPattern, tuple[str, ...], int], ...]
    ],
) -> list[tuple[str, str, int, _SynonymPattern, tuple[str, ...], int]]:
    text_tokens = tuple(normalized_text.split())
    matches: list[tuple[str, str, int, _SynonymPattern, tuple[str, ...], int]] = []
    seen_orders: set[int] = set()
    for start, first_token in enumerate(text_tokens):
        candidates = token_index.get(first_token)
        if not candidates:
            continue
        for entry in candidates:
            _, _, _, pattern, tokens, order = entry
            if order in seen_orders:
                continue
            end = start + len(tokens)
            if text_tokens[start:end] == tokens and _has_boundary_match(
                pattern,
                normalized_text,
            ):
                matches.append(entry)
                seen_orders.add(order)
    return matches


def resolve_category(
    category_hint: str | None = None,
    keywords: list[str] | None = None,
    title: str | None = None,
) -> str:
    """
    Prioriza el título sobre las etiquetas estructuradas; el sinónimo más
    específico y el orden del vocabulario resuelven coincidencias dentro de
    cada fuente.
    Si ninguna regla coincide, devuelve 'Pendiente_Categoria'.
    """
    vocab = get_vocab_map()
    categories_list = vocab.get("categories", [])
    token_index = _category_token_index(vocab)
    non_classifying_hints = {
        normalize_text_for_matching(value)
        for value in vocab.get("non_classifying_sectors", [])
        if isinstance(value, str)
    }

    normalized_hint = (
        normalize_text_for_matching(category_hint)
        if category_hint
        else ""
    )
    if category_hint:
        for cat_entry in categories_list:
            canonical = cat_entry.get("canonical")
            if canonical and normalized_hint == normalize_text_for_matching(canonical):
                return canonical

    title_source: tuple[str, str] | None = (
        (title.strip(), normalize_text_for_matching(title.strip()))
        if title and title.strip()
        else None
    )
    keyword_sources = [
        (kw.strip(), normalize_text_for_matching(kw.strip()))
        for kw in keywords or []
        if kw and kw.strip()
    ]
    normalized_title_and_keywords = list(keyword_sources)
    if title_source is not None:
        normalized_title_and_keywords.insert(0, title_source)
    technical_patterns = tuple(_compiled_synonym_pattern(signal) for signal in _TECHNICAL_CONTEXT_SIGNALS)
    has_technical_context = any(
        _has_boundary_match(pattern, normalized_source)
        for pattern in technical_patterns
        for _, normalized_source in normalized_title_and_keywords
    )

    def best_match(sources: list[tuple[str, str]]) -> str | None:
        best: tuple[int, str] | None = None
        physical_contexts = {
            normalized_source: any(
                _has_boundary_match(
                    _compiled_synonym_pattern(context),
                    normalized_source,
                )
                for context in _PHYSICAL_ADJECTIVE_CONTEXTS
            )
            for _, normalized_source in sources
        }
        literature_review_contexts = {
            normalized_source: any(
                _has_boundary_match(
                    _compiled_synonym_pattern(context),
                    normalized_source,
                )
                for context in (
                    "revision sistematica",
                    "revisiones sistematicas",
                    "revision de literatura",
                    "revision de la literatura",
                    "revision bibliografica",
                    "literature review",
                    "systematic review",
                    "metodologia prisma",
                )
            )
            for _, normalized_source in sources
        }
        negated_programming_contexts = {
            normalized_source: any(
                _has_boundary_match(
                    _compiled_synonym_pattern(context),
                    normalized_source,
                )
                for context in (
                    "without programming",
                    "without coding",
                    "no programming",
                    "sin programar",
                    "sin programacion",
                    "sin saber programar",
                )
            )
            for _, normalized_source in sources
        }
        career_networking_contexts = {
            normalized_source: any(
                _has_boundary_match(
                    _compiled_synonym_pattern(context),
                    normalized_source,
                )
                for context in (
                    "entrevista",
                    "entrevistas",
                    "interview",
                    "interviews",
                    "ingles para",
                    "english for",
                    "empleabilidad",
                )
            )
            for _, normalized_source in sources
        }
        language_business_contexts = {
            normalized_source: any(
                _has_boundary_match(
                    _compiled_synonym_pattern(context),
                    normalized_source,
                )
                for context in (
                    "use of verbs",
                    "uso de verbos",
                    "ingles para",
                    "english for",
                    "business english",
                    "ingles de negocios",
                )
            )
            for _, normalized_source in sources
        }
        for _source, normalized_source in sources:
            if normalized_source in non_classifying_hints:
                continue
            matching_entries = _matching_category_entries(
                normalized_source,
                token_index,
            )
            matching_entries.sort(key=lambda entry: entry[5])
            for (
                canonical,
                normalized_synonym,
                specificity,
                _,
                _,
                _,
            ) in matching_entries:
                if (
                    has_technical_context
                    and canonical == "Ingeniería, Industria y Construcción"
                    and normalized_synonym in _AMBIGUOUS_ENGINEERING_SYNONYMS
                ):
                    continue
                if (
                    normalized_synonym in {"fisica", "physics"}
                    and physical_contexts.get(normalized_source, False)
                ):
                    continue
                if (
                    normalized_synonym in {"literatura", "literature"}
                    and literature_review_contexts.get(
                        normalized_source, False
                    )
                ):
                    continue
                if (
                    normalized_synonym
                    in {"programacion", "programming", "coding", "programar"}
                    and negated_programming_contexts.get(
                        normalized_source, False
                    )
                ):
                    continue
                if (
                    canonical == "Redes, Cloud y Ciberseguridad"
                    and normalized_synonym == "networking"
                    and career_networking_contexts.get(
                        normalized_source, False
                    )
                ):
                    continue
                if (
                    canonical == "Administración de Empresas y Derecho"
                    and normalized_synonym in {"business", "negocios", "empresas"}
                    and language_business_contexts.get(
                        normalized_source, False
                    )
                ):
                    continue
                if best is None or specificity > best[0]:
                    best = (specificity, canonical)
        return best[1] if best else None

    title_sources = [title_source] if title_source is not None else []
    title_match = best_match(title_sources) if title_sources else None
    if title_match:
        return title_match

    keyword_match = best_match(keyword_sources)
    if keyword_match:
        return keyword_match

    if (
        category_hint
        and category_hint.strip()
        and normalized_hint not in non_classifying_hints
    ):
        return best_match([(category_hint.strip(), normalized_hint)]) or "Pendiente_Categoria"
    return "Pendiente_Categoria"


_PROGRAMMING_DISAMBIGUATORS = (
    "python",
    "javascript",
    "typescript",
    "sql",
    "c#",
    "c++",
    "java",
    "html",
    "react",
)
_TECHNICAL_CONTEXT_SIGNALS = (
    "azure",
    "aws",
    "gcp",
    "cloud",
    "nube",
    "github",
    "devops",
    "power apps",
    "power automate",
    "power bi",
    "power platform",
    "cosmos db",
    "sql",
    "nosql",
    "api",
    "sitios web",
    "web applications",
    "aplicaciones web",
    "ux",
    "wireframes",
    "experiencia de usuario",
    "data wrangler",
    "microservices",
    "microservicios",
    "reactive",
    "domain driven",
    "cqrs",
    "event sourcing",
    "scalable",
    "distributed",
    "assembler",
    "ensamblador",
    "machine instructions",
    "mainframe",
    "ibm z",
    "z architecture",
    "z os",
    "z tpf",
    "cics",
    "cobol",
    "watsonx",
    "agentic",
    "artificial intelligence",
    "inteligencia artificial",
    "machine learning",
    "chatbot",
    "chatbots",
    "marketing",
    "email marketing",
    "dotnet",
    "aspnet",
    "open source",
    "hadoop",
    "spark",
    "zookeeper",
    "integracion continua",
    "continuous integration",
)
_AMBIGUOUS_ENGINEERING_SYNONYMS = {
    "arquitectura",
    "architecture",
    "infraestructura",
    "infrastructure",
    "automatizacion",
    "automation",
    "construccion",
    "construction",
    "building",
    "mineria",
    "mining",
    "ingenieria",
    "engineering",
}
_PHYSICAL_ADJECTIVE_CONTEXTS = (
    "actividad fisica",
    "condicion fisica",
    "integridad fisica",
    "educacion fisica",
    "salud fisica",
    "carga fisica",
)
MAX_COURSE_TITLE_LENGTH = 500


def _has_physical_adjective_context(text: str) -> bool:
    normalized_text = normalize_text_for_matching(text)
    return any(
        match_synonym_boundary(context, normalized_text)
        for context in _PHYSICAL_ADJECTIVE_CONTEXTS
    )


_GENERIC_INFERENCE_TERMS = {
    "administracion",
    "business",
    "cloud",
    "computacion",
    "environmental",
    "fisica",
    "gestion",
    "health",
    "historia",
    "history",
    "informatica",
    "management",
    "medio ambiente",
    "physics",
    "salud",
    "technology",
    "tecnologia",
    "vocabulario",
    "vocabulary",
}


def infer_category_from_context(
    title: str,
    keywords: list[str] | None,
    canonical_url: str,
    description: str | None,
) -> str:
    """Conservatively infer an otherwise unknown category from local course context."""
    vocab = get_vocab_map()
    token_index = _category_token_index(vocab)
    programming_category = "Programación y Desarrollo de Software"
    sources: list[tuple[int, str]] = [(3, title)]
    sources.extend((3, keyword) for keyword in (keywords or []))
    path = urllib.parse.urlsplit(canonical_url).path
    slug_text = re.sub(r"[/_-]+", " ", path)
    if slug_text:
        sources.append((2, slug_text))
    if description:
        sources.append((1, description[:300]))
    normalized_sources = [
        (weight, text, normalize_text_for_matching(text))
        for weight, text in sources
    ]
    non_classifying_hints = {
        normalize_text_for_matching(value)
        for value in vocab.get("non_classifying_sectors", [])
        if isinstance(value, str)
    }
    normalized_sources = [
        (weight, text, normalized_text)
        for weight, text, normalized_text in normalized_sources
        if normalized_text not in non_classifying_hints
    ]

    disambiguator_patterns = tuple(
        _compiled_synonym_pattern(signal) for signal in _PROGRAMMING_DISAMBIGUATORS
    )
    for pattern in disambiguator_patterns:
        if any(
            _has_boundary_match(pattern, normalized_text)
            for _, _, normalized_text in normalized_sources
        ):
            return programming_category

    scores: dict[str, int] = {}
    for weight, _, normalized_text in normalized_sources:
        for (
            canonical,
            normalized_synonym,
            specificity,
            _,
            _,
            _,
        ) in _matching_category_entries(normalized_text, token_index):
            if (
                normalized_synonym in _GENERIC_INFERENCE_TERMS
                or specificity < 6
            ):
                continue
            scores[canonical] = scores.get(canonical, 0) + weight * specificity

    if not scores:
        return "Pendiente_Categoria"

    highest_score = max(scores.values())
    winners = [
        canonical for canonical, score in scores.items() if score == highest_score
    ]
    if len(winners) != 1:
        return "Pendiente_Categoria"

    return winners[0]


def resolve_educational_level(level_raw: str | None) -> str | None:
    """Mapea el nivel educativo a Principiante, Intermedio o Avanzado."""
    if not level_raw or not str(level_raw).strip():
        return None

    norm_raw = normalize_text_for_matching(str(level_raw).strip())
    vocab = get_vocab_map()
    levels_map = vocab.get("educational_levels", {})

    for canonical, syns in levels_map.items():
        for syn in syns:
            if match_synonym_boundary(syn, norm_raw):
                return canonical
    return None


_ISO_639_3_TO_1 = {
    "cat": "ca",
    "zho": "zh",
    "ara": "ar",
    "jpn": "ja",
    "kor": "ko",
    "rus": "ru",
    "nld": "nl",
    "ell": "el",
    "heb": "he",
    "hin": "hi",
    "swe": "sv",
    "nor": "no",
    "pol": "pl",
    "dan": "da",
    "fin": "fi",
    "tur": "tr",
    "ukr": "uk",
}


def resolve_language(lang_raw: str | None) -> str | None:
    """Normaliza a la subetiqueta primaria BCP 47, prefiriendo ISO 639-1."""
    if not lang_raw or not str(lang_raw).strip():
        return None

    raw = str(lang_raw).strip().replace("_", "-").casefold()
    primary = raw.split("-", maxsplit=1)[0]
    vocab = get_vocab_map()
    languages_map = vocab.get("languages", {})

    for iso_code, syns in languages_map.items():
        normalized_synonyms = [str(synonym).casefold() for synonym in syns]
        if raw == iso_code or raw in normalized_synonyms:
            return iso_code

    for iso_code, syns in languages_map.items():
        for syn in syns:
            if match_synonym_boundary(str(syn), primary):
                return iso_code

    if primary in _ISO_639_3_TO_1:
        return _ISO_639_3_TO_1[primary]
    if re.fullmatch(r"[a-z]{2}", primary):
        return primary
    return primary if re.fullmatch(r"[a-z]{3}", primary) else None


# ==============================================================================
# Helper de canonización de URL (anti-redirección de portada y deduplicación)
# ==============================================================================
TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "source",
    "_hsenc",
    "_hsmi",
    "mkt_tok",
    "wt.mc_id",
}


def canonicalize_url(raw_url: str) -> str:
    """
    Normaliza una URL externa garantizando:
    1. Esquema forzado a 'https'.
    2. Dominio en minúsculas y sin puertos redundantes.
    3. Ruta preservando mayúsculas/minúsculas, sin barra final.
    4. Eliminación de fragmentos (#...).
    5. Filtrado estricto de parámetros de rastreo (utm_*, fbclid, etc.).
    6. Preservación y ordenación alfabética de query params legítimos (?id=1&lang=es).
    7. Lanzamiento de ValueError si la URL carece de ruta de recurso (redirección a portada).
    """
    if not raw_url or not raw_url.strip():
        raise ValueError("La URL no puede estar vacía.")

    parsed = urllib.parse.urlsplit(raw_url.strip())
    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"URL inválida sin dominio: '{raw_url}'")

    port = parsed.port
    if port and port not in (80, 443):
        netloc = f"{hostname}:{port}"
    else:
        netloc = hostname

    path = parsed.path
    if not path or path.strip("/") == "":
        raise ValueError(
            f"La URL canónica carece de ruta de recurso (redirección a portada detectada): '{raw_url}'"
        )

    collapsed_path = re.sub(r"/+", "/", path)
    clean_path = "/" + collapsed_path.strip("/")

    qsl = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    clean_qsl: list[tuple[str, str]] = []
    for k, v in qsl:
        k_lower = k.lower()
        if k_lower.startswith("utm_") or k_lower in TRACKING_QUERY_PARAMS:
            continue
        clean_qsl.append((k, v))

    clean_qsl.sort(key=lambda item: item[0])
    clean_query = urllib.parse.urlencode(clean_qsl)

    return urllib.parse.urlunsplit(("https", netloc, clean_path, clean_query, ""))


# ==============================================================================
# Helper de normalización de duración (ISO 8601)
# ==============================================================================
ISO_DURATION_REGEX = re.compile(
    r"^P(?:(?P<years>\d+)Y)?(?:(?P<months>\d+)M)?(?:(?P<weeks>\d+)W)?(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)


def format_iso_duration_minutes(total_minutes: int) -> str:
    """Convierte minutos totales a string ISO 8601 (ej. 90 -> 'PT1H30M')."""
    hours = total_minutes // 60
    minutes = total_minutes % 60
    if hours > 0 and minutes > 0:
        return f"PT{hours}H{minutes}M"
    elif hours > 0:
        return f"PT{hours}H"
    elif minutes > 0:
        return f"PT{minutes}M"
    return "PT0M"


def parse_and_normalize_duration(val: Any) -> tuple[str | None, bool]:
    """
    Interpreta duraciones en ISO 8601, enteros/flotantes en minutos o texto
    en español, inglés, portugués y francés. En rangos explícitos conserva
    el límite superior porque ISO 8601 representa una duración única.
    Devuelve (duracion_iso, es_valido).
    """
    if val is None:
        return None, True

    if isinstance(val, (int, float)):
        if val < 0:
            return None, False
        return format_iso_duration_minutes(int(val)), True

    val_str = str(val).strip()
    if not val_str:
        return None, True

    if ISO_DURATION_REGEX.match(val_str):
        return val_str, True

    clean = val_str.casefold().replace(",", ".")
    if re.match(r"^\s*-\s*(?:\d|p)", clean):
        return None, False
    clean = re.sub(
        r"^\s*(?:(?:about|approximately|approx\.?|around|roughly|"
        r"aproximadamente|aprox\.?|cerca de|environ|environ|environ|"
        r"cerca de|por volta de)\s*)",
        "",
        clean,
    )
    clean = re.sub(r"^\s*self[- ]paced\s*", "", clean)
    clean = clean.strip(" \t\r\n:()[]")

    weekly_markers = (
        r"\bpor\s+semana\b",
        r"\ba\s+la\s+semana\b",
        r"\bsemanal(?:es)?\b",
        r"\bper\s+week\b",
        r"/week\b",
        r"\bweekly\b",
    )
    if any(re.search(marker, clean) for marker in weekly_markers):
        if not re.search(
            r"\b\d+(?:\.\d+)?\s*(?:weeks?|semanas?|semaines?|sem)\b",
            clean,
        ):
            return None, False

    unit_pattern = (
        r"(?:hours?|hrs?|horas?|heures?|hs|h|minutes?|mins?|minutos?|"
        r"min|dias?|days?|jours?|d[ií]as?|weeks?|semanas?|semaines?|sem|w|d|m)"
    )
    range_match = re.search(
        rf"(?<!\d)(?P<first>\d+(?:\.\d+)?)\s*(?P<first_unit>{unit_pattern})?"
        rf"\s*(?:to|through|and|y|e|et|a|hasta|à|[-–—])\s*"
        rf"(?P<last>\d+(?:\.\d+)?)\s*(?P<last_unit>{unit_pattern})\b",
        clean,
    )

    def as_minutes(amount: str, unit: str) -> int | None:
        value = float(amount)
        normalized_unit = unit.casefold()
        if re.fullmatch(r"(?:weeks?|semanas?|semaines?|sem|w)", normalized_unit):
            return int(round(value * 7 * 24 * 60))
        if re.fullmatch(r"(?:days?|dias?|d[ií]as?|jours?|d)", normalized_unit):
            return int(round(value * 24 * 60))
        if re.fullmatch(r"(?:hours?|hrs?|horas?|heures?|hs|h)", normalized_unit):
            return int(round(value * 60))
        if re.fullmatch(r"(?:minutes?|mins?|minutos?|min|m)", normalized_unit):
            return int(round(value))
        return None

    if range_match:
        separator = range_match.group(0)
        first_unit = range_match.group("first_unit")
        last_unit = range_match.group("last_unit")
        is_mixed_duration = (
            first_unit is not None
            and last_unit is not None
            and re.search(r"\b(?:and|y|e|et)\b", separator)
            and as_minutes("1", first_unit) != as_minutes("1", last_unit)
        )
        upper_unit = last_unit or first_unit
        if upper_unit and not is_mixed_duration:
            upper_minutes = as_minutes(range_match.group("last"), upper_unit)
            if upper_minutes is not None:
                return format_iso_duration_minutes(upper_minutes), True

    m_weeks = re.search(r"(\d+(?:\.\d+)?)\s*(?:weeks?|semanas?|semaines?|sem|w)\b", clean)
    m_days = re.search(r"(\d+(?:\.\d+)?)\s*(?:d[ií]as?|dias?|days?|jours?|d)\b", clean)
    m_hours = re.search(r"(\d+(?:\.\d+)?)\s*(?:horas?|hours?|hrs?|heures?|hs|h)\b", clean)
    m_mins = re.search(r"(\d+(?:\.\d+)?)\s*(?:minutos?|minutes?|mins?|min|m)\b", clean)

    if m_days and not (m_hours or m_mins or m_weeks):
        day_minutes = as_minutes(m_days.group(1), m_days.group(0)[len(m_days.group(1)):].strip())
        if day_minutes is not None:
            return f"P{day_minutes // (24 * 60)}D", True

    if m_weeks and not (m_days or m_hours or m_mins):
        week_minutes = as_minutes(m_weeks.group(1), m_weeks.group(0)[len(m_weeks.group(1)):].strip())
        if week_minutes is not None:
            return f"P{week_minutes // (7 * 24 * 60)}W", True

    if m_hours and m_mins:
        total = (as_minutes(m_hours.group(1), m_hours.group(0)[len(m_hours.group(1)):].strip()) or 0) + (
            as_minutes(m_mins.group(1), m_mins.group(0)[len(m_mins.group(1)):].strip()) or 0
        )
        return format_iso_duration_minutes(total), True
    elif m_hours:
        hour_total = as_minutes(m_hours.group(1), m_hours.group(0)[len(m_hours.group(1)):].strip())
        if hour_total is not None:
            return format_iso_duration_minutes(hour_total), True
    elif m_mins:
        minute_total = as_minutes(m_mins.group(1), m_mins.group(0)[len(m_mins.group(1)):].strip())
        if minute_total is not None:
            return format_iso_duration_minutes(minute_total), True

    m_num = re.match(r"^\d+$", clean)
    if m_num:
        return format_iso_duration_minutes(int(clean)), True

    return None, False


# ==============================================================================
# Helper de limpieza y acotado factual de descripciones
# ==============================================================================
def clean_and_truncate_description(raw_desc: str | None, max_chars: int = 350) -> str | None:
    """
    Limpia etiquetas HTML, colapsa espacios en blanco y trunca limpiamente a
    <= max_chars (respetando fin de oración o límite de palabra con '…').
    """
    if not raw_desc or not raw_desc.strip():
        return None

    text = unicodedata.normalize("NFC", html.unescape(raw_desc))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

    if not text:
        return None

    if len(text) <= max_chars:
        return text

    candidate = text[: max_chars - 1]

    m_sentences = list(re.finditer(r"[.!?](?:\s|$)", candidate))
    if m_sentences:
        last_s = m_sentences[-1]
        if last_s.end() >= 160:
            return candidate[: last_s.end()].strip()

    last_space = candidate.rfind(" ")
    if last_space > 0:
        return candidate[:last_space].rstrip() + "…"

    return candidate + "…"


# ==============================================================================
# Helper de cálculo de content_hash SHA-256
# ==============================================================================
def compute_course_content_hash(
    name: str,
    provider: str | None,
    authors: list[str] | None,
    category: str | None,
    keywords: list[str] | None,
    access_type: AccessType,
    educational_level: str | None,
    time_required: str | None,
    in_language: str | None,
    description: str | None,
    course_prerequisites: list[str] | None,
    in_languages: list[str] | None = None,
) -> str:
    """
    Genera un hash SHA-256 determinista a partir de los campos descriptivos y
    pedagógicos normalizados. Los arrays se ordenan alfabéticamente.
    """
    payload = {
        "access_type": access_type.value if access_type else "",
        "authors": sorted(authors, key=str.lower) if authors else [],
        "category": category or "",
        "course_prerequisites": sorted(course_prerequisites, key=str.lower) if course_prerequisites else [],
        "description": description or "",
        "educational_level": educational_level or "",
        "in_language": in_language or "",
        "in_languages": sorted(set(in_languages or ([] if not in_language else [in_language]))),
        "keywords": sorted(keywords, key=str.lower) if keywords else [],
        "name": name.strip() if name else "",
        "provider": provider.strip() if provider else "",
        "time_required": time_required or "",
    }
    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw_json.encode("utf-8")).hexdigest()


# ==============================================================================
# Modelo Principal Course (Pydantic v2 Estático)
# ==============================================================================
class Course(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    # Identidad y URLs
    name: str = Field(
        max_length=MAX_COURSE_TITLE_LENGTH,
        description="Nombre oficial del curso",
    )
    url: str = Field(description="URL original capturada del proveedor")
    canonical_url: str = Field(default="", description="URL canónica y normalizada (calculada)")
    content_hash: str = Field(default="", description="Hash SHA-256 de los contenidos descriptivos")

    # Metadatos descriptivos
    description: str | None = Field(default=None, description="Resumen descriptivo limpio (máx ~350 chars)")
    provider: str | None = Field(default=None, description="Nombre de la institución o plataforma proveedora")
    authors: list[str] | None = Field(default=None, description="Lista de autores o instructores")
    category: str | None = Field(
        default=None,
        description="Categoría controlada CINE-F 2013 y marcos europeos JRC",
    )
    keywords: list[str] | None = Field(default=None, description="Etiquetas técnicas originales del proveedor")

    # Rigor pedagógico y filtro anti-pago
    access_type: AccessType = Field(
        default=AccessType.free_no_certificate,
        description="Modalidad de acceso gratuito y certificación",
    )
    educational_level: str | None = Field(
        default=None,
        description="Nivel educativo normalizado (Principiante, Intermedio, Avanzado)",
    )
    time_required: str | None = Field(default=None, description="Duración normalizada a ISO 8601 (ej. PT2H)")
    in_language: str | None = Field(
        default=None,
        description="Subetiqueta primaria BCP 47 (ISO 639-1 o ISO 639-3)",
    )
    in_languages: list[str] | None = Field(
        default=None,
        description="Ediciones reales disponibles; idioma primario en primera posición",
    )
    course_prerequisites: list[str] | None = Field(default=None, description="Requisitos previos de conocimiento")
    is_accessible_for_free: bool = Field(default=True, description="Debe ser siempre True; cursos de pago se descartan")

    # Recursos adicionales y ciclo de vida
    image: str | None = Field(default=None, description="URL de imagen o miniatura del curso")
    last_seen_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="Fecha y hora UTC de extracción",
    )
    needs_review: bool = Field(default=False, description="Flag de triaje automático para revisión manual")
    review_notes: list[str] = Field(
        default_factory=list,
        description="Motivos específicos acumulados si requiere revisión",
    )

    @property
    def educational_credential_awarded(self) -> str:
        """Etiqueta oficial en español para schema:educationalCredentialAwarded."""
        return self.access_type.credential_label_es

    # --------------------------------------------------------------------------
    # Validador de Modelo (Normalización y Consistencia de Negocio)
    # --------------------------------------------------------------------------
    @model_validator(mode="after")
    def validate_and_normalize(self) -> Course:
        # 1. Filtro estricto anti-pago
        if not self.is_accessible_for_free:
            raise ValueError(
                "El curso no es accesible gratuitamente (is_accessible_for_free=False). "
                "Descartado por la regla anti-pago de Cursodex."
            )

        # 2. Sanitización de textos y listas (HTML unescape, etiquetas, espacios)
        clean_name = clean_text_field(self.name)
        if not clean_name:
            raise ValueError("El nombre del curso no puede estar vacío.")

        clean_provider = clean_text_field(self.provider)
        clean_authors = clean_and_dedup_list(self.authors)
        clean_keywords = clean_and_dedup_list(self.keywords)
        clean_prereqs = clean_and_dedup_list(self.course_prerequisites)

        # 3. Canonización de URL y anti-redirección de portada
        raw_to_clean = self.url or self.canonical_url
        clean_url = canonicalize_url(raw_to_clean)

        # 4. Limpieza y validación de imagen
        clean_img: str | None = None
        if self.image and str(self.image).strip():
            resolved_img = urllib.parse.urljoin(clean_url, str(self.image).strip())
            parsed_img = urllib.parse.urlsplit(resolved_img)
            if parsed_img.scheme in ("http", "https") and parsed_img.netloc:
                clean_img = resolved_img

        # 5. Normalización de fecha UTC
        dt = self.last_seen_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        else:
            dt = dt.astimezone(UTC)

        # 6. Limpieza y acotado factual de descripción
        clean_desc = self.description
        if clean_desc:
            clean_desc = clean_and_truncate_description(clean_desc)

        # 7. Normalización de categoría (mappings/vocab_map.yml)
        clean_cat = resolve_category(
            category_hint=self.category,
            keywords=clean_keywords,
            title=clean_name,
        )
        if clean_cat == "Pendiente_Categoria":
            clean_cat = infer_category_from_context(
                title=clean_name,
                keywords=clean_keywords,
                canonical_url=clean_url,
                description=clean_desc,
            )

        # 8. Normalización de nivel educativo
        clean_level = self.educational_level
        if clean_level:
            clean_level = resolve_educational_level(clean_level)

        # 9. Normalización de idioma
        clean_lang = self.in_language
        if clean_lang:
            clean_lang = resolve_language(clean_lang)
        clean_languages: list[str] = []
        for raw_language in self.in_languages or ([clean_lang] if clean_lang else []):
            normalized_language = resolve_language(raw_language)
            if normalized_language and normalized_language not in clean_languages:
                clean_languages.append(normalized_language)
        if "es" in clean_languages:
            clean_languages.remove("es")
            clean_languages.insert(0, "es")
        elif clean_lang and clean_lang in clean_languages:
            clean_languages.remove(clean_lang)
            clean_languages.insert(0, clean_lang)
        clean_lang = clean_languages[0] if clean_languages else clean_lang

        # 10. Normalización de duración a ISO 8601
        notes = clean_and_dedup_list(self.review_notes) or []
        clean_dur = self.time_required
        if clean_dur is not None:
            norm_dur, dur_valid = parse_and_normalize_duration(clean_dur)
            if dur_valid:
                clean_dur = norm_dur
            else:
                notes.append(f"Duración no interpretable como ISO 8601: '{clean_dur}'")
                clean_dur = None

        # 11. Triaje de calidad automático (needs_review)
        if not clean_desc or len(clean_desc) < 30:
            notes.append("Descripción ausente o demasiado corta (< 30 caracteres)")

        if not clean_lang:
            notes.append("Idioma no identificado")

        if clean_cat == "Pendiente_Categoria":
            notes.append("Categoría no identificada en vocabulario controlado (Pendiente_Categoria)")

        # Desduplicar y ordenar notas de revisión
        dedup_notes = clean_and_dedup_list(notes) or []

        # 12. Cálculo del hash determinista de contenido
        calc_hash = compute_course_content_hash(
            name=clean_name,
            provider=clean_provider,
            authors=clean_authors,
            category=clean_cat,
            keywords=clean_keywords,
            access_type=self.access_type,
            educational_level=clean_level,
            time_required=clean_dur,
            in_language=clean_lang,
            description=clean_desc,
            course_prerequisites=clean_prereqs,
            in_languages=clean_languages,
        )

        # Asignar campos normalizados directamente
        object.__setattr__(self, "name", clean_name)
        object.__setattr__(self, "provider", clean_provider)
        object.__setattr__(self, "authors", clean_authors)
        object.__setattr__(self, "keywords", clean_keywords)
        object.__setattr__(self, "course_prerequisites", clean_prereqs)
        object.__setattr__(self, "canonical_url", clean_url)
        object.__setattr__(self, "image", clean_img)
        object.__setattr__(self, "last_seen_at", dt)
        object.__setattr__(self, "description", clean_desc)
        object.__setattr__(self, "category", clean_cat)
        object.__setattr__(self, "educational_level", clean_level)
        object.__setattr__(self, "in_language", clean_lang)
        object.__setattr__(self, "in_languages", clean_languages or None)
        object.__setattr__(self, "time_required", clean_dur)
        object.__setattr__(self, "review_notes", dedup_notes)
        object.__setattr__(self, "needs_review", len(dedup_notes) > 0)
        object.__setattr__(self, "content_hash", calc_hash)

        return self
