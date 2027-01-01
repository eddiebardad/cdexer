# Corpus Estratificado de Entrenamiento (50 Fuentes Abiertas)

Este documento registra las **50 plataformas educativas abiertas** utilizadas para entrenar y evaluar el motor autónomo de descubrimiento de rutas (`core/probe.py`), validación curricular (`CoursehoodGate` en `core/parser.py`) y enriquecimiento semántico (`core/extractor.py`) de `cdexer`.

## Criterios metodológicos

1. **Estratificación por arquetipo técnico:** las 50 fuentes cubren 6 familias de arquitecturas web distintas (excluyendo los 10 conectores productivos iniciales del catálogo) para evaluar la capacidad de generalización.
2. **Evaluación offline reproducible:** las respuestas HTTP se almacenan fuera del árbol Git (`cdexer_corpus_50/snapshots/*.json.gz`) y se evalúan mediante procesos aislados (`ProcessPoolExecutor`) sin latencia de red ni contención del GIL.
3. **Ausencia de reglas por dominio (*anti-overfitting*):** los nombres de *host* del corpus no se codifican en los módulos de ejecución; las mejoras operan sobre señales estructurales generales (DOM, cabeceras HTTP, `sitemap.xml`, JSON-LD o endpoints estándar de LMS).

## Evolución por arquetipo técnico

- **Línea base (`probe v1.2.1`):** `16 / 50` compatibles (`32.0%`), puntuación media `29.7 / 100`.
- **Etapa 3 — Ronda 1:** `20 / 50` compatibles (`40.0%`), puntuación media `39.5 / 100`.
- **Etapa 3 — Ronda 2:** `32 / 50` compatibles (`64.0%`), puntuación media `54.1 / 100`.
- **Etapa 3 — Ronda 3 (final):** `36 / 50` compatibles (`72.0%`), puntuación media `59.4 / 100`.

| Arquetipo | Fuentes | Base (`v1.2.1`) | Ronda 1 | Ronda 2 | Ronda 3 | Score medio (R3) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| A. Open edX / edX-like (REST API y rutas course-v1) | 10 | 6/10 | 6/10 | 7/10 | **8/10** | `65.5` |
| B. Moodle / Totara públicos (categorías, view/info/enrol) | 10 | 5/10 | 5/10 | 8/10 | **8/10** | `67.2` |
| C. Sitemaps + Schema.org / Academias tecnológicas | 10 | 1/10 | 2/10 | 4/10 | **5/10** | `42.1` |
| D. OpenCourseWare (OCW) universitarios | 10 | 1/10 | 3/10 | 8/10 | **9/10** | `72.9` |
| E. Catálogos SPA / SSR modernos y currículos abiertos | 6 | 2/6 | 3/6 | 4/6 | **4/6** | `55.8` |
| F. Portales multilaterales y control de muros/WAF | 4 | 1/4 | 1/4 | 1/4 | **2/4** | `39.2` |

## Catálogo de las 50 webs utilizadas en el entrenamiento

| # | ID | Arquetipo | Idioma | URL semilla | Huella / Stack detectado | Driver sugerido | Estado probe |
| ---: | :--- | :--- | :---: | :--- | :--- | :--- | :--- |
| 1 | `mexicox` | `A_openedx` | `es` | https://mexicox.gob.mx/ | `openedx_html, openedx_rest_api` | `openedx_courses_api` | `compat` (84) |
| 2 | `eol_uchile` | `A_openedx` | `es` | https://eol.uchile.cl/ | `openedx_html, openedx_rest_api` | `html_catalog` | `compat` (88) |
| 3 | `opencampus_utpl` | `A_openedx` | `es` | https://opencampus.utpl.edu.ec/ | `openedx_html` | `html_catalog` | `compat` (80) |
| 4 | `mooc_tecnm` | `A_openedx` | `es` | https://mooc.tecnm.mx/ | `openedx_html, openedx_rest_api` | `openedx_courses_api` | `compat` (78) |
| 5 | `eduopen_it` | `A_openedx` | `it` | https://learn.eduopen.org/ | `moodle_or_totara` | `html_catalog` | `compat` (78) |
| 6 | `openhpi` | `A_openedx` | `en` | https://open.hpi.de/courses | `html` | `html_catalog` | `compat` (80) |
| 7 | `fun_mooc` | `A_openedx` | `en` | https://www.fun-mooc.fr/en/courses/ | `openedx_html` | `html_catalog` | `insufficient_course_metadata` (0) |
| 8 | `pok_polimi` | `A_openedx` | `en` | https://www.pok.polimi.it/ | `moodle_or_totara` | `html_catalog` | `compat` (84) |
| 9 | `openwho` | `A_openedx` | `en` | https://openwho.org/ | `html` | `html_catalog` | `spa_api_only` (0) |
| 10 | `campus_paho` | `A_openedx` | `es` | https://campus.paho.org/es | `drupal, moodle_or_totara` | `html_catalog` | `compat` (83) |
| 11 | `ull_ocw_moodle` | `B_moodle` | `es` | https://campusvirtual.ull.es/ocw/ | `moodle_or_totara` | `html_catalog` | `compat` (84) |
| 12 | `unicef_agora` | `B_moodle` | `en` | https://agora.unicef.org/ | `moodle_or_totara` | `html_catalog` | `compat` (83) |
| 13 | `saylor_academy` | `B_moodle` | `en` | https://learn.saylor.org/course/index.php | `moodle_or_totara` | `html_catalog` | `compat` (84) |
| 14 | `evg_brasil` | `B_moodle` | `pt` | https://www.escolavirtual.gov.br/catalogo | `html` | `html_catalog` | `no_course_links_found` (0) |
| 15 | `unccelearn` | `B_moodle` | `en` | https://unccelearn.org/courses/ | `moodle_or_totara` | `html_catalog` | `compat` (88) |
| 16 | `informea_unep` | `B_moodle` | `en` | https://e-learning.informea.org/ | `moodle_or_totara` | `html_catalog` | `compat` (74) |
| 17 | `kaya_connect` | `B_moodle` | `en` | https://kayaconnect.org/ | `moodle_or_totara` | `html_catalog` | `auth_wall_detected` (0) |
| 18 | `campus_fad` | `B_moodle` | `es` | https://www.campusfad.org/ | `wordpress` | `sitemap_html` | `compat` (86) |
| 19 | `coe_help` | `B_moodle` | `en` | https://help.elearning.ext.coe.int/ | `moodle_or_totara` | `html_catalog` | `compat` (89) |
| 20 | `cultura_mx_dgb` | `B_moodle` | `es` | https://moodle.dgb.cultura.gob.mx/ | `moodle_or_totara` | `html_catalog` | `compat` (84) |
| 21 | `hubspot_es` | `C_sitemap_tech` | `es` | https://academy.hubspot.es/courses | `html` | `html_catalog` | `insufficient_course_metadata` (0) |
| 22 | `semrush_es` | `C_sitemap_tech` | `es` | https://es.semrush.com/academy/courses/ | `html` | `none` | `waf_or_bot_challenge` (0) |
| 23 | `google_devs` | `C_sitemap_tech` | `en` | https://developers.google.com/learn/pathways | `html` | `html_catalog` | `insufficient_course_metadata` (0) |
| 24 | `mongodb_univ` | `C_sitemap_tech` | `en` | https://learn.mongodb.com/catalog | `html` | `html_catalog` | `insufficient_course_metadata` (0) |
| 25 | `kaggle_learn` | `C_sitemap_tech` | `en` | https://www.kaggle.com/learn | `html` | `html_catalog` | `no_course_links_found` (0) |
| 26 | `hf_learn` | `C_sitemap_tech` | `en` | https://huggingface.co/learn | `html` | `sitemap_html` | `compat` (92) |
| 27 | `anthropic_academy` | `C_sitemap_tech` | `en` | https://anthropic.skilljar.com/ | `skilljar` | `html_catalog` | `compat` (76) |
| 28 | `google_skillshop` | `C_sitemap_tech` | `en` | https://skillshop.exceedlms.com/student/catalog | `exceedlms, jsonld_course, jsonld_itemlist` | `html_catalog` | `compat` (87) |
| 29 | `linux_foundation` | `C_sitemap_tech` | `en` | https://training.linuxfoundation.org/resources/?_sft_content_type=free-course | `wordpress` | `sitemap_html` | `compat` (88) |
| 30 | `nonprofitready` | `C_sitemap_tech` | `en` | https://www.nonprofitready.org/ | `html` | `sitemap_html` | `compat` (78) |
| 31 | `ocw_upm` | `D_ocw` | `es` | https://moodle.upm.es/en-abierto | `moodle_or_totara` | `html_catalog` | `compat` (78) |
| 32 | `ocw_ehu` | `D_ocw` | `es` | https://ocw.ehu.eus/ | `moodle_or_totara` | `html_catalog` | `compat` (78) |
| 33 | `ocw_uniovi` | `D_ocw` | `es` | https://ocw.uniovi.es/ | `moodle_or_totara` | `html_catalog` | `compat` (78) |
| 34 | `ocw_um` | `D_ocw` | `es` | https://ocw.um.es/ | `html` | `html_catalog` | `compat` (79) |
| 35 | `ocw_uca` | `D_ocw` | `es` | https://ocw.uca.es/ | `moodle_or_totara` | `html_catalog` | `compat` (86) |
| 36 | `saylor_org` | `D_ocw` | `en` | https://www.saylor.org/ | `html` | `html_catalog` | `no_course_links_found` (0) |
| 37 | `ocw_mit` | `D_ocw` | `en` | https://ocw.mit.edu/ | `html` | `html_catalog` | `compat` (84) |
| 38 | `oyc_yale` | `D_ocw` | `en` | https://oyc.yale.edu/courses | `drupal, gatsby` | `html_catalog` | `compat` (76) |
| 39 | `oli_cmu` | `D_ocw` | `en` | https://oli.cmu.edu/courses/ | `wordpress` | `sitemap_html` | `compat` (90) |
| 40 | `ocw_tudelft` | `D_ocw` | `en` | https://ocw.tudelft.nl/courses/ | `openedx_html, wordpress` | `html_catalog` | `compat` (80) |
| 41 | `fullstackopen_es` | `E_spa_curricula` | `es` | https://fullstackopen.com/es/ | `gatsby` | `html_catalog` | `insufficient_course_metadata` (0) |
| 42 | `elements_of_ai` | `E_spa_curricula` | `en` | https://www.elementsofai.com/ | `jsonld_course` | `html_catalog` | `insufficient_course_metadata` (0) |
| 43 | `web_dev_learn` | `E_spa_curricula` | `en` | https://web.dev/learn | `html` | `html_catalog` | `compat` (86) |
| 44 | `deeplearning_ai` | `E_spa_curricula` | `en` | https://www.deeplearning.ai/courses/ | `jsonld_course, nextjs` | `sitemap_jsonld` | `compat` (100) |
| 45 | `the_odin_project` | `E_spa_curricula` | `en` | https://www.theodinproject.com/paths | `html` | `html_catalog` | `compat` (84) |
| 46 | `code_iot` | `E_spa_curricula` | `pt` | https://codeiot.org.br/ | `openedx_html, openedx_rest_api` | `openedx_courses_api` | `compat` (65) |
| 47 | `fao_elearning` | `F_multilateral_ctrl` | `en` | https://elearning.fao.org/course/index.php | `moodle_or_totara` | `html_catalog` | `compat` (82) |
| 48 | `eu_academy` | `F_multilateral_ctrl` | `en` | https://academy.europa.eu/ | `html` | `html_catalog` | `no_course_links_found` (0) |
| 49 | `sap_learning` | `F_multilateral_ctrl` | `en` | https://learning.sap.com/courses | `nextjs` | `sitemap_html` | `compat` (75) |
| 50 | `futurelearn_ctrl` | `F_multilateral_ctrl` | `en` | https://www.futurelearn.com/courses | `html` | `none` | `waf_or_bot_challenge` (0) |

## Distribución de conectores sugeridos en fuentes compatibles

- `html_catalog`: **26** fuentes
- `sitemap_html`: **6** fuentes
- `openedx_courses_api`: **3** fuentes
- `sitemap_jsonld`: **1** fuente

## Desglose diagnóstico de fuentes no compatibles en modo HTTP estático

- `insufficient_course_metadata` (**6**): `fun_mooc`, `hubspot_es`, `google_devs`, `mongodb_univ`, `fullstackopen_es`, `elements_of_ai`
- `no_course_links_found` (**4**): `evg_brasil`, `kaggle_learn`, `saylor_org`, `eu_academy`
- `waf_or_bot_challenge` (**2**): `semrush_es`, `futurelearn_ctrl`
- `spa_api_only` (**1**): `openwho`
- `auth_wall_detected` (**1**): `kaya_connect`
