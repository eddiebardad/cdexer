# Guía de usuario y operación

Guía práctica para ejecutar cdexer 1.2.10 como programa CLI independiente en Python. Extrae, normaliza y clasifica metadatos de cursos abiertos; no descarga ni aloja el contenido del curso.

El CLI no requiere servidor, base de datos externa, n8n, Omeka S ni los módulos administrativos opcionales [DexIngest](https://github.com/eddiebardad/dexingest) y [DexGrid](https://github.com/eddiebardad/dexgrid). Para extraer datos sí necesita acceso de red a los catálogos de los proveedores seleccionados.

El comando principal es `cdexer`; el ejecutable `cursodex` se mantiene como alias de compatibilidad hacia `cdexer` y ambos muestran `cdexer 1.2.10`.

## 1. Instalación desde cero

### Requisitos

- Python 3.11 o superior.
- [`uv`](https://docs.astral.sh/uv/) instalado y disponible en `PATH`.
- Chromium de Playwright para Cisco Networking Academy (NetAcad) y como respaldo local de OpenLearn ante 403; OpenLearn puede seguir funcionando por HTTPX cuando no está bloqueado.
- Acceso de red a los catálogos públicos. El cliente aplica un User-Agent identificable y pausas de cortesía.

### Windows PowerShell

```powershell
git clone https://github.com/eddiebardad/cdexer.git
Set-Location cdexer
uv sync --frozen --link-mode=copy
uv run playwright install chromium
uv run cdexer --help
uv run cdexer run --help
uv run cdexer --version
$env:PYTHONDONTWRITEBYTECODE = '1'
uv run --offline --no-sync pytest -v -p no:cacheprovider
```

### Linux o macOS (Bash)

```bash
git clone https://github.com/eddiebardad/cdexer.git
cd cdexer
uv sync --frozen --link-mode=copy
uv run playwright install chromium
uv run cdexer --help
uv run cdexer run --help
uv run cdexer -V
export PYTHONDONTWRITEBYTECODE=1
uv run --offline --no-sync pytest -v -p no:cacheprovider
```

No es necesario instalar dependencias con `pip`: `uv sync --frozen` usa el lockfile del proyecto. La instalación de Chromium se ejecuta una vez por entorno.

### Configuración por entorno

Las variables opcionales se leen en [config.py](../config.py) al iniciar el proceso. Los valores predeterminados son:

| Variable | Predeterminado | Uso |
|---|---:|---|
| `USER_AGENT` | `CursodexBot/1.0 (+https://cursodex.com; academic research index)` | Identifica el tráfico del extractor; mantén una identidad clara y descriptiva. |
| `HTTP_TIMEOUT` | `30.0` segundos | Timeout de las solicitudes HTTP. |
| `COURTESY_DELAY` | `1.0` segundo | Pausa mínima entre solicitudes del cliente HTTP. |
| `LOG_LEVEL` | `INFO` | Nivel de logging enviado a `stderr`. |

Ejemplo temporal en PowerShell:

```powershell
$env:COURTESY_DELAY = "1.0"
$env:HTTP_TIMEOUT = "30"
uv run cdexer run -p openlearn --limit 5 --output -
```

Ejemplo temporal en Bash:

```bash
COURTESY_DELAY=1.0 HTTP_TIMEOUT=30 \
  uv run cdexer run -p openlearn --limit 5 --output -
```

## 2. Recetario práctico

Los cuatro proveedores iniciales y sus estrategias se mantienen en [`mappings/providers.yml`](../mappings/providers.yml). Consulta el manifiesto activo desde el CLI:

```bash
uv run cdexer providers
uv run cdexer providers --format json
```

#### Manifiesto autoritativo: exactamente un archivo por ejecución

No hay overlays, fusión con la semilla ni proveedores añadidos implícitamente. El único manifiesto activo se resuelve en este orden:

1. `--providers-file <ruta>`
2. `CDEXER_PROVIDERS_FILE`
3. `mappings/providers.yml` (semilla predeterminada del repositorio)

Cuando se elige una ruta externa, por ejemplo `/etc/cdexer/providers.yml`, `mappings/providers.yml` queda completamente ignorado. El archivo externo gobierna el catálogo al 100 %: puedes editar o eliminar perfiles semilla, y un perfil eliminado no sigue disponible como adaptador Python oculto. `enabled: false` conserva el perfil en la lista, lo excluye de `--provider all` y requiere `--allow-disabled` para invocarlo explícitamente.

El manifiesto también define `default_access_type` y `access_type_mode`. En modo `fixed`, cada curso gratuito hereda el tipo por defecto del proveedor; los cursos de pago siguen descartándose antes de aplicar el límite. En modo `detect`, el conector conserva la credencial que encuentre en metadatos o HTML y aplica el valor por defecto únicamente cuando no hay señal explícita. Los cuatro proveedores semilla usan `Gratis con certificado` en modo `fixed`. El quality gate acepta los tres tipos de acceso siempre que `is_accessible_for_free` sea `true`.

La opción `--providers-file` está disponible para `run` y para los comandos `providers`; también se puede seleccionar el mismo archivo mediante `CDEXER_PROVIDERS_FILE`:

```bash
uv run cdexer providers list --providers-file config/providers.yml --format table
uv run cdexer providers validate --providers-file config/providers.yml
uv run cdexer run --provider openlearn --providers-file config/providers.yml --limit 5 --output -
```

### Añadir un proveedor declarativo sin escribir Python

El flujo es `cdexer probe <seed_url> [--json]` → revisión humana del perfil sugerido → `cdexer providers set --providers-file <ruta> --from-json <informe>` → `cdexer providers validate --providers-file <ruta>` → `cdexer run --provider <id> --providers-file <ruta>`. El sondeo consulta una muestra acotada de una fuente pública y **sí usa la red**; revisa el resultado antes de guardarlo. `providers validate` sí es local/offline.

```bash
# Sondear la semilla y guardar el informe JSON determinista
uv run cdexer probe https://example.org/catalog --id example_org --name "Example Academy" --json > probe.json

# Preparar un manifiesto propio si aún no existe; será el único manifiesto activo
Copy-Item mappings/providers.yml config/providers.yml

# Revisa probe.json y su suggested_provider antes de incorporarlo
uv run cdexer providers set --providers-file config/providers.yml --from-json probe.json
uv run cdexer providers validate --providers-file config/providers.yml

# Ejecutar el proveedor incorporado desde ese manifiesto
uv run cdexer run --provider example_org --providers-file config/providers.yml --limit 5 --output -
```

En Linux o macOS, sustituye `Copy-Item` por `cp`. Si el archivo destino ya existe, `set` añade el perfil o reemplaza la entrada del mismo ID. El comando admite el JSON completo de `probe` (extrae `suggested_provider`), un objeto de proveedor JSON/YAML o `-` para stdin. `remove <id>` retira el perfil incluso si era semilla; `set` y `remove` validan el documento final y lo publican mediante un `.part`, `fsync` y reemplazo atómico. La familia de comandos es `cdexer providers list|validate|set|remove`; `cdexer providers` y `cdexer providers --format json` mantienen la lista clásica.

### Drivers declarativos y aceptación de fichas

| Driver | Descubrimiento y uso |
|---|---|
| `sitemap_jsonld` | Sitemap XML/XML.GZ (incluidos índices) y fichas con `schema:Course` JSON-LD. |
| `sitemap_html` | URLs de sitemap o sitemaps anunciados por `robots.txt`; extrae fichas con parsers estructurados, SSR JSON y selectores/DOM configurados. |
| `sitemap_json_detail` | Descubre URLs en sitemap y consulta un endpoint JSON por slug con `api_url_template`, `record_path`, cabeceras y `field_map`; conserva como canónica la URL del sitemap. |
| `jsonld_itemlist` | Descubre entradas de `schema:ItemList` / `CollectionPage`; opcionalmente sigue enlaces a fichas. |
| `html_catalog` | Descubre enlaces de una o más páginas HTML, con selector de paginación y tope `max_pages`. Marca completa la enumeración al agotar limpiamente la cola; si queda trabajo pendiente al alcanzar el tope o hay errores de URL, la marca como incompleta. |
| `rss_catalog` | Descubre enlaces desde feeds RSS 2.0 o Atom y opcionalmente consulta las fichas. |

`CoursehoodGate` evita convertir páginas genéricas en cursos: rechaza tipos JSON-LD de catálogo, títulos genéricos y listados con varias fichas; prioriza JSON-LD/Microdata y datos SSR con forma de curso; acepta selectores CSS explícitos con título real y descripción de al menos 40 caracteres. El fallback DOM, si se habilita, exige URL incluida, título de `<h1>`, `<h2>` principal u OpenGraph y descripción sustantiva de al menos 60 caracteres; normalmente exige dos señales curriculares, con una excepción de ruta de detalle explícita para `/courses/<id>/about`, `/training/modules/<slug>` y rutas homólogas. `/about` y `/es/about-us` institucionales siguen bloqueadas. Las señales incluyen vocabulario en español, inglés, portugués y francés. Idioma, duración, nivel y categoría solo se enriquecen si hay evidencia en los metadatos o el contenido de la ficha. Las descripciones DOM repetidas dentro del lote se descartan. OpenGraph solo enriquece una ficha aprobada; por sí solo no basta. Los selectores y patrones del manifiesto se validan y acotan al cargarlo.

`probe` evalúa drivers declarativos y detecta `sitemap_jsonld`, `sitemap_html`, `jsonld_itemlist`, `html_catalog` y `rss_catalog`. Su descubrimiento incluye rutas con identificadores de query-string, slugs de una sola sección cuando aparecen en tarjetas repetidas y navegación acotada a dos saltos entre catálogo, categoría y ficha. Los clusters repetidos del contenido principal se priorizan sobre enlaces de navegación; las tarjetas verificadas aportan pistas explícitas a la ficha y el rescate de una respuesta de login requiere título específico y resumen curricular único de al menos 80 caracteres. Las rutas Open edX terminadas en `/courses/<id>/about` se conservan como fichas y no se confunden con páginas institucionales `/about` o `/es/about-us`. Si una candidata no produce un curso válido, `probe` sigue con la siguiente dentro del máximo de solicitudes y el deadline. El `suggested_provider` se valida antes de emitirse y su estrategia `html_catalog` incluye semillas de las muestras confirmadas para preservar el ciclo `probe` → `run`. En índices de sitemap prioriza sub-sitemaps curriculares y deja fuera los de noticias/blog. El resultado diferencia `cdn_detected` (informativo) de `waf.waf_detected` (bloqueo o desafío), e informa `diagnostic_reason`, `final_url`, `existing_provider_match`, `external_catalog_hosts`, score y muestras. `score` mide calidad media de cursos válidos; `extraction_hit_rate` informa la proporción de muestras válidas sobre las intentadas. La compatibilidad exige dos muestras válidas, o una cuando solo hay un candidato. Un `200` detrás de CDN no se etiqueta por sí solo como WAF.

Desde v1.2.1, los catálogos Moodle/Totara con menos de tres enlaces iniciales y señales JavaScript reciben una espera de hidratación de hasta 3,5 segundos; las páginas estáticas con enlaces no esperan. Playwright separa el presupuesto de páginas de hasta 80 subrecursos por página y recoge URLs de fichas desde respuestas JSON XHR same-origin. Cuando `course/view.php?id=...` termina en autenticación, `probe` y `html_catalog` prueban la ficha pública `course/info.php?id=...`; resúmenes curriculares públicos de `enrol/index.php?id=...` no se descartan por formularios de acceso auxiliares.

Desde v1.2.3, las categorías mantienen sus 17 términos preferidos en español y admiten descriptores de entrada en `es`, `en`, `pt` y `fr` conforme a ISO 25964. Los códigos de `in_language` siguen BCP 47 (ISO 639-1 cuando está disponible; ISO 639-3 en los demás casos), y `time_required` se normaliza a ISO 8601. Si la fuente expresa un intervalo, se registra el límite superior porque el campo admite una única duración.

Desde v1.2.4, `max_pages` de `html_catalog` limita las páginas de navegación, no las fichas individuales. Los perfiles sugeridos por `probe` admiten cientos de cursos y mantienen un tope global de URLs; en transporte browser, las fichas de hosts confirmados con `course_info_fallback_hosts` se solicitan primero por HTTPX estático.

Desde v1.2.5, los enlaces de paginación reconocibles se conservan aunque estén dentro de elementos de navegación. Si una página secundaria devuelve solo controles de paginación en HTTP estático, `html_catalog` la vuelve a solicitar con Playwright en transporte browser para obtener las fichas hidratadas; sus páginas hermanas del mismo path se renderizan directamente. El driver procesa las fichas pendientes antes de abrir otra página de listado y aplica el límite en lotes, sin recorrer páginas innecesarias. Estas reglas son genéricas y no dependen del host. El conector NetAcad autoriza los subrecursos públicos de API y estado de autenticación que necesita su catálogo actual, manteniendo separada la navegación principal.

Desde v1.2.6, los nombres y códigos de idioma ISO 639-1/639-3 se normalizan a BCP 47. Los valores explícitos `Other`/`Unknown` y equivalentes se convierten en `und`. Un `<html lang>` o `default_language` no se hereda sin comprobar el texto de la ficha: si el contenido es incompatible, se usa una señal léxica/de escritura clara o `und`.

Desde v1.2.7, `BatchQualityGate` acepta subetiquetas primarias ISO 639-3 de tres letras, como `tet`. En `html_catalog`, `--limit N` cuenta cursos que pasan la validación final de calidad; los candidatos descartados no consumen el cupo mientras queden fichas o páginas de navegación pendientes.

Desde v1.2.8, el extractor HTML genérico descarta créditos/leyendas de imagen como descripción, evita conservar resúmenes de tarjeta truncados cuando hay texto limpio en la ficha y filtra keywords de CMS, título del portal, breadcrumbs, interfaz y prosa larga/de objetivos. Divide temas separados por coma o punto y coma respetando paréntesis. El límite del campo `description` sigue siendo 350 caracteres.

Si `--limit` positivo detiene el recorrido antes de reunir el número solicitado, el CLI publica el lote no vacío y el footer JSONL marca `enumeration_complete: false` y `full_catalog: false`. Si el catálogo se agota antes del límite, la enumeración queda completa y `full_catalog` sigue siendo false por el límite solicitado. Sin límite, un fallo o truncamiento real impide publicar; un lote vacío nunca sustituye un destino previo. Un resultado limpio sin cursos conserva el código de salida `2`.

Si la respuesta HTTP 2xx no contiene suficientes candidatos, o HTTP devuelve 403/503 sin una señal de desafío, `--try-browser` puede renderizar la semilla y seguir las fichas dentro de los límites de tiempo, bytes y páginas. Los hosts de scripts/XHR se fijan a IPs globales verificadas; navegación a hosts no permitidos y subrecursos sin pin se bloquean, e imágenes, vídeo y fuentes se abortan. Un bloqueo o desafío CAPTCHA/Turnstile no activa reintento de navegador: el diagnóstico termina sin intentar eludir la protección del sitio.

El crawler y `probe` comprueban HTTPS, hosts permitidos y direcciones IP públicas en cada solicitud y redirección. HTTPX conecta a una IP pública fijada tras validarla, pero conserva el hostname de la URL para SNI y la comprobación del certificado TLS. Playwright fija la resolución DNS de Chromium y bloquea solicitudes a hosts sin pin público validado. Esto reduce el riesgo de DNS rebinding/SSRF; no convierte el sondeo en una prueba de fiabilidad o legitimidad de la fuente.

Para recorrer todas las fuentes en el orden declarado, usa `--provider all`. Si el entorno de ejecución es sensible a bloqueos, `--skip-waf-sensitive` omite los proveedores marcados para WAF, actualmente OpenLearn. Un fallo técnico agotadas las estrategias termina con código `1`; si todas terminan limpiamente sin cursos, el código sigue siendo `2`.

### Prueba rápida por proveedor

```bash
uv run cdexer run -p ms_learn --limit 5 --output -
uv run cdexer run -p openlearn --limit 5 --output -
uv run cdexer run -p aprende --limit 5 --output -
uv run cdexer run -p netacad --limit 5 --output -
uv run cdexer run --provider all --skip-waf-sensitive --limit 20 --output -
```

Las órdenes imprimen un array JSON-LD por `stdout`; los mensajes y `run_summary` permanecen en `stderr`. Cisco Networking Academy usa Playwright por defecto; no requiere `--render`.

### Formatos de salida

- **JSONL**: emite un registro JSON por línea y cierra el lote con `_cursodex_batch_eof`, que verifica el conteo, SHA-256 y enumeración. Admite `.jsonl`, `.jsonl.gz` y `stdout`.
- **JSON-LD**: emite una proyección interoperable con Schema.org y Dublin Core. Cada valor de propiedad usa `property_id: "auto"`; el objeto incluye `o:is_public: false`, `schema:identifier` con `urn:cursodex:sha256:<content_hash>` privado y el espejo semántico `schema:*` ↔ `dcterms:*`. Si la categoría es `Pendiente_Categoria`, omite `schema:about` y `dcterms:subject` públicos.
- **CSV**: 27 columnas canónicas, UTF-8 sin BOM, coma entre columnas y `;` para listas multivalor. Los puntos y comas internos de cada elemento se reemplazan por comas antes de unir la lista.

Estos metadatos facilitan consumidores compatibles con Schema.org u Omeka S, pero sirven igualmente para cualquier pipeline de datos, scripts propios o análisis local.

```bash
uv run cdexer run -p aprende --limit 100 --output aprende.csv --format csv
uv run cdexer run -p openlearn --limit 20 --output openlearn.jsonld
uv run cdexer run -p openlearn --limit 0 --output openlearn.jsonl.gz
```

### JSONL, catálogo completo y reanudación

JSONL emite un registro JSON por línea y cierra el lote con `_cursodex_batch_eof`, que contiene el número de registros, el hash SHA-256 de las líneas de datos y el estado de enumeración. También se admite `.jsonld.gz` para JSON-LD. En Windows y Linux, las líneas de JSONL son LF.

```bash
# Catálogo completo comprimido
uv run cdexer run -p openlearn --limit 0 --output openlearn.jsonl.gz

# Filtro incremental por <lastmod> y caché de detalles de Aprende
uv run cdexer run -p openlearn --limit 0 --format jsonl --output openlearn.jsonl.gz --since 2025-01-01
uv run cdexer run -p aprende --limit 0 --cache-dir .cache/aprende --output aprende.jsonl

# Continuar una extracción interrumpida en el mismo destino
uv run cdexer run -p openlearn --limit 0 --output openlearn.jsonl.gz --resume
```

`--resume` lee y repara la última línea incompleta del staging plano `<output>.resume.jsonl`, omite las URLs ya registradas y publica el destino únicamente después de verificar el lote final. `--since` incluye conservadoramente las entradas que no tengan `<lastmod>` válido. `--cache-dir` almacena detalles de Aprende.org según su ID y la huella de los datos de catálogo.

### Tuberías Unix y separación de canales

`--output -` selecciona JSON-LD si no se especifica otro formato. `stdout` se reserva para los datos; `stderr` lleva logs y el resumen estructurado.

El comando raíz `uv run cdexer --version` o `uv run cdexer -V` imprime exactamente `cdexer 1.2.10` y termina con código `0`, sin logs ni `run_summary`. `uv run cdexer --help` también termina con código `0`.

Los conectores descartan títulos exactos de registros de prueba o contenedores de staging antes de consumir `--limit`; no filtran cursos reales que mencionan pruebas de software o activos digitales. Aprende.org retira únicamente las frases de bienvenida al comienzo y las muletillas promocionales al final de las descripciones. El texto intermedio permanece intacto y, si el recorte deja una descripción vacía, el curso se conserva con `description=None`.

**Bash: guardar datos y logs por separado**

```bash
uv run cdexer run -p ms_learn --limit 5 --output - \
  > cursos.jsonld 2> ejecucion.log
```

**Bash: pasar únicamente JSON al siguiente proceso**

```bash
uv run cdexer run -p openlearn --limit 5 --output - 2> ejecucion.log \
  | jq '.[]."schema:name"[0]["@value"]'
```

**PowerShell: guardar datos y logs por separado**

```powershell
uv run cdexer run -p ms_learn --limit 5 --output cursos.jsonld `
  2> ejecucion.log
```

**PowerShell: validar JSON del canal de datos**

```powershell
uv run cdexer run -p openlearn --limit 5 --output - 2> ejecucion.log |
  ConvertFrom-Json
```

El array JSON-LD puede ser `[]` si no se obtuvo ningún curso. En ese caso revisa el código de salida y `run_summary` en el log; el contenido de `stderr` no forma parte del JSON.

### Opciones avanzadas

**Microsoft Learn: añadir módulos**, además de `learningPaths` (que son el comportamiento predeterminado):

```bash
uv run cdexer run -p ms_learn --enable-modules --limit 10 --output -
```

`StrategyRunner` prueba estrategias declaradas en orden; tras un WAF por HTTP solo permite una alternativa configurada con `fallback_on_waf` o `transport: browser`. Si el navegador también recibe un desafío, se detiene para no insistir con el host. `ResponseGuard` distingue fallos de formato upstream y estados HTTP. `BatchQualityGate` requiere título, URL HTTPS de un host permitido, proveedor, acceso gratuito e idioma válido; descripción, categoría, nivel y duración pueden faltar sin invalidar la ficha.

Los drivers reutilizables `sitemap_jsonld`, `sitemap_html`, `sitemap_json_detail`, `jsonld_itemlist`, `html_catalog` y `rss_catalog` cubren sitemaps, páginas `ItemList`, catálogos HTML paginados y feeds. `sitemap_json_detail` consulta JSON mediante un endpoint HTTPS declarado; su host debe estar en `allowed_hosts`, y los campos se asignan con `field_map` después de aplicar `record_path`. `CoursehoodGate` y la calidad estándar validan estos registros antes de exportarlos; `sitemap_jsonld` extrae `schema:Course` desde JSON-LD, incluidos bloques `@graph`. Para Aprende, el detalle del curso se consulta solo si falta descripción o la categoría del listado queda pendiente; si el detalle no responde, se conserva el registro del catálogo.

OpenLearn usa HTTPX primero. Si una respuesta 403 con `cf-mitigated: challenge` afecta a `robots.txt`, el sitemap o el catálogo, puede activarse la ruta Chromium declarada en el manifiesto. El navegador consulta el sitemap anunciado en `robots.txt` y mantiene un contexto/página durante la extracción; si aparece otro desafío o CAPTCHA, el circuito se detiene.

**Procesar una ficha individual** pasando la URL concreta del curso. El dominio permite seleccionar el adaptador:

```bash
uv run cdexer run --url "https://www.open.edu/openlearn/<area>/<curso>" --output -
```

Reemplaza `<area>/<curso>` con la ruta real de la ficha. Para los proveedores con extracción por ficha, el modo individual evita recorrer el catálogo.

**BFS genérico, activado deliberadamente**, para una URL que no tenga proveedor específico:

```bash
uv run cdexer run --url "https://example.org/catalog" \
  --enable-bfs --max-pages 20 --limit 10 --output resultados.csv
```

El rastreo BFS permanece desactivado por defecto. Limita páginas y resultados para mantener el rastreo acotado y respetuoso.

## 3. Normalización y triaje automático

Cada proveedor entrega datos de origen al modelo Pydantic estático `Course`. El modelo central aplica la normalización común; los adaptadores no duplican estas reglas.

```mermaid
flowchart LR
    A["Datos del proveedor"] --> B["Course · Pydantic v2"]
    B --> C["URL canónica<br/>HTTPS · sin tracking"]
    B --> D["Texto limpio<br/>HTML retirado · descripción ≤ 350"]
    B --> E["Duración<br/>ISO 8601"]
    B --> F["Categoría · nivel · idioma<br/>vocab_map.yml"]
    B --> G["Filtro de gratuidad<br/>AccessType"]
    C --> H["content_hash<br/>SHA-256"]
    D --> H
    E --> H
    F --> H
    G --> H
    H --> I["Registro normalizado<br/>+ needs_review"]
```

- **URLs**: fuerza HTTPS, normaliza el host, elimina fragmentos y parámetros de tracking, conservando parámetros funcionales. Se rechazan URLs sin una ruta de recurso.
- **Textos**: decodifica entidades HTML, elimina etiquetas y colapsa espacios. La descripción se trunca limpiamente a un máximo de 350 caracteres.
- **Duraciones**: se normalizan a ISO 8601, por ejemplo `3 horas` → `PT3H`, `90 min` → `PT1H30M` y `2 semanas` → `P2W`.
- **Acceso**: `Gratis con certificado`, `Gratis con certificado de pago` o `Gratis sin certificado`. Un curso de pago obligatorio o de prueba temporal se rechaza; no se considera gratuito por el mero hecho de ofrecer una prueba.
- **Identidad**: `content_hash` es SHA-256 determinista de campos descriptivos y pedagógicos. No incluye timestamps ni notas de revisión.

### Qué significa `needs_review`

El modelo activa `needs_review = true` y añade motivos a `review_notes` si falta descripción o tiene menos de 30 caracteres, falta idioma, la categoría queda como `Pendiente_Categoria` o la duración suministrada no se puede interpretar. La ausencia de nivel educativo por sí sola no activa revisión.

Cuando la categoría queda pendiente:

1. El valor se conserva en `_cursodex_meta.category` para consumidores posteriores y revisión.
2. No se emiten `schema:about` ni `dcterms:subject` públicos, evitando crear facetas RDF engañosas.
3. El registro queda marcado para revisión; no se inventa una categoría.

## 4. Vocabulario controlado oficial

Fuente normativa: [mappings/vocab_map.yml](../mappings/vocab_map.yml). Hay 17 etiquetas canónicas. Para señales no canónicas se prioriza el título frente a keywords y etiquetas estructuradas; estas últimas solo son fallback. Dentro de cada señal, prevalece la coincidencia léxica más larga y el orden del vocabulario desempata. Las siglas punteadas se compactan (`C.V.` → `cv`); señales tecnológicas en título o keywords impiden que términos industriales genéricos desplacen el curso a `#08`. Las secciones paraguas ambiguas no clasifican por sí solas:

Consulta el [manual maestro de taxonomía](TAXONOMY.md) para el alcance y las exclusiones de cada categoría, los literales configurados y las recomendaciones para rutas de aprendizaje.

| Código CINE-F / referencia | Etiqueta canónica |
|---|---|
| `0613` · DigComp 2.2 | Ciencia de Datos e Inteligencia Artificial |
| `0612` · DigComp 2.2 | Redes, Cloud y Ciberseguridad |
| `0613` · DigComp 2.2 | Programación y Desarrollo de Software |
| `0414` · DigComp 2.2 · EntreComp | Marketing Digital y Comercio Electrónico |
| `0011` · DigComp 2.2 · DigCompEdu | Competencias Digitales y Ofimática |
| `061` · DigComp 2.2 | Tecnologías de la Información y la Comunicación (General) |
| `04` · EntreComp | Administración de Empresas y Derecho |
| `07` | Ingeniería, Industria y Construcción |
| `05` | Ciencias Naturales, Matemáticas y Estadística |
| `08` + `052` · GreenComp | Sostenibilidad, Medio Ambiente y Agroalimentación |
| `09` | Salud y Bienestar |
| `01` · DigCompEdu | Educación y Pedagogía |
| `021` + `022` + `0232` | Artes, Diseño y Humanidades |
| `03` | Ciencias Sociales, Periodismo e Información |
| `0231` · MCER | Idiomas |
| `0031` · LifeComp | Desarrollo Personal y Habilidades Transversales |
| `101`–`104` | Hostelería, Turismo y Servicios |

**Desambiguación normativa:** #13 corresponde a `021 + 022 + 0232` (artes, humanidades, Filología, Literatura y Lingüística); #15 corresponde a `0231` (aprendizaje y adquisición de idiomas conforme al MCER). Por eso *English literature* se clasifica como Artes, Diseño y Humanidades y *English language learning* como Idiomas.

Los marcos europeos JRC son complementarios a CINE-F: DigComp 2.2 (competencia digital), DigCompEdu (competencia digital docente), EntreComp (emprendimiento), LifeComp (competencias personales y sociales) y GreenComp (sostenibilidad).

**Niveles educativos canónicos**: `Principiante`, `Intermedio`, `Avanzado`.

**Idiomas ISO 639-1 configurados**: `es` (español), `en` (inglés), `pt` (portugués), `fr` (francés), `de` (alemán), `it` (italiano). El adaptador puede producir `None` si el dato de origen no permite normalizar el idioma; el modelo lo señalará para revisión.

## 5. Códigos de salida

| Código | Significado | Acción sugerida |
|---:|---|---|
| `0` | Éxito: uno o más cursos válidos | Revisar resultado y `needs_review`; continuar el flujo de curaduría |
| `1` | Error técnico, de red, parsing o argumentos | Consultar `stderr` y `run_summary`; corregir configuración o reintentar más tarde |
| `2` | Ejecución técnica completada, pero sin cursos | Revisar posible cambio del proveedor, filtros o URL; no tratarlo como fallo de red |

## 6. Solución de problemas

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| Playwright indica que falta Chromium | El navegador de automatización no está instalado en ese entorno | Ejecuta `uv run playwright install chromium` y vuelve a intentar |
| Código `2` y salida `[]` | El catálogo no devolvió cursos válidos o cambió su estructura | Lee `run_summary`, comprueba proveedor/URL y confirma manualmente si la página cambió |
| HTTP `401` o `403` | API requiere autorización, bloqueo del proveedor o WAF | Comprueba disponibilidad y condiciones de uso; respeta el bloqueo y no intentes evadir controles |
| OpenLearn devuelve `403` por HTTPX | Cloudflare está desafiando la huella HTTP local | Se intenta la estrategia Chromium declarada; si Chromium también recibe un desafío/CAPTCHA, se detiene sin eludirlo |
| OpenLearn devuelve `503` | Sitemap/servidor temporalmente no disponible | Se prueban las rutas alternativas declaradas; si siguen indisponibles, revisa el error y vuelve a intentar más tarde |
| Timeout o error de red | Conectividad inestable, proveedor lento o timeout demasiado corto | Reintenta más tarde; si procede, aumenta `HTTP_TIMEOUT` de forma moderada |
| JSON o CSV aparece mezclado con logs | Se capturó `stderr` junto con `stdout` | Separa canales (`> datos 2> logs`); no uses `2>&1` al guardar datos estructurados |
| Tildes o caracteres dañados al abrir CSV en Windows | La aplicación de hojas de cálculo detectó otra codificación | Importa el archivo explícitamente como UTF-8; el CSV se genera sin BOM |
| `needs_review = true` | Faltan campos de calidad o la categoría quedó pendiente | Lee cada elemento de `review_notes` y completa o valida la metadata durante la curaduría |

## 7. Referencias

- [Repositorio en GitHub](https://github.com/eddiebardad/cdexer)
- [Releases](https://github.com/eddiebardad/cdexer/releases)
- [README del proyecto](../README.md)
- [Arquitectura y contratos semánticos](../ARCHITECTURE.md)
- [Plan técnico](../PLAN.md)
- [Guardrails del repositorio](../AGENTS.md)
- [Manual visual HTML](index.html)

## 8. Caso de uso en producción (`cursodex.com`) — externo a este repositorio

Estos componentes de producción no forman parte de este repositorio ni son necesarios para ejecutar el CLI. En una instalación externa, un orquestador como n8n puede validar `_cursodex_batch_eof` y comparar `canonical_url` con `urn:cursodex:sha256:<content_hash>` antes de consumir JSONL.

Para Omeka S, el JSON-LD incluye `property_id: "auto"`, `o:is_public: false`, el espejo `schema:*` ↔ `dcterms:*` y omite `Pendiente_Categoria` de las propiedades públicas. Las actualizaciones deben preservar campos curatoriales mediante Read-Merge-PUT; CSV Import / Bulk Import son opciones externas de carga. [DexIngest](https://github.com/eddiebardad/dexingest) es un módulo administrativo de Omeka S para ingesta de lotes y gestión de proveedores; [DexGrid](https://github.com/eddiebardad/dexgrid) es un módulo administrativo para curación tabular masiva, simulación *dry-run* y reversión. Ambos son opcionales y externos al CLI. Consulta la [arquitectura global](../ARCHITECTURE.md) y el [plan maestro por fases](../PLAN.md).
