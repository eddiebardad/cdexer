# Guía de usuario y operación

Guía práctica para ejecutar Cursodex Extractor v0.9.5, revisar sus resultados y prepararlos para la curaduría en Omeka S. El extractor solo indexa metadatos y enlaza al proveedor: no descarga ni aloja el contenido del curso.

## 1. Instalación desde cero

### Requisitos

- Python 3.11 o superior.
- [`uv`](https://docs.astral.sh/uv/) instalado y disponible en `PATH`.
- Chromium de Playwright para Cisco Networking Academy (NetAcad) y como respaldo local de OpenLearn ante 403; OpenLearn puede seguir funcionando por HTTPX cuando no está bloqueado.
- Acceso de red a los catálogos públicos. El cliente aplica un User-Agent identificable y pausas de cortesía.

### Windows PowerShell

```powershell
git clone https://github.com/eddiebardad/cursos.git
Set-Location cursos
uv sync --frozen --link-mode=copy
uv run playwright install chromium
uv run cursodex --help
uv run cursodex run --help
uv run cursodex --version
uv run pytest -v
```

### Linux o macOS (Bash)

```bash
git clone https://github.com/eddiebardad/cursos.git
cd cursos
uv sync --frozen --link-mode=copy
uv run playwright install chromium
uv run cursodex --help
uv run cursodex run --help
uv run cursodex -V
uv run pytest -v
```

No es necesario instalar dependencias con `pip`: `uv sync --frozen` usa el lockfile del proyecto. La instalación de Chromium se ejecuta una vez por entorno.

### Configuración por entorno

Las variables opcionales se leen en [config.py](../config.py) al iniciar el proceso. Los valores predeterminados son:

| Variable | Predeterminado | Uso |
|---|---:|---|
| `USER_AGENT` | `CursodexBot/1.0 (+https://cursodex.com; academic research index)` | Identifica el tráfico del extractor. Mantén una identidad clara y de investigación. |
| `HTTP_TIMEOUT` | `30.0` segundos | Timeout de las solicitudes HTTP. |
| `COURTESY_DELAY` | `1.0` segundo | Pausa mínima entre solicitudes del cliente HTTP. |
| `MAX_RESULTS` | `0` | Variable declarada en la configuración, pero no conectada al CLI; usa `--limit` para limitar una ejecución. |
| `LOG_LEVEL` | `INFO` | Nivel de logging enviado a `stderr`. |

Ejemplo temporal en PowerShell:

```powershell
$env:COURTESY_DELAY = "1.0"
$env:HTTP_TIMEOUT = "30"
uv run cursodex run -p openlearn --limit 5 --output -
```

Ejemplo temporal en Bash:

```bash
COURTESY_DELAY=1.0 HTTP_TIMEOUT=30 \
  uv run cursodex run -p openlearn --limit 5 --output -
```

## 2. Recetario práctico

Los proveedores activos y sus estrategias se mantienen en [`mappings/providers.yml`](../mappings/providers.yml). Consulta el inventario desde el CLI:

```bash
uv run cursodex providers
uv run cursodex providers --format json
```

El manifiesto también define `default_access_type` y `access_type_mode`. En modo `fixed`, cada curso gratuito hereda el tipo por defecto del proveedor; los cursos de pago siguen descartándose antes de aplicar el límite. En modo `detect`, el conector conserva la credencial que encuentre en metadatos o HTML y aplica el valor por defecto únicamente cuando no hay señal explícita. Los cuatro proveedores actuales usan `Gratis con certificado` en modo `fixed`. El quality gate acepta los tres tipos de acceso siempre que `is_accessible_for_free` sea `true`.

Para recorrer todas las fuentes en el orden declarado, usa `--provider all`. Si el worker de origen es sensible a bloqueos, `--skip-waf-sensitive` omite los proveedores marcados para WAF, actualmente OpenLearn. Un fallo técnico agotadas las estrategias termina con código `1`; si todas terminan limpiamente sin cursos, el código sigue siendo `2`.

### Prueba rápida por proveedor

```bash
uv run cursodex run -p ms_learn --limit 5 --output -
uv run cursodex run -p openlearn --limit 5 --output -
uv run cursodex run -p aprende --limit 5 --output -
uv run cursodex run -p netacad --limit 5 --output -
uv run cursodex run --provider all --skip-waf-sensitive --limit 20 --output -
```

Las órdenes imprimen un array JSON-LD por `stdout`; los mensajes y `run_summary` permanecen en `stderr`. Cisco Networking Academy usa Playwright por defecto; no requiere `--render`.

### CSV para Omeka S: CSV Import / Bulk Import

```bash
uv run cursodex run -p aprende --limit 100 --output aprende.csv --format csv
```

Al configurar la importación en Omeka S:

1. Selecciona el CSV como fuente y asigna las columnas `dcterms:*` y `schema:*` a las propiedades correspondientes.
2. Usa codificación **UTF-8** (el archivo se emite sin BOM).
3. Configura `;` como separador de valores multivalor, por ejemplo para autores, keywords y notas de revisión.
4. Revisa antes de publicar: los registros son generados como metadatos de curaduría, no una aprobación editorial automática.

El exportador sustituye los puntos y comas que ya existan dentro de un elemento por comas antes de unir la lista, para conservar el separador `;` como delimitador.

### JSON-LD a archivo

```bash
uv run cursodex run -p openlearn --limit 20 --output openlearn.jsonld
```

Para consumirlo como entrada de Omeka S mediante el flujo de n8n, valida primero el JSON y realiza el patrón **Read-Merge-PUT** en el orquestador. El CLI no llama a la API de Omeka S.

### JSONL, catálogo completo y reanudación

JSONL emite un recurso Omeka por línea y cierra el lote con `_cursodex_batch_eof`, que contiene el número de registros, el hash SHA-256 de las líneas de datos y el estado de enumeración. Se admiten `.jsonl`, `.jsonl.gz` y salida estándar; `.jsonld.gz` también se comprime. En Windows y Linux, las líneas de JSONL son LF.

```bash
# Catálogo completo comprimido
uv run cursodex run -p openlearn --limit 0 --output openlearn.jsonl.gz

# Filtro incremental por <lastmod> y caché de detalles de Aprende
uv run cursodex run -p openlearn --limit 0 --format jsonl --output openlearn.jsonl.gz --since 2025-01-01
uv run cursodex run -p aprende --limit 0 --cache-dir .cache/aprende --output aprende.jsonl

# Continuar una extracción interrumpida en el mismo destino
uv run cursodex run -p openlearn --limit 0 --output openlearn.jsonl.gz --resume
```

`--resume` lee y repara la última línea incompleta del staging plano `<output>.resume.jsonl`, omite las URLs ya registradas y publica el destino únicamente después de verificar el lote final. `--since` incluye conservadoramente las entradas que no tengan `<lastmod>` válido. `--cache-dir` almacena detalles de Aprende.org según su ID y la huella de los datos de catálogo.

## Integración con Pipeline Automatizado (Omeka S)

El extractor conserva su uso autónomo por CLI y no escribe directamente en Omeka S. Para la ingesta automatizada, el orquestador debe validar el footer `_cursodex_batch_eof` antes de consumir JSONL; el hash SHA-256, el conteo y `enumeration_complete` permiten descartar lotes truncados o incompletos. La identidad incremental se basa en `canonical_url` y `urn:cursodex:sha256:<content_hash>`.

Cada valor de propiedad JSON-LD usa `property_id: "auto"`. El recurso ofrece propiedades `schema:*` y su espejo `dcterms:*`; si la categoría es `Pendiente_Categoria`, omite `schema:about` y `dcterms:subject` para evitar facetas engañosas. Para actualizar, el orquestador debe usar **Read-Merge-PUT**: leer el recurso completo, mezclar los campos extraídos sin reemplazar los campos editados manualmente y enviar el recurso completo con `PUT`. Así se mantiene la idempotencia sin perder curaduría; no se debe usar `PATCH` parcial. Las altas quedan privadas para revisión posterior, que una tabla como **DexGrid** puede organizar antes de publicar.

Una fuente declarada solo en `mappings/providers.yml` puede ejecutarse sin un módulo Python propio si sus estrategias usan drivers genéricos registrados, por ejemplo `sitemap_jsonld`. Para APIs específicas, extracción de SPA, paginación o normalización propia se necesita un conector dedicado.

### Tuberías Unix y separación de canales

`--output -` selecciona JSON-LD si no se especifica otro formato. `stdout` se reserva para los datos; `stderr` lleva logs y el resumen estructurado.

El comando raíz `uv run cursodex --version` o `uv run cursodex -V` imprime exactamente `cursodex-extractor 0.9.5` y termina con código `0`, sin logs ni `run_summary`. `uv run cursodex --help` también termina con código `0`.

Los conectores descartan títulos exactos de registros de prueba o contenedores de staging antes de consumir `--limit`; no filtran cursos reales que mencionan pruebas de software o activos digitales. Aprende.org retira únicamente las frases de bienvenida al comienzo y las muletillas promocionales al final de las descripciones. El texto intermedio permanece intacto y, si el recorte deja una descripción vacía, el curso se conserva con `description=None`.

**Bash: guardar datos y logs por separado**

```bash
uv run cursodex run -p ms_learn --limit 5 --output - \
  > cursos.jsonld 2> ejecucion.log
```

**Bash: pasar únicamente JSON al siguiente proceso**

```bash
uv run cursodex run -p openlearn --limit 5 --output - 2> ejecucion.log \
  | jq '.[]."schema:name"[0]["@value"]'
```

**PowerShell: guardar datos y logs por separado**

```powershell
uv run cursodex run -p ms_learn --limit 5 --output cursos.jsonld `
  2> ejecucion.log
```

**PowerShell: validar JSON del canal de datos**

```powershell
uv run cursodex run -p openlearn --limit 5 --output - 2> ejecucion.log |
  ConvertFrom-Json
```

El array JSON-LD puede ser `[]` si no se obtuvo ningún curso. En ese caso revisa el código de salida y `run_summary` en el log; el contenido de `stderr` no forma parte del JSON.

### Opciones avanzadas

**Microsoft Learn: añadir módulos**, además de `learningPaths` (que son el comportamiento predeterminado):

```bash
uv run cursodex run -p ms_learn --enable-modules --limit 10 --output -
```

`StrategyRunner` prueba estrategias declaradas en orden; tras un WAF por HTTP solo permite una alternativa configurada con `fallback_on_waf` o `transport: browser`. Si el navegador también recibe un desafío, se detiene para no insistir con el host. `ResponseGuard` distingue fallos de formato upstream y estados HTTP. `BatchQualityGate` requiere título, URL HTTPS de un host permitido, proveedor, acceso gratuito e idioma válido; descripción, categoría, nivel y duración pueden faltar sin invalidar la ficha.

El driver reutilizable `sitemap_jsonld` admite sitemaps XML, XML.GZ e índices, y extrae `schema:Course` desde JSON-LD, incluidos bloques `@graph`. Para Aprende, el detalle del curso se consulta solo si falta descripción o la categoría del listado queda pendiente; si el detalle no responde, se conserva el registro del catálogo.

OpenLearn usa HTTPX primero. En este PC, una respuesta 403 con `cf-mitigated: challenge` en `robots.txt`, el sitemap y el catálogo cambia a la ruta Chromium declarada en el manifiesto. El navegador consulta el sitemap anunciado en `robots.txt` y mantiene un contexto/página durante la extracción; si aparece otro desafío o CAPTCHA, el circuito se detiene.

**Procesar una ficha individual** pasando la URL concreta del curso. El dominio permite seleccionar el adaptador:

```bash
uv run cursodex run --url "https://www.open.edu/openlearn/<area>/<curso>" --output -
```

Reemplaza `<area>/<curso>` con la ruta real de la ficha. Para los proveedores con extracción por ficha, el modo individual evita recorrer el catálogo.

**BFS genérico, activado deliberadamente**, para una URL que no tenga proveedor específico:

```bash
uv run cursodex run --url "https://example.org/catalog" \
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

1. El valor se conserva en `_cursodex_meta.category` para n8n y la curaduría.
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

- [README del proyecto](../README.md)
- [Arquitectura y contratos semánticos](../ARCHITECTURE.md)
- [Plan técnico](../PLAN.md)
- [Guardrails del repositorio](../AGENTS.md)
- [Manual visual HTML](index.html)
