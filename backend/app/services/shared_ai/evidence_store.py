"""Persistent, bounded SQLite store for reusable shared detection evidence."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from threading import RLock
from pathlib import Path
from typing import Any


class SharedDetectionEvidenceStore:
    def __init__(self, db_path: str | Path | None = None, *,
                 max_rows: int = 100_000, max_bytes: int | None = None,
                 ttl_seconds: int = 30 * 86400,
                 maintenance_interval_seconds: float = 300.0,
                 maintenance_write_interval: int = 512):
        self._explicit_path = Path(db_path).expanduser() if db_path else None
        try:
            configured_mb = int(os.getenv("DVP_SHARED_AI_EVIDENCE_MAX_MB", "256") or 256)
        except (TypeError, ValueError):
            configured_mb = 256
        self.max_rows = max(1000, int(max_rows))
        self.max_bytes = max(16 * 1024 * 1024, int(max_bytes if max_bytes is not None else configured_mb * 1024 * 1024))
        self.ttl_seconds = max(3600, int(ttl_seconds))
        self._schema_lock = RLock()
        self._schema_paths: set[str] = set()
        self._maintenance_lock = RLock()
        self._maintenance_interval_seconds = max(30.0, float(maintenance_interval_seconds))
        self._maintenance_write_interval = max(1, int(maintenance_write_interval))
        self._writes_since_maintenance = 0
        self._last_maintenance_at = -1e12
        self._maintenance_runs = 0
        self._last_maintenance_seconds = 0.0
        self._stats_cache_at = -1e12
        self._stats_cache = None

    @property
    def db_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        override = os.getenv("DVP_SHARED_AI_EVIDENCE_DB")
        if override:
            return Path(override).expanduser()
        from ...core.config import paths
        return paths.data / "intelligence" / "shared_ai" / "detection_evidence.sqlite3"

    def _connect(self):
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(path), timeout=15.0)
        connection.execute("PRAGMA busy_timeout=15000")
        cache_key = str(path.resolve())
        with self._schema_lock:
            if cache_key not in self._schema_paths:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=NORMAL")
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS detection_evidence (
                        cache_key TEXT PRIMARY KEY,
                        payload_json TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        last_access REAL NOT NULL
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS inference_leases (
                        cache_key TEXT PRIMARY KEY,
                        owner_token TEXT NOT NULL,
                        lease_until REAL NOT NULL
                    )
                """)
                connection.execute("CREATE INDEX IF NOT EXISTS idx_detection_evidence_created ON detection_evidence(created_at)")
                connection.execute("CREATE INDEX IF NOT EXISTS idx_detection_evidence_lru ON detection_evidence(last_access)")
                connection.commit()
                self._schema_paths.add(cache_key)
        return connection

    @contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def get(self, cache_key: str) -> list[dict] | None:
        now = time.time()
        with self._connection() as connection:
            row = connection.execute(
                "SELECT payload_json FROM detection_evidence WHERE cache_key=? AND created_at>=?",
                (str(cache_key), now - self.ttl_seconds),
            ).fetchone()
            if not row:
                return None
            connection.execute(
                "UPDATE detection_evidence SET last_access=? WHERE cache_key=?",
                (now, str(cache_key)),
            )
        try:
            payload = json.loads(row[0])
            return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else None
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    def _maintenance_due(self) -> bool:
        now = time.monotonic()
        with self._maintenance_lock:
            self._writes_since_maintenance += 1
            self._stats_cache = None
            due = (self._writes_since_maintenance >= self._maintenance_write_interval
                   or now - self._last_maintenance_at >= self._maintenance_interval_seconds)
            if due:
                self._writes_since_maintenance = 0
                self._last_maintenance_at = now
            return due

    def _prune(self, connection, now: float) -> None:
        """Bound persistent evidence periodically, not with a full-table scan per frame."""
        started = time.perf_counter()
        connection.execute("DELETE FROM detection_evidence WHERE created_at < ?",
                           (now - self.ttl_seconds,))
        count, total_bytes = connection.execute(
            "SELECT COUNT(*),COALESCE(SUM(length(payload_json)),0) FROM detection_evidence"
        ).fetchone()
        if count > self.max_rows or total_bytes > self.max_bytes:
            rows = connection.execute(
                "SELECT cache_key,length(payload_json) FROM detection_evidence ORDER BY last_access ASC"
            ).fetchall()
            for key, payload_bytes in rows:
                if count <= self.max_rows and total_bytes <= self.max_bytes:
                    break
                connection.execute("DELETE FROM detection_evidence WHERE cache_key=?", (key,))
                count -= 1
                total_bytes -= int(payload_bytes or 0)
        elapsed = time.perf_counter() - started
        with self._maintenance_lock:
            self._maintenance_runs += 1
            self._last_maintenance_seconds = round(elapsed, 6)

    def put(self, cache_key: str, detections: list[dict]) -> None:
        now = time.time()
        payload = json.dumps(detections, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        with self._connection() as connection:
            connection.execute(
                """INSERT INTO detection_evidence(cache_key,payload_json,created_at,last_access)
                   VALUES(?,?,?,?)
                   ON CONFLICT(cache_key) DO UPDATE SET
                   payload_json=excluded.payload_json, created_at=excluded.created_at,
                   last_access=excluded.last_access""",
                (str(cache_key), payload, now, now),
            )
            if self._maintenance_due():
                self._prune(connection, now)

    def acquire_lease(self, cache_key: str, *, lease_seconds: float = 120.0,
                      wait_seconds: float = 15.0) -> tuple[str, str | None, list[dict] | None]:
        """Atomically check cached evidence and claim an inference lease.

        The previous path opened/committed a separate connection for ``get()``
        before opening another transaction for the lease. This combines both
        checks into one short SQLite transaction per attempt.
        """
        token = uuid.uuid4().hex
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        cache_key = str(cache_key)
        while True:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                now = time.time()
                cached_row = connection.execute(
                    "SELECT payload_json FROM detection_evidence WHERE cache_key=? AND created_at>=?",
                    (cache_key, now - self.ttl_seconds),
                ).fetchone()
                if cached_row:
                    try:
                        payload = json.loads(cached_row[0])
                        safe = [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else None
                    except (TypeError, ValueError, json.JSONDecodeError):
                        safe = None
                    if safe is not None:
                        connection.execute(
                            "UPDATE detection_evidence SET last_access=? WHERE cache_key=?",
                            (now, cache_key),
                        )
                        connection.commit()
                        return "cached", None, safe
                    # Corrupt/legacy payload is a cache miss, not evidence. Remove
                    # it inside the same claim transaction before acquiring a lease.
                    connection.execute("DELETE FROM detection_evidence WHERE cache_key=?", (cache_key,))

                row = connection.execute(
                    "SELECT owner_token, lease_until FROM inference_leases WHERE cache_key=?",
                    (cache_key,),
                ).fetchone()
                if row is None or float(row[1]) <= now:
                    connection.execute(
                        """INSERT INTO inference_leases(cache_key,owner_token,lease_until)
                           VALUES(?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
                           owner_token=excluded.owner_token, lease_until=excluded.lease_until""",
                        (cache_key, token, now + max(5.0, float(lease_seconds))),
                    )
                    connection.commit()
                    return "owner", token, None
                connection.commit()
            finally:
                connection.close()
            if time.monotonic() >= deadline:
                return "timeout", None, None
            time.sleep(0.5)

    def put_and_release(self, cache_key: str, detections: list[dict],
                        owner_token: str | None = None) -> None:
        """Persist inference output and release its lease in one short transaction.

        Table-wide TTL/size accounting is deliberately amortized. Running COUNT +
        SUM + LRU scans for every sampled frame made inference cost grow with the
        number of cached frames, eventually turning the evidence cache into a queue
        bottleneck. The cache remains bounded and is pruned every N writes or 60s.
        """
        now = time.time()
        payload = json.dumps(detections, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """INSERT INTO detection_evidence(cache_key,payload_json,created_at,last_access)
                   VALUES(?,?,?,?)
                   ON CONFLICT(cache_key) DO UPDATE SET
                   payload_json=excluded.payload_json, created_at=excluded.created_at,
                   last_access=excluded.last_access""",
                (str(cache_key), payload, now, now),
            )
            if owner_token:
                connection.execute(
                    "DELETE FROM inference_leases WHERE cache_key=? AND owner_token=?",
                    (str(cache_key), str(owner_token)),
                )
            if self._maintenance_due():
                self._prune(connection, now)

    def stats(self) -> dict[str, int | float]:
        now = time.monotonic()
        with self._maintenance_lock:
            if self._stats_cache is not None and now - self._stats_cache_at < 10.0:
                return dict(self._stats_cache)
        with self._connection() as connection:
            count, size = connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(length(payload_json)),0) FROM detection_evidence"
            ).fetchone()
        with self._maintenance_lock:
            maintenance = {"maintenance_runs": self._maintenance_runs,
                           "writes_since_maintenance": self._writes_since_maintenance,
                           "last_maintenance_seconds": self._last_maintenance_seconds,
                           "maintenance_write_interval": self._maintenance_write_interval,
                           "maintenance_interval_seconds": self._maintenance_interval_seconds}
            result = {"records": int(count), "max_records": self.max_rows,
                      "persistent_bytes": int(size), "max_bytes": self.max_bytes, **maintenance}
            self._stats_cache = result
            self._stats_cache_at = now
            return dict(result)

    def release_lease(self, cache_key: str, token: str | None) -> None:
        if not token:
            return
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM inference_leases WHERE cache_key=? AND owner_token=?",
                (str(cache_key), str(token)),
            )


_SHARED_STORE = SharedDetectionEvidenceStore()


def get_shared_detection_store() -> SharedDetectionEvidenceStore:
    return _SHARED_STORE
