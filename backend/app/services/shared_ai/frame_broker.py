"""Bounded, single-flight decoded-frame broker for concurrent consumers."""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future
from threading import RLock
from typing import Callable, Any
from pathlib import Path
import os, sqlite3, time, uuid
import cv2
import numpy as np


class SharedFrameBroker:
    """Coalesce concurrent reads for the same source timestamp.

    Frames are cached only in a bounded in-memory LRU. The broker never retains
    an entire video and does not change source timestamps.
    """
    def __init__(self, max_frames: int = 24, db_path: str | Path | None = None,
                 max_persistent_mb: int = 512, ttl_seconds: int = 86400,
                 max_memory_mb: int = 128, adaptive: bool = False,
                 maintenance_interval_seconds: float = 60.0,
                 maintenance_write_interval: int = 128):
        self.max_frames = max(2, min(256, int(max_frames)))
        self.max_persistent_bytes = max(32, int(max_persistent_mb)) * 1024 * 1024
        self.max_memory_bytes = max(1, int(max_memory_mb))*1024*1024
        self._memory_ceiling = self.max_memory_bytes
        self._adaptive = adaptive
        self._policy_at = -1e12
        self._persistent_policy_at = -1e12
        self._persistent_policy_enabled = None
        self._persistent_policy_reason = "not_evaluated"
        self.ttl_seconds = max(600, int(ttl_seconds))
        self._db_path = Path(db_path).expanduser() if db_path else None
        self._frames: OrderedDict[tuple[str, int, str], np.ndarray] = OrderedDict()
        self._inflight: dict[tuple[str, int, str], Future] = {}
        self._lock = RLock()
        self._db_ready = False
        self._maintenance_interval_seconds = max(5.0, float(maintenance_interval_seconds))
        self._maintenance_write_interval = max(1, int(maintenance_write_interval))
        self._writes_since_maintenance = 0
        self._last_maintenance_at = -1e12
        self._maintenance_runs = 0
        self._last_maintenance_seconds = 0.0
        self._cache_hits = 0
        self._decode_count = 0

    @property
    def db_path(self):
        if self._db_path is not None: return self._db_path
        override = os.getenv("DVP_SHARED_FRAME_DB")
        if override: return Path(override).expanduser()
        from ...core.config import paths
        return paths.data / "intelligence" / "shared_ai" / "frame_cache.sqlite3"

    def _db(self):
        path = self.db_path; path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(path), timeout=15.0)
        connection.execute("PRAGMA busy_timeout=15000")
        if not self._db_ready:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("CREATE TABLE IF NOT EXISTS decoded_frames (cache_key TEXT PRIMARY KEY, payload BLOB NOT NULL, created REAL NOT NULL, accessed REAL NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS frame_leases (cache_key TEXT PRIMARY KEY, token TEXT NOT NULL, lease_until REAL NOT NULL)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_decoded_frames_created ON decoded_frames(created)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_decoded_frames_lru ON decoded_frames(accessed)")
            connection.commit(); self._db_ready = True
        return connection

    @staticmethod
    def _persistent_key(key):
        import hashlib
        return hashlib.sha256("|".join(map(str, key)).encode()).hexdigest()

    def _persistent_get(self, key):
        now=time.time(); conn=self._db()
        try:
            row=conn.execute("SELECT payload FROM decoded_frames WHERE cache_key=? AND created>=?",(self._persistent_key(key),now-self.ttl_seconds)).fetchone()
            if not row:return None
            conn.execute("UPDATE decoded_frames SET accessed=? WHERE cache_key=?",(now,self._persistent_key(key))); conn.commit()
            array=cv2.imdecode(np.frombuffer(row[0],dtype=np.uint8),cv2.IMREAD_COLOR)
            return array if array is not None and array.size else None
        finally:conn.close()

    def _persistent_maintenance_due(self):
        now = time.monotonic()
        with self._lock:
            self._writes_since_maintenance += 1
            due = (self._writes_since_maintenance >= self._maintenance_write_interval
                   or now - self._last_maintenance_at >= self._maintenance_interval_seconds)
            if due:
                self._writes_since_maintenance = 0
                self._last_maintenance_at = now
            return due

    def _prune_persistent(self, conn, now):
        started = time.perf_counter()
        conn.execute("DELETE FROM decoded_frames WHERE created<?", (now-self.ttl_seconds,))
        total=conn.execute("SELECT COALESCE(SUM(length(payload)),0) FROM decoded_frames").fetchone()[0]
        while total>self.max_persistent_bytes:
            oldest=conn.execute("SELECT cache_key,length(payload) FROM decoded_frames ORDER BY accessed LIMIT 1").fetchone()
            if not oldest:break
            conn.execute("DELETE FROM decoded_frames WHERE cache_key=?",(oldest[0],)); total-=int(oldest[1])
        conn.commit()
        with self._lock:
            self._maintenance_runs += 1
            self._last_maintenance_seconds = round(time.perf_counter()-started, 6)

    def _persistent_put(self,key,frame):
        ok,encoded=cv2.imencode('.png',frame,[int(cv2.IMWRITE_PNG_COMPRESSION),1])
        if not ok:return
        payload=encoded.tobytes(); now=time.time(); conn=self._db()
        try:
            conn.execute("INSERT INTO decoded_frames VALUES(?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET payload=excluded.payload,created=excluded.created,accessed=excluded.accessed",(self._persistent_key(key),sqlite3.Binary(payload),now,now))
            if self._persistent_maintenance_due():
                self._prune_persistent(conn, now)
            else:
                conn.commit()
        finally:conn.close()

    def _acquire_persistent_lease(self,key,wait_seconds=3.0):
        cache_key=self._persistent_key(key); token=uuid.uuid4().hex; deadline=time.monotonic()+wait_seconds
        while True:
            conn=self._db()
            try:
                conn.execute('BEGIN IMMEDIATE'); now=time.time()
                row=conn.execute('SELECT token,lease_until FROM frame_leases WHERE cache_key=?',(cache_key,)).fetchone()
                if row is None or float(row[1])<=now:
                    conn.execute('INSERT INTO frame_leases VALUES(?,?,?) ON CONFLICT(cache_key) DO UPDATE SET token=excluded.token,lease_until=excluded.lease_until',(cache_key,token,now+30)); conn.commit(); return token
                conn.commit()
            finally:conn.close()
            cached=self._persistent_get(key)
            if cached is not None:return None
            if time.monotonic()>=deadline:return None
            time.sleep(.05)

    def _release_persistent_lease(self,key,token):
        if not token:return
        conn=self._db()
        try:conn.execute('DELETE FROM frame_leases WHERE cache_key=? AND token=?',(self._persistent_key(key),token)); conn.commit()
        finally:conn.close()

    @staticmethod
    def source_key(path: str) -> str:
        try:
            stat = os.stat(path)
            return f"{os.path.abspath(path)}:{stat.st_size}:{stat.st_mtime_ns}"
        except OSError:
            return os.path.abspath(path)

    def _trim_memory(self):
        # Caller holds lock. Count decoded ndarray bytes, not merely frame count.
        total=sum(f.nbytes for f in self._frames.values())
        while self._frames and (len(self._frames)>self.max_frames or total>self.max_memory_bytes):
            _,old=self._frames.popitem(last=False); total-=old.nbytes

    def _refresh_memory_policy(self):
        if not self._adaptive or time.monotonic()-self._policy_at<30: return
        self._policy_at=time.monotonic()
        try:
            from ...core.uaip.resources import resource_snapshot
            mb=resource_snapshot()['recommendations']['max_frame_cache_mb']
            self.max_memory_bytes=min(self._memory_ceiling,int(mb)*1024*1024)
        except Exception: pass
        self._trim_memory()

    def _persistent_cache_enabled(self) -> bool:
        """Use SQLite/PNG frame persistence only when its I/O cost is justified.

        In-process LRU and single-flight remain active on every node. Persistent
        frame caching is optional: a miss only triggers a lossless re-decode and
        never changes a sampled timestamp or an inference result.
        """
        override = str(os.environ.get("DVP_SHARED_FRAME_CACHE_PERSIST", "")).strip().casefold()
        if override in {"1", "true", "yes", "on"}:
            self._persistent_policy_reason = "operator_enabled"
            return True
        if override in {"0", "false", "no", "off"}:
            self._persistent_policy_reason = "operator_disabled"
            return False
        if not self._adaptive:
            self._persistent_policy_reason = "non_adaptive_instance_default_enabled"
            return True
        now = time.monotonic()
        if self._persistent_policy_enabled is not None and now - self._persistent_policy_at < 30:
            return bool(self._persistent_policy_enabled)
        self._persistent_policy_at = now
        try:
            from ...core.uaip.resources import resource_snapshot
            snapshot = resource_snapshot()
            summary = snapshot.get("summary") or {}
            ram = float(summary.get("available_ram_gb") or 0.0)
            cpu = float(summary.get("cpu_load_percent") if summary.get("cpu_load_percent") is not None else 100.0)
            # On compact/pressured PCs, avoid PNG encode + SQLite write per unique
            # frame. Higher-headroom nodes retain the cross-process persistent cache.
            enabled = ram >= 8.0 and cpu < 75.0
            self._persistent_policy_enabled = enabled
            self._persistent_policy_reason = ("healthy_headroom" if enabled else
                                              "compact_or_pressured_node_uses_memory_lru")
        except Exception:
            self._persistent_policy_enabled = False
            self._persistent_policy_reason = "resource_telemetry_unavailable_fail_safe"
        return bool(self._persistent_policy_enabled)

    def get_or_decode(self, source_key: str, timestamp_ms: int,
                      decoder: Callable[[], np.ndarray | None],
                      *, decode_identity: str = "timestamp") -> np.ndarray | None:
        # Keep frame-index seeks distinct from millisecond seeks: codecs may
        # resolve these to adjacent frames even when their rounded timestamps match.
        key = (str(source_key), int(timestamp_ms), str(decode_identity))
        with self._lock:
            self._refresh_memory_policy()
            frame = self._frames.get(key)
            if frame is not None:
                self._frames.move_to_end(key)
                self._cache_hits += 1
                return np.array(frame, copy=True)
            future = self._inflight.get(key)
            owner = future is None
            if owner:
                future = Future()
                self._inflight[key] = future
        if not owner:
            shared = future.result()
            return np.array(shared, copy=True) if shared is not None else None
        lease_token = None
        persist = self._persistent_cache_enabled()
        try:
            frame = self._persistent_get(key) if persist else None
            if persist and frame is None:
                lease_token = self._acquire_persistent_lease(key)
                # Another process may have populated the cache while this process waited.
                frame = self._persistent_get(key)
            if frame is None:
                frame = decoder()
            if frame is not None and getattr(frame, "size", 0):
                self._decode_count += 1
                if persist:
                    try: self._persistent_put(key, frame)
                    except Exception: pass
                # Never expose the cached ndarray: downstream consumers may draw
                # overlays or normalize pixels in-place.
                cached_frame = np.array(frame, copy=True)
                # The shared object is immutable. Each caller still receives its
                # own defensive copy, but the owner no longer creates a redundant
                # second full-frame copy just to populate the single-flight Future.
                cached_frame.setflags(write=False)
                with self._lock:
                    if cached_frame.nbytes <= self.max_memory_bytes:
                        self._frames[key] = cached_frame
                        self._frames.move_to_end(key)
                    self._trim_memory()
                result = np.array(cached_frame, copy=True)
            else:
                cached_frame = None
                result = None
            future.set_result(cached_frame)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            self._release_persistent_lease(key, lease_token)
            with self._lock:
                self._inflight.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._frames.clear()
            self._inflight.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            stats = {"frames": len(self._frames), "inflight": len(self._inflight),
                     "max_frames": self.max_frames, "cross_process": 1,
                     "memory_bytes":sum(f.nbytes for f in self._frames.values()),
                     "memory_max_bytes":self.max_memory_bytes,
                     "cache_hits": self._cache_hits, "decode_count": self._decode_count,
                     "maintenance_runs": self._maintenance_runs,
                     "writes_since_maintenance": self._writes_since_maintenance,
                     "last_maintenance_seconds": self._last_maintenance_seconds}
        persist_enabled = self._persistent_cache_enabled()
        stats.update({"persistent_cache_enabled": persist_enabled,
                      "persistent_cache_policy": self._persistent_policy_reason})
        if persist_enabled:
            try:
                conn=self._db(); row=conn.execute("SELECT COUNT(*),COALESCE(SUM(length(payload)),0) FROM decoded_frames").fetchone(); conn.close()
                stats.update({"persistent_frames":int(row[0]),"persistent_bytes":int(row[1]),"persistent_max_bytes":self.max_persistent_bytes})
            except Exception: stats.update({"persistent_frames":0,"persistent_bytes":0,"persistent_max_bytes":self.max_persistent_bytes})
        else:
            stats.update({"persistent_frames":None,"persistent_bytes":None,"persistent_max_bytes":self.max_persistent_bytes})
        return stats


try:
    _FRAME_CACHE_FRAMES = int(os.getenv("DVP_SHARED_FRAME_CACHE_FRAMES", "24") or 24)
except (TypeError, ValueError):
    _FRAME_CACHE_FRAMES = 24
try:
    _FRAME_CACHE_MB = int(os.getenv("DVP_SHARED_FRAME_CACHE_MAX_MB", "512") or 512)
except (TypeError, ValueError):
    _FRAME_CACHE_MB = 512
_SHARED_FRAME_BROKER = SharedFrameBroker(
    max_frames=_FRAME_CACHE_FRAMES, max_persistent_mb=_FRAME_CACHE_MB,
    max_memory_mb=256, adaptive=True,
)


def read_frame_shared(capture: Any, source_path: str, timestamp_ms: int,
                      *, frame_index: int | None = None) -> np.ndarray | None:
    """Read a source frame through the shared broker; seek mode is explicit."""
    source_key = _SHARED_FRAME_BROKER.source_key(source_path)

    def decode():
        if frame_index is not None:
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(frame_index))
        else:
            capture.set(cv2.CAP_PROP_POS_MSEC, float(timestamp_ms))
        ok, frame = capture.read()
        return frame if ok and frame is not None and frame.size else None

    identity = f"frame:{int(frame_index)}" if frame_index is not None else "msec"
    return _SHARED_FRAME_BROKER.get_or_decode(
        source_key, timestamp_ms, decode, decode_identity=identity
    )


def frame_broker_stats() -> dict[str, int]:
    return _SHARED_FRAME_BROKER.stats()
