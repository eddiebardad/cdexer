# Instrucciones compactas para Copilot

Antes de cambiar código, sigue [AGENTS.md](../AGENTS.md) y consulta [ARCHITECTURE.md](../ARCHITECTURE.md); usa además [.agent/rules/cursodex.md](../.agent/rules/cursodex.md) y [docs/TAXONOMY.md](../docs/TAXONOMY.md) para sus dominios específicos.

La release actual es `v0.9.5`. Mantén el CLI stateless, usa exclusivamente `uv`, no añadas clientes Omeka S y no escribas logs en `stdout`. Las salidas reales son JSONL, JSON-LD y CSV; los cuatro proveedores activos son `ms_learn`, `openlearn`, `aprende` y `netacad`. La taxonomía tiene 17 categorías, 3 niveles y 3 tipos de credencial/acceso.

No dupliques reglas normativas aquí: [AGENTS.md](../AGENTS.md) y [ARCHITECTURE.md](../ARCHITECTURE.md) son las referencias canónicas. Valida cambios con:

```bash
uv run pytest -v
uv run ruff check .
uv run mypy cli.py config.py schemas/ exporters/ utils/ core/ providers/ tests/
```
