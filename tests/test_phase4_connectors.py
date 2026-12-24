from __future__ import annotations

from core.drivers import (
    _FREECODECAMP_SUPERBLOCKS,
    _openedx_access_type,
    _openedx_clean_description,
    _openedx_real_language,
    _openedx_weeks,
)
from core.quality import is_placeholder_course_title
from schemas.models import Course, parse_and_normalize_duration


def test_phase4_duration_and_language_regressions() -> None:
    assert parse_and_normalize_duration("25hs (1ECTS)") == ("PT25H", True)
    assert parse_and_normalize_duration("18,75 hs") == ("PT18H45M", True)
    assert parse_and_normalize_duration("3 horas por semana") == (None, False)

    course = Course(
        name="Operating Systems Basics",
        url="https://example.org/course",
        in_language="en",
        in_languages=["ar", "en"],
        is_accessible_for_free=True,
    )
    assert course.in_language == "en"
    assert course.in_languages == ["en", "ar"]


def test_phase4_netacad_internal_code_title_placeholder() -> None:
    assert is_placeholder_course_title("aicr")
    assert not is_placeholder_course_title(
        "Aplicar IA: Analizar opiniones de clientes"
    )


def test_freecodecamp_catalog_metadata_is_complete() -> None:
    assert len(_FREECODECAMP_SUPERBLOCKS) == 13
    assert "full-stack-developer-v9" not in _FREECODECAMP_SUPERBLOCKS
    assert "javascript-algorithms-and-data-structures-v8" in _FREECODECAMP_SUPERBLOCKS


def test_openedx_language_detection_and_filters() -> None:
    assert _openedx_real_language("course_IT", "Italiano", "") == "it"
    assert _openedx_real_language("course-v1:UNED+BIMO_Parents004_IT+2024", "Il corso", "") == "it"
    assert _openedx_real_language("course_TUR", "Turkish", "") == "tr"
    assert _openedx_real_language("course_ES", "Curso de datos", "Español") == "es"
    assert _openedx_real_language("course_EN", "Data Science", "English") == "en"
    assert _openedx_real_language("DataSkills_ENG_005+2026-2027", "Data skills", "") == "en"
    assert _openedx_real_language("BIMO_Boards004_EN+2024", "Board program", "") == "en"
    assert _openedx_real_language(
        "VirtualFielTrips_DEN_Perm+2027", "Virtuelle Exkursion", ""
    ) == "de"
    assert _openedx_real_language(
        "UNED+TYEPRO+2021",
        "TEACH YOURSELF ENGLISH PRONUNCIATION",
        "",
    ) == "en"
    assert _openedx_real_language(
        "Educacion+FWM201+2022-01",
        "Educational Data Science",
        "This learning course covers data science fundamentals.",
    ) == "en"
    assert _openedx_real_language(
        "Marketing+Digital",
        "Marketing digital en redes sociales",
        "Buscar en Internet y gestionar una presencia profesional.",
    ) == "es"
    assert _openedx_real_language(
        "course-v1:edxorg+introduccion-a-sql-y-bases-de-datos-relacionales+v2",
        "Introducción a SQL y bases de datos relacionales",
        "",
    ) == "es"
    assert _openedx_real_language(
        "course-v1:edxorg+python-aprender-a-programar+v2",
        "Python: aprender a programar",
        "",
    ) == "es"
    assert _openedx_real_language(
        "course-v1:edxorg+buscar-en-internet+bi101x",
        "Buscar en Internet",
        "",
    ) == "es"
    assert _openedx_real_language(
        "course-v1:Textil+Refashionized_GR+2025-01",
        "Διαδικτυακό μάθημα Refashionized",
        "Ιστορία της Μόδας και Βιώσιμη Μόδα",
    ) == "el"


def test_openedx_description_cleans_style_and_institutional_preamble() -> None:
    raw = (
        "<style>p { text-align: justify; }</style>"
        "<script>alert('x')</script>"
        "<p>NOTA IMPORTANTE DEL MOOC: La Universitat Politècnica de València "
        "se ha incorporado al consorcio edx.org y ofrece este curso a cualquiera "
        "que tenga interés.</p>"
        "<p>Sobre este Curso</p>"
        "<p>Introducción a la moda sostenible y la economía circular.</p>"
    )
    cleaned = _openedx_clean_description(raw)
    assert "text-align" not in cleaned
    assert "NOTA IMPORTANTE DEL MOOC" not in cleaned
    assert "Sobre este Curso" not in cleaned
    assert "moda sostenible" in cleaned


def test_openedx_duration_access_and_description_access() -> None:
    assert _openedx_weeks("Duration 6 weeks") == 6
    assert _openedx_weeks("Duración 6 semanas") == 6
    assert _openedx_access_type(
        "Este curso no dispone de acreditaciones"
    ).value == "free_no_certificate"
    assert _openedx_access_type(
        "Puede matricularse gratis como oyente y obtener certificado verificable de pago"
    ).value == "free_audit_paid_certificate"
    assert _openedx_access_type(
        "Ofrecemos certificado gratuito"
    ).value == "free_with_certificate"
