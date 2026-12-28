# Registro de cambios — cdexer

Extractor declarativo y normalizador Schema.org (`schema:Course`) para catálogos abiertos de formación en el ecosistema Cursodex.

## Hitos consolidados (diciembre de 2026)

### 2026-12-22 a 2026-12-25 — Sílabo GraphQL de NetAcad y conectores `freeCodeCamp ES` / `Open edX` (`v1.2.11` + `579e9b7`)
- Extracción jerárquica completa de temario, duración verificada y laboratorios vía GraphQL en Cisco Networking Academy (`providers/netacad.py`), con soporte de ediciones multilingües, propagación de `--render` y pruebas herméticas (`06db2bb`..`579e9b7`).
- Nuevos conectores de API para `freeCodeCamp Español` y plataformas `Open edX` (UPVx / IDBx) publicados en `v1.2.11` (`766fec8`).

### 2026-12-07 a 2026-12-13 — Driver genérico `sitemap_json_detail` y referencia arquitectónica (`v1.2.9` – `v1.2.10`)
- Incorporación del driver declarativo `sitemap_json_detail` (`463a230`, `v1.2.10`), cierre de `v1.2.9` (`7cc476b`) y alineación documental con la arquitectura de Cursodex (`fb80419`).

### 2026-12-05 a 2026-12-06 — Higiene léxica, detección de idioma ISO 639-1/3 y tesauro ISO 25964 (`v1.2.3` – `v1.2.8`)
- Filtrado de créditos de imagen, descripciones truncadas y ruido de UI/CMS en palabras clave (`a9edd06`, `v1.2.8`).
- Soporte de códigos BCP 47 de 2–3 letras y cómputo de `--limit` posterior a la compuerta de calidad (`37d9834`, `v1.2.7`), validación de idioma frente al texto real del curso (`57eaf94`, `v1.2.6`) y *streaming* paginado `html_catalog` (`2029a65`, `9e20eb2`).
- Alineación multilingüe ES/EN/PT/FR con ISO 25964 y extracción anidada de duraciones ISO 8601 (`9965ec1`, `09bd709`, `v1.2.3`).

## Historial verificable de commits (main)

| Fecha | Commit | Cambio registrado |
|---|---|---|
| 2026-12-25 | `579e9b7` | feat(netacad): extract full GraphQL syllabus, verified duration, and labs |
| 2026-12-24 | `766fec8` | feat(connectors): add freeCodeCamp ES and Open edX API drivers (v1.2.11) |
| 2026-12-23 | `e178cf7` | fix(netacad): propagate render flag through strategy runner |
| 2026-12-22 | `1e542ae` | fix(netacad): keep pytest hermetic and reuse catalog browser |
| 2026-12-22 | `911178d` | fix(netacad): dynamically enrich multilingual catalog |
| 2026-12-22 | `70c0ca0` | fix(netacad): capture live GraphQL and localized catalog data |
| 2026-12-22 | `06db2bb` | feat(netacad): support multilingual course editions |
| 2026-12-13 | `fb80419` | Docs: align companion Cursodex architecture and TFM reference |
| 2026-12-09 | `463a230` | feat(drivers): add generic sitemap_json_detail driver and release v1.2.10 |
| 2026-12-07 | `7cc476b` | chore(release): bump cdexer to v1.2.9 |
| 2026-12-06 | `e0a3324` | Clarificar módulos externos y guías de agentes |
| 2026-12-06 | `a9edd06` | fix(v1.2.8): strip image-credit/truncated descriptions and CMS/UI/objective noise from keywords |
| 2026-12-05 | `37d9834` | fix(v1.2.7): accept 2-3 letter BCP 47 codes in quality gate and manifest default_language, and count --limit post-gate |
| 2026-12-05 | `57eaf94` | fix(v1.2.6): validate fallback html/default language against course text and add ISO 639-1/3 + und resolution |
| 2026-12-05 | `9e20eb2` | fix(v1.2.5): detail-first paginated html_catalog streaming, Topic enrichment, and NetAcad resource host allowlist |
| 2026-12-05 | `2029a65` | fix(v1.2.4): scope html_catalog max_pages to navigation pages and publish valid limited partial batches |
| 2026-12-05 | `09bd709` | fix(cli): include cli.py update for v1.2.3 |
| 2026-12-05 | `9965ec1` | feat(v1.2.3): ISO 25964 multilingual ES/EN/PT/FR vocabulary alignment and nested/prose ISO 8601 duration extraction |
| 2026-12-05 | `233ad93` | fix(v1.2.2): publish intentionally limited partial JSONL batches and mark exhausted generic catalogs complete |
| 2026-12-04 | `2a71ffb` | feat(v1.2.1): universal dynamic LMS/Moodle catalog hydration, info.php fallback and strict probe deadlines |
| 2026-12-04 | `8742f2c` | feat(v1.2.0): corpus-trained generic discovery, Open edX/LMS support, card fusion and round-trip parity |
| 2026-12-03 | `5adb407` | Documenta el release cdexer v1.1.0 |
| 2026-12-03 | `28b9671` | feat(v1.1.0): configurable providers manifest, generic drivers, probe CLI and DNS pinning |
| 2026-12-02 | `672497b` | Release cdexer v1.0.0: pre-1.0 hardening and CLI/package rename |
| 2026-12-02 | `8d918be` | docs: clarify standalone CLI boundaries, refine HTML docs, and add agent skills |
| 2026-12-01 | `57e5671` | Release v0.9.5: documentation alignment and repo hygiene |
| 2026-12-01 | `eaedd80` | Release v0.9.4 with safer, faster extraction |
| 2026-11-30 | `d574cda` | Release v0.9.3: refine taxonomy and Aprende |
| 2026-11-30 | `1ba7807` | Release v0.9.2: audited taxonomy expansion and disambiguation |
| 2026-11-30 | `1d18705` | Add controlled Chromium fallback for OpenLearn |
| 2026-11-30 | `bd10270` | Add streaming JSONL and incremental harvesting |
| 2026-11-29 | `8ab9f3b` | Add declarative credential access policies |
| 2026-11-29 | `6351bbe` | Release v0.5.1 with CLI and quality updates |
| 2026-11-29 | `6940298` | Create openlearn_10.jsonld |
| 2026-11-28 | `3025371` | Add modular provider strategies and hardening |
| 2026-11-28 | `b3e0b23` | Improve provider resilience in v0.4.2 |
| 2026-11-27 | `c33cd87` | Prioriza señales temáticas en Microsoft Learn |
| 2026-11-27 | `79d0ba1` | Improve course taxonomy classification |
| 2026-11-27 | `e4b1dbc` | docs(taxonomy): add comprehensive normative cataloging and Hito 4 AI guide |
| 2026-11-27 | `67bf545` | feat(vocab): expand canonical taxonomy to 17 categories (UNESCO ISCED-F 00-10 + 0232 Philology + GreenComp/LifeComp) |
| 2026-11-26 | `31a986d` | Remove GitHub Pages deployment workflow |
| 2026-11-25 | `f5c8004` | feat: completar proveedores v1 (ms_learn, openlearn, aprende, netacad), documentacion ilustrada y release v0.3.0 |
| 2026-11-25 | `32e5b30` | paso 4B |
| 2026-11-25 | `4a64586` | paso 4A |
| 2026-11-25 | `79a6324` | checkpoint |
| 2026-11-25 | `b03c0a5` | venv |
| 2026-11-25 | `c2b61ac` | migration |
| 2026-11-24 | `21bbc28` | important updates |
| 2026-11-24 | `07d260d` | feat: gobernanza paso 1 y modelo semantico pydantic v2 con vocab_map (paso 2) |
| 2026-11-23 | `739bbb5` | updates on requirements |
