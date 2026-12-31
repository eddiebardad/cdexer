"""Aprende.org course provider backed by its public catalog API."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any, ClassVar

from pydantic import ValidationError

from core.crawler import Crawler
from core.exceptions import NetworkError, ParsingError
from core.extractor import detect_access_type
from core.manifest import resolve_provider_access_type
from core.quality import is_placeholder_course_title
from schemas.models import (
    AccessType,
    Course,
    clean_text_field,
)
from utils.logger import get_logger

from .base import ProviderBase

logger = get_logger(__name__)
_DEFAULT_CRAWLER = Crawler

DETAIL_CACHE_TTL_SECONDS = 30 * 24 * 3600
_VOLATILE_CACHE_KEYS = frozenset(
    {
        "hitsAnonymousAprende",
        "hitsAnonymousCapacitate",
        "hitsAprende",
        "hitsCapacitate",
        "inscriptions",
        "popularity",
    }
)
_API_ROOT = "https://besvc.capacitateparaelempleo.org"
_COURSES_URL = f"{_API_ROOT}/api/Courses?platformId=2"
_API_HOSTS = ("besvc.capacitateparaelempleo.org",)
_API_HEADERS = {
    "includeHATEOAS": "N",
    "platformId": "2",
    "x-languageCode": "es",
    "x-isApp": "false",
    "X-API-KEY": "",
}
_GREETING_PREFIXES = (
    "¡Bienvenido a tu capacitación!",
    "¡Bienvenido a este curso!",
    "¡Bienvenido(a)!",
    "¡Bienvenida!",
    "¡Bienvenidos!",
    "Bienvenido(a).",
    "¡Bienvenido!",
)
_PROMOTIONAL_SUFFIXES = (
    "¡Te deseamos éxito en tu capacitación!",
    "¡Mucho éxito en tu capacitación!",
    "¡Mucho éxito en tu aprendizaje!",
    "¡Éxito en tu capacitación!",
    "¡Te deseamos mucho éxito!",
    "¡Mucho éxito!",
)
_GREETING_PREFIX = re.compile(
    r"^(?:"
    + "|".join(re.escape(value) for value in _GREETING_PREFIXES)
    + r"|¡(?:Hola,?\s+)?(?:Te\s+damos\s+(?:una\s+c[aá]lida\s+)?la\s+bienvenida"
    + r"|Bienvenid[oa](?:s|\(a\)|/a|\s+y\s+bienvenid[oa])?)"
    + r"(?:\s+a(?:l)?\s+[^!]{1,110})?!+"
    + r"|(?:¡\s*)?Hola,?\s+bienvenid[oa](?:s|\(a\)|/a)?\s+a(?:l)?\s+(?:curso\s+)?[\u201c\"'][^\u201d\"']{2,100}[\u201d\"'][,!.]?"
    + r"|Te\s+damos\s+una\s+c[aá]lida\s+bienvenida\s+al\s+curso[^.!\n]{1,140}[.!]"
    + r"|Bienvenid[oa](?:s|\(a\)|/a)?\s+a(?:\s+(?:este|tu))?\s+"
    + r"(?:curso|capacitaci[oó]n|taller|relaciones\s+profesionales)[.!]"
    + r"|Bienvenid[oa](?:s|\(a\)|/a)?[.,!]+"
    + r"|Bienvenid[oa](?:s)?(?=\s+(?:En\s+est[ea]\b|Los\s+|Las\s+|El\s+|La\s+|"
    + r"Reduce\s+|Aprende\s+|Conoce\s+|Identifica\s+|C#|[A-ZÁÉÍÓÚÑ][\w#+-]*\s+es\s+))"
    + r")(?=\s|$|[A-ZÁÉÍÓÚÑ¿¡a-záéíóúñ])\s*",
    re.IGNORECASE,
)
_ECHO_TITLE_GREETING_RE = re.compile(
    r"^([^.!?¡¿]{3,60}?)\s+¡Bienvenid[oa](?:s|\(a\)|/a)?!+\s+(?=[A-ZÁÉÍÓÚÑ¿¡])",
)
_PROMOTIONAL_SUFFIX = re.compile(
    r"(?:^|(?<=[.!?])\s*|\s+)(?:"
    + "|".join(re.escape(value) for value in _PROMOTIONAL_SUFFIXES)
    + r"|¡?(?:Te\s+deseamos\s+(?:mucho\s+)?|Mucho\s+)?[ÉéEe]xito"
    + r"(?:\s+en\s+(?:tu|la|esta)\s+(?:capacitaci[oó]n|aprendizaje|curso))?[!.]+"
    + r"|¡Suerte\s+en\s+tu\s+capacitaci[oó]n[!.]*"
    + r"|¡Adelante\s+con\s+tu\s+capacitaci[oó]n[!.]*"
    + r"|¡Empieza\s+ya\s+tu\s+capacitaci[oó]n[!.]*"
    + r"|Bienvenid[oa]\s+al\s+curso,?\s+te\s+deseamos\s+[éée]xito\.?"
    + r"|Aprende\s+365,?\s+contigo\s+(?:siempre|en\s+todo\s+momento)\.?"
    + r"|¡?Que\s+lo\s+disfrutes!+\.?"
    + r"|¡Bienvenid[oa](?:s|\(a\)|/a)?!+\.?"
    + r")\s*$",
    re.IGNORECASE,
)


_STANDALONE_P_TAG_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)


def _strip_greeting_and_closing_text(description: str) -> str:
    m_echo = _ECHO_TITLE_GREETING_RE.match(description)
    if m_echo:
        echo_prefix = m_echo.group(1).strip()
        rest = description[m_echo.end() :].strip()
        if echo_prefix and echo_prefix.casefold() in rest.casefold():
            description = rest
    needs_cap = bool(
        re.match(
            r"^(?:Bienvenid[oa](?:s|\(a\)|/a)?,|(?:¡\s*)?Hola,?\s+bienvenid)",
            description,
            flags=re.I,
        )
    )
    description = _GREETING_PREFIX.sub("", description, count=1).strip()
    if needs_cap and description and description[0].islower():
        description = description[0].upper() + description[1:]
    description = _PROMOTIONAL_SUFFIX.sub("", description, count=1).strip()
    return description


def _clean_aprende_description(value: str | None) -> str | None:
    if value is None:
        return None
    raw_value = str(value)
    if "<p" in raw_value.casefold():
        def _keep_non_boilerplate_p(match: re.Match[str]) -> str:
            inner = clean_text_field(match.group(1))
            if inner is None:
                return " "
            return match.group(0) if _strip_greeting_and_closing_text(inner) else " "

        raw_value = _STANDALONE_P_TAG_RE.sub(_keep_non_boilerplate_p, raw_value)
    description = clean_text_field(raw_value)
    if description is None:
        return None
    description = _strip_greeting_and_closing_text(description)
    return description or None


class AprendeProvider(ProviderBase):
    provider_name = "Aprende"
    provider_id = "aprende"
    provider_aliases: ClassVar[tuple[str, ...]] = ("aprende", "capacitate")
    default_url = "https://aprende.org/cursos"

    @classmethod
    def can_handle(cls, url: str) -> bool:
        hostname = (urllib.parse.urlsplit(url).hostname or "").casefold()
        return hostname in {"aprende.org", "www.aprende.org"}

    def should_crawl(self, url: str) -> bool:
        return False

    @staticmethod
    def _decode_json(raw: str, url: str) -> Any:
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ParsingError(f"Aprende API returned invalid JSON from {url}: {exc}") from exc

    @staticmethod
    def _catalog_records(data: Any) -> list[dict[str, Any]]:
        records: Any = data
        if isinstance(data, dict):
            records = next(
                (
                    data[key]
                    for key in ("courses", "data", "items")
                    if isinstance(data.get(key), list)
                ),
                None,
            )
        if not isinstance(records, list):
            raise ParsingError(
                "Aprende catalog response must be a list or contain a "
                "'courses', 'data' or 'items' list"
            )
        return [record for record in records if isinstance(record, dict)]

    def _fetch_detail(self, crawler: Crawler, course_id: int | str) -> dict[str, Any]:
        detail_url = f"{_API_ROOT}/api/Courses/{course_id}?platformId=2"
        detail = self._decode_json(
            crawler.get(
                detail_url,
                headers=_API_HEADERS,
                expected_format="json",
                allowed_hosts=_API_HOSTS,
                reject_login_path=True,
            ),
            detail_url,
        )
        if not isinstance(detail, dict):
            raise ParsingError(f"Aprende detail API returned a non-object for course {course_id}")
        return detail

    @staticmethod
    def _labels(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value] if value.strip() else []
        if not isinstance(value, list):
            return []
        labels: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                labels.append(item)
            elif isinstance(item, dict):
                label = item.get("name") or item.get("title")
                if isinstance(label, str) and label.strip():
                    labels.append(label)
        return labels

    @staticmethod
    def _sector_name(item: dict[str, Any]) -> str | None:
        sector = item.get("sector")
        raw_name = sector.get("name") if isinstance(sector, dict) else None
        return clean_text_field(raw_name) if isinstance(raw_name, str) else None

    @classmethod
    def _is_non_course_item(cls, item: dict[str, Any]) -> bool:
        name = item.get("name")
        if isinstance(name, str) and is_placeholder_course_title(name):
            return True

        raw_course_type_id = item.get("courseTypeId")
        numeric_course_type = (
            isinstance(raw_course_type_id, (int, float))
            and not isinstance(raw_course_type_id, bool)
            and raw_course_type_id in {8, 9}
        )
        string_course_type = (
            isinstance(raw_course_type_id, str)
            and raw_course_type_id.strip() in {"8", "9"}
        )
        if numeric_course_type or string_course_type:
            return True

        sector_name = cls._sector_name(item)
        if sector_name and sector_name.casefold() == "panel":
            return True

        raw_description = item.get("description")
        description = (
            clean_text_field(raw_description)
            if isinstance(raw_description, str)
            else None
        )
        return bool(
            description
            and re.match(r"^panel\s+estad[ií]stico\b", description, re.IGNORECASE)
        )

    def _map_to_course(self, item: dict[str, Any]) -> Course | None:
        if self._is_non_course_item(item):
            logger.debug(
                "Skipping Aprende non-course record id=%s",
                item.get("id"),
            )
            return None

        course_id = item.get("id")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            logger.warning("Skipping Aprende record with missing name (id=%s).", course_id)
            return None

        permalink = (
            f"https://aprende.org/cursos/view/{course_id}"
            if isinstance(course_id, (int, str)) and str(course_id).isdigit()
            else None
        )
        if permalink is None:
            logger.warning("Skipping Aprende record with invalid id (%s).", course_id)
            return None

        sector_name = self._sector_name(item)

        keywords: list[str] = []
        for field in ("competences", "catalogs", "linkCourses"):
            keywords.extend(self._labels(item.get(field)))
        if sector_name:
            keywords.append(sector_name)

        raw_level = item.get("difficultyId")
        difficulty_map = {1: "Beginner", 2: "Intermediate", 3: "Advanced"}
        try:
            level = difficulty_map.get(int(raw_level)) if raw_level is not None else None
        except (TypeError, ValueError):
            level = str(raw_level) if raw_level else None

        description_value = item.get("description")
        description = (
            _clean_aprende_description(description_value)
            if isinstance(description_value, str)
            else None
        )

        raw_keywords = item.get("keywords")
        if isinstance(raw_keywords, str):
            cleaned_keywords = clean_text_field(raw_keywords)
            if cleaned_keywords:
                keywords.extend(
                    keyword.strip()
                    for keyword in cleaned_keywords.split(",")
                    if keyword.strip()
                )

        duration_value = next(
            (
                item.get(field)
                for field in ("durationInMinutes", "durationMinutes", "duration")
                if item.get(field) is not None
            ),
            None,
        )

        try:
            return Course(
                name=name,
                description=description,
                url=permalink,
                image=item.get("imageUrl") if isinstance(item.get("imageUrl"), str) else None,
                provider="Aprende.org (Fundación Carlos Slim)",
                in_language="es",
                access_type=resolve_provider_access_type(
                    "aprende",
                    AprendeProvider._detect_aprende_access(item),
                ),
                educational_level=level,
                time_required=duration_value,
                keywords=keywords or None,
                category=sector_name,
            )
        except (ValidationError, ValueError) as exc:
            logger.warning("Could not create Aprende Course for id=%s: %s", course_id, exc)
            return None

    @staticmethod
    def _unpublished_or_paid_reason(item: dict[str, Any]) -> str | None:
        if (
            item.get("comingSoon") is True
            or item.get("hide") is True
            or item.get("active") is False
            or str(item.get("name") or "").strip().casefold()
            in {"dummyss", "aprende assets"}
        ):
            return "Curso de Aprende no publicado o inactivo."
        if (
            item.get("isFree") is False
            or item.get("isAccessibleForFree") is False
            or (
                isinstance(item.get("price"), (int, float))
                and not isinstance(item.get("price"), bool)
                and float(item["price"]) > 0
            )
        ):
            return "El curso no es accesible gratuitamente."
        return None

    @staticmethod
    def _detect_aprende_access(item: dict[str, Any]) -> AccessType | None:
        reason = AprendeProvider._unpublished_or_paid_reason(item)
        if reason is not None:
            raise ValueError(reason)
        cred_signal = next(
            (
                item[k]
                for k in (
                    "educationalCredentialAwarded",
                    "credential",
                    "certificate",
                    "hasCertificate",
                )
                if k in item and item[k] is not None
            ),
            None,
        )
        return detect_access_type(cred_signal) if cred_signal is not None else None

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
        logger.info("Fetching Aprende catalog from %s", _COURSES_URL)
        cache_root = Path(cache_dir) if cache_dir is not None else None
        if cache_root is not None:
            cache_root.mkdir(parents=True, exist_ok=True)
        with Crawler() as crawler:
            data = self._decode_json(
                crawler.get(
                    _COURSES_URL,
                    headers=_API_HEADERS,
                    expected_format="json",
                    allowed_hosts=_API_HOSTS,
                    reject_login_path=True,
                ),
                _COURSES_URL,
            )

            catalog_items = self._catalog_records(data)
            prepared: list[tuple[dict[str, Any], Course | None, bool]] = []
            seen_ids: set[str] = set()
            for record in catalog_items:
                if self._unpublished_or_paid_reason(record) is not None:
                    logger.debug(
                        "Skipping unpublished or non-free Aprende record id=%s",
                        record.get("id"),
                    )
                    continue
                raw_name = record.get("name")
                if isinstance(raw_name, str) and is_placeholder_course_title(raw_name):
                    logger.debug("Skipping Aprende placeholder title=%r", raw_name)
                    continue
                course_id = record.get("id")
                if (
                    isinstance(course_id, (int, str))
                    and str(course_id).isdigit()
                    and skip_urls
                    and f"https://aprende.org/cursos/view/{course_id}" in skip_urls
                ):
                    continue
                if course_id is not None:
                    id_key = str(course_id)
                    if id_key in seen_ids:
                        continue
                    seen_ids.add(id_key)

                raw_desc = record.get("description")
                pre_desc = (
                    _clean_aprende_description(raw_desc)
                    if isinstance(raw_desc, str)
                    else None
                )
                pre_course: Course | None = None
                if pre_desc is not None and len(pre_desc) >= 20:
                    pre_course = self._map_to_course(record)
                    if pre_course is None:
                        continue
                    needs_detail = (
                        pre_course.description is None
                        or len(pre_course.description) < 20
                        or pre_course.category == "Pendiente_Categoria"
                    )
                else:
                    if self._is_non_course_item(record):
                        logger.debug(
                            "Skipping Aprende non-course record id=%s",
                            course_id,
                        )
                        continue
                    if not isinstance(raw_name, str) or not raw_name.strip():
                        logger.warning(
                            "Skipping Aprende record with missing name (id=%s).",
                            course_id,
                        )
                        continue
                    if not (
                        isinstance(course_id, (int, str))
                        and str(course_id).isdigit()
                    ):
                        logger.warning(
                            "Skipping Aprende record with invalid id (%s).",
                            course_id,
                        )
                        continue
                    needs_detail = True
                prepared.append((record, pre_course, needs_detail))

            prefetched_details: dict[str, dict[str, Any] | None] = {}
            if (
                limit == 0
                and Crawler is _DEFAULT_CRAWLER
                and "PYTEST_CURRENT_TEST" not in os.environ
            ):
                uncached_pairs: list[tuple[int | str, dict[str, Any]]] = []
                for rec, _, need_det in prepared:
                    cid = rec.get("id")
                    if (
                        need_det
                        and isinstance(cid, (int, str))
                        and not self._has_fresh_cache(cid, rec, cache_root)
                    ):
                        uncached_pairs.append((cid, rec))
                if len(uncached_pairs) > 1:
                    prefetched_details = self._prefetch_uncached_details(
                        uncached_pairs,
                        cache_root,
                    )

            emitted = 0
            for record, course, needs_detail in prepared:
                course_id = record.get("id")
                if needs_detail and isinstance(course_id, (int, str)):
                    id_str = str(course_id)
                    if id_str in prefetched_details:
                        detail = prefetched_details[id_str]
                    else:
                        detail = self._cached_detail(
                            crawler,
                            course_id,
                            record,
                            cache_root,
                        )
                    if detail is not None:
                        merged = {
                            **record,
                            **{
                                key: value
                                for key, value in detail.items()
                                if value is not None
                            },
                        }
                        if self._is_non_course_item(merged):
                            logger.debug(
                                "Skipping Aprende detail non-course record id=%s",
                                course_id,
                            )
                            continue
                        if self._sector_name(detail) is None:
                            merged["sector"] = record.get("sector")
                        course = self._map_to_course(merged) or course or self._map_to_course(record)
                    elif course is None:
                        course = self._map_to_course(record)

                if course is None:
                    continue

                if is_placeholder_course_title(course.name):
                    logger.debug(
                        "Skipping Aprende placeholder course title=%r",
                        course.name,
                    )
                    continue
                yield course
                emitted += 1
                if emitted % 25 == 0:
                    logger.info("Aprende progress: %d courses emitted", emitted)
                if limit > 0 and emitted >= limit:
                    return

    @staticmethod
    def _detail_cache_path(
        course_id: int | str,
        record: dict[str, Any],
        cache_root: Path | None,
    ) -> Path | None:
        if cache_root is None:
            return None
        stable_record = {
            key: value
            for key, value in record.items()
            if key not in _VOLATILE_CACHE_KEYS
        }
        fingerprint = hashlib.sha256(
            json.dumps(
                stable_record,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return cache_root / f"aprende-{course_id}-{fingerprint}.json"

    @classmethod
    def _has_fresh_cache(
        cls,
        course_id: int | str,
        record: dict[str, Any],
        cache_root: Path | None,
    ) -> bool:
        cpath = cls._detail_cache_path(course_id, record, cache_root)
        if cpath is None or not cpath.is_file():
            return False
        try:
            age = time.time() - cpath.stat().st_mtime
            return age <= DETAIL_CACHE_TTL_SECONDS
        except OSError:
            return False

    def _prefetch_uncached_details(
        self,
        pending: list[tuple[int | str, dict[str, Any]]],
        cache_root: Path | None,
        max_workers: int = 6,
    ) -> dict[str, dict[str, Any] | None]:
        local_ctx = threading.local()
        lock = threading.Lock()
        workers = max(1, min(max_workers, len(pending)))
        with ExitStack() as stack:

            def fetch_one(
                pair: tuple[int | str, dict[str, Any]],
            ) -> tuple[str, dict[str, Any] | None]:
                cid, rec = pair
                wc: Crawler | None = getattr(local_ctx, "crawler", None)
                if wc is None:
                    with lock:
                        wc = stack.enter_context(
                            Crawler(render=False, delay=0.05)
                        )
                    local_ctx.crawler = wc
                return str(cid), self._cached_detail(wc, cid, rec, cache_root)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                return dict(pool.map(fetch_one, pending))

    def _cached_detail(
        self,
        crawler: Crawler,
        course_id: int | str,
        record: dict[str, Any],
        cache_root: Path | None,
    ) -> dict[str, Any] | None:
        cache_path: Path | None = None
        if cache_root is not None:
            stable_record = {
                key: value
                for key, value in record.items()
                if key not in _VOLATILE_CACHE_KEYS
            }
            fingerprint = hashlib.sha256(
                json.dumps(
                    stable_record,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            cache_path = cache_root / f"aprende-{course_id}-{fingerprint}.json"
            if cache_path.is_file():
                try:
                    if time.time() - cache_path.stat().st_mtime <= DETAIL_CACHE_TTL_SECONDS:
                        cached = json.loads(cache_path.read_text(encoding="utf-8"))
                        if isinstance(cached, dict):
                            return cached
                    else:
                        logger.info("Aprende detail cache expired for id=%s", course_id)
                except (OSError, json.JSONDecodeError) as exc:
                    logger.warning("Aprende detail cache read failed for id=%s: %s", course_id, exc)

        try:
            detail = self._fetch_detail(crawler, course_id)
        except (NetworkError, ParsingError) as exc:
            logger.warning(
                "Aprende detail unavailable for course id=%s; keeping catalog metadata: %s",
                course_id,
                exc,
            )
            return None

        if cache_path is not None:
            temporary_path = cache_path.with_suffix(".tmp")
            try:
                with temporary_path.open("w", encoding="utf-8", newline="\n") as stream:
                    json.dump(detail, stream, ensure_ascii=False, separators=(",", ":"))
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary_path, cache_path)
                if cache_root is not None:
                    for sibling in cache_root.glob(f"aprende-{course_id}-*.json"):
                        if sibling != cache_path:
                            sibling.unlink()
            except OSError as exc:
                logger.warning("Aprende detail cache write failed for id=%s: %s", course_id, exc)
        return detail
