"""Process-local persistent ONNX Runtime session cache.

The cache is deliberately independent from admission/queue locks. Session creation
is serialized only per cache key; inference calls remain owned by detector instances.
ONNX Runtime InferenceSession supports concurrent Run calls, while mutable OpenCV
DNN nets continue to use isolated worker instances.
"""
from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from threading import RLock
import hashlib
import os
from typing import Any, Callable

_LOCK = RLock()
_CACHE: "OrderedDict[tuple, Any]" = OrderedDict()
try:
    # One production detector is resident on the 16 GB CPU profile. Operators
    # with explicit headroom may raise the cap with DVP_ONNX_SESSION_CACHE_SIZE.
    _MAX_SESSIONS = max(1, min(4, int(os.getenv("DVP_ONNX_SESSION_CACHE_SIZE", "1") or 1)))
except (TypeError, ValueError):
    _MAX_SESSIONS = 1
_HITS = 0
_MISSES = 0
_EVICTIONS = 0


def _key(path: str | Path, providers: list[str] | tuple[str, ...], options_fingerprint: str) -> tuple:
    resolved = Path(path).expanduser().resolve()
    stat = resolved.stat()
    return (str(resolved), int(stat.st_size), int(stat.st_mtime_ns),
            tuple(str(x) for x in providers), str(options_fingerprint))


def get_or_create(path: str | Path, providers: list[str] | tuple[str, ...],
                  options_fingerprint: str, factory: Callable[[], Any]) -> tuple[Any, dict[str, Any]]:
    """Return a cached session or create one once for this immutable model identity."""
    global _HITS, _MISSES, _EVICTIONS
    key = _key(path, providers, options_fingerprint)
    with _LOCK:
        session = _CACHE.get(key)
        if session is not None:
            _CACHE.move_to_end(key)
            _HITS += 1
            return session, {"cache_hit": True, "cache_key": _digest_key(key)}
        # Keep factory inside the cache lock to avoid duplicate expensive model
        # loads when multiple workers start simultaneously. This lock is never
        # held while waiting for resource admission or during session.run().
        session = factory()
        _CACHE[key] = session
        _CACHE.move_to_end(key)
        _MISSES += 1
        while len(_CACHE) > _MAX_SESSIONS:
            _CACHE.popitem(last=False)
            _EVICTIONS += 1
        return session, {"cache_hit": False, "cache_key": _digest_key(key)}


def _digest_key(key: tuple) -> str:
    return hashlib.sha256(repr(key).encode("utf-8", "replace")).hexdigest()


def stats() -> dict[str, int]:
    with _LOCK:
        return {"sessions": len(_CACHE), "max_sessions": _MAX_SESSIONS,
                "hits": _HITS, "misses": _MISSES, "evictions": _EVICTIONS}


def clear() -> int:
    """Clear cached references for tests/controlled model maintenance only."""
    global _HITS, _MISSES, _EVICTIONS
    with _LOCK:
        count = len(_CACHE)
        _CACHE.clear()
        _HITS = _MISSES = _EVICTIONS = 0
        return count
