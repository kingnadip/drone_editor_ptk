"""Background worker antrean batch.

* Dispatcher menjalankan 1–3 analisis global sesuai kapasitas perangkat.
* Pemerataan simpul unik: satu video aktif per simpul, satu per proyek, dan satu
  per batch; slot paralel diisi dari proyek dan simpul transportasi yang berbeda.
* Setiap video dianalisis terpisah; kegagalan satu video tidak menghentikan video lain.
* Jeda: video yang sedang berjalan diselesaikan, video berikutnya tidak dimulai.
* Batal: video yang sedang berjalan dihentikan secara kooperatif.
"""
from __future__ import annotations

import os
import math
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from ..core.logging_setup import get_logger
from ..core.templates_config import get_template, resolve_route
from ..database import db
from ..services import ai_service, batch_service, hardware_service, video_service

log = get_logger("worker")

_cancel_flags: dict[int, threading.Event] = {}
_active: set[int] = set()
_active_nodes: dict[str, set[int]] = {}
_active_projects: dict[int, set[int]] = {}
_active_batches: dict[int, set[int]] = {}
_active_context: dict[int, tuple[int, int, tuple[str, ...]]] = {}
_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None
_proxy_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="trimmer-proxy")
_thread: threading.Thread | None = None
_watchdog_thread: threading.Thread | None = None
_stop = threading.Event()
_watchdog_stop = threading.Event()
_dispatcher_wakeup = threading.Event()
_worker_activity: dict[int, dict] = {}
_watchdog_last_tick_at: str | None = None
_watchdog_last_tick_seconds: float | None = None
_watchdog_last_error: str | None = None
_watchdog_last_recovered = 0
_watchdog_ticks = 0
_dispatcher_scan_cursor = 0
_DISPATCHER_PAGE_SIZE = 750
_detector_cache: dict = {}
_detector_lock = threading.Lock()
_detector_worker_local = threading.local()
_detector_clone_lock = threading.Lock()
_thread_limit_lock = threading.Lock()
_SOFT_REVIEW_FLAGS = {"AREA_NOT_VERIFIED"}
_CAPACITY_ANNOTATION_LOCK = threading.Lock()
_CAPACITY_ANNOTATION_LAST_AT = 0.0
_CAPACITY_ANNOTATION_LAST_MESSAGE = ""
_COMPLETED_SLOT_CACHE_LOCK = threading.RLock()
_COMPLETED_SLOT_BUILD_LOCK = threading.Lock()
_COMPLETED_SLOT_CACHE = None
_COMPLETED_SLOT_CACHE_AT = 0.0
_COMPLETED_SLOT_CACHE_TTL_SECONDS = 300.0
_COMPLETED_SLOT_OVERLAY = {}
_COMPLETED_NODE_OVERLAY = {}
_COMPLETED_LEGACY_NODE_OVERLAY = {}


def _monitoring_config_signature(cfg: dict) -> tuple:
    nodes = tuple(sorted(str(value) for value in (cfg.get("nodes") or [])))
    aliases = cfg.get("aliases") if isinstance(cfg.get("aliases"), dict) else {}
    alias_items = tuple(sorted((str(key), str(value)) for key, value in aliases.items()))
    # Completed-slot cache is process-local but tests, portable migrations and
    # multi-root maintenance can switch the active SQLite path in one process.
    # Include the database identity so a cache from a retired data root is never
    # reused for the current workspace.
    try:
        database_identity = str(db.paths.database.resolve())
    except Exception:
        database_identity = str(db.paths.database)
    return nodes, alias_items, database_identity


def _merge_completed_slot_overlay(processed_slots: set, legacy_nodes: set, processed_nodes: set) -> None:
    now_epoch = time.time()
    history_floor = now_epoch - 90 * 86400
    recent_floor = now_epoch - 3600
    for slot_key, finished_epoch in list(_COMPLETED_SLOT_OVERLAY.items()):
        if finished_epoch < history_floor:
            _COMPLETED_SLOT_OVERLAY.pop(slot_key, None)
        else:
            processed_slots.add(slot_key)
    for node_key, finished_epoch in list(_COMPLETED_NODE_OVERLAY.items()):
        if finished_epoch < recent_floor:
            _COMPLETED_NODE_OVERLAY.pop(node_key, None)
        else:
            processed_nodes.add(node_key)
    for node_key, finished_epoch in list(_COMPLETED_LEGACY_NODE_OVERLAY.items()):
        if finished_epoch < recent_floor:
            _COMPLETED_LEGACY_NODE_OVERLAY.pop(node_key, None)
        else:
            legacy_nodes.add(node_key)


def _load_completed_slot_context(cfg: dict, history_cutoff: str) -> tuple[set, set, set]:
    with _COMPLETED_SLOT_BUILD_LOCK:
        return _load_completed_slot_context_serial(cfg, history_cutoff)


def _load_completed_slot_context_serial(cfg: dict, history_cutoff: str) -> tuple[set, set, set]:
    """Cache the 90-day uniqueness projection; merge in-process completions immediately."""
    global _COMPLETED_SLOT_CACHE, _COMPLETED_SLOT_CACHE_AT
    signature = _monitoring_config_signature(cfg)
    now = time.monotonic()
    with _COMPLETED_SLOT_CACHE_LOCK:
        cached = _COMPLETED_SLOT_CACHE
        if (cached is not None and cached.get("signature") == signature
                and now - _COMPLETED_SLOT_CACHE_AT < _COMPLETED_SLOT_CACHE_TTL_SECONDS):
            processed_slots = set(cached["processed_slots"])
            legacy_nodes = set(cached["legacy_processed_nodes"])
            processed_nodes = set(cached["processed_nodes"])
            _merge_completed_slot_overlay(processed_slots, legacy_nodes, processed_nodes)
            return processed_slots, legacy_nodes, processed_nodes

    try:
        from ..services.monitoring_dashboard import canonical_node_key, registered_nodes_for_values
        from ..services.hourly_slot import row_event_slot_keys
        rows = db.query("""SELECT v.location_name,v.filename,v.source_meta_json,v.metadata_json,
                COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date,
                COALESCE(NULLIF(v.event_time,''),g.event_time) AS event_time,
                p.name AS project_name,p.location_name AS project_location,MAX(a.finished_at) AS finished_at
            FROM analysis_jobs a JOIN source_videos v ON v.id=a.video_id
            LEFT JOIN location_groups g ON g.id=v.location_group_id
            JOIN projects p ON p.id=v.project_id
            WHERE a.status='done' AND a.finished_at>=? GROUP BY v.id""", (history_cutoff,))
        processed_slots = set()
        legacy_nodes = set()
        processed_nodes = set()
        recent_floor = time.time() - 3600
        for row in rows:
            matched = registered_nodes_for_values(
                row.get("location_name"), row.get("project_location"), row.get("project_name"),
                row.get("filename"), row.get("source_meta_json"), row.get("metadata_json"), cfg=cfg)
            if matched:
                node_keys = {canonical_node_key(name, cfg) for name in matched}
            else:
                name = row.get("location_name") or row.get("project_location") or row.get("project_name") or ""
                node_keys = {canonical_node_key(name, cfg)} if name else set()
            node_keys = {value for value in node_keys if value}
            finished_at = row.get("finished_at")
            try:
                finished_epoch = datetime.fromisoformat(str(finished_at)).timestamp() if finished_at else 0.0
            except (ValueError, TypeError, OverflowError):
                finished_epoch = 0.0
            if finished_epoch >= recent_floor:
                processed_nodes.update(node_keys)
            row_slots = row_event_slot_keys(node_keys, row)
            if row_slots:
                processed_slots.update(row_slots)
            elif finished_epoch >= recent_floor:
                legacy_nodes.update(node_keys)
        with _COMPLETED_SLOT_CACHE_LOCK:
            _merge_completed_slot_overlay(processed_slots, legacy_nodes, processed_nodes)
            _COMPLETED_SLOT_CACHE = {
                "signature": signature,
                "processed_slots": set(processed_slots),
                "legacy_processed_nodes": set(legacy_nodes),
                "processed_nodes": set(processed_nodes),
            }
            _COMPLETED_SLOT_CACHE_AT = time.monotonic()
        return processed_slots, legacy_nodes, processed_nodes
    except Exception:
        log.exception("Riwayat slot analisis 90 hari gagal diperbarui; memakai snapshot terakhir.")
        with _COMPLETED_SLOT_CACHE_LOCK:
            cached = _COMPLETED_SLOT_CACHE
            if cached is not None:
                processed_slots = set(cached.get("processed_slots") or ())
                legacy_nodes = set(cached.get("legacy_processed_nodes") or ())
                processed_nodes = set(cached.get("processed_nodes") or ())
            else:
                processed_slots, legacy_nodes, processed_nodes = set(), set(), set()
            _merge_completed_slot_overlay(processed_slots, legacy_nodes, processed_nodes)
        return processed_slots, legacy_nodes, processed_nodes


def _remember_completed_event_slot(item_id: int, video: dict) -> None:
    """Make a newly committed event slot visible to the dispatcher before its next DB refresh."""
    try:
        with _lock:
            context = _active_context.get(int(item_id))
        if not context:
            context = _context_for_item(int(item_id))
        node_keys = set(context[2] if context else ())
        if not node_keys:
            return
        slot_row = dict(video or {})
        metadata = db.query_one("""SELECT COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date,
                COALESCE(NULLIF(v.event_time,''),g.event_time) AS event_time
            FROM batch_items i JOIN source_videos v ON v.id=i.video_id
            LEFT JOIN location_groups g ON g.id=v.location_group_id WHERE i.id=?""", (int(item_id),)) or {}
        slot_row.update(metadata)
        from ..services.hourly_slot import row_event_slot_keys
        slots = row_event_slot_keys(node_keys, slot_row)
        finished_epoch = time.time()
        with _COMPLETED_SLOT_CACHE_LOCK:
            for slot_key in slots:
                _COMPLETED_SLOT_OVERLAY[slot_key] = finished_epoch
            for node_key in node_keys:
                _COMPLETED_NODE_OVERLAY[str(node_key)] = finished_epoch
                if not slots:
                    _COMPLETED_LEGACY_NODE_OVERLAY[str(node_key)] = finished_epoch
            if _COMPLETED_SLOT_CACHE is not None:
                _COMPLETED_SLOT_CACHE.setdefault("processed_slots", set()).update(slots)
                _COMPLETED_SLOT_CACHE.setdefault("processed_nodes", set()).update(node_keys)
                if not slots:
                    _COMPLETED_SLOT_CACHE.setdefault("legacy_processed_nodes", set()).update(node_keys)
    except Exception:
        log.warning("Tidak dapat memperbarui cache slot selesai untuk item %s; sinkronisasi DB berikutnya akan memulihkan.", item_id, exc_info=True)


_dispatcher_diagnostics = {
    "last_tick_at": None, "last_tick_seconds": None, "last_dispatched": 0,
    "last_error": None, "ticks": 0,
    "last_candidate_rows": 0, "last_owned_candidates": 0,
    "last_query_seconds": 0.0, "last_rank_seconds": 0.0,
    "last_dispatch_seconds": 0.0, "last_owner_cache_hits": 0,
    "last_owner_cache_misses": 0, "last_priority_cache_hits": 0,
    "last_priority_cache_misses": 0, "last_effective_global_limit": 0,
    "last_cluster_slot_status": {},
    "last_shared_slot_status": {},
}


def _classify_analysis_error(exc: Exception, stage: str, video_path: str | None = None) -> dict:
    """Give the operator an actionable failure code and avoid futile retries.

    Most decoder/metadata defects are deterministic and should not be retried
    repeatedly. Transient file locks, I/O failures, and timeouts remain retryable.
    """
    message = str(exc or "Kesalahan tidak diketahui")[:1000]
    low = message.casefold()
    if isinstance(exc, LookupError):
        code, retryable = "QUEUE_REFERENCE_MISSING", False
        recommendation = "Item batch, batch induk, atau referensi video tidak ditemukan. Sinkronkan ulang video ke batch atau hapus item yatim dari daftar sumber."
    elif isinstance(exc, ValueError) and "template" in low:
        code, retryable = "ANALYSIS_TEMPLATE_INVALID", False
        recommendation = "Pilih template analisis yang tersedia untuk video/batch ini, simpan pengaturan, lalu jalankan analisis ulang."
    elif isinstance(exc, FileNotFoundError) or (video_path and not Path(video_path).is_file()):
        code, retryable = "SOURCE_FILE_NOT_FOUND", False
        recommendation = "Periksa path sumber dan pastikan file belum dipindah atau dihapus. Tambahkan kembali path yang benar."
    elif any(token in low for token in ("ffmpeg tidak ditemukan", "ffprobe tidak ditemukan", "ffmpeg executable")):
        code, retryable = "MEDIA_RUNTIME_MISSING", False
        recommendation = "Pasang FFmpeg full build ke PATH. Pastikan ffmpeg.exe dan ffprobe.exe tersedia; Trimmer juga memakai fallback OpenCV untuk metadata dasar."
    elif any(token in low for token in ("metadata video gagal dibaca", "tidak ada stream video", "durasi video tidak dapat dibaca", "frame video tidak dapat dibaca", "tidak dapat membuka stream video", "codec tidak didukung", "invalid data found", "scan video tidak lengkap")):
        code, retryable = "VIDEO_DECODE_FAILED", False
        recommendation = "Pastikan file memiliki stream video yang utuh dan codec dapat dibaca OpenCV/FFmpeg. Coba transkode salinan ke MP4 H.264; file sumber asli tidak diubah."
    elif isinstance(exc, MemoryError) or "out of memory" in low or "cannot allocate memory" in low:
        code, retryable = "INSUFFICIENT_MEMORY", False
        recommendation = "Tutup aplikasi lain, turunkan concurrency ke 1, atau gunakan proxy/resolusi lebih rendah sebelum analisis ulang."
    elif isinstance(exc, (TimeoutError, ConnectionError)) or any(token in low for token in ("database is locked", "disk i/o error", "temporarily unavailable", "sharing violation", "being used by another process")):
        code, retryable = "TEMPORARY_IO_FAILURE", True
        recommendation = "Pastikan file tidak sedang dipindah/ditulis aplikasi lain dan ruang disk cukup. Sistem akan mencoba ulang dengan jeda bertahap."
    elif isinstance(exc, PermissionError):
        code, retryable = "FILE_ACCESS_TEMPORARY", True
        recommendation = "Periksa izin baca file dan folder data serta pastikan file tidak dikunci aplikasi lain."
    else:
        code, retryable = "ANALYSIS_RUNTIME_ERROR", True
        recommendation = "Periksa log di DVP_LOG_DIR/app.log untuk traceback lengkap. Kegagalan yang sama setelah retry perlu diperiksa sebagai masalah runtime/model atau format media."

    return {
        "code": code, "retryable": retryable,
        "stage": (str(stage or "Tahap tidak tercatat")[:180]),
        "message": message,
        "recommendation": recommendation,
    }


def _finite_number(value, default: float = 0.0, low: float | None = None, high: float | None = None) -> float:
    try:
        result = float(value)
        if not math.isfinite(result):
            result = float(default)
    except (TypeError, ValueError, OverflowError):
        result = float(default)
    if low is not None:
        result = max(float(low), result)
    if high is not None:
        result = min(float(high), result)
    return result


def _json_default(value):
    """Serialize NumPy scalars/arrays and pathlib values in candidate metadata."""
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            pass
    if hasattr(value, "tolist"):
        try:
            return value.tolist()
        except Exception:
            pass
    if hasattr(value, "as_posix"):
        return value.as_posix()
    return str(value)


def _normalize_candidate(raw, duration: float) -> dict | None:
    """Normalize old/new candidate contracts so one optional metric cannot fail a video."""
    if not isinstance(raw, dict):
        return None
    start = _finite_number(raw.get("start", raw.get("t_start")), -1)
    end = _finite_number(raw.get("end", raw.get("t_end")), -1)
    if start < 0 or end <= start:
        return None
    if duration > 0:
        start = min(start, duration)
        end = min(end, duration)
    if end <= start:
        return None
    direction = str(raw.get("direction") or raw.get("ai_direction") or "outbound").lower()
    if direction in {"return", "inbound", "back", "kembali"}:
        direction = "return"
    else:
        direction = "outbound"
    point = str(raw.get("point_code") or raw.get("ai_point_code") or "?").strip()[:24] or "?"
    features = dict(raw.get("features") if isinstance(raw.get("features"), dict) else {})
    # Preserve the template-bound area contract in the durable candidate row.
    # The editorial planner reads only candidate_segments.features_json; keeping
    # these fields at the transient AI result root caused target_bound=False and
    # silently blocked otherwise reviewable transport shots after commit.
    for key in ("target_cues", "exclude_cues"):
        value = raw.get(key)
        if isinstance(value, (list, tuple)) and value:
            features.setdefault(key, list(value))
    if raw.get("template_area_required") is not None:
        features.setdefault("template_area_required", bool(raw.get("template_area_required")))
    if raw.get("template_point_name"):
        features.setdefault("template_point_name", str(raw.get("template_point_name")))
    if raw.get("candidate_status"):
        features.setdefault("candidate_status", str(raw.get("candidate_status")))
    span = end - start
    return {
        **raw,
        "point_code": point,
        "direction": direction,
        "start": round(start, 3),
        "end": round(end, 3),
        "quality_score": _finite_number(raw.get("quality_score"), 0.50, 0.0, 1.0),
        "relevance_score": _finite_number(raw.get("relevance_score"), 0.35, 0.0, 1.0),
        "stability_score": _finite_number(raw.get("stability_score"), 0.50, 0.0, 1.0),
        "sharpness_score": _finite_number(raw.get("sharpness_score"), 0.50, 0.0, 1.0),
        "activity_score": _finite_number(raw.get("activity_score"), 0.0, 0.0, 1.0),
        "object_density": (None if raw.get("object_density") is None else
                           _finite_number(raw.get("object_density"), 0.0, 0.0, 1.0)),
        "confidence": _finite_number(raw.get("confidence"), 0.40, 0.0, 1.0),
        "recommended_duration": _finite_number(raw.get("recommended_duration"), min(span, 8.0), 0.1, span),
        "reason": str(raw.get("reason") or "Kandidat dinilai dari kualitas dan kontinuitas footage")[:1200],
        "features": features,
        "traffic_suggestion": raw.get("traffic_suggestion"),
        "needs_verification": bool(raw.get("needs_verification", True)),
        "is_turnaround": bool(raw.get("is_turnaround", False)),
    }


def _worker_stall_timeout_seconds() -> int:
    try:
        configured = int(os.environ.get("DVP_TRIMMER_STALL_TIMEOUT_SECONDS", "1200"))
    except (TypeError, ValueError, OverflowError):
        configured = 1200
    return max(300, min(7200, configured))


def _touch_worker_activity(item_id: int, *, stage: str | None = None,
                           progress: float | None = None, phase: str | None = None) -> None:
    """Record real worker progress independently of browser polling."""
    now = time.time()
    current = threading.current_thread()
    with _lock:
        row = _worker_activity.setdefault(int(item_id), {
            "item_id": int(item_id), "started_at": now,
        })
        row["last_progress_at"] = now
        row["last_progress_monotonic"] = time.monotonic()
        row["thread_name"] = current.name
        row["thread_ident"] = current.ident
        if stage is not None:
            row["stage"] = str(stage)[:240]
        if progress is not None:
            try:
                row["progress"] = round(max(0.0, min(1.0, float(progress))), 4)
            except (TypeError, ValueError):
                pass
        if phase is not None:
            row["phase"] = str(phase)
        row.setdefault("watchdog_cancel_requested_at", None)


def _worker_activity_snapshot() -> dict:
    now = time.time()
    timeout = _worker_stall_timeout_seconds()
    with _lock:
        rows = [dict(value) for _, value in sorted(_worker_activity.items())]
    rendered = []
    suspected = 0
    cancel_requested = 0
    for row in rows:
        last = float(row.get("last_progress_at") or row.get("started_at") or now)
        age = max(0.0, now - last)
        requested = bool(row.get("watchdog_cancel_requested_at"))
        suspected += int(row.get("phase") == "analysis" and age >= timeout and not requested)
        cancel_requested += int(requested)
        rendered.append({
            "item_id": int(row.get("item_id") or 0),
            "stage": row.get("stage"),
            "phase": row.get("phase"),
            "progress": row.get("progress"),
            "thread_name": row.get("thread_name"),
            "last_progress_at": datetime.fromtimestamp(last).astimezone().isoformat(timespec="seconds"),
            "seconds_since_progress": round(age, 1),
            "watchdog_cancel_requested": requested,
            "watchdog_reason": row.get("watchdog_reason"),
        })
    return {
        "worker_activity": rendered,
        "stall_watchdog": {
            "enabled": True,
            "timeout_seconds": timeout,
            "check_interval_seconds": 30,
            "active_workers": len(rendered),
            "suspected_stalls": suspected,
            "cancel_requested": cancel_requested,
        },
    }


def _watch_stalled_workers() -> int:
    """Request cooperative cancellation; never release a live worker reservation."""
    now = time.time()
    timeout = float(_worker_stall_timeout_seconds())
    stalled = []
    with _lock:
        for item_id in sorted(_active):
            activity = _worker_activity.get(int(item_id))
            if not activity or activity.get("phase") != "analysis":
                continue
            if activity.get("watchdog_cancel_requested_at"):
                continue
            last = float(activity.get("last_progress_at") or activity.get("started_at") or now)
            age = max(0.0, now - last)
            if age < timeout:
                continue
            cancel = _cancel_flags.get(int(item_id))
            if cancel is None or cancel.is_set():
                continue
            reason = (f"Worker Trimmer tidak melaporkan progres selama {int(age)} detik "
                      f"pada tahap {activity.get('stage') or 'tidak diketahui'}. "
                      "Permintaan penghentian kooperatif dikirim; reservasi tetap dipegang "
                      "sampai worker benar-benar keluar.")
            cancel.set()
            activity["watchdog_cancel_requested_at"] = now
            activity["watchdog_reason"] = reason
            activity["watchdog_age_seconds"] = round(age, 1)
            stalled.append((int(item_id), reason, age))
    for item_id, reason, age in stalled:
        try:
            db.update("batch_items", item_id, {
                "stage": f"Watchdog: pemulihan worker · tidak ada progres {int(age)} detik",
                "error": reason[:800],
                "error_code": "WORKER_PROGRESS_STALLED",
                "error_stage": "Watchdog progres Trimmer",
                "error_recommendation": "Worker diminta berhenti pada checkpoint aman. Jika masih macet, periksa log backend dan decoder sumber.",
                "defer_reason": reason[:800],
                "defer_kind": "watchdog",
                "retry_after": time.time() + 60,
            })
        except Exception:
            log.exception("Watchdog tidak dapat menulis diagnosis item Trimmer #%s", item_id)
        log.error("Watchdog meminta pemulihan item Trimmer #%s setelah %.0f detik tanpa progres",
                  item_id, age)
    return len(stalled)


def _watchdog_loop() -> None:
    global _watchdog_last_tick_at, _watchdog_last_tick_seconds
    global _watchdog_last_error, _watchdog_last_recovered, _watchdog_ticks
    while not _watchdog_stop.wait(30.0):
        if _stop.is_set():
            break
        started = time.monotonic()
        error = None
        recovered = 0
        try:
            from ..services.process_control import is_paused
            if not is_paused():
                recovered = _watch_stalled_workers()
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:240]}"
            log.exception("Trimmer progress watchdog gagal; dispatcher tetap berjalan")
        finally:
            with _lock:
                _watchdog_last_tick_at = datetime.now().astimezone().isoformat(timespec="seconds")
                _watchdog_last_tick_seconds = round(time.monotonic() - started, 3)
                _watchdog_last_error = error
                _watchdog_last_recovered = int(recovered or 0)
                _watchdog_ticks += 1
            try:
                db.close_thread_conn()
            except Exception:
                pass


def _start_watchdog() -> None:
    global _watchdog_thread
    if _watchdog_thread and _watchdog_thread.is_alive():
        return
    _watchdog_stop.clear()
    _watchdog_thread = threading.Thread(
        target=_watchdog_loop, name="trimmer-progress-watchdog", daemon=True
    )
    _watchdog_thread.start()


def request_cancel(item_id: int) -> None:
    with _lock:
        ev = _cancel_flags.get(item_id)
    if ev:
        ev.set()


def active_items() -> list[int]:
    with _lock:
        return sorted(_active)


def _get_detector(allow_pretrained_download: bool = True) -> ai_service.Detector:
    """Return the validated local ensemble when available; never use arbitrary ONNX files."""
    from ..services.ai_service import _RTDETRV4_STATE, _YOLOX_S_STATE, _PRETRAINED_DETECTOR_NAME
    primary_path = ai_service.paths.models / _PRETRAINED_DETECTOR_NAME
    secondary_path = ai_service.paths.models / "object_detection_yolox_2022nov.onnx"
    rtdetr_path = ai_service.paths.models / "LibreRTDETRv4s.onnx"
    def file_key(path):
        try:
            stat = path.stat()
            return (stat.st_size, stat.st_mtime_ns)
        except OSError:
            return (0, 0)
    try:
        registered_key = tuple((int(row.get("id") or 0), str(row.get("path") or ""),
                                bool(row.get("enabled")), str(row.get("params")), bool(row.get("validated")), file_key(Path(str(row.get("path") or ""))))
                               for row in db.query("SELECT id,path,enabled,params_json,validated FROM model_configurations WHERE kind='detector' ORDER BY id"))
    except Exception:
        registered_key = ()
    key = ("validated-ensemble",
           bool(_RTDETRV4_STATE.get("ready")), bool(_YOLOX_S_STATE.get("ready")),
           file_key(rtdetr_path), file_key(primary_path), file_key(secondary_path), registered_key)
    with _detector_lock:
        if _detector_cache.get("key") != key:
            detector = ai_service.load_ensemble_detector(use_cuda=False)
            if not getattr(detector, "available", False):
                try:
                    ai_service.start_detector_bootstrap()
                except Exception as exc:  # noqa: BLE001
                    log.warning("Bootstrap detector lokal belum tersedia: %s", exc)
                detector = ai_service.Detector()
            _detector_cache["key"] = key
            _detector_cache["det"] = detector
            _detector_cache["worker_owner"] = None
        return _detector_cache["det"]


def _get_worker_detector() -> ai_service.Detector:
    """Use one validated model session per analysis thread when supported."""
    base = _get_detector()
    cache_key = (_detector_cache.get("key"), id(base))
    if getattr(_detector_worker_local, "key", None) == cache_key:
        return _detector_worker_local.detector
    with _detector_clone_lock:
        try:
            owner = _detector_cache.get("worker_owner")
            current_worker = threading.current_thread()
            if owner is None or owner is current_worker:
                # Reuse the validated base session for the first worker. Only
                # additional workers create independent ONNX/OpenCV sessions,
                # avoiding one unnecessary extra copy of the model in RAM.
                _detector_cache["worker_owner"] = current_worker
                clone = base
            else:
                clone = ai_service.clone_detector_for_worker(base)
        except Exception as exc:
            # The base detector remains protected by its inference lock; a
            # failed clone must not change the model or interrupt analysis.
            log.warning("Isolasi sesi detector worker gagal; memakai sesi tervalidasi bersama: %s", str(exc)[:220])
            clone = base
    _detector_worker_local.key = cache_key
    _detector_worker_local.detector = clone
    return clone


def _limit_threads(concurrency: int) -> None:
    """Share CPU cores across active videos instead of giving each model all cores."""
    try:
        import cv2
        from ..core.uaip.resources import resource_snapshot
        snapshot = resource_snapshot()
        summary = snapshot.get("summary") or {}
        physical = int(summary.get("cpu_physical_cores") or 2)
        recommended = int((snapshot.get("recommendations") or {}).get("cpu_inference_threads") or 1)
        with _lock:
            active_workers = max(1, min(3, len(_active)))
        # Respect both physical-core sharing and the central resource governor.
        # The previous calculation could assign 3 threads to a worker while the
        # governor had already limited the workstation to 1–2 inference threads.
        target_workers = max(active_workers, 3 if int(summary.get("total_ram_gb") or 0) <= 20 else min(3, int(concurrency or 3)))
        per_worker_threads = max(1, min(4, recommended, (physical - 1) // target_workers))
        with _thread_limit_lock:
            for name in ("DVP_CPU_INFERENCE_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                         "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
                os.environ[name] = str(per_worker_threads)
            os.environ["OMP_WAIT_POLICY"] = "PASSIVE"
            os.environ["KMP_BLOCKTIME"] = "0"
            cv2.setNumThreads(per_worker_threads)
    except Exception:  # noqa: BLE001
        pass


# ====================================================================== proses satu video
def _release_active_item(item_id: int) -> None:
    with _lock:
        _active.discard(item_id)
        context = _active_context.pop(int(item_id), None)
        if context:
            batch_id, project_id, _node_key = context
            for mapping, key in ((_active_batches, batch_id), (_active_projects, project_id)):
                ids = mapping.get(int(key))
                if ids is not None:
                    ids.discard(int(item_id))
                    if not ids:
                        mapping.pop(int(key), None)
        for node_key, active_ids in list(_active_nodes.items()):
            if isinstance(active_ids, set):
                active_ids.discard(item_id)
                if not active_ids:
                    _active_nodes.pop(node_key, None)
            elif active_ids == item_id:  # compatibility with a live pre-upgrade worker map
                _active_nodes.pop(node_key, None)


def _register_active_node(node_key: str, item_id: int) -> None:
    if not node_key:
        return
    active_ids = _active_nodes.get(node_key)
    if not isinstance(active_ids, set):
        active_ids = set() if active_ids is None else {int(active_ids)}
        _active_nodes[node_key] = active_ids
    active_ids.add(int(item_id))


def _active_node_count(node_key: str) -> int:
    if not node_key:
        return 0
    active_ids = _active_nodes.get(node_key, set())
    return len(active_ids) if isinstance(active_ids, set) else (1 if active_ids else 0)


def _active_project_count(project_id: int) -> int:
    ids = _active_projects.get(int(project_id), set())
    return len(ids) if isinstance(ids, set) else (1 if ids else 0)


def _active_batch_count(batch_id: int) -> int:
    ids = _active_batches.get(int(batch_id), set())
    return len(ids) if isinstance(ids, set) else (1 if ids else 0)


def _register_active_context(item_id: int, batch_id: int, project_id: int, node_key: str | tuple | list) -> None:
    """Reserve a source across its batch, project, and every matched master node."""
    item_id, batch_id, project_id = int(item_id), int(batch_id), int(project_id)
    raw_keys = node_key if isinstance(node_key, (tuple, list, set)) else (node_key,)
    node_keys = tuple(dict.fromkeys(str(value or "__unknown_node__") for value in raw_keys if str(value or "").strip()))
    if not node_keys:
        node_keys = ("__unknown_node__",)
    _active_context[item_id] = (batch_id, project_id, node_keys)
    _active_batches.setdefault(batch_id, set()).add(item_id)
    _active_projects.setdefault(project_id, set()).add(item_id)
    for value in node_keys:
        _register_active_node(value, item_id)


def _node_key_for_video(video_id: int) -> str:
    try:
        row=db.query_one("SELECT v.location_name,p.name AS project_name,p.location_name AS project_location FROM source_videos v JOIN projects p ON p.id=v.project_id WHERE v.id=?",(video_id,)) or {}
        from ..services import multipc
        name=row.get('location_name') or row.get('project_location') or row.get('project_name') or ''
        from ..services.monitoring_dashboard import canonical_node_key
        return canonical_node_key(name) if name else '__unknown_node__'
    except Exception:
        return '__unknown_node__'


def _context_for_item(item_id: int) -> tuple[int, int, tuple[str, ...]] | None:
    """Resolve batch/project and every canonical node named by a source record."""
    row = db.query_one("""SELECT i.batch_id,b.project_id,v.location_name,v.filename,
                                v.source_meta_json,v.metadata_json,
                                p.name AS project_name,p.location_name AS project_location
                         FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
                         JOIN source_videos v ON v.id=i.video_id
                         JOIN projects p ON p.id=b.project_id WHERE i.id=?""", (int(item_id),))
    if not row:
        return None
    values = (row.get("location_name"), row.get("project_location"), row.get("project_name"),
              row.get("filename"), row.get("source_meta_json"), row.get("metadata_json"))
    try:
        from ..services.monitoring_dashboard import canonical_node_key, registered_nodes_for_values
        nodes = registered_nodes_for_values(*values)
        node_keys = tuple(dict.fromkeys(canonical_node_key(name) for name in nodes if name))
        if not node_keys:
            name = row.get("location_name") or row.get("project_location") or row.get("project_name") or ""
            node_keys = (canonical_node_key(name) if name else "__unknown_node__",)
    except Exception:
        name = row.get("location_name") or row.get("project_location") or row.get("project_name") or ""
        node_keys = (str(name or "__unknown_node__").strip().casefold(),)
    return int(row["batch_id"]), int(row["project_id"]), tuple(node_keys or ("__unknown_node__",))


def _make_proxy_background(video_id: int, source_path: str, height: int, nvenc_available: bool) -> None:
    """Generate optional browser proxies off the analysis worker and after production work."""
    try:
        from ..core.uaip.admission import slot
        current = db.get("source_videos", int(video_id)) or {}
        if current.get("proxy_path") and Path(current["proxy_path"]).is_file():
            return
        if not Path(source_path).is_file():
            return
        with slot(priority="background", role="proxy"):
            enc = "h264_nvenc" if nvenc_available else "libx264"
            output = video_service.make_proxy(source_path, video_service.proxy_path_for(video_id), height, enc)
            db.update("source_videos", int(video_id), {"proxy_path": output})
            log.info("Proxy preview selesai untuk video %s", video_id)
    except Exception as exc:
        log.warning("Proxy preview background video %s belum selesai: %s", video_id, str(exc)[:300])
    finally:
        db.close_thread_conn()


def _queue_direct_trimmer_export(video_id: int, analysis_job_id: int, result: dict) -> dict:
    """Persist the per-video direct-export handoff without bypassing operator settings."""
    settings = db.get_settings()
    if settings.get("auto_export_enabled", True) is False:
        result["trimmer_export"] = {
            "status": "disabled", "automatic": False,
            "message": "Ekspor otomatis dinonaktifkan melalui pengaturan; ekspor manual tetap tersedia.",
        }
        db.update("analysis_jobs", analysis_job_id, {"result_json": result})
        return result
    from ..services import trimmer_export
    direct_export = trimmer_export.request_export(int(video_id), allow_quality_fallback=False,
                                                  approve_duration_mismatch=False)
    result["trimmer_export"] = {
        "status": direct_export.get("status"),
        "export_id": direct_export.get("export_id"),
        "final_video_id": direct_export.get("final_video_id"),
        "message": direct_export.get("message"),
        "automatic": True,
    }
    db.update("analysis_jobs", analysis_job_id, {"result_json": result})
    log.info("Trimmer export handoff video %s: %s", video_id, direct_export.get("status"))
    return result


def _verify_admission_runtime() -> dict:
    """Fail visibly if this backend imported an obsolete/incomplete scheduler module."""
    from ..core.uaip import admission
    helper = getattr(admission, "_background_aging_seconds", None)
    if not callable(helper):
        raise RuntimeError(
            "ADMISSION_RUNTIME_MISMATCH: modul admission tidak menyediakan "
            f"_background_aging_seconds; loaded_from={getattr(admission, '__file__', 'unknown')}"
        )
    return {"module_file": str(Path(admission.__file__).resolve()),
            "aging_seconds": int(helper()), "helper_available": True}


def _recover_known_pre_admission_errors() -> int:
    """Requeue only the exact legacy helper NameError; preserve candidates and source media."""
    try:
        rows = db.query("""SELECT i.id FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
            WHERE i.status IN ('waiting','failed','analyzing') AND b.status IN ('queued','running','failed')
              AND lower(COALESCE(i.error,'')) LIKE '%_background_aging_seconds%'
              AND instr(lower(COALESCE(i.error,'')), 'not defined') > 0""")
    except Exception:
        log.exception("Tidak dapat membaca signature error admission lama")
        return 0
    recovered = 0
    for row in rows:
        try:
            db.execute("""UPDATE batch_items SET status='waiting', progress=0,
                error=NULL, error_code=NULL, error_stage=NULL, error_recommendation=NULL,
                retry_after=NULL, defer_reason=NULL, defer_kind=NULL,
                stage='Pemulihan Rev135.39: runtime admission dimuat ulang',
                queue_entered_at=COALESCE(queue_entered_at, ?), last_progress_at=?
                WHERE id=? AND lower(COALESCE(error,'')) LIKE '%_background_aging_seconds%'""",
                (time.time(), db.now_iso(), int(row['id'])))
            recovered += 1
        except Exception:
            log.exception("Gagal memulihkan item admission lama #%s", row.get('id'))
    if recovered:
        log.warning("Rev135.39 memulihkan %d item dari NameError admission lama; file dan evidence dipertahankan", recovered)
    return recovered


def _annotate_capacity_wait(reason: str) -> None:
    """Show why queued items cannot be dispatched without converting waits into failures."""
    global _CAPACITY_ANNOTATION_LAST_AT, _CAPACITY_ANNOTATION_LAST_MESSAGE
    now = time.time()
    message = str(reason or "Resource Trimmer belum tersedia")[:500]
    with _CAPACITY_ANNOTATION_LOCK:
        if now - _CAPACITY_ANNOTATION_LAST_AT < 30.0:
            return
        _CAPACITY_ANNOTATION_LAST_MESSAGE = message
        _CAPACITY_ANNOTATION_LAST_AT = now
    try:
        rows = db.query("""SELECT i.id, i.defer_reason FROM batch_items i
            JOIN batch_jobs b ON b.id=i.batch_id
            WHERE i.status='waiting' AND b.status IN ('running','queued')
              AND COALESCE(i.error,'')=''
              AND (i.defer_kind IS NULL OR i.defer_kind='resource')
            ORDER BY COALESCE(i.queue_entered_at, 0), i.id LIMIT 250""")
        changed = [("Menunggu resource: " + message[:220], message, db.now_iso(), int(row['id']))
                   for row in rows if str(row.get('defer_reason') or '') != message]
        if changed:
            # A telemetry update must not delay dispatch or perform 250 individual fsyncs.
            with db.transaction() as conn:
                conn.executemany("""UPDATE batch_items SET stage=?,defer_reason=?,defer_kind='resource',
                    last_progress_at=? WHERE id=? AND status='waiting' AND COALESCE(error,'')=''
                    AND (defer_kind IS NULL OR defer_kind='resource')""", changed)
    except Exception:
        log.exception("Tidak dapat menampilkan alasan resource pada antrean")


def process_item(item_id: int) -> None:
    from ..core.uaip.admission import AdmissionStopped, AdmissionDeferred, event_priority, slot
    from ..services import multipc
    with _lock:
        cancel = _cancel_flags.setdefault(item_id, threading.Event())
    _touch_worker_activity(item_id, stage="Menunggu slot resource bersama", phase="admission")
    try:
        item = db.get("batch_items", item_id)
        if item and "_background_aging_seconds" in str(item.get("error") or "").casefold() and "not defined" in str(item.get("error") or "").casefold():
            db.update("batch_items", item_id, {"error": None, "error_code": None, "error_stage": None,
                "error_recommendation": None, "retry_after": None, "defer_reason": None, "defer_kind": None,
                "stage": "Pemulihan Rev135.39: error admission lama dibersihkan"})
            item = db.get("batch_items", item_id)
        # A stale dispatcher reference is a deterministic queue-integrity issue,
        # not work that should occupy an AI admission slot or wait for capacity.
        if not item:
            _process_item_admitted(item_id)
            return
        if item and (db.get("batch_jobs", item["batch_id"]) or {}).get("status") == "cancelled":
            db.update("batch_items", item_id, {"status":"cancelled", "stage":"Dibatalkan"})
            return
        if item and not multipc.video_allowed(item["video_id"]):
            db.update("batch_items", item_id, {"status":"waiting", "stage":"Multi-PC: dimiliki PC lain"})
            return
        if item:
            queued_at = float(item.get("queue_entered_at") or time.time())
            if not item.get("queue_entered_at"):
                db.update("batch_items", item_id, {"queue_entered_at": queued_at})
            db.update("batch_items", item_id, {"stage":"Menunggu slot resource bersama"})
        else:
            queued_at = time.time()
        video_row=db.query_one("""SELECT COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date
            FROM source_videos v LEFT JOIN location_groups g ON g.id=v.location_group_id WHERE v.id=?""",(item.get('video_id'),)) if item else None
        priority=event_priority((video_row or {}).get('event_date'))
        class StopOrCancel:
            def is_set(self): return _stop.is_set() or cancel.is_set()
        with slot(stop_event=StopOrCancel(), priority=priority, role="trimmer",
                  defer_if_production=(priority == "background"), ignore_item_id=item_id,
                  wait_seconds=45, background_queued_at=(queued_at if priority == "background" else None)):
            if cancel.is_set(): raise AdmissionStopped("Cancelled before admission")
            from ..services import analysis_slot_leases
            context = _context_for_item(item_id)
            node_keys = context[2] if context else ("__unknown_node__",)
            cluster_lease = analysis_slot_leases.acquire(
                node_key=node_keys, job_id=item_id, video_id=item.get("video_id"),
                wait_seconds=3.0, stop_event=StopOrCancel(), on_lost=cancel.set)
            with cluster_lease:
                if cancel.is_set() or not cluster_lease.valid:
                    raise AdmissionStopped("Cluster analysis lease was lost before inference")
                _process_item_admitted(item_id)
    except AdmissionDeferred as exc:
        item = db.get("batch_items", item_id)
        if item and item.get("status") == "analyzing":
            reason = str(exc)[:800]
            priority_defer = "background job ditunda" in reason.casefold() or "event hari ini" in reason.casefold()
            queue_entered_at = float(item.get("queue_entered_at") or time.time())
            try:
                from ..core.uaip.admission import _background_aging_seconds
                aging_remaining = max(5.0, queue_entered_at + _background_aging_seconds() - time.time())
            except Exception:
                aging_remaining = 30.0
            delay = min(30.0, aging_remaining) if priority_defer else 15.0
            stage = ("Menunggu giliran produksi" if priority_defer else "Menunggu slot resource")
            update_values = {
                "status": "waiting", "stage": f"{stage} · {reason[:240]}", "progress": 0.0,
                "defer_reason": reason, "defer_kind": "priority" if priority_defer else "resource",
                "defer_count": int(item.get("defer_count") or 0) + 1,
                "retry_after": time.time() + delay, "last_progress_at": db.now_iso(),
            }
            # Rev135.37 could persist this missing-helper NameError as a generic
            # worker error. Remove that obsolete error when the repaired scheduler
            # next encounters the same durable queue row.
            old_error = str(item.get("error") or "")
            if (item.get("error_code") == "WORKER_PRE_ADMISSION_ERROR"
                    or ("_background_aging_seconds" in old_error.casefold() and "not defined" in old_error.casefold())):
                update_values.update({"error": None, "error_code": None, "error_stage": None,
                                      "error_recommendation": None})
            db.update("batch_items", item_id, update_values)
    except AdmissionStopped:
        item = db.get("batch_items", item_id)
        if item and item.get("status") == "analyzing":
            batch = db.get("batch_jobs", item["batch_id"]) or {}
            cancelled = cancel.is_set() and batch.get("status") == "cancelled"
            db.update("batch_items", item_id, {"status": "cancelled" if cancelled else "waiting", "stage": "Dibatalkan" if cancelled else "Menunggu restart setelah STOP", "progress": 0.0})
    except Exception as exc:
        log.exception("Worker gagal sebelum/di luar pipeline item batch #%s",item_id)
        try:
            item=db.get("batch_items",item_id)
            if item and item.get("status") in ("analyzing","processing"):
                db.update("batch_items",item_id,{
                    "status":"waiting", "stage":"Retry setelah kegagalan worker sebelum admission",
                    "error":str(exc)[:800], "error_code":"WORKER_PRE_ADMISSION_ERROR",
                    "error_stage":"Persiapan worker/admission",
                    "error_recommendation":"Periksa traceback backend/app.log. Kegagalan dispatcher dicatat terpisah dari kegagalan inferensi video.",
                    "defer_reason":None, "defer_kind":None, "retry_after":time.time()+60,
                    "defer_count":int(item.get("defer_count") or 0)+1,
                })
        except Exception:
            log.exception("Gagal memulihkan item batch #%s",item_id)
    finally:
        with _lock:
            _cancel_flags.pop(item_id, None)
            _worker_activity.pop(int(item_id), None)
        _release_active_item(item_id)
        db.close_thread_conn()
        _dispatcher_wakeup.set()


def _process_item_admitted(item_id: int) -> None:
    with _lock:
        cancel = _cancel_flags.setdefault(item_id, threading.Event())
        _active.add(item_id)
    _touch_worker_activity(item_id, stage="Memuat data antrean", progress=0.01, phase="analysis")
    item = batch = video = None
    job_id = None
    last_write = [0.0]
    last_progress = [0.01]
    last_stage = [None]
    stage_state = ["Memuat data antrean"]
    phase_seconds = {}; phase_clock=[time.monotonic()]; phase_name=["persiapan_dan_preflight"]
    def mark_phase(name):
        if name != phase_name[0]:
            now=time.monotonic();phase_seconds[phase_name[0]]=phase_seconds.get(phase_name[0],0)+now-phase_clock[0]
            phase_clock[0]=now;phase_name[0]=name

    def progress(frac: float, stage: str):
        # Active inference pauses at its next bounded progress callback. The
        # durable queue row and its progress are retained; no cancel is recorded.
        try:
            from ..services.process_control import wait_if_resumed
            if not wait_if_resumed(stop_event=cancel):
                return
        except Exception:
            pass
        stage_state[0] = str(stage or stage_state[0])
        _touch_worker_activity(item_id, stage=stage_state[0], progress=frac, phase="analysis")
        # Aggregate by PASS rather than writing a telemetry row per frame.
        label=stage_state[0].split(" · ",1)[0]
        if label.startswith("PASS "):mark_phase(label)
        now = time.time()
        if now - last_write[0] > 3.0 or frac >= 1.0 or (stage != last_stage[0] and now-last_write[0] > 1.0):
            last_write[0] = now
            last_stage[0] = stage
            last_progress[0] = max(last_progress[0], min(0.90, 0.9 * frac))
            db.update("batch_items", item_id, {"progress": round(last_progress[0], 3), "stage": stage, "last_progress_at": db.now_iso()})

    try:
        # Load records inside the protected block. In Rev65, a missing batch/video
        # raised before try/finally and left a permanently "analyzing" queue item.
        item = db.get("batch_items", item_id)
        if not item:
            raise LookupError(f"Item batch #{item_id} tidak ditemukan di database.")
        batch = db.get("batch_jobs", item["batch_id"])
        if not batch:
            raise LookupError(f"Batch #{item['batch_id']} untuk item #{item_id} tidak ditemukan.")
        video = db.get("source_videos", item["video_id"])
        if not video:
            raise LookupError(f"Video sumber #{item['video_id']} untuk item #{item_id} tidak ditemukan.")

        _limit_threads(batch["concurrency"])
        stage_state[0] = "Membaca metadata video"
        _touch_worker_activity(item_id, stage=stage_state[0], progress=0.01, phase="analysis")
        db.update("batch_items", item_id, {"status": "analyzing", "progress": 0.01, "stage": "Membaca metadata",
                                           "started_at": db.now_iso(), "last_progress_at": db.now_iso(), "finished_at": None, "error": None,
                                           "error_code": None, "error_stage": None, "error_recommendation": None, "retry_after": None,
                                           "defer_reason": None, "defer_kind": None, "defer_count": 0})
        if video.get("probe_error") or not video.get("duration"):
            meta = video_service.probe(video["path"])  # melempar error bila file rusak
            db.update("source_videos", video["id"], {
                "duration": meta["duration"], "width": meta["width"], "height": meta["height"], "fps": meta["fps"],
                "codec": meta["codec"], "audio_codec": meta["audio_codec"], "creation_time": meta["creation_time"],
                "metadata_json": meta, "probe_error": None})
            video = db.get("source_videos", video["id"])
        # template per video (jenis lokasi video sendiri), cadangan: template batch
        stage_state[0] = "Menyiapkan template dan lintasan"
        _touch_worker_activity(item_id, stage=stage_state[0], phase="analysis")
        tcode = video.get("template_code") if get_template(video.get("template_code") or "") else batch["template_code"]
        tmpl = get_template(tcode)
        if not tmpl:
            raise ValueError(f"Template analisis '{tcode}' tidak tersedia.")
        route = resolve_route(tmpl, batch.get("route") if tcode == batch["template_code"] else None)
        # The object detector uses the validated YOLOX-S/OpenCV path (and NanoDet only if explicitly enabled). Optional MobileNet/S3D
        # pretrained inference is called by ai_service PASS 3 when the CPU runtime
        # and public checkpoints are ready; it never blocks this worker on install.
        stage_state[0] = "Memuat detektor AI lokal"
        _touch_worker_activity(item_id, stage=stage_state[0], phase="analysis")
        db.update("batch_items", item_id, {"stage":stage_state[0], "last_progress_at":db.now_iso()})
        detector = _get_worker_detector()
        if hasattr(detector, "reset_tracking"):
            detector.reset_tracking()
        hw = hardware_service.detect()
        stage_state[0] = "Preflight decoder dan detektor"
        _touch_worker_activity(item_id, stage=stage_state[0], phase="analysis")
        db.update("batch_items", item_id, {"stage":stage_state[0], "last_progress_at":db.now_iso()})
        analysis_settings = db.get_settings()
        preflight_samples = 5  # restore distributed real-frame preflight
        detector_preflight = ai_service.validate_detector_on_video(detector, video["path"], max_samples=preflight_samples, should_stop=cancel.is_set)
        # A custom ONNX file may parse and pass a blank-frame test yet fail on real
        # source tensors. Retry the approved shared primary detector before falling
        # back to OpenCV-only metrics; YOLOX is never implicitly enabled here.
        if (not detector_preflight.get("ok") and detector_preflight.get("runtime_error")
                and getattr(detector, "model_family", "") != "yolox"):
            log.warning("Preflight detector %s gagal pada video %s: %s; mencoba detector produksi bersama",
                        detector.name, video.get("filename"), detector_preflight.get("reason"))
            # Retry the hardware-profile-selected primary path first; the other validated detector remains available as fallback.
            try:
                fallback_detector = ai_service.load_primary_detector(use_cuda=False, allow_dfine_download=False)
            except Exception:
                fallback_detector = None
            if fallback_detector is None or fallback_detector is detector or not getattr(fallback_detector, "available", False):
                try:
                    fallback_detector = ai_service.load_yolox_s_detector()
                except Exception:
                    fallback_detector = None
            if fallback_detector.available:
                fallback_preflight = ai_service.validate_detector_on_video(fallback_detector, video["path"], max_samples=preflight_samples, should_stop=cancel.is_set)
                if fallback_preflight.get("ok"):
                    detector = fallback_detector
                    detector_preflight = fallback_preflight
                    detector.model_note = (getattr(detector, "model_note", "") +
                                           " Selected after the previous detector failed source-frame preflight.").strip()
                else:
                    detector = ai_service.Detector()
                    detector_preflight = {"ok": True, "fallback": "OpenCV",
                                          "reason": fallback_preflight.get("reason") or "Approved detector preflight failed"}
            else:
                detector = ai_service.Detector()
                detector_preflight = {"ok": True, "fallback": "OpenCV",
                                      "reason": "Approved shared detector unavailable; OpenCV remains active"}
        elif not detector_preflight.get("ok") and not detector_preflight.get("runtime_error"):
            # Decoder/source issue is not fixed by changing an object detector.
            detector_preflight = {**detector_preflight, "note": "Preflight frame unavailable; main video probe will determine source validity."}
        job_id = db.insert("analysis_jobs", {
            "video_id": video["id"], "batch_item_id": item_id, "status": "running",
            "device": hw["mode"], "detector": detector.name, "is_heuristic": int(not detector.available),
            "started_at": db.now_iso()})
        stage_state[0] = "Analisis visual AI · PASS 1–8"
        _touch_worker_activity(item_id, stage=stage_state[0], phase="analysis")
        db.update("batch_items", item_id, {"stage":stage_state[0], "last_progress_at":db.now_iso()})
        inp = ai_service.AnalysisInput(
            video_id=video["id"], path=video["path"], duration=float(video["duration"]), template=tmpl,
            route=route, trip_mode=batch["trip_mode"], point_mapping=video.get("point_mapping"),
            direction_override=video.get("direction_override"),
            location_name=video.get("location_name") or batch.get("location_name"),
            source_fps=float(video.get("fps") or 30.0),
            settings={**analysis_settings, "_hardware_mode": hw.get("mode", "cpu"),
                      "_detector_preflight": detector_preflight})
        result = ai_service.analyze_video(inp, detector, progress, cancel.is_set)
        mark_phase("commit_kandidat")
        result["performance_stage_seconds"]={k:round(v,3) for k,v in phase_seconds.items()}
        # Bind every downstream editorial decision to this exact media revision.
        # File fingerprint enables safe reuse and prevents stale AI evidence after replacement.
        try:
            _source_stat = os.stat(video["path"])
            result["source_signature"] = {"size_bytes": int(_source_stat.st_size),
                                          "mtime_ns": int(_source_stat.st_mtime_ns)}
            result["source_evidence_version"] = "dvp_shared_visual_evidence_v1"
        except OSError:
            result["source_signature"] = None
            result.setdefault("warnings", []).append("Fingerprint file sumber tidak dapat dibaca; hasil analisis tidak akan dipakai ulang otomatis.")
        if cancel.is_set():
            raise InterruptedError("Dibatalkan")
        stage_state[0] = "Menyimpan kandidat hasil analisis"
        _touch_worker_activity(item_id, stage=stage_state[0], progress=0.9, phase="finalizing")
        db.update("batch_items", item_id, {"status": "analyzed", "progress": 0.9, "stage": "Analisis selesai"})

        # ---------- tahap pemrosesan: simpan kandidat + proxy preview
        _touch_worker_activity(item_id, stage="Menyimpan kandidat segmen", progress=0.9, phase="finalizing")
        db.update("batch_items", item_id, {"status": "processing", "stage": "Menyimpan kandidat segmen"})
        raw_candidates = result.pop("candidates", [])
        cands = []
        invalid_candidates = 0
        for raw_candidate in raw_candidates if isinstance(raw_candidates, list) else []:
            candidate = _normalize_candidate(raw_candidate, float(video.get("duration") or 0.0))
            if candidate is None:
                invalid_candidates += 1
                continue
            cands.append(candidate)
        review_required_count = sum(1 for candidate in cands
                                    if (candidate.get("features") or {}).get("eligible") is False
                                    or bool({str(flag).upper() for flag in ((candidate.get("features") or {}).get("quality_flags") or [])} - _SOFT_REVIEW_FLAGS))
        review_recommended_count = sum(1 for candidate in cands
                                       if (candidate.get("features") or {}).get("review_recommended") is True
                                       or candidate.get("needs_verification") is True)
        result["review_required_count"] = int(review_required_count)
        result["review_recommended_count"] = int(review_recommended_count)
        result["candidate_storage"] = {"received": len(raw_candidates) if isinstance(raw_candidates, list) else 0,
                                       "saved": len(cands), "skipped_invalid": invalid_candidates,
                                       "missing_metrics_fallback": "quality/relevance/stability/sharpness/confidence"}
        if invalid_candidates:
            result.setdefault("warnings", []).append(
                f"{invalid_candidates} kandidat dilewati karena rentang waktu/format tidak valid.")
        import json
        with db.transaction() as conn:
            conn.execute("DELETE FROM candidate_segments WHERE video_id=? AND origin='ai'", (video["id"],))
            for c in cands:
                import json
                conn.execute(
                    """INSERT INTO candidate_segments(video_id, analysis_job_id, point_code, direction, t_start, t_end,
                         ai_start, ai_end, ai_point_code, ai_direction, quality_score, relevance_score,
                         stability_score, sharpness_score, activity_score, object_density, confidence,
                         recommended_duration, reason, features_json, traffic_suggestion, origin, edited, verified,
                         needs_verification, is_turnaround, deleted, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'ai', 0, 0, ?, ?, 0, ?)""",
                    (video["id"], job_id, c["point_code"], c["direction"], c["start"], c["end"], c["start"], c["end"],
                     c["point_code"], c["direction"], c["quality_score"], c["relevance_score"], c["stability_score"],
                     c["sharpness_score"], c["activity_score"], c["object_density"], c["confidence"],
                     c["recommended_duration"], c["reason"], json.dumps({**c["features"],
                         "quality_score_breakdown": c.get("quality_score_breakdown"),
                         "overall_quality_percent": c.get("overall_quality_percent"),
                         "recommendation_score": c.get("recommendation_score"),
                         "recommendation": c.get("recommendation"),
                         "recommended_duration_reason": c.get("recommended_duration_reason")},
                         ensure_ascii=False, default=_json_default), c["traffic_suggestion"],
                     int(c["needs_verification"]), int(c["is_turnaround"]), db.now_iso()))
            conn.execute("UPDATE analysis_jobs SET status='done',result_json=?,finished_at=? WHERE id=?",
                         (json.dumps(result, ensure_ascii=False, default=_json_default), db.now_iso(), job_id))
        # Publish the completed event slot to the dispatcher cache immediately;
        # the next 90-day DB refresh does not need to finish before uniqueness
        # protection sees this successful analysis.
        _remember_completed_event_slot(item_id, video)

        # Queue a direct Trimmer MP4 as soon as candidate evidence is committed.
        # This does not wait for AI Editorial or Compiler and does not use the
        # operator-only fallback that may include quality-flagged candidates.
        try:
            _queue_direct_trimmer_export(int(video["id"]), int(job_id), result)
        except Exception as export_exc:  # Export must not invalidate completed AI evidence.
            log.exception("Trimmer export langsung tidak dapat dijadwalkan untuk video %s", video["id"])
            result.setdefault("warnings", []).append(
                f"Ekspor Trimmer otomatis belum dapat dijadwalkan: {str(export_exc)[:220]}"
            )
            db.update("analysis_jobs", job_id, {"result_json": result})

        # AI Cinematic Editor consumes the same evidence asynchronously. It must
        # not hold an analysis worker while planning or waiting for Compiler.
        try:
            from ..services import editorial_pipeline
            scheduled = editorial_pipeline.schedule_auto_plan(int(video["id"]))
            result["cinematic_editor"] = {
                "status": "queued" if scheduled else "already_queued",
                "auto_generated": True,
                "uses_committed_trimmer_evidence": True,
            }
            db.update("analysis_jobs", job_id, {"result_json": result})
        except Exception as editorial_exc:  # Editing helper must not fail the Trimmer job.
            log.warning("AI Cinematic Editor draft otomatis belum tersedia untuk video %s: %s", video["id"], editorial_exc)
            result.setdefault("warnings", []).append(f"Penyusunan editorial otomatis akan dicoba ulang otomatis: {str(editorial_exc)[:220]}")
            try:
                db.update("analysis_jobs", job_id, {"result_json": result})
            except Exception:
                log.exception("Gagal menyimpan status handoff editorial video %s", video["id"])
        st = analysis_settings
        if (st.get("generate_preview_proxy", True)
                and not (video.get("proxy_path") and Path(video["proxy_path"]).is_file())
                and (video.get("codec") != "h264" or (video.get("height") or 0) > 1080)):
            try:
                _proxy_executor.submit(_make_proxy_background, int(video["id"]), str(video["path"]),
                                       int(st.get("proxy_height", 480)), bool(hw.get("nvenc_available")))
            except Exception as proxy_submit_exc:
                log.warning("Proxy video %s tidak dapat dijadwalkan: %s", video["id"], proxy_submit_exc)
        stage = "Analisis selesai · ekspor Trimmer dan editorial berjalan paralel"
        _touch_worker_activity(item_id, stage=stage, progress=1.0, phase="finalizing")
        if result.get("warnings"):
            stage += f" ({len(result['warnings'])} peringatan)"
        db.update("batch_items", item_id, {"status": "review", "progress": 1.0, "stage": stage,
                                           "candidate_count": len(cands), "finished_at": db.now_iso(), "last_progress_at":db.now_iso()})
    except InterruptedError:
        # Only an explicitly cancelled batch is terminal. STOP and watchdog
        # cancellations return the durable item to the queue after this worker
        # reaches a cooperative checkpoint; its reservation remains held until
        # the normal finally block releases the local/cluster leases.
        current_batch = db.get("batch_jobs", item["batch_id"]) if item else None
        batch_cancelled = (current_batch or {}).get("status") == "cancelled"
        with _lock:
            activity = dict(_worker_activity.get(int(item_id), {}))
        watchdog_reason = str(activity.get("watchdog_reason") or "")
        try:
            if batch_cancelled:
                db.update("batch_items", item_id, {
                    "status": "cancelled", "stage": "Dibatalkan", "progress": 0.0,
                    "error": None, "retry_after": None, "finished_at": db.now_iso(),
                    "defer_reason": None, "defer_kind": None,
                })
            elif watchdog_reason:
                try:
                    settings = db.get_settings()
                    max_retries = max(0, min(4, int(settings.get("analysis_retry_attempts", 2) or 0)))
                except Exception:
                    max_retries = 2
                attempts = int((item or {}).get("attempts") or 0) + 1
                if attempts <= max_retries:
                    delay = min(300, 30 * (2 ** max(0, attempts - 1)))
                    db.update("batch_items", item_id, {
                        "status": "waiting", "progress": 0.0, "attempts": attempts,
                        "stage": f"Watchdog: worker dihentikan aman · retry {attempts}/{max_retries} dalam {delay} detik",
                        "error": watchdog_reason[:800], "error_code": "WORKER_PROGRESS_STALLED",
                        "error_stage": "Watchdog progres Trimmer",
                        "error_recommendation": "Periksa decoder dan log backend jika masalah terulang.",
                        "retry_after": time.time() + delay, "finished_at": None,
                        "defer_reason": watchdog_reason[:800], "defer_kind": "watchdog",
                    })
                else:
                    db.update("batch_items", item_id, {
                        "status": "failed", "progress": 0.0, "attempts": attempts,
                        "stage": "Gagal · WORKER_PROGRESS_STALLED · batas retry watchdog tercapai",
                        "error": watchdog_reason[:800], "error_code": "WORKER_PROGRESS_STALLED",
                        "error_stage": "Watchdog progres Trimmer",
                        "error_recommendation": "Periksa integritas file video dan log decoder; antrean lain tetap berjalan.",
                        "retry_after": None, "finished_at": db.now_iso(),
                        "defer_reason": None, "defer_kind": None,
                    })
            else:
                db.update("batch_items", item_id, {
                    "status": "waiting", "stage": "Dilanjutkan setelah worker berhenti aman",
                    "progress": 0.0, "error": None, "retry_after": None,
                    "finished_at": None, "defer_reason": None, "defer_kind": None,
                })
        except Exception:
            log.exception("Gagal memperbarui status pemulihan item batch #%s", item_id)
        if job_id:
            try:
                db.update("analysis_jobs", job_id, {
                    "status": "cancelled" if batch_cancelled else "interrupted",
                    "finished_at": db.now_iso(),
                })
            except Exception:
                log.exception("Gagal memperbarui status job analisis #%s", job_id)
    except Exception as e:  # noqa: BLE001 - isolasi kegagalan per video
        filename = (video or {}).get("filename") or f"item #{item_id}"
        failure = _classify_analysis_error(e, stage_state[0], (video or {}).get("path"))
        log.exception("Analisis Trimmer gagal untuk %s | tahap=%s | kode=%s",
                      filename, failure["stage"], failure["code"])
        message = failure["message"]
        if job_id:
            try:
                db.update("analysis_jobs", job_id, {"status": "failed", "error": message,
                           "finished_at": db.now_iso()})
            except Exception:
                log.exception("Gagal memperbarui status job analisis #%s setelah exception", job_id)
        try:
            settings = db.get_settings()
            max_retries = max(0, min(4, int(settings.get("analysis_retry_attempts", 2) or 0)))
        except Exception:
            max_retries = 2
            log.exception("Gagal membaca pengaturan retry; menggunakan default 2")
        try:
            current = db.get("batch_items", item_id)
            previous_attempts = int((current or item or {}).get("attempts") or 0)
        except Exception:
            previous_attempts = int((item or {}).get("attempts") or 0)
        attempts = previous_attempts + 1
        should_retry = bool(failure["retryable"] and not cancel.is_set() and attempts <= max_retries)
        if should_retry:
            delay_seconds = min(300, 30 * (2 ** max(0, attempts - 1)))
            retry_at = time.time() + delay_seconds
            stage = (f"Gagal sementara · {failure['code']} · retry {attempts}/{max_retries} "
                     f"dalam {delay_seconds} detik")
            update_values = {
                "status": "waiting", "progress": 0.0, "attempts": attempts,
                "error": message, "error_code": failure["code"], "error_stage": failure["stage"],
                "error_recommendation": failure["recommendation"],
                "retry_after": retry_at, "stage": stage, "finished_at": None,
                "defer_reason": None, "defer_kind": None,
            }
            log.warning("%s dijadwalkan ulang dalam %ss (%d/%d)", filename, delay_seconds,
                        attempts, max_retries)
        else:
            terminal_code = failure["code"] if failure["retryable"] else failure["code"]
            stage = f"Gagal · {terminal_code} · {failure['stage']}"
            update_values = {
                "status": "failed", "progress": 0.0, "attempts": attempts,
                "error": message, "error_code": terminal_code, "error_stage": failure["stage"],
                "error_recommendation": failure["recommendation"],
                "retry_after": None, "stage": stage, "finished_at": db.now_iso(),
                "defer_reason": None, "defer_kind": None,
            }
            if failure["retryable"] and attempts > max_retries:
                update_values["error"] = f"{message} | Retry otomatis mencapai batas {max_retries} kali."
            log.error("%s dihentikan: %s (%s)", filename, terminal_code, failure["stage"])
        try:
            db.update("batch_items", item_id, update_values)
        except Exception:
            log.exception("Gagal menyimpan status/kode error untuk item batch #%s", item_id)
    finally:
        with _lock:
            _cancel_flags.pop(item_id, None)
            _active.discard(item_id)
            for node_key, active_ids in list(_active_nodes.items()):
                if isinstance(active_ids, set):
                    active_ids.discard(item_id)
                    if not active_ids: _active_nodes.pop(node_key, None)
                elif active_ids == item_id:
                    _active_nodes.pop(node_key, None)
        try:
            if item and item.get("batch_id"):
                batch_service.refresh_batch_status(item["batch_id"])
        except Exception:
            log.exception("Gagal memperbarui status batch untuk item #%s", item_id)
        finally:
            db.close_thread_conn()
            _dispatcher_wakeup.set()


# ====================================================================== dispatcher
def _effective_worker_limit(resource_capacity: int, hardware_limit: int, requested_limit: int = 3) -> int:
    """Clamp global Trimmer workers to three, operator target and live hardware admission."""
    try:
        return max(0, min(3, int(resource_capacity), int(hardware_limit), max(1, int(requested_limit))))
    except (TypeError, ValueError):
        return 0


def _effective_batch_concurrency(batch_concurrency: int, settings: dict) -> int:
    """A batch/project/node may own only one live analysis at a time.

    The 1–3 concurrency target is now global across *different* projects and
    transport nodes. Keep this compatibility helper for old API callers, but
    never let a legacy batch setting create same-batch parallel analysis.
    """
    return 1


def _dispatch_once() -> int:
    """Dispatch with pemerataan simpul unik across projects and batches.

    One live analysis is permitted per transport node, project, and batch; enforce
    one video per unique node, project and batch. Parallel slots are filled only by
    distinct node/project/batch identities. The 60-minute
    distinct-node count is a scheduling signal only; it is not a guaranteed SLA.
    """
    dispatch_started = time.monotonic()
    query_seconds = 0.0
    rank_seconds = 0.0
    owner_cache_hits = owner_cache_misses = 0
    priority_cache_hits = priority_cache_misses = 0
    skip_counts = {"batch_unavailable": 0, "remote_owner": 0, "project_reserved": 0,
                   "node_cooldown": 0, "node_reserved": 0, "claim_race": 0,
                   "duplicate_review": 0, "duplicate_rejected": 0, "duplicate_gate_error": 0}
    from ..core.uaip.admission import capacity, capacity_diagnostics, admission_status
    from ..services import multipc
    # One PC runs at most three Trimmer analyses concurrently. The live resource
    # gate selects one, two, or three only when headroom permits; Multi-PC scaling
    # remains separately leased.
    settings = db.get_settings()
    requested_global = max(1, min(3, int(settings.get("global_trimmer_concurrency") or settings.get("default_concurrency") or 3)))
    resource_capacity = int(capacity() or 0)
    if _executor is None:
        # Never claim durable work before the bounded worker pool is available.
        return 0
    # The central governor already incorporates installed CPU/RAM limits and
    # live headroom. Do not call the full hardware/FFmpeg probe on every dispatch
    # tick or apply a second, potentially stale concurrency ceiling here.
    global_limit = _effective_worker_limit(resource_capacity, 3, requested_global)
    # Reserve only genuinely free slots in the shared governor. Without this
    # pre-check, Trimmer could claim three queue rows while Compiler/FFmpeg or a
    # pending production export already owns the shared admission capacity; the
    # workers then sit in a 45-second wait and starve the dispatcher.
    shared_slot_status = {}
    shared_free_slots = 0
    try:
        shared_slot_status = admission_status(include_capacity=False)
        shared_capacity = max(0, int(resource_capacity))
        shared_active = max(0, int(shared_slot_status.get("active_slots") or 0))
        render_waiters = max(0, int(shared_slot_status.get("render_waiters") or 0))
        render_reserve = (shared_capacity if render_waiters and shared_capacity <= 1
                          else 1 if render_waiters else 0)
        shared_free_slots = max(0, shared_capacity - shared_active - render_reserve)
        global_limit = min(global_limit, shared_capacity)
        shared_slot_status = {
            **shared_slot_status,
            "effective_capacity": shared_capacity,
            "active_slots": shared_active,
            "render_reserve": render_reserve,
            "free_analysis_slots": shared_free_slots,
        }
    except Exception as exc:
        # Fail closed: do not claim durable work when the shared admission state
        # cannot be read. The next dispatcher tick retries without losing items.
        global_limit = 0
        shared_free_slots = 0
        shared_slot_status = {"error": f"{type(exc).__name__}: {str(exc)[:240]}",
                              "free_analysis_slots": 0, "enforced": True}
    cluster_free_slots = 3
    cluster_slot_status = {"mode": "independent", "enforced": False, "free_slots": None}
    try:
        from ..services import analysis_slot_leases
        cluster_slot_status = analysis_slot_leases.status(multipc.configuration())
        if cluster_slot_status.get("enforced"):
            cluster_free_slots = max(0, int(cluster_slot_status.get("free_slots") or 0))
    except Exception as exc:
        # Folder-backed clusters fail closed when the shared lease surface cannot
        # be read. Offline/independent modes retain their local admission policy.
        try:
            current_cfg = multipc.configuration()
            if current_cfg.get("mode") == "folder":
                global_limit = 0
                cluster_slot_status = {"mode": "folder", "enforced": True, "free_slots": 0,
                                       "error": str(exc)[:300]}
        except Exception as cfg_exc:
            global_limit = 0
            cluster_slot_status = {"mode": "unknown", "enforced": True, "free_slots": 0,
                                   "error": str(cfg_exc)[:300]}
    if global_limit <= 0 or cluster_free_slots <= 0:
        with _lock:
            _dispatcher_diagnostics.update({"last_effective_global_limit": 0,
                                            "last_cluster_slot_status": cluster_slot_status,
                                            "last_shared_slot_status": shared_slot_status})
        if cluster_slot_status.get("enforced") and int(cluster_slot_status.get("free_slots") or 0) <= 0:
            reason = str(cluster_slot_status.get("error") or "Tiga slot analisis cluster sedang digunakan.")
        else:
            capacity_info = capacity_diagnostics()
            reason = str(capacity_info.get("reason") or "Resource governor belum memberi slot Trimmer.")
        _annotate_capacity_wait(reason)
        return 0
    with _lock:
        active_total = len(_active)
        active_node_keys = {key for key in _active_nodes if _active_node_count(key) > 0}
        active_project_ids = {int(key) for key in _active_projects if _active_project_count(key) > 0}
        active_batch_ids = {int(key) for key in _active_batches if _active_batch_count(key) > 0}
    free_slots = max(0, min(global_limit - active_total, shared_free_slots, cluster_free_slots))
    if free_slots <= 0:
        if shared_free_slots <= 0 and active_total < global_limit:
            roles = shared_slot_status.get("active_roles") or {}
            render_waiters = int(shared_slot_status.get("render_waiters") or 0)
            reason = ("Ekspor prioritas sedang menunggu slot resource bersama."
                      if render_waiters else
                      "Slot resource bersama sedang digunakan: " +
                      (", ".join(f"{name}={count}" for name, count in roles.items()) or
                       f"{shared_slot_status.get('active_slots', 0)}/{shared_slot_status.get('effective_capacity', 0)} aktif"))
            _annotate_capacity_wait(reason)
        with _lock:
            _dispatcher_diagnostics.update({
                "last_effective_global_limit": global_limit,
                "last_cluster_slot_status": cluster_slot_status,
                "last_shared_slot_status": shared_slot_status,
            })
        return 0

    # The 90-day uniqueness projection is reused for 30 seconds instead of
    # rescanning and canonicalizing the complete analysis history on every
    # dispatcher tick. Newly committed event slots are merged into an in-memory
    # overlay immediately, so the cache never opens a duplicate same-hour lane.
    try:
        from datetime import timedelta
        from ..services.monitoring_dashboard import config as monitoring_config, canonical_node_key
        cfg = monitoring_config()
        history_cutoff = (datetime.now() - timedelta(days=90)).isoformat(timespec="seconds")
        processed_slots, legacy_processed_nodes, processed_nodes = _load_completed_slot_context(cfg, history_cutoff)
    except Exception:
        log.exception("Tidak dapat membaca snapshot uniqueness analisis 90 hari.")
        processed_nodes=set(); processed_slots=set(); legacy_processed_nodes=set()
        cfg = locals().get("cfg") or {}

    try:
        from ..services.monitoring_dashboard import priority_rank_for_values, registered_nodes_for_values
        monitoring_rank_for_values=lambda *values: priority_rank_for_values(*values,cfg=cfg)
        monitoring_nodes_for_values=lambda *values: registered_nodes_for_values(*values,cfg=cfg)
        monitoring_key=lambda value: canonical_node_key(value,cfg)
        from ..core.uaip.admission import today_event_date
        today=today_event_date()
    except Exception:
        monitoring_rank_for_values=lambda *values: 999
        monitoring_nodes_for_values=lambda *values: []
        monitoring_key=lambda value: str(value or "").casefold()

    # Persisted active states are also reservations. This covers a worker that
    # was claimed by a different request path or is being reconciled at startup.
    try:
        persisted_active = db.query("""SELECT DISTINCT i.id,i.batch_id,b.project_id,
                v.location_name,v.filename,v.source_meta_json,v.metadata_json,p.name AS project_name,p.location_name AS project_location
            FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
            JOIN source_videos v ON v.id=i.video_id JOIN projects p ON p.id=b.project_id
            WHERE i.status IN ('analyzing','analyzed','processing')
              AND b.status IN ('running','queued')""")
        for active_row in persisted_active:
            active_batch_ids.add(int(active_row.get("batch_id") or 0))
            active_project_ids.add(int(active_row.get("project_id") or 0))
            active_names=monitoring_nodes_for_values(active_row.get("location_name"),active_row.get("project_location"),
                active_row.get("project_name"),active_row.get("filename"),active_row.get("source_meta_json"),active_row.get("metadata_json"))
            if active_names:
                active_node_keys.update(monitoring_key(value) for value in active_names)
            else:
                active_name=active_row.get("location_name") or active_row.get("project_location") or active_row.get("project_name") or ""
                active_node_keys.add(monitoring_key(active_name) if active_name else "__unknown_node__")
    except Exception:
        log.exception("Tidak dapat membaca reservasi aktif batch/proyek; reservasi lokal tetap diberlakukan.")

    batch_slots={}; candidates=[]
    now_ts = time.time()
    query_started = time.monotonic()
    # Aggregate active counts for all batches in one indexed query. The previous
    # implementation issued one COUNT plus one waiting-row query per batch on
    # every 5-second dispatcher tick; with dozens of projects this created a
    # persistent SQLite read storm alongside analysis progress writes.
    batch_rows = db.query("""SELECT b.id,
            SUM(CASE WHEN i.status IN ('analyzing','analyzed','processing') THEN 1 ELSE 0 END) AS active_count
        FROM batch_jobs b LEFT JOIN batch_items i ON i.batch_id=b.id
        WHERE b.status IN ('running','queued') GROUP BY b.id ORDER BY b.id""")
    for batch in batch_rows:
        bid = int(batch['id'])
        running_here = int(batch.get('active_count') or 0)
        # Exactly one active analysis per batch, regardless of legacy values 2/3/4.
        if running_here == 0 and bid not in active_batch_ids:
            batch_slots[bid] = 1

    # Scan a bounded rotating page instead of materialising up to 50,000 rows
    # every two-second tick. The cursor wraps at the end, so old jobs are not
    # starved; SQL ordering by monotonic item id keeps every backlog page reachable.
    # Registered priority-node rows are fetched separately and prepended so a
    # future operator priority list is not delayed behind the rotating page.
    global _dispatcher_scan_cursor
    page_size = int(_DISPATCHER_PAGE_SIZE)
    select_sql = """SELECT i.id,i.batch_id,i.retry_after,v.id AS video_id,v.filename,v.path,
            v.location_name,v.event_time AS raw_event_time,v.source_origin,v.source_meta_json,v.metadata_json,v.order_index,
            COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date,
            COALESCE(NULLIF(v.event_time,''),g.event_time) AS event_time,
            b.project_id AS project_id,p.name AS project_name,p.location_name AS project_location
        FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
        JOIN source_videos v ON v.id=i.video_id
        LEFT JOIN location_groups g ON g.id=v.location_group_id
        JOIN projects p ON p.id=b.project_id
        WHERE b.status IN ('running','queued') AND i.status='waiting'
          AND (i.retry_after IS NULL OR i.retry_after<=?)
          AND NOT EXISTS (SELECT 1 FROM batch_items active
              WHERE active.batch_id=i.batch_id
                AND active.status IN ('analyzing','analyzed','processing'))"""
    priority_rows = []
    # Critical tier is independent persisted metadata. Include it explicitly in
    # the SQL prefetch even when a legacy/replicated config has not mirrored it
    # into the ordinary priority list yet.
    critical_names = list(dict.fromkeys(
        str(value).strip() for value in (cfg.get("critical") or []) if str(value).strip()))
    priority_names = list(dict.fromkeys([
        *critical_names,
        *(str(value).strip() for value in (cfg.get("priority") or []) if str(value).strip()),
    ]))
    priority_variants = set()
    for value in priority_names:
        priority_variants.add(value.casefold())
        # The SQL page is only a cheap prefilter; the canonical parser below
        # remains authoritative. Add the normalized long form so a master entry
        # such as "Pel. Bakauheni" also pulls filenames titled "Pelabuhan
        # Bakauheni" to the front instead of waiting behind a large rotating page.
        try:
            from ..services.node_naming import normalize_transport_node_name
            normalized = normalize_transport_node_name(value)
            if normalized:
                priority_variants.add(normalized.casefold())
                if normalized.casefold().startswith("pelabuhan "):
                    priority_variants.add(("Pel. " + normalized[10:]).casefold())
                if normalized.casefold().startswith("stasiun "):
                    priority_variants.add(("Sta. " + normalized[8:]).casefold())
                if normalized.casefold().startswith("jalan arteri "):
                    priority_variants.add(("JA " + normalized[13:]).casefold())
                if normalized.casefold().startswith("gerbang tol "):
                    priority_variants.add(("GT " + normalized[12:]).casefold())
                if normalized.casefold().startswith("terminal tipe a "):
                    priority_variants.add(("TTA " + normalized[16:]).casefold())
        except Exception:
            pass
        try:
            from ..services.site_identity import points
            priority_variants.update(str(part).casefold() for part in points(value) if part)
        except Exception:
            pass
    for alias, canonical in (cfg.get("aliases") or {}).items():
        if str(canonical).casefold() in priority_variants or any(
                monitoring_key(str(canonical)) == monitoring_key(name) for name in priority_names):
            priority_variants.add(str(alias).casefold())
    if priority_variants:
        # Preserve every canonical critical name ahead of ordinary priority
        # aliases. The previous sorted[:30] cap could omit critical nodes when
        # an operator marked more than 30 nodes or when aliases expanded early.
        critical_values=[value.casefold() for value in critical_names]
        priority_values=list(dict.fromkeys([*critical_values,*sorted(priority_variants-set(critical_values))]))[:150]
        searchable_columns = (
            "LOWER(COALESCE(v.location_name,''))",
            "LOWER(COALESCE(p.location_name,''))",
            "LOWER(COALESCE(p.name,''))",
            "LOWER(COALESCE(v.filename,''))",
            "LOWER(COALESCE(v.source_meta_json,''))",
            "LOWER(COALESCE(v.metadata_json,''))",
        )
        conditions=[]; params=[now_ts]
        # 150 values x six indexed/searchable fields + cursor/limit remain below
        # SQLite's traditional 999-parameter ceiling. Every canonical critical
        # node is retained before the optional alias expansion is truncated.
        for value in priority_values:
            for column in searchable_columns:
                conditions.append(f"{column} LIKE ?")
                params.append('%' + value.casefold() + '%')
        if conditions:
            priority_rows = db.query(select_sql + " AND (" + " OR ".join(conditions) + ") ORDER BY i.id ASC LIMIT ?",
                                     (*params, page_size))
    cursor = max(0, int(_dispatcher_scan_cursor or 0))
    general_rows = db.query(select_sql + " AND i.id>? ORDER BY i.id LIMIT ?", (now_ts, cursor, page_size))
    if not general_rows and cursor:
        _dispatcher_scan_cursor = 0
        general_rows = db.query(select_sql + " AND i.id>? ORDER BY i.id LIMIT ?", (now_ts, 0, page_size))
    elif len(general_rows) < page_size:
        # This was the final page. Reset now, so the next tick starts a fair sweep.
        _dispatcher_scan_cursor = 0
    elif general_rows:
        _dispatcher_scan_cursor = max(int(row.get("id") or 0) for row in general_rows)
    seen_candidate_ids = set()
    waiting_rows = []
    for candidate_row in [*priority_rows, *general_rows]:
        candidate_id = int(candidate_row.get("id") or 0)
        if candidate_id and candidate_id not in seen_candidate_ids:
            seen_candidate_ids.add(candidate_id)
            waiting_rows.append(candidate_row)
    query_seconds = time.monotonic() - query_started
    rank_started = time.monotonic()
    from ..services.site_identity import key as registry_key
    critical_rank_keys = {registry_key(n) for n in cfg.get('critical', []) if registry_key(n)}
    priority_rank_keys = {registry_key(n): idx + 1 for idx,n in enumerate(cfg.get('priority', [])) if registry_key(n)}
    allowed_cache = {}
    explicit_priority_cache = {}
    canonical_cache = {}
    for row in waiting_rows:
        bid = int(row.get('batch_id') or 0)
        if bid not in batch_slots:
            skip_counts["batch_unavailable"] += 1
            continue
        ownership_identity = (str(row.get("location_name") or ""),
                              str(row.get("project_name") or ""),
                              str(row.get("project_location") or ""))
        allowed = allowed_cache.get(ownership_identity)
        if allowed is None:
            owner_cache_misses += 1
            allowed = multipc.allows(*ownership_identity)
            allowed_cache[ownership_identity] = allowed
        else:
            owner_cache_hits += 1
        if not allowed:
            skip_counts["remote_owner"] += 1
            continue
        identity_values=(row.get("location_name"),row.get("project_location"),row.get("project_name"),
                         row.get("filename"),row.get("source_meta_json"),row.get("metadata_json"))
        name=row.get("location_name") or row.get("project_location") or row.get("project_name") or ""
        matched_nodes=monitoring_nodes_for_values(*identity_values)
        node_keys=tuple(dict.fromkeys(monitoring_key(value) for value in matched_nodes if value))
        if not node_keys:
            node_keys=(canonical_node_key(name,cfg) if name else "__unknown_node__",)
        node_key=node_keys[0]
        row["matched_node_names"]=list(matched_nodes)
        row["matched_node_keys"]=list(node_keys)
        node_priority=0 if node_key and node_key not in processed_nodes else 1
        explicit_priority = explicit_priority_cache.get(ownership_identity)
        if explicit_priority is None:
            priority_cache_misses += 1
            try:
                explicit_priority=multipc.priority_rank(*ownership_identity)
            except Exception:
                explicit_priority=99
            explicit_priority_cache[ownership_identity] = explicit_priority
        else:
            priority_cache_hits += 1
        # Resolve the persisted node priority from all identity-bearing fields.
        # project_location is preferred over a free-form project title; filenames
        # and metadata are also inspected for compound videos naming several nodes.
        monitor_priority=min((0 if registry_key(n) in critical_rank_keys else priority_rank_keys.get(registry_key(n),999)
                              for n in matched_nodes), default=999)
        event_date_priority=0 if not str(row.get('event_date') or '').strip() or str(row.get('event_date') or '')[:10] == today else 1
        row.update({"batch_id":bid,"node_key":node_key,
                    "date_priority":event_date_priority,"node_priority":node_priority,
                    "explicit_priority":explicit_priority,"monitor_priority":monitor_priority})
        candidates.append(row)
    rank_seconds = time.monotonic() - rank_started

    # Registered priority nodes always lead the production queue, including
    # historical backlog. Multi-PC project priority follows, then date/age.
    candidates.sort(key=lambda row:(row["monitor_priority"],row["explicit_priority"],row["date_priority"],row["node_priority"],
                                    float(row.get("retry_after") or 0),int(row["batch_id"]),
                                    int(row.get("order_index") or 0),int(row["video_id"])))
    # Expose the actual priority order seen by the dispatcher, not only the saved toggle.
    priority_queue_preview = [{
        "item_id": int(row.get("id") or 0), "project_id": int(row.get("project_id") or 0),
        "project_name": str(row.get("project_name") or ""),
        "matched_nodes": list(row.get("matched_node_names") or []),
        "monitor_priority_rank": int(row.get("monitor_priority", 999)),
        "multipc_priority_rank": int(row.get("explicit_priority", 99)),
        "event_date": str(row.get("event_date") or ""),
    } for row in candidates[:12]]
    selected_batches=set(); selected_projects=set(); selected_nodes=set(); started=0
    # One pass only: every slot must represent a different transport node AND
    # a different project AND a different batch. Never fill spare slots by
    # taking a second video from the same node/project/batch.
    for row in candidates:
        if started >= free_slots:
            break
        bid = int(row["batch_id"]); project_id = int(row.get("project_id") or 0)
        node_key = str(row.get("node_key") or "__unknown_node__")
        if bid not in batch_slots or bid in selected_batches or bid in active_batch_ids:
            skip_counts["batch_unavailable"] += 1
            continue
        if project_id in active_project_ids or project_id in selected_projects:
            skip_counts["project_reserved"] += 1
            continue
        # A successful result blocks only the same event-hour slot. If recording
        # date/hour are missing, retain the previous 60-minute node cooldown.
        candidate_node_keys=set(row.get("matched_node_keys") or [node_key])
        from ..services.hourly_slot import event_slot_keys
        candidate_slots=event_slot_keys(candidate_node_keys,row.get("event_date"),row.get("event_time"))
        if candidate_slots & processed_slots or (not candidate_slots and candidate_node_keys & legacy_processed_nodes):
            skip_counts["node_cooldown"] += 1
            continue
        if candidate_node_keys & (active_node_keys | selected_nodes):
            skip_counts["node_reserved"] += 1
            continue
        # Exact canonical node/date/hour collision check is deliberately deferred until
        # a candidate is otherwise eligible for a free slot. This preserves the
        # mandatory safety gate while avoiding one database lookup per waiting
        # row on every dispatcher tick.
        try:
            from ..services import preanalysis_duplicate_gate
            duplicate_gate = preanalysis_duplicate_gate.evaluate_candidate(row)
            if duplicate_gate.get("decision") in {"hold", "rejected"}:
                skip_counts["duplicate_review" if duplicate_gate.get("decision") == "hold" else "duplicate_rejected"] += 1
                continue
        except Exception:
            skip_counts["duplicate_gate_error"] += 1
            log.exception("Pre-analysis duplicate gate gagal untuk item #%s; item ditahan", row.get("id"))
            try:
                db.update("batch_items", int(row["id"]), {
                    "stage": "Menunggu pemeriksaan duplikasi pra-analisis",
                    "defer_kind": "duplicate_gate_error",
                    "defer_reason": "Pemeriksaan identitas duplikat belum berhasil; antrean ditahan untuk keselamatan data.",
                    "retry_after": time.time() + 300,
                    "last_progress_at": db.now_iso(),
                })
            except Exception:
                log.exception("Gagal menahan item setelah duplicate gate error #%s", row.get("id"))
            continue
        # Atomic status transition + reservation prevents a manual request or
        # a subsequent dispatcher pass from claiming the same identities.
        with _lock:
            if (row['id'] in _active or any(_active_node_count(value) > 0 for value in candidate_node_keys)
                    or _active_project_count(project_id) > 0 or _active_batch_count(bid) > 0):
                skip_counts["claim_race"] += 1
                continue
            with db.transaction() as conn:
                claimed = conn.execute("""UPDATE batch_items SET status='analyzing',
                    stage='Menunggu slot resource bersama · satu video per simpul/proyek/batch unik',
                    progress=0,started_at=NULL,last_progress_at=NULL
                    WHERE id=? AND status='waiting' AND EXISTS(
                      SELECT 1 FROM batch_jobs WHERE id=batch_items.batch_id AND status IN ('running','queued'))""",
                    (row['id'],)).rowcount
            if not claimed:
                continue
            _active.add(row["id"])
            _cancel_flags.setdefault(row["id"], threading.Event())
            _register_active_context(row["id"], bid, project_id, tuple(candidate_node_keys))
        active_batch_ids.add(bid); active_project_ids.add(project_id); active_node_keys.update(candidate_node_keys)
        selected_batches.add(bid); selected_projects.add(project_id); selected_nodes.update(candidate_node_keys)
        try:
            _executor.submit(process_item,row["id"])
        except RuntimeError:
            with _lock: _cancel_flags.pop(row["id"],None)
            _release_active_item(row["id"])
            active_batch_ids.discard(bid); active_project_ids.discard(project_id); active_node_keys.difference_update(candidate_node_keys)
            selected_nodes.difference_update(candidate_node_keys)
            db.execute("UPDATE batch_items SET status='waiting',stage='Menunggu worker startup' WHERE id=? AND status='analyzing'",(row['id'],))
            break
        started+=1
    # Batch status is already reconciled on every item completion/recovery.
    # Refreshing every idle batch on every 5-second tick performed one full
    # batch_items scan per project and caused an avoidable SQLite read storm.
    with _lock:
        _dispatcher_diagnostics.update({
            "last_candidate_rows": len(waiting_rows),
            "last_candidate_page_size": page_size,
            "last_scan_cursor": int(_dispatcher_scan_cursor or 0),
            "last_priority_candidate_rows": len(priority_rows),
            "priority_queue_preview": priority_queue_preview,
            "last_owned_candidates": len(candidates),
            "last_query_seconds": round(query_seconds, 4),
            "last_rank_seconds": round(rank_seconds, 4),
            "last_dispatch_seconds": round(time.monotonic() - dispatch_started, 4),
            "last_owner_cache_hits": owner_cache_hits,
            "last_owner_cache_misses": owner_cache_misses,
            "last_priority_cache_hits": priority_cache_hits,
            "last_priority_cache_misses": priority_cache_misses,
            "last_skip_counts": dict(skip_counts),
            "last_selected_count": started,
            "last_effective_global_limit": global_limit,
            "last_cluster_slot_status": cluster_slot_status,
            "last_shared_slot_status": shared_slot_status,
        })
    return started


def _loop(interval: float) -> None:
    while not _stop.is_set():
        try:
            from ..services.process_control import is_paused
            if is_paused():
                _dispatcher_wakeup.wait(min(5.0, max(1.0, float(interval))))
                _dispatcher_wakeup.clear()
                continue
        except Exception:
            pass
        started = time.monotonic()
        error = None
        dispatched = 0
        try:
            dispatched = _dispatch_once()
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:500]}"
            log.exception("Dispatcher error")
        with _lock:
            _dispatcher_diagnostics.update({
                "last_tick_at": db.now_iso(),
                "last_tick_seconds": round(time.monotonic() - started, 4),
                "last_dispatched": int(dispatched or 0),
                "last_error": error,
                "ticks": int(_dispatcher_diagnostics.get("ticks") or 0) + 1,
            })
        # A new batch, priority/master-registry mutation or completed worker can wake the dispatcher immediately;
        # idle cycles use a bounded adaptive interval and never spin.
        with _lock:
            active_count = len(_active)
            last_candidates = int(_dispatcher_diagnostics.get("last_candidate_rows") or 0)
            last_global_limit = int(_dispatcher_diagnostics.get("last_effective_global_limit") or 0)
        if dispatched > 0:
            next_interval = 5.0
        elif active_count > 0 and last_global_limit > 0 and active_count >= last_global_limit:
            next_interval = 30.0
        elif active_count > 0:
            next_interval = 12.0
        elif last_candidates > 0:
            next_interval = 20.0
        else:
            next_interval = max(15.0, min(30.0, float(interval) * 2.0))
        _dispatcher_wakeup.wait(next_interval)
        _dispatcher_wakeup.clear()
    db.close_thread_conn()


def request_dispatch() -> bool:
    """Wake the persistent dispatcher after a durable queue or priority change."""
    with _lock:
        alive = bool(_thread and _thread.is_alive() and not _stop.is_set())
    if alive:
        _dispatcher_wakeup.set()
    return alive


def runtime_status() -> dict:
    """Expose the real local dispatcher/pool state for bottleneck diagnosis."""
    with _lock:
        executor = _executor
        dispatcher = _thread
        active = sorted(_active)
        active_nodes = {key: len(value) if isinstance(value, set) else (1 if value else 0)
                        for key, value in _active_nodes.items()}
        active_project_ids = sorted(int(pid) for pid, items in _active_projects.items() if items)
        active_batch_ids = sorted(int(bid) for bid, items in _active_batches.items() if items)
        diagnostics = dict(_dispatcher_diagnostics)
        watchdog_diagnostics = {
            "last_tick_at": _watchdog_last_tick_at,
            "last_tick_seconds": _watchdog_last_tick_seconds,
            "last_error": _watchdog_last_error,
            "last_recovered": _watchdog_last_recovered,
            "ticks": _watchdog_ticks,
            "timeout_seconds": _worker_stall_timeout_seconds(),
            "check_interval_seconds": 30,
        }
    pool_threads = []
    pool_queue_depth = None
    if executor is not None:
        try:
            pool_threads = [thread.name for thread in executor._threads if thread.is_alive()]
        except Exception:
            pool_threads = []
        try:
            pool_queue_depth = int(executor._work_queue.qsize())
        except Exception:
            pool_queue_depth = None
    try:
        from ..services import analysis_slot_leases, multipc
        cluster_analysis_slots = analysis_slot_leases.status(multipc.configuration())
    except Exception as exc:
        cluster_analysis_slots = {"enforced": False, "error": str(exc)[:300]}
    activity_status = _worker_activity_snapshot()
    return {
        "dispatcher_alive": bool(dispatcher and dispatcher.is_alive()),
        "stop_requested": _stop.is_set(),
        "active_item_ids": active,
        "active_item_count": len(active),
        "active_node_count": sum(1 for count in active_nodes.values() if count > 0),
        "active_node_keys": sorted(key for key, count in active_nodes.items() if count > 0),
        "active_project_ids": active_project_ids,
        "active_batch_ids": active_batch_ids,
        "pool_configured_workers": 3,
        "pool_alive_workers": len(pool_threads),
        "pool_thread_names": pool_threads,
        "pool_queue_depth": pool_queue_depth,
        "executor_available": executor is not None,
        "dispatcher": diagnostics,
        "watchdog": watchdog_diagnostics,
        "cluster_analysis_slots": cluster_analysis_slots,
        **activity_status,
        "watchdog_alive": bool(_watchdog_thread and _watchdog_thread.is_alive()),
    }


def queue_snapshot_context() -> dict:
    """Capture only process-local state needed by an isolated queue snapshot.

    This avoids calling Multi-PC filesystem probes or resource detection in the
    parent recovery thread while preserving the live worker/node/project/batch
    reservations that a child interpreter cannot observe by itself.
    """
    with _lock:
        active = sorted(_active)
        active_node_keys = sorted(
            key for key, value in _active_nodes.items()
            if (len(value) if isinstance(value, set) else (1 if value else 0)) > 0
        )
        active_project_ids = sorted(int(pid) for pid, items in _active_projects.items() if items)
        active_batch_ids = sorted(int(bid) for bid, items in _active_batches.items() if items)
        diagnostics = dict(_dispatcher_diagnostics)
        watchdog = {
            "last_tick_at": _watchdog_last_tick_at,
            "last_tick_seconds": _watchdog_last_tick_seconds,
            "last_error": _watchdog_last_error,
            "last_recovered": _watchdog_last_recovered,
            "ticks": _watchdog_ticks,
            "timeout_seconds": _worker_stall_timeout_seconds(),
            "check_interval_seconds": 30,
        }
        dispatcher_alive = bool(_thread and _thread.is_alive())
        watchdog_alive = bool(_watchdog_thread and _watchdog_thread.is_alive())
    activity = _worker_activity_snapshot()
    cluster_slots = diagnostics.get("last_cluster_slot_status") or {
        "mode": "unknown", "enforced": False, "free_slots": None,
    }
    worker_status = {
        "dispatcher_alive": dispatcher_alive,
        "active_item_count": len(active),
        "active_item_ids": active,
        "active_node_keys": active_node_keys,
        "active_project_ids": active_project_ids,
        "active_batch_ids": active_batch_ids,
        "dispatcher": diagnostics,
        "cluster_analysis_slots": cluster_slots,
        "watchdog": watchdog,
        "watchdog_alive": watchdog_alive,
        **activity,
    }
    return {
        "active_item_ids": active,
        "active_node_keys": active_node_keys,
        "active_project_ids": active_project_ids,
        "active_batch_ids": active_batch_ids,
        "worker_status": worker_status,
    }


def start(interval: float = 10.0) -> None:
    global _executor, _thread
    if _thread and _thread.is_alive():
        _start_watchdog()
        return
    runtime = _verify_admission_runtime()
    log.info("Admission runtime tervalidasi: %s · aging=%ss", runtime["module_file"], runtime["aging_seconds"])
    _recover_known_pre_admission_errors()
    _stop.clear()
    _dispatcher_wakeup.clear()
    _executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="analysis")
    _thread = threading.Thread(target=_loop, args=(interval,), name="batch-dispatcher", daemon=True)
    _thread.start()
    _start_watchdog()
    log.info("Batch worker aktif")


def stop(wait: bool = True) -> None:
    global _thread, _executor, _watchdog_thread
    _stop.set()
    _watchdog_stop.set()
    _dispatcher_wakeup.set()
    if _watchdog_thread:
        _watchdog_thread.join(timeout=3)
        if not _watchdog_thread.is_alive():
            _watchdog_thread = None
    if _thread:
        _thread.join(timeout=5)
    _thread = None
    if _executor:
        with _lock:
            for ev in _cancel_flags.values():
                ev.set()
        _executor.shutdown(wait=wait)
        _executor = None


def analyze_now(video_id: int) -> dict:
    """Analisis ulang satu video segera; tetap mematuhi reservasi semua simpul compound."""
    from ..services import multipc
    if not multipc.video_allowed(video_id): raise ValueError("Video dimiliki PC lain pada pembagian multi-PC.")
    item = db.query_one("SELECT * FROM batch_items WHERE video_id=? ORDER BY id DESC LIMIT 1", (video_id,))
    if not item:
        raise ValueError("Video tidak terdaftar pada batch.")
    if item["id"] in active_items() or item["status"] in ("analyzing", "processing", "analyzed"):
        raise ValueError("Video sedang dianalisis.")
    context = _context_for_item(int(item["id"]))
    if not context:
        raise ValueError("Identitas batch/proyek/simpul video tidak dapat diverifikasi.")
    batch_id, project_id, node_keys_raw = context
    candidate_node_keys = set(node_keys_raw or ("__unknown_node__",))
    from datetime import datetime, timedelta
    from ..services.monitoring_dashboard import canonical_node_key, config as monitoring_config, registered_nodes_for_values
    from ..services.hourly_slot import row_event_slot_keys, event_slot_keys
    cutoff = (datetime.now() - timedelta(minutes=60)).isoformat(timespec="seconds")
    history_cutoff = (datetime.now() - timedelta(days=90)).isoformat(timespec="seconds")
    cfg = monitoring_config()
    candidate_row = db.query_one("""SELECT v.location_name,v.event_date,
            COALESCE(NULLIF(v.event_time,''),g.event_time) AS event_time,
            v.filename,v.source_meta_json,v.metadata_json,p.location_name AS project_location,
            p.name AS project_name FROM source_videos v JOIN projects p ON p.id=v.project_id
            LEFT JOIN location_groups g ON g.id=v.location_group_id WHERE v.id=?""", (int(video_id),)) or {}
    candidate_slots = event_slot_keys(candidate_node_keys, candidate_row.get("event_date"), candidate_row.get("event_time"))
    recent_rows = db.query("""SELECT v.location_name,v.filename,v.source_meta_json,v.metadata_json,
            COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date,
            COALESCE(NULLIF(v.event_time,''),g.event_time) AS event_time,
            p.location_name AS project_location,p.name AS project_name,a.finished_at
        FROM analysis_jobs a JOIN source_videos v ON a.video_id=v.id
        LEFT JOIN location_groups g ON g.id=v.location_group_id
        JOIN projects p ON p.id=v.project_id
        WHERE a.status='done' AND a.finished_at>=?""", (history_cutoff,))
    for recent_row in recent_rows:
        values = (recent_row.get("location_name"), recent_row.get("project_location"), recent_row.get("project_name"),
                  recent_row.get("filename"), recent_row.get("source_meta_json"), recent_row.get("metadata_json"))
        recent_names = registered_nodes_for_values(*values, cfg=cfg)
        recent_keys = {canonical_node_key(name, cfg) for name in recent_names}
        if not recent_keys:
            name = recent_row.get("location_name") or recent_row.get("project_location") or recent_row.get("project_name") or ""
            recent_keys = {canonical_node_key(name, cfg) if name else "__unknown_node__"}
        recent_slots = row_event_slot_keys(recent_keys, recent_row)
        same_event_slot = bool(candidate_slots and (candidate_slots & recent_slots))
        legacy_cooldown = (not candidate_slots and not recent_slots
                           and recent_row.get("finished_at") and str(recent_row.get("finished_at")) >= cutoff
                           and bool(candidate_node_keys & recent_keys))
        if same_event_slot or legacy_cooldown:
            raise ValueError("Simpul ini sudah memiliki hasil pada tanggal dan jam rekaman yang sama. Satu video sukses per simpul unik/jam; metadata waktu lama yang belum lengkap memakai fallback cooldown 60 menit.")
    with _lock:
        if item["id"] in _active:
            raise ValueError("Video sudah masuk worker.")
        if any(_active_node_count(key) for key in candidate_node_keys) or _active_project_count(project_id) or _active_batch_count(batch_id):
            raise ValueError("Masih ada video aktif pada salah satu simpul, proyek, atau batch ini. Selesaikan video tersebut terlebih dahulu.")
        active_rows = db.query("""SELECT i.id,i.batch_id,b.project_id,v.location_name,v.filename,
                v.source_meta_json,v.metadata_json,p.name AS project_name,p.location_name AS project_location
            FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
            JOIN source_videos v ON v.id=i.video_id JOIN projects p ON p.id=b.project_id
            WHERE i.status IN ('analyzing','analyzed','processing') AND i.id<>?""", (int(item["id"]),))
        for active_row in active_rows:
            if int(active_row.get("batch_id") or 0) == batch_id or int(active_row.get("project_id") or 0) == project_id:
                raise ValueError("Video lain pada proyek atau batch ini masih aktif.")
            values = (active_row.get("location_name"), active_row.get("project_location"), active_row.get("project_name"),
                      active_row.get("filename"), active_row.get("source_meta_json"), active_row.get("metadata_json"))
            active_names = registered_nodes_for_values(*values, cfg=cfg)
            active_keys = {canonical_node_key(name, cfg) for name in active_names}
            if not active_keys:
                name = active_row.get("location_name") or active_row.get("project_location") or active_row.get("project_name") or ""
                active_keys = {canonical_node_key(name, cfg) if name else "__unknown_node__"}
            if candidate_node_keys & active_keys:
                raise ValueError("Salah satu simpul video ini sedang dianalisis oleh item lain.")
        from ..core.uaip.admission import capacity
        current_settings = db.get_settings()
        requested_global = max(1, min(3, int(current_settings.get("global_trimmer_concurrency") or current_settings.get("default_concurrency") or 3)))
        live_limit = _effective_worker_limit(capacity(), 3, requested_global)
        if len(_active) >= live_limit:
            raise ValueError(f"Seluruh slot analisis global sedang terpakai ({len(_active)}/{live_limit}). Video tetap dapat dijalankan melalui antrean otomatis.")
        with db.transaction() as conn:
            claimed = conn.execute("""UPDATE batch_items SET status='analyzing', progress=0,
                stage='Menunggu slot resource bersama · manual', error=NULL, error_code=NULL,
                error_stage=NULL, error_recommendation=NULL, retry_after=NULL, attempts=0,
                queue_entered_at=?, defer_reason=NULL, defer_kind=NULL, defer_count=0,
                candidate_count=0, started_at=NULL, finished_at=NULL, last_progress_at=NULL
                WHERE id=? AND status NOT IN ('analyzing','processing','analyzed')
                AND EXISTS(SELECT 1 FROM batch_jobs WHERE id=batch_items.batch_id AND status!='cancelled')""", (time.time(), item['id'])).rowcount
        if not claimed: raise ValueError("Video sudah masuk antrean atau batch dibatalkan.")
        _active.add(item["id"])
        _cancel_flags.setdefault(item["id"], threading.Event())
        _register_active_context(item["id"], batch_id, project_id, tuple(sorted(candidate_node_keys)))
    try:
        if _executor is None:
            start()
        if _executor is None:
            raise RuntimeError("Worker pool Trimmer belum tersedia; pekerjaan tetap berada di antrean durable.")
        _executor.submit(process_item, item["id"])
    except Exception:
        with _lock: _cancel_flags.pop(item["id"],None)
        _release_active_item(item["id"])
        db.execute("UPDATE batch_items SET status='waiting',stage='Menunggu worker startup' WHERE id=? AND status='analyzing'",(item['id'],))
        raise
    return {"status":"analyzing","video_id":int(video_id),"node_keys":sorted(candidate_node_keys)}

