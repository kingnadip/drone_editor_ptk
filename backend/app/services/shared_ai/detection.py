"""Shared, bounded detection cache and single-flight inference adapter."""
from __future__ import annotations

from collections import OrderedDict
import copy
import json
from concurrent.futures import Future
from hashlib import sha256
from threading import RLock
from typing import Any
import os
import time
import numpy as np

from .scheduler import get_shared_scheduler
from .evidence_store import get_shared_detection_store

_LOCK = RLock()
_CACHE: "OrderedDict[str, list[dict]]" = OrderedDict()
_CACHE_ROWS = 0
_INFLIGHT: dict[str, Future] = {}
_STATS = {"memory_hits": 0, "inflight_waits": 0, "persistent_hits": 0,
          "inference_calls": 0, "inference_seconds": 0.0,
          "persistent_write_seconds": 0.0, "errors": 0}
_MAX_CACHE_ENTRIES = 4096
_MAX_CACHED_ROWS = 20000
_MODEL_FP_CACHE: OrderedDict[tuple, str] = OrderedDict()
_INSTANCE_INFERENCE_LOCKS: dict[int, RLock] = {}


def _detector_fingerprint_payload(detector: Any, seen: set[int], depth: int = 0) -> dict:
    # Cache identity includes output-affecting settings and nested ensemble
    # members. An ensemble's display name alone is not a sufficient identity.
    config_names = (
        "name", "runtime", "device", "input_size", "size", "imgsz",
        "conf", "confidence", "nms", "nms_threshold", "iou",
        "max_det", "half", "agnostic_nms", "slice_small_objects",
        "slice_size", "tile_size", "max_tiles", "class_names", "class_names_by_id",
        "id_map", "vehicle_class_ids", "person_class_ids",
        "preprocess_version", "preprocessing_version", "model_family", "output_layout", "preprocessing",
        "model_source", "model_path", "path",
    )
    config = {}
    for name in config_names:
        if hasattr(detector, name):
            value = getattr(detector, name)
            if isinstance(value, set):
                value = sorted(value, key=str)
            elif not isinstance(value, (str, int, float, bool, type(None), list, tuple, dict)):
                value = str(value)
            config[name] = value
    payload = {"class": detector.__class__.__qualname__, "config": config, "adapter_revision": "tile-overlap-class-review-v6-coarse-pass"}
    model_path = str(getattr(detector, "model_path", getattr(detector, "path", "")) or "")
    if model_path and os.path.isfile(model_path):
        try:
            stat = os.stat(model_path)
            cache_key = (model_path, int(stat.st_size), int(stat.st_mtime_ns))
            with _LOCK:
                digest = _MODEL_FP_CACHE.get(cache_key)
                if digest is not None: _MODEL_FP_CACHE.move_to_end(cache_key)
            if digest is None:
                h = sha256()
                with open(model_path, "rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        h.update(chunk)
                digest = h.hexdigest()
                with _LOCK:
                    _MODEL_FP_CACHE[cache_key] = digest
                    _MODEL_FP_CACHE.move_to_end(cache_key)
                    while len(_MODEL_FP_CACHE)>32: _MODEL_FP_CACHE.popitem(last=False)
            payload["weights_sha256"] = digest
        except OSError:
            payload["weights_stat"] = None
    if depth < 3:
        children = getattr(detector, "detectors", None)
        if not isinstance(children, (list, tuple)):
            child = getattr(detector, "inner", None)
            children = [child] if child is not None else []
        nested = []
        for child in children:
            if child is None or id(child) in seen:
                nested.append({"cycle_or_missing": True})
            else:
                nested.append(_detector_fingerprint_payload(child, seen | {id(child)}, depth + 1))
        if nested:
            payload["children"] = nested
    return payload


def model_fingerprint(detector: Any) -> str:
    # Class-map and child-model changes must invalidate cached detections.
    config = _detector_fingerprint_payload(detector, {id(detector)})
    parts = [json.dumps(config, sort_keys=True, separators=(",", ":"), default=str)]
    model_path = str(getattr(detector, "model_path", getattr(detector, "path", "")) or "")
    return sha256("|".join(parts).encode("utf-8")).hexdigest()


def _key(video_path: str | None, timestamp_ms: int | None, frame: np.ndarray, detector: Any,
         *, frame_digest: str | None = None,
         detector_fingerprint: str | None = None,
         inference_mode: str = "full") -> str:
    stat = None
    if video_path:
        try:
            info = os.stat(video_path)
            stat = (int(info.st_size), int(info.st_mtime_ns))
        except OSError:
            stat = None
    array = np.ascontiguousarray(frame)
    # build_frame_evidence already computes this exact SHA-256 for its persistent
    # frame identity. Reuse it rather than hashing every full-resolution frame twice.
    digest = str(frame_digest) if frame_digest else sha256(memoryview(array).cast("B")).hexdigest()
    fingerprint = str(detector_fingerprint) if detector_fingerprint else model_fingerprint(detector)
    mode = "coarse" if str(inference_mode).casefold() == "coarse" else "full"
    material = repr((stat, int(timestamp_ms) if timestamp_ms is not None else None,
                     array.shape, str(array.dtype), fingerprint, digest, mode))
    return sha256(material.encode("utf-8")).hexdigest()


def detect_regions_shared(detector: Any, frame: np.ndarray, *,
                          video_path: str | None = None,
                          timestamp_ms: int | None = None,
                          frame_digest: str | None = None,
                          detector_fingerprint: str | None = None,
                          inference_mode: str = "full") -> list[dict]:
    """Infer once for a compatible frame/model request and return defensive copies."""
    global _CACHE_ROWS
    if frame is None or not getattr(frame, "size", 0):
        return []
    if not getattr(detector, "available", False) or not hasattr(detector, "detect_regions"):
        return detector.detect_regions(frame) or []
    mode = "coarse" if str(inference_mode).casefold() == "coarse" else "full"
    key = _key(video_path, timestamp_ms, frame, detector,
                frame_digest=frame_digest, detector_fingerprint=detector_fingerprint,
                inference_mode=mode)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            _CACHE.move_to_end(key)
            _STATS["memory_hits"] += 1
            return copy.deepcopy(cached)
        future = _INFLIGHT.get(key)
        owner = future is None
        if owner:
            future = Future()
            _INFLIGHT[key] = future
        else:
            _STATS["inflight_waits"] += 1
    if not owner:
        return copy.deepcopy(future.result())

    def infer():
        # Known detector classes expose their own re-entrant session lock. For
        # custom types without one, provide a per-instance guard so a fallback
        # shared model cannot receive concurrent mutable-input calls.
        inference_lock = (getattr(detector, "_inference_lock", None)
                          or getattr(detector, "_lock", None))
        if inference_lock is None:
            with _LOCK:
                inference_lock = _INSTANCE_INFERENCE_LOCKS.setdefault(id(detector), RLock())
        with inference_lock:
            coarse = getattr(detector, "detect_regions_coarse", None) if mode == "coarse" else None
            result = (coarse(frame) if callable(coarse) else detector.detect_regions(frame)) or []
        return copy.deepcopy([row for row in result if isinstance(row, dict)])

    store = get_shared_detection_store()
    lease_token = None
    persisted = None
    try:
        lease_status, lease_token, persisted = store.acquire_lease(key)
    except Exception:
        # Evidence persistence is an optimization, never a reason to fail inference.
        lease_status = "timeout"
    try:
        if lease_status == "cached" and persisted is not None:
            safe = persisted
            with _LOCK:
                _STATS["persistent_hits"] += 1
        else:
            runtime_name = str(getattr(detector, "runtime", "")).casefold()
            resource = "gpu" if any(token in runtime_name for token in ("cuda", "gpu", "directml", "mps")) else "cpu"
            inference_started = time.perf_counter()
            safe = get_shared_scheduler().run_once(key, infer, resource=resource, priority=95)
            inference_seconds = time.perf_counter() - inference_started
            with _LOCK:
                _STATS["inference_calls"] += 1
                _STATS["inference_seconds"] += inference_seconds
            try:
                if hasattr(store, "put_and_release"):
                    persist_started = time.perf_counter()
                    store.put_and_release(key, safe, lease_token)
                    with _LOCK:
                        _STATS["persistent_write_seconds"] += time.perf_counter() - persist_started
                    lease_token = None
                else:
                    store.put(key, safe)
            except Exception:
                # Persistence is an optimization; inference remains valid.
                pass
        with _LOCK:
            old = _CACHE.get(key)
            old_count = len(old) if old is not None else 0
            _CACHE_ROWS -= old_count
            _CACHE[key] = safe
            _CACHE_ROWS += len(safe)
            _CACHE.move_to_end(key)
            while len(_CACHE) > _MAX_CACHE_ENTRIES or _CACHE_ROWS > _MAX_CACHED_ROWS:
                _, evicted = _CACHE.popitem(last=False)
                _CACHE_ROWS -= len(evicted)
            future.set_result(safe)
        return copy.deepcopy(safe)
    except BaseException as exc:
        with _LOCK:
            _STATS["errors"] += 1
            future.set_exception(exc)
        raise
    finally:
        try:
            store.release_lease(key, lease_token)
        except Exception:
            pass
        with _LOCK:
            _INFLIGHT.pop(key, None)


def clear_detection_cache() -> None:
    global _CACHE_ROWS
    with _LOCK:
        _CACHE.clear()
        _CACHE_ROWS = 0
        _INFLIGHT.clear()
        _MODEL_FP_CACHE.clear()
        for key in _STATS:
            _STATS[key] = 0 if key != "inference_seconds" and key != "persistent_write_seconds" else 0.0


def detection_cache_stats() -> dict[str, int | float]:
    with _LOCK:
        return {"entries": len(_CACHE), "cached_detection_rows": _CACHE_ROWS,
                "inflight": len(_INFLIGHT), "max_entries": _MAX_CACHE_ENTRIES,
                "max_cached_rows": _MAX_CACHED_ROWS, **{k: round(float(v), 4) for k, v in _STATS.items()}}
