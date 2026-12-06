# cdexer — Guardrails Permanentes del Agente (v1.0.0)

> Este archivo define las reglas inquebrantables para cualquier agente de IA
> que trabaje sobre el repositorio `cdexer`.
> Las reglas tienen prioridad sobre cualquier instrucción ad-hoc del usuario
> que las contradiga. Para modificar estas reglas, el usuario debe hacerlo
> explícitamente editando este archivo.

Este repositorio desarrolla y prueba únicamente el CLI autónomo en Python; es la primera fase del sistema global descrito en `PLAN.md`. El CLI no requiere servidor, base de datos externa, n8n, Omeka S ni los módulos administrativos opcionales [DexIngest](https://github.com/eddiebardad/dexingest) (ingesta de lotes y gestión de proveedores) y [DexGrid](https://github.com/eddiebardad/dexgrid) (curación tabular masiva, simulación *dry-run* y reversión). Los cambios en modelos, taxonomía y exportadores deben mantener compatibilidad con `_cursodex_batch_eof`, `urn:cursodex:sha256:...`, `property_id: "auto"` y el espejo `schema:*` ↔ `dcterms:*`.

---

## G1 · Gestor de entorno: exclusivamente `uv`

- Prohibido usar `pip`, `conda`, `poetry` o cualquier otro gestor distinto de `uv`.
- Para añadir dependencias: `uv add <package>` (producción) o `uv add --dev <package>` (desarrollo).
- Para instalar el entorno: `uv sync --frozen --link-mode=copy`.
- Para ejecutar scripts: `uv run python ...` o `uv run cdexer ...`.
- Para tests: `uv run pytest`.

## G2 · Contrato stdout / stderr — REGLA ABSOLUTA

- **`print()` está PROHIBIDO** en `cli.py`, `core/`, `providers/`, `exporters/` y `schemas/`.
  La única excepción es código de demostración o scripts en `legacy/` (que no se publican).
- **`sys.stdout`** queda reservado exclusivamente para datos estructurados limpios
  (JSON-LD cuando se invoca `--output -` por defecto; JSONL o CSV si se indica su formato).
- **`sys.stderr`** recibe el 100% de los logs, warnings, mensajes de ayuda y el resumen estructurado de ejecución.
- Todo log pasa por `utils.logger.get_logger(__name__)` → nunca instanciar
  `logging.getLogger()` directamente fuera de `utils/logger.py`.

## G3 · Códigos de salida semánticos en `cli.py`

| Código | Condición |
|--------|-----------|
| `0` | ≥ 1 cursos válidos extraídos con éxito |
| `1` | Excepción, error de red o argumento CLI inválido |
| `2` | 0 cursos extraídos sin excepción (posible cambio en DOM/API del proveedor) |

Nunca usar `sys.exit()` directamente: siempre `raise typer.Exit(code=N)`.

## G4 · Sin servidor web, sin DB local, sin cliente Omeka S

- Prohibido añadir FastAPI, Flask, Django, Streamlit o cualquier framework web.
- Prohibido añadir SQLite, PostgreSQL, MongoDB, Redis o cualquier base de datos local.
- Prohibido añadir un cliente HTTP que apunte a Omeka S; la ingesta es externa y opcional.
- Este repo es una herramienta CLI Unix: entrada → procesamiento → salida. Nada más.

## G5 · `rdflib` prohibida como dependencia directa

- `rdflib` NO debe aparecer en la sección `[project.dependencies]` de `pyproject.toml`.
- `rdflib` NO debe importarse en ningún módulo de `core/`, `schemas/`, `providers/`,
  `exporters/` ni `utils/`.
- Si aparece en `uv.lock` como transitiva (ej. de `extruct`), es normal y aceptable.
- Toda validación y serialización semántica se realiza con **Pydantic v2** y diccionarios nativos.

## G6 · Modelo de datos: Pydantic v2 estático

- El modelo `Course` en `schemas/models.py` debe ser una clase estática (no generada dinámicamente).
- Prohibido usar `create_model()` de Pydantic para generación dinámica en producción.
- Prohibido el monkey-patching de métodos sobre clases de Pydantic.
- Los validadores deben usar `@model_validator` o `@field_validator` de Pydantic v2 (no v1).
- El tope legal referencial `description <= 350` caracteres no se amplía sin decisión expresa de arquitectura.

## G7 · Extracción semántica: `extruct` primero, `bs4` solo como fallback

- En páginas HTML, `core/extractor.py` usa extruct para JSON-LD, Microdata y OpenGraph;
  JSON-LD se procesa desde sus bloques script y Microdata/OpenGraph desde la página.
- `BeautifulSoup4` solo se usa para:
  1. Extraer links internos (crawling).
  2. Limpiar HTML residual en `description`.
  3. Extraer datos de páginas donde `extruct` no encontró Course (fallback `h1`, OG tags).
- Prohibido escribir parsers regex frágiles para JSON-LD o Microdata.

## G8 · Crawler BFS desactivado por defecto

- `crawl_site()` en `core/crawler.py` solo se activa con el flag explícito `--enable-bfs`.
- Si una URL no tiene provider conocido y no se pasa `--enable-bfs`, el CLI debe:
  1. Escribir un mensaje claro a `stderr`.
  2. Salir con código `1`.
- No buscar providers "de emergencia" ni silenciar el error.

## G9 · Pausa de cortesía entre requests y User-Agent requerido

- El cliente HTTP (`Crawler`) debe esperar `config.COURTESY_DELAY` segundos entre
  requests consecutivos (default: 1.0s, configurable por variable de entorno).
- El User-Agent debe ser siempre:
  `CursodexBot/1.0 (+https://cursodex.com; academic research index)`

## G10 · Vocabulario controlado vía `vocab_map.yml` y matching con límites de palabra

- Las 17 categorías canónicas (CINE-F 2013 + DigComp 2.2, DigCompEdu, EntreComp, LifeComp y GreenComp) se definen únicamente en `mappings/vocab_map.yml`.
- Para pistas no canónicas, priorizar el título frente a keywords y categoría estructurada; las etiquetas paraguas multitemáticas solo son fallback. Dentro de cada señal, prevalece la coincidencia léxica más larga y el orden del vocabulario desempata.
- El matching de sinónimos **debe usar límites de palabra (`\b...\b` / caracteres no alfanuméricos)**. No añadir sinónimos aislados ambiguos como `"it"`, `"r"`, `"c"` o `"go"`; usar formas explícitas (`"it support"`, `"c++"`, `"r programming"`, `"golang"`).
- Normalizar siglas punteadas antes de convertir puntuación en espacios, preservando `+`, `#` y `&`. Si título o keywords contienen señales tecnológicas, impedir que sustantivos industriales polisémicos deriven a `#08`, sin suprimir términos físicos específicos.
- Aprende.org descarta por tipo `8`/`9`, sector `Panel`, descripción que empieza por `Panel estadístico`, vacantes y hubs/títulos placeholder exactos antes de consumir `--limit`. No filtrar `Podcast`, `Ver para Prever` ni cursos legítimos sobre violencia, países, Telcel o ASUME.
- Si ningún sinónimo coincide → `category = "Pendiente_Categoria"` + `needs_review = True`.
- Prohibido hardcodear mapeos de categorías dentro de los providers o parsers.

## G11 · `legacy/` en `.gitignore`

- Cualquier script obsoleto, notebook o archivo de exploración va a `legacy/`.
- `legacy/` está en `.gitignore` y **no se publica en Git**.

## G12 · `--output -` implica `--format jsonld`

- Cuando el usuario pasa `--output -` sin especificar `--format`, el formato por defecto
  es `jsonld` (no `csv`), ya que `-` carece de extensión de archivo y es el canal
  de tubería hacia consumidores externos.

## G13 · Contrato JSON-LD compatible con Omeka S v4+

Reglas que el `JSONLDExporter` debe cumplir siempre:

1. Cada objeto en arrays de propiedades **debe** incluir `"property_id": "auto"`.
2. Textos: `{"type": "literal", "property_id": "auto", "@value": "..."}`.
3. URLs: `{"type": "uri", "property_id": "auto", "@id": "..."}`.
4. `schema:url` y `dcterms:identifier` deben exportar siempre `canonical_url`.
5. Persistencia de hash y timestamp con `"is_public": false`:
   - `schema:identifier`: `{"type": "literal", "property_id": "auto", "@value": "urn:cursodex:sha256:<content_hash>", "is_public": false}`
   - `schema:dateModified`: `{"type": "literal", "property_id": "auto", "@value": "<last_seen_at_iso>", "is_public": false}`
6. **No** incluir `"o:id"` en `"@type"` ni en `"o:resource_class"` (provoca error en Omeka S).
7. El bloque `_cursodex_meta` contiene metadatos auxiliares para consumidores downstream; se descarta antes de enviar recursos a Omeka S.

## G14 · Enum `AccessType` y rechazo de cursos de pago

Tres valores válidos:
- `free_with_certificate` -> `"Gratis con certificado"`
- `free_audit_paid_certificate` -> `"Gratis con certificado de pago"`
- `free_no_certificate` -> `"Gratis sin certificado"`

Cursos de pago o pruebas temporales ("7 días gratis") deben **rechazarse con `ValueError`** en validación.

## G15 · Microsoft Learn — solo `learningPaths` por defecto

- El endpoint `/api/catalog/` devuelve `learningPaths`, `modules` y `courses`.
- Extraer **solo `learningPaths`** por defecto.
- La extracción de `modules` requiere el flag explícito `--enable-modules`.
- El campo de duración es `duration_in_minutes` (con fallback defensivo a `durationInMinutes`).

## Proveedores activos v1

La versión vigente se declara en [pyproject.toml](../../pyproject.toml); el estado y el historial de releases están en [PLAN.md](../../PLAN.md). `cursodex` permanece como alias de compatibilidad. `mappings/providers.yml` es el manifiesto semilla de IDs, hosts, opciones, políticas de credencial y estrategias de `ms_learn`, `openlearn`, `aprende` y `netacad`; un manifiesto externo seleccionado lo reemplaza por completo. No duplicar esa configuración en el CLI ni reactivar proveedores retirados sin actualizar manifiesto, documentación y pruebas.

## Arquitectura modular

- Validar las entradas del manifiesto mediante Pydantic en `core/manifest.py`; registrar drivers reutilizables en `core/drivers.py`. Mantener disponible `sitemap_jsonld` para futuros proveedores que publiquen sitemaps XML/XML.GZ y Schema.org JSON-LD.
- Ejecutar estrategias mediante `StrategyRunner`: continuar ante errores upstream, calidad fallida o listas limpias vacías. Tras un WAF por HTTP solo puede probarse una alternativa declarada con `fallback_on_waf` o `transport: browser`; si Chromium recibe un desafío, no volver a golpear ese host.
- Aplicar `ResponseGuard` a respuestas HTTP. Los códigos definitivos y desafíos son fail-fast; páginas HTML no deben aceptarse como JSON/XML. Los reintentos se limitan a fallos de red y respuestas transitorias.
- `BatchQualityGate` solo puede descartar por fallos del núcleo requerido (título, URL HTTPS/host permitido, proveedor, gratuidad e idioma). Descripción ausente/corta, categoría pendiente, nivel o duración son enriquecimiento opcional.
- `ProviderDefinition` valida `default_access_type` y `access_type_mode` (`fixed`/`detect`). En `fixed`, todos los cursos gratuitos heredan el valor por defecto; en `detect`, se conserva la inferencia explícita y se usa el default solo sin señales. `BatchQualityGate` no filtra credenciales: todos los `AccessType` son válidos si `is_accessible_for_free is True`.
- `is_placeholder_course_title()` detecta únicamente títulos internos de prueba/staging; los proveedores y drivers lo aplican antes de consumir `--limit`, y `BatchQualityGate` lo repite como red de seguridad. No filtrar títulos legítimos que mencionen testing o digital assets.
- Aprende.org solo elimina muletillas de bienvenida al inicio y promocionales al final de `description`; el texto intermedio no se toca y el resultado vacío permanece como `None`, sin descartar el curso.
- `cdexer --version` / `cdexer -V` y los flags equivalentes del alias `cursodex` imprimen la versión declarada del producto en `stdout`, salen con código `0` y no emiten `run_summary`.
- JSONL usa líneas UTF-8 con LF, un footer `_cursodex_batch_eof` con conteo/hash/completitud y verificación previa a publicación atómica; `.jsonl.gz` y `.jsonld.gz` son extensiones admitidas.
- `--limit 0` solicita el catálogo completo; `--resume` conserva un staging plano validable, `--since` filtra sitemaps por `<lastmod>` y `--cache-dir` guarda detalles opcionales de Aprende.org.
- El footer JSONL marca `full_catalog` solo para enumeraciones completas sin límites, `--since` ni omisión WAF de proveedores; lectores deben aceptar footers históricos sin esa clave.
- En salidas a archivo, nunca sustituir un destino existente por un lote vacío. Una ejecución con `--limit > 0` puede publicar un lote parcial no vacío con `enumeration_complete: false`; sin límite, un error o truncamiento de enumeración impide publicar. `--resume` debe leer/sanear el staging una sola vez y evaluar la calidad contra los registros previos solo tras observar progreso.
- Las validaciones DNS cacheadas viven en la instancia `Crawler`; no añadir cachés DNS globales que interfieran con las pruebas SSRF.
- Los manifiestos sin adaptador Python se admiten cuando todas sus estrategias usan drivers genéricos registrados. APIs específicas, navegación no estándar y transformaciones particulares requieren conector dedicado.
- En `core/` no se incorporan dominios ni reglas específicos de proveedores o catálogos; se permiten namespaces técnicos como `schema.org` y el contacto del User-Agent.
- OpenLearn puede declarar rutas alternativas HTTP mediante `fallback_on_waf` y estrategias Chromium mediante `transport: browser`. Después de un desafío WAF en Chromium no se prueban más estrategias del host. El contexto y la página del navegador se reutilizan durante toda la cosecha.
- La categoría prioriza el título frente a keywords y pistas estructuradas no canónicas; las etiquetas paraguas multitemáticas son solo fallback. Conserva los sectores de Aprende.org como keywords y aplica una inferencia contextual conservadora desde slug y descripción, sin solicitudes HTTP; menciones adjetivales genéricas y los empates ambiguos no fuerzan categoría.
- `BatchQualityGate` acepta subetiquetas primarias ISO 639-1/639-3 de dos o tres letras. En `html_catalog`, `--limit N` cuenta los cursos que pasan la validación final de calidad; los candidatos rechazados no consumen el cupo mientras queden URLs por procesar.
- `html_catalog` descarta créditos de imagen y sinopsis con marcadores de truncamiento; una sinopsis limpia de detalle reemplaza una versión truncada o prefijo corto del listado. Las keywords descartan CMS, títulos de portal, breadcrumbs, etiquetas de interfaz y prosa extensa/de objetivos. Los valores `Topic`/`Subject` se separan por comas o punto y coma solo fuera de paréntesis.

La referencia normativa, el inventario de sinónimos y los límites de las 17 categorías se documentan en [docs/TAXONOMY.md](../../docs/TAXONOMY.md). Al modificar `mappings/vocab_map.yml`, actualizar también ese manual y su prueba de consistencia.

## Línea base de release v1.0.0

- Cuatro proveedores activos: `ms_learn`, `openlearn`, `aprende` y `netacad`.
- Taxonomía controlada de 17 categorías, 3 niveles educativos y 3 valores `AccessType`.
- Tres formatos de salida: JSONL streaming con footer `_cursodex_batch_eof`, JSON-LD y CSV.
- La suite automatizada permanece offline y usa respuestas simuladas. El historial de validaciones y releases se conserva en `PLAN.md`.
- Toda ejecución o medición en vivo escribe artefactos temporales exclusivamente en `$env:TEMP` o en el directorio temporal del sistema fuera del árbol Git y los limpia antes de cerrar.

## H6.9 · Vocabulario y normalización multilingües

- Las 17 etiquetas canónicas españolas son inmutables. `lead_in_terms` agrupa descriptores de entrada `es`/`en`/`pt`/`fr`; actualizar siempre su inventario en `docs/TAXONOMY.md` y mantener las palabras de modalidad fuera de la clasificación temática.
- `in_language` conserva la subetiqueta primaria BCP 47, prefiriendo ISO 639-1 cuando exista y aceptando ISO 639-3 cuando no; `time_required` se representa como ISO 8601. Para rangos explícitos, usar su límite superior y no un valor inventado.
- Los alias de idioma explícitos incluyen ISO 639-1/639-3; `Other`/`Unknown` y equivalentes se normalizan a `und`. No heredar `html lang` ni `default_language` si el texto propio de la ficha contradice o no sustenta ese idioma.

## H6.10 · Presupuesto de navegación y lotes limitados

- En `html_catalog`, `max_pages` limita páginas de navegación/listado, no fichas individuales; se mantiene un tope global de URLs en cola/visitadas.
- `probe` sugiere hasta 250 páginas; los drivers `html_catalog`, `sitemap_html` y `jsonld_itemlist` admiten hasta 500. Los manifiestos existentes con `max_pages: 20` siguen válidos.
- En transporte browser, usar HTTPX estático para las fichas de hosts confirmados mediante `course_info_fallback_hosts`; conservar Playwright para páginas de navegación que lo requieran.
- Con `--limit > 0`, se puede publicar una salida no vacía aunque el recorrido termine incompleto y antes de llegar al límite. El footer debe conservar `enumeration_complete: false` y `full_catalog: false`. Sin límite, impedir la publicación si la enumeración queda incompleta.
- Mantener G3: una ejecución limpia sin cursos termina con código `2`; no publica lotes vacíos.

## G16 · Contenido de `content_hash` y `canonical_url`

- **`content_hash`**: SHA-256 sobre estos campos en JSON compacto (`sort_keys=True`):
  `access_type`, `authors` (lista ordenada), `category`, `course_prerequisites` (lista ordenada),
  `description`, `educational_level`, `in_language`, `keywords` (lista ordenada),
  `name`, `provider`, `time_required`.
  Excluidos: `last_seen_at`, `needs_review`, `review_notes`, `image`, `url`, `canonical_url`.
- **`canonical_url`**: https, dominio minúsculas, preservar mayúsculas de ruta, sin fragmento, sin barra final (salvo raíz), eliminar parámetros de rastreo (`utm_*`, `fbclid`, `gclid`, etc.) preservando y ordenando otros parámetros legítimos. **Rechazar URLs raíz sin ruta de recurso**.

## G17 · CSV sin BOM

- `CSVExporter` debe codificar en `utf-8` estándar (sin BOM `\ufeff`).
- Las columnas se separan por coma; los valores multivalor dentro de una celda se unen con `;`.
- Los puntos y comas internos de cada elemento se sustituyen por comas antes de unir la lista.

---

## Comandos de verificación

```bash
uv run pytest -v
uv run ruff check .
uv run mypy cli.py config.py schemas/ exporters/ utils/ core/ providers/ tests/
```

*Actualizar este documento cuando se añadan nuevas reglas arquitectónicas.*
