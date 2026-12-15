"""Persistent paced queue for per-video metadata-only monitoring recognition."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime
from typing import Any

from ..core.config import paths
from ..core.logging_setup import get_logger
from ..database import db
from . import monitoring_intelligence

log = get_logger("monitoring_recognition_queue")
BASE_DIR = paths.data / "intelligence"
QUEUE_PATH = BASE_DIR / "monitoring_recognition_queue.json"
MAX_ATTEMPTS = max(0, int(os.environ.get("DRONE_METADATA_SCAN_MAX_ATTEMPTS", "0")))  # zero = unlimited automatic retry
DEFAULT_DELAY_SECONDS = 0.5  # yield briefly between background metadata jobs
DEFAULT_DISCOVERY_SECONDS = 300.0
LIBRARY_LIMIT = 500
_LOCK = threading.RLock()
_WAKE = threading.Event()
_STOP = threading.Event()
_THREAD: threading.Thread | None = None


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _read_state() -> dict:
    try:
        data = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"items": {}}
    except (OSError, ValueError, TypeError):
        return {"items": {}}


def _save_state(state: dict) -> None:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = _now()
    temp = QUEUE_PATH.with_suffix(QUEUE_PATH.suffix + ".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, QUEUE_PATH)


def _delay_seconds() -> float:
    try:
        return max(0.0, min(60.0, float(os.environ.get("DRONE_METADATA_SCAN_DELAY_SECONDS", DEFAULT_DELAY_SECONDS))))
    except (TypeError, ValueError):
        return DEFAULT_DELAY_SECONDS


def _discovery_seconds() -> float:
    try:
        return max(60.0, min(1800.0, float(os.environ.get("DRONE_METADATA_SCAN_DISCOVERY_SECONDS", DEFAULT_DISCOVERY_SECONDS))))
    except (TypeError, ValueError):
        return DEFAULT_DISCOVERY_SECONDS


def _source_meta(row: dict) -> dict:
    value = row.get("source_meta") or row.get("source_meta_json") or {}
    if isinstance(value, str):
        try:
            value = json.loads(value or "{}")
        except (TypeError, ValueError):
            value = {}
    return value if isinstance(value, dict) else {}


def _input_fields(row: dict) -> dict:
    meta = _source_meta(row)
    zone = (meta.get("timezone") or meta.get("recorded_timezone") or meta.get("source_timezone")
            or meta.get("event_timezone") or "")
    if zone not in {"WIB", "WITA", "WIT"}:
        zone_for_parser = None
    else:
        zone_for_parser = zone
    raw_title = (meta.get("original_youtube_title") or meta.get("youtube_title")
                 or meta.get("title") or meta.get("url_title") or "")
    title = str(raw_title or "")
    title_source = "youtube_metadata" if title else "unavailable"
    channel = (meta.get("channel_title") or meta.get("channel_name") or meta.get("uploader")
               or meta.get("channel") or "")
    description = str(meta.get("description") or meta.get("youtube_description") or "")
    keyword_values = meta.get("node_keywords") or []
    if isinstance(keyword_values, str):
        keyword_values = [part.strip() for part in keyword_values.replace(";", ",").split(",") if part.strip()]
    elif not isinstance(keyword_values, list):
        keyword_values = []
    from .node_naming import normalize_transport_node_name, is_organization_label
    raw_location_candidates = (row.get("location_name"), meta.get("location_name"),
                               meta.get("location"), meta.get("location_label"))
    location = next((normalized for value in raw_location_candidates
                     if (normalized := normalize_transport_node_name(value))
                     and not is_organization_label(value)), "")
    # Keep short configured aliases (e.g. MERAK), but discard UPT/agency-only
    # labels before they can be appended to a recognition title as a fake node.
    keyword_values = [str(value).strip() for value in keyword_values
                      if str(value).strip() and not is_organization_label(value)]
    if location and location not in keyword_values:
        keyword_values = [*keyword_values, location]
    if not title:
        parts = [location]
        event_time = str(row.get("event_time") or meta.get("event_time") or "")
        if event_time and zone_for_parser:
            event_time = f"{event_time} {zone_for_parser}"
        parts.extend([event_time, str(row.get("event_date") or meta.get("event_date") or ""),
                      str(row.get("traffic_condition") or meta.get("traffic_condition") or "")])
        assembled = " | ".join(part for part in parts if part)
        if assembled:
            title = assembled
            title_source = "report_metadata"
    return {
        "title": str(title or ""),
        "title_source": title_source,
        "channel_title": str(channel),
        "description": description,
        "source_timezone": zone_for_parser,
        "source_timezone_raw": str(zone),
        "node_keywords": [str(x) for x in keyword_values if str(x).strip()],
        "event_date": row.get("event_date") or meta.get("event_date"),
        "event_time": row.get("event_time") or meta.get("event_time"),
        "location_name": location,
        "traffic_condition": row.get("traffic_condition") or meta.get("traffic_condition"),
    }


def _signature(fields: dict) -> str:
    encoded = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def enqueue_video(video_id: int, *, force: bool = False) -> dict:
    row = db.get("source_videos", int(video_id))
    if not row:
        return {"video_id": int(video_id), "status": "unavailable", "error": "Video tidak ditemukan."}
    fields = _input_fields(row)
    signature = _signature(fields)
    meta = _source_meta(row)
    saved = meta.get("monitoring_recognition") if isinstance(meta.get("monitoring_recognition"), dict) else {}
    if not force and saved and meta.get("monitoring_recognition_signature") == signature:
        with _LOCK:
            state = _read_state()
            item = state.setdefault("items", {}).get(str(video_id), {})
            if not isinstance(item, dict) or item.get("status") not in {"queued", "processing", "retry_wait"}:
                state["items"][str(video_id)] = {
                    **(item if isinstance(item, dict) else {}), "video_id": int(video_id),
                    "status": "completed", "input_signature": signature,
                    "completed_at": item.get("completed_at") if isinstance(item, dict) else meta.get("monitoring_recognition_updated_at"),
                    "updated_at": _now(), "last_error": None,
                }
                _save_state(state)
                item = state["items"][str(video_id)]
            return dict(item)
    with _LOCK:
        state = _read_state()
        items = state.setdefault("items", {})
        old = items.get(str(video_id)) if isinstance(items.get(str(video_id)), dict) else {}
        if not force and old.get("input_signature") == signature and old.get("status") in {"queued", "processing", "retry_wait"}:
            return dict(old)
        item = {
            "video_id": int(video_id), "filename": row.get("filename") or f"Video {video_id}",
            "status": "queued", "attempt_count": 0,
            "max_attempts": MAX_ATTEMPTS, "input_signature": signature,
            "enqueued_at": _now(), "updated_at": _now(), "next_retry_at": None,
            "last_error": None, "manual_retry": bool(force),
        }
        items[str(video_id)] = item
        _save_state(state)
    _WAKE.set()
    return dict(item)


def enqueue_library(*, library_limit: int = LIBRARY_LIMIT, force: bool = False) -> dict:
    limit = max(1, min(LIBRARY_LIMIT, int(library_limit)))
    rows = db.query("SELECT id FROM source_videos ORDER BY id DESC LIMIT ?", (limit,))
    queued = skipped = unavailable = 0
    for row in rows:
        item = enqueue_video(int(row["id"]), force=force)
        if item.get("status") == "queued":
            queued += 1
        elif item.get("status") == "unavailable":
            unavailable += 1
        else:
            skipped += 1
    return {"discovered": len(rows), "queued": queued, "skipped": skipped, "unavailable": unavailable}


def _process_video(video_id: int, expected_signature: str) -> None:
    row = db.get("source_videos", int(video_id))
    if not row:
        raise FileNotFoundError(f"Video ID {video_id} tidak ditemukan.")
    fields = _input_fields(row)
    current_signature = _signature(fields)
    if current_signature != expected_signature:
        # Source metadata changed while queued. Reconcile on the next discovery.
        raise RuntimeError("Metadata sumber berubah ketika pengenalan sedang diproses; antrekan akan disegarkan.")
    result = monitoring_intelligence.normalize_monitoring_title(
        fields["title"], node_keywords=fields["node_keywords"],
        source_timezone=fields["source_timezone"], description=fields["description"],
        channel_title=fields["channel_title"],
    )
    meta = _source_meta(row)
    meta["monitoring_recognition"] = result
    meta["monitoring_recognition_signature"] = current_signature
    meta["monitoring_recognition_updated_at"] = _now()
    meta["monitoring_recognition_source_title_source"] = fields.get("title_source") or "unavailable"
    if fields.get("title_source") == "youtube_metadata" and fields["title"]:
        meta["original_youtube_title"] = meta.get("original_youtube_title") or fields["title"]
    if fields["channel_title"]:
        meta["channel_title"] = meta.get("channel_title") or fields["channel_title"]
    # Persist only supplied/source-derived metadata; no timezone is invented.
    db.update("source_videos", int(video_id), {"source_meta_json": meta})


def _mark_processing(video_id: int) -> dict | None:
    with _LOCK:
        state = _read_state()
        item = state.setdefault("items", {}).get(str(video_id))
        if not isinstance(item, dict):
            return None
        item["status"] = "processing"
        item["attempt_count"] = int(item.get("attempt_count") or 0) + 1
        item["started_at"] = _now()
        item["updated_at"] = _now()
        item["last_error"] = None
        _save_state(state)
        return dict(item)


def _mark_finished(video_id: int) -> None:
    with _LOCK:
        state = _read_state()
        item = state.setdefault("items", {}).get(str(video_id))
        if isinstance(item, dict):
            item.update({"status": "completed", "completed_at": _now(), "updated_at": _now(),
                         "next_retry_at": None, "last_error": None})
            _save_state(state)


def _mark_failed(video_id: int, error: Exception, attempts: int) -> None:
    delays = (10, 45, 120)
    with _LOCK:
        state = _read_state()
        item = state.setdefault("items", {}).get(str(video_id))
        if not isinstance(item, dict):
            return
        item["last_error"] = f"{type(error).__name__}: {error}"[:600]
        item["updated_at"] = _now()
        if MAX_ATTEMPTS == 0 or attempts < MAX_ATTEMPTS:
            delay = delays[min(max(0, attempts - 1), len(delays) - 1)]
            item["status"] = "retry_wait"
            item["next_retry_at"] = time.time() + delay
        else:
            item["status"] = "failed"
            item["next_retry_at"] = None
        _save_state(state)


def _next_job() -> int | None:
    now = time.time()
    with _LOCK:
        state = _read_state()
        candidates = []
        for key, item in state.get("items", {}).items():
            if not isinstance(item, dict):
                continue
            status = item.get("status")
            if status == "queued" or (status == "retry_wait" and float(item.get("next_retry_at") or 0) <= now):
                candidates.append((str(item.get("enqueued_at") or ""), int(item.get("video_id") or key)))
        candidates.sort()
        return candidates[0][1] if candidates else None


def process_one(video_id: int) -> dict:
    item = _mark_processing(int(video_id))
    if not item:
        raise KeyError(f"Video ID {video_id} tidak ada di antrean pengenalan.")
    try:
        _process_video(int(video_id), str(item.get("input_signature") or ""))
        _mark_finished(int(video_id))
        return get_video_status(video_id) or {"video_id": int(video_id), "status": "completed"}
    except Exception as exc:
        _mark_failed(int(video_id), exc, int(item.get("attempt_count") or 1))
        raise



def _background_resource_headroom() -> bool:
    """Allow auxiliary scans only when desktop and production headroom are healthy."""
    try:
        from ..core.uaip.resources import resource_snapshot
        snapshot = resource_snapshot()
        summary = snapshot.get("summary") or {}
        cpu = float(summary.get("cpu_load_percent") if summary.get("cpu_load_percent") is not None else 100.0)
        ram = float(summary.get("available_ram_gb") or 0.0)
        return cpu < 60.0 and ram >= 4.0
    except Exception:
        return False

def _worker_loop() -> None:
    last_discovery = 0.0
    while not _STOP.is_set():
        try:
            from .process_control import is_paused
            if is_paused():
                _WAKE.wait(timeout=5.0)
                _WAKE.clear()
                continue
        except Exception:
            pass
        now = time.time()
        if now - last_discovery >= _discovery_seconds():
            try:
                enqueue_library()
            except Exception as exc:
                log.warning("Rekonsiliasi antrean pengenalan metadata gagal: %s", exc)
            last_discovery = now
        video_id = _next_job()
        if video_id is not None:
            if not _background_resource_headroom():
                _STOP.wait(30.0)
                continue
            try:
                from ..core.uaip.admission import maintenance_slot
                with maintenance_slot(wait_seconds=0.5) as allowed:
                    if not allowed:
                        _STOP.wait(15.0)
                        continue
                    process_one(video_id)
            except Exception as exc:
                log.warning("Pengenalan metadata video ID %s gagal: %s", video_id, exc)
            _STOP.wait(_delay_seconds())
            continue
        _WAKE.wait(timeout=min(30.0, _discovery_seconds()))
        _WAKE.clear()


def start_worker() -> dict:
    global _THREAD
    with _LOCK:
        if _THREAD and _THREAD.is_alive():
            return {"started": False, "state": "running"}
        _STOP.clear()
        state = _read_state()
        for item in state.get("items", {}).values():
            if isinstance(item, dict) and item.get("status") == "processing":
                item["status"] = "queued"
                item["updated_at"] = _now()
        _save_state(state)
        _THREAD = threading.Thread(target=_worker_loop, name="monitoring-recognition-queue", daemon=True)
        _THREAD.start()
    try:
        summary = enqueue_library()
    except Exception as exc:
        log.warning("Inisialisasi antrean pengenalan metadata dilewati: %s", exc)
        summary = {"error": str(exc)}
    _WAKE.set()
    return {"started": True, "state": "running", **summary}


def stop_worker(wait: bool = False) -> None:
    _STOP.set()
    _WAKE.set()
    if wait and _THREAD and _THREAD.is_alive():
        _THREAD.join(timeout=3.0)


def get_video_status(video_id: int) -> dict | None:
    with _LOCK:
        item = _read_state().get("items", {}).get(str(int(video_id)))
        return dict(item) if isinstance(item, dict) else None


def retry_video(video_id: int) -> dict:
    item = enqueue_video(int(video_id), force=True)
    if item.get("status") == "unavailable":
        raise FileNotFoundError(item.get("error") or "Video tidak tersedia.")
    _WAKE.set()
    return item


def retry_failed() -> dict:
    with _LOCK:
        state = _read_state()
        ids = [int(item.get("video_id") or key) for key, item in state.get("items", {}).items()
               if isinstance(item, dict) and item.get("status") == "failed"]
    retried = 0
    for video_id in ids:
        try:
            retry_video(video_id)
            retried += 1
        except FileNotFoundError:
            continue
    return {"retried": retried, "failed_found": len(ids)}


def queue_status(limit: int = 200) -> dict:
    with _LOCK:
        state = _read_state()
        items = [dict(item) for item in state.get("items", {}).values() if isinstance(item, dict)]
    items.sort(key=lambda item: item.get("updated_at") or item.get("enqueued_at") or "", reverse=True)
    counts = {name: 0 for name in ("queued", "processing", "retry_wait", "completed", "failed")}
    for item in items:
        if item.get("status") in counts:
            counts[item["status"]] += 1
    return {"items": items[:max(1, min(500, int(limit)))], "counts": counts, "total": len(items),
            "worker_running": bool(_THREAD and _THREAD.is_alive()), "delay_seconds": _delay_seconds(),
            "discovery_interval_seconds": _discovery_seconds(), "max_attempts": MAX_ATTEMPTS,
            "updated_at": state.get("updated_at")}
