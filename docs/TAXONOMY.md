# Taxonomía normativa y guía semántica de Cursodex

**Versión de referencia:** cdexer `v1.2.11`

**Fuentes de verdad del comportamiento:** [`mappings/vocab_map.yml`](../mappings/vocab_map.yml) y [`schemas/models.py`](../schemas/models.py).
**Propósito:** catalogación consistente, auditoría de resultados y referencia taxonómica para perfiles y propuestas de ruta del ecosistema `dexpaths`/DexGrid. Este manual no implica que el CLI genere rutas ni que una propuesta se publique automáticamente.

Este manual distingue el vocabulario que el software aplica hoy de la interpretación disciplinar que guía a curadores y a sistemas de recomendación. Los disparadores enumerados por categoría son los literales de `synonyms` y `lead_in_terms` en el YAML vigente; no se deben tratar como un clasificador semántico entrenado ni como una garantía de que cualquier frase coincidente pertenezca a la disciplina. Las secuencias, prerrequisitos y propuestas del motor semántico requieren revisión humana y evidencia curatorial; no alteran RDF ni visibilidad en Omeka por inferencia.

Los encabezados de rutas que conservan la etiqueta «Hito 4» son ejemplos pedagógicos de la planificación original del TFM. Hoy orientan la revisión de propuestas; no describen una función del CLI ni autorizan publicación automática.

La extracción usa un único manifiesto activo de estrategias y hosts por ejecución, resuelto por `--providers-file` > `CDEXER_PROVIDERS_FILE` > `mappings/providers.yml`. No hay overlays ni fusiones; si se elige un archivo externo, la semilla queda completamente ignorada y ese archivo determina los proveedores disponibles. `StrategyRunner` ejecuta drivers en orden, mientras `BatchQualityGate` valida los metadatos nucleares sin convertir la ausencia de descripción, categoría, nivel o duración en motivo de descarte. Para pistas no canónicas, la resolución evalúa el título antes de keywords y usa una categoría estructurada como fallback; las etiquetas paraguas multitemáticas no clasifican por sí solas. La inferencia contextual evita que menciones genéricas como «condición física», «salud» o «medio ambiente» determinen una categoría. Si la evidencia explícita sigue siendo ambigua, conserva `Pendiente_Categoria`.

## 1. Arquitectura Semántica de Catalogación en Cursodex

### 1.1 Capas de anotación

| Capa | Propiedad Schema.org / espejo | Vocabulario o forma | Función catalográfica |
|---|---|---|---|
| Área temática macro | `schema:about` / `dcterms:subject` | Vocabulario cerrado de 17 categorías (`CustomVocab:1`, convención prevista para Omeka S) | Asigna un dominio principal para facetas, búsqueda y filtro duro de rutas. Si no hay clasificación fiable, el valor se retiene como metadato privado y no se publica como asunto. |
| Tema granular | `schema:keywords` | Lista abierta de etiquetas de origen | Retiene herramientas, lenguajes, técnicas, productos y conceptos concretos. Complementa el área macro; no la sustituye ni debe promoverse automáticamente a categoría. |
| Progresión | `schema:educationalLevel` | `Principiante`, `Intermedio`, `Avanzado` (`CustomVocab:2`, convención prevista) | Permite ordenar cursos por dificultad estimada/declarada. La ausencia de nivel es válida y por sí sola no activa `needs_review`. |
| Acceso y credencial | `schema:educationalCredentialAwarded` | Etiqueta derivada de `AccessType` (`CustomVocab:3`, convención prevista) | Comunica si el curso gratuito incluye credencial, permite auditoría con credencial de pago o no ofrece credencial. |
| Requisitos | `schema:coursePrerequisites` | Lista de textos declarados | Conserva requisitos explícitos o normalizados por el proveedor. En el grafo de una ruta puede inspirar dependencias, pero no es un identificador de curso ni una relación ya resuelta. |
| Tiempo estimado | `schema:timeRequired` | Duración ISO 8601, por ejemplo `PT2H30M`, `P3D` | Permite calcular carga acumulada cuando las duraciones sean interpretables y comparables. |

### 1.2 Límite entre el extractor y la configuración de Omeka S

Los nombres `CustomVocab:1`, `CustomVocab:2` y `CustomVocab:3` se usan aquí como **convención de despliegue** para los vocabularios de área, nivel y acceso. No son IDs de propiedad que el extractor envíe ni identificadores definidos en este repositorio: `JSONLDExporter` emite las etiquetas como valores literales con `property_id: "auto"`. La persona administradora debe confirmar los IDs reales de `Custom Vocab` en cada instancia de Omeka S y mapear allí las etiquetas canónicas.

`Pendiente_Categoria` es un centinela de trabajo del modelo, no una de las 17 categorías. El exportador conserva la categoría en `_cursodex_meta.category`, pero omite `schema:about` y `dcterms:subject` para que una clasificación no curada no contamine el grafo público.

### 1.3 Qué significa cada capa para catalogación

- **Una categoría principal, varias keywords:** `category` resuelve un área controlada; `keywords` puede conservar, por ejemplo, `Python`, `Azure`, `Excel` o nombres de competencias. No se deben sustituir las etiquetas del proveedor por sinónimos inventados.
- **Un idioma de curso no es el área Idiomas:** `schema:inLanguage` describe el idioma del material mediante la subetiqueta primaria BCP 47, preferentemente ISO 639-1 (`es`, `en`) o ISO 639-3 cuando no exista código de dos letras. La categoría `Idiomas` se refiere al aprendizaje/adquisición de lenguas (`0231`), no al idioma en que se enseña un curso.
- **Nivel no equivale a prerrequisito:** `educationalLevel` es una etiqueta ordinal; `coursePrerequisites` expresa conocimientos o cursos previos. No deducir un nivel solo del título.
- **Acceso gratuito no equivale a credencial gratuita:** `isAccessibleForFree` debe ser verdadero para todos los cursos admitidos; `AccessType` distingue la credencial y no permite aceptar un curso cuyo acceso obligatorio sea de pago.
- **Datos ausentes se mantienen ausentes:** no completar duración, requisitos, nivel o idioma por inferencia no verificable. Para credenciales, se aplica únicamente el `default_access_type` explícitamente declarado según `access_type_mode`.

La resolución de `in_language` reconoce alias de idiomas ISO 639-1/639-3 y etiquetas explícitas como `Language`, `Idioma`, `Langue` y `Língua`. Los valores `Other`, `Unknown` y equivalentes se representan como `und` (BCP 47). El atributo de interfaz `<html lang>` y `provider.default_language` son fallbacks: si el texto propio de la ficha es suficientemente extenso y no sustenta ese idioma, el sistema usa una detección léxica/de escritura de alta confianza o `und`, nunca atribuye automáticamente el idioma de la carcasa.

## 2. Fuentes Normativas Internacionales y Europeas

### 2.1 UNESCO CINE-F 2013 / ISCED-F

La **Clasificación Internacional Normalizada de la Educación: Campos de Educación y Formación 2013 (CINE-F / ISCED-F 2013)** es la estructura disciplinar de referencia. Sus campos amplios `00`–`10` clasifican el campo principal de educación/formación; los códigos de tres y cuatro dígitos aportan detalle. La taxonomía Cursodex conserva esa estructura donde es útil y agrupa algunas ramas digitales, ambientales y de servicios para disponer de 17 facetas operativas.

En conjunto, las 17 categorías cubren los once campos amplios `00`–`10`; la correspondencia no es uno-a-uno: algunas categorías desagregan un campo (por ejemplo TIC y lenguas) y otras reúnen campos/subcampos afines (`08` + `052`).

| Campo amplio | Denominación CINE-F 2013 |
|---|---|
| `00` | Programas y cualificaciones genéricos |
| `01` | Educación |
| `02` | Artes y humanidades |
| `03` | Ciencias sociales, periodismo e información |
| `04` | Administración de empresas y derecho |
| `05` | Ciencias naturales, matemáticas y estadística |
| `06` | Tecnologías de la información y la comunicación (TIC) |
| `07` | Ingeniería, industria y construcción |
| `08` | Agricultura, silvicultura, pesca y veterinaria |
| `09` | Salud y bienestar |
| `10` | Servicios |

Subcampos decisivos para interpretar esta taxonomía:

- `0011` corresponde a programas y cualificaciones básicos; Cursodex lo usa como anclaje práctico para alfabetización/competencias digitales básicas, no como afirmación de que toda ofimática sea un programa básico.
- `0031` es desarrollo de habilidades personales. Se relaciona aquí con la categoría de habilidades transversales; no es un código de administración empresarial.
- `021` cubre artes; `022`, humanidades excepto idiomas; `023`, idiomas. Dentro de `023`, **`0231` es adquisición de idiomas** y **`0232` es literatura y lingüística**. En consecuencia, Filología, Literatura y Lingüística se sitúan en `#13`, mientras que aprender una lengua extranjera se sitúa en `#15`.
- `0414` es marketing y publicidad; `04` agrupa administración de empresas y derecho.
- `052` corresponde a medio ambiente. La categoría `#10` combina ese subcampo con el campo amplio `08` (agricultura, silvicultura, pesca y veterinaria).
- `061` es TIC. El vocabulario subdivide esta área en datos/IA (`0613`), redes/cloud/seguridad (`0612`), desarrollo de software (`0613`), competencias digitales/ofimática (`0011`) y TIC general (`061`).
- `101`–`104` corresponden, respectivamente, a servicios personales, higiene y salud laboral, servicios de seguridad y servicios de transporte. La categoría `#17` agrupa estas áreas de servicios.

### 2.2 Marcos europeos y vocabularios complementarios

Los marcos de la Comisión Europea/JRC complementan el anclaje CINE-F con competencias transversales. No reemplazan CINE-F ni constituyen todos un segundo vocabulario jerárquico configurado en el YAML.

| Marco | Uso en Cursodex |
|---|---|
| **DigComp 2.2** | Referencia para competencia digital ciudadana y especializaciones de TIC/ofimática. El proyecto declara específicamente la edición 2.2 en su vocabulario. |
| **DigCompEdu** | Referencia para competencias digitales docentes y el dominio educativo; no debe confundirse con un nivel de dificultad del curso. |
| **EntreComp** | Competencia emprendedora y creación de valor; relevante para emprendimiento, administración y proyectos. |
| **LifeComp** | Competencias personales, sociales y de aprender a aprender; principal marco complementario de `#16`. |
| **GreenComp** | Competencias de sostenibilidad; principal marco complementario de `#10`. |
| **ESCO** | Clasificación multilingüe europea de ocupaciones, competencias y cualificaciones. Puede enriquecer enlaces entre cursos y perfiles/skills, pero no es una fuente de sinónimos implementada por `resolve_category()`. |
| **MCER / CEFR** | Marco del Consejo de Europa para describir aprendizaje y dominio de lenguas. Da contexto pedagógico a `#15` (`0231`); el modelo actual no calcula niveles MCER A1–C2. |

> **Versionado:** la fuente del proyecto especifica DigComp 2.2. La documentación externa de JRC puede presentar ediciones posteriores; no se deben sustituir las etiquetas o reglas locales basándose en una versión posterior sin un cambio de taxonomía explícito.

Referencias oficiales:

- [UNESCO UIS — ISCED](https://uis.unesco.org/en/topic/international-standard-classification-education-isced) y [CINE-F / ISCED-F 2013 (publicación UNESCO UIS)](https://uis.unesco.org/sites/default/files/documents/isced-fields-of-education-and-training-2013-en.pdf).
- [JRC — DigComp 2.2, publicación JRC128415](https://publications.jrc.ec.europa.eu/repository/handle/JRC128415).
- [JRC — DigCompEdu](https://publications.jrc.ec.europa.eu/repository/handle/JRC107466).
- [JRC — EntreComp](https://publications.jrc.ec.europa.eu/repository/handle/JRC101581).
- [JRC — LifeComp](https://publications.jrc.ec.europa.eu/repository/handle/JRC120911).
- [JRC — GreenComp](https://publications.jrc.ec.europa.eu/repository/handle/JRC128040).
- [Comisión Europea — portal ESCO](https://esco.ec.europa.eu/en).
- [Consejo de Europa — Marco común europeo de referencia para las lenguas](https://www.coe.int/en/web/common-european-framework-reference-languages).

### 2.3 Tabla maestra de las 17 categorías

Los códigos y etiquetas se transcriben de `mappings/vocab_map.yml`. Las correspondencias JRC indican la relación principal, no una equivalencia uno-a-uno con CINE-F.

| Índice | Etiqueta canónica exacta | Códigos CINE-F 2013 configurados | Marco europeo principal |
|---:|---|---|---|
| `01` | Ciencia de Datos e Inteligencia Artificial | `0613` | DigComp 2.2 |
| `02` | Redes, Cloud y Ciberseguridad | `0612` | DigComp 2.2 |
| `03` | Programación y Desarrollo de Software | `0613` | DigComp 2.2 |
| `04` | Marketing Digital y Comercio Electrónico | `0414` | DigComp 2.2; EntreComp |
| `05` | Competencias Digitales y Ofimática | `0011` | DigComp 2.2; DigCompEdu |
| `06` | Tecnologías de la Información y la Comunicación (General) | `061` | DigComp 2.2 |
| `07` | Administración de Empresas y Derecho | `04` | EntreComp |
| `08` | Ingeniería, Industria y Construcción | `07` | — |
| `09` | Ciencias Naturales, Matemáticas y Estadística | `05` | — |
| `10` | Sostenibilidad, Medio Ambiente y Agroalimentación | `08` + `052` | GreenComp |
| `11` | Salud y Bienestar | `09` | — |
| `12` | Educación y Pedagogía | `01` | DigCompEdu |
| `13` | Artes, Diseño y Humanidades | `021` + `022` + `0232` | — |
| `14` | Ciencias Sociales, Periodismo e Información | `03` | — |
| `15` | Idiomas | `0231` | MCER |
| `16` | Desarrollo Personal y Habilidades Transversales | `0031` | LifeComp |
| `17` | Hostelería, Turismo y Servicios | `101`–`104` | — |

### 2.4 Vocabularios multilingües, idiomas y duración

- **ISO 25964-1:2011 y 25964-2:2013:** las 17 etiquetas canónicas españolas son los *Preferred Terms* únicos y forman el nodo pivote (*hub*) hacia `customvocab:1`. Los términos de entrada (*Lead-in / Entry Terms*) en `es`, `en`, `pt` y `fr` apuntan a esos destinos; `lead_in_terms` los agrupa por idioma y `synonyms` conserva entradas históricas sin etiqueta lingüística. Se usa *exact mapping* para equivalentes y *broad mapping* solo para conceptos más específicos que caben en una categoría existente. Los falsos amigos y homógrafos se controlan con descriptores completos y límites de palabra; las modalidades y formatos (`e-learning`, `online course`, `training`, `formation`, `curso`, entre otros) no son materias y no activan por sí solos `Educación y Pedagogía`. `Pendiente_Categoria` es un centinela operativo de revisión, no un término del vocabulario ni un destino de `customvocab:1`.
- **ISO 639-1 / ISO 639-3 y IETF BCP 47:** `in_language` se serializa como `schema:inLanguage` y su espejo `dcterms:language`. Se prefiere la subetiqueta primaria ISO 639-1 de dos letras cuando existe; para idiomas sin código de dos letras se admite la subetiqueta primaria ISO 639-3 de tres letras. Las subetiquetas de región/script no reemplazan el idioma primario.
- **ISO 8601:** `time_required` se normaliza a una duración, por ejemplo `PT45M`, `PT2H30M` o `P3D`, para `schema:timeRequired`. Si la fuente expresa un rango no representable como duración única, se conserva su límite superior; texto temporal no interpretable sigue sin valor.

## 3. Motor Determinista de Clasificación y Reglas de Desambiguación

La implementación está en [`schemas/models.py`](../schemas/models.py), en `normalize_text_for_matching()`, `match_synonym_boundary()` y `resolve_category()`.

1. **Fuentes analizadas:** si `category_hint` coincide exactamente (sin distinguir mayúsculas ni diacríticos) con una etiqueta `canonical`, esa etiqueta se devuelve directamente. Para pistas no canónicas, se prueban primero el título, después las `keywords` y finalmente la categoría estructurada como fallback; las etiquetas paraguas configuradas como no clasificables se omiten.
2. **Normalización de sinónimos y texto:** `normalize_text_for_matching()` convierte a minúsculas, aplica Unicode NFKD, elimina diacríticos y compacta siglas punteadas (`C.V.` → `cv`, `I.A.` → `ia`) antes de convertir el resto de la puntuación en espacios. Conserva los símbolos técnicos `+`, `#` y `&`. No traduce, no lematiza ni convierte sinónimos a conceptos.
3. **Fronteras léxicas:** `match_synonym_boundary()` busca el patrón normalizado con una frontera definida por la ausencia de letras ASCII `a-z` o dígitos `0-9` a ambos lados. Así evita que un sinónimo corto como `ia` coincida dentro de `historia`. Puntuación y espacios pueden servir como fronteras.
4. **Especificidad:** dentro de cada fuente, prevalece el sinónimo de mayor longitud tras normalización. Por eso `gestión del tiempo` vence a `gestión` cuando ambos aparecen en el título.
5. **Desempate:** si dos categorías producen patrones de igual longitud en la misma fuente, gana la primera que aparece en `categories` de `vocab_map.yml`; el orden actual corresponde a `01`–`17` de la tabla maestra.
6. **Centinela:** si no hay coincidencia, el resultado es `Pendiente_Categoria`. El modelo lo incluye en `Course.category`, activa el motivo de revisión y lo conserva en `_cursodex_meta.category`. El exportador Omeka omite las propiedades RDF públicas `schema:about` y `dcterms:subject` hasta que exista una categoría curada.

### 3.1 Límites de la inferencia léxica

- Una coincidencia indica que una cadena configurada aparece en el texto; no demuestra que esa sea la materia principal del curso.
- Las keywords también intervienen cuando el título no resuelve categoría; la inferencia contextual posterior usa slug y descripción con pesos menores.
- La categoría canónica exacta recibida como `category_hint` tiene prioridad absoluta, aunque otras keywords sugieran otra disciplina.
- Si el título o keywords contienen señales inequívocas de software, cloud, datos o UX, los términos polisémicos `arquitectura`, `infraestructura`, `automatización`, `construcción`, `minería` e `ingeniería` no arrastran el curso a `#08`; los términos físicos específicos de construcción e industria siguen clasificando allí.
- Se retiraron los sinónimos aislados `it`, `c`, `r` y `go`; se conservan formas explícitas como `it support`, `c++`, `lenguaje r` y `golang`. Las fronteras evitan coincidencias dentro de palabras, pero no resuelven por sí solas la polisemia de expresiones completas.
- En los listados por categoría de la sección 4, los términos siguen el orden del YAML y no se duplican dentro de una categoría.
- Se conservan las grafías de configuración, incluso cuando una entrada no lleva tilde. No se deben corregir los literales de este inventario sin modificar y probar `vocab_map.yml`.

## 4. Desglose Detallado de las 17 Categorías Canónicas

Cada ficha usa la misma estructura para facilitar su lectura, extracción y mantenimiento. La tabla siguiente es el inventario completo de los nuevos términos de entrada lingüísticamente etiquetados; cada término apunta a la categoría canónica de su fila. Los ejemplos pedagógicos de rutas son orientación curatorial; no constituyen prerrequisitos codificados salvo que aparezcan en `schema:coursePrerequisites`.

### Descriptores multilingües de entrada

| Término preferido español | `es` | `en` | `pt` | `fr` |
|---|---|---|---|---|
| `Ciencia de Datos e Inteligencia Artificial` | `ciencia de datos aplicada`; `modelos de inteligencia artificial`; `analítica avanzada` | `applied data science`; `artificial intelligence systems`; `advanced analytics` | `ciência de dados`; `aprendizado de máquina`; `análise de dados` | `science des données`; `apprentissage automatique`; `analyse de données` |
| `Redes, Cloud y Ciberseguridad` | `seguridad de redes informáticas`; `servicios de computación en la nube`; `protección de infraestructura digital` | `secure cloud architecture`; `computer network administration`; `information assurance` | `cibersegurança`; `redes de computadores`; `computação em nuvem` | `cybersécurité`; `réseaux informatiques`; `informatique en nuage` |
| `Programación y Desarrollo de Software` | `codificación informática`; `desarrollo de aplicaciones móviles`; `arquitectura de aplicaciones de software` | `application development`; `object-oriented programming`; `mobile application development` | `programação de computadores`; `desenvolvimento de software`; `desenvolvimento de aplicações` | `programmation informatique`; `développement logiciel`; `développement d'applications` |
| `Marketing Digital y Comercio Electrónico` | `publicidad en línea`; `estrategia de marketing digital`; `comercio minorista electrónico` | `digital campaign management`; `online retail marketing`; `search engine marketing` | `marketing digital`; `comércio eletrônico`; `publicidade on-line` | `marketing numérique`; `commerce électronique`; `publicité en ligne` |
| `Competencias Digitales y Ofimática` | `alfabetización mediática digital`; `productividad ofimática`; `herramientas digitales colaborativas` | `digital competence`; `office productivity software`; `collaborative digital tools` | `competências digitais`; `literacia digital`; `ferramentas de escritório` | `compétences numériques`; `bureautique`; `littératie numérique` |
| `Tecnologías de la Información y la Comunicación (General)` | `soporte técnico informático`; `sistemas de información empresariales`; `operaciones de computación` | `technical computer support`; `enterprise information systems`; `computer operations` | `tecnologia da informação`; `suporte técnico`; `sistemas de informação` | `technologies de l'information`; `assistance informatique`; `systèmes d'information` |
| `Administración de Empresas y Derecho` | `auditoría contable`; `informes financieros`; `gestión de flotas`; `compras y adquisiciones`; `inclusión laboral`; `gestión del talento`; `cadena de suministro`; `recursos humanos`; `estados financieros`; `entorno laboral inclusivo` | `accounting audit`; `financial reporting`; `fleet management`; `procurement`; `workplace inclusion`; `talent management`; `supply chain management`; `human resources`; `financial statements`; `inclusive workplace` | `contabilidade`; `auditoria financeira`; `gestão de frotas`; `compras corporativas`; `inclusão no ambiente de trabalho`; `gestão de talentos`; `cadeia de suprimentos`; `recursos humanos`; `relatórios financeiros`; `ambiente de trabalho inclusivo` | `comptabilité`; `audit financier`; `gestion de flotte`; `approvisionnement`; `inclusion professionnelle`; `gestion des talents`; `chaîne d'approvisionnement`; `ressources humaines`; `états financiers`; `environnement de travail inclusif` |
| `Ingeniería, Industria y Construcción` | `construcción civil`; `fabricación industrial`; `mantenimiento de instalaciones` | `civil engineering`; `industrial manufacturing`; `construction engineering` | `engenharia industrial`; `construção civil`; `manufatura industrial` | `ingénierie industrielle`; `génie civil`; `fabrication industrielle` |
| `Ciencias Naturales, Matemáticas y Estadística` | `física aplicada`; `estadística matemática`; `investigación en ciencias naturales` | `natural sciences`; `applied mathematics`; `statistical analysis` | `ciências naturais`; `matemática aplicada`; `estatística` | `sciences naturelles`; `mathématiques appliquées`; `statistiques` |
| `Sostenibilidad, Medio Ambiente y Agroalimentación` | `gestión ambiental`; `producción agroecológica`; `adaptación al cambio climático` | `environmental management`; `climate adaptation`; `sustainable agriculture` | `sustentabilidade ambiental`; `mudanças climáticas`; `agricultura sustentável` | `gestion de l'environnement`; `changement climatique`; `agriculture durable` |
| `Salud y Bienestar` | `nutrición clínica`; `atención de salud mental`; `epidemiología aplicada` | `clinical nutrition`; `mental health care`; `applied epidemiology` | `saúde pública`; `nutrição clínica`; `saúde mental` | `santé publique`; `nutrition clinique`; `santé mentale` |
| `Educación y Pedagogía` | `diseño curricular`; `diseño instruccional`; `métodos de enseñanza` | `curriculum design`; `instructional design`; `teaching methods` | `pedagogia`; `didática`; `desenho instrucional` | `pédagogie`; `didactique`; `ingénierie pédagogique` |
| `Artes, Diseño y Humanidades` | `historia del arte`; `diseño visual`; `estudios humanísticos` | `art history`; `visual design`; `humanities` | `artes visuais`; `história da arte`; `filosofia` | `arts visuels`; `histoire de l'art`; `philosophie` |
| `Ciencias Sociales, Periodismo e Información` | `políticas públicas`; `protección infantil`; `acción humanitaria`; `derechos de privacidad` | `public policy`; `child protection`; `humanitarian action`; `privacy rights` | `políticas públicas`; `proteção infantil`; `ação humanitária`; `direitos de privacidade` | `politiques publiques`; `protection de l'enfance`; `action humanitaire`; `droits à la vie privée` |
| `Idiomas` | `enseñanza de idiomas`; `adquisición de segundas lenguas`; `aprendizaje de lenguas extranjeras` | `foreign language learning`; `second language acquisition`; `language learning` | `aprendizagem de línguas`; `línguas estrangeiras`; `aquisição de segunda língua` | `apprentissage des langues`; `langues étrangères`; `acquisition d'une langue seconde` |
| `Desarrollo Personal y Habilidades Transversales` | `habilidades socioemocionales`; `gestión del tiempo`; `pensamiento crítico` | `social emotional skills`; `time management`; `critical thinking` | `habilidades socioemocionais`; `gestão do tempo`; `pensamento crítico` | `compétences psychosociales`; `gestion du temps`; `pensée critique` |
| `Hostelería, Turismo y Servicios` | `servicios de hostelería`; `servicios de restauración`; `seguridad laboral` | `hospitality services`; `food service`; `occupational safety` | `hotelaria`; `serviços de alimentação`; `segurança no trabalho` | `services hôteliers`; `restauration`; `sécurité au travail` |

### 01. Ciencia de Datos e Inteligencia Artificial

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Ciencia de Datos e Inteligencia Artificial`

#### Anclaje normativo

CINE-F `0613` (desarrollo y análisis de software y aplicaciones, dentro de TIC). Marco principal: DigComp 2.2. Los términos de medio ambiente o matemáticas generales no bastan para asignar esta categoría.

#### Qué incluye (Alcance disciplinar)

Ciencia e ingeniería de datos, análisis y analítica, minería de datos, Big Data, aprendizaje automático y profundo, inteligencia artificial generativa, procesamiento del lenguaje natural y visión artificial. Herramientas como Power BI, Tableau, Pandas, scikit-learn, TensorFlow y PyTorch son indicadores granulares.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- La palabra genérica `data`/`datos` no es disparador. Migración de datos o datos de infraestructura sin señal analítica se clasifica por el dominio más específico (por ejemplo Azure/cloud → `#02`).
- Programación de propósito general o desarrollo de software → `#03`; la especialidad de ciencia/IA prevalece cuando hay disparadores específicos más largos.
- Cursos generales de matemáticas/estadística → `#09` cuando no exista una señal de analítica, ciencia de datos o IA.
- Medio ambiente, agricultura y sostenibilidad → `#10`, aunque el curso use datos como herramienta.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `ciencia de datos` | `data science` | `inteligencia artificial` | `artificial intelligence` |
| `ia` | `ai` | `machine learning` | `aprendizaje automatico` |
| `deep learning` | `aprendizaje profundo` | `redes neuronales` | `neural networks` |
| `big data` | `mineria de datos` | `data mining` | `analisis de datos` |
| `data analysis` | `data analytics` | `analitica de datos` | `business intelligence` |
| `power bi` | `tableau` | `nlp` | `procesamiento de lenguaje natural` |
| `natural language processing` | `vision artificial` | `computer vision` | `llm` |
| `ia generativa` | `generative ai` | `genai` | `data engineer` |
| `ingenieria de datos` | `data engineering` | `pandas` | `scikit-learn` |
| `tensorflow` | `pytorch` | `copilot studio` | `microsoft copilot` |
| `power virtual agents` | `agentes virtuales` | `chatbots` | `chatbot` |
| `microsoft fabric` | `visualizacion de datos` | `analista de datos` | `curador de datos` |
| `visualizador de datos` | `proyectos bi` | `soluciones bi` | `integrador de soluciones bi` |
| `comunicar y presentar datos` | `presentar datos` | `manejo etico de la informacion y datos` | `uso de informacion y datos` |
| `conceptos sobre los datos` | `mineria de procesos` | `process mining` | `data wrangler` |
| `plataforma de datos` | `data platform`, `data skills`, `artificial vision`, `data visualization`, `agentic ai`, `ia agentica`, `watsonx`, `ai powered`, `apache spark`, `spark fundamentals`, `apache pig`, `hadoop`, `text analytics`, `mineria de texto`, `dataops`, `r with databases`, `chatgpt`, `grandes modelos de lenguaje` |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** alfabetización de datos y estadística → análisis y visualización → ingeniería de datos o fundamentos de ML → ML/IA especializado. Usa `educationalLevel` como orden aproximado y los prerrequisitos declarados como restricciones.
- **Adyacencias útiles:** `#03` para programar modelos; `#09` para fundamentos matemáticos/estadísticos; `#02` para infraestructura y seguridad de plataformas; `#07` para aplicaciones de negocio.
- **Evitar:** unir cursos solo por la palabra `data`; no mezclar analítica ambiental con cursos de infraestructura sin confirmar que el objetivo pedagógico sea común.

### 02. Redes, Cloud y Ciberseguridad

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Redes, Cloud y Ciberseguridad`

#### Anclaje normativo

CINE-F `0612` (diseño y administración de bases de datos y redes; subcampo de TIC). Marco principal: DigComp 2.2, especialmente seguridad y uso responsable de tecnología.

#### Qué incluye (Alcance disciplinar)

Redes, administración de sistemas, cloud computing, ciberseguridad, seguridad de redes, criptografía, firewalls, VPN, hacking ético, SOC, DevOps, contenedores, Kubernetes, Cisco Packet Tracer, Azure, AWS y Google Cloud. Incluye operación y migración cloud, protección/compliance y observabilidad de servicios y aplicaciones.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Un `virtual environment`, `cloud environment` o `development environment` describe un entorno tecnológico, no medio ambiente natural: clasifica por la tecnología identificada (normalmente `#02` o `#03`), nunca por `#10` solo por la palabra *environment*.
- Implementación de software sin foco de redes, operaciones o seguridad → `#03`.
- Operación de sistemas de escritorio, Intune, soporte técnico y administración de endpoints → `#06`; en especial los patrones de dispositivo y producto más específicos vencen a señales genéricas de negocio o rol.
- El nombre de un rol (`administrator`, `business owner`, `technology manager`) no debe dominar un título o señal de producto más específica. Microsoft Learn evalúa conjuntamente `title + subjects + products` mediante la coincidencia léxica más larga de `resolve_category()` y recurre a `roles` solo si esas señales de contenido no clasifican.
- `Course` aplica primero la pista de categoría, keywords y título. Solo si no obtiene categoría, usa como respaldo léxico el slug de la URL y los primeros 300 caracteres de la descripción con menor peso; el empate entre áreas distintas permanece pendiente.
- Gobierno o estrategia empresarial de servicios cloud sin tema técnico puede pertenecer a `#07`; evita clasificar por el nombre del producto sin revisar el objetivo del curso.
- Sostenibilidad de centros de datos → `#10` solo cuando el objeto de estudio sea sostenibilidad/impacto ambiental, no la infraestructura en sí.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `ciberseguridad` | `cybersecurity` | `seguridad informatica` | `information security` |
| `cloud computing` | `computacion en la nube` | `cloud` | `azure` |
| `aws` | `amazon web services` | `google cloud` | `gcp` |
| `redes` | `networking` | `redes de computadoras` | `computer networks` |
| `cisco` | `ccna` | `ccnp` | `seguridad de redes` |
| `network security` | `hacking etico` | `ethical hacking` | `pentesting` |
| `soc` | `criptografia` | `cryptography` | `firewall` |
| `vpn` | `kubernetes` | `docker` | `devops` |
| `sysadmin` | `administracion de sistemas` | `linux` | `administracion de redes` |
| `iot` | `internet de las cosas` | `cisco packet tracer` | `packet tracer` |
| `purview` | `microsoft purview` | `azure monitor` | `application insights` |
| `migracion a azure` | `cloud migration` | `migracion a la nube` | `insider risk` |
| `microservicios en la nube` | `arquitectura de microservicios en la nube` | `observabilidad cloud` | `solucionar problemas de aplicaciones en azure` |
| `aplicaciones en azure` | `entra` | `defender` | `arquitectura en la nube` |
| `cloud architecture` | `solution architect` | `solutions architect` | `arquitecto de soluciones` |
| `windows server` | `hyper-v` | `virtualizacion` | `virtualization` |
| `alta disponibilidad` | `high availability` | `internet information services` | `virtual machine` |
| `maquinas virtuales` | `maquina virtual` | `security engineer` | `microsoft intune` |
| `microsoft entra` | `microsoft defender` | `cyber security` | `cyber aptitude` |
| `seguridad cibernetica` | `delitos ciberneticos` | `riesgos ciberneticos` | `privacidad digital` |
| `comunicaciones inalambricas` | `radiofrecuencia` | `microondas` | `red 5g` |
| `red 4.5g` | `administracion de servidores` | `informatica en la nube` | `computo en la nube` |
| `administrador de la nube` | `administrador de servidores` | `infraestructura en la nube` | `cloud infrastructure` |
| `seguridad en la nube` | `infraestructura de seguridad` | `arquitectura de azure` | `buena arquitectura` |
| `well-architected` | `integracion de api` | `azure api management` | `ingenieria de confiabilidad` |
| `site reliability` | `acciones de github` | `github actions` | `azure load testing` |
| `recuperacion ante desastres` | `entorno seguro` | `cyber threat` | `threat management` |
| `threat protection` | `security copilot` | `microsoft sentinel` | `seguros ciberneticos` |
| `seguridad y privacidad` | `control de accesos` | `tecnico en seguridad` | `conexion a internet` |
| `protocolos de red` | `tecnologias 4k y ott` | `cableado estructurado` | `cables de cobre` |
| `planta telefonica` | `telefonia e internet` | `linux essentials` | `linux unhatched` |
| `maquinas virtuales linux`, `powershell`, `internet of things`, `evolved-5g`, `5g network`, `tecnologia 5g`, `ransomware`, `amenazas ciberneticas`, `cyber threats`, `seguridad de terminales`, `endpoint security`, `proteccion de la informacion`, `information protection`, `az-305`, `az-400`, `sc-400`, `sc-900`, `integracion continua`, `continuous integration`, `entrega continua`, `continuous delivery`, `ci/cd`, `confiabilidad de sitios`, `operaciones modernas`, `seguridad digital`, `digital security`, `container extensions` |  |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos de redes/sistemas → administración cloud → seguridad/operaciones especializadas. No asumir que una certificación o nivel profesional es equivalente a `Avanzado` sin dato de origen.
- **Adyacencias útiles:** `#03` para automatización y scripting; `#06` para fundamentos TIC; `#01` para infraestructura de IA; `#08` para automatización industrial/IoT si el curso relaciona ambos dominios.
- **Evitar:** agrupar por las palabras `services` o `environment` sin el contexto técnico; no usar `#10` por la mera aparición de *environment*.
- En una ficha de observabilidad Azure, un título específico como `Azure Monitor` prevalece sobre keywords como `data analytics`; así, el foco técnico permanece en `#02`. Una señal de rol como `analytics` solo se usa como respaldo si título, materias y productos no clasifican.

### 03. Programación y Desarrollo de Software

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Programación y Desarrollo de Software`

#### Anclaje normativo

CINE-F `0613` (desarrollo y análisis de software y aplicaciones, dentro del campo `06` TIC). DigComp 2.2 aporta competencias digitales relacionadas con creación de contenido digital y programación.

#### Qué incluye (Alcance disciplinar)

Programación, ingeniería y desarrollo de software, desarrollo web/backend/frontend/móvil/full-stack, algoritmos, estructuras de datos, APIs, frameworks, sistemas de control de versiones, lenguajes de programación y bases de datos cuando el foco sea implementarlos.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Redes, infraestructura cloud, contenedores u operaciones como objetivo principal → `#02`.
- Analítica, ciencia de datos o aprendizaje automático como objetivo principal → `#01`; una herramienta de programación mencionada como medio no cambia el dominio.
- Alfabetización digital y uso de aplicaciones de oficina → `#05`; conceptos generales de TIC → `#06`.
- `web services`, `cloud services`, `Azure services` y `microservicios` no son servicios turísticos; los dos últimos son indicios de software/cloud, según el contenido.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `programacion` | `programming` | `desarrollo de software` | `software development` |
| `desarrollo web` | `web development` | `desarrollo backend` | `backend development` |
| `desarrollo frontend` | `frontend development` | `desarrollo movil` | `mobile development` |
| `desarrollo full stack` | `fullstack` | `python` | `javascript` |
| `typescript` | `java` | `c#` | `c++` |
| `lenguaje c` | `programacion en c` | `c programming` | `php` |
| `ruby` | `rust` | `golang` | `lenguaje go` |
| `go programming` | `swift` | `kotlin` | `f#` |
| `fsharp` | `f sharp` | `dotnet` | `lenguaje r` |
| `r programming` | `rstudio` | `sql` | `html` |
| `css` | `react` | `angular` | `vue` |
| `node.js` | `nodejs` | `django` | `flask` |
| `spring boot` | `git` | `github` | `algoritmos` |
| `algorithms` | `estructuras de datos` | `data structures` | `arquitectura de software` |
| `software engineering` | `ingenieria de software` | `apis` | `api rest` |
| `graphql` | `visual studio code` | `vs code` | `remote development` |
| `desarrollo remoto` | `pwabuilder` | `progressive web apps` | `aplicaciones web progresivas` |
| `herencia y polimorfismo` | `inheritance and polymorphism` | `custom app development` | `app development` |
| `desarrollo de aplicaciones` | `simple coding` | `control de versiones` | `preprocesadores` |
| `postprocesadores` | `pruebas de software` | `software testing` | `administrador de bases de datos` |
| `bases de datos` | `desarrollador front-end` | `desarrollador back-end` | `programacion orientada a objetos` |
| `software architecture` | `arquitectura de microservicios` | `azure cosmos db` | `cosmos db` |
| `nosql` | `azure sql database` | `automatizacion de tareas de base de datos` | `ingenieria de plataforma` |
| `platform engineering` | `web applications architecture` | `arquitectura de aplicaciones` | `marco de componentes` |
| `component framework` | `asistente web` | `aplicaciones en la nube` | `aplicaciones moviles` |
| `desarrollador de aplicaciones` | `interfaces graficas` | `sitios web responsivos` | `sitios web dinamicos` |
| `desarrollador de sitios web` | `disenador de sitios web` | `interactivos web` | `desarrollador de videojuegos` |
| `estructura de datos` | `portafolio como desarrollador` | `lenguaje ensamblador` | `orientado a objetos` |
| `programador de microcontroladores` | `microcontroladores` | `programador de microordenadores` | `microordenadores` |
| `tester`, `microservices`, `microservicios`, `reactive systems`, `reactive microservices`, `domain driven design`, `event sourcing`, `cqrs`, `assembler language`, `machine instructions`, `open source`, `codigo abierto`, `asp.net`, `aspnet core`, `reactive architecture`, `distributed messaging`, `node-red`, `cics` |  |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos de programación → control de flujo/estructuras de datos → herramientas y pruebas → desarrollo especializado (web, móvil, backend, etc.).
- **Adyacencias útiles:** `#02` para despliegue/DevOps; `#01` para programación aplicada a datos/IA; `#06` para fundamentos de computación; `#08` si se trata de software embebido o automatización.
- **Evitar:** no mezclar un curso de programación con uno de operación de infraestructura solo por tener un lenguaje o plataforma en sus keywords; usar objetivos y prerrequisitos.

### 04. Marketing Digital y Comercio Electrónico

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Marketing Digital y Comercio Electrónico`

#### Anclaje normativo

CINE-F `0414` (marketing y publicidad), dentro de `04` Administración de empresas y derecho. DigComp 2.2 y EntreComp aportan referencias complementarias para el uso digital y la creación de valor.

#### Qué incluye (Alcance disciplinar)

Marketing digital, comercio electrónico, posicionamiento, publicidad en plataformas digitales, inbound/content/email marketing, redes sociales, analítica web, copywriting, CRM y ventas digitales.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Administración, finanzas, ventas generales o emprendimiento sin énfasis digital → `#07`.
- Desarrollo de la tienda, software o APIs → `#03`; operación cloud o redes → `#02`.
- La etiqueta `hubspot` está configurada como disparador de marketing por su función temática, no como proveedor activo.
- No confundir `analitica web` con analítica/ciencia de datos general (`#01`); gana el patrón más largo coincidente.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `marketing digital` | `digital marketing` | `comercio electronico` | `ecommerce` |
| `e-commerce` | `seo` | `sem` | `posicionamiento web` |
| `inbound marketing` | `content marketing` | `marketing de contenidos` | `redes sociales` |
| `social media marketing` | `email marketing` | `growth hacking` | `google ads` |
| `meta ads` | `facebook ads` | `analitica web` | `google analytics` |
| `copywriting` | `crm` | `hubspot` | `ventas digitales` |
| `publicidad digital` | `marketing estrategico` | `mkt estrategica` | `marketing sales` |
| `comercio digital` | `redes sociales para negocios` | `mercadotecnia digital` | `mercadotecnia` |
| `desarrollador de contenido digital` | `contenido digital` | `gestor de imagen web` | `agente de ventas digital`, `neuromarketing`, `marketing automation`, `automatizacion de marketing`, `customer centricity`, `experiencia de cliente`, `experiencia del cliente`, `comportamiento del consumidor`, `consumer behavior` |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos de marketing/cliente → contenido y canales → analítica/optimización → comercio electrónico o campañas especializadas.
- **Adyacencias útiles:** `#07` para negocio, ventas y emprendimiento; `#01` para analítica; `#05` para herramientas de productividad; `#03` para desarrollo de plataformas.
- **Evitar:** no ordenar cursos de programación o administración como parte obligatoria del itinerario de marketing sin prerrequisito explícito o una meta interdisciplinar documentada.

### 05. Competencias Digitales y Ofimática

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Competencias Digitales y Ofimática`

#### Anclaje normativo

CINE-F `0011` (programas y cualificaciones básicos) como aproximación operativa a competencias digitales básicas; DigComp 2.2 es la referencia ciudadana principal. DigCompEdu puede orientar el uso de estas competencias en docencia.

#### Qué incluye (Alcance disciplinar)

Alfabetización digital, uso básico y productivo de Internet, ofimática, hojas de cálculo, herramientas colaborativas, Microsoft 365, Google Workspace y aplicaciones de productividad.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- TIC generales o fundamentos de sistemas/telecomunicaciones → `#06`.
- Desarrollo de software, programación o automatización codificada → `#03`.
- Administración técnica de sistemas o ciberseguridad → `#02`.
- `productividad personal` se reserva para `#05`; `personal productivity` (inglés) identifica `#16`.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `competencias digitales` | `digital skills` | `alfabetizacion digital` | `digital literacy` |
| `ofimatica` | `office` | `microsoft office` | `microsoft 365` |
| `excel` | `word` | `powerpoint` | `hojas de calculo` |
| `spreadsheets` | `google sheets` | `google docs` | `google workspace` |
| `productividad personal` | `mecanografia` | `computacion basica` | `uso de internet` |
| `herramientas colaborativas` | `zoom` | `teams` | `power platform` |
| `power apps` | `capacitacion digital` | `responsabilidad digital` | `huella digital` |
| `ciudadania digital` | `tramites por internet` | `banca digital` | `correo electronico` |
| `almacenamiento digital` | `busqueda de informacion` | `netiqueta` | `trabajo remoto` |
| `hybrid working` | `gweithio hybrid` | `digital transformation` | `trawsnewid digidol` |
| `presenting information` | `accessibility fundamentals` | `aspectos basicos de la accesibilidad` | `gaming accessibility` |
| `accesibilidad en los juegos` | `m365` | `power automate` | `asistentes virtuales` |
| `dispositivos moviles` | `ser digital` | `digitalizate` | `desarrollo multimedia` |
| `computo basico` | `transformacion digital` | `banca en linea` | `funcionamiento codi` |
| `ergonometria digital` | `interaccion digital` | `informacion erronea` | `aplicaciones de emergencia` |
| `codigo qr` | `codigos qr`, `buscar en internet`, `busqueda en internet`, `searching on the internet`, `conciencia digital`, `colaborar en linea` |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** alfabetización digital → archivos, ofimática y colaboración → herramientas específicas o competencias digitales avanzadas.
- **Adyacencias útiles:** `#06` como fundamentos conceptuales, `#12` para integración pedagógica y `#07` para tareas administrativas.
- **Evitar:** no convertir automáticamente todo curso de tecnología en ofimática; usar `#02`, `#03` o `#06` cuando el curso trate el funcionamiento técnico.

### 06. Tecnologías de la Información y la Comunicación (General)

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Tecnologías de la Información y la Comunicación (General)`

#### Anclaje normativo

CINE-F `061`, campo detallado general de TIC. Es la categoría residual de informática/TIC cuando los disparadores no permiten asignar una de las especialidades digitales `#01`–`#05`.

#### Qué incluye (Alcance disciplinar)

Fundamentos de informática, computación, tecnologías de información, sistemas de información y telecomunicaciones de carácter general; sistemas operativos de escritorio/cliente, administración de dispositivos y endpoints, soporte técnico y modern desktop.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Datos/IA → `#01`; redes/cloud/seguridad → `#02`; programación y desarrollo → `#03`; marketing digital → `#04`; competencias digitales/ofimática → `#05`.
- No clasificar como ofimática (`#05`) la administración/soporte de Windows, Intune o endpoints: esos temas técnicos quedan en `#06`. El uso básico de Word, Excel y Microsoft 365 continúa en `#05`.
- Infraestructura cloud, redes, ciberseguridad, Purview y observabilidad cloud → `#02`.
- Administración técnica de sistemas, cloud y ciberseguridad se asignan a `#02`; una señal de escritorio/endpoint más específica como `windows 11 pro` o `endpoint management` resuelve `#06`.
- La descripción no participa en la clasificación primaria. Solo aporta evidencia de bajo peso en la inferencia final cuando pista, título y keywords no bastan; el slug canónico aporta evidencia intermedia. Se aplican fronteras de palabra y reglas explícitas de desambiguación para lenguajes de programación.
- No usar esta categoría solo porque el curso se imparta mediante tecnología; debe tratar de TIC como materia.
- `IT`, `tic`, `technology` e `informatica` son disparadores cortos o amplios: revisar siempre el texto completo y el orden de especificidad.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `tecnologias de la informacion` | `information technology` | `tic` | `informatica` |
| `computer science` | `ciencias de la computacion` | `computacion` | `tecnologia` |
| `technology` | `sistemas de informacion` | `telecomunicaciones` | `telecommunications` |
| `windows 11` | `windows 11 pro` | `windows 10` | `sistema operativo` |
| `sistemas operativos` | `operating system` | `operating systems` | `linux desktop` |
| `macos` | `intune` | `administracion de dispositivos` | `gestion de dispositivos` |
| `soporte tecnico` | `soporte ti` | `infraestructura ti` | `help desk` |
| `it support` | `device management` | `endpoint management` | `modern desktop` |
| `digital & computing` | `digital computing` | `computer systems` | `sistemas computacionales` |
| `fundamentos de computadores` | `introduction to computers` | `data and processes in computing` | `digital communications` |
| `internet of everything` | `systems thinking` | `systems diagramming` | `systems approach` |
| `sistemas multimedia` | `realidad mixta` | `mixed reality` | `realidad virtual` |
| `realidad aumentada` | `hololens` | `blockchain` | `usabilidad` |
| `reparacion de celulares` | `reparacion de computadoras` | `dispositivos electronicos` | `computadores` |
| `equipo de computo` | `reparacion de equipo de computo` | `instalacion y reparacion de equipo de computo` | `reparacion de laptops` |
| `reparador de celulares` | `celulares y tablets` | `reparador de tv`, `ibm z resiliency`, `ibm z`, `it customer support`, `soporte tecnico ti`, `z/os`, `apm connect` |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos de computación/TIC → especialización posterior en una de `#01`–`#05`.
- **Adyacencias útiles:** las cinco categorías digitales especializadas; escoger una según `keywords`, prerrequisitos y objetivo formativo.
- **Evitar:** no mezclar automáticamente cursos de distintas especializaciones solo porque comparten `#06`; aplicar un filtro más fino por `schema:keywords`.

### 07. Administración de Empresas y Derecho

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Administración de Empresas y Derecho`

#### Anclaje normativo

CINE-F `04` (administración de empresas y derecho; incluye áreas como negocios/administración `041` y derecho `042`). EntreComp es un marco complementario para emprendimiento.

#### Qué incluye (Alcance disciplinar)

Administración, gestión empresarial, emprendimiento, finanzas, contabilidad, economía, derecho, recursos humanos, liderazgo organizativo, negocios, comercio, gestión de proyectos, ventas y metodologías de trabajo.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Marketing y comercio electrónico como especialidad digital → `#04`.
- Habilidades personales, gestión del tiempo o comunicación interpersonal → `#16`, cuando el objetivo sea individual/transversal y no la dirección de una empresa o equipo.
- Atención al cliente operativa, servicio al huésped o comedor → `#17`; administración de la función comercial → permanece en `#07`.
- `financial services` no es un disparador de servicios hosteleros: tampoco aparece como sinónimo configurado. No inferir `#17` por la palabra inglesa *services*.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `administracion` | `gestion empresarial` | `business` | `business administration` |
| `microsoft 365 business` | `management` | `gestion` | `emprendimiento` |
| `entrepreneurship` | `finanzas` | `finance` | `contabilidad` |
| `accounting` | `economia` | `economics` | `derecho` |
| `leyes` | `law` | `legal` | `recursos humanos` |
| `human resources` | `liderazgo` | `leadership` | `negocios` |
| `comercio` | `gestion de proyectos` | `project management` | `pmp` |
| `scrum` | `agile` | `ventas` | `atencion al cliente` |
| `cajero de banco` | `cajero comercial` | `servicio al cliente` | `atencion telefonica` |
| `representante telefonico` | `ejecutivo de atencion telefonica` | `cobranza` | `vendedor` |
| `estrategia de ventas` | `comercializacion` | `micromenudeo` | `compras y pagos` |
| `control de inventarios` | `almacenista` | `cadena de suministro` | `logistica` |
| `autoempleo` | `propuesta de valor` | `investigacion empresarial` | `innovacion empresarial` |
| `fortaleza organizacional` | `mejora de procesos` | `estandares de calidad` | `diseno de indicadores` |
| `mercados financieros` | `asesor financiero` | `auxiliar contable` | `tarjetas de credito` |
| `plan de exportacion` | `exportacion` | `microeconomia` | `cultura economica` |
| `reclutamiento` | `contratacion` | `elaboracion de cv` | `estructura de un cv` |
| `entrevista de trabajo` | `entrevistas de trabajo` | `informes ejecutivos` | `juntas de trabajo` |
| `dynamics 365` | `functional consultant` | `legislacion sanitaria` | `customer service` |
| `autoempleate` | `exhibicion de productos` | `cajero de tienda` | `tienda de autoservicio` |
| `cuenta de banco` | `cuenta bancaria` | `inversiones personales` | `analista de inversiones` |
| `bolsa de valores` | `mercado de valores` | `mercado de capitales` | `impuestos` |
| `tipos de interes` | `tasas de interes` | `planea tu retiro` | `sal de tus deudas` |
| `finanzas personales` | `criptomonedas` | `criptomoneda` | `lavado de dinero` |
| `estrategia de precios` | `identidad de tu negocio` | `cultura empresarial` | `cultura de servicio` |
| `ganar con tus habilidades` | `la empresa` | `arquitectura organizacional` | `factor humano` |
| `delegacion de tareas` | `evaluador de procesos` | `indicadores clave` | `kpi` |
| `plan de produccion` | `supervisor de operaciones` | `auxiliar operativo` | `manejo de riesgos` |
| `responsabilidad social` | `normalidad laboral` | `curriculum` | `embalado` |
| `embalador` | `empaquetado` | `empaquetador` | `suministro`, `administraciones publicas`, `modernizacion del estado`, `proteccion de datos personales`, `conflictos de intereses`, `derecho civil`, `patrimonio cultural`, `identificacion de talento`, `inversion bursatil`, `valoracion de activos`, `metodos multicriterio`, `innovation at the workplace`, `capacidad juridica`, `roadmap de operaciones`, `gestion de operaciones`, `operations management`, `toma de decisiones basada en datos` |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos de negocio → área funcional (finanzas, RR. HH., derecho, etc.) → gestión de proyectos o especialización. Emprendimiento puede constituir una rama paralela.
- **Adyacencias útiles:** `#04` para marketing; `#16` para habilidades de liderazgo personal; `#05` para herramientas de oficina; `#01` para analítica empresarial.
- **Evitar:** no inferir prerrequisitos de dirección empresarial a partir de una coincidencia aislada con `leadership` o `management`; el sistema de matching no distingue por sí solo liderazgo personal de organizativo.

### 08. Ingeniería, Industria y Construcción

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Ingeniería, Industria y Construcción`

#### Anclaje normativo

CINE-F `07` (ingeniería, industria y construcción), que comprende ingeniería y disciplinas técnicas, fabricación/procesamiento y arquitectura/construcción.

#### Qué incluye (Alcance disciplinar)

Ingeniería mecánica, eléctrica, electrónica, civil, industrial y química; robótica, automatización, mecatrónica, arquitectura, construcción, diseño industrial, fabricación, manufactura y electricidad.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Matemáticas, física o química como materias generales → `#09`; si son aplicación de una ingeniería concreta, mantener `#08`.
- Programación o software como objetivo formativo → `#03`; redes y administración de sistemas → `#02`.
- Agricultura, silvicultura, pesca y veterinaria → `#10`, no ingeniería, salvo que el curso trate específicamente ingeniería industrial aplicada.
- Diseño gráfico, artes visuales y humanidades → `#13`.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `ingenieria` | `engineering` | `ingenieria mecanica` | `ingenieria electrica` |
| `ingenieria electronica` | `ingenieria civil` | `ingenieria industrial` | `ingenieria quimica` |
| `robotica` | `robotics` | `automatizacion` | `automation` |
| `electronica` | `mecatronica` | `arquitectura` | `architecture` |
| `construccion` | `construction` | `diseno industrial` | `fabricacion` |
| `manufactura` | `electricidad` | `industria` | `electricista` |
| `instalaciones electricas` | `soldador` | `soldadura` | `plomero` |
| `plomeria` | `fontanero` | `fontaneria` | `carpintero` |
| `carpinteria` | `albanil` | `albanileria` | `herrero` |
| `herreria` | `balconero` | `forjador` | `pintor de brocha` |
| `cimentacion` | `autoconstruccion` | `topografo` | `topografia` |
| `mantenimiento industrial` | `seguridad industrial` | `trabajos en alturas` | `equipo de proteccion personal` |
| `senalizacion de tuberias` | `refrigeracion` | `aire acondicionado` | `calentadores solares` |
| `calentador solar` | `paneles solares` | `instalador de paneles` | `fibra optica` |
| `instalador de fibra` | `mecanico automotriz` | `mecanico de motocicletas` | `mecanico de bicicletas` |
| `tecnico minero` | `mineria` | `circuitos impresos` | `arneses electricos` |
| `materiales compuestos` | `recubrimientos` | `impresion 3d` | `impresoras 3d` |
| `modelado 3d` | `modelos 3d` | `desmote de algodon` | `montacarguista` |
| `montacargas` | `manejo manual de cargas` | `envasado` | `etiquetado` |
| `vivienda rural` | `pisos de loseta` | `instalador de pisos` | `instalador de tejados` |
| `tejados` | `techos verdes` | `produccion de litio` | `jefe de mantenimiento` |
| `excavadora` | `operador de excavadora` | `pintor` | `plomeros` |
| `fontaneros` | `instaladores de tuberia` | `seguridad e higiene` | `detectores de gas` |
| `ingenieria petrolera` | `mc petroleo`, `obra civil`, `encofrados`, `cimbras`, `diques`, `rompeolas`, `cubipodos`, `radiocomunicaciones`, `comunicaciones opticas`, `propio robot`, `dynamics and control`, `codificacion de audio`, `ingenieria textil`, `polimeros`, `oxicortador`, `materiales polimericos`, `microcapsulas`, `sistemas embebidos`, `sonido espacial`, `teoria de circuitos`, `corriente continua`, `viscoelasticidad`, `textile and fashion industry`, `textile quality control`, `safety culture`, `cultura de seguridad` |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos científicos/técnicos → herramientas y procesos del área → diseño o aplicación especializada.
- **Adyacencias útiles:** `#09` para fundamentos científicos; `#03` y `#02` para automatización conectada; `#10` cuando el curso se centre en producción agroalimentaria o sostenibilidad.
- **Evitar:** no concatenar un curso de programación con ingeniería aplicada únicamente porque ambos mencionen automatización; confirmar el objetivo y los prerrequisitos.

### 09. Ciencias Naturales, Matemáticas y Estadística

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Ciencias Naturales, Matemáticas y Estadística`

#### Anclaje normativo

CINE-F `05` (ciencias naturales, matemáticas y estadística), que agrupa ciencias biológicas, medio ambiente (`052`), ciencias físicas y matemáticas/estadística. El vocabulario local da prioridad ambiental específica a `#10`.

#### Qué incluye (Alcance disciplinar)

Matemáticas, cálculo, álgebra, geometría, probabilidad, estadística, física, química, biología, geología y astronomía cuando se enseñen como disciplinas generales.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Ecología, sostenibilidad y ciencias ambientales → `#10`; el código oficial `052` se incorpora en esa categoría, no se deja en esta faceta general.
- Analítica o ciencia de datos aplicada → `#01`, si hay disparadores específicos de datos/IA.
- Matemáticas o estadística como herramienta dentro de otra disciplina pueden conservarse en `keywords` mientras la categoría principal refleje el objetivo del curso.
- Salud y ciencias clínicas → `#11`.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `matematicas` | `mathematics` | `math` | `estadistica` |
| `statistics` | `fisica` | `physics` | `quimica` |
| `chemistry` | `biologia` | `biology` | `geologia` |
| `geology` | `astronomia` | `astronomy` | `calculo` |
| `algebra` | `geometria` | `probabilidad` | `ciencias naturales` |
| `ciencias fisicas` | `fisica cuantica` | `introduccion a la fisica` | `introduction to physics` |
| `genomica` | `biotecnologia` | `circulos matematicos` | `teoria de numeros` |
| `metagenomics`, `reacciones quimicas`, `acidos y bases`, `enlace quimico`, `interacciones moleculares`, `compuestos quimicos`, `formulacion quimica`, `bioquimica`, `bioquimicos`, `celulas y tejidos`, `biologia celular`, `inmunologia`, `respuesta inmunitaria`, `inmunitaria`, `antigenos`, `teoria de grafos`, `estructura de la materia`, `termodinamica`, `oxidacion-reduccion`, `tecnicas cuantitativas`, `metodo ahp` |  |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos matemáticos/científicos → métodos cuantitativos o disciplina específica → aplicación avanzada.
- **Adyacencias útiles:** `#01` para estadística aplicada a datos; `#08` para ingeniería; `#10` para ciencias ambientales; `#11` para ciencias de salud.
- **Evitar:** no hacer de toda ruta con una palabra científica una combinación de disciplinas; filtrar por categoría y usar `keywords` para similitud fina.

### 10. Sostenibilidad, Medio Ambiente y Agroalimentación

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Sostenibilidad, Medio Ambiente y Agroalimentación`

#### Anclaje normativo

CINE-F campo amplio `08` (agricultura, silvicultura, pesca y veterinaria) más `052` (medio ambiente). GreenComp es el marco europeo complementario principal.

#### Qué incluye (Alcance disciplinar)

Sostenibilidad y desarrollo sostenible; cambio climático, ecología, biodiversidad, ciencias ambientales, agua y residuos; reciclaje, economía circular y energías renovables; agricultura, producción agroalimentaria, silvicultura, pesca, veterinaria, horticultura, huertos, permacultura y agroecología.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- `virtual environment`, `cloud environment`, `development environment` o `entorno de desarrollo` no son medio ambiente natural. `environment` sin un patrón ambiental configurado no activa esta categoría.
- Un curso de redes/cloud o ciberseguridad → `#02`; programación y herramientas de desarrollo → `#03`.
- Ciencias naturales generales → `#09`; un curso de biología ambiental o ecología con disparadores específicos se enruta aquí por el patrón más largo/temático.
- La categoría agrupa campos CINE-F `08` y `052` para fines de catálogo; no implica que agricultura y cambio climático sean equivalentes.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `sostenibilidad` | `sustainable development` | `sustainability` | `desarrollo sostenible` |
| `cambio climático` | `climate change` | `ecología` | `ecology` |
| `biodiversidad` | `biodiversity` | `medio ambiente` | `medio ambiente y sostenibilidad` |
| `ciencias ambientales` | `environmental science` | `environmental studies` | `nature & environment` |
| `nature and environment` | `gestion del agua` | `water management` | `recursos hidricos` |
| `water resources` | `gestion de residuos` | `waste management` | `residuos` |
| `reciclaje` | `recycling` | `economía circular` | `circular economy` |
| `energías renovables` | `energía renovable` | `renewable energy` | `clean energy` |
| `energías limpias` | `agricultura` | `agriculture` | `farming` |
| `agroalimentación` | `agroalimentaria` | `agropecuario` | `agropecuaria` |
| `silvicultura` | `forestry` | `fishing` | `pesca` |
| `veterinary` | `veterinaria` | `huertos` | `huerto` |
| `horticulture` | `horticultura` | `permacultura` | `permaculture` |
| `agroecología` | `agroecology` | `cultivos energeticos` | `productor de biomasa` |
| `biomasa` | `composta` | `siembra y riego` | `germinado` |
| `germinados` | `apicultor` | `apicultura` | `granjero` |
| `jardinero` | `jardineria` | `controlador de plagas` | `control de plagas` |
| `potabilizacion` | `agua residual` | `aguas residuales` | `ahorro de agua` |
| `cuerpos de agua` | `calidad del aire` | `agentes contaminantes` | `hidroelectrica` |
| `frutas y verduras` | `productos vegetales` | `huerto urbano` | `huertos urbanos` |
| `sustentabilidad` | `energia` | `mario molina premio nobel` | `cultivo de vegetales` |
| `vegetales organicos` | `cultivos vegetales` | `productor de grillos` | `productor de traspatio` |
| `autoconsumo` | `mejora tu suelo` | `cosecha de agua` | `cultivo de agua` |
| `cultura ambiental` | `embalajes sostenibles` | `florista` | `ecos de la naturaleza`, `impacto ambiental`, `evaluacion ambiental`, `geothermal`, `geotermica`, `energia geotermica`, `decarbonisation`, `descarbonizacion`, `energy communities`, `comunidades energeticas`, `riesgo de desastres`, `ambiental y social`, `environmental and social`, `indigenous peoples`, `environmental safeguards`, `salvaguardias ambientales`, `environmental performance`, `social performance`, `community health and safety`, `consumo responsable`, `consumo sostenible`, `environmental and social performance`, `desempeno ambiental y social` |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** alfabetización/competencias de sostenibilidad → fundamentos ambientales o agroalimentarios → prácticas, gestión o especialización sectorial.
- **Adyacencias útiles:** `#09` para ciencias naturales; `#08` para ingeniería/energía; `#01` para análisis ambiental; `#07` para economía circular y gestión.
- **Evitar:** no unir cursos por el token genérico `environment`; excluir explícitamente entornos virtuales/cloud/de desarrollo. Separar rutas de agricultura, ecología y energía cuando no exista un objetivo común.

### 11. Salud y Bienestar

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Salud y Bienestar`

#### Anclaje normativo

CINE-F `09` (salud y bienestar), incluidos ámbitos de salud y bienestar social. La etiqueta canónica es una categoría operativa única.

#### Qué incluye (Alcance disciplinar)

Salud, medicina, enfermería, farmacia, nutrición, dietética, psicología, salud mental, fisioterapia, primeros auxilios, epidemiología, salud pública, odontología y bienestar.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Coaching, inteligencia emocional o habilidades transversales sin objeto clínico/sanitario → `#16`.
- Educación de profesionales o pedagogía sanitaria como objetivo principal → `#12`; el contenido clínico continúa en `#11`.
- Seguridad e higiene laboral / prevención de riesgos laborales → `#17` por el anclaje de servicios de higiene/seguridad configurado en CINE-F `102`.
- Veterinaria → `#10`, conforme al campo CINE-F `08` asignado por el proyecto.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `salud` | `health` | `medicina` | `medicine` |
| `enfermeria` | `nursing` | `farmacia` | `pharmacy` |
| `nutricion` | `nutrition` | `dietetica` | `psicologia` |
| `psychology` | `salud mental` | `mental health` | `fisioterapia` |
| `primeros auxilios` | `first aid` | `epidemiologia` | `salud publica` |
| `public health` | `odontologia` | `bienestar` | `wellness` |
| `diabetes` | `hipertension` | `insuficiencia renal` | `enfermedad renal` |
| `epilepsia` | `cuidados paliativos` | `estimulacion cognitiva` | `autismo` |
| `sindrome de down` | `dislexia` | `depresion` | `ansiedad` |
| `prevencion de adicciones` | `adicciones` | `vih` | `colitis` |
| `gastritis` | `alimentacion saludable` | `lactancia materna` | `embarazo` |
| `primer respondiente` | `cruz roja` | `donacion de organos` | `trasplante de organos` |
| `tecnicas quirurgicas` | `mis medicinas` | `cuidador de personas` | `higiene personal` |
| `relajacion corporal` | `prevencion de accidentes` | `enfermedades` | `cuidado social` |
| `donacion y trasplante de organos` | `telemedicina` | `calentamiento antes del ejercicio` | `capsulas para tu cuidado` |
| `manejo de estres` | `estres` | `vigilo mi azucar` | `comer para estar bien` |
| `medidas generales de higiene` | `evitar contagios` | `creciendo sanos` | `prevencion a tu alcance` |
| `obesidad` | `post-covid` | `rehabilitacion` | `cuestiones de peso` |
| `porque me quiero me muevo` | `y si no me cuido`, `healthcare`, `health care`, `social and healthcare`, `gestion del estres`, `manejo del estres`, `stress management`, `burnout` |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos del área sanitaria → conocimiento o práctica específica → especialización; respetar prerrequisitos profesionales y requisitos de seguridad.
- **Adyacencias útiles:** `#09` para ciencias biomédicas; `#12` para formación docente/sanitaria; `#16` para bienestar no clínico.
- **Evitar:** no crear rutas clínicas a partir de cursos de bienestar general sin evaluar credenciales, alcance y requisitos profesionales.

### 12. Educación y Pedagogía

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Educación y Pedagogía`

#### Anclaje normativo

CINE-F `01` (educación y formación). DigCompEdu es referencia principal para competencia digital docente; la etiqueta no representa por sí misma el nivel educativo del alumnado.

#### Qué incluye (Alcance disciplinar)

Educación, pedagogía, didáctica, docencia, formación docente, diseño curricular e instruccional, tecnología educativa, evaluación y orientación educativa, y niveles de educación infantil, primaria y secundaria. El formato de entrega (por ejemplo, e-learning o curso en línea) no es por sí mismo un indicador temático.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Aprender una lengua extranjera → `#15`, aunque el curso use un formato educativo.
- Aprender ofimática o herramientas digitales como estudiante → `#05`; formación docente en el uso pedagógico de tecnología → `#12` si ese es el objetivo explícito.
- Curso sobre una materia (por ejemplo programación) impartido en línea no es automáticamente educación/pedagogía; clasificar por contenido, no por modalidad.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `educacion` | `education` | `pedagogia` | `pedagogy` |
| `didactica` | `docencia` | `teaching` | `formacion docente` |
| `tecnologia educativa` | `edtech` | `evaluacion educativa` | `orientacion educativa` |
| `educacion infantil` | `educacion primaria` | `educacion secundaria` | `primera infancia` |
| `desarrollo infantil` | `desarrollo cerebral` | `crecer juntos` | `docentes` |
| `educador` | `innovar en el aula` | `contextos educativos` | `estrategias pedagogicas` |
| `psicopedagogico` | `aprendizaje basado en proyectos` | `aprendizaje basado en problemas` | `aprendizajes fundamentales` |
| `facilitador de grupos` | `comprension lectora` | `prueba pisa` | `ensena con stem` |
| `ciencia y los ninos` | `k-12 educator` | `higher ed educator` | `school leader` |
| `teach access` | `lengua de senas` | `docentes vintage` | `maestro innovador` |
| `que es aprender` | `learning how to learn` | `study skills` | `atrevete a saber` |
| `centro escolar` | `cuidador de ninos` | `jugar para crecer`, `clil`, `clilstore`, `bilingual education`, `programas educativos bilingues`, `collaborative learning`, `aprendizaje colaborativo`, `virtual exchange`, `telecollaboration`, `diseno del aprendizaje`, `aprendizaje hibrido`, `transformacion educativa`, `academia de educadores`, `trabajo de fin de grado`, `trabajo fin de grado`, `bilinguismo`, `bilingualism`, `educacion bilingue`, `equipos directivos` |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos pedagógicos → diseño didáctico/evaluación → especialización por etapa, modalidad o competencia digital docente.
- **Adyacencias útiles:** `#05` para herramientas; `#15` para enseñanza de lenguas solo si se registra el objetivo lingüístico; `#16` para aprender a aprender.
- **Evitar:** no ordenar cursos de una materia como prerrequisito pedagógico solo porque `teaching` aparezca incidentalmente.

### 13. Artes, Diseño y Humanidades

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Artes, Diseño y Humanidades`

#### Anclaje normativo

CINE-F `021` (artes) + `022` (humanidades, excepto idiomas) + **`0232` (literatura y lingüística)**. La asignación `0232` es explícita: Filología, Literatura, Lingüística, crítica literaria y Humanidades Digitales pertenecen a esta categoría.

#### Qué incluye (Alcance disciplinar)

Artes visuales y escénicas, historia, filosofía, filología, lingüística, literatura, estudios clásicos, crítica literaria, escritura creativa, humanidades digitales, música, diseño gráfico, fotografía, cine, animación, teatro, danza, patrimonio, arqueología, religión, teología, dibujo y pintura.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Aprendizaje/adquisición de una lengua extranjera, gramática práctica L2 y cursos MCER → `#15` (`0231`).
- Un título como *English literature* se clasifica aquí: `literature` es un disparador más largo que `english`. *Filología hispánica* y *Humanidades Digitales* son también `#13`.
- La traducción y la interpretación aparecen como disparadores configurados en `#15`; si el curso trata teoría, historia o análisis lingüístico/literario, revisar manualmente el resultado.
- Ciencias sociales, periodismo e información → `#14`; diseño industrial → `#08`.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `arte` | `art` | `artes visuales` | `historia` |
| `history` | `filosofia` | `philosophy` | `filología` |
| `philology` | `lingüística` | `linguistics` | `literatura` |
| `literature` | `crítica literaria` | `literary criticism` | `estudios literarios` |
| `literary studies` | `musica` | `music` | `diseno grafico` |
| `graphic design` | `fotografia` | `photography` | `cine` |
| `audiovisual` | `animacion` | `artes escenicas` | `teatro` |
| `danza` | `patrimonio` | `arqueologia` | `religion` |
| `teologia` | `escritura creativa` | `creative writing` | `humanidades digitales` |
| `digital humanities` | `estudios clásicos` | `classical studies` | `dibujo` |
| `pintura` | `segundo imperio` | `porfirio diaz` | `verdad historica` |
| `ficcion literaria` | `mitologia` | `cultura hindu` | `cultura urbana` |
| `ecos musicales` | `teatralidades` | `novela` | `amor por la lectura` |
| `escritura expresiva` | `escritura reflexiva` | `ortografia y redaccion` | `museo soumaya` |
| `contar historias` | `imagen y lenguaje visual` | `diseno de interiores` | `inclusive design` |
| `diseno inclusivo` | `pensamiento creativo` | `experiencia de usuario` | `diseno ux` |
| `wireframes` | `entornos virtuales` | `mc 3d` | `mc creatividad` |
| `tratamiento de la imagen` | `vislumbraron el pacifico`, `creacion musical`, `soundcool`, `historia de la moda`, `history of fashion` |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos de la disciplina → lectura/análisis o práctica creativa → especialización en periodo, medio, lengua o método.
- **Adyacencias útiles:** `#14` para historia cultural/medios; `#15` para rutas de adquisición lingüística separadas; `#12` para pedagogía de las artes/literatura.
- **Evitar:** no unir cursos de literatura con cursos de idioma solo por el gentilicio o el nombre de la lengua. La distinción `0232`/`0231` depende del objetivo: estudiar textos/lenguaje frente a adquirir una lengua.

### 14. Ciencias Sociales, Periodismo e Información

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Ciencias Sociales, Periodismo e Información`

#### Anclaje normativo

CINE-F `03` (ciencias sociales, periodismo e información), con ciencias sociales/conductuales, periodismo e información.

#### Qué incluye (Alcance disciplinar)

Ciencias sociales, sociología, ciencia política, relaciones internacionales, antropología, periodismo, comunicación, medios de comunicación, biblioteconomía, documentación, archivística y geografía.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Historia, filosofía y humanidades → `#13`; aprendizaje de lenguas → `#15`.
- Comunicación interpersonal, hablar en público o pensamiento crítico como habilidades transversales → `#16`; periodismo y sistemas de información pública → `#14`.
- Sistemas de información empresariales o telecomunicaciones → `#06` si son TIC como materia.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `ciencias sociales` | `social sciences` | `sociologia` | `sociology` |
| `ciencias politicas` | `political science` | `politica` | `relaciones internacionales` |
| `international relations` | `antropologia` | `anthropology` | `periodismo` |
| `journalism` | `comunicacion` | `communication` | `medios de comunicacion` |
| `biblioteconomia` | `documentacion` | `archivistica` | `geografia` |
| `geography` | `civismo` | `cultura civica` | `constructor de paz` |
| `cultura de paz` | `prevencion de la violencia` | `prevengo la violencia` | `derechos humanos` |
| `derechos de las ninas` | `gobernanza` | `participacion ciudadana` | `inclusion social` |
| `discapacidad intelectual` | `sociedad global` | `voz para medios` | `videoblog` |
| `citas y referencias bibliograficas` | `political and social change` | `vida libre de violencia` | `ver para prever`, `radio para internet`, `accion social`, `democracia`, `neoliberalismo`, `trata de personas`, `trafficking in persons`, `servicios sociales`, `intervencion familiar`, `human trafficking` |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** conceptos/metodologías de ciencias sociales → métodos o campo aplicado → especialización (periodismo, política pública, archivística, etc.).
- **Adyacencias útiles:** `#13` para historia/humanidades; `#07` para políticas de empresa; `#01` para métodos cuantitativos y análisis de datos; `#16` para comunicación como competencia transversal.
- **Evitar:** no mezclar una ruta de habilidades blandas con una ruta disciplinar social basándose únicamente en `communication`.

### 15. Idiomas

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Idiomas`

#### Anclaje normativo

CINE-F `0231` (adquisición de idiomas). Referencia europea: MCER/CEFR. Esta categoría se reserva conceptualmente a aprendizaje, adquisición y práctica de una lengua; el modelo no calcula niveles MCER A1–C2.

#### Qué incluye (Alcance disciplinar)

Aprendizaje y adquisición de lenguas extranjeras, vocabulario y gramática práctica L2, práctica oral, pronunciación y aprendizaje de inglés, francés, alemán, español, italiano, portugués, chino o japonés.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Literatura inglesa/española, Filología, Lingüística, crítica literaria y Humanidades Digitales → `#13` (`0232`), no `#15`.
- El motor sí conserva `traduccion`, `translation`, `interpretacion` y `gramatica` como disparadores de esta categoría; para cursos profesionales de traducción o estudios teóricos, validar el objetivo y corregir la categoría si procede.
- El nombre de la lengua del contenido (`inLanguage`) no basta para clasificar el curso aquí.
- No confundir un curso de idioma con educación de idiomas para docentes (`#12`) cuando el objetivo sea la metodología de enseñanza.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `idiomas` | `languages` | `aprendizaje de idiomas` | `language learning` |
| `aprendizaje de lenguas` | `aprendizaje de lenguas extranjeras` | `language acquisition` | `foreign language acquisition` |
| `second language acquisition` | `foreign language learning` | `lengua extranjera` | `lenguas extranjeras` |
| `foreign languages` | `english language learning` | `learning english` | `learning french` |
| `learning german` | `learning spanish` | `aprendizaje del inglés` | `aprendizaje del francés` |
| `aprendizaje del alemán` | `aprendizaje del español` | `francés como lengua extranjera` | `alemán como lengua extranjera` |
| `español como lengua extranjera` | `vocabulario en ingles` | `english vocabulary` | `l2 vocabulary` |
| `vocabulario l2` | `gramática inglesa` | `english grammar` | `l2 grammar` |
| `gramática l2` | `gramática francesa` | `gramática alemana` | `practica de conversacion` |
| `language practice` | `pronunciacion inglesa` | `english pronunciation` | `ingles` |
| `english` | `espanol` | `spanish` | `frances` |
| `french` | `aleman` | `german` | `italiano` |
| `italian` | `portugues` | `portuguese` | `chino` |
| `chinese` | `japones` | `japanese` | `traduccion` |
| `translation` | `interpretacion` | `gramatica` | `vocabulario` |
| `pronunciacion`, `nivell b2`, `nivell c1`, `nivell c2`, `use of verbs`, `uso de verbos`, `common expressions`, `expresiones comunes`, `ingles para entrevistas`, `english for interviews` |  |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** identificar lengua objetivo y nivel de partida → vocabulario/gramática/práctica inicial → comunicación y comprensión → progresión MCER solo si la fuente declara el nivel.
- **Adyacencias útiles:** `#12` para didáctica de lenguas; `#13` para literatura/lingüística si se crean itinerarios interdisciplinares explícitos.
- **Evitar:** no unir cursos de literatura inglesa con cursos de inglés comunicativo por el único token `English`; filtrar `#13` y `#15` como dominios separados antes de similitud por keywords.

### 16. Desarrollo Personal y Habilidades Transversales

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Desarrollo Personal y Habilidades Transversales`

#### Anclaje normativo

CINE-F `0031` (habilidades personales). LifeComp es el marco europeo principal para competencias personales, sociales y de aprender a aprender.

#### Qué incluye (Alcance disciplinar)

Desarrollo y productividad personal, gestión del tiempo, liderazgo personal, inteligencia emocional, habilidades blandas, comunicación interpersonal, oratoria, pensamiento crítico, técnicas de estudio, aprendizaje autónomo, empleabilidad, CV, búsqueda de empleo, deportes y fitness según los disparadores actuales.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- Gestión empresarial, liderazgo organizativo, gestión de proyectos y administración → `#07`; `#16` se centra en el desarrollo individual/transversal.
- Atención al cliente operativa, hostelería, transporte y seguridad laboral → `#17`.
- El literal español `productividad personal` se reserva para `#05`; esta categoría usa `personal productivity`.
- `liderazgo`/`leadership` genéricos aparecen en `#07`; `liderazgo personal`/`personal leadership` son disparadores más específicos de esta categoría.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `desarrollo personal` | `personal development` | `autoayuda` | `coaching` |
| `personal productivity` | `gestion del tiempo` | `time management` | `liderazgo personal` |
| `personal leadership` | `inteligencia emocional` | `emotional intelligence` | `soft skills` |
| `habilidades blandas` | `comunicacion interpersonal` | `interpersonal communication` | `oratoria` |
| `public speaking` | `pensamiento critico` | `critical thinking` | `tecnicas de estudio` |
| `aprendizaje autonomo` | `self-directed learning` | `empleabilidad` | `employability` |
| `curriculum vitae` | `busqueda de empleo` | `job search` | `deportes` |
| `sports` | `fitness` | `professional skills` | `habilidades de negociacion` |
| `habilidades de presentacion` | `hablar para transmitir` | `toma de decisiones` | `decisiones complejas` |
| `manejo de conflictos` | `resolucion de conflictos` | `manejo de crisis` | `autogestion` |
| `autoestima` | `resiliencia` | `empatia` | `competencias socioemocionales` |
| `valores humanos` | `juego limpio` | `trabajo en equipo` |  |
| `disciplina en el trabajo` | `retroalimentacion en el trabajo` | `actitud de servicio` | `practicas de cortesia` |
| `crecimiento integral` | `equilibrio de vida` | `vida y familia` | `formacion humana` |
| `formacion humana aprende` | `lideres del siglo xxi` | `voluntarios` | `dinamica de grupos` |
| `engaging stakeholders` | `compelling reports` | `aprender a aprender` | `adaptacion al cambio` |
| `autoconocimiento` | `solucionar problemas` | `integridad` | `manejo de contingencias` |
| `merito` | `podcast asume` | `relaciones personales` | `solidaridad` |
| `versatilidad`, `gestionar tu tiempo`, `escritura efectiva`, `escritura persuasiva`, `autoconciencia emocional`, `liderar equipos`, `habilidades humanas`, `negociacion`, `negotiation`, `hablar en publico` |  |  |  |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** diagnóstico/reflexión → competencia personal concreta → práctica/transferencia al estudio o empleo.
- **Adyacencias útiles:** `#12` para aprender a aprender; `#07` para administración/competencias emprendedoras; `#11` para salud mental o bienestar con alcance sanitario.
- **Evitar:** no incorporar gestión de proyectos de empresa como prerrequisito de productividad personal sin evidencia; no fusionar cursos de salud clínica con autoayuda.

### 17. Hostelería, Turismo y Servicios

#### Etiqueta canónica exacta (`CustomVocab:1`)

`Hostelería, Turismo y Servicios`

#### Anclaje normativo

CINE-F `101`–`104`: servicios personales (`101`), higiene y salud laboral (`102`), servicios de seguridad (`103`) y servicios de transporte (`104`).

#### Qué incluye (Alcance disciplinar)

Turismo, hostelería, gastronomía, cocina, panadería, repostería, coctelería, servicio al huésped/comedor, atención al cliente operativa, estética, peluquería, transporte operativo y seguridad e higiene laboral/PRL. El YAML incluye estos disparadores para fuentes como Aprende.org; no implica que todas las materias pertenezcan al mismo itinerario profesional.

#### Fronteras y exclusiones (Qué NO incluye y adónde va)

- `web services`, `cloud services`, `Azure services`, `microservicios` y `financial services` no son disparadores configurados de esta categoría. Un curso de software/cloud → `#02` o `#03`; finanzas/servicios financieros → `#07`.
- `atencion al cliente` genérica está en `#07`; `atencion al cliente operativa` y `operational customer service` son los disparadores de `#17`.
- Salud clínica → `#11`; habilidades de comunicación interpersonal → `#16`.
- Turismo, transporte y seguridad se agrupan por la decisión operativa Cursodex y por campos CINE-F `10`; no se deben concatenar cursos de estos subdominios sin comprobar afinidad y prerrequisitos.

#### Sinonimos y disparadores lexicos configurados (`mappings/vocab_map.yml`)

| Literal | Literal | Literal | Literal |
|---|---|---|---|
| `turismo` | `tourism` | `hosteleria` | `hospitality` |
| `gastronomia` | `gastronomy` | `cocina` | `cooking` |
| `panaderia` | `baking` | `reposteria` | `pastry` |
| `cocteleria` | `bartender` | `servicio al huesped` | `guest service` |
| `servicio de comedor` | `food service` | `atencion al cliente operativa` | `operational customer service` |
| `estetica` | `beauty services` | `peluqueria` | `hairdressing` |
| `transporte operativo` | `transporte de pasajeros` | `passenger transport` | `seguridad laboral` |
| `prevencion de riesgos` | `seguridad e higiene laboral` | `prevencion de riesgos laborales` | `prl` |
| `occupational safety` | `occupational health and safety` | `mesero` | `asistente de mesero` |
| `camarero` | `barista` | `bodeguero` | `manejo higienico de los alimentos` |
| `manipulacion de alimentos` | `comida rapida` | `cocinas industriales` | `comanda` |
| `lavaplatos` | `envoltura de regalos` | `corte y confeccion` | `costura` |
| `planchador` | `tintoreria` | `asesor de belleza` | `barberia` |
| `estilista` | `maquillaje` | `corte de pelo` | `peinado` |
| `aseador` | `conductor de transporte` | `transporte publico` | `transporte ejecutivo` |
| `operador de autotransporte` | `autotransporte` | `formacion para conductores` | `movilidad motorizada` |
| `seguridad vial` | `transportes` | `alimentos` | `moda y belleza` |
| `banderero` | `repartidor` | `vehiculo seguro` | `movilidad no motorizada` |
| `operacion de flotas` | `flotas eficientes` | `viajes 2.0` | `herramientas y recursos en linea` |

#### Guía para Rutas de Aprendizaje con Python e IA (Hito 4)

- **Progresión sugerida:** fundamentos sectoriales → práctica operativa/seguridad → especialización en turismo, cocina, transporte u otro servicio.
- **Adyacencias útiles:** `#07` para gestión de empresas turísticas; `#16` para habilidades personales; `#11` para contenidos de higiene/salud cuando su objetivo sea clínico.
- **Evitar:** no agrupar por `services` aislado ni por nombres de productos cloud. Mantener itinerarios de turismo, hostelería, estética y transporte diferenciados salvo que exista una competencia común documentada.

## 5. Criterios curatoriales para propuestas de ruta (`schema:ItemList`)

### 5.1 Vocabularios de progresión y acceso

#### Niveles educativos (`CustomVocab:2`, convención prevista)

El orden ordinal usado por el consumidor de rutas es:

| Orden | Valor canónico emitido | Literales configurados en `educational_levels` |
|---:|---|---|
| `1` | `Principiante` | `principiante`, `beginner`, `basico`, `básico`, `introductorio`, `introductory`, `iniciacion`, `iniciación`, `starter`, `novice`, `fundamental`, `fundamentos`, `1` |
| `2` | `Intermedio` | `intermedio`, `intermediate`, `medio`, `medium`, `2` |
| `3` | `Avanzado` | `avanzado`, `advanced`, `experto`, `expert`, `profesional`, `master`, `3` |

El valor numérico describe el orden para secuenciar, no una calificación ni un nivel del MCER. El modelo normaliza los literales a una etiqueta española; si no encuentra nivel, la ruta debe tolerar un valor ausente y no inventar un ordinal.

#### Acceso/credencial (`CustomVocab:3`, convención prevista)

| Valor `AccessType` | `credential_label_es` | Interpretación |
|---|---|---|
| `free_with_certificate` | `Gratis con certificado` | Acceso al curso y certificado gratuitos, con evidencia suficiente del proveedor o configuración fija declarada. |
| `free_audit_paid_certificate` | `Gratis con certificado de pago` | El contenido puede cursarse gratuitamente; el certificado requiere pago. |
| `free_no_certificate` | `Gratis sin certificado` | Acceso gratuito y no se ofrece certificado. |

`mappings/providers.yml` declara `default_access_type` y `access_type_mode`. En `fixed`, todos los cursos gratuitos heredan el valor predeterminado; en `detect`, la ficha determina el tipo y el valor predeterminado solo cubre la ausencia de señales explícitas. El filtro anti-pago es independiente de la credencial: un curso cuyo acceso al contenido sea de pago o una prueba temporal no es admisible. `BatchQualityGate` acepta todos los tipos válidos si `is_accessible_for_free` es `true`. Las etiquetas son las del método `AccessType.credential_label_es`; no se infiere que Omeka ya tenga esos términos instalados.

### 5.2 Reglas de composición para una ruta

El CLI `cdexer` **no genera rutas `ItemList`**. El ecosistema `dexpaths` prepara perfiles y propuestas para revisión en DexGrid; cualquier `schema:ItemList` publicada es una capa distinta de las fichas `schema:Course` y requiere una acción curatorial autorizada. El ejemplo siguiente es una referencia de interoperabilidad, no el contrato de salida del extractor ni una instrucción para publicar:

```json
{
  "@type": "schema:ItemList",
  "schema:name": "Ruta de aprendizaje",
  "schema:itemListOrder": "https://schema.org/ItemListOrderAscending",
  "schema:itemListElement": [
    {
      "@type": "schema:ListItem",
      "schema:position": 1,
      "schema:item": {
        "@type": "schema:Course",
        "schema:about": "Competencias Digitales y Ofimática",
        "schema:keywords": ["hojas de cálculo", "Excel"],
        "schema:educationalLevel": "Principiante",
        "schema:coursePrerequisites": [],
        "schema:timeRequired": "PT2H"
      }
    }
  ]
}
```

Al construir rutas:

1. **Filtro duro de dominio:** comenzar por la categoría canónica exacta de `schema:about`. No mezclar categorías como si fueran sinónimos. Una ruta interdisciplinar debe declarar su objetivo y las transiciones entre dominios.
2. **Similitud granular:** comparar `schema:keywords` después del filtro. Las herramientas (`Python`, `Excel`, `Azure`) ayudan a ordenar o especializar cursos, pero no anulan el filtro macro.
3. **Secuenciación:** usar `Principiante < Intermedio < Avanzado` como señal ordinal, no como prueba de competencia ni como sustituto de prerrequisitos.
4. **Grafo de dependencias:** interpretar `schema:coursePrerequisites` como texto. Resolver referencias a cursos/temas contra el catálogo antes de crear aristas; conservar la fuente y distinguir dependencias declaradas de inferencias del recomendador.
5. **Duración agregada:** sumar valores `schema:timeRequired` válidos y compatibles como ISO 8601. Si una duración falta o es ambigua, informar una estimación parcial o desconocida; no convertir meses/años calendario a horas mediante una constante arbitraria.
6. **Acceso y revisión:** no incluir recursos que incumplan el filtro gratuito. Excluir o marcar cursos con `needs_review` y categorías `Pendiente_Categoria` hasta su resolución humana.
7. **Trazabilidad:** conservar IDs/URLs canónicas de cada elemento, procedencia de la recomendación y explicación de orden/prerrequisitos. El modelo actual no produce identificadores de ruta ni relaciones de curso resueltas.

### 5.3 Recomendación de consumo desde motores de propuestas

`mappings/vocab_map.yml` es la fuente parseable para categorías, niveles, idiomas y sinónimos; este documento explica el significado disciplinar. Un motor de propuestas debe filtrar categorías antes de calcular similitud textual y tratar cualquier prerrequisito sugerido como **propuesta** hasta verificarlo en los datos del proveedor o mediante curaduría. Nunca convertir una sugerencia probabilística en `schema:coursePrerequisites` factual, ni cambiar `resource.is_public`, sin evidencia y revisión humana.
