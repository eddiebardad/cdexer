# ARCHITECTURE.md — cdexer

> **Versión:** 1.2.11 · **cdexer: detalle JSON declarativo desde sitemaps**
> Documento de referencia técnica para el CLI autónomo de este repositorio.
> Cualquier cambio arquitectónico debe reflejarse aquí antes de implementarse.

---

## 1. Alcance y arquitectura interna del CLI

Este repositorio desarrolla y prueba un programa CLI independiente en Python que extrae, normaliza y clasifica metadatos de cursos abiertos. Emite JSONL, JSON-LD o CSV y no requiere servidor, base de datos externa, n8n, Omeka S ni los módulos administrativos opcionales [DexIngest](https://github.com/eddiebardad/dexingest) y [DexGrid](https://github.com/eddiebardad/dexgrid) para instalarse o ejecutarse. La extracción necesita acceso de red a las fuentes seleccionadas; las pruebas automatizadas se ejecutan sin tráfico real a proveedores.

```
┌─────────────────────────────────────────────────────────────┐
│ Fuentes: APIs / sitemaps / DOM                              │
└──────────────────────────┬──────────────────────────────────┘
                           ▼
┌─────────────────────────────────────────────────────────────┐
│ StrategyRunner: HTTPX + Playwright                          │
└──────────────────────────┬──────────────────────────────────┘
                           ▼
┌─────────────────────────────────────────────────────────────┐
│ Extractor: JSON-LD / Microdata / OpenGraph / fallback DOM   │
└──────────────────────────┬──────────────────────────────────┘
                           ▼
┌─────────────────────────────────────────────────────────────┐
│ Modelo Pydantic Course + taxonomía controlada               │
└──────────────────────────┬──────────────────────────────────┘
                           ▼
┌─────────────────────────────────────────────────────────────┐
│ Exportadores: JSONL / JSON-LD / CSV                         │
└─────────────────────────────────────────────────────────────┘
```

**Frontera:** este repositorio no debe contener servidores web, interfaces gráficas, bases de datos locales (SQLite / PostgreSQL) ni clientes HTTP hacia sistemas de ingesta. Los formatos emitidos son útiles para pipelines externos, herramientas propias y análisis local; su consumo no es requisito de ejecución del CLI. El caso de uso de producción está descrito al final de este documento.

---

## 2. Estructura de Directorios

```
cdexer/
├── cli.py                   # Punto de entrada único (typer)
├── config.py                # Variables de entorno y constantes
├── pyproject.toml           # Dependencias y metadatos (gestionado con uv)
├── uv.lock                  # Lock file — commiteado para builds reproducibles
├── ARCHITECTURE.md          # Este documento
├── README.md
├── PLAN.md                  # Hoja de ruta del proyecto
├── AGENTS.md                # Guardrails e instrucciones de trabajo
├── .agent/rules/cursodex.md # Guardrails permanentes del repositorio
├── .github/copilot-instructions.md
│
│
├── core/
│   ├── crawler.py           # Clase Crawler (httpx + Playwright) y crawl_site() BFS
│   ├── drivers.py           # Drivers específicos y catálogo declarativo
│   ├── probe.py             # Diagnóstico acotado de fuentes públicas
│   ├── extractor.py         # extruct: JSON-LD, Microdata y OpenGraph
│   ├── manifest.py          # Validación Pydantic de mappings/providers.yml
│   ├── parser.py            # Orquestador: extruct primario + bs4 fallback
│   ├── quality.py           # BatchQualityGate: metadatos obligatorios y poda
│   ├── strategy.py          # StrategyRunner y fallback por proveedor
│   └── exceptions.py        # Errores HTTP, formato, calidad y scraping
│
├── providers/
│   ├── base.py              # ProviderBase ABC + registro automático
│   ├── ms_learn.py          # Microsoft Learn (API REST - learningPaths)
│   ├── openlearn.py         # OpenLearn (sitemap XML comprimido + extruct/DOM)
│   ├── aprende.py           # Aprende.org / Capacítate (API privada JSON)
│   ├── netacad.py           # Cisco Networking Academy (Playwright + extruct)
│   └── __init__.py          # Auto-discovery + get_provider_for_url()
│
├── schemas/
│   ├── models.py            # Modelo Course Pydantic v2 estático (NO rdflib)
│   └── __init__.py
│
├── mappings/
│   ├── providers.yml        # Manifiesto declarativo de proveedores y estrategias
│   └── vocab_map.yml        # 17 categorías CINE-F/JRC + niveles + idiomas
│
├── exporters/
│   ├── base.py              # BaseExporter ABC
│   ├── jsonl_exporter.py    # Streaming JSON-LD por línea + footer _cursodex_batch_eof
│   ├── csv_exporter.py      # CSV interoperable
│   ├── jsonld_exporter.py   # JSON-LD interoperable
│   └── __init__.py
│
├── utils/
│   ├── logger.py            # Logger 100% a stderr; sin escritura a disco
│   └── __init__.py
│
├── tests/
│   ├── test_audit_hardening.py
│   ├── test_core_architecture.py
│   ├── test_exporters_and_cli.py
│   ├── test_extractor_and_crawler.py
│   ├── test_models.py
│   ├── test_providers.py
│   ├── test_v094_regressions.py
│   └── test_v110_manifest_probe_drivers.py
│
├── docs/
│   ├── TAXONOMY.md          # Manual normativo y semántico de las 17 categorías
│   ├── USER_GUIDE.md        # Guía de usuario y operación
│   └── index.html           # Manual visual autocontenido
│
└── legacy/                  # Scripts obsoletos (en .gitignore — no se publican en Git)
```

`core/extractor.py` extrae JSON-LD, Microdata, OpenGraph, JSON SSR y enlaces same-origin hallados en respuestas JSON XHR; `core/parser.py` aporta el fallback DOM y `CoursehoodGate` evita aceptar páginas sin señales suficientes de curso. Las rutas Moodle `course/info.php?id=...` y `enrol/index.php?id=...` se reconocen como fichas públicas; `course/view.php?id=...` puede usar `info.php` cuando el detalle exige autenticación. Si `probe` confirma ese patrón, limita el atajo `view.php` → `info.php` al host observado y lo conserva en el perfil `html_catalog` sugerido. Las fases HTTPX y Playwright comparten el deadline absoluto del sondeo; la exploración estática visita como máximo tres hubs. La espera de hidratación solo se activa ante señales dinámicas y menos de tres enlaces de ficha. Las rutas Open edX `/courses/<id>/about` no se tratan como rutas institucionales `/about`; las páginas institucionales localizadas como `/es/about-us` siguen excluidas. H6.8 publica lotes no vacíos cuando el recorrido se detiene al alcanzar un límite efectivo y declara `enumeration_complete: false`; si se agota antes, la enumeración sigue siendo completa. Sin límite, los errores o el truncamiento impiden publicar. H6.9 añade términos de entrada por idioma para las 17 categorías sin alterar sus etiquetas canónicas, admite subetiquetas primarias BCP 47 y normaliza prosa temporal multilingüe a ISO 8601. H6.10 hace que `html_catalog.max_pages` limite páginas de navegación, no fichas de curso; las fichas usan HTTPX estático cuando el host confirma el atajo `view.php` → `info.php`, con un tope global de 5.000 URLs en cola/visitadas. H6.11 conserva las páginas de paginación identificables aunque estén en navegación y activa el renderizado de una página secundaria cuando el HTML estático solo ofrece más enlaces de paginación; la detección no depende de dominios. `Topic`/`Subject` explícitos pueden enriquecer keywords. NetAcad permite los hosts públicos de API y estado de autenticación requeridos para hidratar su catálogo, sin modificar la URL semilla ni la navegación permitida. H6.11b da prioridad a fichas pendientes sobre navegación y limita el materializado de `CoursehoodGate.filter_batch` a prefijos acotados en ejecuciones limitadas; la deduplicación se mantiene dentro del prefijo visitado. Tras confirmar un cascarón estático en una página de paginación, sus hermanas del mismo path pasan directamente a Playwright. H6.12 reconoce nombres ISO 639-1/639-3, devuelve `und` para valores explícitos indeterminados y comprueba la compatibilidad del texto antes de heredar `html lang` o `default_language`; señales lexicográficas o de escritura de alta confianza pueden reemplazar el locale de plantilla. H6.13 acepta subetiquetas ISO 639-3 de tres letras en `BatchQualityGate`, normaliza `default_language` como subtag primaria BCP 47 de dos o tres letras en el manifiesto y hace que `--limit` en `html_catalog` cuente cursos válidos para exportar, no candidatas antes de la validación. H6.16 descarta créditos de imagen y sinopsis truncadas de tarjeta cuando el detalle aporta texto limpio; las keywords descartan CMS, títulos de portal, breadcrumbs, interfaz y prosa de objetivos, y `Topic`/`Subject` divide listas fuera de paréntesis. H6.17 añade `sitemap_json_detail` para extraer metadatos de un endpoint JSON público por slug declarado en un sitemap. El modelo conserva su límite descriptivo de 350 caracteres. Con `--limit > 0`, un lote no vacío puede publicarse aunque la enumeración quede incompleta; sin límite, sigue bloqueada la publicación incompleta. La suite contiene actualmente **726 tests offline**.

---

## 3. Contrato Unix: stdout / stderr

| Canal | Contenido | Nunca |
|-------|-----------|-------|
| `stdout` | Datos estructurados limpios: JSON-LD por defecto, JSONL o CSV según formato | Logs, warnings, mensajes de progreso, help text |
| `stderr` | 100% de logs (`INFO`, `WARNING`, `ERROR`) + resumen estructurado de ejecución | Datos estructurados del catálogo |

**Regla absoluta:** Prohibido usar `print()` para mensajes informativos en `cli.py`, `core/`, `providers/`, `exporters/` o `schemas/`. Toda salida informativa pasa por `utils/logger.py` → `sys.stderr`. Cuando se invoque help o errores de validación CLI, emitir a `stderr`.

### Formato del resumen de ejecución (stderr, al finalizar)

```json
{
  "event": "run_summary",
  "provider": "MicrosoftLearn",
  "url": "https://learn.microsoft.com/api/catalog/?locale=es-es",
  "courses_extracted": 42,
  "needs_review_count": 3,
  "exit_code": 0,
  "elapsed_seconds": 12.4,
  "timestamp": "2026-11-24T00:00:00Z"
}
```

---

## 4. Códigos de Salida Semánticos

| Código | Significado | Interpretación para el consumidor |
|--------|-------------|----------------|
| `0` | Éxito — ≥ 1 cursos válidos extraídos | Procesar salida estructurada de stdout |
| `1` | Error crítico — excepción, error de red, argumento inválido | Alerta de fallo técnico |
| `2` | Éxito técnico — 0 cursos extraídos (posible cambio en DOM/API del proveedor) | Alerta temprana de regresión/rotura de scraper |

---

## 5. Contrato del Modelo `Course`

### 5.1 Campos del modelo Pydantic v2

| Campo Python | Alias / Mapeo exportación | Tipo | Requerido | Notas |
|---|---|---|---|---|
| `name` | `schema:name` / `dcterms:title` | `str` | ✅ | Nombre oficial del curso |
| `url` | URL cruda de origen | `str` | ✅ | URL capturada originalmente |
| `canonical_url` | `schema:url` / `dcterms:identifier` | `str` | ✅ | URL final canónica y deduplicable (calculada) |
| `content_hash` | `schema:identifier` (`urn:cursodex:sha256:...`) | `str` | ✅ | SHA-256 determinista (calculado) |
| `description` | `schema:description` / `dcterms:description` | `str \| None` | — | Máx ~350 chars, sin HTML, corte por oración/palabra |
| `provider` | `schema:provider` / `dcterms:publisher` | `str \| None` | — | Nombre del proveedor (ej. `Microsoft Learn`) |
| `authors` | `schema:author` / `dcterms:creator` | `list[str] \| None` | — | Autores/instructores (separados por `;` en CSV) |
| `category` | `schema:about` / `dcterms:subject` | `str \| None` | — | Categoría controlada de la taxonomía CINE-F 2013 + marcos JRC |
| `keywords` | `schema:keywords` | `list[str] \| None` | — | Etiquetas granulares originales del proveedor |
| `access_type` | `_cursodex_meta` + `schema:educationalCredentialAwarded` | `AccessType` (Enum) | — | 3 valores válidos (ver §5.2) |
| `educational_level` | `schema:educationalLevel` | `str \| None` | — | `Principiante`/`Intermedio`/`Avanzado` |
| `time_required` | `schema:timeRequired` | `str \| None` | — | Duración ISO 8601 (`PT2H30M`); para rangos explícitos, límite superior |
| `in_language` | `schema:inLanguage` / `dcterms:language` | `str \| None` | — | Subetiqueta primaria BCP 47; ISO 639-1 cuando exista, ISO 639-3 cuando no |
| `course_prerequisites` | `schema:coursePrerequisites` | `list[str] \| None` | — | Requisitos previos para secuenciación |
| `is_accessible_for_free` | `schema:isAccessibleForFree` | `bool` | ✅ | Siempre `True`. Si es `False`, se rechaza el registro |
| `image` | `schema:image` | `str \| None` | — | URL de imagen/portada (exportada como URI) |
| `last_seen_at` | `schema:dateModified` / `_cursodex_meta` | `datetime` | ✅ | Timestamp UTC de extracción |
| `needs_review` | `needs_review` (en `_cursodex_meta`) | `bool` | ✅ | Triaje automático de calidad |
| `review_notes` | `review_notes` (en `_cursodex_meta`) | `list[str]` | ✅ | Lista de motivos legibles de revisión |

### 5.2 Enum `AccessType` y Mapeo Pedagógico

| Valor Enum Python | Etiqueta oficial (`schema:educationalCredentialAwarded`) | Significado |
|---|---|---|
| `free_with_certificate` | `"Gratis con certificado"` | Curso gratuito con certificado o insignia verificable |
| `free_audit_paid_certificate` | `"Gratis con certificado de pago"` | Acceso a contenidos gratuito; examen/certificado opcional de pago |
| `free_no_certificate` | `"Gratis sin certificado"` | Acceso completamente gratuito sin credencial formal |

> [!CAUTION]
> Cualquier curso con coste de acceso obligatorio o bajo modalidad de prueba temporal ("7 días de prueba") debe descartarse con `ValueError` durante la validación del modelo.

### 5.3 Lógica de `canonical_url`

1. Esquema forzado a `https://`.
2. Dominio normalizado a minúsculas; ruta preservando mayúsculas y minúsculas.
3. Eliminación estricta de fragmentos (`#...`).
4. Eliminación de barra final redundante (`/`), excepto en el dominio raíz.
5. **Filtrado selectivo de parámetros de rastreo:** Elimina únicamente `utm_*`, `fbclid`, `gclid`, `mc_cid`, `mc_eid`, `ref`, `source`, `_hsenc`, `_hsmi`, `mkt_tok`.
6. **Preservación y ordenación de query parameters legítimos:** Parámetros funcionales (ej. `course_id=42&lang=es`) se conservan intactos y se ordenan alfabéticamente por clave.
7. **Trampa de redirección a portada (ELIXIR TeSS):** Si la URL resultante carece de ruta de recurso (es decir, es la raíz `https://dominio.com` o `https://dominio.com/`), se lanza `ValueError` para evitar registrar páginas de inicio de proveedores que redireccionan cursos retirados.

### 5.4 Lógica de `content_hash`

Calculado como SHA-256 sobre un JSON compacto (separadores `(",", ":")`) con `sort_keys=True` que contiene los campos descriptivos y pedagógicos normalizados:
```
access_type, authors (lista ordenada), category, course_prerequisites (lista ordenada),
description, educational_level, in_language, keywords (lista ordenada),
name, provider, time_required
```

**Excluidos explícitamente:** `last_seen_at`, `needs_review`, `review_notes`, `image`, `url`, `canonical_url`.

### 5.5 Activación automática de `needs_review`

`needs_review = True` se activa automáticamente si y solo si:
- `description` es `None` o contiene menos de 30 caracteres.
- `in_language` es `None`.
- `category == "Pendiente_Categoria"`.
- Se proporcionó un texto de duración no vacío que no pudo interpretarse como ISO 8601.

*(Nota: La ausencia de `educational_level` no activa `needs_review`, ya que muchos proveedores rigurosos no declaran nivel formal y esto evitará fatiga de revisión manual).*

### 5.6 Taxonomía normativa de 17 categorías

`mappings/vocab_map.yml` declara exactamente las siguientes etiquetas canónicas. Para pistas no canónicas, `Course` evalúa primero el título, luego keywords y por último la pista estructurada; dentro de cada fuente, prevalece la coincidencia léxica más larga y el orden del vocabulario desempata. Las etiquetas paraguas multitemáticas no clasifican por sí solas. Si el título o keywords señalan software, cloud, datos o UX, los términos polisémicos de Ingeniería no secuestran la clasificación tecnológica; las señales físicas específicas siguen disponibles para `#08`. `Pendiente_Categoria` es un centinela interno y no pertenece a la taxonomía.

| # | Código UNESCO CINE-F 2013 | Etiqueta canónica | Marco complementario |
|---:|---|---|---|
| 1 | `0613` | Ciencia de Datos e Inteligencia Artificial | DigComp 2.2 |
| 2 | `0612` | Redes, Cloud y Ciberseguridad | DigComp 2.2 |
| 3 | `0613` | Programación y Desarrollo de Software | DigComp 2.2 |
| 4 | `0414` | Marketing Digital y Comercio Electrónico | DigComp 2.2 · EntreComp |
| 5 | `0011` | Competencias Digitales y Ofimática | DigComp 2.2 · DigCompEdu |
| 6 | `061` | Tecnologías de la Información y la Comunicación (General) | DigComp 2.2 |
| 7 | `04` | Administración de Empresas y Derecho | EntreComp |
| 8 | `07` | Ingeniería, Industria y Construcción | — |
| 9 | `05` | Ciencias Naturales, Matemáticas y Estadística | — |
| 10 | `08` + `052` | Sostenibilidad, Medio Ambiente y Agroalimentación | GreenComp |
| 11 | `09` | Salud y Bienestar | — |
| 12 | `01` | Educación y Pedagogía | DigCompEdu |
| 13 | `021` + `022` + `0232` | Artes, Diseño y Humanidades | Artes, Humanidades, Filología, Literatura y Lingüística |
| 14 | `03` | Ciencias Sociales, Periodismo e Información | — |
| 15 | `0231` | Idiomas | Adquisición de lenguas extranjeras · MCER |
| 16 | `0031` | Desarrollo Personal y Habilidades Transversales | LifeComp |
| 17 | `101`–`104` | Hostelería, Turismo y Servicios | — |

La separación lingüística es intencional: **#13** reúne las áreas CINE-F `021` (artes), `022` (humanidades) y `0232` (filología, literatura y lingüística); **#15** cubre `0231`, es decir, el aprendizaje y adquisición de idiomas conforme a niveles MCER. Los gentilicios de idioma no deben desviar títulos que contengan una señal filológica o literaria explícita.

Los marcos europeos JRC aportan vocabulario transversal y no sustituyen los códigos CINE-F: DigComp 2.2 para competencias digitales, DigCompEdu para competencia digital docente, EntreComp para emprendimiento, LifeComp para competencias personales y sociales, y GreenComp para sostenibilidad.

El inventario completo de sinónimos vigentes, reglas de desambiguación y contrato de datos para rutas formativas se mantiene en [docs/TAXONOMY.md](docs/TAXONOMY.md).

---

## 6. Contrato de Exportación

### 6.1 JSON-LD — Estructura interoperable y compatible con Omeka S REST API v4+

El exportador genera JSON-LD interoperable con Schema.org y Dublin Core, y compatible con la API REST de Omeka S v4+:
- Cada elemento dentro de un array de propiedad **debe incluir `"property_id": "auto"`**.
- Textos literales: `{"type": "literal", "property_id": "auto", "@value": "..."}`.
- URLs y URIs: `{"type": "uri", "property_id": "auto", "@id": "..."}`.
- Propiedades privadas de auditoría: se almacena el hash y la fecha con `"is_public": false`.
- **NO incluir `"o:id"`** dentro de `"@type"` ni `"o:resource_class"`.
- **Regla anti-polución de categorías:** Si `category == "Pendiente_Categoria"`, **se omiten** las propiedades públicas `schema:about` y `dcterms:subject` en el grafo RDF público (evitando ensuciar las facetas de Omeka S y OAI-PMH). El valor se conserva íntegramente en el bloque privado `_cursodex_meta["category"]` y en `review_notes`.

```json
[
  {
    "@context": {
      "o": "http://omeka.org/s/vocabs/o#",
      "schema": "https://schema.org/",
      "dcterms": "http://purl.org/dc/terms/"
    },
    "@type": ["o:Item", "schema:Course"],
    "o:is_public": false,

    "schema:name": [
      {"type": "literal", "property_id": "auto", "@value": "Introducción a Python", "@language": "es"}
    ],
    "schema:url": [
      {"type": "uri", "property_id": "auto", "@id": "https://proveedor.com/cursos/python"}
    ],
    "schema:description": [
      {"type": "literal", "property_id": "auto", "@value": "Aprende los fundamentos de Python...", "@language": "es"}
    ],
    "schema:provider": [
      {"type": "literal", "property_id": "auto", "@value": "Microsoft Learn"}
    ],
    "schema:author": [
      {"type": "literal", "property_id": "auto", "@value": "Jane Doe"}
    ],
    "schema:about": [
      {"type": "literal", "property_id": "auto", "@value": "Programación y Desarrollo de Software"}
    ],
    "schema:keywords": [
      {"type": "literal", "property_id": "auto", "@value": "Python"},
      {"type": "literal", "property_id": "auto", "@value": "Backend"}
    ],
    "schema:timeRequired": [
      {"type": "literal", "property_id": "auto", "@value": "PT4H30M"}
    ],
    "schema:educationalLevel": [
      {"type": "literal", "property_id": "auto", "@value": "Principiante"}
    ],
    "schema:inLanguage": [
      {"type": "literal", "property_id": "auto", "@value": "es"}
    ],
    "schema:isAccessibleForFree": [
      {"type": "literal", "property_id": "auto", "@value": "true"}
    ],
    "schema:educationalCredentialAwarded": [
      {"type": "literal", "property_id": "auto", "@value": "Gratis con certificado"}
    ],
    "schema:coursePrerequisites": [
      {"type": "literal", "property_id": "auto", "@value": "Conocimientos básicos de computación"}
    ],
    "schema:image": [
      {"type": "uri", "property_id": "auto", "@id": "https://proveedor.com/img/python.jpg"}
    ],
    "schema:identifier": [
      {"type": "literal", "property_id": "auto", "@value": "urn:cursodex:sha256:a3f4b2c1...", "is_public": false}
    ],
    "schema:dateModified": [
      {"type": "literal", "property_id": "auto", "@value": "2026-11-24T00:00:00Z", "is_public": false}
    ],

    "dcterms:title": [
      {"type": "literal", "property_id": "auto", "@value": "Introducción a Python"}
    ],
    "dcterms:identifier": [
      {"type": "literal", "property_id": "auto", "@value": "https://proveedor.com/cursos/python"}
    ],
    "dcterms:description": [
      {"type": "literal", "property_id": "auto", "@value": "Aprende los fundamentos de Python..."}
    ],
    "dcterms:publisher": [
      {"type": "literal", "property_id": "auto", "@value": "Microsoft Learn"}
    ],
    "dcterms:creator": [
      {"type": "literal", "property_id": "auto", "@value": "Jane Doe"}
    ],
    "dcterms:language": [
      {"type": "literal", "property_id": "auto", "@value": "es"}
    ],
    "dcterms:subject": [
      {"type": "literal", "property_id": "auto", "@value": "Programación y Desarrollo de Software"}
    ],

    "_cursodex_meta": {
      "canonical_url": "https://proveedor.com/cursos/python",
      "content_hash": "a3f4b2c1...",
      "category": "Programación y Desarrollo de Software",
      "access_type": "free_with_certificate",
      "last_seen_at": "2026-11-24T00:00:00Z",
      "needs_review": false,
      "review_notes": []
    }
  }
]
```

### 6.2 CSV — Estructura tabular interoperable

- Codificación: `utf-8` estándar sin BOM (el BOM rompe tuberías stdout y corrompe la primera columna en `fgetcsv`).
- Separador de columnas: `,` (coma).
- Separador de valores múltiples dentro de celdas: `;` (punto y coma). Los puntos y comas internos dentro de los elementos se sustituyen por comas antes de concatenar.
- Si `category == "Pendiente_Categoria"`, las celdas `schema:about` y `dcterms:subject` se dejan vacías.
- Cabeceras directas en formato `namespace:property`:

```
dcterms:title,dcterms:identifier,dcterms:publisher,dcterms:creator,dcterms:description,dcterms:language,dcterms:subject,schema:name,schema:url,schema:description,schema:provider,schema:author,schema:about,schema:keywords,schema:timeRequired,schema:educationalLevel,schema:inLanguage,schema:isAccessibleForFree,schema:educationalCredentialAwarded,schema:coursePrerequisites,schema:image,canonical_url,content_hash,access_type,needs_review,review_notes,last_seen_at
```

---

## 7. Configuración del Cliente HTTP

```python
# config.py — valores por defecto (sobreescribibles por variables de entorno)
USER_AGENT       = "CursodexBot/1.0 (+https://cursodex.com; academic research index)"
HTTP_TIMEOUT     = 30          # segundos
COURTESY_DELAY   = 1.0         # segundos entre peticiones
FOLLOW_REDIRECTS = True
```

---

## 8. Proveedores y manifiesto (v1.2.11)

La tabla muestra los siete perfiles del manifiesto semilla; AcademiaBID está deshabilitado porque el driver genérico no puede filtrar el estado de matrícula ni las fechas de cierre. La semilla no fija el catálogo de otras ejecuciones: un manifiesto externo la reemplaza por completo.

| # | Provider | Módulo | Estrategia | URL de entrada | `access_type` por defecto |
|---|---|---|---|---|---|
| 1 | **Microsoft Learn** | `ms_learn.py` | API REST JSON (`learningPaths`; módulos opt-in) | `https://learn.microsoft.com/api/catalog/?locale=es-es` | `Gratis con certificado` (`fixed`) |
| 2 | **OpenLearn (The Open University)** | `openlearn.py` | Sitemap `.xml.gz`, `extruct` y fallback OpenGraph/DOM | `https://www.open.edu/openlearn/free-courses/full-catalogue` | `Gratis con certificado` (`fixed`) |
| 3 | **Aprende.org** | `aprende.py` | API JSON pública con detalle perezoso | `https://aprende.org/cursos` | `Gratis con certificado` (`fixed`) |
| 4 | **Cisco Networking Academy** | `netacad.py` | Playwright SPA; tarjetas filtradas por precio explícito | `https://www.netacad.com/courses/all-courses` | `Gratis con certificado` (`fixed`) |
| 5 | **CognitiveClass.ai** | declarativo | `html_catalog`; filtro nativo `type[]=course` | `https://cognitiveclass.ai/courses?type%5B%5D=course&sort%5B%5D=featured` | `Gratis con certificado` (`detect`) |
| 6 | **AcademiaBID** | declarativo | `html_catalog`; categorías Moodle 95, 96 y 103 (perfil deshabilitado) | `https://aulavirtual.iadb.org/course/index.php?categoryid=95&lang=es` | `Gratis sin certificado` (`detect`) |
| 7 | **Santander Open Academy** | declarativo | `sitemap_json_detail`; API JSON pública por slug | `https://app.santanderopenacademy.com/sitemaps/lms-courses-es.xml` | `Gratis con certificado` (`fixed`) |

### 8.1 Manifiesto, drivers y ejecución de estrategias

En cada ejecución existe **un solo manifiesto activo**, sin overlays ni fusiones ocultas. La precedencia es `--providers-file <ruta>` > `CDEXER_PROVIDERS_FILE` > `mappings/providers.yml`. El último es la semilla incluida en el repositorio y solo se usa cuando no se especifica otra fuente. Si se selecciona una ruta externa, la semilla queda completamente ignorada: el manifiesto externo gobierna el 100 % del catálogo, incluidos los proveedores semilla que el operador decida editar, deshabilitar con `enabled: false` o eliminar. Por ello, un perfil eliminado no permanece activo como adaptador Python fantasma. `enabled: false` lo excluye de `--provider all`; una invocación por ID requiere `--allow-disabled`.

El manifiesto autoritativo declara IDs, nombres canónicos, URLs base, hosts permitidos, idioma predeterminado, tipo de acceso predeterminado y modo de resolución, límites recomendados, requisitos de navegador, sensibilidad WAF y estrategias ordenadas. `core/manifest.py` valida cada entrada con Pydantic v2, comprueba los drivers y parámetros, y rechaza IDs/nombres duplicados y colisiones entre hosts iguales o padre/subdominio. El CLI deriva exclusivamente del manifiesto activo `cdexer providers`, los nombres admitidos y la ejecución de `--provider all`.

La política declarativa de credenciales tiene dos modos:
- **`access_type_mode: fixed`:** todos los cursos gratuitos del proveedor heredan `default_access_type`. Cursos de pago (`price > 0` o `isAccessibleForFree: false`) siguen omitiéndose antes de consumir `--limit`.
- **`access_type_mode: detect`:** el driver/conector infiere curso por curso el tipo desde metadatos o HTML y conserva `Gratis con certificado`, `Gratis sin certificado` o `Gratis con certificado de pago`. `default_access_type` solo se usa si la ficha no contiene señales explícitas.

Los cuatro perfiles originales de la semilla declaran `default_access_type: Gratis con certificado` y `access_type_mode: fixed`. CognitiveClass y AcademiaBID usan `detect`; Santander asigna la credencial gratuita con certificado en modo fijo. AcademiaBID permanece deshabilitado hasta que se pueda comprobar declarativamente matrícula abierta y vigencia. Un manifiesto externo puede definir otros proveedores y políticas. `BatchQualityGate` no filtra por credencial: acepta cualquiera de los tres `AccessType` si `is_accessible_for_free` es `true`; únicamente descarta cursos cuyo acceso no sea gratuito.

`core/drivers.py` registra drivers específicos y los declarativos `sitemap_jsonld`, `sitemap_html`, `sitemap_json_detail`, `jsonld_itemlist`, `html_catalog` y `rss_catalog`. `sitemap_jsonld` extrae `schema:Course` desde sitemaps XML/XML.GZ e índices. `sitemap_html` descubre desde sitemaps/robots y combina extracción estructurada, JSON de hidratación SSR y selectores/DOM. `sitemap_json_detail` conserva la URL del sitemap como URL canónica, extrae el slug de la ruta y consulta un endpoint JSON HTTPS con el transporte seguro de `Crawler`; sus hosts se validan contra `allowed_hosts`, y `record_path`/`field_map` declaran los campos que se normalizan. `learning_goals` y `keywords` pueden alimentar el clasificador, pero la prosa de objetivos no se exporta como keywords. `jsonld_itemlist` descubre `ItemList` / `CollectionPage` y puede seguir las fichas; `html_catalog` sigue enlaces y paginación limitada, incorpora URLs mismas-origen publicadas por XHR JSON y usa `info.php` al detectar que `view.php` conduce a autenticación; `rss_catalog` descubre fichas desde RSS 2.0 o Atom. El descubrimiento genérico conserva IDs en query strings (`id`, `course_id`, `cid`, `categoryid`, `path_id`, `collection_id`), reconoce slugs de una sección solo cuando aparecen en clusters de tarjetas repetidas del contenido principal, y relega o descarta navegación cuando hay candidatas de contenido. Las tarjetas verificadas aportan pistas de título, resumen y metadatos al parseo de ficha; el rescate ante login requiere un resumen curricular único de al menos 80 caracteres. `probe` reemplaza candidatas fallidas dentro de sus presupuestos y valida un perfil sugerido cuyas semillas incluyen las muestras confirmadas, preservando la paridad con `StrategyRunner`. Se permiten hasta dos saltos de catálogo/categoría/ficha. En un `sitemapindex`, prioriza sub-sitemaps curriculares y descarta rutas de blog/noticias antes de gastar el presupuesto. Los perfiles genéricos funcionan sin clase Python cuando no necesitan una API o transformación específica.

`CoursehoodGate` es la compuerta previa a la emisión de cursos genéricos. Rechaza tipos JSON-LD de catálogo sin evidencia individual, títulos genéricos y listados multi-ficha. Primero acepta datos estructurados JSON-LD/Microdata o SSR con candidatos de curso; después admite selectores CSS configurados con título real y descripción de al menos 40 caracteres. El fallback DOM solo opera con `allow_dom_fallback`, coincidencia `url_include`, ruta permitida, título de `<h1>`, `<h2>` principal u OpenGraph, descripción de al menos 60 caracteres y dos señales curriculares en ES/EN/PT/FR; las descripciones DOM idénticas se filtran en el lote. El enriquecimiento de idioma, nivel, duración y categoría se limita a valores explícitos de metadatos o contenido etiquetado. OpenGraph solo aporta enriquecimiento, nunca evidencia suficiente por sí misma. Los patrones permiten literales escapados y repetición acotada de una clase de caracteres, no cuantificadores ilimitados.

`core/strategy.py::StrategyRunner` ejecuta las estrategias secuencialmente, conserva el código de salida `2` para resultados vacíos limpios y solo permite repetir un host bloqueado cuando la estrategia siguiente declara `fallback_on_waf` o usa `transport: browser`; un desafío en el navegador abre el circuito del host. `--skip-waf-sensitive` omite proveedores marcados como sensibles al ejecutar todos.

`core/crawler.py::ResponseGuard` falla rápido ante estados definitivos y desafíos, aplica reintentos limitados a fallos transitorios y rechaza HTML cuando se esperaba JSON/XML. `core/quality.py::BatchQualityGate` valida título, URL/host, proveedor, acceso gratuito e idioma; no rechaza ningún tipo válido de `AccessType`. Descripción, categoría, nivel y duración son datos descriptivos opcionales y no eliminan cursos válidos.

`is_placeholder_course_title()` descarta títulos internos exactos como `Dummy`, `Capacitate Assets` y placeholders de staging. Los adaptadores aplican el filtro antes de contar `--limit`, y `BatchQualityGate` lo conserva como red de seguridad. Las expresiones no coinciden con nombres legítimos como `Unit Testing en Python` o `Gestión de Digital Assets`. Aprende.org limpia solo saludos al inicio y frases promocionales al cierre de la descripción; si solo queda la muletilla, conserva `description=None`.

El comando principal es `cdexer`; `cursodex` se conserva como alias de compatibilidad. Ambos aceptan `--version` y `-V`, que emiten `cdexer 1.2.11` en `stdout`, terminan con código `0` y no generan `run_summary`.

El crawler acepta solo HTTPS, rechaza credenciales, destinos locales o direcciones IP no públicas, valida cada salto de redirección y limita respuestas a 64 MiB y 240 segundos por solicitud. Tras validar DNS, el transporte HTTPX conecta a una IP pública fijada y conserva el hostname solicitado para SNI y validación del certificado TLS. Playwright configura reglas de resolución DNS a IPs validadas, desactiva el proxy del sistema y bloquea solicitudes a hosts no fijados; las navegaciones de documento se presupuestan por separado de hasta 80 subrecursos por página. La espera de hidratación está limitada a 3,5 segundos y solo ocurre en páginas con señales dinámicas y menos de tres enlaces de detalle. El probe aplica el mismo principio de pinning por solicitud y redirección. Estas medidas cierran la brecha entre validar una respuesta DNS y conectarse a una resolución posterior.

Los reintentos ante `429`/`503` solo respetan `Retry-After` de hasta 15 segundos que quepa en el deadline. Los sitemaps usan `defusedxml`; gzip se lee con límite descomprimido y los índices tienen límites de profundidad, tamaño y un presupuesto global de 50.000 URLs descubiertas. Las fichas duplicadas por `canonical_url` se eliminan antes de exportar; CSV elimina controles y saltos de línea rotos.

### 8.1.1 Sondeo y gestión del manifiesto

En v1.2.1, el límite de `probe` se aplica a páginas/documentos; Playwright permite hasta 80 subrecursos validados por página. La espera dinámica dura como máximo 3,5 segundos, solo se activa ante señales JS con menos de tres enlaces de detalle y puede recoger URLs same-origin de respuestas JSON XHR.

`cdexer probe <seed_url> [--json]` evalúa de forma acotada un sitio público: promueve una semilla `http://` a HTTPS, valida y fija IPs públicas en cada salto, permite hasta cinco redirecciones iniciales entre hosts, usa un deadline máximo de 20 segundos, un timeout máximo de ocho segundos por solicitud, un máximo de 12 solicitudes y 4 MiB por respuesta HTTP; la muestra tiene como máximo ocho fichas. Detecta proveedores que ya cubren el host de origen/final y distingue CDN pasivo de bloqueos/challenges WAF. `--json` incluye `final_url`, `score`, `extraction_hit_rate`, muestras intentadas y válidas, `compatible`, `diagnostic_reason`, `existing_provider_match`, `cdn_detected`, `waf`, hosts de catálogos externos, candidatos y motores. `score` promedia calidad solo entre cursos válidos; la compatibilidad exige dos cursos válidos, o uno cuando solo hay un candidato. Si HTTP entrega 2xx insuficiente o 403/503 sin desafío y `--try-browser` está activo, puede renderizar semilla y fichas; un desafío WAF no se reintenta. En Playwright se abortan imágenes, medios y fuentes, se fijan hosts de subrecursos públicos verificados y se bloquean subrecursos sin pin. El sondeo es la única parte de este flujo que visita la fuente; `providers validate` no hace solicitudes de red.

Flujo recomendado para alta sin código Python:

1. Ejecutar `cdexer probe <seed_url> --json` y guardar el informe.
2. Revisar manualmente las muestras, dominios permitidos, rutas sugeridas y perfil `suggested_provider`; una puntuación no garantiza calidad ni exhaustividad.
3. Preparar un archivo de manifiesto destino existente y válido. Si parte de la semilla, copiar `mappings/providers.yml`; después, esa copia será la fuente única y no se fusionará con la semilla.
4. Ejecutar `cdexer providers set --providers-file <ruta> --from-json <informe>`. Se acepta el informe completo de probe; el comando extrae el perfil sugerido y añade o actualiza su ID.
5. Ejecutar `cdexer providers validate --providers-file <ruta>` y después `cdexer run --provider <id> --providers-file <ruta>`.

`cdexer providers list|validate|set|remove` gestiona el manifiesto seleccionado. `set` y `remove` validan el documento final y lo escriben en un `.part` dentro del mismo directorio, con `flush`, `fsync` y reemplazo atómico; un fallo no deja un manifiesto parcialmente escrito. Sin subcomando, `cdexer providers` y `cdexer providers --format json` conservan la lista clásica.

En `0.9.4`, el matching de categorías usa un índice tokenizado y patrones de frontera precompilados, conservando el desempate histórico por especificidad y orden. Las colisiones entre categorías se retiran de las apariciones posteriores; el texto del modelo se normaliza a NFC y la ruta canónica colapsa barras repetidas. El clasificador debe mantenerse por debajo de 2.5 segundos para 2.000 llamadas en la prueba de regresión.

### 8.2 Streaming JSONL y recuperación

`-f jsonl` escribe cada curso como JSON compacto en una línea UTF-8 terminada en LF. `.jsonl.gz` usa gzip y `.jsonld.gz` comprime JSON-LD; los lotes JSONL finalizan con un único `_cursodex_batch_eof` que incluye versión de esquema, proveedor, UUID de corrida, cantidad, errores de URL, SHA-256 de las líneas de cursos, `enumeration_complete` y `full_catalog`. El último es opcional al leer lotes históricos y solo es verdadero para una enumeración completa sin filtros. `verify_jsonl_batch()` valida integridad y rechaza lotes incompletos por defecto; el publicador puede validar un lote intencionalmente parcial cuando `--limit > 0`, conservando `enumeration_complete: false` y `full_catalog: false`. Las salidas a archivo se publican atómicamente y el CLI nunca sustituye un destino por un lote vacío.

Para JSONL, los drivers y `StrategyRunner.run_streaming()` procesan cursos iterativamente, validan el lote con memoria acotada y aíslan el staging de cada estrategia; un intento fallido no se mezcla con la siguiente estrategia. El curso ya validado se reconstruye desde el staging sin volver a ejecutar el clasificador. `--limit 0` representa el catálogo completo; un límite positivo publica hasta ese número de cursos y etiqueta el lote como parcial cuando efectivamente detiene el recorrido. Si el catálogo se agota antes del límite, `enumeration_complete` puede ser true y `full_catalog` sigue siendo false. Sin límite, `html_catalog`, `sitemap_html` y `jsonld_itemlist` marcan la enumeración completa solo cuando agotan limpiamente las páginas/URLs descubiertas, no hay errores de URL y no se supera el tope de descubrimiento. `--resume` conserva registros completos en `<output>.resume.jsonl`, recorta una última línea incompleta y salta URLs ya procesadas; el control de calidad usa el lote acumulado y cada archivo se lee/trunca una sola vez. `--since` omite entradas de sitemap cuyo `<lastmod>` válido sea anterior a la fecha solicitada, mientras entradas sin fecha válida se incluyen conservadoramente. `--cache-dir` permite reutilizar los detalles de Aprende.org.

### 8.3 Streaming e integridad de archivos

CSV y JSON-LD serializan un registro a la vez. Para las salidas a archivo, los tres exportadores escriben primero en un `.part` del mismo directorio, vacían y sincronizan el archivo y solo entonces lo publican mediante reemplazo atómico; cualquier excepción elimina el temporal y conserva el destino anterior. JSON-LD se emite como un array con un elemento por registro y CSV conserva su encabezado de 27 columnas. JSONL conserva su footer de lote y validación previa a la publicación.

Las fuentes declaradas solo en el manifiesto activo funcionan sin clase Python cuando sus estrategias usan drivers genéricos registrados. El flujo de alta recomendado es `cdexer probe <seed_url> [--json]` → revisión humana del perfil → `cdexer providers set --providers-file <ruta> --from-json <informe>` → `cdexer providers validate --providers-file <ruta>` → `cdexer run --provider <id> --providers-file <ruta>`. Una fuente que requiere una API específica, navegación propia o transformación particular necesita un conector dedicado.

Para pistas no canónicas, la resolución prioriza el título, después keywords y finalmente la categoría estructurada; las etiquetas paraguas solo sirven como fallback. Aprende conserva `sector.name` como keyword y solicita el detalle si falta descripción o la categoría del listado queda pendiente. Si sigue sin clasificación, el modelo aplica inferencia léxica local y ponderada sobre slug y descripción; no realiza peticiones y mantiene `Pendiente_Categoria` ante empates o ausencia de evidencia.

### 8.4 Notas específicas por proveedor

**Microsoft Learn (`ms_learn.py`):**
- La API devuelve colecciones separadas: `learningPaths`, `modules`, `courses`.
- Extraer exclusivamente **`learningPaths`** por defecto (itinerarios completos de varias horas). Los `modules` se extraen solo con flag `--enable-modules`.
- Campos de API: `duration_in_minutes` (con fallback defensivo a `durationInMinutes`), `levels[]`, `products[]`, `roles[]`.

**OpenLearn (`openlearn.py`):**
- Intenta el sitemap de cursos comprimido por HTTPX y usa la paginación del catálogo como respaldo.
- Ante un 403/huella Cloudflare HTTP, permite una estrategia Chromium configurada; recupera `robots.txt` y el sitemap anunciado en un solo contexto/página, y descarga los detalles mediante `fetch` del navegador. La respuesta del navegador se considera terminal si contiene un desafío/CAPTCHA.
- Las fichas probadas no exponen necesariamente `schema:Course`; se combina OpenGraph con DOM para nivel, duración, tema e idioma.
- Las fichas pueden señalar certificados o insignias explícitamente; el modo fijo del manifiesto asigna `Gratis con certificado` también cuando falta texto de credencial.
- Tras un 403/desafío de HTTPX, solo se permite la estrategia alternativa declarada o Chromium configurado en el manifiesto. Si Chromium encuentra un desafío/CAPTCHA, se detiene y reporta el bloqueo sin intentar eludirlo.

**Aprende.org (`aprende.py`):**
- Usa `Crawler` y acepta la lista raíz vigente o contenedores `courses`, `data` e `items`; consulta detalles solo para cursos que se van a emitir con descripción ausente o menor de 20 caracteres. Un detalle sin descripción suficiente se conserva honestamente y queda sujeto a revisión.

**Cisco Networking Academy (NetAcad; `netacad.py`):**
- Renderiza por defecto el catálogo SPA y pagina hasta agotar las tarjetas, deduplicando URLs con un tope anti-bucle. Descarta tarjetas sin precio gratuito explícito y no consulta endpoints bloqueados de detalle. En el modo fijo configurado, las fichas gratuitas heredan `Gratis con certificado`, incluso si la tarjeta no lo menciona.

**Proveedor retirado — HubSpot Academy:**
- `providers/hubspot.py` se trasladó a `legacy/` y queda fuera de Git. El sondeo confirmó que el sitemap ya no publica rutas `/courses/` y que la página española servía una shell SPA sin datos de curso aprovechables en estático.

---

## 9. Crawler BFS Genérico

El crawler BFS (`core/crawler.py::crawl_site`) está **desactivado por defecto**.
- Se activa únicamente con `--enable-bfs`.
- Si se pasa una URL sin adaptador conocido y sin `--enable-bfs`, el CLI emite error en `stderr` y finaliza con código `1`.

---

## 10. Gestión de Dependencias con `uv`

```bash
uv add <paquete>
uv add --dev <paquete>
uv sync --frozen --link-mode=copy
uv run cdexer run --provider ms_learn --limit 5 --output -
uv run pytest -v
uv run ruff check .
```

---

---

## 11. Referentes Arquitectónicos y Aprendizajes de Terceros

Las decisiones de diseño de Cursodex integran lecciones de los principales agregadores educativos abiertos:

1. **OERSI (`oersi-etl`) y Perfil AMB (`dini-ag-kim/amb`):**
   - *Separación estricta entre facetas y etiquetas:* `schema:about` (`category`) provee una categoría controlada única y normalizada para navegación temática; `schema:keywords` retiene las etiquetas libres del proveedor para el futuro recomendador de rutas con IA.
   - *Hibridación CINE-F 2013 + marcos europeos JRC:* Las 17 categorías cubren los bloques CINE-F `00`–`10` con especialización digital, sostenibilidad y la separación lingüística `0231`/`0232`; DigComp 2.2, DigCompEdu, EntreComp, LifeComp y GreenComp aportan vocabulario transversal.

2. **MOOChub (`schema:Course` interoperable):**
   - Estandarización de duraciones a ISO 8601 (`PT2H30M`), distinción explícita de credencial en `schema:educationalCredentialAwarded` e indexación de la ficha canónica permanente del curso, evitando duplicidad por ediciones temporales (`CourseInstance`).

3. **ELIXIR TeSS (`TeSS_scrapers`):**
   - *Detección de cursos retirados:* Registro de `last_seen_at` para triaje de bajas. Rechazo estricto de URLs redirigidas a la portada (`https://proveedor.com/`) que ocultan errores 404.
   - *Secuenciación pedagógica:* Captura de `course_prerequisites` (`schema:coursePrerequisites`) como base para el ordenamiento de rutas formativas sin alucinaciones de IA.

4. **Class Central (Trampa del "Falso Gratis"):**
   - Validación estricta contra cursos con muros de pago o pruebas temporales ("7 días gratis") declarados engañosamente como gratuitos. Distinción rigurosa de 3 estados de `AccessType`.

5. **Cumplimiento Legal UE (Derecho *sui generis* de bases de datos):**
   - Indexación de metadatos factuales, truncado limpio de `description` a ≤ 350 caracteres para evitar apropiación indebida de contenido promocional extenso, User-Agent identificable y pausas de cortesía.

6. **Omeka S y OAI-PMH:**
   - Espejo mandatorio en Dublin Core (`dcterms:*`) para compatibilidad nativa con cosechadores `oai_dc`. Prohibición de `PATCH` destructivo en Omeka S REST API (adopción de Read-Merge-PUT).

---

## 12. Ecosistema Cursodex y TFM — contexto externo

La arquitectura siguiente describe el sistema desplegado a diciembre de 2026; no amplía las dependencias ni las responsabilidades de este CLI. El flujo tiene dos entradas operativas:

```text
Captura programada: n8n -> Runner -> cdexer -> validación y Read-Merge-PUT -> Omeka S
Carga administrativa: DexIngest -> dexgrid.sock -> Runner -> validación y Read-Merge-PUT -> Omeka S
```

### Captura e ingesta

n8n orquesta la captura semanal. Runner mantiene la cola serializada y el estado operacional en `state.sqlite`, invoca `cdexer` 1.2.11 para extracción determinista/estructurada y valida lotes y su completitud. En Omeka, las actualizaciones son Read-Merge-PUT; no se usa `PATCH`, y los cursos nuevos nacen privados. DexIngest 1.1.0 proporciona la UI de carga administrativa, sondas de proveedores y gestión auditada de tombstones a través de `dexgrid.sock`. Esas funciones administrativas no forman parte de `cdexer`.

### Autoridad catalográfica y curación

- **L0 — Omeka S 4.2.0, PHP 8.4 y MariaDB:** catálogo RDF `schema:Course`; los vocabularios se resuelven por término canónico único y `resource.is_public` es la autoridad exclusiva de visibilidad.
- **L1 — DexProfiles 1.0.0:** `dexprofiles_items` conserva un overlay HITL editable de 21 campos según `deep_profile.schema.json`. `human_locked`, `regen_requested` y `regen_note` gobiernan revisión/regeneración. `ProposalSyncBridge` mantiene la auditoría humana `dexprofiles_human_audit`. Delta Sync usa `GET /admin/dex-profiles-api/profiles?summary=1`, `sync_digest`, `embedding_dim` y el resultado idempotente `unchanged`. El lanzador manual admite `0..1000` y telemetría `Paso 1/6`–`6/6`. El panel de proveedores/keys es exclusivo de `global_admin`; las keys son write-only. El contrato de rotación existe, pero el corte operativo no encontró un `ai_config.json` provisionado: no se afirma que haya keys o proveedor multiproveedor configurados.
- **L1.5 — DexGrid 1.1.0:** `dexgrid_ai_proposals` guarda propuestas `ProposalBatch v1` con estados `pending`, `applied` y `dismissed`. `ProposalStore::importBatch` y `pruneUnseenPending` protegen las propuestas humanas de `dexprofiles_human_audit`. `LifecyclePolicy` y el carrito de curación separan revisión, Dry-run, Apply y Rollback mediante `dexgrid.sock`; importar una propuesta no la aplica.

### Perfiles, rutas y proveedores de IA

`dexpaths` corre con Python 3.12 y `uv`; `dexpaths.sqlite` conserva `items`, `path_item_refs` y `retired_cohorts`. Los embeddings permanecen fijados a `gemini-embedding-001` y 3.072 dimensiones, separados del proveedor LLM de generación estructurada. El runtime admite Gemini y proveedores compatibles con OpenAI; su configuración, cuando se provisiona, usa un keyring write-only `ai_config.json` con modo `0600`. Los endpoints compatibles deben ser HTTPS y validarse contra SSRF. `PinnedOmekaTransport` conserva SNI y TLS estricto con origin pinning frente al WAF. El daemon `cursodex-dexpaths.service` usa `dexpaths.sock` con modo `0600`; el timer diario `cursodex-dexpaths-cycle.timer` ejecuta `--limit 500` a las 10:05 Europe/Berlin. `dexpaths` prepara perfiles y propuestas para revisión humana: no publica cursos por inferencia.

### Presentación y operación

El tema público es `cursodex-foundation`; `web-cache` es regenerable. El respaldo diario de las 02:15 Europe/Berlin incluye MariaDB, una copia caliente `.backup()` validada de `state.sqlite` y `dexpaths.sqlite`, y excluye `.env*` y `ai_config.json`. La poda diaria está programada para las 04:15. Los servicios operan sin privilegios como `cursodex:cursodex`, con aislamiento de `systemd`; ningún componente requiere `root:root`.

Esta sección es contexto del ecosistema/TFM, no un procedimiento de operación ni una dependencia del paquete. Los contratos operativos detallados y los datos específicos de la instancia se mantienen fuera de este repositorio público.

---

*Fin de ARCHITECTURE.md.*
