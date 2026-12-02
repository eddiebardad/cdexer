---
name: verify
description: Ejecuta verificaciones locales offline del CLI y revisa cambios y posibles fugas antes de cerrar una tarea.
argument-hint: "[alcance opcional]"
user-invocable: true
disable-model-invocation: true
---

# Verificar el CLI

Sigue [AGENTS.md](../../../AGENTS.md), [.agent/rules/cursodex.md](../../../.agent/rules/cursodex.md) y [ARCHITECTURE.md](../../../ARCHITECTURE.md). Este repositorio contiene el CLI autónomo; no ejecutes servicios ni dependas del pipeline de producción.

Si se proporciona un alcance opcional, úsalo para enfocar la revisión, pero no omitas las comprobaciones generales de diff, estado del repositorio y fugas.

1. Ejecuta las comprobaciones sin red ni cachés de Python:

   ```powershell
   $env:PYTHONDONTWRITEBYTECODE = '1'
   uv run --offline --no-sync pytest -q -p no:cacheprovider
   uv run --offline --no-sync ruff check --no-cache .
   uv run --offline --no-sync mypy --no-incremental cli.py config.py schemas/ exporters/ utils/ core/ providers/ tests/
   uv run --offline --no-sync cdexer --version
   ```

   Confirma que la versión informa `cdexer 1.0.0`. Comprueba también el alias con `uv run --offline --no-sync cursodex --version`. Si un comando falla, reporta el comando, el resultado y si la causa es ausencia de dependencias offline; no instales paquetes ni cambies archivos automáticamente.

2. Revisa `git diff --check`, `git status --short` y el diff completo. Comprueba que los archivos modificados corresponden al alcance solicitado y que no se alteraron contratos o archivos protegidos accidentalmente. No crees commits ni limpies cambios ajenos.

3. Busca posibles fugas sin imprimir sus valores. Excluye `.git`, `.venv`, `legacy/` y el contenido de archivos `.env*`; revisa por separado si hay archivos de entorno rastreados sin abrirlos. Detecta direcciones IPv4 privadas, credenciales embebidas en URL, URI con esquema `file`, claves o tokens incrustados. Usa resultados limitados a nombres de archivo y, si hay una coincidencia, describe el tipo y la ubicación sin copiar el valor sensible.

4. Resume cada comprobación como correcta, fallida o no ejecutada; incluye el estado final del worktree. No ocultes fallos con valores por defecto ni afirmes que una verificación pasó si no se ejecutó.
