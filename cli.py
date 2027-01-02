"""
cli.py
==============================================================================
Punto de entrada de línea de comandos para cdexer.

Cumple estrictamente el contrato Unix:
1. stdout: reservado para datos estructurados limpios (--output -).
2. stderr: 100% de logs, errores, help text y resumen estructurado (run_summary).
3. Códigos de salida semánticos:
   0: >= 1 cursos extraídos con éxito.
   2: 0 cursos extraídos sin excepción técnica (alerta temprana para n8n).
   1: Error crítico, fallo de red, URL no soportada sin BFS o argumentos inválidos.
==============================================================================
"""

import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from itertools import islice
from pathlib import Path
from typing import Annotated, Any

import click
import typer
import yaml

from config import VERSION
from core.crawler import crawl_site
from core.drivers import _parse_since
from core.manifest import (
    ProviderDefinition,
    clear_provider_manifest_cache,
    load_provider_manifest,
    validate_provider_manifest_data,
)
from core.probe import probe_site
from core.strategy import StrategyRunner
from exporters.base import BaseExporter
from exporters.csv_exporter import CSVExporter
from exporters.jsonl_exporter import JSONLExporter, load_resume_records
from exporters.jsonld_exporter import JSONLDExporter
from providers import get_provider_by_name, get_provider_for_url
from schemas.models import Course
from utils.logger import emit_run_summary, get_logger

logger = get_logger(__name__)
_PROVIDER_MANIFEST = load_provider_manifest()


def _provider_choices() -> str:
    return ", ".join([*_PROVIDER_MANIFEST, "all"])


def _normalized_name(value: str) -> str:
    return re.sub(r"[\s_-]+", "", value).casefold()


def _manifest_id_for_provider(
    provider_name: str,
    provider_instance: object,
    manifest: dict[str, ProviderDefinition] | None = None,
) -> str | None:
    names = {
        _normalized_name(provider_name),
        _normalized_name(str(getattr(provider_instance, "provider_name", ""))),
    }
    aliases = getattr(provider_instance, "provider_aliases", ())
    names.update(_normalized_name(alias) for alias in aliases)
    definitions = manifest if manifest is not None else _PROVIDER_MANIFEST
    for provider_id, definition in definitions.items():
        if names.intersection(
            {_normalized_name(provider_id), _normalized_name(definition.name)}
        ):
            return provider_id
    return None


def _active_manifest(
    path: Path | None = None,
    context: typer.Context | None = None,
) -> dict[str, ProviderDefinition]:
    if path is not None:
        return load_provider_manifest(path)
    if context is not None:
        current: Any = context
        while current is not None:
            data = current.obj
            if isinstance(data, dict) and isinstance(data.get("manifest"), dict):
                return data["manifest"]
            current = current.parent
    return _PROVIDER_MANIFEST


def _context_allows_disabled(context: typer.Context) -> bool:
    current: Any = context
    while current is not None:
        data = current.obj
        if isinstance(data, dict) and data.get("allow_disabled") is True:
            return True
        current = current.parent
    return False


class _ProviderCourseList(list[Course]):
    def __init__(self) -> None:
        super().__init__()
        self.enumeration_complete = True


def _track_intentional_limit(
    courses: Iterable[Course],
    limit: int,
    exporter: BaseExporter,
) -> Iterator[Course]:
    if limit > 0:
        exporter.allow_incomplete = True
    for emitted, course in enumerate(courses, start=1):
        if limit > 0 and emitted >= limit:
            exporter.allow_incomplete = True
        yield course


_ALL_PROVIDERS_MAX_CONCURRENCY = 5


def _provider_uses_browser(definition: ProviderDefinition) -> bool:
    return bool(
        definition.requires_browser
        or any(strategy.transport == "browser" for strategy in definition.strategies)
    )


def _resolve_eligible_providers(
    definitions: dict[str, ProviderDefinition],
    *,
    skip_waf_sensitive: bool,
) -> list[tuple[str, ProviderDefinition, Any, str]]:
    eligible: list[tuple[str, ProviderDefinition, Any, str]] = []
    for provider_id, definition in definitions.items():
        if not definition.enabled:
            continue
        if skip_waf_sensitive and definition.datacenter_waf_sensitive:
            logger.info("Skipping WAF-sensitive provider: %s", provider_id)
            continue
        instance = (
            get_provider_by_name(provider_id)
            if definitions is _PROVIDER_MANIFEST
            else get_provider_by_name(provider_id, definitions)
        )
        if instance is None:
            raise RuntimeError(f"No adapter registered for provider {provider_id!r}")
        instance.url_error_count = 0
        instance.enumeration_complete = True
        start_url = str(getattr(instance, "default_url", None) or definition.base_url)
        eligible.append((provider_id, definition, instance, start_url))
    return eligible


def _scrape_all_providers(
    limit: int,
    enable_modules: bool,
    skip_waf_sensitive: bool,
    since: str | None = None,
    cache_dir: str | None = None,
    status_exporter: JSONLExporter | None = None,
    manifest: dict[str, ProviderDefinition] | None = None,
) -> list[Course]:
    definitions = manifest if manifest is not None else _PROVIDER_MANIFEST
    eligible = _resolve_eligible_providers(
        definitions,
        skip_waf_sensitive=skip_waf_sensitive,
    )
    courses = _ProviderCourseList()
    if not eligible:
        return courses

    if limit == 0 and len(eligible) > 1:
        browser_sem = threading.Semaphore(1)

        def _run_one_batch(
            entry: tuple[str, ProviderDefinition, Any, str],
        ) -> list[Course]:
            pid, defn, inst, start_u = entry
            worker_runner = StrategyRunner(definitions)
            opts: dict[str, Any] = {
                "limit": 0,
                "enable_modules": enable_modules,
            }
            if since is not None:
                opts["since"] = since
            if cache_dir is not None:
                opts["cache_dir"] = cache_dir
            if _provider_uses_browser(defn):
                with browser_sem:
                    return list(worker_runner.run(pid, inst, start_u, **opts))
            return list(worker_runner.run(pid, inst, start_u, **opts))

        max_w = min(_ALL_PROVIDERS_MAX_CONCURRENCY, len(eligible))
        with ThreadPoolExecutor(max_workers=max_w) as pool:
            futures: list[
                tuple[tuple[str, ProviderDefinition, Any, str], Future[list[Course]]]
            ] = [(entry, pool.submit(_run_one_batch, entry)) for entry in eligible]
            for (_, _, inst, _), fut in futures:
                try:
                    courses.extend(fut.result())
                finally:
                    courses.enumeration_complete = (
                        courses.enumeration_complete
                        and bool(getattr(inst, "enumeration_complete", True))
                    )
                    if status_exporter is not None:
                        status_exporter.url_error_count += int(
                            getattr(inst, "url_error_count", 0)
                        )
                        status_exporter.enumeration_complete = (
                            status_exporter.enumeration_complete
                            and bool(getattr(inst, "enumeration_complete", True))
                        )
        return courses

    runner = StrategyRunner(definitions)
    for provider_id, _, instance, start_url in eligible:
        remaining = limit - len(courses) if limit > 0 else 0
        run_options: dict[str, Any] = {
            "limit": remaining,
            "enable_modules": enable_modules,
        }
        if since is not None:
            run_options["since"] = since
        if cache_dir is not None:
            run_options["cache_dir"] = cache_dir
        try:
            courses.extend(
                runner.run(
                    provider_id,
                    instance,
                    start_url,
                    **run_options,
                )
            )
        finally:
            courses.enumeration_complete = (
                courses.enumeration_complete
                and bool(getattr(instance, "enumeration_complete", True))
            )
            if status_exporter is not None:
                status_exporter.url_error_count += int(
                    getattr(instance, "url_error_count", 0)
                )
                status_exporter.enumeration_complete = (
                    status_exporter.enumeration_complete
                    and bool(getattr(instance, "enumeration_complete", True))
                )
        if limit > 0 and len(courses) >= limit:
            limited = _ProviderCourseList()
            limited.extend(courses[:limit])
            limited.enumeration_complete = courses.enumeration_complete
            return limited
    return courses


def _iter_all_providers(
    limit: int,
    enable_modules: bool,
    skip_waf_sensitive: bool,
    since: str | None = None,
    skip_urls: set[str] | None = None,
    cache_dir: str | None = None,
    status_exporter: BaseExporter | None = None,
    manifest: dict[str, ProviderDefinition] | None = None,
) -> Iterator[Course]:
    definitions = manifest if manifest is not None else _PROVIDER_MANIFEST
    eligible = _resolve_eligible_providers(
        definitions,
        skip_waf_sensitive=skip_waf_sensitive,
    )
    if not eligible:
        return

    if limit == 0 and len(eligible) > 1:
        done_sentinel = object()
        cancel_event = threading.Event()
        browser_sem = threading.Semaphore(1)
        skip_snapshot = set(skip_urls) if skip_urls is not None else None
        queues: list[queue.Queue[object]] = [
            queue.Queue(maxsize=2048) for _ in eligible
        ]

        def _stream_worker(
            idx: int,
            entry: tuple[str, ProviderDefinition, Any, str],
        ) -> None:
            pid, defn, inst, start_u = entry
            out_q = queues[idx]
            worker_runner = StrategyRunner(definitions)
            opts: dict[str, Any] = {
                "limit": 0,
                "enable_modules": enable_modules,
                "skip_urls": set(skip_snapshot) if skip_snapshot is not None else None,
            }
            if since is not None:
                opts["since"] = since
            if cache_dir is not None:
                opts["cache_dir"] = cache_dir
            uses_browser = _provider_uses_browser(defn)
            if uses_browser:
                browser_sem.acquire()
            stream_it: Iterator[Course] | None = None
            try:
                if cancel_event.is_set():
                    return
                stream_it = iter(
                    worker_runner.run_streaming(pid, inst, start_u, **opts)
                )
                while not cancel_event.is_set():
                    try:
                        item = next(stream_it)
                    except StopIteration:
                        break
                    while not cancel_event.is_set():
                        try:
                            out_q.put(item, timeout=0.05)
                            break
                        except queue.Full:
                            continue
            except BaseException as exc:
                while not cancel_event.is_set():
                    try:
                        out_q.put(exc, timeout=0.05)
                        break
                    except queue.Full:
                        continue
            finally:
                if stream_it is not None:
                    close_fn = getattr(stream_it, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass
                if uses_browser:
                    browser_sem.release()
                while not cancel_event.is_set():
                    try:
                        out_q.put(done_sentinel, timeout=0.05)
                        break
                    except queue.Full:
                        continue

        max_w = min(_ALL_PROVIDERS_MAX_CONCURRENCY, len(eligible))
        pool = ThreadPoolExecutor(max_workers=max_w)
        try:
            for idx, entry in enumerate(eligible):
                pool.submit(_stream_worker, idx, entry)
            for idx, (_, _, inst, _) in enumerate(eligible):
                q_cur = queues[idx]
                try:
                    while True:
                        msg = q_cur.get()
                        if msg is done_sentinel:
                            break
                        if isinstance(msg, BaseException):
                            cancel_event.set()
                            raise msg
                        if isinstance(msg, Course):
                            yield msg
                finally:
                    if status_exporter is not None:
                        status_exporter.url_error_count += int(
                            getattr(inst, "url_error_count", 0)
                        )
                        status_exporter.enumeration_complete = (
                            status_exporter.enumeration_complete
                            and bool(getattr(inst, "enumeration_complete", True))
                        )
        finally:
            cancel_event.set()
            pool.shutdown(wait=True, cancel_futures=True)
        return

    runner = StrategyRunner(definitions)
    emitted = 0
    for provider_id, _, instance, start_url in eligible:
        remaining = max(0, limit - emitted) if limit > 0 else 0
        run_options: dict[str, Any] = {
            "limit": remaining,
            "enable_modules": enable_modules,
            "skip_urls": skip_urls,
        }
        if since is not None:
            run_options["since"] = since
        if cache_dir is not None:
            run_options["cache_dir"] = cache_dir
        try:
            for course in runner.run_streaming(
                provider_id,
                instance,
                start_url,
                **run_options,
            ):
                yield course
                emitted += 1
                if limit > 0 and emitted >= limit:
                    return
        finally:
            if status_exporter is not None:
                status_exporter.url_error_count += int(
                    getattr(instance, "url_error_count", 0)
                )
                status_exporter.enumeration_complete = (
                    status_exporter.enumeration_complete
                    and bool(getattr(instance, "enumeration_complete", True))
                )

app = typer.Typer(
    help=f"cdexer v{VERSION} — extracción sin estado de cursos gratuitos ({_provider_choices()}).",
    pretty_exceptions_enable=False,
    add_completion=False,
    rich_markup_mode=None,
)


def _resolve_exporter(output_path: str, format_param: str | None) -> BaseExporter:
    """Determina el exportador adecuado según el flag o la extensión."""
    if format_param:
        fmt = format_param.lower().strip()
        if fmt == "jsonld" or fmt == "json":
            return JSONLDExporter()
        elif fmt == "jsonl":
            return JSONLExporter()
        elif fmt == "csv":
            return CSVExporter()
        else:
            logger.error(
                f"Formato no reconocido: '{format_param}'. Use 'csv', 'jsonld' o 'jsonl'."
            )
            raise ValueError(f"Formato inválido '{format_param}'")

    # Si se dirige a stdout (-), por defecto emitir JSON-LD estructurado
    if output_path == "-":
        return JSONLDExporter()

    # Si es archivo, inferir por extensión
    if output_path.lower().endswith((".json", ".jsonld", ".jsonld.gz")):
        return JSONLDExporter()
    if output_path.lower().endswith((".jsonl", ".jsonl.gz")):
        return JSONLExporter()
    return CSVExporter()


def _show_version(value: bool) -> bool:
    if value:
        sys.stdout.write(f"cdexer {VERSION}\n")
        sys.stdout.flush()
        raise typer.Exit(code=0)
    return value


def _execute_scrape(
    url: str | None,
    provider: str | None,
    output: str,
    format_param: str | None,
    limit: int,
    render: bool,
    enable_bfs: bool,
    enable_modules: bool,
    max_pages: int,
    skip_waf_sensitive: bool = False,
    resume: bool = False,
    since: str | None = None,
    cache_dir: str | None = None,
    manifest: dict[str, ProviderDefinition] | None = None,
    allow_disabled: bool = False,
) -> None:
    start_time = time.perf_counter()
    if cache_dir is None:
        env_cache_dir = os.environ.get("CDEXER_CACHE_DIR", "").strip()
        if env_cache_dir:
            cache_dir = env_cache_dir
    active_manifest = manifest if manifest is not None else _PROVIDER_MANIFEST
    provider_instance = None
    target_url = url
    provider_name: str | None = None
    courses: list[Course] = []
    exporter: BaseExporter | None = None

    try:
        # 1. Validación inicial de URL y Provider
        is_all_providers = bool(provider and provider.casefold() == "all")
        if is_all_providers and target_url:
            logger.error("--provider all cannot be combined with --url.")
            emit_run_summary(
                provider=provider,
                url=target_url,
                courses_extracted=0,
                needs_review_count=0,
                exit_code=1,
                elapsed_seconds=time.perf_counter() - start_time,
            )
            raise typer.Exit(code=1)
        if not target_url and not provider:
            sys.stderr.write("Error: Debe especificar al menos una URL (--url / -u) o un proveedor (--provider / -p).\n")
            emit_run_summary(
                provider=None,
                url=None,
                courses_extracted=0,
                needs_review_count=0,
                exit_code=1,
                elapsed_seconds=0.0,
            )
            raise typer.Exit(code=1)

        # 2. Resolución del proveedor si fue especificado explícitamente
        if provider and not is_all_providers:
            if active_manifest is _PROVIDER_MANIFEST and not allow_disabled:
                provider_instance = get_provider_by_name(provider)
            else:
                provider_instance = get_provider_by_name(
                    provider,
                    active_manifest,
                    allow_disabled=allow_disabled,
                )
            if not provider_instance:
                logger.error(f"No se encontró ningún adaptador registrado con el nombre '{provider}'.")
                emit_run_summary(
                    provider=provider,
                    url=target_url,
                    courses_extracted=0,
                    needs_review_count=0,
                    exit_code=1,
                    elapsed_seconds=time.perf_counter() - start_time,
                )
                raise typer.Exit(code=1)

            provider_name = provider_instance.provider_name
            if not target_url and getattr(provider_instance, "default_url", None):
                target_url = provider_instance.default_url

            if not target_url:
                logger.error(f"El adaptador '{provider_name}' no define una URL por defecto. Especifique --url.")
                emit_run_summary(
                    provider=provider_name,
                    url=None,
                    courses_extracted=0,
                    needs_review_count=0,
                    exit_code=1,
                    elapsed_seconds=time.perf_counter() - start_time,
                )
                raise typer.Exit(code=1)

            logger.info(f"Adaptador forzado: {provider_name} | URL: {target_url}")
        elif is_all_providers:
            provider_name = "all"
            logger.info("Ejecutando todos los proveedores habilitados del manifiesto activo.")
        else:
            # Detección automática por dominio de URL
            assert target_url is not None
            provider_instance = (
                get_provider_for_url(target_url)
                if active_manifest is _PROVIDER_MANIFEST
                else get_provider_for_url(target_url, active_manifest)
            )
            if provider_instance:
                provider_name = provider_instance.provider_name
                logger.info(f"Proveedor detectado automáticamente: {provider_name}")
            else:
                # Si no hay adaptador registrado, verificar si se autorizó explícitamente el BFS
                if not enable_bfs:
                    msg = (
                        f"Error: No existe un adaptador para la URL '{target_url}' y el crawler genérico BFS "
                        "está desactivado por defecto (ARCHITECTURE.md §9). "
                        "Especifique --enable-bfs para permitir el rastreo genérico.\n"
                    )
                    sys.stderr.write(msg)
                    sys.stderr.flush()
                    logger.error(msg.strip())
                    emit_run_summary(
                        provider=None,
                        url=target_url,
                        courses_extracted=0,
                        needs_review_count=0,
                        exit_code=1,
                        elapsed_seconds=time.perf_counter() - start_time,
                    )
                    raise typer.Exit(code=1)
                logger.info("Utilizando crawler genérico BFS (--enable-bfs activo).")

        # 3. Validación de renderizado con Playwright
        if render:
            try:
                import playwright  # noqa: F401
            except ImportError as err:
                logger.error(
                    "El modo render (--render) requiere Playwright instalado. "
                    "Ejecute: uv run playwright install"
                )
                emit_run_summary(
                    provider=provider_name,
                    url=target_url,
                    courses_extracted=0,
                    needs_review_count=0,
                    exit_code=1,
                    elapsed_seconds=time.perf_counter() - start_time,
                )
                raise typer.Exit(code=1) from err

        # 4. Instanciación del exportador
        try:
            exporter = _resolve_exporter(output, format_param)
        except ValueError as err:
            emit_run_summary(
                provider=provider_name,
                url=target_url,
                courses_extracted=0,
                needs_review_count=0,
                exit_code=1,
                elapsed_seconds=time.perf_counter() - start_time,
            )
            raise typer.Exit(code=1) from err
        assert exporter is not None
        if isinstance(exporter, JSONLExporter):
            exporter.full_catalog = (
                limit == 0
                and since is None
                and not (is_all_providers and skip_waf_sensitive)
            )
            exporter.publish_guard = output != "-"
        if since is not None:
            try:
                _parse_since(since)
            except ValueError as err:
                logger.error("%s", err)
                raise typer.Exit(code=1) from err
        if resume:
            if (
                not isinstance(exporter, JSONLExporter)
                or output == "-"
                or not output.casefold().endswith((".jsonl", ".jsonl.gz"))
            ):
                logger.error("--resume requires -f jsonl and a .jsonl or .jsonl.gz file.")
                raise typer.Exit(code=1)
            exporter.resume_path = Path(f"{output}.resume.jsonl")
            exporter.processed_urls = load_resume_records(exporter.resume_path)
            exporter.resume_loaded = True

        # 5. Ejecución del scraping
        logger.info(
            "Iniciando extracción en %s (límite: %s)",
            target_url or "todos los proveedores",
            limit if limit > 0 else "sin límite",
        )

        if is_all_providers:
            if isinstance(exporter, JSONLExporter):
                exporter.provider = "all"
            iterator_options = (
                limit,
                enable_modules,
                skip_waf_sensitive,
                since,
                getattr(exporter, "processed_urls", None),
                cache_dir,
                exporter,
            )
            all_courses = (
                _iter_all_providers(*iterator_options)
                if active_manifest is _PROVIDER_MANIFEST
                else _iter_all_providers(*iterator_options, manifest=active_manifest)
            )
            exporter.export(
                _track_intentional_limit(all_courses, limit, exporter),
                output,
            )
            courses_extracted = exporter.record_count
        elif provider_instance:
            assert target_url is not None
            manifest_id = _manifest_id_for_provider(
                provider or "",
                provider_instance,
                active_manifest,
            )
            exporter.status_source = provider_instance
            if isinstance(exporter, JSONLExporter):
                exporter.provider = manifest_id or provider_name or "all"
            if manifest_id:
                extracted_iter = StrategyRunner(active_manifest).run_streaming(
                    manifest_id,
                    provider_instance,
                    target_url,
                    limit=limit,
                    enable_modules=enable_modules,
                    since=since,
                    skip_urls=getattr(exporter, "processed_urls", None),
                    cache_dir=cache_dir,
                )
            else:
                extracted_iter = provider_instance.scrape(
                    target_url,
                    render=render,
                    limit=limit,
                    enable_modules=enable_modules,
                )
                if limit > 0:
                    extracted_iter = islice(extracted_iter, limit)
            exporter.export(
                _track_intentional_limit(extracted_iter, limit, exporter),
                output,
            )
            courses_extracted = exporter.record_count
        else:
            assert target_url is not None
            extracted = crawl_site(
                target_url,
                max_pages=max_pages,
                render=render,
                limit=limit,
            )
            if isinstance(exporter, JSONLExporter):
                exporter.provider = "all"
            exporter.export(
                _track_intentional_limit(extracted, limit, exporter),
                output,
            )
            courses_extracted = exporter.record_count

        if isinstance(exporter, JSONLExporter):
            elapsed = time.perf_counter() - start_time
            if (
                output != "-"
                and not exporter.allow_incomplete
                and not exporter._enumeration_complete()
            ):
                logger.error("La enumeración quedó incompleta; no se publica el archivo.")
                emit_run_summary(
                    provider=provider_name,
                    url=target_url,
                    courses_extracted=exporter.record_count,
                    needs_review_count=0,
                    exit_code=1,
                    elapsed_seconds=elapsed,
                )
                raise typer.Exit(code=1)
            if courses_extracted == 0:
                logger.warning("No se encontraron registros de cursos válidos en la URL especificada.")
                emit_run_summary(
                    provider=provider_name,
                    url=target_url,
                    courses_extracted=0,
                    needs_review_count=0,
                    exit_code=2,
                    elapsed_seconds=elapsed,
                )
                raise typer.Exit(code=2)
            logger.info("Extracción completada con éxito. %s cursos exportados.", courses_extracted)
            emit_run_summary(
                provider=provider_name,
                url=target_url,
                courses_extracted=courses_extracted,
                needs_review_count=0,
                exit_code=0,
                elapsed_seconds=elapsed,
            )
            raise typer.Exit(code=0)

        elapsed = time.perf_counter() - start_time
        needs_review_count = exporter.needs_review_count

        if (
            output != "-"
            and not exporter.allow_incomplete
            and not exporter.enumeration_is_complete()
        ):
            logger.error("La enumeración quedó incompleta; no se publica el archivo.")
            emit_run_summary(
                provider=provider_name,
                url=target_url,
                courses_extracted=courses_extracted,
                needs_review_count=needs_review_count,
                exit_code=1,
                elapsed_seconds=elapsed,
            )
            raise typer.Exit(code=1)

        # 6. Evaluación de resultados y códigos de salida
        if courses_extracted == 0:
            logger.warning("No se encontraron registros de cursos válidos en la URL especificada.")
            emit_run_summary(
                provider=provider_name,
                url=target_url,
                courses_extracted=0,
                needs_review_count=0,
                exit_code=2,
                elapsed_seconds=elapsed,
            )
            raise typer.Exit(code=2)

        logger.info("Extracción completada con éxito. %s cursos exportados.", courses_extracted)
        emit_run_summary(
            provider=provider_name,
            url=target_url,
            courses_extracted=courses_extracted,
            needs_review_count=needs_review_count,
            exit_code=0,
            elapsed_seconds=elapsed,
        )
        raise typer.Exit(code=0)

    except typer.Exit:
        raise
    except Exception as e:
        elapsed = time.perf_counter() - start_time
        logger.error(f"Error crítico de ejecución: {e}", exc_info=True)
        emit_run_summary(
            provider=provider_name,
            url=target_url,
            courses_extracted=(
                exporter.record_count if exporter is not None else len(courses)
            ),
            needs_review_count=(
                exporter.needs_review_count if exporter is not None else 0
            ),
            exit_code=1,
            elapsed_seconds=elapsed,
        )
        raise typer.Exit(code=1) from e


@app.command("run")
def run_command(
    ctx: typer.Context,
    url: Annotated[
        str | None,
        typer.Option("--url", "-u", help="URL de catálogo o curso; el dominio detecta el proveedor."),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", "-p", help=f"Proveedor: {_provider_choices()}."),
    ] = None,
    output: Annotated[
        str,
        typer.Option(
            "--output",
            "-o",
            help="Archivo CSV/JSON-LD/JSONL o '-' para stdout (JSON-LD por defecto).",
        ),
    ] = "results.csv",
    format_param: Annotated[
        str | None,
        typer.Option(
            "--format",
            "-f",
            help="csv, jsonld o jsonl; si se omite, se infiere y '-' usa jsonld por defecto.",
        ),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", "-l", min=0, help="Máximo de cursos válidos; 0 no limita."),
    ] = 0,
    render: Annotated[
        bool,
        typer.Option("--render", help="Renderizado JavaScript con Playwright; NetAcad siempre lo usa."),
    ] = False,
    enable_bfs: Annotated[
        bool,
        typer.Option("--enable-bfs", help="Activar BFS para sitios sin proveedor; apagado por defecto."),
    ] = False,
    enable_modules: Annotated[
        bool,
        typer.Option("--enable-modules", help="Incluir módulos de Microsoft Learn además de learningPaths."),
    ] = False,
    max_pages: Annotated[
        int,
        typer.Option("--max-pages", help="Máximo de páginas para el rastreador BFS genérico."),
    ] = 100,
    skip_waf_sensitive: Annotated[
        bool,
        typer.Option(
            "--skip-waf-sensitive",
            help="Omitir proveedores sensibles a WAF cuando --provider all.",
        ),
    ] = False,
    resume: Annotated[
        bool,
        typer.Option(
            "--resume",
            help="Reanudar de forma segura una extracción JSONL interrumpida.",
        ),
    ] = False,
    since: Annotated[
        str | None,
        typer.Option("--since", help="Omitir fichas con lastmod anterior a una fecha ISO-8601."),
    ] = None,
    cache_dir: Annotated[
        str | None,
        typer.Option("--cache-dir", help="Directorio opcional para caché persistente de detalles."),
    ] = None,
    providers_file: Annotated[
        Path | None,
        typer.Option("--providers-file", help="Manifiesto providers.yml autoritativo."),
    ] = None,
    allow_disabled: Annotated[
        bool,
        typer.Option("--allow-disabled", help="Permite ejecutar un proveedor marcado como disabled."),
    ] = False,
) -> None:
    """Extrae cursos de los proveedores declarados y exporta CSV, JSON-LD o JSONL."""
    _execute_scrape(
        url=url,
        provider=provider,
        output=output,
        format_param=format_param,
        limit=limit,
        render=render,
        enable_bfs=enable_bfs,
        enable_modules=enable_modules,
        max_pages=max_pages,
        skip_waf_sensitive=skip_waf_sensitive,
        resume=resume,
        since=since,
        cache_dir=cache_dir,
        manifest=_active_manifest(providers_file, ctx),
        allow_disabled=allow_disabled or _context_allows_disabled(ctx),
    )


def _provider_records(
    manifest: dict[str, ProviderDefinition],
) -> list[dict[str, object]]:
    return [
        {
            "id": provider_id,
            "name": definition.name,
            "enabled": definition.enabled,
            "drivers": [strategy.driver for strategy in definition.strategies],
            "strategies": [strategy.driver for strategy in definition.strategies],
            "requires_browser": definition.requires_browser,
            "datacenter_waf_sensitive": definition.datacenter_waf_sensitive,
            "recommended_limit": definition.recommended_limit,
        }
        for provider_id, definition in manifest.items()
    ]


def _write_provider_records(
    manifest: dict[str, ProviderDefinition],
    format_param: str,
) -> None:
    normalized_format = format_param.casefold().strip()
    if normalized_format not in {"table", "json"}:
        sys.stderr.write("Error: --format debe ser 'table' o 'json'.\n")
        raise typer.Exit(code=1)

    records = _provider_records(manifest)
    if normalized_format == "json":
        sys.stdout.write(json.dumps(records, ensure_ascii=False, indent=2) + "\n")
        return

    headers = (
        "id",
        "name",
        "enabled",
        "drivers",
        "requires_browser",
        "datacenter_waf_sensitive",
        "recommended_limit",
    )
    rows: list[tuple[str, ...]] = []
    for provider_id, definition in manifest.items():
        rows.append(
            (
                provider_id,
                definition.name,
                str(definition.enabled).lower(),
                ",".join(strategy.driver for strategy in definition.strategies),
                str(definition.requires_browser).lower(),
                str(definition.datacenter_waf_sensitive).lower(),
                str(definition.recommended_limit),
            )
        )
    widths = [
        max(len(header), *(len(row[index]) for row in rows))
        for index, header in enumerate(headers)
    ]
    sys.stdout.write("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)) + "\n")
    for row in rows:
        sys.stdout.write("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)) + "\n")


def _manifest_target_path(
    path: Path | None,
    context: typer.Context | None = None,
) -> Path:
    if path is not None:
        return path.expanduser().resolve()
    current: Any = context
    while current is not None:
        data = current.obj
        if isinstance(data, dict) and isinstance(data.get("providers_file"), Path):
            return data["providers_file"]
        current = current.parent
    configured = os.environ.get("CDEXER_PROVIDERS_FILE", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parent / "mappings" / "providers.yml"


def _write_manifest_atomically(path: Path, document: dict[str, Any]) -> None:
    if not path.parent.is_dir():
        raise FileNotFoundError(f"Manifest directory does not exist: {path.parent}")
    rendered = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    validate_provider_manifest_data(yaml.safe_load(rendered))
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".part",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(rendered)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
        clear_provider_manifest_cache()
    except BaseException:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                logger.exception("Could not remove temporary manifest %s", temporary_path)
        raise


def _load_manifest_document(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or not isinstance(loaded.get("providers"), list):
        raise ValueError("providers.yml must contain a 'providers' list")
    return loaded


def _command_manifest(
    path: Path | None,
    context: typer.Context,
) -> tuple[Path, dict[str, ProviderDefinition]]:
    target = _manifest_target_path(path, context)
    return target, load_provider_manifest(target)


providers_app = typer.Typer(
    invoke_without_command=True,
    no_args_is_help=False,
    add_completion=False,
)


@providers_app.callback()
def providers_callback(
    ctx: typer.Context,
    format_param: Annotated[
        str,
        typer.Option("--format", help="Formato de salida: table o json."),
    ] = "table",
    providers_file: Annotated[
        Path | None,
        typer.Option("--providers-file", help="Manifiesto providers.yml autoritativo."),
    ] = None,
) -> None:
    """Gestiona el manifiesto activo; sin subcomando conserva la lista clásica."""
    target = _manifest_target_path(providers_file, ctx)
    ctx.obj = {"providers_file": target, "manifest": load_provider_manifest(target)}
    if ctx.invoked_subcommand is None:
        _write_provider_records(ctx.obj["manifest"], format_param)


@providers_app.command("list")
def providers_list_command(
    ctx: typer.Context,
    providers_file: Annotated[
        Path | None,
        typer.Option("--providers-file", help="Manifiesto providers.yml autoritativo."),
    ] = None,
    format_param: Annotated[
        str,
        typer.Option("--format", help="Formato de salida: table o json."),
    ] = "table",
) -> None:
    """Lista los proveedores declarados y su estado."""
    _, manifest = _command_manifest(providers_file, ctx)
    _write_provider_records(manifest, format_param)


@providers_app.command("validate")
def providers_validate_command(
    ctx: typer.Context,
    providers_file: Annotated[
        Path | None,
        typer.Option("--providers-file", help="Manifiesto providers.yml autoritativo."),
    ] = None,
    format_param: Annotated[
        str,
        typer.Option("--format", help="Formato de salida: table o json."),
    ] = "table",
) -> None:
    """Valida el esquema y los conflictos del manifiesto sin acceder a la red."""
    try:
        target, manifest = _command_manifest(providers_file, ctx)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        sys.stderr.write(f"Manifest validation failed: {exc}\n")
        raise typer.Exit(code=1) from exc
    normalized_format = format_param.casefold().strip()
    if normalized_format == "json":
        sys.stdout.write(
            json.dumps(
                {"valid": True, "path": str(target), "provider_count": len(manifest)},
                ensure_ascii=False,
                sort_keys=True,
            )
            + "\n"
        )
    elif normalized_format == "table":
        sys.stdout.write(f"Valid: {len(manifest)} providers ({target})\n")
    else:
        sys.stderr.write("Error: --format debe ser 'table' o 'json'.\n")
        raise typer.Exit(code=1)


@providers_app.command("set")
def providers_set_command(
    ctx: typer.Context,
    from_json: Annotated[
        str,
        typer.Option("--from-json", help="Archivo JSON de proveedor o '-' para stdin."),
    ],
    providers_file: Annotated[
        Path | None,
        typer.Option("--providers-file", help="Manifiesto destino."),
    ] = None,
) -> None:
    """Añade o actualiza un proveedor y escribe el manifiesto atómicamente."""
    target = _manifest_target_path(providers_file, ctx)
    try:
        raw_json = sys.stdin.read() if from_json == "-" else Path(from_json).read_text(encoding="utf-8")
        try:
            new_value = json.loads(raw_json)
        except json.JSONDecodeError:
            new_value = yaml.safe_load(raw_json)
        if isinstance(new_value, dict) and isinstance(new_value.get("suggested_provider"), dict):
            new_provider = new_value["suggested_provider"]
        elif isinstance(new_value, dict) and isinstance(new_value.get("providers"), list):
            entries = new_value["providers"]
            if len(entries) != 1:
                raise ValueError("--from-json must contain exactly one provider")
            new_provider = entries[0]
        else:
            new_provider = new_value
        if not isinstance(new_provider, dict) or not isinstance(new_provider.get("id"), str):
            raise ValueError("--from-json must contain a provider object with an id")
        document = _load_manifest_document(target)
        providers = document["providers"]
        replaced = False
        for index, existing in enumerate(providers):
            if isinstance(existing, dict) and existing.get("id") == new_provider["id"]:
                providers[index] = new_provider
                replaced = True
                break
        if not replaced:
            providers.append(new_provider)
        _write_manifest_atomically(target, document)
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        sys.stderr.write(f"Could not set provider: {exc}\n")
        raise typer.Exit(code=1) from exc
    sys.stdout.write(f"{'Updated' if replaced else 'Added'} provider {new_provider['id']}\n")


@providers_app.command("remove")
def providers_remove_command(
    ctx: typer.Context,
    provider_id: str,
    providers_file: Annotated[
        Path | None,
        typer.Option("--providers-file", help="Manifiesto destino."),
    ] = None,
) -> None:
    """Elimina un proveedor y escribe el manifiesto atómicamente."""
    target = _manifest_target_path(providers_file, ctx)
    try:
        document = _load_manifest_document(target)
        providers = document["providers"]
        remaining = [
            item
            for item in providers
            if not (isinstance(item, dict) and item.get("id") == provider_id)
        ]
        if len(remaining) == len(providers):
            raise ValueError(f"Provider not found: {provider_id}")
        document["providers"] = remaining
        _write_manifest_atomically(target, document)
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        sys.stderr.write(f"Could not remove provider: {exc}\n")
        raise typer.Exit(code=1) from exc
    sys.stdout.write(f"Removed provider {provider_id}\n")


app.add_typer(providers_app, name="providers")


@app.command("probe")
def probe_command(
    seed_url: str,
    provider_id: Annotated[
        str | None,
        typer.Option("--id", help="ID de proveedor sugerido."),
    ] = None,
    provider_name: Annotated[
        str | None,
        typer.Option("--name", help="Nombre de proveedor sugerido."),
    ] = None,
    sample_size: Annotated[
        int,
        typer.Option("--sample-size", min=1, max=8, help="Máximo de fichas de muestra."),
    ] = 4,
    try_browser: Annotated[
        bool,
        typer.Option(
            "--try-browser/--no-try-browser",
            help="Renderizar contenido HTTP 2xx insuficiente; no reintenta desafíos WAF.",
        ),
    ] = False,
    format_param: Annotated[
        str,
        typer.Option("--format", help="Formato de salida: table o json."),
    ] = "table",
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Alias de --format json."),
    ] = False,
) -> None:
    """Sondea una URL pública con presupuestos acotados y sugiere un perfil YAML."""
    normalized_format = "json" if json_output else format_param.casefold().strip()
    if normalized_format not in {"table", "json"}:
        sys.stderr.write("Error: --format debe ser 'table' o 'json'.\n")
        raise typer.Exit(code=1)
    try:
        result = probe_site(
            seed_url,
            provider_id=provider_id,
            provider_name=provider_name,
            sample_size=sample_size,
            try_browser=try_browser,
        )
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"Probe failed: {exc}\n")
        raise typer.Exit(code=1) from exc

    if normalized_format == "json":
        sys.stdout.write(
            json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n"
        )
        return

    sys.stdout.write(f"Probe compatible: {str(result['compatible']).lower()}\n")
    sys.stdout.write(f"Score: {result.get('score', 0)}/100\n")
    sys.stdout.write(f"Final URL: {result.get('final_url', seed_url)}\n")
    sys.stdout.write(f"Diagnostic: {result.get('diagnostic_reason', 'unknown')}\n")
    sys.stdout.write(
        f"Requests: {result.get('requests_used', 0)} | "
        f"WAF: {str(result['waf']['waf_detected']).lower()}\n"
    )
    cdn_detected = result.get("cdn_detected", [])
    sys.stdout.write(f"CDN: {', '.join(cdn_detected) if cdn_detected else 'none detected'}\n")
    provider_match = result.get("existing_provider_match")
    if provider_match:
        sys.stdout.write(
            "Existing provider: "
            f"{provider_match['id']} ({provider_match['name']})\n"
        )
    for strategy in result["strategies_evaluated"]:
        sys.stdout.write(
            f"{strategy['transport']}/{strategy['parser']}: "
            f"{strategy['score']}/100 ({strategy['sample_count']} samples)\n"
        )
    if result["sample_courses"]:
        sys.stdout.write("\nSample courses:\n")
        for course in result["sample_courses"]:
            sys.stdout.write(f"- {course.get('name', 'Unknown')}: {course.get('url', '')}\n")
    suggested = result.get("suggested_provider")
    if suggested:
        sys.stdout.write("\nSuggested provider YAML:\n")
        sys.stdout.write(yaml.safe_dump(suggested, allow_unicode=True, sort_keys=False))


@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            help="Mostrar la versión y salir.",
            callback=_show_version,
            is_eager=True,
        ),
    ] = False,
    url: Annotated[
        str | None,
        typer.Option("--url", "-u", help="URL de catálogo o curso; el dominio detecta el proveedor."),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", "-p", help=f"Proveedor: {_provider_choices()}."),
    ] = None,
    output: Annotated[
        str,
        typer.Option(
            "--output",
            "-o",
            help="Archivo CSV/JSON-LD/JSONL o '-' para stdout (JSON-LD por defecto).",
        ),
    ] = "results.csv",
    format_param: Annotated[
        str | None,
        typer.Option(
            "--format",
            "-f",
            help="csv, jsonld o jsonl; si se omite, se infiere y '-' usa jsonld por defecto.",
        ),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", "-l", min=0, help="Máximo de cursos válidos; 0 no limita."),
    ] = 0,
    render: Annotated[
        bool,
        typer.Option("--render", help="Renderizado JavaScript con Playwright; NetAcad siempre lo usa."),
    ] = False,
    enable_bfs: Annotated[
        bool,
        typer.Option("--enable-bfs", help="Activar BFS para sitios sin proveedor; apagado por defecto."),
    ] = False,
    enable_modules: Annotated[
        bool,
        typer.Option("--enable-modules", help="Incluir módulos de Microsoft Learn además de learningPaths."),
    ] = False,
    max_pages: Annotated[
        int,
        typer.Option("--max-pages", help="Máximo de páginas para el rastreador BFS genérico."),
    ] = 100,
    skip_waf_sensitive: Annotated[
        bool,
        typer.Option(
            "--skip-waf-sensitive",
            help="Omitir proveedores sensibles a WAF cuando --provider all.",
        ),
    ] = False,
    resume: Annotated[
        bool,
        typer.Option(
            "--resume",
            help="Reanudar de forma segura una extracción JSONL interrumpida.",
        ),
    ] = False,
    since: Annotated[
        str | None,
        typer.Option("--since", help="Omitir fichas con lastmod anterior a una fecha ISO-8601."),
    ] = None,
    cache_dir: Annotated[
        str | None,
        typer.Option("--cache-dir", help="Directorio opcional para caché persistente de detalles."),
    ] = None,
    providers_file: Annotated[
        Path | None,
        typer.Option("--providers-file", help="Manifiesto providers.yml autoritativo."),
    ] = None,
    allow_disabled: Annotated[
        bool,
        typer.Option("--allow-disabled", help="Permite ejecutar un proveedor marcado como disabled."),
    ] = False,
) -> None:
    """Punto de entrada general de cdexer."""
    del version
    active_path = _manifest_target_path(providers_file, ctx)
    active_manifest = (
        _PROVIDER_MANIFEST
        if providers_file is None
        and not os.environ.get("CDEXER_PROVIDERS_FILE", "").strip()
        else load_provider_manifest(active_path)
    )
    ctx.obj = {
        "manifest": active_manifest,
        "providers_file": active_path,
        "allow_disabled": allow_disabled,
    }
    if ctx.invoked_subcommand is None:
        if url or provider:
            _execute_scrape(
                url=url,
                provider=provider,
                output=output,
                format_param=format_param,
                limit=limit,
                render=render,
                enable_bfs=enable_bfs,
                enable_modules=enable_modules,
                max_pages=max_pages,
                skip_waf_sensitive=skip_waf_sensitive,
                resume=resume,
                since=since,
                cache_dir=cache_dir,
                manifest=active_manifest,
                allow_disabled=allow_disabled,
            )
        else:
            sys.stderr.write(
                "Error: Debe especificar al menos una URL (--url / -u) o un proveedor (--provider / -p). "
                "Use --help para ver las opciones disponibles.\n"
            )
            emit_run_summary(
                provider=None,
                url=None,
                courses_extracted=0,
                needs_review_count=0,
                exit_code=1,
                elapsed_seconds=0.0,
            )
            raise typer.Exit(code=1)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    try:
        rc = app(standalone_mode=False)
        sys.exit(rc if isinstance(rc, int) else 0)
    except click.exceptions.Exit as exc:
        sys.exit(exc.exit_code)
    except click.ClickException as exc:
        sys.stderr.write(f"Error de CLI: {exc.format_message()}\n")
        emit_run_summary(
            provider=None,
            url=None,
            courses_extracted=0,
            needs_review_count=0,
            exit_code=1,
            elapsed_seconds=0.0,
        )
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Error inesperado: {exc}", exc_info=True)
        emit_run_summary(
            provider=None,
            url=None,
            courses_extracted=0,
            needs_review_count=0,
            exit_code=1,
            elapsed_seconds=0.0,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
