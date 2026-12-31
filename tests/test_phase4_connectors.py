from __future__ import annotations

from pathlib import Path

import pytest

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


def test_aprende_cache_fingerprint_ignores_volatile_hit_counters(
    tmp_path,
    monkeypatch,
) -> None:
    from providers.aprende import AprendeProvider

    provider = AprendeProvider()
    fetch_calls = 0

    def fake_fetch(_crawler, course_id):
        nonlocal fetch_calls
        fetch_calls += 1
        return {"id": course_id, "description": "Descripción completa desde el endpoint de detalle."}

    monkeypatch.setattr(provider, "_fetch_detail", fake_fetch)
    rec_a = {"id": 153, "name": "Curso de Excel", "popularity": 10, "hitsCapacitate": 500}
    rec_b = {"id": 153, "name": "Curso de Excel", "popularity": 99, "hitsCapacitate": 845, "inscriptions": 1200}

    first = provider._cached_detail(object(), 153, rec_a, tmp_path)  # type: ignore[arg-type]
    second = provider._cached_detail(object(), 153, rec_b, tmp_path)  # type: ignore[arg-type]
    assert first == second
    assert fetch_calls == 1


def test_openedx_skips_disallowed_id_language_and_survives_isolated_500(monkeypatch) -> None:
    import json
    from types import SimpleNamespace

    import core.drivers as drv
    from core.exceptions import HTTPStatusError
    from core.manifest import ProviderDefinition

    requested_urls: list[str] = []

    class FakeOpenEdxCrawler:
        def __enter__(self) -> FakeOpenEdxCrawler:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def get(self, url: str, **kwargs: object) -> str:
            del kwargs
            requested_urls.append(url)
            if "page_size=100" in url:
                return json.dumps(
                    {
                        "results": [
                            {
                                "course_id": "course-v1:UPV+SkipItalian_IT+2026",
                                "name": "Corso di prova italiano",
                                "org": "UPV",
                                "start": "2026-01-10T00:00:00Z",
                            },
                            {
                                "course_id": "course-v1:UPV+Broken5G+2026",
                                "name": "5G Networks",
                                "org": "UPV",
                                "start": "2026-02-01T00:00:00Z",
                            },
                            *[
                                {
                                    "course_id": f"course-v1:UPV+Python{idx}_ES+2026",
                                    "name": f"Programación en Python {idx}",
                                    "org": "UPV",
                                    "start": "2026-03-01T00:00:00Z",
                                }
                                for idx in range(12)
                            ],
                        ],
                        "pagination": {"next": None},
                    }
                )
            if "Broken5G" in url:
                raise HTTPStatusError(500, url)
            return json.dumps(
                {
                    "overview": "<p>Curso práctico de programación en Python con certificado gratuito.</p>",
                    "short_description": "Aprende fundamentos de programación en Python, estructuras de datos y automatización práctica paso a paso.",
                    "effort": "20 hours",
                }
            )

    monkeypatch.setattr(drv, "Crawler", FakeOpenEdxCrawler)
    provider = ProviderDefinition.model_validate(
        {
            "id": "upvx",
            "name": "UPVx (Universitat Politècnica de València)",
            "base_url": "https://www.upvx.es",
            "allowed_hosts": ["www.upvx.es", "upvx.es"],
            "default_language": "es",
            "recommended_limit": 250,
            "requires_browser": False,
            "datacenter_waf_sensitive": False,
            "strategies": [{"driver": "openedx_courses_api"}],
        }
    )
    adapter = SimpleNamespace(url_error_count=0, enumeration_complete=False)
    courses = list(
        drv.run_driver(
            "openedx_courses_api",
            adapter,
            provider.base_url,
            provider,
            {"allowed_languages": ["es", "en"], "exclude_orgs": ["poc"]},
            limit=0,
        )
    )
    assert len(courses) == 12
    assert not any("SkipItalian_IT" in u for u in requested_urls)
    assert adapter.url_error_count == 1
    assert adapter.enumeration_complete is True


def test_netacad_extracts_graphql_attributes_and_excludes_language_picker_keywords() -> None:
    from providers.netacad import NetacadProvider

    metadata = {
        "getServiceBySlugCS": {
            "data": {
                "getServiceBySlugCS": {
                    "supportedLanguages": [
                        {"name": "es-XL"},
                        {"name": "한국어 (Korean)"},
                        {"name": "Bahasa Indonesia (Indonesian)"},
                    ],
                    "attributes": [
                        {
                            "groupName": "default_grp",
                            "attributes": {
                                "courseDuration": "70",
                                "courseLevel": "Intermediate",
                            },
                        }
                    ],
                    "marketingContents": [
                        {
                            "language": "es-XL",
                            "displayName": "Hacker ético",
                            "shortDescription": "Aprende seguridad ofensiva y evaluación de vulnerabilidades en redes empresariales.",
                        }
                    ],
                    "bundledTagTerms": [
                        {"displayName": "Pentesting"},
                        {"displayName": "Seguridad de redes"},
                    ],
                }
            }
        }
    }
    course = NetacadProvider._course_from_detail(
        "",
        "https://www.netacad.com/courses/ethical-hacker?courseLang=en-US",
        metadata,
    )
    assert course is not None
    assert course.time_required == "PT70H"
    assert course.educational_level == "Intermedio"
    assert all("Korean" not in kw and "Indonesian" not in kw for kw in (course.keywords or []))


def test_crawler_waits_courtesy_delay_once_across_redirect_hops(monkeypatch) -> None:
    import httpx
    import respx

    from core.crawler import Crawler

    wait_calls = 0

    def count_wait(self: Crawler, deadline: float | None = None) -> None:
        nonlocal wait_calls
        del self, deadline
        wait_calls += 1

    monkeypatch.setattr(Crawler, "_wait_for_courtesy_delay", count_wait)
    monkeypatch.setattr(Crawler, "_validate_safe_url", lambda *a, **kw: None)

    with respx.mock:
        respx.get("https://www.example.org/start").mock(
            return_value=httpx.Response(301, headers={"location": "https://example.org/final"})
        )
        respx.get("https://example.org/final").mock(
            return_value=httpx.Response(200, text="<html><body>ok</body></html>")
        )
        with Crawler(delay=1.0) as crawler:
            body = crawler.get(
                "https://www.example.org/start",
                allowed_hosts=["www.example.org", "example.org"],
            )
    assert "ok" in body
    assert wait_calls == 1


def test_evidence_based_access_and_paid_rejection_avoids_false_positives() -> None:
    from core.extractor import detect_access_type
    from core.parser import CoursehoodGate
    from schemas.models import AccessType

    defaults = {
        "provider": "Test Academy",
        "in_language": "es",
        "access_type": AccessType.free_with_certificate,
        "is_accessible_for_free": True,
    }
    params = {"url_include": [r"^https://courses\.example/course/"]}

    cog_html = """<html lang="en"><head>
    <script type="application/ld+json">{
      "@context": "https://schema.org", "@type": "Course",
      "name": "Python for Data Science",
      "description": "Learn Python fundamentals, data structures, pandas and scientific computing step by step.",
      "offers": {"@type": "Offer", "price": "Free"}
    }</script></head><body>
    <aside>Try IBM Bob free for 30 days</aside>
    <main><h1>Python for Data Science</h1>
    <dl><dt>Certificate</dt><dd>No Certificate Offered</dd></dl></main></body></html>"""
    cog_res = CoursehoodGate.parse_page(
        cog_html,
        "https://courses.example/course/python-ds",
        defaults,
        params,
        allow_dom_fallback=True,
    )
    assert cog_res is not None
    assert cog_res[0].access_type is AccessType.free_no_certificate

    paid_html = """<html lang="es"><body><main>
    <h1>Gestión avanzada de proyectos</h1>
    <p>Este programa formativo desarrolla competencias en planificación, riesgos, adquisiciones y control presupuestario.</p>
    <ul><li><strong>Costo:</strong> US$ 250</li><li><strong>Duración:</strong> 40 horas</li></ul>
    </main></body></html>"""
    paid_res = CoursehoodGate.parse_page(
        paid_html,
        "https://courses.example/course/paid-pm",
        defaults,
        params,
        allow_dom_fallback=True,
    )
    assert paid_res is None

    assert (
        detect_access_type(
            "Pondrás fecha al pago de tus deudas y al finalizar obtendrás un certificado."
        )
        is AccessType.free_with_certificate
    )
    assert (
        detect_access_type(
            "Aprende sin costo desde casa y obtén un certificado al finalizar."
        )
        is AccessType.free_with_certificate
    )
    assert (
        detect_access_type(
            "El diploma de este curso no es una acreditación de Microsoft. Incluye certificado."
        )
        is AccessType.free_with_certificate
    )
    assert (
        detect_access_type("Domina paid media en redes sociales con certificado gratuito.")
        is AccessType.free_with_certificate
    )
    from core.extractor import enrich_course_candidate_from_html

    eff_en = enrich_course_candidate_from_html(
        {"name": "Data Analysis with Python", "url": "https://courses.example/c/da"},
        "<html><body><main><dl><dt>Estimated Effort</dt><dd>18 Hours</dd></dl></main></body></html>",
        "https://courses.example/c/da",
    )
    eff_es = enrich_course_candidate_from_html(
        {"name": "IA Generativa en Gestión Pública", "url": "https://courses.example/c/ia"},
        "<html><body><main><p><strong>Esfuerzo requerido:</strong> 5 hrs</p></main></body></html>",
        "https://courses.example/c/ia",
    )
    assert eff_en.get("time_required") == "PT18H"
    assert eff_es.get("time_required") == "PT5H"


def test_openedx_rescues_upvx_institutional_overview_hours_and_subject_tags() -> None:
    from core.drivers import (
        _openedx_access_type,
        _openedx_clean_description,
        _openedx_extract_hours,
        _openedx_extract_short_meta,
    )
    from schemas.models import AccessType

    short_clean, subj = _openedx_extract_short_meta(
        "MOOC. 10 semanas. 50 horas equivalentes. Ver detalles del curso.##Lenguajes y Sistemas Informáticos%%Español"
    )
    assert short_clean == ""
    assert subj == "Lenguajes y Sistemas Informáticos"
    assert (
        _openedx_extract_hours(
            "MOOC. 5 semanas. 25 horas equivalentes. Ver detalles del curso.", ""
        )
        == "PT25H"
    )

    upvx_html = (
        "<p>NOTA IMPORTANTE La Universitat Politècnica de València se ha incorporado "
        "como miembro al consorcio edx.org, la plataforma de MOOC más prestigiosa. "
        "Por ello está edición de cursos de upvx será en edx.org.</p>"
        "<p>En este curso aprenderás álgebra matricial, sistemas de ecuaciones lineales "
        "y espacios vectoriales aplicados a la ingeniería.</p>"
    )
    cleaned = _openedx_clean_description(upvx_html)
    assert "NOTA IMPORTANTE" not in cleaned
    assert "álgebra matricial" in cleaned
    pure_redirect = (
        "<h3>NOTA IMPORTANTE</h3>"
        "<p>La Universitat Politècnica de València se ha incorporado como miembro al consorcio edx.org.</p>"
        "<p>Sí vuelves a acceder usando este enlace no verás este mensaje y serás redirigido directamente al curso en edx.org</p>"
    )
    assert _openedx_clean_description(pure_redirect) == ""
    assert (
        _openedx_access_type(upvx_html, course_id="course-v1:edxorg+algebra+v2")
        is AccessType.free_audit_paid_certificate
    )
    assert (
        _openedx_access_type(
            "Curso abierto de derecho civil valenciano con certificado gratuito.",
            course_id="course-v1:DerechoCivil+foral+2025",
        )
        is AccessType.free_with_certificate
    )


def test_netacad_strips_modality_banner_and_rejects_paid_graphql_service() -> None:
    from providers.netacad import NetacadProvider
    from schemas.models import AccessType

    free_no_cert_meta = {
        "getServiceBySlugCS": {
            "data": {
                "getServiceBySlugCS": {
                    "attributes": [
                        {
                            "groupName": "default_grp",
                            "attributes": {
                                "price": "0",
                                "hasCertificate": "false",
                                "courseDuration": "12",
                            },
                        }
                    ],
                    "bundledTagTerms": [
                        {"displayName": "Bahasa Indonesia (Indonesian)", "tagTypeName": "Course Language"},
                        {"displayName": "Seguridad ofensiva", "tagTypeName": "Skills"},
                    ],
                    "marketingContents": [
                        {
                            "language": "es-XL",
                            "displayName": "Hacker ético",
                            "blocks": [
                                {
                                    "name": "description",
                                    "value": (
                                        "<p>Versión dirigida por un instructor Aprenda de un educador "
                                        "para enriquecer y personalizar su experiencia de aprendizaje.</p>"
                                        "<p>El panorama digital evoluciona rápidamente y requiere defensa activa.</p>"
                                    ),
                                }
                            ],
                        }
                    ],
                }
            }
        }
    }
    course = NetacadProvider._course_from_detail(
        "",
        "https://www.netacad.com/courses/ethical-hacker",
        free_no_cert_meta,
    )
    assert course is not None
    assert not (course.description or "").startswith("Versión dirigida")
    assert "panorama digital" in (course.description or "")
    assert course.access_type is AccessType.free_no_certificate
    assert "Seguridad ofensiva" in (course.keywords or [])
    assert all("Indonesian" not in kw for kw in (course.keywords or []))

    paid_meta = {
        "getServiceBySlugCS": {
            "data": {
                "getServiceBySlugCS": {
                    "attributes": [
                        {"groupName": "default_grp", "attributes": {"price": "199"}}
                    ],
                    "marketingContents": [
                        {
                            "language": "es-XL",
                            "displayName": "Curso de pago",
                            "shortDescription": "Descripción suficientemente larga de un curso comercial de pago.",
                        }
                    ],
                }
            }
        }
    }
    assert (
        NetacadProvider._course_from_detail(
            "", "https://www.netacad.com/courses/paid-course", paid_meta
        )
        is None
    )


def test_cognitiveclass_duration_rescued_from_jsonld_and_p_siblings() -> None:
    from core.extractor import enrich_course_candidate_from_html

    jld_html = """<html lang="en"><head>
    <script type="application/ld+json">{
      "@context": "http://schema.org", "@type": "VideoObject", "duration": "PT2M"
    }</script>
    <script type="application/ld+json">{
      "@context": "http://schema.org", "@type": "Course",
      "name": "SQL and Relational Databases 101", "duration": "15 hours"
    }</script></head><body><main><h1>SQL and Relational Databases 101</h1></main></body></html>"""
    res_jld = enrich_course_candidate_from_html(
        {"name": "SQL and Relational Databases 101", "url": "https://courses.example/sql"},
        jld_html,
        "https://courses.example/sql",
    )
    assert res_jld.get("time_required") == "PT15H"

    dom_html = """<html lang="en"><body><main><div id="effort">
    <p class="label"><svg></svg> Estimated Effort</p><p class="val">6 Hours</p>
    </div></main></body></html>"""
    res_dom = enrich_course_candidate_from_html(
        {"name": "Introduction to Cloud", "url": "https://courses.example/cloud"},
        dom_html,
        "https://courses.example/cloud",
    )
    assert res_dom.get("time_required") == "PT6H"


def test_openedx_enrollment_modes_effort_units_and_english_banners() -> None:
    from core.drivers import (
        _openedx_classify_enrollment_modes,
        _openedx_clean_description,
        _openedx_explicit_access_type,
        _openedx_extract_hours,
        _openedx_normalize_effort,
    )
    from schemas.models import AccessType

    assert _openedx_explicit_access_type("Curso introductorio de física general.") is None
    assert _openedx_classify_enrollment_modes(
        {"course_modes": [{"slug": "audit", "min_price": 0}, {"slug": "verified", "min_price": 20}]}
    ) == (True, AccessType.free_audit_paid_certificate)
    assert _openedx_classify_enrollment_modes(
        {"course_modes": [{"slug": "audit", "min_price": 0}, {"slug": "honor", "min_price": 0}]}
    ) == (True, AccessType.free_no_certificate)
    assert _openedx_classify_enrollment_modes(
        {"course_modes": [{"slug": "verified", "min_price": 99}]}
    ) == (False, None)

    assert _openedx_normalize_effort("4", "", None) == "PT4H"
    assert _openedx_normalize_effort("05:00", "", None) == "PT5H"
    assert (
        _openedx_normalize_effort("3 hores a la setmana", "Durada: 5 setmanes", None)
        == "PT15H"
    )
    assert (
        _openedx_extract_hours(
            None, "Duration Number of weeks: 4 Hours per week: 2 Context and overview"
        )
        == "PT8H"
    )

    en_banner = (
        "<p>IMPORTANT INFORMATION Universitat Politècnica de València has become a member "
        "of the edX consortium. Therefore this edition of upvx courses will be on edx.org.</p>"
        "<p>This course covers linear control systems, stability analysis and PID controllers.</p>"
    )
    cleaned_en = _openedx_clean_description(en_banner)
    assert "IMPORTANT INFORMATION" not in cleaned_en
    assert "PID controllers" in cleaned_en


def test_aprende_rejects_coming_soon_and_dummy_items() -> None:
    import pytest

    from providers.aprende import AprendeProvider

    with pytest.raises(ValueError):
        AprendeProvider._detect_aprende_access({"name": "Constructor de paz", "comingSoon": True})
    with pytest.raises(ValueError):
        AprendeProvider._detect_aprende_access({"name": "DummySS", "active": True})


def test_phase5_moodle_clone_title_valencian_no_cert_and_upvx_noise() -> None:
    from core.drivers import (
        _openedx_clean_description,
        _openedx_explicit_access_type,
        _openedx_strip_leading_heading,
    )
    from core.quality import is_placeholder_course_title
    from schemas.models import AccessType

    assert is_placeholder_course_title("NDAS 7 copia 2") is True
    assert is_placeholder_course_title("Course Template copy 1") is True
    assert (
        is_placeholder_course_title(
            "AZ-104: Supervisión y copia de seguridad de recursos"
        )
        is False
    )

    valencian_ov = (
        "En el marc de la institució sense ànim de lucre edx.org de la qual la UPV "
        "forma part, es va decidir que no s’emetrien certificats gratuïts."
    )
    assert (
        _openedx_explicit_access_type(
            valencian_ov,
            course_id="course-v1:LinguisticaGeneral+valenciab2+2026-01",
        )
        == AccessType.free_no_certificate
    )

    assert (
        _openedx_clean_description(
            "<p>To go to the course press the button located in the upper part of "
            "this page. If you already have an account in the MOOC platform upvx.es "
            "you will have to make a new one in edx.org.</p>"
        )
        == ""
    )
    assert (
        _openedx_clean_description(
            "<p>Include your long course description here. The long course "
            "description should contain 150-400 words.</p><p>Requirements</p>"
            "<p>Staff Member #1</p>"
        )
        == ""
    )
    cleaned_java = _openedx_clean_description(
        "<p>Este curso está en modo continuo (self-paced), puedes empezar hoy. "
        "También implica que, al ser el periodo de tiempo mucho más disperso el "
        "soporte en foros será menor. DESCRIPCIÓN DEL MOOC En este curso se da un "
        "breve repaso a Java.</p>"
    )
    assert "También implica que" not in cleaned_java
    assert "DESCRIPCIÓN DEL MOOC" not in cleaned_java
    assert cleaned_java.startswith("En este curso se da un breve repaso a Java")

    stripped_val = _openedx_strip_leading_heading(
        "Duración 8 setmanes. Acerca de este curso En aquest curs es tracten aspectes."
    )
    assert stripped_val.startswith("En aquest curs es tracten aspectes.")


def test_phase5_cognitiveclass_standalone_level_badge_fallback() -> None:
    from core.extractor import enrich_course_candidate_from_html

    badge_html = """<html lang="en"><body><main>
    <h1>Introduction to Deep Learning</h1>
    <div class="flex flex-row justify-between items-center">
      <span class="inline-flex py-0.5 px-2 rounded">Beginner</span>
      <a href="/paths/dl">Learning Path</a>
    </div>
    <p>Learn neural networks, backpropagation, and deep architectures.</p>
    </main></body></html>"""
    enriched = enrich_course_candidate_from_html(
        {
            "name": "Introduction to Deep Learning",
            "url": "https://courses.example/dl",
        },
        badge_html,
        "https://courses.example/dl",
    )
    assert enriched.get("educational_level") is not None


def test_phase51_hero_header_level_badge_and_acronym_category_rescue() -> None:
    from core.extractor import enrich_course_candidate_from_html

    hero_header_html = """<html lang="en"><body>
    <header class="course-hero">
      <h1>Introduction to Deep Learning</h1>
      <div class="flex flex-row justify-between items-center">
        <span class="inline-flex py-0.5 px-2 rounded">Beginner</span>
        <a href="/paths/dl">Learning Path</a>
      </div>
    </header>
    <main>
      <p>Learn neural networks, backpropagation, and deep architectures in Python.</p>
      <div class="related-card"><span class="rounded">Intermediate</span></div>
    </main></body></html>"""
    res = enrich_course_candidate_from_html(
        {
            "name": "Introduction to Deep Learning",
            "url": "https://courses.example/dl",
        },
        hero_header_html,
        "https://courses.example/dl",
    )
    assert res.get("educational_level") == "Principiante"

    esps_html = """<html lang="en"><body><main>
    <h1>ESPS 4</h1>
    <p>At the Inter-American Development Bank, this course covers the Environmental
    and Social Policy Framework, environmental safeguards, and community health and
    safety standards across Latin America and the Caribbean.</p>
    </main></body></html>"""
    esps_res = enrich_course_candidate_from_html(
        {"name": "ESPS 4", "url": "https://courses.example/esps4"},
        esps_html,
        "https://courses.example/esps4",
    )
    assert (
        esps_res.get("category")
        == "Sostenibilidad, Medio Ambiente y Agroalimentación"
    )


def test_phase52_consortium_acronym_guard_and_cc_badge() -> None:
    from core.drivers import _openedx_extract_hours, _openedx_strip_leading_heading
    from core.extractor import (
        enrich_course_candidate_from_html,
        strip_consortium_attribution_for_category,
    )

    niccolla_text = (
        "This MOOC is based on the NICCoLLa Strategic Partnership Project, "
        "coordinated by Avans University of Applied Sciences in Breda "
        "(The Netherlands), Universitat Politècnica de València (Campus of Alcoi), "
        "LAB University of Applied Sciences (Finland), and Instituto Pedro Nunes "
        "(Coimbra, Portugal). What will you learn?"
    )
    assert strip_consortium_attribution_for_category(niccolla_text) == ""
    nic_cleaned = _openedx_strip_leading_heading(
        f"Duration 6 weeks Description of the MOOC {niccolla_text}"
    )
    assert not nic_cleaned.endswith("What will you learn?")

    energy_raw = (
        "Duration Number of weeks: 5 Hours per week: 2 Learning objectives "
        "On the completion of the micro-credential, participants should be able "
        "to understand the concept and implications of local energy communities."
    )
    assert _openedx_extract_hours(None, energy_raw) == "PT10H"
    assert _openedx_strip_leading_heading(energy_raw).startswith(
        "On the completion of the micro-credential"
    )

    cc_real_dom = """<html lang="en"><body>
    <main id="content" class="content-wrapper flex-grow">
      <section><div><h1>Deep Learning Fundamentals</h1></div></section>
      <section>
        <div class="max-w-7xl mx-auto"><div class="flow-root">
          <ul class="-mb-4"><li class="group"><div class="relative pb-8">
            <a class="mb-6 md:grid-cols-8" href="/paths/deep-learning">
              <div class="col-span-6">
                <div class="flex flex-row justify-between items-center">
                  <span class="inline-flex py-0.5 px-2 rounded">Beginner</span>
                  <span>Learning Path</span>
                </div>
              </div>
            </a>
          </div></li></ul>
        </div></div>
      </section>
    </main></body></html>"""
    cc_url = "https://cognitiveclass.ai/courses/introduction-deep-learning"
    cc_enr = enrich_course_candidate_from_html(
        {"name": "Deep Learning Fundamentals", "url": cc_url},
        cc_real_dom,
        cc_url,
    )
    assert cc_enr.get("educational_level") == "Principiante"

    conflicting_adv = enrich_course_candidate_from_html(
        {
            "name": "Advanced Deep Learning Architectures",
            "url": "https://cognitiveclass.ai/courses/advanced-dl",
        },
        cc_real_dom,
        "https://cognitiveclass.ai/courses/advanced-dl",
    )
    assert conflicting_adv.get("educational_level") is None


def test_phase53_slr_prisma_category_niccolla_syllabus_and_openedx_en_lang() -> None:
    from core.drivers import (
        _openedx_clean_description,
        _openedx_real_language,
        _openedx_strip_leading_heading,
    )
    from core.extractor import strip_consortium_attribution_for_category
    from schemas.models import resolve_category

    assert (
        resolve_category(
            title=(
                "Cribado en Revisiones Sistemáticas de Literatura con IA y "
                "metodología PRISMA, más allá del ChatGPT"
            )
        )
        == "Ciencia de Datos e Inteligencia Artificial"
    )
    assert (
        resolve_category(title="Introducción a la Literatura Contemporánea")
        == "Artes, Diseño y Humanidades"
    )

    assert (
        _openedx_clean_description(
            "<p>If you use again this link you will be redirected and go "
            "directly to the course in edx.org and you will not see this "
            "message.</p>"
        )
        == ""
    )

    nic_html = (
        '<section class="info"><h2>Duration</h2><p>6 weeks</p>'
        "<h2>Description of the MOOC</h2>"
        "<p>This MOOC is based on the NICCoLLa Strategic Partnership Project, "
        "coordinated by Avans University of Applied Sciences in Breda "
        "(The Netherlands) and Universitat Politècnica de València.</p></section>"
        '<section class="about"><h2>What will you learn?</h2>'
        "<p>In the context of this MOOC you will be introduced into:</p>"
        "<ul><li>The main technological advances with high impact in the "
        "social and healthcare sectors.</li>"
        "<li>Legal, ethical and moral dilemmas of working with T&amp;I in "
        "the H&amp;W sector.</li></ul></section>"
        '<section class="course-staff"><h2>Course staff</h2>'
        "<p>Coordinator of Criminal Justice and Mechanical Engineering.</p>"
        "</section>"
    )
    cleaned_nic = _openedx_strip_leading_heading(
        _openedx_clean_description(nic_html)
    )
    assert cleaned_nic.startswith(
        "In the context of this MOOC you will be introduced into:"
    )
    assert "Criminal Justice" not in cleaned_nic
    topical_nic = strip_consortium_attribution_for_category(cleaned_nic[:1000])
    assert (
        resolve_category(title="NICCoLLa", keywords=[topical_nic])
        == "Salud y Bienestar"
    )

    assert (
        _openedx_real_language("course-v1:UPV+niccolla+2022", "NICCoLLa", nic_html)
        == "en"
    )
    assert (
        _openedx_real_language(
            "course-v1:UPV+capif+2023",
            "EVOLVED-5G Common API Framework (CAPIF)",
            "5G network applications can communicate with the 5G network core "
            "via CAPIF. This communication is crucial for the industry.",
        )
        == "en"
    )
    assert (
        _openedx_real_language(
            "course-v1:edxorg+bsp101x",
            "Basic Spanish 1: Getting Started",
            "",
        )
        == "en"
    )
    assert (
        _openedx_real_language(
            "course-v1:edxorg+arm101x",
            "Fundamentos de sistemas embebidos con Arm: Primeros pasos",
            "",
        )
        == "es"
    )


def test_phase54_aprende_early_filter_cc_badges_openedx_stubs_and_taxonomy(
    monkeypatch,
    tmp_path,
) -> None:
    import httpx
    import respx

    from config import config
    from core.drivers import _openedx_clean_description, _openedx_extract_short_meta
    from core.extractor import (
        detect_access_type_from_html,
        enrich_course_candidate_from_html,
    )
    from providers.aprende import AprendeProvider
    from schemas.models import AccessType, get_vocab_map, resolve_category

    get_vocab_map.cache_clear()

    # 1. Aprende: comingSoon y hide NO deben disparar peticiones HTTP de detalle
    monkeypatch.setattr(config, "COURTESY_DELAY", 0.0)
    cat_u = "https://besvc.capacitateparaelempleo.org/api/Courses?platformId=2"
    hid_u = "https://besvc.capacitateparaelempleo.org/api/Courses/501?platformId=2"
    soon_u = "https://besvc.capacitateparaelempleo.org/api/Courses/502?platformId=2"
    act_u = "https://besvc.capacitateparaelempleo.org/api/Courses/503?platformId=2"
    payload = [
        {"id": 501, "name": "Vendedor antiguo", "hide": True, "active": True, "description": None},
        {"id": 502, "name": "Constructor de paz", "comingSoon": True, "active": True, "description": None},
        {
            "id": 503,
            "name": "Impulsa tus ventas con IA",
            "hide": False,
            "comingSoon": False,
            "active": True,
            "sector": {"name": "Comercio"},
            "description": None,
        },
    ]
    with respx.mock:
        respx.get(cat_u).mock(return_value=httpx.Response(200, json=payload))
        r_hid = respx.get(hid_u).mock(return_value=httpx.Response(200, json={"id": 501}))
        r_soon = respx.get(soon_u).mock(return_value=httpx.Response(200, json={"id": 502}))
        r_act = respx.get(act_u).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": 503,
                    "name": "Impulsa tus ventas con IA",
                    "description": "Aplica herramientas de inteligencia artificial para ventas.",
                },
            )
        )
        emitted = list(
            AprendeProvider().scrape(AprendeProvider.default_url, cache_dir=str(tmp_path))
        )
    assert [c.name for c in emitted] == ["Impulsa tus ventas con IA"]
    assert r_hid.call_count == 0
    assert r_soon.call_count == 0
    assert r_act.call_count == 1

    # 2. Course Badge: No Certificate Offered + IBM Course Badge => free_with_certificate
    cc_badge_html = """<html lang="en"><body><main>
      <h1>z/OS Networking Security Foundations</h1>
      <div id="certificate"><p>Certificate</p><p class="mt-2">No Certificate Offered</p></div>
      <p>Earn a badge after successful course completion and passing the badge quiz.</p>
    </main></body></html>"""
    assert detect_access_type_from_html(cc_badge_html) is AccessType.free_with_certificate

    cc_lp_only_html = """<html lang="en"><body><main>
      <h1>Accelerating Deep Learning with GPUs</h1>
      <div id="certificate"><p>Certificate</p><p class="mt-2">No Certificate Offered</p></div>
      <p>Part of the Learning Path Deep Learning Badge track.</p>
    </main></body></html>"""
    assert detect_access_type_from_html(cc_lp_only_html) is AccessType.free_no_certificate

    # 3. Nivel: curso especializado sin cue introductorio no hereda Beginner de Learning Path
    hadoop_dom = """<html lang="en"><body><main id="content">
      <section><div><h1>Moving Data into Hadoop</h1></div></section>
      <section><ul><li><a href="/paths/big-data"><div>
        <span class="inline-flex rounded">Beginner</span><span>Learning Path</span>
      </div></a></li></ul></section>
    </main></body></html>"""
    enr_hadoop = enrich_course_candidate_from_html(
        {"name": "Moving Data into Hadoop", "url": "https://courses.example/courses/hadoop"},
        hadoop_dom,
        "https://courses.example/courses/hadoop",
    )
    assert enr_hadoop.get("educational_level") is None

    # 4. Open edX: avisos self-paced y stubs con 'See details of the course'
    assert (
        _openedx_clean_description(
            "<p>This course is currently in self-paced mode. This means you can start it "
            "whenever you want and follow it at your own pace until the course ends.</p>"
        )
        == ""
    )
    assert _openedx_extract_short_meta(
        "MOOC. 6 weeks. See details of the course.##Info"
    ) == ("", "Info")
    assert _openedx_extract_short_meta(
        "MOOC. 5 semanas. 15 horas equivalentes.. Ver detalles del curso. No ofrece certificado en edX."
    ) == ("", None)

    # 5. Taxonomia: los 18 casos de regresion detectados en produccion
    expected_categories = {
        "Intermediate use of verbs in business": "Idiomas",
        "Inglés para Entrevistas y Networking": "Idiomas",
        "Applying common expressions": "Idiomas",
        "Aprende a gestionar tu tiempo": "Desarrollo Personal y Habilidades Transversales",
        "Escritura Efectiva y Persuasiva": "Desarrollo Personal y Habilidades Transversales",
        "Fundamentos de Marketing Automation": "Marketing Digital y Comercio Electrónico",
        "Reactive Architecture: Reactive Microservices": "Programación y Desarrollo de Software",
        "z/Architecture Assembler Language. Part 1: The Basics": "Programación y Desarrollo de Software",
        "Building AI Powered Chatbots Without Programming": "Ciencia de Datos e Inteligencia Artificial",
        "Data Visualization with Python": "Ciencia de Datos e Inteligencia Artificial",
        "watsonx Orchestrate: Automating Business with Agentic AI": "Ciencia de Datos e Inteligencia Artificial",
        "Seguridad de Terminales": "Redes, Cloud y Ciberseguridad",
        "Administración de Amenazas Cibernéticas": "Redes, Cloud y Ciberseguridad",
        "Examen de amenazas basadas en ransomware y extorsión": "Redes, Cloud y Ciberseguridad",
        "AZ-305: Diseño de soluciones de almacenamiento de datos": "Redes, Cloud y Ciberseguridad",
        "AZ-400: Implementación de comentarios continuos": "Redes, Cloud y Ciberseguridad",
        "Prepárate para enseñar SC-400: Administrador de Protección de la Información de Microsoft": "Redes, Cloud y Ciberseguridad",
        "Diseño del Aprendizaje en el Siglo XXI": "Educación y Pedagogía",
    }
    for title_str, exp_cat in expected_categories.items():
        assert resolve_category(title=title_str) == exp_cat, f"Fallo en {title_str!r}"


def test_phase55_coursehood_gate_structured_badge_rescue_and_origin_badge_cache(
    monkeypatch,
    tmp_path,
) -> None:
    import core.drivers as drv
    from core.parser import CoursehoodGate, Parser
    from schemas.models import AccessType

    defaults = {
        "provider": "Example Academy",
        "in_language": "en",
        "access_type": AccessType.free_with_certificate,
    }
    params = {"url_include": [r"/courses/"]}

    # 1. JSON-LD "No Certificate Offered" + evidencia explicita de Course Badge en el cuerpo
    zos_html = """<!doctype html><html lang="en"><head>
    <script type="application/ld+json">{
      "@context": "https://schema.org",
      "@type": "Course",
      "name": "z/OS Networking Security Foundations",
      "url": "https://courses.example/courses/z-os-networking-security",
      "description": "Learn mainframe networking security, TLS encryption, and RACF policies on z/OS.",
      "educationalCredentialAwarded": "No Certificate Offered",
      "isAccessibleForFree": true
    }</script></head><body><main>
      <h1>z/OS Networking Security Foundations</h1>
      <div id="certificate"><p>Certificate</p><p class="mt-2">No Certificate Offered</p></div>
      <div id="course_code"><p>Course Code</p><p class="mt-2">MF0202EN</p></div>
      <p>Earn a badge after successful course completion and passing the badge assessment quiz.</p>
    </main></body></html>"""

    parsed_zos = CoursehoodGate.parse_page(
        zos_html,
        "https://courses.example/courses/z-os-networking-security",
        defaults,
        params,
        allow_dom_fallback=True,
    )
    assert parsed_zos is not None
    assert parsed_zos[1] == "structured"
    assert parsed_zos[0].access_type is AccessType.free_with_certificate

    direct_zos = Parser.parse_course_page(
        zos_html,
        "https://courses.example/courses/z-os-networking-security",
        defaults=defaults,
    )
    assert direct_zos is not None
    assert direct_zos.access_type is AccessType.free_with_certificate

    # 2. JSON-LD "No Certificate Offered" + rescate por badge_index (Course Code y JSON-LD canonical slug)
    da_html = """<!doctype html><html lang="en"><head>
    <script type="application/ld+json">{
      "@context": "https://schema.org",
      "@type": "Course",
      "name": "Data Analysis with Python",
      "url": "https://courses.example/courses/data-analysis-python",
      "description": "Analyze datasets in Python using NumPy, Pandas, SciPy, and scikit-learn pipelines.",
      "educationalCredentialAwarded": "No Certificate Offered",
      "isAccessibleForFree": true
    }</script></head><body><main>
      <h1>Data Analysis with Python</h1>
      <div id="certificate"><p>Certificate</p><p class="mt-2">No Certificate Offered</p></div>
      <div id="course_code"><p>Course Code</p><p class="mt-2">DA0101EN</p></div>
      <p>Analyze datasets in Python using NumPy, Pandas, SciPy, and scikit-learn pipelines.</p>
    </main></body></html>"""

    res_by_code = CoursehoodGate.parse_page(
        da_html,
        "https://courses.example/courses/course-v1:Example+DA0101EN+v3",
        defaults,
        params,
        allow_dom_fallback=True,
        badge_index=(set(), {"DA0101EN"}),
    )
    assert res_by_code is not None
    assert res_by_code[0].access_type is AccessType.free_with_certificate

    res_by_jsonld_slug = CoursehoodGate.parse_page(
        da_html,
        "https://courses.example/courses/course-v1:Example+OTHER999+v3",
        defaults,
        params,
        allow_dom_fallback=True,
        badge_index=({"data-analysis-python"}, set()),
    )
    assert res_by_jsonld_slug is not None
    assert res_by_jsonld_slug[0].access_type is AccessType.free_with_certificate

    res_no_badge = CoursehoodGate.parse_page(
        da_html,
        "https://courses.example/courses/introduction-to-agentic-ai",
        defaults,
        params,
        allow_dom_fallback=True,
        badge_index=({"other-course"}, {"OTHER01"}),
    )
    assert res_no_badge is not None
    assert res_no_badge[0].access_type is AccessType.free_no_certificate

    # 3. Cache persistente de _load_origin_badge_index aislada en subdirectorio origin_badges/
    pages = {
        "https://courses.example/badges": (
            '<html><body><a href="/badges/data-analysis-badge">Badge</a></body></html>'
        ),
        "https://courses.example/badges?page=2": "<html><body></body></html>",
        "https://courses.example/badges/data-analysis-badge": (
            '<html><body><a href="/courses/data-analysis-python-2">Course</a></body></html>'
        ),
        "https://courses.example/courses/data-analysis-python-2": da_html,
    }
    calls: list[str] = []

    class FakeCrawler:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            pass

        def get(self, target_url: str, **kwargs) -> str:
            calls.append(target_url)
            return pages.get(target_url, "<html><body></body></html>")

    monkeypatch.setattr(drv, "Crawler", FakeCrawler)
    slugs_1, codes_1 = drv._load_origin_badge_index(
        "https://courses.example",
        ("courses.example",),
        cache_dir=tmp_path,
    )
    assert "data-analysis-python-2" in slugs_1
    assert "data-analysis-python" in slugs_1
    assert "DA0101EN" in codes_1
    assert list(tmp_path.glob("*.json")) == []
    assert len(list((tmp_path / "origin_badges").glob("badges-*.json"))) == 1
    first_call_count = len(calls)
    assert first_call_count >= 3

    slugs_2, codes_2 = drv._load_origin_badge_index(
        "https://courses.example",
        ("courses.example",),
        cache_dir=tmp_path,
    )
    assert (slugs_2, codes_2) == (slugs_1, codes_1)
    assert len(calls) == first_call_count


def test_phase56_netacad_graphql_cache_aprende_greetings_same_origin_badges_uned_and_taxonomy(
    monkeypatch,
    tmp_path,
) -> None:
    from core.drivers import (
        _openedx_clean_description,
        _openedx_should_prefer_overview,
    )
    from core.parser import CoursehoodGate
    from providers.aprende import _clean_aprende_description
    from providers.netacad import NetacadProvider
    from schemas.models import AccessType, Course, get_vocab_map, resolve_category

    get_vocab_map.cache_clear()

    # 1. NetAcad: cache persistente GraphQL aislada en subdirectorio e invalidada si cambia la card
    gql_calls: list[str] = []

    def fake_fetch(slug: str, language: str = "es-XL", locale=None, *, client=None) -> dict:
        gql_calls.append(slug)
        return {"getServiceBySlugCS": {"data": {"getServiceBySlugCS": {"id": "svc-1", "slug": slug}}}}

    monkeypatch.setattr(NetacadProvider, "_fetch_structured_metadata", classmethod(lambda cls, s, **kw: fake_fetch(s, **kw)))
    card_v1 = Course(
        name="Fundamentos de Python 1",
        url="https://www.netacad.com/es/courses/python-essentials-1?courseLang=es-XL",
        description="Aprende los conceptos fundamentales de la programación en Python desde cero.",
        provider="Cisco Networking Academy",
        time_required="PT30H",
        educational_level="Principiante",
        in_language="es",
        access_type=AccessType.free_with_certificate,
    )
    sub_cache = tmp_path / "netacad_graphql"
    m1 = NetacadProvider._cached_structured_metadata("python-essentials-1", card=card_v1, cache_root=sub_cache)
    m2 = NetacadProvider._cached_structured_metadata("python-essentials-1", card=card_v1, cache_root=sub_cache)
    assert m1 == m2
    assert gql_calls == ["python-essentials-1"]
    assert list(tmp_path.glob("*.json")) == []
    assert len(list(sub_cache.glob("netacad-python-essentials-1-*.json"))) == 1

    card_v2 = card_v1.model_copy(update={"time_required": "PT35H"})
    NetacadProvider._cached_structured_metadata("python-essentials-1", card=card_v2, cache_root=sub_cache)
    assert len(gql_calls) == 2
    assert len(list(sub_cache.glob("netacad-python-essentials-1-*.json"))) == 1

    # 2. Same-origin guard en enlaces /badges/<slug>: enlace externo legado NO infla credencial (#3498)
    zk_html = """<!doctype html><html lang="en"><head>
    <script type="application/ld+json">{
      "@context": "https://schema.org", "@type": "Course",
      "name": "Developing Distributed Applications Using ZooKeeper",
      "url": "https://courses.example/courses/developing-distributed-applications-using-zookeeper",
      "description": "Coordinate distributed systems reliably using Apache ZooKeeper ensembles.",
      "educationalCredentialAwarded": "No Certificate Offered",
      "isAccessibleForFree": true
    }</script></head><body><main>
      <h1>Developing Distributed Applications Using ZooKeeper</h1>
      <div id="certificate"><p>Certificate</p><p>No Certificate Offered</p></div>
      <p>Historical track reference: <a href="http://external-legacy.example/badges/big-data-admin/">Legacy Badge</a>.</p>
    </main></body></html>"""
    defaults = {"provider": "Example Academy", "in_language": "en", "access_type": AccessType.free_with_certificate}
    parsed_zk = CoursehoodGate.parse_page(
        zk_html,
        "https://courses.example/courses/developing-distributed-applications-using-zookeeper",
        defaults,
        {"url_include": [r"/courses/"]},
        allow_dom_fallback=True,
    )
    assert parsed_zk is not None
    assert parsed_zk[0].access_type is AccessType.free_no_certificate

    # 3. Aprende: saludos iniciales/finales extendidos y stubs vacios
    assert _clean_aprende_description("¡Bienvenido!") is None
    assert _clean_aprende_description("¡Bienvenido al curso de jefe de mantenimiento!") is None
    assert _clean_aprende_description("¡Bienvenido/a al curso Disciplina en el trabajo!") is None
    assert (
        _clean_aprende_description(
            "Bienvenido,en esta capacitación adquirirás herramientas tecnológicas. ¡Exito en tu capacitación!"
        )
        == "En esta capacitación adquirirás herramientas tecnológicas."
    )
    assert (
        _clean_aprende_description(
            "Bienvenido C# es el lenguaje base de la plataforma .NET.¡Adelante con tu capacitación!"
        )
        == "C# es el lenguaje base de la plataforma .NET."
    )
    assert (
        _clean_aprende_description(
            "Operador de autotransporte ¡Bienvenido! Como operador de autotransporte eres una pieza esencial. ¡Bienvenido!"
        )
        == "Como operador de autotransporte eres una pieza esencial."
    )

    # 4. Open edX / UNED: rescate de overview frente a short_description clonico de proyecto o en otro idioma
    uned_ov = _openedx_clean_description(
        "<section><article class='aviso'><div><strong>Inscribirse como OYENTE</strong>: "
        "<em>Desde UNED Abierta recomendamos inscribirse en el curso como oyente y tramitar la "
        "acreditación una vez superado el curso.</em></div></article></section>"
        "<p>Este curso ofrece una introducción fundamental a la búsqueda, gestión y evaluación de "
        "información y datos en entornos digitales.</p>"
    )
    assert uned_ov.startswith("Este curso ofrece una introducción fundamental")
    assert (
        _openedx_should_prefer_overview(
            "Proyecto “DigitAll - Formación y certificación en competencias digitales en el marco de DigComp” "
            "ha sido financiado por la Unión Europea con fondos NextGeneration.",
            uned_ov,
            "es",
        )
        is True
    )
    assert (
        _openedx_should_prefer_overview(
            "This MOOC is the result of empirical research carried out in four European countries "
            "in the different sectors involved in bilingual education.",
            "Esta es la cuarta edición del MOOC BiMo para equipos directivos sobre educación bilingüe en centros escolares.",
            "es",
        )
        is True
    )

    # 5. Taxonomia Fase 5.6
    expected_56 = {
        "Reactive Architecture: Building Scalable Systems": "Programación y Desarrollo de Software",
        "Reactive Architecture: Distributed Messaging Patterns": "Programación y Desarrollo de Software",
        "Introduction to Open Source": "Programación y Desarrollo de Software",
        "Creación de aplicaciones y servicios nativos en la nube con .NET y ASP.NET Core": "Programación y Desarrollo de Software",
        "Definición e implementación de la integración continua": "Redes, Cloud y Ciberseguridad",
        "Moving Data into Hadoop": "Ciencia de Datos e Inteligencia Artificial",
        "Spark Fundamentals II": "Ciencia de Datos e Inteligencia Artificial",
        "Text Analytics 101": "Ciencia de Datos e Inteligencia Artificial",
        "DataOps Methodology": "Ciencia de Datos e Inteligencia Artificial",
        "IT Customer Support Basics": "Tecnologías de la Información y la Comunicación (General)",
        "Consumo responsable": "Sostenibilidad, Medio Ambiente y Agroalimentación",
        "La redacción del Trabajo de Fin de Grado en seis pasos": "Educación y Pedagogía",
    }
    for title_str, exp_cat in expected_56.items():
        assert resolve_category(title=title_str) == exp_cat, f"Fallo en {title_str!r}"


def test_phase57_quoted_html_tag_cleanup_aprende_paragraphs_openlearn_hidecourse_and_draft_taxonomy() -> None:
    from core.drivers import _OPENEDX_STUB_DESC_RE
    from providers.aprende import _clean_aprende_description
    from providers.openlearn import OpenLearnProvider
    from schemas.models import clean_text_field, get_vocab_map, resolve_category

    get_vocab_map.cache_clear()

    # 1. clean_text_field elimina etiquetas HTML con '&gt;' o '>' dentro de atributos entrecomillados (#1218)
    corrupted_html = (
        '<section class="text-token-text-primary [&amp;:has([data-writing-block])&gt;*]:pointer-events-auto '
        '[content-visibility:auto] R6Vx5W_threadScrollVars" dir="auto" data-turn="assistant">'
        "¡Bienvenido! Tener deudas puede ser una situación difícil, pero es posible ordenarlas. "
        "Aprende 365, contigo en todo momento.</section>"
    )
    assert (
        _clean_aprende_description(corrupted_html)
        == "Tener deudas puede ser una situación difícil, pero es posible ordenarlas."
    )
    assert clean_text_field("&lt;script&gt;alert(1)&lt;/script&gt;Texto limpio") == "alert(1) Texto limpio"

    # 2. Aprende: parrafos <p> autonomos de cierre en mitad del HTML (#1242) y Hola bienvenido (#1677)
    p_mid_html = (
        "<p>&iexcl;Bienvenido!</p>"
        "<p>Adquiere las destrezas para prevenir lesiones accidentales.</p>"
        "<p>&iexcl;&Eacute;xito en tu capacitaci&oacute;n!</p>"
        "<p>El contenido fue proporcionado por STCONAPRA.</p>"
    )
    assert (
        _clean_aprende_description(p_mid_html)
        == "Adquiere las destrezas para prevenir lesiones accidentales. El contenido fue proporcionado por STCONAPRA."
    )
    hola_html = (
        '<p>Hola, bienvenido a "Niñas y Niños Creciendo Sanos y Listos" un espacio para padres de familia '
        "y maestros de primaria. ¡Que lo disfrutes!</p>"
    )
    assert (
        _clean_aprende_description(hola_html)
        == "Un espacio para padres de familia y maestros de primaria."
    )

    # 3. Open edX stub en ingles con 'equivalent hours' (#3832) y OpenLearn hidecourse.php (#2309)
    assert _OPENEDX_STUB_DESC_RE.match("MOOC. 2 weeks. 6 equivalent hours. See course details.") is not None
    assert OpenLearnProvider._is_course_url(
        "https://www.open.edu/openlearn/theme/openlearnng/hidecourse.php?viewmod=0&courseid=1004"
    ) is False
    retired_ol_html = (
        "<html><body><h1>OpenLearn</h1><p>This course had been around for some time and there are now "
        "some much more topical and useful free courses to try.</p></body></html>"
    )
    assert (
        OpenLearnProvider._course_from_page(
            retired_ol_html,
            "https://www.open.edu/openlearn/languages/chinese/beginners-chinese",
        )
        is None
    )

    # 4. Taxonomia para borradores de Santander, AcademiaBID y cursos publicos
    expected_57 = {
        "Fundamentos de ChatGPT": "Ciencia de Datos e Inteligencia Artificial",
        "Gestión del estrés": "Salud y Bienestar",
        "Negociación": "Desarrollo Personal y Habilidades Transversales",
        "Hablar en público con técnicas teatrales": "Desarrollo Personal y Habilidades Transversales",
        "Seguridad digital para tu día a día": "Redes, Cloud y Ciberseguridad",
        "Customer centricity y experiencia de cliente: estrategia y transformación digital para líderes": "Marketing Digital y Comercio Electrónico",
        "Introducción al comportamiento del consumidor": "Marketing Digital y Comercio Electrónico",
        "Roadmap de operaciones: de la identificación a la medición de resultados": "Administración de Empresas y Derecho",
        "Toma de decisiones basada en datos para operaciones": "Administración de Empresas y Derecho",
        "Environmental and Social Performance Standard 7. Indigenous peoples (ed. 6)": "Sostenibilidad, Medio Ambiente y Agroalimentación",
        "Actuación regional coordinada frente a la trata de personas desde el sector de seguridad y justicia": "Ciencias Sociales, Periodismo e Información",
        "Coordinated Regional Action Against Trafficking in Persons from the Security and Justice Sector": "Ciencias Sociales, Periodismo e Información",
        "Bilingüismo en Contextos Monolingües: MOOC para Equipos Directivos (Permanente)": "Educación y Pedagogía",
        "Conciencia digital": "Competencias Digitales y Ofimática",
        "IBM z/OS Container Extensions": "Redes, Cloud y Ciberseguridad",
    }
    for title_str, exp_cat in expected_57.items():
        assert resolve_category(title=title_str) == exp_cat, f"Fallo en {title_str!r}"


def test_phase58_moodle_overviewfiles_image_inline_required_effort_and_redirect_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import httpx

    from core.crawler import Crawler, HTTPStatusError
    from core.drivers import _StaticHtmlPrefetcher
    from core.extractor import enrich_course_candidate_from_html
    from core.parser import CoursehoodGate
    from schemas.models import AccessType

    assert Path(tmp_path).is_dir()
    assert isinstance(monkeypatch, pytest.MonkeyPatch)

    moodle_url = "https://aulavirtual.iadb.org/course/info.php?id=4065"
    moodle_desc = (
        "Este curso autoformativo presenta metodologías prácticas para liderar "
        "procesos de transformación y salud digital en América Latina."
    )
    moodle_html = (
        '<!doctype html><html lang="es"><head><title>Curso BID</title></head>'
        "<body><main><h1>Gestión del Cambio en Salud Digital</h1>"
        '<div class="header-banner" style="background-image: url(&#039;'
        "https://aulavirtual.iadb.org/pluginfile.php/1479601/course/overviewfiles/"
        'Curso_ Gestión del Cambio.png&#039;);"></div>'
        '<div class="meta-bar"><span>Tipo de inscripción : Abierta</span> '
        "<span>Costo : Gratis</span> <span>Esfuerzo requerido : 35 hrs</span></div>"
        f'<div class="course-summary"><div class="bidl-summary"><p>{moodle_desc}</p></div></div>'
        "</main></body></html>"
    )
    enriched = enrich_course_candidate_from_html(
        {
            "name": "Gestión del Cambio en Salud Digital",
            "description": moodle_desc,
            "url": moodle_url,
        },
        moodle_html,
        moodle_url,
    )
    expected_banner = (
        "https://aulavirtual.iadb.org/pluginfile.php/1479601/course/overviewfiles/"
        "Curso_%20Gesti%C3%B3n%20del%20Cambio.png"
    )
    assert enriched["time_required"] == "PT35H"
    assert enriched["image"] == expected_banner

    parsed_moodle = CoursehoodGate.parse_page(
        moodle_html,
        moodle_url,
        {
            "provider": "AcademiaBID",
            "in_language": "es",
            "access_type": AccessType.free_with_certificate,
        },
        {
            "url_include": [
                r"^https://aulavirtual\.iadb\.org/course/view\.php\?id=",
                r"^https://aulavirtual\.iadb\.org/course/info\.php\?id=",
            ]
        },
        allow_dom_fallback=True,
    )
    assert parsed_moodle is not None
    assert parsed_moodle[0].time_required == "PT35H"
    assert str(parsed_moodle[0].image) == expected_banner

    en_effort = enrich_course_candidate_from_html(
        {
            "name": "Impact Measurement",
            "description": (
                "Learn practical impact measurement frameworks for development "
                "projects across the region."
            ),
        },
        "<html><body><div>Cost : Free Required effort : 8 hrs</div></body></html>",
        "https://aulavirtual.iadb.org/course/info.php?id=5001",
    )
    assert en_effort["time_required"] == "PT8H"

    requested_urls: list[str] = []
    src_u = "https://courses.example/courses/course-v1:Org+PY101+v3"
    slug_v1 = "https://courses.example/courses/python-for-data-science"
    slug_v2 = "https://courses.example/courses/python-for-data-science-v2"
    stale_mode = {"active": False}

    def fake_get_response(
        self: Crawler,
        url: str,
        **kwargs: object,
    ) -> httpx.Response:
        _ = (self, kwargs)
        requested_urls.append(url)
        req = httpx.Request("GET", url)
        if url == src_u:
            dest = slug_v2 if stale_mode["active"] else slug_v1
            r301 = httpx.Response(301, headers={"Location": dest}, request=req)
            return httpx.Response(
                200,
                text="<html><body>OK</body></html>",
                request=httpx.Request("GET", dest),
                history=[r301],
            )
        if url == slug_v1 and stale_mode["active"]:
            raise HTTPStatusError(404, url)
        return httpx.Response(
            200,
            text="<html><body>DIRECT</body></html>",
            request=req,
        )

    monkeypatch.setattr(Crawler, "get_response", fake_get_response)

    with _StaticHtmlPrefetcher(
        ["courses.example"],
        delay=0.0,
        max_workers=2,
        cache_dir=tmp_path,
    ) as pf1:
        assert pf1.fetch_batch([(src_u, True)])[src_u] == "<html><body>OK</body></html>"
    assert requested_urls == [src_u]
    assert (tmp_path / "html_redirects" / "permanent_redirects.json").is_file()

    requested_urls.clear()
    with _StaticHtmlPrefetcher(
        ["courses.example"],
        delay=0.0,
        max_workers=2,
        cache_dir=tmp_path,
    ) as pf2:
        res2 = pf2.fetch_batch([(src_u, True)])[src_u]
        assert res2 == "<html><body>DIRECT</body></html>"
    assert requested_urls == [slug_v1]

    requested_urls.clear()
    stale_mode["active"] = True
    with _StaticHtmlPrefetcher(
        ["courses.example"],
        delay=0.0,
        max_workers=2,
        cache_dir=tmp_path,
    ) as pf3:
        assert pf3.fetch_batch([(src_u, True)])[src_u] == "<html><body>OK</body></html>"
    assert requested_urls == [slug_v1, src_u]
