# Cursodex Extractor

[Documentación web en GitHub Pages](https://eddiebardad.github.io/cursos/) · [Repositorio en GitHub](https://github.com/eddiebardad/cursos) · [Releases](https://github.com/eddiebardad/cursos/releases)

**Cursodex Extractor 0.9.5** es un programa CLI independiente en Python para extraer, normalizar y clasificar metadatos de cursos abiertos. Emite JSONL, JSON-LD o CSV y enlaza a los proveedores originales; no aloja sus contenidos.

La instalación y el uso del CLI no requieren servidor, base de datos externa, n8n, Omeka S ni DexGrid. Sí se necesita acceso de red a las fuentes seleccionadas para obtener sus metadatos.

## Arquitectura interna

```mermaid
flowchart LR
    SRC["Fuentes de cursos<br/>APIs · sitemaps · páginas"] --> STR["Estrategias<br/>HTTPX · Playwright"]
    STR --> EXT["Extracción<br/>JSON-LD · Microdata · OpenGraph · DOM"]
    EXT --> MODEL["Course<br/>Pydantic · taxonomía"]
    MODEL --> OUT["Exportadores<br/>JSONL · JSON-LD · CSV"]
```

El proceso es stateless: lee fuentes, normaliza un modelo común y escribe la salida solicitada. No conecta con un repositorio de destino.

## Proveedores activos en v0.9.5

| Identificador | Fuente y motor | Idioma predominante | Política de acceso |
|---|---|---|---|
| `ms_learn` | Microsoft Learn; API JSON, `learningPaths` por defecto | Inglés y español | Cursos gratuitos con `Gratis con certificado` por configuración fija |
| `openlearn` | The Open University; sitemap `.xml.gz`, `extruct` y DOM de fichas | Inglés | Cursos gratuitos con `Gratis con certificado` por configuración fija |
| `aprende` | Aprende.org; API JSON (lista raíz o contenedores) y detalle perezoso | Español | Cursos gratuitos con `Gratis con certificado` por configuración fija |
| `netacad` | Cisco Networking Academy; SPA con Playwright | Inglés y otros | Requiere precio gratuito explícito; aplica `Gratis con certificado` por configuración fija, aunque la tarjeta no lo mencione |

HubSpot Academy no forma parte del catálogo activo. Se retiró tras comprobar que su sitemap ya no publicaba rutas `/courses/` y que la página observada era una shell SPA sin datos de curso aprovechables en HTML estático.

OpenLearn prueba primero HTTPX para sitemaps y páginas. Si Cloudflare devuelve un 403 de desafío, el manifiesto permite probar una ruta HTTP alternativa y después un respaldo Chromium con un solo contexto y página; si Chromium también recibe un desafío/CAPTCHA, el extractor se detiene sin intentar eludirlo. El proveedor conserva `datacenter_waf_sensitive: true`, por lo que `--skip-waf-sensitive` permite omitirlo en ejecuciones donde ese proveedor esté marcado como sensible a WAF.

El catálogo, las credenciales por defecto y su modo de resolución se declaran en [`mappings/providers.yml`](mappings/providers.yml) y se validan con Pydantic. `access_type_mode: fixed` hace heredar `default_access_type` a todos los cursos gratuitos; `detect` conserva la credencial inferida de metadatos/HTML y usa el default solo si no hay señal explícita. Los cursos de pago se siguen omitiendo antes de consumir `--limit`. `BatchQualityGate` no rechaza por credencial y solo exige `is_accessible_for_free is true`. El driver genérico `sitemap_jsonld` permite incorporar fuentes estándar con una entrada YAML.

La raíz del CLI admite `cursodex --version` y `cursodex -V`, que imprimen únicamente la versión. Los conectores omiten títulos de prueba conocidos antes de aplicar `--limit`; Aprende.org elimina únicamente los saludos de plantilla iniciales y cierres promocionales finales, sin recortar texto intermedio ni invalidar descripciones vacías. Proveedores estándar respaldados por drivers genéricos, como `sitemap_jsonld`, pueden declararse solo en YAML; los flujos que requieren APIs o transformaciones específicas siguen necesitando un conector dedicado.

## Inicio rápido

Requisitos: Python 3.11+, [`uv`](https://docs.astral.sh/uv/) y Chromium de Playwright para Cisco Networking Academy y el respaldo local de OpenLearn. Usa `uv` para instalar y ejecutar el proyecto.

### Windows PowerShell

```powershell
git clone https://github.com/eddiebardad/cursos.git
Set-Location cursos
uv sync --frozen --link-mode=copy
uv run playwright install chromium
uv run cursodex run --provider ms_learn --limit 5 --output -
```

### Linux o macOS (Bash)

```bash
git clone https://github.com/eddiebardad/cursos.git
cd cursos
uv sync --frozen --link-mode=copy
uv run playwright install chromium
uv run cursodex run --provider ms_learn --limit 5 --output -
```

`--output -` infiere JSON-LD. Los registros salen por `stdout`; logs y el evento `run_summary` salen por `stderr`.

## Opciones del CLI

Ayuda verificada con `uv run cursodex run --help`:

| Opción | Descripción | Valor por defecto |
|---|---|---|
| `--version`, `-V` | Muestra `cursodex-extractor 0.9.5` y sale con código `0` | — |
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

```bash
uv run cursodex providers
uv run cursodex providers --format json
uv run cursodex run --provider all --skip-waf-sensitive --limit 20 --output -
```

Ejemplos:

```bash
# CSV para revisión o análisis local
uv run cursodex run -p openlearn --limit 20 --output openlearn.csv --format csv

# Ficha individual detectada por dominio
uv run cursodex run --url "https://www.open.edu/openlearn/..." --output curso.jsonld

# Microsoft Learn: incluir módulos (desactivados por defecto)
uv run cursodex run -p ms_learn --enable-modules --limit 10 --output -

# Catálogo completo en JSONL comprimido, con footer SHA-256 verificable
uv run cursodex run -p openlearn --limit 0 --output openlearn.jsonl.gz

# Reanudar una ejecución interrumpida y cosechar cambios desde una fecha
uv run cursodex run -p openlearn --limit 0 --format jsonl --output openlearn.jsonl.gz --resume --since 2025-01-01
```

## Formatos y códigos de salida

- **JSON-LD**: array de registros interoperables con Schema.org y Dublin Core. Cada valor de propiedad usa `property_id: "auto"`; el recurso se marca `o:is_public: false`, `schema:identifier` incluye `urn:cursodex:sha256:<content_hash>` como identificador privado y las propiedades correspondientes se reflejan en `dcterms:*`. Si la categoría es `Pendiente_Categoria`, se omiten `schema:about` y `dcterms:subject` públicos.
- **CSV**: 27 columnas canónicas, UTF-8 sin BOM y listas multivalor delimitadas por `;`.
- **JSONL**: un ítem compacto por línea y un footer `_cursodex_batch_eof` con conteo, SHA-256 y estado de enumeración. `.jsonl.gz` se verifica antes de publicar; las salidas a archivo se escriben de forma atómica.
- Estos metadatos facilitan el consumo por herramientas compatibles con Schema.org u Omeka S, pero sirven igualmente para cualquier pipeline de datos, scripts propios o análisis local.
- **Streaming y reanudación**: JSONL procesa lotes con memoria acotada; `--resume` mantiene el staging plano `.resume.jsonl`, y `--since` aplica el filtro de `<lastmod>` en sitemaps. `--cache-dir` habilita caché de detalles de Aprende.org.
- **Códigos**: `0` = al menos un curso; `1` = error técnico o de argumentos; `2` = cero cursos sin error técnico.

## Taxonomía Cursodex

El vocabulario de [mappings/vocab_map.yml](mappings/vocab_map.yml) contiene **17 etiquetas canónicas** basadas en UNESCO CINE-F 2013 y complementadas por DigComp 2.2, DigCompEdu, EntreComp, LifeComp y GreenComp. La versión 0.9.5 conserva las categorías y los contratos de exportación; JSONL incorpora un indicador retrocompatible de catálogo completo y protege los destinos ante lotes vacíos o truncados.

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

La suite actual contiene **517+ casos parametrizados** y usa respuestas simuladas; la verificación de release no debe hacer solicitudes reales a proveedores.

```bash
uv run pytest -v
uv run ruff check .
uv run mypy cli.py config.py schemas/ exporters/ utils/ core/ providers/ tests/
```

La metadata del paquete declara licencia MIT en [pyproject.toml](pyproject.toml); no se incluye un archivo `LICENSE` en esta versión.

## Caso de uso en producción (`cursodex.com`) — externo a este repositorio

Estos componentes de producción no forman parte de este repositorio ni son necesarios para instalar o ejecutar el CLI. Un orquestador como n8n puede consumir JSONL y validar `_cursodex_batch_eof` antes de procesar el lote; `canonical_url` y `urn:cursodex:sha256:<content_hash>` permiten detectar identidad y cambios. Para enviar registros a Omeka S, el consumidor puede usar `property_id: "auto"`, `o:is_public: false`, el espejo `schema:*` ↔ `dcterms:*` y la omisión de `Pendiente_Categoria` en las propiedades públicas. Las actualizaciones deben preservar campos curatoriales mediante Read-Merge-PUT; CSV Import / Bulk Import y una tabla como DexGrid son opciones de ingesta y revisión externas. Consulta la [arquitectura global](ARCHITECTURE.md) y el [plan maestro por fases](PLAN.md).
