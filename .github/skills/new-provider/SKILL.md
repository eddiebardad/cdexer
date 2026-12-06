---
name: new-provider
description: Evalúa e incorpora una fuente de cursos al CLI usando primero manifiestos y drivers genéricos, con pruebas offline.
argument-hint: "[id del proveedor]"
user-invocable: true
disable-model-invocation: true
---

# Incorporar un proveedor

Antes de cambiar archivos, sigue [AGENTS.md](../../../AGENTS.md), [.agent/rules/cursodex.md](../../../.agent/rules/cursodex.md), [ARCHITECTURE.md](../../../ARCHITECTURE.md) y [docs/TAXONOMY.md](../../../docs/TAXONOMY.md). Mantén este repositorio como CLI autónomo; no añadas dependencias de n8n, Omeka S ni de los módulos administrativos opcionales [DexIngest](https://github.com/eddiebardad/dexingest) (ingesta de lotes y gestión de proveedores) y [DexGrid](https://github.com/eddiebardad/dexgrid) (curación tabular masiva, simulación *dry-run* y reversión).

1. Identifica el ID solicitado y estudia `mappings/providers.yml`, `core/drivers.py`, `core/manifest.py` y `core/strategy.py`.
2. Comprueba primero si basta una entrada declarativa en `mappings/providers.yml` con un driver genérico ya registrado (por ejemplo, `sitemap_jsonld`). Añade un adaptador en `providers/` solo si hacen falta llamadas a API específicas, paginación propia, transformación particular o lógica que no pueda expresarse con el manifiesto.
3. Define en el manifiesto los hosts permitidos, idioma, límites, estrategias, transporte, sensibilidad a bloqueos y modo de credencial que correspondan a la fuente. Valida el contrato con el modelo del manifiesto; no dupliques IDs ni registro automático.
4. Al implementar extracción, reutiliza `Crawler`, `StrategyRunner`, `core/extractor.py` y los limpiadores del modelo. Pasa los valores de origen a `Course` para normalizar `canonical_url`, textos, duración e imágenes; no reimplementes esos normalizadores.
5. Respeta `config.COURTESY_DELAY`, el User-Agent existente y los límites/reintentos configurados. Detente ante CAPTCHA o controles anti-bot: no intentes evadirlos. No hagas peticiones en vivo como parte de las pruebas.
6. Usa términos de origen existentes en `mappings/vocab_map.yml`; añade sinónimos solo cuando la evidencia lo justifique, preserva las 17 categorías canónicas y actualiza `docs/TAXONOMY.md` si cambia el vocabulario documentado. No inventes campos de origen ausentes.
7. Añade pruebas offline en los módulos existentes. Simula las respuestas API/HTTP y HTML en fixtures, cubre paginación, campos opcionales, cursos de pago, errores y deduplicación, y confirma que no se contacta con el proveedor real.
8. Ejecuta las verificaciones prescritas por el repositorio y reporta cambios, resultados y cualquier limitación. No cambies la versión ni hagas commit/tag/push salvo que la tarea lo solicite expresamente.

Usa `uv run cdexer` en los ejemplos de CLI; el comando `cursodex` se mantiene únicamente como alias de compatibilidad.
