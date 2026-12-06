# Instrucciones compactas para Copilot

Antes de cambiar código, sigue [AGENTS.md](../AGENTS.md) y consulta [ARCHITECTURE.md](../ARCHITECTURE.md); usa además [.agent/rules/cursodex.md](../.agent/rules/cursodex.md) y [docs/TAXONOMY.md](../docs/TAXONOMY.md) para sus dominios específicos.

Este repositorio implementa y prueba solo el CLI autónomo en Python, primera fase del sistema global de [PLAN.md](../PLAN.md). No requiere servidor, base de datos externa, n8n, Omeka S ni los módulos administrativos opcionales [DexIngest](https://github.com/eddiebardad/dexingest) (ingesta de lotes y gestión de proveedores) y [DexGrid](https://github.com/eddiebardad/dexgrid) (curación tabular masiva, simulación *dry-run* y reversión). Mantén el CLI stateless, usa exclusivamente `uv`, no añadas clientes Omeka S y no escribas logs en `stdout`.

La versión vigente se declara en [pyproject.toml](../pyproject.toml); el estado y el historial de releases están en [PLAN.md](../PLAN.md). `cursodex` sigue disponible como alias. Las salidas son JSONL, JSON-LD y CSV. Preserva los contratos downstream `_cursodex_batch_eof`, `urn:cursodex:sha256:...`, `property_id: "auto"` y la paridad `schema:*` ↔ `dcterms:*`. Los cuatro proveedores semilla son `ms_learn`, `openlearn`, `aprende` y `netacad`; la taxonomía tiene 17 categorías, 3 niveles y 3 tipos de credencial/acceso. En `html_catalog`, el límite cuenta cursos tras el gate de calidad; se aceptan códigos ISO 639-3 como `tet`. El extractor limpia créditos y recortes de sinopsis y filtra keywords de CMS, interfaz y prosa de objetivos.

El tope legal referencial `description <= 350` caracteres no se amplía sin decisión expresa de arquitectura. Toda ejecución o medición en vivo escribe artefactos temporales exclusivamente en `$env:TEMP` o en el directorio temporal del sistema fuera del árbol Git y los limpia antes de cerrar; las pruebas automatizadas son offline con mocks. En `core/` no se incorporan dominios ni reglas específicos de proveedores o catálogos; se permiten namespaces técnicos como `schema.org` y el contacto del User-Agent.

No dupliques reglas normativas aquí: [AGENTS.md](../AGENTS.md) y [ARCHITECTURE.md](../ARCHITECTURE.md) son las referencias canónicas. Valida cambios con:

```bash
uv run pytest -v
uv run ruff check .
uv run mypy cli.py config.py schemas/ exporters/ utils/ core/ providers/ tests/
```
