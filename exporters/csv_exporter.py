"""
exporters/csv_exporter.py
==============================================================================
Exportador CSV compatible con Omeka S Bulk Import / CSV Import.
Codificación UTF-8 pura (sin BOM), separador de listas ';' y cabeceras canónicas.
==============================================================================
"""

import csv
import re
import sys
from collections.abc import Iterable
from typing import Any

from exporters.base import BaseExporter, atomic_output_path
from schemas.models import Course
from utils.logger import get_logger

logger = get_logger(__name__)

CSV_HEADERS: list[str] = [
    "dcterms:title",
    "dcterms:identifier",
    "dcterms:publisher",
    "dcterms:creator",
    "dcterms:description",
    "dcterms:language",
    "dcterms:subject",
    "schema:name",
    "schema:url",
    "schema:description",
    "schema:provider",
    "schema:author",
    "schema:about",
    "schema:keywords",
    "schema:timeRequired",
    "schema:educationalLevel",
    "schema:inLanguage",
    "schema:isAccessibleForFree",
    "schema:educationalCredentialAwarded",
    "schema:coursePrerequisites",
    "schema:image",
    "canonical_url",
    "content_hash",
    "access_type",
    "needs_review",
    "review_notes",
    "last_seen_at",
]
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]+")
_FORMULA_PREFIX = re.compile(r"^\s*[=+\-@]")


def _clean_cell(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    cleaned = re.sub(r"\s+", " ", _CONTROL_CHARACTERS.sub(" ", value)).strip()
    return f"'{cleaned}" if _FORMULA_PREFIX.match(cleaned) else cleaned


def _join_list(items: list[str] | None) -> str:
    """Escapa puntos y comas internos sustituyéndolos por comas antes de unir con ';'."""
    if not items:
        return ""
    clean_items = [item.replace(";", ",") for item in items]
    return ";".join(clean_items)


def course_to_csv_row(course: Course) -> dict[str, Any]:
    """Convierte una instancia de Course a un dict de fila CSV con cabeceras canónicas."""
    authors_str = _join_list(course.authors)
    keywords_str = _join_list(course.keywords)
    prereqs_str = _join_list(course.course_prerequisites)
    review_notes_str = _join_list(course.review_notes)
    cat_str = course.category if course.category and course.category != "Pendiente_Categoria" else ""

    row = {
        "dcterms:title": course.name,
        "dcterms:identifier": course.canonical_url,
        "dcterms:publisher": course.provider or "",
        "dcterms:creator": authors_str,
        "dcterms:description": course.description or "",
        "dcterms:language": course.in_language or "",
        "dcterms:subject": cat_str,
        "schema:name": course.name,
        "schema:url": course.canonical_url,
        "schema:description": course.description or "",
        "schema:provider": course.provider or "",
        "schema:author": authors_str,
        "schema:about": cat_str,
        "schema:keywords": keywords_str,
        "schema:timeRequired": course.time_required or "",
        "schema:educationalLevel": course.educational_level or "",
        "schema:inLanguage": course.in_language or "",
        "schema:isAccessibleForFree": "true",
        "schema:educationalCredentialAwarded": course.access_type.credential_label_es,
        "schema:coursePrerequisites": prereqs_str,
        "schema:image": course.image or "",
        "canonical_url": course.canonical_url,
        "content_hash": course.content_hash,
        "access_type": course.access_type.value,
        "needs_review": str(course.needs_review).lower(),
        "review_notes": review_notes_str,
        "last_seen_at": course.last_seen_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return {key: _clean_cell(value) for key, value in row.items()}


class CSVExporter(BaseExporter):
    def export(self, courses: Iterable[Course], destination: str) -> None:
        if destination == "-":
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8", newline="\n")
            writer = csv.DictWriter(sys.stdout, fieldnames=CSV_HEADERS, lineterminator="\n")
            writer.writeheader()
            for course in self.iter_unique_courses(courses):
                writer.writerow(course_to_csv_row(course))
            sys.stdout.flush()
            logger.info("Emitidos %s cursos en formato CSV a stdout.", self.record_count)
        else:
            with atomic_output_path(
                destination,
                lambda: self.record_count > 0
                and (self.enumeration_is_complete() or self.allow_incomplete),
            ) as part:
                with part.open(mode="w", newline="", encoding="utf-8") as stream:
                    writer = csv.DictWriter(
                        stream,
                        fieldnames=CSV_HEADERS,
                        lineterminator="\n",
                    )
                    writer.writeheader()
                    for course in self.iter_unique_courses(courses):
                        writer.writerow(course_to_csv_row(course))
            logger.info("Exportados %s cursos a %s en formato CSV.", self.record_count, destination)
