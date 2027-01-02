from __future__ import annotations

import sqlite3
import threading
import time
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HTTP_CACHE_MAX_AGE_SECONDS = 30 * 24 * 3600
DEFAULT_HTTP_CACHE_MAX_ENTRIES = 20_000


@dataclass(frozen=True, slots=True)
class ConditionalCacheEntry:
    url: str
    final_url: str
    etag: str | None
    last_modified: str | None
    body: str
    stored_at: float

    def conditional_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.etag:
            headers["If-None-Match"] = self.etag
        if self.last_modified:
            headers["If-Modified-Since"] = self.last_modified
        return headers


class ConditionalHttpCache:
    """Thread-safe SQLite WAL conditional HTTP cache storing zlib-compressed HTML."""

    def __init__(
        self,
        db_path: Path,
        *,
        max_age_seconds: float = DEFAULT_HTTP_CACHE_MAX_AGE_SECONDS,
        fresh_ttl_seconds: float = 0.0,
        max_entries: int = DEFAULT_HTTP_CACHE_MAX_ENTRIES,
    ) -> None:
        self._db_path = db_path
        self._max_age_seconds = max(1.0, float(max_age_seconds))
        self._fresh_ttl_seconds = max(0.0, float(fresh_ttl_seconds))
        self._max_entries = max(100, int(max_entries))
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._writes_since_prune = 0
        self._stats: dict[str, int] = {
            "hits_fresh": 0,
            "revalidated_304": 0,
            "misses": 0,
            "stores": 0,
        }
        self._open()

    def _open(self) -> None:
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self._db_path),
                timeout=15.0,
                check_same_thread=False,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS http_entries (
                    url TEXT PRIMARY KEY,
                    final_url TEXT NOT NULL,
                    etag TEXT,
                    last_modified TEXT,
                    body_zlib BLOB NOT NULL,
                    stored_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_http_entries_stored_at "
                "ON http_entries(stored_at)"
            )
            conn.commit()
            self._conn = conn
        except (OSError, sqlite3.Error):
            self._conn = None

    def __enter__(self) -> ConditionalHttpCache:
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            conn = self._conn
            self._conn = None
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)

    def is_fresh(self, entry: ConditionalCacheEntry) -> bool:
        if self._fresh_ttl_seconds <= 0.0:
            return False
        return (time.time() - entry.stored_at) <= self._fresh_ttl_seconds

    def get_entry(self, url: str) -> ConditionalCacheEntry | None:
        if not url:
            return None
        now = time.time()
        with self._lock:
            if self._conn is None:
                return None
            try:
                row = self._conn.execute(
                    "SELECT final_url, etag, last_modified, body_zlib, stored_at "
                    "FROM http_entries WHERE url = ?",
                    (url,),
                ).fetchone()
            except sqlite3.Error:
                return None
            if row is None:
                self._stats["misses"] += 1
                return None
            final_url, etag, last_modified, body_zlib, stored_at = row
            age = now - float(stored_at)
            if age > self._max_age_seconds:
                try:
                    self._conn.execute(
                        "DELETE FROM http_entries WHERE url = ?",
                        (url,),
                    )
                    self._conn.commit()
                except sqlite3.Error:
                    pass
                self._stats["misses"] += 1
                return None
            try:
                text = zlib.decompress(bytes(body_zlib)).decode("utf-8")
            except (zlib.error, UnicodeDecodeError):
                self._stats["misses"] += 1
                return None
            entry = ConditionalCacheEntry(
                url=url,
                final_url=str(final_url),
                etag=str(etag) if isinstance(etag, str) and etag else None,
                last_modified=(
                    str(last_modified)
                    if isinstance(last_modified, str) and last_modified
                    else None
                ),
                body=text,
                stored_at=float(stored_at),
            )
            if self._fresh_ttl_seconds > 0.0 and age <= self._fresh_ttl_seconds:
                self._stats["hits_fresh"] += 1
            return entry

    def touch(self, url: str, *, also_url: str | None = None) -> None:
        now = time.time()
        with self._lock:
            self._stats["revalidated_304"] += 1
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    "UPDATE http_entries SET stored_at = ? WHERE url = ?",
                    (now, url),
                )
                if also_url and also_url != url:
                    self._conn.execute(
                        "UPDATE http_entries SET stored_at = ? WHERE url = ?",
                        (now, also_url),
                    )
                self._conn.commit()
            except sqlite3.Error:
                pass

    def put_response(
        self,
        url: str,
        *,
        final_url: str,
        headers: Mapping[str, str],
        body: str,
    ) -> None:
        if not url or not body:
            return
        etag: str | None = None
        last_modified: str | None = None
        for k, v in headers.items():
            kl = k.casefold()
            if kl == "etag" and v.strip():
                etag = v.strip()
            elif kl == "last-modified" and v.strip():
                last_modified = v.strip()
        if etag is None and last_modified is None and self._fresh_ttl_seconds <= 0.0:
            return
        compressed = zlib.compress(body.encode("utf-8"), level=3)
        eff_final = final_url or url
        now = time.time()
        keys = [url] if eff_final == url else [url, eff_final]
        with self._lock:
            if self._conn is None:
                return
            try:
                for key_u in keys:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO http_entries
                            (url, final_url, etag, last_modified, body_zlib, stored_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (key_u, eff_final, etag, last_modified, compressed, now),
                    )
                self._writes_since_prune += len(keys)
                if self._writes_since_prune >= 200:
                    self._writes_since_prune = 0
                    self._conn.execute(
                        """
                        DELETE FROM http_entries
                        WHERE url NOT IN (
                            SELECT url FROM http_entries
                            ORDER BY stored_at DESC
                            LIMIT ?
                        )
                        """,
                        (self._max_entries,),
                    )
                self._conn.commit()
                self._stats["stores"] += 1
            except sqlite3.Error:
                pass
