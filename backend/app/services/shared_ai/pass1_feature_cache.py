"""Persistent, bounded cache for deterministic Trimmer PASS-1 feature extraction.

The cache stores only JSON-serializable feature evidence (compressed in SQLite).
It never stores user credentials, source video bytes, or model weights. Cache identity
includes source-file signature, detector/model fingerprint, sampling parameters,
OpenCV version and an explicit feature-schema revision.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import zlib
from pathlib import Path
from threading import RLock
from typing import Any

CACHE_SCHEMA = "dvp.trimmer.pass1-features.v1"
_DEFAULT_TTL = 14 * 86400
_SCHEMA_LOCK = RLock()
_READY_PATHS: set[str] = set()


def _full_content_sha256(source: Path, stat) -> str:
    # Explicit strict mode intentionally recomputes the digest. On Windows,
    # st_ctime_ns may represent creation time rather than mutation time, so a
    # metadata-keyed memo could otherwise reuse a stale digest after an operator
    # restores the original mtime. This path is opt-in because it reads the full file.
    digest=hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_signature(path: str | Path, *, full_content_hash: bool | None = None) -> dict[str, Any]:
    """Content-aware signature with optional full SHA-256 verification.

    The default remains an inexpensive stat + head/tail digest for multi-GB source
    video. Set DVP_EVIDENCE_FULL_SHA256=1 (or pass full_content_hash=True) to make
    the cache identity cryptographically content-addressed; the digest is cached
    per immutable file signature so repeat lookups do not reread the whole video.
    """
    source = Path(path).expanduser().resolve()
    stat = source.stat()
    digest = hashlib.sha256()
    sample_bytes = 128 * 1024
    with source.open("rb") as stream:
        digest.update(stream.read(sample_bytes))
        if stat.st_size > sample_bytes:
            stream.seek(max(0, stat.st_size - sample_bytes))
            digest.update(stream.read(sample_bytes))
    if full_content_hash is None:
        full_content_hash = str(os.getenv("DVP_EVIDENCE_FULL_SHA256", "0")).strip().casefold() in {"1","true","yes","on"}
    result = {
        "path": str(source),
        "size_bytes": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
        "ctime_ns": int(getattr(stat, "st_ctime_ns", 0)),
        "head_tail_sha256": digest.hexdigest(),
        "fingerprint_mode": "full_sha256" if full_content_hash else "head_tail_sha256",
    }
    if full_content_hash:
        result["content_sha256"] = _full_content_sha256(source, stat)
    return result


def make_cache_key(path: str | Path, *, detector_fingerprint: str,
                   detector_available: bool, sample_fps: float, detector_fps: float,
                   analysis_width: int, preserve_source_resolution: bool,
                   duration_seconds: float, cv2_version: str,
                   feature_revision: str) -> tuple[str, dict[str, Any]]:
    signature = source_signature(path)
    # In strict mode, full SHA-256 becomes the source identity rather than the
    # storage path, so byte-identical media can reuse deterministic PASS-1 features
    # even when imported into different project folders on the same PC.
    key_signature = ({"size_bytes":signature.get("size_bytes"),
                      "content_sha256":signature.get("content_sha256"),
                      "fingerprint_mode":"full_sha256"}
                     if signature.get("fingerprint_mode") == "full_sha256" else signature)
    material = {
        "cache_schema": CACHE_SCHEMA,
        "feature_revision": str(feature_revision),
        "source": key_signature,
        "detector_fingerprint": str(detector_fingerprint or "none"),
        "detector_available": bool(detector_available),
        "sample_fps": round(float(sample_fps), 6),
        "detector_fps": round(float(detector_fps), 6),
        "analysis_width": int(analysis_width),
        "preserve_source_resolution": bool(preserve_source_resolution),
        "duration_seconds": round(float(duration_seconds or 0), 3),
        "opencv_version": str(cv2_version or "unknown"),
    }
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest(), material


class Pass1FeatureCache:
    def __init__(self, db_path: str | Path | None = None, *,
                 max_rows: int = 256, max_bytes: int | None = None,
                 ttl_seconds: int = _DEFAULT_TTL, max_entry_bytes: int | None = None):
        self._explicit_path = Path(db_path).expanduser() if db_path else None
        try:
            configured_mb = int(os.getenv("DVP_PASS1_FEATURE_CACHE_MAX_MB", "512") or 512)
        except (TypeError, ValueError):
            configured_mb = 512
        try:
            entry_mb = int(os.getenv("DVP_PASS1_FEATURE_CACHE_MAX_ENTRY_MB", "64") or 64)
        except (TypeError, ValueError):
            entry_mb = 64
        self.max_rows = max(8, int(max_rows))
        self.max_bytes = max(32 * 1024 * 1024, int(max_bytes if max_bytes is not None else configured_mb * 1024 * 1024))
        requested_entry_bytes = max(1 * 1024 * 1024, int(max_entry_bytes if max_entry_bytes is not None else entry_mb * 1024 * 1024))
        self.max_entry_bytes = min(self.max_bytes, requested_entry_bytes)
        self.ttl_seconds = max(3600, int(ttl_seconds))

    @property
    def db_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        override = os.getenv("DVP_PASS1_FEATURE_CACHE_DB")
        if override:
            return Path(override).expanduser()
        from ...core.config import paths
        return paths.data / "intelligence" / "shared_ai" / "pass1_feature_cache.sqlite3"

    def _connect(self):
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(path), timeout=20.0)
        connection.execute("PRAGMA busy_timeout=20000")
        key = str(path.resolve())
        with _SCHEMA_LOCK:
            table_exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pass1_feature_cache' LIMIT 1"
            ).fetchone() is not None
            if key not in _READY_PATHS or not table_exists:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=NORMAL")
                connection.execute("""CREATE TABLE IF NOT EXISTS pass1_feature_cache (
                    cache_key TEXT PRIMARY KEY,
                    cache_schema TEXT NOT NULL,
                    source_signature_json TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    payload_bytes INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    accessed_at REAL NOT NULL
                )""")
                connection.execute("CREATE INDEX IF NOT EXISTS idx_pass1_feature_cache_lru ON pass1_feature_cache(accessed_at)")
                connection.execute("CREATE INDEX IF NOT EXISTS idx_pass1_feature_cache_created ON pass1_feature_cache(created_at)")
                connection.commit()
                _READY_PATHS.add(key)
        return connection

    def get(self, cache_key: str) -> dict[str, Any] | None:
        now = time.time()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT cache_schema,payload,payload_sha256 FROM pass1_feature_cache WHERE cache_key=? AND created_at>=?",
                (str(cache_key), now - self.ttl_seconds),
            ).fetchone()
            if not row:
                connection.commit()
                return None
            schema, blob, expected_digest = row
            blob = bytes(blob)
            actual_digest = hashlib.sha256(blob).hexdigest()
            if schema != CACHE_SCHEMA or actual_digest != str(expected_digest):
                connection.execute("DELETE FROM pass1_feature_cache WHERE cache_key=?", (str(cache_key),))
                connection.commit()
                return None
            connection.execute("UPDATE pass1_feature_cache SET accessed_at=? WHERE cache_key=?", (now, str(cache_key)))
            connection.commit()
        finally:
            connection.close()
        try:
            decoded = zlib.decompress(blob)
            payload = json.loads(decoded.decode("utf-8"))
            if isinstance(payload, dict) and payload.get("cache_schema") == CACHE_SCHEMA:
                return payload
            self.delete(cache_key)
            return None
        except (zlib.error, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            self.delete(cache_key)
            return None

    def put(self, cache_key: str, source_signature_value: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        material = {"cache_schema": CACHE_SCHEMA, **payload}
        encoded = json.dumps(material, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
                             default=_json_default).encode("utf-8")
        blob = zlib.compress(encoded, level=3)
        if len(blob) > self.max_entry_bytes:
            return {"stored": False, "reason": "entry_too_large", "payload_bytes": len(blob),
                    "max_entry_bytes": self.max_entry_bytes}
        digest = hashlib.sha256(blob).hexdigest()
        now = time.time()
        signature_json = json.dumps(source_signature_value or {}, sort_keys=True, separators=(",", ":"))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""INSERT INTO pass1_feature_cache(
                cache_key,cache_schema,source_signature_json,payload,payload_sha256,payload_bytes,created_at,accessed_at
            ) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
                cache_schema=excluded.cache_schema,source_signature_json=excluded.source_signature_json,
                payload=excluded.payload,payload_sha256=excluded.payload_sha256,
                payload_bytes=excluded.payload_bytes,created_at=excluded.created_at,accessed_at=excluded.accessed_at""",
                (str(cache_key), CACHE_SCHEMA, signature_json, sqlite3.Binary(blob), digest, len(blob), now, now))
            connection.execute("DELETE FROM pass1_feature_cache WHERE created_at<?", (now - self.ttl_seconds,))
            count, total_bytes = connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(payload_bytes),0) FROM pass1_feature_cache").fetchone()
            if int(count) > self.max_rows or int(total_bytes) > self.max_bytes:
                rows = connection.execute(
                    "SELECT cache_key,payload_bytes FROM pass1_feature_cache ORDER BY accessed_at ASC").fetchall()
                for old_key, old_size in rows:
                    if int(count) <= self.max_rows and int(total_bytes) <= self.max_bytes:
                        break
                    if str(old_key) == str(cache_key) and int(count) > 1:
                        continue
                    connection.execute("DELETE FROM pass1_feature_cache WHERE cache_key=?", (old_key,))
                    count -= 1
                    total_bytes -= int(old_size or 0)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {"stored": True, "payload_bytes": len(blob), "sha256": digest}

    def delete(self, cache_key: str) -> None:
        connection = self._connect()
        try:
            connection.execute("DELETE FROM pass1_feature_cache WHERE cache_key=?", (str(cache_key),))
            connection.commit()
        finally:
            connection.close()

    def stats(self) -> dict[str, int]:
        connection = self._connect()
        try:
            count, total = connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(payload_bytes),0) FROM pass1_feature_cache").fetchone()
            return {"entries": int(count), "persistent_bytes": int(total),
                    "max_entries": self.max_rows, "max_bytes": self.max_bytes,
                    "ttl_seconds": self.ttl_seconds}
        finally:
            connection.close()


def _json_default(value):
    try:
        import numpy as np
        if isinstance(value, np.generic):
            return value.item()
        if isinstance(value, np.ndarray):
            return value.tolist()
    except Exception:
        pass
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Unsupported PASS-1 cache value: {type(value).__name__}")


_CACHE = Pass1FeatureCache()


def get_pass1_feature_cache() -> Pass1FeatureCache:
    return _CACHE
