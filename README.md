# cdexer

[Documentación web en GitHub Pages](https://eddiebardad.github.io/cdexer/) · [Repositorio en GitHub](https://github.com/eddiebardad/cdexer) · [Releases](https://github.com/eddiebardad/cdexer/releases)

**cdexer 1.2.11**  es un programa CLI independiente en Python para extraer, normalizar y clasificar metadatos de cursos abiertos. Emite JSONL, JSON-LD o CSV y enlaza a los proveedores originales; no aloja sus contenidos.

La instalación y el uso del CLI no requieren servidor, base de datos externa, n8n, Omeka S ni los módulos administrativos opcionales [DexIngest](https://github.com/eddiebardad/dexingest) y [DexGrid](https://github.com/eddiebardad/dexgrid). Sí se necesita acceso de red a las fuentes seleccionadas para obtener sus metadatos.

## Arquitectura interna

```mermaid
flowchart LR
    SRC["Fuentes de cursos<br/>APIs · sitemaps · páginas"] --> STR["Estrategias<br/>HTTPX · Playwright"]
    STR --> EXT["Extracción<br/>JSON-LD · Microdata · OpenGraph · DOM"]
    EXT --> MODEL["Course<br/>Pydantic · taxonomía"]
    MODEL --> OUT["Exportadores<br/>JSONL · JSON-LD · CSV"]
```

El proceso es stateless: lee fuentes, normaliza un modelo común y escribe la salida solicitada. No conecta con un repositorio de destino.

## Perfiles incluidos en el manifiesto semilla

| Identificador | Fuente y motor | Idioma predominante | Política de acceso |
|---|---|---|---|
| `ms_learn` | Microsoft Learn; API JSON, `learningPaths` por defecto | Inglés y español | Cursos gratuitos con `Gratis con certificado` por configuración fija |
| `openlearn` | The Open University; sitemap `.xml.gz`, `extruct` y DOM de fichas | Inglés | Cursos gratuitos con `Gratis con certificado` por configuración fija |
| `aprende` | Aprende.org; API JSON (lista raíz o contenedores) y detalle perezoso | Español | Cursos gratuitos con `Gratis con certificado` por configuración fija |
| `netacad` | Cisco Networking Academy; SPA con Playwright | Inglés y otros | Requiere precio gratuito explícito; aplica `Gratis con certificado` por configuración fija, aunque la tarjeta no lo mencione |
| `cognitiveclass` | CognitiveClass.ai; catálogo filtrado por `type[]=course` | Inglés | Metadatos de acceso detectados desde la ficha |
| `academiabid` | AcademiaBID; categorías Moodle 95, 96 y 103 | Español e inglés | Deshabilitado hasta poder filtrar matrícula y fechas de cierre |
| `santander_open_academy` | Santander Open Academy; sitemap y detalle API JSON por slug | Español | `Gratis con certificado` por configuración fija |

Estos son los siete perfiles del manifiesto predeterminado del repositorio, no una lista fija. AcademiaBID está deshabilitado porque sus categorías no permiten distinguir declarativamente inscripciones abiertas y fechas vigentes. Al seleccionar un manifiesto externo, solo están disponibles los perfiles definidos en ese archivo.

HubSpot Academy no forma parte del catálogo activo. Se retiró tras comprobar que su sitemap ya no publicaba rutas `/courses/` y que la página observada era una shell SPA sin datos de curso aprovechables en HTML estático.

OpenLearn prueba primero HTTPX para sitemaps y páginas. Si Cloudflare devuelve un 403 de desafío, el manifiesto permite probar una ruta HTTP alternativa y después un respaldo Chromium con un solo contexto y página; si Chromium también recibe un desafío/CAPTCHA, el extractor se detiene sin intentar eludirlo. El proveedor conserva `datacenter_waf_sensitive: true`, por lo que `--skip-waf-sensitive` permite omitirlo en ejecuciones donde ese proveedor esté marcado como sensible a WAF.

El manifiesto semilla [`mappings/providers.yml`](mappings/providers.yml) contiene siete perfiles, sus credenciales y estrategias, y se valida con Pydantic. `access_type_mode: fixed` hace heredar `default_access_type` a todos los cursos gratuitos; `detect` conserva la credencial inferida de metadatos/HTML y usa el default solo si no hay señal explícita. Los cursos de pago se siguen omitiendo antes de consumir `--limit`. `BatchQualityGate` no rechaza por credencial y solo exige `is_accessible_for_free is true`.

El comando principal es `cdexer`; el binario `cursodex` se mantiene como alias de compatibilidad hacia `cdexer`. Ambos aceptan `--version` y `-V`, que informan `cdexer 1.2.11`. Los conectores omiten títulos de prueba conocidos antes de aplicar `--limit`; Aprende.org elimina únicamente los saludos de plantilla iniciales y cierres promocionales finales, sin recortar texto intermedio ni invalidar descripciones vacías.

Cada ejecución carga **un único manifiesto activo**, sin overlays ni fusiones ocultas, con esta precedencia: `--providers-file <ruta>` > `CDEXER_PROVIDERS_FILE` > `mappings/providers.yml`. Si se configura un archivo externo (por ejemplo, `/etc/cdexer/providers.yml`), el manifiesto semilla queda completamente ignorado: el archivo externo decide por sí solo qué proveedores existen. Puede editar, deshabilitar con `enabled: false` o eliminar cualquiera de los perfiles semilla; no se reintroducen automáticamente desde el archivo del repositorio. `enabled: false` excluye el perfil de `--provider all`; para ejecutarlo por ID se requiere `--allow-disabled`.

Los drivers genéricos `sitemap_jsonld`, `sitemap_html`, `sitemap_json_detail`, `jsonld_itemlist`, `html_catalog` y `rss_catalog` permiten declarar fuentes comunes sin código Python. `sitemap_json_detail` conserva la URL del sitemap, extrae el slug del path y consulta un endpoint JSON declarado con `api_url_template`, `record_path`, `headers` y `field_map`; el host de API debe estar en `allowed_hosts` y las solicitudes usan el transporte seguro de `Crawler`. `learning_goals` y `keywords` alimentan el clasificador, pero la prosa de objetivos no se exporta como keywords. `CoursehoodGate` descarta tipos JSON-LD de catálogo, rótulos genéricos e índices con múltiples fichas; admite datos de curso, selectores explícitos o una heurística DOM acotada con título de `<h1>`, `<h2>` u OpenGraph, descripción sustantiva y señales curriculares multilingües. El enriquecimiento usa solo idioma, duración, nivel, categoría y acceso respaldados por la página. OpenGraph por sí solo no aprueba una ficha. El descubrimiento prioriza clusters repetidos de tarjetas en `<main>` sobre navegación y fusiona pistas de tarjetas verificadas con las fichas; solo rescata una ficha tras login con título específico y resumen curricular único de al menos 80 caracteres. El crawler y `probe` validan destinos públicos y fijan las IP resueltas al conectar: HTTPX conserva el hostname para SNI y validación TLS, mientras Playwright restringe la resolución del navegador a hosts fijados.

`cdexer probe <seed_url> [--json]` realiza un sondeo acotado de una fuente pública y presenta puntuación de calidad separada de `extraction_hit_rate`, muestras, host final, driver sugerido, CDN pasivo, bloqueo WAF y `diagnostic_reason`. Reemplaza dinámicamente candidatas fallidas hasta completar la muestra válida o alcanzar los presupuestos. El perfil sugerido valida sus parámetros y usa `html_catalog` con las semillas que `probe` confirmó, para que `run` reproduzca la extracción observada. La compatibilidad exige una puntuación suficiente y dos muestras válidas, o una cuando solo hay un candidato. Admite promoción HTTP a HTTPS y hasta cinco redirecciones públicas iniciales entre hosts; usa navegación headless ante HTML insuficiente o un 403/503 que no sea un desafío. Un desafío WAF no se reintenta. Las subsolicitudes de navegador se limitan a hosts públicos fijados, y se abortan imágenes, vídeo y fuentes para contener el coste. `cdexer providers list|validate|set|remove` permite consultar, validar y administrar el manifiesto activo; `set` y `remove` validan el documento completo y escriben mediante reemplazo atómico. Para incorporar un proveedor sin tocar Python, sigue el flujo de esta guía: `probe` → revisión del perfil → `providers set` → `providers validate` → `run`.

## Inicio rápido

Requisitos: Python 3.11+, [`uv`](https://docs.astral.sh/uv/) y Chromium de Playwright para Cisco Networking Academy y el respaldo local de OpenLearn. Usa `uv` para instalar y ejecutar el proyecto.

### Windows PowerShell

```powershell
git clone https://github.com/eddiebardad/cdexer.git
Set-Location cdexer
uv sync --frozen --link-mode=copy
uv run playwright install chromium
uv run cdexer run --provider ms_learn --limit 5 --output -
```

### Linux o macOS (Bash)

```bash
git clone https://github.com/eddiebardad/cdexer.git
cd cdexer
uv sync --frozen --link-mode=copy
uv run playwright install chromium
uv run cdexer run --provider ms_learn --limit 5 --output -
```

`--output -` infiere JSON-LD. Los registros salen por `stdout`; logs y el evento `run_summary` salen por `stderr`.

## Opciones del CLI

Ayuda verificada con `uv run cdexer run --help`:

| Opción | Descripción | Valor por defecto |
|---|---|---|
| `--version`, `-V` | Muestra `cdexer 1.2.11` y sale con código `0` | — |
| `--url`, `-u` | URL de catálogo o curso; el dominio detecta el proveedor | — |
| `--provider`, `-p` | Identificador del manifiesto o `all` | — |
| `--output`, `-o` | Archivo CSV/JSON-LD/JSONL o `-` para `stdout` (JSON-LD por defecto) | `results.csv` |
| `--format`, `-f` | `csv`, `jsonld` o `jsonl`; si se omite, se infiere por extensión y `-` usa JSON-LD | inferido |
| `--limit`, `-l` | Máximo de cursos válidos; `0` no limita | `0` |
| `--render` | Renderizado JavaScript con Playwright; Cisco Networking Academy siempre lo usa | desactivado |
| `--enable-bfs` | Activa BFS para sitios sin proveedor; apagado por defecto | desactivado |
| `--enable-modules` | Incluye módulos de Microsoft Learn además de learning paths | desactivado |
| `--max-pages` | Máximo de páginas para el rastreador BFS genérico | `100` |
| `--skip-waf-sensitive` | Omite proveedores sensibles a WAF junto con `--provider all` | desactivado |
| `--resume` | Reanuda una extracción JSONL interrumpida en un archivo | desactivado |
| `--since` | Filtra sitemaps por `<lastmod>` anterior a una fecha ISO | — |
| `--cache-dir` | Caché persistente opcional de detalles de Aprende.org | — |
| `--providers-file` | Selecciona el único manifiesto autoritativo de esta ejecución | `CDEXER_PROVIDERS_FILE` o `mappings/providers.yml` |
| `--allow-disabled` | Permite ejecutar explícitamente un proveedor deshabilitado | desactivado |

```bash
uv run cdexer providers
uv run cdexer providers --format json
uv run cdexer providers validate
uv run cdexer providers list --providers-file config/providers.yml --format json
uv run cdexer probe https://example.org/catalog --json
uv run cdexer run --provider all --skip-waf-sensitive --limit 20 --output -
```

Para administrar un manifiesto propio, crea el archivo destino copiando la semilla (o prepara un `providers.yml` válido) y selecciona esa ruta con `--providers-file` o `CDEXER_PROVIDERS_FILE`. El archivo externo sustituye a la semilla, no la complementa; conserva en él los proveedores que quieras seguir usando.

### Añadir un proveedor declarativo sin escribir Python

`probe` visita una muestra pequeña de páginas públicas; no es una simulación offline ni una garantía de extracción completa. Revisa el informe y el perfil sugerido antes de incorporarlo. La salida JSON completa incluye `suggested_provider`, que `providers set` extrae directamente.

```bash
# 1. Sondear la URL semilla y guardar el informe JSON para revisarlo
uv run cdexer probe https://example.org/catalog --json > probe.json

# 2. Crear el archivo autoritativo inicial si aún no existe
Copy-Item mappings/providers.yml config/providers.yml

# 3. Revisar probe.json; luego añadir el perfil sugerido
uv run cdexer providers set --providers-file config/providers.yml --from-json probe.json

# 4. Validar el manifiesto completo localmente, sin acceder a proveedores
uv run cdexer providers validate --providers-file config/providers.yml

# 5. Ejecutar el perfil declarado
uv run cdexer run --provider example_org --providers-file config/providers.yml --limit 5 --output -
```

En Linux o macOS, usa `cp mappings/providers.yml config/providers.yml` en lugar de `Copy-Item`. `--from-json` acepta un perfil JSON/YAML, el informe JSON de `probe` o `-` para stdin. Si el ID ya existe, `set` lo actualiza; `remove <id>` lo elimina. Ambas operaciones validan el manifiesto resultante y lo publican mediante `.part` y reemplazo atómico.

Ejemplos:

```bash
# CSV para revisión o análisis local
uv run cdexer run -p openlearn --limit 20 --output openlearn.csv --format csv

# Ficha individual detectada por dominio
uv run cdexer run --url "https://www.open.edu/openlearn/..." --output curso.jsonld

# Microsoft Learn: incluir módulos (desactivados por defecto)
uv run cdexer run -p ms_learn --enable-modules --limit 10 --output -

# Catálogo completo en JSONL comprimido, con footer SHA-256 verificable
uv run cdexer run -p openlearn --limit 0 --output openlearn.jsonl.gz

# Reanudar una ejecución interrumpida y cosechar cambios desde una fecha
uv run cdexer run -p openlearn --limit 0 --format jsonl --output openlearn.jsonl.gz --resume --since 2025-01-01
```

## Formatos y códigos de salida

- **JSON-LD**: array de registros interoperables con Schema.org y Dublin Core. Cada valor de propiedad usa `property_id: "auto"`; el recurso se marca `o:is_public: false`, `schema:identifier` incluye `urn:cursodex:sha256:<content_hash>` como identificador privado y las propiedades correspondientes se reflejan en `dcterms:*`. Si la categoría es `Pendiente_Categoria`, se omiten `schema:about` y `dcterms:subject` públicos.
- **CSV**: 27 columnas canónicas, UTF-8 sin BOM y listas multivalor delimitadas por `;`.
- **JSONL**: un ítem compacto por línea y un footer `_cursodex_batch_eof` con conteo, SHA-256 y estado de enumeración. `.jsonl.gz` se verifica antes de publicar; las salidas a archivo se escriben de forma atómica.
- Estos metadatos facilitan el consumo por herramientas compatibles con Schema.org u Omeka S, pero sirven igualmente para cualquier pipeline de datos, scripts propios o análisis local.
- **Streaming y reanudación**: JSONL procesa lotes con memoria acotada; `--resume` mantiene el staging plano `.resume.jsonl`, y `--since` aplica el filtro de `<lastmod>` en sitemaps. `--cache-dir` habilita caché de detalles de Aprende.org.
- **Códigos**: `0` = al menos un curso; `1` = error técnico o de argumentos; `2` = cero cursos sin error técnico.

## Taxonomía Cursodex

La versión 1.2.11 conserva las 17 categorías, `schema_version = "1.0.0"` y los contratos de exportación; incorpora términos de entrada `es`/`en`/`pt`/`fr` conforme a ISO 25964. Normaliza nombres y códigos de idioma a subetiquetas primarias BCP 47, incluidos códigos ISO 639-3 de tres letras; trata valores explícitos `Other`/`Unknown` como `und` y contrasta el idioma de la carcasa con el texto propio de la ficha antes de usarlo. Las duraciones se normalizan como ISO 8601; para un rango temporal explícito usa el límite superior. `sitemap_json_detail` convierte valores numéricos de horas y normaliza nivel y duración declarados por API. En `html_catalog`, `max_pages` limita páginas de navegación y no las fichas individuales; las fichas pendientes se procesan antes de abrir otra página. El límite positivo cuenta cursos que pasan `BatchQualityGate`, por lo que candidatos rechazados no impiden continuar la cola hasta llenar el lote. Si un listado secundario solo expone paginación en HTML estático, el primer listado de ese path se renderiza y sus páginas hermanas se solicitan directamente por browser. Las descripciones genéricas ignoran créditos de imagen y reemplazan recortes de tarjeta con texto limpio de detalle; las keywords descartan etiquetas de CMS/interfaz, breadcrumbs y prosa larga/de objetivos, y los temas separados se dividen sin cortar comas dentro de paréntesis. El límite de descripción del modelo continúa en 350 caracteres. Con `--limit` positivo se publica un lote no vacío aunque el recorrido termine antes del límite y quede incompleto. Sin límite, un fallo de enumeración impide publicar el archivo.

La extracción genérica cubre catálogos Moodle/Totara con hidratación JS acotada, URLs de fichas observadas en JSON XHR same-origin y fallback de `course/view.php?id=...` a `course/info.php?id=...`. Los resúmenes públicos de matrícula siguen siendo elegibles aunque la página incluya un formulario lateral de acceso.

| # | Código CINE-F | Categoría |
|---:|---|---|
| 1 | `0613` | Ciencia de Datos e Inteligencia Artificial |
| 2 | `0612` | Redes, Cloud y Ciberseguridad |
| 3 | `0613` | Programación y Desarrollo de Software |
| 4 | `0414` | Marketing Digital y Comercio Electrónico |
| 5 | `0011` | Competencias Digitales y Ofimática |
| 6 | `061` | Tecnologías de la Información y la Comunicación (General) |
| 7 | `04` | Administración de Empresas y Derecho |
| 8 | `07` | Ingeniería, Industria y Construcción |
| 9 | `05` | Ciencias Naturales, Matemáticas y Estadística |
| 10 | `08` + `052` | Sostenibilidad, Medio Ambiente y Agroalimentación |
| 11 | `09` | Salud y Bienestar |
| 12 | `01` | Educación y Pedagogía |
| 13 | `021` + `022` + `0232` | Artes, Diseño y Humanidades |
| 14 | `03` | Ciencias Sociales, Periodismo e Información |
| 15 | `0231` | Idiomas |
| 16 | `0031` | Desarrollo Personal y Habilidades Transversales |
| 17 | `101`–`104` | Hostelería, Turismo y Servicios |

La categoría **#13** incluye artes, humanidades, Filología, Literatura y Lingüística (`0232`); **#15** corresponde a adquisición y aprendizaje de lenguas (`0231` / MCER). Se prioriza la coincidencia léxica más larga para distinguir, por ejemplo, *English literature* de *English language learning*.

Para el alcance disciplinar, fronteras entre categorías, lista completa de disparadores y contrato previsto para rutas `schema:ItemList`, consulta el [manual maestro de taxonomía](docs/TAXONOMY.md).

## Estructura del repositorio

```text
README.md · ARCHITECTURE.md · PLAN.md · AGENTS.md
cli.py · config.py · pyproject.toml · uv.lock
.agent/rules/cursodex.md · .github/copilot-instructions.md
core/
  crawler.py · extractor.py · parser.py · exceptions.py · manifest.py
  drivers.py · strategy.py · quality.py
providers/
  base.py · ms_learn.py · openlearn.py · aprende.py · netacad.py · __init__.py
schemas/
  models.py · __init__.py
mappings/
  vocab_map.yml · providers.yml
exporters/
  base.py · jsonl_exporter.py · jsonld_exporter.py · csv_exporter.py · __init__.py
utils/
  logger.py · __init__.py
tests/
  conftest.py · test_audit_hardening.py · test_core_architecture.py
  test_exporters_and_cli.py · test_extractor_and_crawler.py · test_models.py
  test_providers.py · test_v094_regressions.py · __init__.py
docs/
  .nojekyll · TAXONOMY.md · USER_GUIDE.md · index.html
legacy/
  scripts retirados, ignorados por Git
```

## Documentación

- [Taxonomía normativa y guía semántica](docs/TAXONOMY.md)
- [Guía de usuario y operación](docs/USER_GUIDE.md)
- [Manual visual HTML](docs/index.html)
- [Arquitectura y contratos](ARCHITECTURE.md)
- [Plan técnico](PLAN.md)
- [Guardrails para agentes](AGENTS.md)
- [Instrucciones de Copilot](.github/copilot-instructions.md)

## Desarrollo y verificación

La suite actual contiene **726 tests** y usa respuestas simuladas; la verificación de release no debe hacer solicitudes reales a proveedores.

```bash
uv run pytest -v
uv run ruff check .
uv run mypy cli.py config.py schemas/ exporters/ utils/ core/ providers/ tests/
```

La metadata del paquete declara licencia MIT en [pyproject.toml](pyproject.toml); no se incluye un archivo `LICENSE` en esta versión.

## Contexto complementario: ecosistema Cursodex y TFM

`cdexer` sigue siendo un CLI autónomo: el ecosistema de producción no es un requisito de instalación ni ejecución. Para el contexto académico y la arquitectura externa vigente a diciembre de 2026, consulta la [arquitectura del ecosistema](PLAN.md#1-contexto-global-y-filosofía-arquitectónica-del-sistema); la [arquitectura interna](ARCHITECTURE.md) mantiene los contratos y límites propios del extractor.

## Estado de cierre documental (28-12-2026)

- **Versión base y conectores:** `v1.2.11` + extracción GraphQL completa de sílabo jerárquico, duración verificada, laboratorios y ediciones multilingües en Cisco Networking Academy (`providers/netacad.py`), conectores API para `freeCodeCamp Español` y `Open edX` (UPVx / IDBx), y driver declarativo `sitemap_json_detail`.
- **Calidad y normalización:** alineación multilingüe ES/EN/PT/FR con ISO 25964, validación de idioma BCP 47 / ISO 639-1/3 frente al texto del curso y salida normalizada `schema:Course` (JSON-LD / JSONL).
- **Licencia e historial:** distribuido bajo licencia MIT (`LICENSE`). Consulta [`CHANGELOG.md`](CHANGELOG.md) para el registro cronológico de commits e hitos.
