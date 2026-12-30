"""Batch validation for required provider metadata."""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Iterable
from typing import Any, Protocol
from urllib.parse import urlsplit

from pydantic import ValidationError

from core.exceptions import QualityGateError
from core.manifest import ProviderDefinition
from schemas.models import (
    MAX_COURSE_TITLE_LENGTH,
    Course,
    compute_course_content_hash,
    resolve_language,
)
from utils.logger import get_logger

logger = get_logger(__name__)


class TextWriter(Protocol):
    def write(self, text: str) -> int: ...


_BLOCKED_TITLES = {
    "403 forbidden",
    "404 not found",
    "access denied",
    "just a moment...",
    "page not found",
    "attention required!",
    "attention required! | cloudflare",
}
_LOGIN_SEGMENTS = {"login", "signin", "auth"}
_LANGUAGE_CODE = re.compile(r"^[a-z]{2,3}$", re.IGNORECASE)
_PLACEHOLDER_WORD = re.compile(r"d*dummy(?:s*)|placeholder", re.IGNORECASE)
_TITLE_TOKEN = re.compile(r"[a-z]+|[0-9.]+", re.IGNORECASE)
_PLACEHOLDER_TITLE_PATTERNS = (
    re.compile(r"(?:capacitate|aprende)\s+assets", re.IGNORECASE),
    re.compile(
        r"(?:test(?:\s+alex)?|testing|prueba|curso\s+de\s+prueba|sample\s+course|sandbox|"
        r"lorem\s+ipsum|sin\s+t[ií]tulo|untitled)(?:[\s._#-]*\d+)?",
        re.IGNORECASE,
    ),
    re.compile(r"pakini\s*course", re.IGNORECASE),
    re.compile(r"vacante\s*[\|:-].*", re.IGNORECASE),
    re.compile(r".*\(panel\)", re.IGNORECASE),
    re.compile(r".*\basume panel", re.IGNORECASE),
    re.compile(
        r"(?:mitopencourseware|videos|zjuntos|z ver para prever|finder)",
        re.IGNORECASE,
    ),
)


_LMS_CLONE_SUFFIX_RE = re.compile(
    r"\b(?:copia|copy)\s+\d+\s*$",
    re.IGNORECASE,
)


def is_placeholder_course_title(title: str) -> bool:
    """Identify exact internal/test titles without matching legitimate course names."""
    if isinstance(title, str) and _LMS_CLONE_SUFFIX_RE.search(
        title.strip()
    ):
        return True
    if not title or len(title) > MAX_COURSE_TITLE_LENGTH:
        return False
    normalized = re.sub(r"\s+", " ", title).strip()
    if not normalized:
        return False
    if re.fullmatch(r"[a-z]{1,5}", normalized):
        return True
    return _is_dummy_placeholder_sequence(normalized) or any(
        pattern.fullmatch(normalized) for pattern in _PLACEHOLDER_TITLE_PATTERNS
    )


def _is_dummy_placeholder_sequence(normalized: str) -> bool:
    tokens: list[tuple[str, bool]] = []
    position = 0
    separators = " \t\r\n._-"
    for match in _TITLE_TOKEN.finditer(normalized):
        gap = normalized[position : match.start()]
        if any(character not in separators for character in gap):
            return False
        tokens.append((match.group(), bool(gap)))
        position = match.end()
    if any(character not in separators for character in normalized[position:]):
        return False
    if not tokens:
        return False

    index = 0
    while index < len(tokens):
        word, _ = tokens[index]
        if not _PLACEHOLDER_WORD.fullmatch(word):
            return False
        index += 1
        if index < len(tokens):
            number, _ = tokens[index]
            number_parts = number.split(".")
            if all(part.isdigit() for part in number_parts):
                index += 1
        if index < len(tokens) and not tokens[index][1]:
            return False
    return True


class BatchQualityGate:
    """Keep valid course records and reject only batches that fail core metadata."""

    @staticmethod
    def validate(
        raw_courses: Iterable[Course | dict[str, Any]],
        provider: ProviderDefinition,
    ) -> list[Course]:
        candidates = list(raw_courses)
        if not candidates:
            return []

        valid: list[Course] = []
        rejected: list[str] = []
        seen_urls: set[str] = set()
        total = 0
        for index, raw_course in enumerate(candidates):
            try:
                course = (
                    raw_course
                    if isinstance(raw_course, Course)
                    else Course.model_validate(raw_course)
                )
            except (ValidationError, ValueError, TypeError) as exc:
                total += 1
                rejected.append(f"record {index}: {exc}")
                continue

            if course.provider != provider.name:
                try:
                    course = Course.model_validate(
                        {**course.model_dump(), "provider": provider.name}
                    )
                except (ValidationError, ValueError, TypeError) as exc:
                    total += 1
                    rejected.append(f"record {index}: {exc}")
                    continue

            reason = BatchQualityGate._invalid_reason(course, provider)
            if reason:
                total += 1
                rejected.append(f"{course.name!r}: {reason}")
            elif course.canonical_url in seen_urls:
                logger.warning(
                    "BatchQualityGate skipped duplicate provider=%s canonical_url=%s",
                    provider.id,
                    course.canonical_url,
                )
            else:
                total += 1
                seen_urls.add(course.canonical_url)
                valid.append(course)

        rejected_count = len(rejected)
        if rejected_count:
            for reason in rejected:
                logger.warning(
                    "BatchQualityGate rejected provider=%s reason=%s",
                    provider.id,
                    reason,
                )
        if total == 0:
            return []
        if not valid or rejected_count / total > 0.5:
            raise QualityGateError(
                f"Quality gate rejected provider={provider.id}: "
                f"{len(valid)} valid, {rejected_count}/{total} rejected; "
                f"causes: {'; '.join(rejected)}"
            )

        if total >= 5 and all(not course.description for course in valid):
            logger.warning(
                "BatchQualityGate provider=%s: every course lacks a description",
                provider.id,
            )
        if total >= 5 and all(course.category == "Pendiente_Categoria" for course in valid):
            logger.warning(
                "BatchQualityGate provider=%s: every course has Pendiente_Categoria",
                provider.id,
            )
        return valid

    @staticmethod
    def normalize_course_for_provider(
        course: Course,
        provider: ProviderDefinition,
    ) -> Course:
        target_language = course.in_language or provider.default_language
        target_access_type = (
            provider.default_access_type
            if provider.access_type_mode == "fixed"
            else course.access_type
        )
        if (
            course.content_hash
            and course.provider == provider.name
            and course.in_language is not None
            and course.in_language == target_language
            and course.access_type == target_access_type
            and "Idioma no identificado" not in course.review_notes
            and course.content_hash
            == compute_course_content_hash(
                name=course.name,
                provider=course.provider,
                authors=course.authors,
                category=course.category,
                keywords=course.keywords,
                access_type=course.access_type,
                educational_level=course.educational_level,
                time_required=course.time_required,
                in_language=course.in_language,
                description=course.description,
                course_prerequisites=course.course_prerequisites,
                in_languages=course.in_languages,
            )
        ):
            return course
        return Course.model_validate(
            {
                **course.model_dump(),
                "provider": provider.name,
                "in_language": target_language,
                "access_type": target_access_type,
            }
        )

    @classmethod
    def count_valid_courses(
        cls,
        courses: Iterable[Course],
        provider: ProviderDefinition,
    ) -> int:
        seen_urls: set[str] = set()
        valid = 0
        for course in courses:
            try:
                normalized = cls.normalize_course_for_provider(course, provider)
            except (ValidationError, ValueError, TypeError):
                continue
            if (
                cls._invalid_reason(normalized, provider) is None
                and normalized.canonical_url not in seen_urls
            ):
                seen_urls.add(normalized.canonical_url)
                valid += 1
        return valid

    @staticmethod
    def validate_to_stream(
        raw_courses: Iterable[Course | dict[str, Any]],
        provider: ProviderDefinition,
        output: TextWriter,
        *,
        prior_valid_count: int = 0,
        observed_skip_urls: object | None = None,
    ) -> int:
        """Validate one strategy into an isolated JSONL stage using bounded memory."""
        seen_urls: set[str] = set()
        total = 0
        valid = 0
        rejected = 0
        rejection_samples: list[str] = []
        all_descriptions_missing = True
        all_categories_pending = True
        for index, raw_course in enumerate(raw_courses):
            try:
                course = (
                    raw_course
                    if isinstance(raw_course, Course)
                    else Course.model_validate(raw_course)
                )
            except (ValidationError, ValueError, TypeError) as exc:
                total += 1
                rejected += 1
                if len(rejection_samples) < 50:
                    rejection_samples.append(f"record {index}: {exc}")
                continue

            if course.provider != provider.name:
                try:
                    course = Course.model_validate(
                        {**course.model_dump(), "provider": provider.name}
                    )
                except (ValidationError, ValueError, TypeError) as exc:
                    total += 1
                    rejected += 1
                    if len(rejection_samples) < 50:
                        rejection_samples.append(f"record {index}: {exc}")
                    continue

            reason = BatchQualityGate._invalid_reason(course, provider)
            if reason:
                total += 1
                rejected += 1
                if len(rejection_samples) < 50:
                    rejection_samples.append(f"{course.name!r}: {reason}")
                continue
            if course.canonical_url in seen_urls:
                logger.warning(
                    "BatchQualityGate skipped duplicate provider=%s canonical_url=%s",
                    provider.id,
                    course.canonical_url,
                )
                continue

            total += 1
            valid += 1
            seen_urls.add(course.canonical_url)
            all_descriptions_missing = all_descriptions_missing and not course.description
            all_categories_pending = (
                all_categories_pending and course.category == "Pendiente_Categoria"
            )
            output.write(
                json.dumps(
                    course.model_dump(mode="json"),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )

        for reason in rejection_samples:
            logger.warning(
                "BatchQualityGate rejected provider=%s reason=%s",
                provider.id,
                reason,
            )
        prior_context_observed = bool(
            getattr(observed_skip_urls, "observed", False)
        )
        include_prior = prior_valid_count > 0 and (total > 0 or prior_context_observed)
        total_effective = total + (prior_valid_count if include_prior else 0)
        valid_effective = valid + (prior_valid_count if include_prior else 0)
        if total_effective == 0:
            return 0
        if valid_effective == 0 or rejected / total_effective > 0.5:
            raise QualityGateError(
                f"Quality gate rejected provider={provider.id}: "
                f"{valid_effective} valid, {rejected}/{total_effective} rejected; "
                f"causes: {'; '.join(rejection_samples)}"
            )
        if total >= 5 and all_descriptions_missing:
            logger.warning(
                "BatchQualityGate provider=%s: every course lacks a description",
                provider.id,
            )
        if total >= 5 and all_categories_pending:
            logger.warning(
                "BatchQualityGate provider=%s: every course has Pendiente_Categoria",
                provider.id,
            )
        return valid

    @staticmethod
    def _invalid_reason(
        course: Course,
        provider: ProviderDefinition,
    ) -> str | None:
        title = course.name.strip()
        if not title:
            return "missing title"
        if is_placeholder_course_title(title):
            return "placeholder or test title"
        if title.casefold() in _BLOCKED_TITLES:
            return "blocked/error title"

        for raw_url in (course.url, course.canonical_url):
            try:
                parsed = urlsplit(raw_url)
                host = (parsed.hostname or "").casefold().rstrip(".")
                port = parsed.port
            except ValueError:
                return "URL is malformed"
            if (
                parsed.scheme.casefold() != "https"
                or not host
                or parsed.username is not None
                or parsed.password is not None
                or port not in {None, 443}
                or not any(
                    host == allowed or host.endswith(f".{allowed}")
                    for allowed in provider.allowed_hosts
                )
            ):
                return "URL must use HTTPS, contain no credentials, and use an allowed provider host"
            if host == "localhost" or host.endswith((".localhost", ".local")):
                return "URL must not point to a local destination"
            try:
                address = ipaddress.ip_address(host.split("%", 1)[0])
            except ValueError:
                address = None
            if address is not None and not address.is_global:
                return "URL must not point to a non-public IP address"
            if not parsed.path or parsed.path == "/":
                return "URL must point to a resource path"
            if any(
                segment.casefold() in _LOGIN_SEGMENTS
                for segment in parsed.path.split("/")
            ):
                return "URL points to a login/authentication path"
        if course.provider != provider.name:
            return "provider does not match the active manifest"
        if course.is_accessible_for_free is not True:
            return "course is not explicitly free"
        if (
            not course.in_language
            or not _LANGUAGE_CODE.fullmatch(course.in_language)
            or resolve_language(course.in_language) != course.in_language
        ):
            return "missing or invalid language code"
        return None
