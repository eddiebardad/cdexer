# PLAN.md — Hoja de Ruta Maestra End-to-End: Cursodex

**Documento de Gobernanza y Plan Maestro de Implementación**  
**Proyecto:** Cursodex — proyecto de máster para la extracción e interoperabilidad de metadatos de cursos abiertos
**Versión:** 1.2.10 (H6.17 implementado; Pasos 4A–4C completados)
**Fecha de corte:** 12 de diciembre de 2026 | **Hito Final:** 30 de abril de 2027<br>
**Referencias normativas:** [ARCHITECTURE.md](./ARCHITECTURE.md), [.agent/rules/cursodex.md](./.agent/rules/cursodex.md)

> **Alcance:** este plan distingue el CLI autónomo de la arquitectura desplegada del TFM. `cdexer` no requiere servidor, base de datos externa, n8n, Omeka S ni módulos administrativos. La sección 1 fija el estado real del ecosistema según las referencias operativas consolidadas el 12-12-2026; las secciones posteriores de hitos conservan contexto de planificación y no sustituyen esa fotografía vigente.
>
> **Release preparado del CLI:** `cdexer v1.2.10`; `cursodex` se conserva como alias de compatibilidad. H6.7 amplía el descubrimiento genérico a catálogos Moodle/Totara, H6.8 precisa la publicación de lotes limitados, H6.9 incorpora entradas multilingües y normalización ISO, H6.10 desacopla el presupuesto de páginas de navegación del de fichas y habilita lotes limitados parciales no vacíos, H6.11 conserva la paginación genérica y repara la hidratación pública de NetAcad, H6.11b prioriza fichas pendientes, H6.12 valida el idioma de cada curso, H6.13 hace que el límite de `html_catalog` cuente cursos válidos y admite códigos ISO 639-3, H6.16 limpia créditos y recortes de sinopsis y filtra ruido de CMS/interfaz en keywords, y H6.17 añade consulta declarativa de detalles JSON por slug desde sitemaps.

Los módulos administrativos opcionales de Omeka S [DexIngest](https://github.com/eddiebardad/dexingest), para ingesta de lotes y gestión de proveedores, y [DexGrid](https://github.com/eddiebardad/dexgrid), para curación tabular masiva, simulación *dry-run* y reversión, pertenecen al despliegue externo. El CLI es autónomo y no depende de ellos.

---

## 1. Contexto Global y Filosofía Arquitectónica del Sistema

Cursodex es el TFM de un catálogo abierto e interoperable de cursos gratuitos. `cdexer` 1.2.10 es únicamente el motor/CLI autónomo de extracción; la instalación y ejecución del paquete no dependen de la infraestructura externa.

### 1.1 Captura e ingesta

Hay dos entradas operativas distintas:

```text
Captura semanal: n8n -> Runner -> cdexer -> validación -> Omeka
Carga administrativa: DexIngest -> dexgrid.sock -> Runner -> validación -> Omeka
```

n8n orquesta la captura semanal. Runner mantiene la cola serializada y `state.sqlite`, invoca `cdexer` 1.2.10, valida los lotes y aplica Read-Merge-PUT a recursos existentes; no usa `PATCH`. Los cursos nuevos se crean privados. DexIngest 1.1.0 brinda la UI de ingesta, sondas de proveedores y gestión auditada de tombstones a través de `dexgrid.sock`. El CLI produce extracción determinista/estructurada y no escribe en Omeka.

### 1.2 L0 — Catálogo canónico

Omeka S 4.2.0 sobre PHP 8.4 y MariaDB conserva el catálogo RDF `schema:Course`. Los términos de vocabulario se resuelven de manera canónica; la autoridad exclusiva de visibilidad es `resource.is_public`. Los siete pares Schema.org/Dublin Core mantienen su valor y tipo contractual. Las relaciones de sitio/conjunto, thumbnail, slug y datos curatoriales se preservan durante los merges.

### 1.3 L1 — DexProfiles y ficha profunda HITL

DexProfiles 1.0.0 mantiene el overlay de 21 campos `dexprofiles_items`, conforme a `deep_profile.schema.json`, separado del RDF de Omeka. `human_locked`, `regen_requested` y `regen_note` gobiernan la revisión y la regeneración acotada. `ProposalSyncBridge` conserva la auditoría humana `dexprofiles_human_audit`. Delta Sync usa `GET /admin/dex-profiles-api/profiles?summary=1`, `sync_digest`, `embedding_dim` y la respuesta idempotente `unchanged`. El lanzador manual acepta `0..1000` y expone progreso `Paso 1/6`–`6/6`. El panel de proveedores y keys está limitado a `global_admin`; las keys son write-only. La referencia operativa no encontró un `ai_config.json` provisionado en este corte, así que no se afirma que haya keys guardadas ni un proveedor LLM activo.

### 1.4 L1.5 — DexGrid y propuestas curatoriales

DexGrid 1.1.0 conserva en `dexgrid_ai_proposals` propuestas `ProposalBatch v1` con estados `pending`, `applied` y `dismissed`. `ProposalStore::importBatch` y `pruneUnseenPending` protegen las propuestas humanas identificadas por `dexprofiles_human_audit`. `LifecyclePolicy` y el carrito revisado separan revisión, Dry-run, Apply y Rollback mediante `dexgrid.sock`; importar una propuesta no la aplica.

### 1.5 Motor semántico y perfiles/rutas

`dexpaths` usa Python 3.12, `uv` y SQLite (`items`, `path_item_refs`, `retired_cohorts`). Los embeddings permanecen fijados a `gemini-embedding-001`, dimensión 3.072, separados del proveedor LLM de generación estructurada. El runtime admite Gemini y proveedores compatibles con OpenAI, incluido OpenRouter, OpenAI, DeepSeek y Groq; la configuración multiproveedor, cuando se provisiona, usa el keyring write-only `ai_config.json` con modo `0600`. Los endpoints compatibles deben usar HTTPS y validación SSRF. `PinnedOmekaTransport` conserva SNI y TLS estricto con origin pinning. El daemon `cursodex-dexpaths.service` expone `dexpaths.sock` en modo `0600`; el timer diario `cursodex-dexpaths-cycle.timer` ejecuta `--limit 500` a las 10:05 Europe/Berlin. Los perfiles y rutas alimentan propuestas sujetas a revisión; no se publican cursos por inferencia.

### 1.6 Presentación, respaldos y seguridad operativa

El tema activo es `cursodex-foundation`; `web-cache` es regenerable. El backup diario de las 02:15 Europe/Berlin incluye MariaDB y copias calientes `.backup()` verificadas de `state.sqlite` y `dexpaths.sqlite`; excluye `.env*` y `ai_config.json`. La poda está programada a las 04:15. Los servicios operan como `cursodex:cursodex`, sin procesos `root:root`, y usan sandboxes de `systemd`.

Los contratos operativos detallados, evidencia de despliegue y datos específicos de la instancia se mantienen fuera de este repositorio público. Esta sección documenta el estado externo del TFM y no convierte el CLI en una herramienta de administración de infraestructura.

---

## 2. Estado Actual Exacto del Repositorio (Snapshot v1.2.10)

**[Alcance: este repositorio — Extractor CLI]**

### 2.1 Componentes 100% Terminados y Verificados en Producción

El repositorio ha superado los **Pasos 1, 2, 3, 4A–4C, H6.1 y H6.3**, con validación de pruebas offline, lint y tipado:

* **Gestión de Entorno y Gobernanza (`pyproject.toml`, `uv.lock`):**
  * Entorno totalmente gestionado por `uv` (`link-mode = "copy"`), con paquete instalable y versión de release `1.2.10`.
  * Dependencias fijadas y reproducibles para HTTP (`httpx`, `playwright`), extracción (`extruct`, `beautifulsoup4`, `lxml`, `lxml-html-clean`, `html5lib`), modelo (`pydantic`, `pyyaml`) y CLI (`typer`, `click`, `typing-extensions`).
  * Dependencias de desarrollo completas (`pytest`, `pytest-httpx`, `respx`, `ruff`, `mypy`).

* **Modelo Semántico Estático (`schemas/models.py`):**
  * Modelo Pydantic v2 estático con inmutabilidad de validación segura (`object.__setattr__`).
  * Canonización estricta de URLs (`canonicalize_url()`): forzado de esquema `https`, dominios en minúsculas, stripping de puertos por defecto (`:80` y `:443`), eliminación de parámetros de rastreo (`utm_*`, `fbclid`, etc.), preservación y ordenación de query params legítimos y trampa anti-redirección de portada (rechaza rutas raíz vacías).
  * Sanitización factual de textos y listas: `clean_text_field()` y `clean_and_dedup_list()` limpian entidades HTML (`html.unescape`), retiran etiquetas HTML y colapsan espacios en blanco en `name`, `provider`, `authors`, `keywords` y `course_prerequisites`.
  * Filtro anti-falsos gratis: rechaza inmediatamente cualquier curso con `is_accessible_for_free=False`.
  * Normalización temporal: duraciones en español, inglés, portugués y francés a ISO 8601 (`PT4H30M`), soporte para días y rechazo de duraciones negativas; para rangos explícitos se usa el límite superior. Fechas en `last_seen_at` forzadas a `datetime.UTC`.
  * Normalización de idioma a subetiqueta primaria BCP 47, prefiriendo ISO 639-1 y admitiendo ISO 639-3 cuando no existe código de dos letras.
  * Validación e higienización de imágenes: resolución de rutas relativas con `urljoin()` contra `canonical_url` y descarte a `None` de esquemas inseguros o inválidos.
  * Determinismo de cambio (`content_hash` SHA-256): cubre todos los campos descriptivos y pedagógicos (`name`, `provider`, `authors`, `category`, `keywords`, `access_type`, `educational_level`, `time_required`, `in_language`, `description`, `course_prerequisites`) ordenando listas de forma insensible a mayúsculas (`key=str.lower`). Excluye explícitamente `last_seen_at`, `needs_review` y notas.
  * Idempotencia comprobada: `Course.model_validate(c.model_dump())` produce un modelo idéntico con el mismo hash.

* **Vocabulario Controlado Jerárquico (`mappings/vocab_map.yml`):**
  * Taxonomía de 17 categorías canónicas que cubre los bloques CINE-F 2013 `00`–`10`, incluida la separación de `0232` (Filología, Literatura y Lingüística) frente a `0231` (adquisición de idiomas).
  * Alineación complementaria con DigComp 2.2, DigCompEdu, EntreComp, LifeComp y GreenComp.
  * Resolución léxica por coincidencia más larga con límites de palabra (`match_synonym_boundary`); el orden del vocabulario desempata coincidencias igual de específicas.
  * Términos de entrada por idioma (`es`/`en`/`pt`/`fr`) alineados con las 17 etiquetas canónicas mediante límites estrictos de palabra (`match_synonym_boundary`); la modalidad de entrega no clasifica por sí sola como educación.
  * Sinónimos específicos agregados para IoT, Cisco Packet Tracer, Power Platform, Power Apps, Ventas y Atención al Cliente.

* **Contrato de Exportación JSONL, JSON-LD y CSV (`exporters/`):**
  * `JSONLDExporter`: Genera estructura compatible con la API REST de Omeka S v4+. Inyecta `"property_id": "auto"` en cada nodo, `"o:is_public": false`, propiedades de auditoría privadas (`"is_public": false`), espejo Dublin Core para OAI-PMH (`dcterms:*`) y bloque privado `_cursodex_meta`.
  * **Regla anti-polución semántica:** Si `category == "Pendiente_Categoria"`, se omiten `schema:about` y `dcterms:subject` en el grafo público tanto en JSON-LD como en CSV para no ensuciar las facetas públicas ni OAI-PMH, preservándose en `_cursodex_meta["category"]`.
  * `CSVExporter`: Formato UTF-8 sin BOM con separador `;` para listas internas, con escape automático de puntos y comas internos a comas antes de concatenar.
  * `JSONLExporter`: Un objeto Omeka por línea y footer `_cursodex_batch_eof` con conteo, SHA-256 y estado de enumeración; verifica y publica los lotes completos de forma atómica.

* **Punto de Entrada CLI Unix (`cli.py`):**
  * Contrato Unix estricto: `stdout` exclusivo para datos estructurados limpios (`--output -`), `stderr` para 100% de logs, avisos y resumen estructurado `run_summary`.
  * Códigos de salida semánticos garantizados: `0` (>= 1 curso extraído con éxito), `2` (0 cursos extraídos sin error de red, para control en n8n), `1` (error de ejecución, de red o de sintaxis CLI).
  * Control de excepciones Click/Typer: captura `click.ClickException` para evitar la colisión nativa de código 2 de Click y anula el markup Rich (`rich_markup_mode=None`) para prevenir escapes ANSI en tuberías.
  * Invocación sin argumentos: emite mensaje a `stderr` con código 1 sin escribir en `stdout`.

* **Calidad y Tests:** 726 tests offline, con mocks para proveedores y validación de Ruff/mypy incluyendo `tests/`.

---

### 2.2 Cierre de los Pasos 4A, 4B y 4C

| Paso | Alcance | Estado |
|---|---|---|
| **4A** | Infraestructura `extruct`, parser semántico y ciclo de vida HTTP/Playwright | **Completado** |
| **4B** | Adaptador Microsoft Learn, base de proveedor y prueba de HubSpot | **Completado**; Microsoft Learn permanece activo |
| **4C** | OpenLearn, saneamiento de Aprende.org y Cisco Networking Academy, cobertura offline y documentación | **Completado** |

El manifiesto semilla contiene siete perfiles: `ms_learn`, `openlearn`, `aprende`, `netacad`, `cognitiveclass`, `academiabid` y `santander_open_academy`. AcademiaBID queda deshabilitado: sus categorías no permiten filtrar declarativamente el estado de inscripción ni las fechas de cierre. El conjunto activo de cada ejecución lo gobierna exclusivamente el manifiesto seleccionado por la precedencia documentada en H6.1; un archivo externo reemplaza por completo la semilla. HubSpot Academy se movió a `legacy/` y está excluido del tracking: su sitemap ya no publicaba rutas `/courses/` y la shell SPA española no ofrecía metadatos de curso utilizables en estático.

### 2.3 Arquitectura modular y evolución hasta v1.2.10

`mappings/providers.yml` es el manifiesto semilla predeterminado: declara la identidad, los hosts válidos, el idioma y la política de credencial de sus perfiles, además de sus estrategias. En v1.1.0 se incorporó el manifiesto activo único por `--providers-file` > `CDEXER_PROVIDERS_FILE` > semilla predeterminada, sin overlays ni fusiones; esta regla permanece en v1.2.0. H6.3 amplía los drivers genéricos con descubrimiento de query IDs, tarjetas repetidas de slugs simples, dos saltos de navegación, priorización de sitemaps curriculares, SSR/Next Flight y diagnósticos separados para CDN pasivo y WAF. `core/manifest.py` valida el contrato con Pydantic y `core/drivers.py` registra los drivers específicos y declarativos.

`StrategyRunner` ejecuta las estrategias en orden y aplica fallback ante errores de formato, transporte, calidad o lotes vacíos. Tras un WAF por HTTP solo permite continuar si la alternativa declara `fallback_on_waf` o usa `transport: browser`; un desafío detectado por Chromium detiene el host. `BatchQualityGate` valida el núcleo obligatorio y poda registros inválidos individualmente cuando el lote conserva calidad suficiente. La falta de descripción, categoría, nivel o duración no invalida una ficha. `ResponseGuard` aplica fail-fast a estados definitivos/desafíos, valida HTML inesperado en endpoints JSON/XML y limita reintentos a fallos transitorios.

La clasificación trabaja primero con el título, después con keywords y finalmente con una pista estructurada no canónica; las etiquetas paraguas multitemáticas solo aportan un fallback. Aprende conserva `sector.name` como keyword y consulta su endpoint de detalle cuando falte descripción o la clasificación del listado siga pendiente. La inferencia local usa título, keywords, slug y descripción con pesos y fronteras léxicas, ignorando menciones contextuales genéricas como «medio ambiente» y «condición física»; los empates ambiguos permanecen pendientes.

La versión `0.9.2` amplía el vocabulario con señales auditadas de Aprende.org, Microsoft Learn, OpenLearn y Cisco Networking Academy sin cambiar las 17 categorías canónicas. También elimina los sinónimos aislados `it`, `c`, `r` y `go`, prioriza arquitectura cloud/software frente al sentido civil de «arquitectura» y filtra placeholders adicionales de Aprende antes de aplicar `--limit`.

La versión `0.9.3` cierra huecos auditados del vocabulario, normaliza siglas punteadas como `C.V.` y evita que señales técnicas desplacen cursos de software/cloud/datos/UX a Ingeniería. Aprende.org filtra tipos de vacante/panel y hubs exactos, sin descartar cursos legítimos sobre violencia, ASUME o producción de podcasts.

La versión `0.9.4` precompila el índice taxonómico y conserva la precedencia histórica de los sinónimos sin colisiones; normaliza texto Unicode a NFC y evita validar dos veces el staging. JSONL identifica catálogos completos, protege destinos ante lotes vacíos/incompletos y reanuda con control de calidad acumulado. También endurece redirecciones del navegador, neutraliza fórmulas CSV, acota la caché DNS por sesión, expira detalles de Aprende.org y reconoce precios con divisa.

La política `access_type_mode: fixed` asigna `default_access_type` a todos los cursos gratuitos; `detect` infiere cada curso desde metadatos/HTML y usa el default solo cuando faltan señales explícitas. Los cuatro perfiles de la semilla usan `Gratis con certificado` en modo `fixed`; un manifiesto externo puede definir otros perfiles y políticas. Cursos de pago continúan omitiéndose antes de consumir `--limit`; `BatchQualityGate` acepta cualquier `AccessType` válido si el acceso al curso es gratuito.

La versión 0.9.0 incorpora exportación JSONL/JSONL.GZ compacta con footer verificable, hash SHA-256 sobre bytes LF, publicación atómica, ejecución streaming con staging aislado por estrategia, `--limit 0`, reanudación mediante `.resume.jsonl`, cosecha `--since`, caché opcional de detalles de Aprende.org, tolerancia a fallos por ficha y soporte YAML *manifest-only* para drivers genéricos. NetAcad pagina el catálogo con deduplicación y límite anti-bucle.

### 2.4 Cierre de H6.1: manifiesto y extensibilidad declarativa v1.1.0

Cada ejecución usa un único manifiesto, con precedencia `--providers-file <ruta>` > `CDEXER_PROVIDERS_FILE` > `mappings/providers.yml`; no existen overlays ni fusiones. Si se selecciona una ruta externa, el archivo semilla queda ignorado y el manifiesto externo define al 100 % qué proveedores existen, incluidos los cambios, deshabilitaciones y eliminaciones de los perfiles iniciales.

El manifiesto valida drivers, parámetros, hosts, nombres e IDs. Los drivers genéricos disponibles son `sitemap_jsonld`, `sitemap_html`, `sitemap_json_detail`, `jsonld_itemlist`, `html_catalog` y `rss_catalog`; `sitemap_json_detail` consulta endpoints JSON por slug extraído de una URL de sitemap y limita el host de API a `allowed_hosts`. `CoursehoodGate` y el flujo estándar de calidad/exportación se aplican también a esos registros. `cdexer probe` ofrece un sondeo acotado y un perfil sugerido; `cdexer providers list|validate|set|remove` permite inspeccionar y mantener el manifiesto sin modificar Python. El transporte HTTPX fija la IP pública validada conservando el hostname para TLS; Playwright restringe la resolución del navegador a hosts fijados.

La suite offline de v1.1.0 contiene **553 tests**. Las pruebas usan dobles/mocks y no hacen tráfico de red real a proveedores.

---

## 3. Especificación Detallada del Paso 4 (Cierre del Hito 1 — Límite: 31/01/2027)

**[Alcance: este repositorio — Extractor CLI]**

El Paso 4 completa los adaptadores de proveedores reales y la infraestructura semántica primaria de extracción. Los contratos de exportación y CLI se conservan; el vocabulario y la precedencia de categorías incorporan la clasificación auditada de las cuatro plataformas activas.

### 3.1 `core/extractor.py` (Nuevo Módulo) y Refactor de `core/parser.py`

* **Extracción Semántica Primaria con `extruct`:**
  * Crear `core/extractor.py` encapsulando `extruct.extract(html, base_url=url, syntaxes=['json-ld', 'microdata', 'opengraph'])`.
  * La función principal `extract_course_candidates(html: str, base_url: str) -> list[dict]` debe priorizar:
    1. Bloques JSON-LD donde `@type` sea `"Course"` o contenga `"Course"` (incluyendo listas de grafos `@graph`).
    2. Microdata con `itemtype="http://schema.org/Course"`.
    3. OpenGraph como metadatos de apoyo (`og:title`, `og:description`, `og:image`).
* **Rol de `core/parser.py` (Fallback DOM y Normalización Ligera):**
  * `BeautifulSoup4` solo actuará si `extruct` no encuentra ningún descriptor `schema:Course`.
  * En ese caso, extraerá heurísticamente desde selectores semánticos (`h1`, `meta[name=description]`, párrafos principales) para armar un borrador de `Course` que necesariamente entrará con `needs_review: true`.

### 3.2 Mejoras Requeridas en `core/crawler.py`

1. **Reutilización del Navegador Playwright (Ciclo de Vida Único):**
   * Modificar `Crawler` para permitir abrir una sola instancia de Chromium al inicio de la corrida del proveedor y cerrarla al finalizar:
     ```python
     class DynamicBrowserContext:
         def __enter__(self):
             self.playwright = sync_playwright().start()
             self.browser = self.playwright.chromium.launch(headless=True)
             return self.browser
         def __exit__(self, exc_type, exc_val, exc_tb):
             self.browser.close()
             self.playwright.stop()
     ```
   * Evita abrir y cerrar un subproceso de navegador por cada URL raspada, reduciendo el consumo de CPU y acelerando los scrapers en un 80%.
2. **Filtrado de Extensiones no-HTML en Rastreo BFS:**
   * En `crawl_site()`, cuando `--enable-bfs` esté activo, descartar enlaces que terminen en extensiones estáticas o binarias:
     `{".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".zip", ".rar", ".tar", ".gz", ".exe", ".mp4", ".mp3", ".docx", ".xlsx", ".pptx"}`.

### 3.3 Proveedores v1 implementados

| Proveedor | Estrategia activa | Reglas de extracción relevantes |
|---|---|---|
| **Microsoft Learn** (`ms_learn.py`) | API REST de catálogo | `learningPaths` por defecto; `modules` solo con `--enable-modules`. La categoría se prioriza por `subjects`, `products`, `roles` y, finalmente, título; los slugs pasan a etiquetas limpias. |
| **OpenLearn** (`openlearn.py`) | Sitemap `.xml.gz` / índice XML y catálogo paginado; Chromium configurado como respaldo ante WAF de HTTPX | Una ficha individual se procesa directamente. Las fichas pasan por `extruct` y fallback OpenGraph/DOM; si Chromium detecta desafío/CAPTCHA, se detiene el host sin intentar eludirlo. |
| **Aprende.org** (`aprende.py`) | API JSON pública con `Crawler` | Acepta listas raíz y contenedores `courses`, `data` e `items`; consulta detalle si falta descripción o la categoría del listado queda pendiente. Si el detalle falla, conserva la ficha del catálogo. |
| **Cisco Networking Academy** (`netacad.py`) | Playwright sobre catálogo SPA | Espera los enlaces renderizados y emite solo tarjetas con `Price: Free` o `Gratis`; no consulta `cperf.netacad.com`. |

HubSpot Academy se retiró a `legacy/` después de que el sondeo confirmara que su sitemap ya no publicaba rutas `/courses/` y la shell HTML española carecía de datos estáticos de curso.

### 3.4 Evolución modular `0.9.3`–`0.9.5`

El catálogo `providers.yml` también alimenta `cursodex providers [--format table|json]`, `--provider all` y `--skip-waf-sensitive`. Los cuatro drivers específicos delegan en sus adaptadores existentes; el driver genérico `sitemap_jsonld` soporta `urlset`, `sitemapindex`, compresión gzip, filtro opcional de URL y nodos `Course` dentro de `@graph`.

El `BatchQualityGate` solo exige título no bloqueado, URL HTTPS de un host autorizado y fuera de login, proveedor, gratuidad explícita e idioma ISO válido. La proporción de poda determina si se devuelve el resto del lote o se levanta `QualityGateError`; los campos descriptivos siguen siendo opcionales y se notifican como warnings cuando proceda.

La revisión editorial de `0.5.1` incorporó `--version`/`-V`, normalizó el nombre público de `netacad` a `Cisco Networking Academy`, limpió muletillas solo en los extremos de descripciones de Aprende.org y filtró títulos de prueba antes del límite.

La versión `0.5.2` añade configuración declarativa de `default_access_type` y `access_type_mode` (`fixed`/`detect`) al manifiesto. `StrategyRunner` aplica el tipo fijo y reconstruye `Course` para recalcular `content_hash`; el modo `detect` conserva los tipos explícitos y permite el valor fallback. `BatchQualityGate` no bloquea credenciales: su exigencia de acceso se limita a `is_accessible_for_free is True`.

La versión `0.9.0` añade `jsonl` y `.jsonl.gz` con verificación de footer y SHA-256, streaming de cursos, `--resume`, `--since`, `--cache-dir`, `--limit 0`, paginación NetAcad, resiliencia por ficha y proveedores *manifest-only* basados en drivers genéricos. El JSONL debe conservar LF en Windows/Linux; el resumen de lote solo declara enumeración completa tras terminar correctamente todos los candidatos.

La versión `0.9.1` responde al bloqueo local de Cloudflare en OpenLearn: tras errores HTTPX de WAF permite rutas alternativas configuradas y un respaldo Chromium con un solo contexto/página. El navegador obtiene el sitemap anunciado por `robots.txt`, recorre cursos con pausa de cortesía y se detiene inmediatamente ante un desafío o CAPTCHA; OpenLearn sigue marcado como sensible a WAF para algunos entornos de ejecución.

La versión `0.9.2` amplía las 17 categorías con vocabulario auditado de los cuatro proveedores, elimina colisiones cortas bilingües, da prioridad a señales específicas del título frente a etiquetas paraguas, conserva sectores estructurados de Aprende.org y amplía el filtro de títulos placeholder. No altera los contratos de exportación.

La versión `0.9.3` completa sinónimos auditados para cursos de Aprende.org y Microsoft Learn, normaliza siglas con puntos antes del matching, protege categorías tecnológicas frente a términos industriales polisémicos y descarta ofertas, paneles estadísticos y hubs exactos de Aprende.org. Conserva intactos los contratos de exportación y las 17 categorías canónicas.

La versión `0.9.5` alinea la documentación y las instrucciones de agentes con la salida real JSONL/JSON-LD/CSV, registra los siete módulos y los 517+ casos parametrizados de prueba, publica el marcador vacío `docs/.nojekyll` y elimina el artefacto de comandos mal ubicado. No cambia la lógica de negocio ni el vocabulario controlado.

### 3.5 Suite offline y criterios de aceptación

* `tests/test_providers.py` cubre los cuatro proveedores; `tests/test_core_architecture.py` verifica manifiesto, estrategias, quality gate, ResponseGuard y sitemap genérico con mocks. La suite estándar no accede a Internet.
* Criterios de aceptación: `uv run pytest -v`, `uv run ruff check .`, `uv run mypy cli.py config.py schemas/ exporters/ utils/ core/ providers/ tests/` y `uv run cdexer providers` sin errores.
* Los smoke tests manuales de proveedor ejecutan:
  ```bash
  uv run cdexer run -p ms_learn --limit 3 --output -
  uv run cdexer run -p openlearn --limit 3 --output -
  uv run cdexer run -p aprende --limit 3 --output -
  uv run cdexer run -p netacad --limit 3 --output -
  ```
  Cada ejecución debe producir JSON-LD válido en `stdout` y un `run_summary` en `stderr`; `exit_code: 0` requiere al menos un curso válido.

---

## 4. Hoja de Ruta Original del TFM (referencia histórica, no estado vigente)

Los hitos siguientes preservan el plan de trabajo original y su cronología. Fueron redactados antes de consolidarse el despliegue descrito en la sección 1; sus propuestas, fechas, instrucciones de infraestructura y diagramas no son evidencia del estado actual ni procedimientos operativos. Usa la sección 1 y las referencias operativas enlazadas allí para describir el sistema vigente. El CLI y sus contratos siguen siendo el único alcance ejecutable de este repositorio.

```
Ene 2027              Feb 2027              Mar 2027              Abr 2027
   |                     |                     |                     |
   +-- Hito 1 (31/01)    |                     |                     |
   |   Cierre Extractor  |                     |                     |
   |   Setup Omeka S     |                     |                     |
   |                     +-- Hito 2 (28/02)    |                     |
   |                     |   n8n Docker Local  |                     |
   |                     |   Read-Merge-PUT    |                     |
   |                     |                     +-- Hito 3 (15/03)    |
   |                     |                     |   Despliegue externo|
   |                     |                     |   Faceted Browse    |
   |                     |                     |   OAI-PMH Harvest   |
   |                     |                     |                     +-- Hito 4 (31/03)
   |                     |                     |                     |   Rutas IA Python
   |                     |                     |                     |
   |                     |                     |                     +-- Hito 5/Final (30/04)
   |                     |                     |                         Guest/Favorites
   |                     |                     |                         Memoria del proyecto
```

---

### Hito 1 (Fecha Límite: 31/01/2027) — Finalización del Extractor y Preparación de Omeka S

**[Alcance: este repositorio — Extractor CLI]**
* **En este repositorio (`cursos`):**
  * Infraestructura `core/extractor.py` con `extruct` y crawler compartido completados.
  * Proveedores v1 completados: `ms_learn.py`, `openlearn.py`, `aprende.py` y `netacad.py`.
  * HubSpot retirado a `legacy/` por ausencia de fichas estáticas aprovechables.
  * Validar pruebas y análisis estático con los comandos del §3.4.
**[Alcance: despliegue externo — cursodex.com]**
* **En el entorno externo de Omeka S (`cursodex.com/omekas/`):**
  * **Ontologías:** Importar vocabulario oficial `Schema.org` (ontología RDF completa) y activar `Dublin Core` nativo.
  * **Módulos Oficiales y Open-Source a Instalar:**
    * `Custom Vocab` (o `Thesaurus`): Crear el vocabulario controlado `"Categorías Cursodex"` poblando exactamente las mismas etiquetas `canonical` declaradas en `mappings/vocab_map.yml`.
    * `Bulk Import` / `CSV Import`: Para cargas manuales de contingencia.
    * `Bulk Edit`: Para moderación por lotes en la bandeja de entrada.
    * `Advanced Search` y `Faceted Browse`: Configuración del motor de búsqueda y facetas.
    * `OAI-PMH Repository`: Exposición del repositorio para recolectores OAI (`oai_dc`).
  * **Plantilla de Recurso (*Resource Template*):**
    * Crear la plantilla **`Curso`** asociada a la clase `schema:Course`.
    * Mapear todas las propiedades especificadas en `ARCHITECTURE.md` §6.1, marcando `schema:identifier` (hash) y `schema:dateModified` como privadas.
  * **Credenciales API REST:**
    * Generar par de claves de servicio en la cuenta de administración de Omeka S: `key_identity` y `key_credential`.

---

**[Alcance: despliegue externo — cursodex.com]**

### Hito 2 (Fecha Límite: 28/02/2027) — Orquestación de Ingesta en `n8n` (entorno local Docker primero)

El desarrollo del pipeline de orquestación se realiza inicialmente en un entorno local con Docker Compose antes de desplegarlo en el hosting externo.

#### Arquitectura de Ejecución Desacoplada
* **Estrategia Recomendada (worker de CI):**
  * Para aislar la carga de ejecución del hosting de Omeka S y reducir problemas de conectividad con proveedores educativos, el extractor CLI se ejecuta en un worker de CI mediante un workflow programado (`cron`).
  * Al finalizar con éxito, el runner de GitHub Actions emite un webhook `POST` autenticado hacia `n8n` enviando el archivo JSON-LD como payload o enlace de descarga.
* **Estrategia Alternativa (Contenedor Worker Docker con SSH):**
  * Contenedor Docker dedicado en la red interna de n8n, configurado con `shm_size: '1gb'` para Playwright, invocado por n8n mediante el nodo *Execute Command* o SSH.

#### Lógica Exacta del Flujo de Trabajo en `n8n`

```
[Webhook / Cron Trigger]
           |
           v
[Validar exit_code de run_summary]
   |--> exit_code == 1: [Alerta de Error Telegram/Discord] -> Abortar
   |--> exit_code == 2: [Log: Cero cursos sin error] -> Fin
   |--> exit_code == 0: Continuar
           |
           v
[Descarga Paginada de Omeka S: GET /api/items?per_page=100]
           |
           v
[Construir Índice de Identidad en Memoria: canonical_url -> {omeka_id, content_hash}]
           |
           v
[Comparar cada curso del JSON-LD contra el Índice]
   |
   +---> NO existe canonical_url  ======> [NUEVO: Alta]
   |
   +---> Existe y mismo hash      ======> [SIN CAMBIOS: Omitir / Actualizar fecha]
   |
   +---> Existe y distinto hash   ======> [MODIFICADO: Actualización]
           |
           +-----------------------------+
           |                             |
           v                             v
   [Preparar POST]               [Patrón Read-Merge-PUT]
   - o:is_public: false          1. GET /api/items/<omeka_id> (Ítem completo)
   - Asignar Resource Template   2. Fusionar cambios sobre el payload real
   - Eliminar _cursodex_meta     3. Actualizar schema:dateModified
   - Enviar a /api/items         4. PUT /api/items/<omeka_id> (Completo)
           |                             |
           +--------------+--------------+
                          |
                          v
        [Lotes de 5 ítems + Pausa 300 ms]
                          |
                          v
        [Bandeja de Entrada en Omeka S]
        - Curador modera is_public: false
        - Bulk Edit aprueba y publica (is_public: true)
```

1. **Gestión de Respuestas y Códigos de Salida:**
   * n8n evalúa el `exit_code` del `run_summary` en `stderr`. Si es `1`, notifica el fallo técnico y detiene el flujo. Si es `2`, finaliza pacíficamente.
2. **Descarga Paginada del Catálogo Existente:**
   * Consulta recursiva a `GET https://cursodex.com/omekas/api/items?per_page=100` con autenticación mediante query parameters (`key_identity` y `key_credential`).
   * Almacena en memoria el mapa de claves:
     `canonical_url (schema:url)` $\to$ `{omeka_id, content_hash (schema:identifier), is_public}`.
3. **Change Detection (Detección Determinista de Cambios):**
   * Compara el `content_hash` del JSON-LD contra el hash registrado en `schema:identifier` (`urn:cursodex:sha256:...`).
   * Si no existe: clasifica como **Alta Nueva**.
   * Si existe y los hashes coinciden: clasifica como **Sin Cambios** (se descarta o solo se actualiza `schema:dateModified`).
   * Si existe y los hashes difieren: clasifica como **Actualización**.
4. **Regla de Inserción (Altas):**
   * Todo curso nuevo se envía con `"o:is_public": false` y el ID numérico de la plantilla `Curso`.
   * Se elimina la clave privada `_cursodex_meta` antes del envío para cumplir estrictamente con la API REST de Omeka S.
5. **Regla de Actualización Obligatoria (Patrón Read-Merge-PUT):**
   * **PROHIBICIÓN:** Omeka S no admite `PATCH` parcial. Un `PUT` con payload incompleto elimina todas las propiedades omitidas.
   * **Flujo seguro:**
     1. `GET /api/items/<omeka_id>`: Descargar la representación completa del recurso en Omeka S.
     2. Merge: Sobrescribir las propiedades normalizadas nuevas preservando asignaciones manuales del curador (ej. colecciones, tags internos, estado de visibilidad si ya estaba publicado).
     3. Actualizar `schema:dateModified` con el nuevo `last_seen_at`.
     4. `PUT /api/items/<omeka_id>`: Enviar el objeto completo actualizado.
6. **Throttling y Control de Concurrencia:**
   * Enviar las peticiones hacia Omeka S en lotes de 5 elementos con pausas de 300 ms entre llamadas para no saturar los workers de PHP-FPM ni exceder los límites de conexión de MySQL.
7. **Bandeja de Curaduría y Moderación:**
   * Los cursos nuevos ingresan como borrador privado (`is_public: false`).
   * El curador accede a `cursodex.com/omekas/admin/item`, filtra por los ítems con `needs_review: true` (señalizados con notas en la descripción o categoría pendiente), asigna la categoría correspondiente y realiza la publicación masiva mediante el módulo `Bulk Edit` marcando `"o:is_public": true`.

---

**[Alcance: despliegue externo — cursodex.com]**

### Hito 3 (Fecha Límite: 15/03/2027) — Catálogo Público y despliegue en hosting

* **Configuración del Portal Público en Omeka S:**
  * Configurar navegación facetada lateral (`Faceted Browse`) por:
    1. Categoría temática (`schema:about`).
    2. Proveedor / Plataforma (`schema:provider`).
    3. Nivel educativo (`schema:educationalLevel`).
    4. Idioma (`schema:inLanguage`).
    5. Tipo de certificación (`schema:educationalCredentialAwarded`).
    6. Etiquetas técnicas (`schema:keywords`).
* **Verificación de Estándares Semánticos:**
  * Validar marcado Schema.org embebido en las vistas públicas mediante el validador oficial de Schema.org y Google Rich Results.
  * Validar el endpoint OAI-PMH cosechando registros con prefijo Dublin Core:
    `https://cursodex.com/omekas/oai-pmh?verb=ListRecords&metadataPrefix=oai_dc`.
* **Despliegue seguro en el entorno de hosting:**
  * **Seguridad de Puertos Docker:**
    * Los puertos de n8n o contenedores auxiliares deben enlazarse únicamente a la interfaz local del host y no exponerse directamente a Internet.
  * **VirtualHost y Reverse Proxy:**
    * Configurar el servidor HTTP y el certificado TLS mediante las herramientas disponibles en el entorno.
    * Configurar un reverse proxy hacia el endpoint interno del servicio, con soporte de WebSockets si la interfaz de n8n lo requiere.
  * **Variables de Entorno Críticas para n8n:**
    * `EXECUTIONS_DATA_PRUNE=true`
    * `EXECUTIONS_DATA_MAX_AGE=168` (poda automática de historial tras 7 días para evitar colapso de disco).
    * `WEBHOOK_URL=<endpoint HTTPS público configurado>`
  * **Mantenimiento y Resiliencia del Sistema:**
    * Configurar límite de logs en Docker (`max-size: "10m"`, `max-file: "3"`).
    * Dimensionar memoria y almacenamiento del entorno para amortiguar picos durante renderizados con Playwright o imports masivos.
    * Programar copias de seguridad de la base de datos de Omeka S y de los flujos de n8n mediante las herramientas disponibles en el hosting.

---

**[Alcance: despliegue externo — cursodex.com]**

### Hito 4 (Fecha Límite: 31/03/2027 — Prioridad Media) — Rutas de Aprendizaje Especializadas con Python + IA

* **Objetivo:** Generar itinerarios de formación multi-proveedor estructurados pedagógicamente (ej. *"Ruta Completa: De Cero a Analista de Datos"*).
* **Script Independiente (`routes/generate_learning_paths.py`):**
  * Consulta la API REST de Omeka S para obtener los cursos públicos aprobados (`GET /api/items?is_public=true`).
  * Utiliza la librería `instructor` junto con Pydantic v2 sobre un LLM (Gemini API o compatible) para agrupar cursos en secuencias pedagógicas de complejidad creciente (Principiante $\to$ Intermedio $\to$ Avanzado), evaluando `educational_level`, `keywords` y `course_prerequisites`.
* **Candado Anti-Alucinación Estricto:**
  * El script valida que cada identificador (`o:id`) propuesto por el LLM exista obligatoriamente en la lista real de cursos recuperados de Omeka S.
  * Si un ID no existe o fue alucinado, la ruta se descarta o se repara antes de persistir.
* **Persistencia Semántica en Omeka S:**
  * Las rutas aprobadas se inyectan en Omeka S como recursos de tipo `schema:ItemList`.
  * Cada elemento del array `schema:itemListElement` almacena la URI interna del ítem de curso correspondiente en Omeka S.

---

**[Alcance: despliegue externo — cursodex.com]**

### Hito 5 (Fecha Límite: 15/04/2027 — Buffer) e Hito Final (30/04/2027) — Experiencia de Usuario y memoria del proyecto de máster

* **Hito 5 (Buffer de Estabilización y Mejoras Opcionales):**
  * Instalación y configuración de los módulos `Guest` y `Selection` en Omeka S para permitir registro voluntario de usuarios y guardado de cursos en listas de favoritos.
  * Formulario público de sugerencias de cursos para la comunidad.
* **Hito Final (30/04/2027 — entrega del proyecto de máster):**
  * Congelación de código y pruebas finales de estrés y accesibilidad (WCAG 2.1).
  * Extracción de métricas finales: volumen total de cursos indexados, distribución por categorías CINE-F/DigComp, tasa de descarte de cursos no gratuitos y tiempos medios de ingesta.
  * Redacción y cierre de la memoria del proyecto de máster, documentando la arquitectura de datos abiertos, interoperabilidad semántica y el pipeline de curaduría.

---

## 5. Tabla Maestra de Riesgos y Planes de Mitigación

La matriz incluye riesgos del CLI y del despliegue externo; la primera columna identifica el alcance responsable.

| Alcance | Riesgo Técnico | Severidad | Probabilidad | Plan de Mitigación |
| :--- | :--- | :---: | :---: | :--- |
| **[Alcance: despliegue externo — cursodex.com]** | **Bloqueo antibot en CI o hosting (403/Cloudflare)** en Aprende o NetAcad | Alta | Media | Ejecutar desde un worker de CI cuando sea necesario; OpenLearn queda como proveedor activo complementario basado en sitemap y extracción estática. |
| **[Alcance: despliegue externo — cursodex.com]** | **Presión de memoria** por procesos huérfanos de Chromium | Alta | Media | Configurar Playwright context manager reutilizable, dimensionar recursos del entorno y ejecutar Playwright prioritariamente en workers externos de CI. |
| **[Alcance: despliegue externo — cursodex.com]** | **Borrado accidental de metadatos en Omeka S** por actualizaciones | Crítica | Baja | Obligatoriedad estricta del patrón **Read-Merge-PUT** en n8n (`GET` ítem completo previo a cualquier actualización; prohibido `PATCH`). |
| **[Alcance: este repositorio — Extractor CLI]** | **Contaminación semántica de facetas** con `"Pendiente_Categoria"` | Media | Alta | Regla activa en `exporters/`: omisión de `schema:about` y `dcterms:subject` en el RDF público cuando no hay match formal; resolución en moderación. |
| **[Alcance: este repositorio — Extractor CLI]** | **Falsos positivos de cursos de pago** camuflados como gratuitos | Alta | Media | Regla anti-pago en `Course`: valida `is_accessible_for_free=True` y categoriza credenciales vía `AccessType`; rechaza modelos de suscripción de pago. |
| **[Alcance: despliegue externo — cursodex.com]** | **Rotura de tuberías CLI en consumidores** por caracteres de escape o logs | Alta | Baja | Contrato Unix blindado: `stdout` emite exclusivamente JSON puro; 100% de logs y resúmenes redirigidos a `stderr`; salida con códigos `0/1/2`. |

---

## 6. Procedimiento de Verificación y Comandos de Control

**[Alcance: este repositorio — Extractor CLI]**

Para asegurar la integridad continua del repositorio en cualquier entorno, todo desarrollo posterior debe validar los siguientes comandos sin excepciones:

```bash
# 1. Sincronización exacta del entorno virtual (congelado)
uv sync --frozen

# 2. Instalación de binarios de Playwright (solo si se ejecutan scrapers dinámicos)
uv run playwright install chromium

# 3. Ejecución de la suite completa de pruebas unitarias y de subproceso
uv run pytest -v

# 4. Verificación de estilo y conformidad con linters
uv run ruff check .

# 5. Comprobación estricta de tipado estático
uv run mypy cli.py config.py schemas/ exporters/ utils/ core/ providers/
```

---

## 7. Cierre del release `cdexer v1.0.0`

**[Alcance: este repositorio — Extractor CLI]**

El paquete distribuido y comando principal pasan a llamarse `cdexer`; `cursodex` continúa disponible como alias de compatibilidad. La versión del ejecutable es `1.0.0`. El hardening añade lectura acotada del cuerpo de OpenLearn en Chromium, deadlines para respuestas HTTP de goteo lento, `Retry-After` limitado a esperas razonables, un presupuesto global de 50.000 URLs de sitemap, exportación incremental y publicación atómica de archivos, además de límites y pruebas para títulos placeholder.

Los contratos de consumidores no cambian: `_cursodex_meta`, `_cursodex_batch_eof`, `urn:cursodex:sha256:<content_hash>`, `property_id: "auto"` y el espejo `schema:*` ↔ `dcterms:*`. La suite offline contiene 530 casos aprobados. La arquitectura de las fases externas descritas en este documento se conserva sin alterar su alcance.

**[Alcance: despliegue externo — cursodex.com]**

## 13. Cierre del release `cdexer v1.2.6` — H6.12

La resolución de `in_language` admite alias de lenguas ISO 639-1/639-3, incluidos Tetum/Tetun (`tet`) y Bahasa Indonesia (`id`), y normaliza `Other`/`Unknown` y equivalentes como `und`. La etiqueta explícita del idioma de la ficha precede al locale HTML; el idioma de `html lang` o `default_language` solo se hereda si el texto propio es compatible. La detección léxica de Tetum/indonesio y de escrituras inequívocas puede reemplazar un locale de plantilla; el contenido suficiente sin evidencia concluyente se marca `und`. No cambian los conectores especializados ni el manifiesto semilla. `SCHEMA_VERSION = "1.0.0"`.

Validación offline: **703 tests**.

La integración con n8n, Omeka S, CSV Import / Bulk Import y DexGrid sigue siendo opcional y externa al repositorio; no es requisito para instalar ni ejecutar el CLI.

## 14. Cierre del release `cdexer v1.2.7` — H6.13

`BatchQualityGate` acepta códigos primarios ISO 639-3 de tres letras, incluido `tet`. El `--limit` positivo de `html_catalog` ahora se calcula con el mismo prechequeo de normalización y validación que aplica `BatchQualityGate`; las candidatas rechazadas no consumen el cupo, y el driver sigue recorriendo las colas de fichas y navegación hasta alcanzar el total válido o agotar el catálogo. Se conservan las 17 categorías, los conectores protegidos, `mappings/providers.yml` y `SCHEMA_VERSION = "1.0.0"`.

Validación en vivo con perfil temporal `html_catalog` de Agora y los `url_include` de fichas requeridos: `--limit 5` exportó cinco cursos en 10,83 s e incluyó `id=75085` con `in_language: "tet"`; `--limit 25` exportó 25 cursos en 40,24 s. El desglose de idiomas del lote de 25 fue `en: 16`, `es: 5`, `pt: 1`, `ar: 1`, `fr: 1`, `tet: 1`; ambos lotes quedaron con `enumeration_complete: false` y `full_catalog: false`. Validación offline: **705 tests**.

## 15. Cierre del release `cdexer v1.2.8` — H6.16

La extracción genérica de HTML omite créditos/leyendas de imagen al elegir descripciones y prefiere un resumen limpio de detalle cuando la pista de tarjeta tiene puntos suspensivos o es un prefijo corto. Las keywords descartan CMS, títulos de portal, breadcrumbs, etiquetas de interfaz y texto largo/de objetivos; las etiquetas `Topic`/`Subject` se separan por comas o punto y coma fuera de paréntesis. Se mantiene el límite de `description` de 350 caracteres del modelo. No se modifican proveedores especializados, el manifiesto semilla, las 17 categorías ni `SCHEMA_VERSION = "1.0.0"`.

Validación offline: **709 tests**. En la verificación en vivo, el perfil temporal de Agora exportó 5 cursos en 13,75 s de tiempo de pared (11,33 s en `run_summary`); el resultado conserva `id=75085` con idioma `tet`. La descripción de `id=30069` se obtiene de la ficha y no del recorte de tarjeta, aunque la serialización aplica el límite existente de 350 caracteres y termina con puntos suspensivos.

## 16. Cierre del release `cdexer v1.2.10` — H6.17

Se incorpora el driver declarativo `sitemap_json_detail`: descubre URLs con los filtros y límites existentes de sitemap, conserva cada ficha como `canonical_url`, deriva su `{slug}` de la ruta y consulta JSON a través de `Crawler` con validación de host, pinning, límites y cortesía. `record_path`, cabeceras y `field_map` son declarativos; descripciones HTML, niveles, duraciones y señales de clasificación se normalizan antes de pasar por `CoursehoodGate` y la calidad/exportación estándar. La semilla suma CognitiveClass.ai (filtro nativo para `type[]=course`), AcademiaBID (perfil deshabilitado hasta poder filtrar vigencia de matrícula) y Santander Open Academy (79 fichas desde `lms-courses-es.xml`, endpoint público por slug). No se cambia `SCHEMA_VERSION` ni la taxonomía.

Validación offline: **726 tests**; Ruff y mypy pasan. La corrida temporal sin límite de Santander exportó **79/79 registros**, `enumeration_complete: true`, `full_catalog: true` y `url_error_count: 0`; `needs_review_count` fue 0. Se asignaron categorías canónicas a 76 cursos (3 `Pendiente_Categoria`, **3,80 %**). Niveles: 16 `Principiante`, 17 `Intermedio`, 3 `Avanzado` y 43 sin nivel explícito.

## 8. Cierre del release `cdexer v1.1.0`

**[Alcance: este repositorio — Extractor CLI]**

H6.1 incorpora un manifiesto de proveedores único y seleccionable por `--providers-file` o `CDEXER_PROVIDERS_FILE`, con `mappings/providers.yml` como semilla predeterminada. No hay overlays: un archivo externo reemplaza por completo la semilla y controla todos los proveedores activos. Se añaden los drivers declarativos `sitemap_html`, `jsonld_itemlist`, `html_catalog` y `rss_catalog`, `CoursehoodGate`, el comando acotado `cdexer probe` y los subcomandos `cdexer providers list|validate|set|remove` con escritura atómica.

El hardening anti-SSRF fija al conectar la IP pública previamente validada: HTTPX mantiene SNI y validación TLS del hostname original, y Playwright limita la resolución a hosts públicos fijados, bloqueando hosts desconocidos. La suite contiene **553 tests offline**. Se preservan los contratos downstream `_cursodex_meta`, `_cursodex_batch_eof`, `urn:cursodex:sha256:<content_hash>`, `property_id: "auto"` y el espejo `schema:*` ↔ `dcterms:*`.

**[Alcance: despliegue externo — cursodex.com]**

La integración con n8n, Omeka S, CSV Import / Bulk Import y DexGrid sigue siendo opcional y externa al repositorio; no es requisito para instalar ni ejecutar el CLI.

## 9. Cierre del release `cdexer v1.2.2`

**[Alcance: este repositorio — Extractor CLI]**

H6.3-Final cierra la guardia anti-catálogo para JSON-LD anidado, fallback DOM e índices con fichas repetidas; en la reproducción local actual los 64 archivos de portada/hub dieron cero falsos positivos. El enriquecimiento cubre idioma en cascada, metadatos curriculares explícitos y señales ES/EN/PT/FR. `probe` compara calidad de cursos válidos por separado de `extraction_hit_rate`, aplica el umbral mínimo de muestras y sugiere patrones de ruta/query acotados. El sondeo conserva la promoción HTTP→HTTPS, hasta cinco redirecciones iniciales entre hosts públicos, el aviso de proveedor existente y la separación de CDN/WAF. Playwright puede probar contenido insuficiente o 403/503 no-desafío con pinning público; nunca reintenta desafíos. La evaluación empírica se ejecuta offline sobre el corpus externo y no lo incorpora al repositorio.

H6.4 mantiene `VERSION = "1.2.0"` y los presupuestos de `probe`; añade ranking de clusters de tarjetas del contenido principal frente a navegación, fusión de pistas verificadas de tarjeta con ficha y rescate restringido para detalle que devuelva muro de login. El muestreo reemplaza dinámicamente candidatas fallidas y el perfil compatible usa `html_catalog` con URLs de muestras válidas para validar el ciclo `probe` → `suggested_provider` → `StrategyRunner`. H6.4-OpenEdX-Fix acepta fichas de detalle `/courses/<id>/about`, conserva el bloqueo de páginas institucionales `/about` y `/es/about-us` y permite validar evidencia curricular desde rutas explícitas como `/training/modules/<slug>` sin hardcodear dominios. La comprobación de regresión utiliza únicamente fixtures y reproducciones in-memory; las mediciones del corpus externo se leen sin modificarlo ni abrir red.

H6.7 implementa soporte universal de catálogos Moodle/Totara: separa las navegaciones de documento de hasta 80 subrecursos por página; espera como máximo 3,5 segundos por hidratación y solo si el DOM inicial tiene menos de tres enlaces candidatos y señales JS; incorpora URLs same-origin recogidas en XHR JSON; prueba `course/info.php?id=...` si `course/view.php?id=...` no ofrece acceso público; reconoce resúmenes públicos con un formulario de acceso lateral; limpia títulos de interfaz LMS, extrae pares etiqueta/valor adyacentes y prioriza el idioma del contenido cuando contradice el de la plantilla. No se añadieron nombres de dominio al runtime y se preservaron los conectores semilla, el manifiesto y `SCHEMA_VERSION = "1.0.0"`.

H6.8 permite publicar lotes no vacíos detenidos por un límite efectivo con `enumeration_complete: false`, sin confundir ese corte intencional con un fallo técnico; si el catálogo se agota antes del límite, puede marcarse completo. Sin límite, los drivers genéricos solo declaran completitud tras agotar el recorrido sin errores ni truncamiento. La suite offline contiene **616 tests** en ese release. Las pruebas de corpus y auditoría usan fixtures reducidos, dobles y transporte local simulado; no necesitan acceso a Internet ni copian el corpus externo al repositorio. La evaluación empírica completa se ejecuta en modo de solo lectura sobre el corpus externo y las capturas LMS. Se preservan `schema_version = "1.0.0"`, `_cursodex_meta`, `_cursodex_batch_eof`, `urn:cursodex:sha256:<content_hash>`, `property_id: "auto"` y el espejo `schema:*` ↔ `dcterms:*`. Los cuatro conectores originales y `mappings/providers.yml` permanecen sin cambios.

## 10. Cierre del release `cdexer v1.2.3` — H6.9

Las 17 etiquetas canónicas españolas permanecen inmutables. `mappings/vocab_map.yml` añade términos de entrada `es`/`en`/`pt`/`fr` como nodos *spoke* hacia el término preferido español, bajo los criterios de ISO 25964-1:2011 y 25964-2:2013; los términos de modalidad no activan por sí solos `Educación y Pedagogía`. `resolve_language()` devuelve la subetiqueta primaria BCP 47, prioriza ISO 639-1 y admite códigos ISO 639-3 de tres letras cuando corresponda. La extracción de HTML etiqueta-valores y prosa temporal multilingüe normaliza a ISO 8601; para intervalos no representables como una duración única, usa el límite superior acordado. Se preservan `SCHEMA_VERSION = "1.0.0"` y todos los contratos downstream. Validación offline: **651 tests**, sin modificar conectores semilla ni `mappings/providers.yml`.

**[Alcance: despliegue externo — cursodex.com]**

## 11. Cierre del release `cdexer v1.2.4` — H6.10

`html_catalog.max_pages` limita únicamente páginas de navegación/listado; las fichas coincidentes con el perfil o identificadas como tarjetas continúan dentro de un tope independiente de 5.000 URLs en cola/visitadas. Los perfiles existentes con `max_pages: 20` siguen siendo válidos y pueden extraer más de cien fichas, sin exceder el límite de navegación. `probe` sugiere hasta 250 páginas y el manifiesto acepta hasta 500 para `html_catalog`, `sitemap_html` y `jsonld_itemlist`. En transporte browser, las fichas de hosts que verificaron `course_info_fallback_hosts` se piden por HTTPX estático; los listados conservan el transporte browser.

Con `--limit > 0`, un lote con al menos un curso válido se publica aunque se hayan extraído menos registros que el límite y `enumeration_complete` sea falso; su footer mantiene `full_catalog: false`. Sin límite, una enumeración incompleta continúa impidiendo la publicación. Se conserva el contrato de salida existente para cero cursos: código `2` cuando no hubo error técnico. Validación offline: **658 tests**; categorías canónicas, conectores expertos y `mappings/providers.yml` sin cambios; `SCHEMA_VERSION = "1.0.0"`.

## 12. Cierre del release `cdexer v1.2.5` — H6.11

`Parser.extract_catalog_links` conserva paginación reconocible en elementos de navegación. En `html_catalog` con transporte browser, las páginas secundarias se prueban primero por HTTP estático; si solo contienen controles de paginación y no curso ni enlaces de catálogo, se vuelven a renderizar para recoger las fichas hidratadas. La decisión es genérica y no añade reglas de dominio. El extractor enriquece `keywords` con valores explícitos de `Topic`/`Subject`.

El conector especializado NetAcad permite los subrecursos públicos de `api.netacad.com` y `auth.netacad.com` que necesita el catálogo SPA actual; conserva su URL semilla antigua y no amplía los hosts de navegación. Los demás conectores semilla, `mappings/providers.yml`, las 17 categorías y `SCHEMA_VERSION = "1.0.0"` permanecen intactos. Validación offline: **661 tests**. NetAcad produjo 5/5 cursos en 8,95 s y 25/25 en 9,89 s. En Agora, con `html_catalog` (`transport: browser`, `course_info_fallback_hosts: [agora.unicef.org]`, `max_pages: 3`) y timeout HTTP de 15 s, `--limit 25` produjo 25 cursos en 55,73 s y `--limit 50` produjo 35 en 53,96 s; ambos terminaron con código `0`, `enumeration_complete: false` y `full_catalog: false`. Con `max_pages: 100`, las ejecuciones en vivo no terminaron dentro de 180 s, así que no se afirma cobertura completa del catálogo.

### H6.11b · Cola detail-first en `html_catalog`

La cola separa fichas y navegación; todas las fichas pendientes se procesan antes de abrir otra página de catálogo. En ejecuciones limitadas, los registros se validan en prefijos incrementales para detenerse al alcanzar el número de cursos válidos y conservar la deduplicación en el prefijo recorrido. Si una página de paginación hermanada confirma que el HTML estático es solo un cascarón, las siguientes páginas del mismo path se abren directamente con Playwright y evitan el HTTPX previo redundante.

Validación en vivo con `max_pages: 100`: Agora produjo 25/25 cursos en 46,26 s con `--limit 25`, y 50/50 en 78,18 s con `--limit 50`; ambas ejecuciones terminaron con código `0`, `enumeration_complete: false` y `full_catalog: false`. Validación offline: **662 tests**.

La integración con n8n, Omeka S, CSV Import / Bulk Import y DexGrid sigue siendo opcional y externa al repositorio; no es requisito para instalar ni ejecutar el CLI.
