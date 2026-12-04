"""Streaming JSONL batches with integrity metadata for Cursodex."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import sys
import uuid
from collections.abc import Iterable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from config import SCHEMA_VERSION
from exporters.base import BaseExporter
from exporters.jsonld_exporter import course_to_omeka_jsonld
from schemas.models import Course
from utils.logger import get_logger

logger = get_logger(__name__)
_FOOTER_KEY = "_cursodex_batch_eof"


def _read_stream(path: Path) -> Any:
    with path.open("rb") as stream:
        magic = stream.read(2)
    if path.suffix.casefold() == ".gz" or magic == b"\x1f\x8b":
        return gzip.open(path, "rb")
    return path.open("rb")


def verify_jsonl_batch(path: Path) -> dict[str, Any]:
    """Validate a complete JSONL batch and return its footer."""
    digest = hashlib.sha256()
    footer: dict[str, Any] | None = None
    records = 0
    try:
        with _read_stream(path) as stream:
            for line_number, raw_line in enumerate(stream, start=1):
                if not raw_line.endswith(b"\n"):
                    raise ValueError(f"JSONL line {line_number} is not LF-terminated")
                if raw_line in {b"\n", b"\r\n"} or raw_line.endswith(b"\r\n"):
                    raise ValueError(f"JSONL line {line_number} is empty or uses CRLF")
                try:
                    value = json.loads(raw_line)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError(f"Invalid JSON on line {line_number}") from exc
                if not isinstance(value, dict):
                    raise ValueError(f"JSONL line {line_number} must contain an object")
                if _FOOTER_KEY in value:
                    if footer is not None:
                        raise ValueError("JSONL batch contains multiple footer records")
                    if raw_line[-1:] != b"\n":
                        raise ValueError("JSONL footer is not LF-terminated")
                    footer = value
                    if stream.read(1):
                        raise ValueError("JSONL footer is not the final record")
                    break
                if footer is not None:
                    raise ValueError("JSONL course record appears after the footer")
                digest.update(raw_line)
                records += 1
    except (OSError, EOFError) as exc:
        raise ValueError(f"Could not read complete JSONL batch: {exc}") from exc

    if footer is None or footer.get(_FOOTER_KEY) is not True:
        raise ValueError("JSONL batch footer is missing or invalid")
    if footer.get("record_count") != records:
        raise ValueError("JSONL footer record_count does not match the batch")
    if footer.get("sha256") != digest.hexdigest():
        raise ValueError("JSONL footer sha256 does not match the batch")
    if footer.get("enumeration_complete") is not True:
        raise ValueError("JSONL batch enumeration is incomplete")
    if "full_catalog" in footer:
        if not isinstance(footer["full_catalog"], bool):
            raise ValueError("JSONL footer full_catalog must be a boolean")
        if footer["full_catalog"] and footer["enumeration_complete"] is not True:
            raise ValueError("A full_catalog batch must have complete enumeration")
    return footer


def load_resume_records(path: Path) -> set[str]:
    """Keep complete JSON objects in a flat staging file and return known course URLs."""
    if not path.exists():
        return set()
    processed: set[str] = set()
    valid_end = 0
    with path.open("r+b") as stream:
        while True:
            line = stream.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                break
            try:
                record = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                break
            if not isinstance(record, dict) or _FOOTER_KEY in record:
                break
            meta = record.get("_cursodex_meta")
            if isinstance(meta, dict) and isinstance(meta.get("canonical_url"), str):
                processed.add(meta["canonical_url"])
            valid_end = stream.tell()
        stream.truncate(valid_end)
    return processed


class JSONLExporter(BaseExporter):
    """Write one compact Omeka JSON-LD object per line and an integrity footer."""

    def __init__(
        self,
        *,
        provider: str = "all",
        url_error_count: int = 0,
        enumeration_complete: bool = True,
        resume_path: Path | None = None,
        full_catalog: bool = False,
    ) -> None:
        super().__init__()
        self.provider = provider
        self.url_error_count = url_error_count
        self.enumeration_complete = enumeration_complete
        self.record_count = 0
        self.resume_path = resume_path
        self.full_catalog = full_catalog
        self.publish_guard = False
        self.processed_urls: set[str] = set()
        self.resume_loaded = False
        self.status_source: object | None = None

    def export(self, courses: Iterable[Course], destination: str) -> None:
        if destination == "-":
            output = getattr(sys.stdout, "buffer", sys.stdout)
            self._write_batch(courses, output)
            sys.stdout.flush()
            return

        output = Path(destination)
        part = Path(f"{output}.part")
        if self.resume_path is not None:
            self._export_resumed(courses, output, part)
            return
        try:
            with part.open("wb") as raw:
                if output.name.casefold().endswith(".gz"):
                    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
                        self._write_batch(courses, compressed)
                else:
                    self._write_batch(courses, raw)
                raw.flush()
                os.fsync(raw.fileno())
            if self._suppress_publish(part):
                return
            verify_jsonl_batch(part)
            os.replace(part, output)
        except BaseException:
            _cleanup_part(part)
            raise
        logger.info("Exported JSONL batch to %s", output)

    def _export_resumed(
        self,
        courses: Iterable[Course],
        output: Path,
        part: Path,
    ) -> None:
        try:
            self._write_resumed(courses, output, part)
        except BaseException:
            _cleanup_part(part)
            raise

    def _write_resumed(
        self,
        courses: Iterable[Course],
        output: Path,
        part: Path,
    ) -> None:
        assert self.resume_path is not None
        if not self.resume_loaded:
            self.processed_urls = load_resume_records(self.resume_path)
            self.resume_loaded = True
        with self.resume_path.open("ab") as staging:
            for course in courses:
                if course.canonical_url in self.processed_urls:
                    continue
                line = (
                    json.dumps(
                        course_to_omeka_jsonld(course),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                ).encode("utf-8")
                staging.write(line)
                staging.flush()
                self.processed_urls.add(course.canonical_url)

        digest = hashlib.sha256()
        count = 0
        with ExitStack() as stack:
            raw = stack.enter_context(part.open("wb"))
            compressed = output.name.casefold().endswith(".gz")
            target: Any = raw
            if compressed:
                target = stack.enter_context(
                    gzip.GzipFile(fileobj=raw, mode="wb", mtime=0)
                )
            with self.resume_path.open("rb") as staging:
                for line in staging:
                    target.write(line)
                    digest.update(line)
                    count += 1
            target.write(self._footer_line(digest, count))
            if compressed:
                target.close()
            raw.flush()
            os.fsync(raw.fileno())
        self.record_count = count
        if self._suppress_publish(part):
            return
        verify_jsonl_batch(part)
        os.replace(part, output)
        self.resume_path.unlink(missing_ok=True)
        logger.info("Resumed JSONL batch published to %s", output)

    def _write_batch(
        self,
        courses: Iterable[Course],
        stream: Any,
    ) -> None:
        digest = hashlib.sha256()
        count = 0
        seen_urls: set[str] = set()
        for course in courses:
            if course.canonical_url in seen_urls:
                continue
            seen_urls.add(course.canonical_url)
            encoded = (
                json.dumps(
                    course_to_omeka_jsonld(course),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")
            _write_bytes(stream, encoded)
            digest.update(encoded)
            count += 1

        footer_line = self._footer_line(digest, count)
        _write_bytes(stream, footer_line)
        stream.flush()

    def _footer_line(self, digest: Any, count: int) -> bytes:
        status_source = self.status_source
        url_error_count = (
            int(getattr(status_source, "url_error_count", self.url_error_count))
            if status_source is not None
            else self.url_error_count
        )
        enumeration_complete = (
            bool(
                getattr(
                    status_source,
                    "enumeration_complete",
                    self.enumeration_complete,
                )
            )
            if status_source is not None
            else self.enumeration_complete
        )
        footer = {
            _FOOTER_KEY: True,
            "schema_version": SCHEMA_VERSION,
            "provider": self.provider,
            "run_id": str(uuid.uuid4()),
            "record_count": count,
            "url_error_count": url_error_count,
            "sha256": digest.hexdigest(),
            "enumeration_complete": enumeration_complete,
            "full_catalog": self.full_catalog and enumeration_complete,
        }
        self.record_count = count
        return (
            json.dumps(footer, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")

    def _enumeration_complete(self) -> bool:
        if self.status_source is None:
            return self.enumeration_complete
        return bool(
            getattr(
                self.status_source,
                "enumeration_complete",
                self.enumeration_complete,
            )
        )

    def _suppress_publish(self, part: Path) -> bool:
        if not self.publish_guard:
            return False
        if self.record_count == 0 or not self._enumeration_complete():
            part.unlink(missing_ok=True)
            return True
        return False


def _write_bytes(stream: Any, value: bytes) -> None:
    if isinstance(stream, (io.TextIOBase, io.StringIO)):
        stream.write(value.decode("utf-8"))
    else:
        stream.write(value)


def _cleanup_part(part: Path) -> None:
    try:
        part.unlink(missing_ok=True)
    except OSError as cleanup_error:
        logger.error("Could not remove temporary output %s: %s", part, cleanup_error)
