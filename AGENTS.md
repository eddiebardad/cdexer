# Guía de Inicio y Directrices para Agentes de IA (AGENTS.md)

Este repositorio (`cdexer`) desarrolla y prueba únicamente el **CLI autónomo de extracción, normalización y serialización semántica** del proyecto de máster Cursodex. La arquitectura vigente del sistema global está resumida en [PLAN.md §1](./PLAN.md#1-contexto-global-y-filosofía-arquitectónica-del-sistema); esos componentes externos no son dependencias ni forman parte del alcance del CLI. Los cambios en modelos, taxonomía o exportadores deben preservar los contratos aguas abajo: `_cursodex_batch_eof`, `urn:cursodex:sha256:...`, `property_id: "auto"` y el espejo `schema:*` ↔ `dcterms:*`.

El CLI no requiere servidor, base de datos externa, n8n, Omeka S ni los módulos administrativos opcionales [DexIngest](https://github.com/eddiebardad/dexingest) (ingesta de lotes y gestión de proveedores) y [DexGrid](https://github.com/eddiebardad/dexgrid) (curación tabular masiva, simulación *dry-run* y reversión). Esos sistemas pertenecen a fases de despliegue externas y no deben incorporarse a este repositorio.

Cualquier agente de IA o desarrollador que trabaje en este proyecto en Visual Studio Code o en cualquier otro entorno automatizado **debe seguir estrictamente esta guía**.

---

## 1. Contexto y Orden de Lectura Obligatoria

La versión vigente se declara en [pyproject.toml](./pyproject.toml); el estado y el historial de releases están en [PLAN.md](./PLAN.md). `cursodex` es un alias de compatibilidad; las salidas son JSONL con footer verificable, JSON-LD y CSV. Se conservan 17 categorías, 3 niveles educativos y 3 tipos de credencial/acceso. Los términos de entrada `es`/`en`/`pt`/`fr` no renombran categorías; el idioma sigue BCP 47, incluye ISO 639-3, contrasta locales de plantilla con el texto de la ficha y usa `und` si no hay certeza. Las duraciones se normalizan a ISO 8601. En `html_catalog`, `max_pages` limita navegación, las fichas pendientes tienen prioridad y `--limit` cuenta cursos tras el gate de calidad; los listados secundarios con cascarón estático se renderizan y las páginas hermanas del mismo path reutilizan el navegador. Se conserva la paginación genérica en navegación y NetAcad limita recursos cross-origin a sus hosts funcionales públicos. El extractor descarta créditos de imagen y sinopsis truncadas, filtra ruido de CMS/interfaz y limpia etiquetas temáticas.

`mappings/providers.yml` contiene los cuatro perfiles semilla iniciales, no una lista fija para todas las ejecuciones. Cada ejecución carga un único manifiesto, sin overlays ni fusiones, por precedencia `--providers-file <ruta>` > `CDEXER_PROVIDERS_FILE` > `mappings/providers.yml`. Si se selecciona un archivo externo, la semilla queda ignorada y ese archivo gobierna por completo la existencia, edición, estado `enabled` y eliminación de proveedores.

Antes de realizar cambios, diagnosticar errores o planificar tareas, consulta en este orden:

1. [ARCHITECTURE.md](./ARCHITECTURE.md): modelo semántico `Course`, ontologías Schema.org y Dublin Core, contratos de exportación y Omeka S v4+.
2. [PLAN.md](./PLAN.md): fotografía externa del ecosistema/TFM en §1, y alcance e historial del extractor.
3. [.agent/rules/cursodex.md](./.agent/rules/cursodex.md): guardrails permanentes del repositorio.
4. [docs/TAXONOMY.md](./docs/TAXONOMY.md): fuentes CINE-F/JRC, límites de clasificación y sinónimos vigentes; mantenerlo sincronizado con `mappings/vocab_map.yml`.

---

## 2. Los 17 Guardrails Críticos del Proyecto (G1 a G17)

* **G1 (Gestor `uv` exclusivo):** Prohibido usar `pip`, `conda` o `poetry`. Instalar entorno con `uv sync --frozen --link-mode=copy`. Ejecutar comandos con `uv run ...`.
* **G2 (Contrato Unix absoluto):** **Prohibido `print()`** en runtime. `sys.stdout` queda reservado para datos estructurados limpios: JSON-LD con `--output -` por defecto, o JSONL/CSV si se especifica el formato. `sys.stderr` recibe 100% de logs y `run_summary` estructurado.
* **G3 (Códigos de salida semánticos):**
  * `0`: $\ge 1$ cursos extraídos con éxito.
  * `2`: 0 cursos extraídos sin error técnico (señal de resultado vacío para cualquier consumidor).
  * `1`: Excepción, fallo de red o sintaxis CLI errónea.
  * Usar siempre `raise typer.Exit(code=N)`.
* **G4 (Herramienta Unix Stateless):** Prohibido añadir frameworks web (FastAPI, Flask, Django), bases de datos locales (SQLite, PostgreSQL, MongoDB, Redis) o clientes HTTP que apunten directamente a Omeka S. La integración con n8n y Omeka S es externa y opcional.
* **G5 (Sin `rdflib`):** Prohibido añadir `rdflib` como dependencia directa o importarlo. Toda validación y serialización se efectúa con Pydantic v2 y diccionarios nativos.
* **G6 (Pydantic v2 estático):** El modelo `Course` en `schemas/models.py` debe ser estático. Prohibido `create_model()` dinámico o monkey-patching.
* **G7 (Extracción semántica primaria):** Usar `extruct` para JSON-LD, Microdata y OpenGraph, priorizando `schema:Course`; `BeautifulSoup4` solo actúa como fallback DOM.
* **G8 (Crawler BFS desactivado por defecto):** `crawl_site()` requiere `--enable-bfs` explícito. Si una URL carece de adaptador y no se pasó el flag, emitir error a `stderr` y salir con código `1`.
* **G9 (Cortesía y User-Agent):** Pausa entre requests `config.COURTESY_DELAY` (1.0s) y User-Agent obligatorio: `CursodexBot/1.0 (+https://cursodex.com; academic research index)`.
* **G10 (Vocabulario controlado CINE-F + marcos JRC):** Las 17 categorías se declaran en `mappings/vocab_map.yml`; prevalece la coincidencia léxica más larga y el orden del vocabulario desempata. Matching con límites de palabra (`match_synonym_boundary`). Si no hay coincidencia $\to$ `category = "Pendiente_Categoria"` y `needs_review = True`.
* **G11 (`legacy/` en `.gitignore`):** Todo archivo obsoleto o de prueba previa reside en `legacy/` fuera de Git.
* **G12 (`--output -`):** Infiere automáticamente `--format jsonld` si no se especificó formato.
* **G13 (Contrato Omeka S v4+):** Cada nodo de propiedad incluye `"property_id": "auto"`. Identificadores y fechas privadas con `"is_public": false`. No incluir `"o:id"` en `@type`. Si `category == "Pendiente_Categoria"`, **omitir** `schema:about` y `dcterms:subject` en el grafo RDF público.
* **G14 (Filtro anti-pago estricto):** Todo curso debe tener `is_accessible_for_free=True`. Rechazar con `ValueError` modelos de pago o pruebas temporales. Clasificar credenciales mediante enum `AccessType`.
* **G15 (Microsoft Learn):** Extraer solo `learningPaths` por defecto; `modules` requiere `--enable-modules`. Mapear duraciones a ISO 8601.
* **G16 (Identidad y Cambios):**
  * `canonical_url`: https forzado, dominios en minúsculas, stripping de puertos `:80` y `:443`, sin parámetros de tracking (`utm_*`, etc.) y anti-redirección de portada (rechaza rutas raíz vacías).
  * `content_hash`: SHA-256 sobre campos descriptivos/pedagógicos con listas ordenadas case-insensitive (`key=str.lower`), excluyendo timestamps y notas.
* **G17 (CSV sin BOM):** Codificación UTF-8 pura sin BOM; columnas separadas por coma, listas multivalor por `;` y puntos y comas internos sustituidos por comas antes de concatenar.

El manifiesto semilla contiene los cuatro conectores originales, `cognitiveclass`, `academiabid` y `santander_open_academy`; AcademiaBID está deshabilitado hasta poder filtrar la vigencia de matrícula. Un manifiesto externo puede declarar cualquier conjunto válido. Microsoft Learn extrae `learningPaths` por defecto. Los drivers genéricos son `sitemap_jsonld`, `sitemap_html`, `sitemap_json_detail`, `jsonld_itemlist`, `html_catalog` y `rss_catalog`; `CoursehoodGate` rechaza índices genéricos y exige evidencia suficiente para emitir una ficha. En `core/` no se incorporan dominios ni reglas específicos de proveedores o catálogos; esto no prohíbe namespaces técnicos como `schema.org` ni el contacto del User-Agent. El motor conserva IDs de query strings, sigue hasta dos saltos de catálogo, prioriza sitemaps curriculares, enriquece solo desde evidencia explícita y extrae JSON-LD/SSR acotado. Los clusters de tarjetas repetidas del contenido principal se priorizan sobre menús y pueden aportar pistas a la ficha; el rescate sin detalle requiere resumen curricular único de al menos 80 caracteres y una página de login. `probe` reemplaza candidatos fallidos dentro de sus presupuestos y emite perfiles `html_catalog` validados con semillas de las muestras válidas para conservar la paridad con `run`.

`cdexer probe` sondea fuentes públicas con límites y validación/pinning de IP por solicitud y redirección; diferencia CDN pasivo de WAF y no reintenta desafíos antibot en Playwright. HTTPX conserva el hostname original para SNI y validación del certificado; Playwright fija la resolución DNS del navegador a hosts públicos validados y aborta imágenes, medios y fuentes. `cdexer providers list|validate|set|remove` inspecciona y administra el único manifiesto activo; las operaciones de escritura validan y reemplazan el archivo atómicamente.

---

La detección genérica de catálogos Moodle/Totara usa hidratación JS condicional y presupuesto de hasta 80 subrecursos por página, URLs de curso same-origin observadas en XHR JSON, fallback público `course/view.php?id=...` → `course/info.php?id=...`, fichas `enrol/index.php?id=...` con resumen curricular, extracción de metadatos adyacentes y preferencia del idioma del contenido sobre el locale de plantilla. Un lote no vacío detenido por un límite efectivo declara `enumeration_complete: false`; si el catálogo se agota antes del límite, puede marcarse completo. Un tope global acota URLs en cola/visitadas. Los listados secundarios cuyo HTML estático solo contiene controles de paginación se renderizan; NetAcad permite sus recursos públicos necesarios de API/estado de autenticación. Los lotes limitados explícitamente pueden publicarse incompletos si contienen cursos; sin límite se mantiene el guardado estricto. Los drivers genéricos completan solo tras agotar limpiamente sus candidatos sin errores ni truncamiento. `SCHEMA_VERSION`, los conectores semilla y el manifiesto no cambian sin decisión explícita.

El límite legal referencial de `description` es de 350 caracteres y no se amplía sin decisión expresa de arquitectura. Toda ejecución o medición en vivo debe escribir sus artefactos temporales exclusivamente en `$env:TEMP` o en el directorio temporal del sistema fuera del árbol Git y limpiarlos antes de cerrar. La suite automatizada debe permanecer offline con respuestas simuladas.

## 3. Comandos de Verificación Innegociables

Antes de dar cualquier tarea por completada o sugerir un commit, ejecuta y comprueba:

```bash
# 1. Ejecutar suite de pruebas unitarias y subprocesos
uv run pytest -v

# 2. Comprobar linters y estilo
uv run ruff check .

# 3. Comprobar tipado estático
uv run mypy cli.py config.py schemas/ exporters/ utils/ core/ providers/ tests/
```
