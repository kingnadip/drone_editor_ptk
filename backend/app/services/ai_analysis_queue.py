"""Persistent automatic visual-analysis queue shared by Downloader and Trimmer.

Each physical media path is analyzed once per file signature. Reports include real
object detections and annotated preview frames when a supported local ONNX model is
available. Network/model failures are retried with backoff; no files are deleted.
"""
from __future__ import annotations
import hashlib, json, math, os, threading, time
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.config import paths
from ..core.logging_setup import get_logger
from ..database import db
from .visual_evidence_contract import VISUAL_EVIDENCE_CONTRACT

# Increment when class filtering, confidence policy, box handling, or output
# semantics change. Old reports must be re-analysed, not silently reused.
AI_ANALYSIS_DETECTION_POLICY_VERSION = "uaip-transport-ontology-v7-motion-queue"
ROAD_USER_CONFIDENCE_THRESHOLDS = {
    "person": 0.38, "bicycle": 0.36, "car": 0.38, "motorcycle": 0.40,
    "bus": 0.42, "truck": 0.42, "van": 0.44, "pickup": 0.44,
    "trailer": 0.46, "motorized-three-wheeler": 0.44,
    "nonmotorized-three-wheeler": 0.44, "other-vehicle": 0.48, "tricycle": 0.44,
}
# Rare context classes use a permissive candidate threshold. Low-confidence
# candidates remain visible with an uncertainty marker instead of being suppressed.
CONTEXT_TRANSPORT_CONFIDENCE_THRESHOLDS = {"boat": 0.20, "ship": 0.20, "train": 0.20, "airplane": 0.20}
ROAD_MOTOR_LABELS = frozenset({"car", "motorcycle", "bus", "truck", "van", "pickup", "trailer", "tricycle", "motorized-three-wheeler", "other-vehicle"})
ROAD_USER_LABELS = frozenset({"person", "bicycle", "nonmotorized-three-wheeler", *ROAD_MOTOR_LABELS})
NON_ROAD_TRANSPORT_LABELS = frozenset({"boat", "ship", "train", "airplane"})

log = get_logger("ai_analysis_queue")
BASE = paths.data / "intelligence"
QUEUE_FILE = BASE / "ai_analysis_queue.json"
REPORT_FILE = BASE / "ai_analysis_reports.json"
PREVIEW_DIR = BASE / "ai_analysis_previews"
_LOCK = threading.RLock()
_WAKE = threading.Event()
_STOP = threading.Event()
_THREAD = None  # Backward-compatible handle to the first worker.
_THREADS: list[threading.Thread] = []
_ACTIVE_KEYS: set[str] = set()
_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_REQUEST_LOCK = threading.RLock()
_DISCOVERY_THREAD = None
_REPORT_CACHE_LOCK = threading.RLock()
_REPORT_CACHE = None
_REPORT_CACHE_MTIME_NS = -1


def _now(): return datetime.now().astimezone().isoformat(timespec="seconds")
def _document_key(path: Path) -> str | None:
    if path == QUEUE_FILE: return "ai_analysis_queue"
    if path == REPORT_FILE: return "ai_analysis_reports"
    return None

def _read(path: Path, default):
    key = _document_key(path)
    if key:
        try:
            row = db.query_one("SELECT payload_json AS payload_text FROM ai_analysis_documents WHERE document_key=?", (key,))
            if row and row.get("payload_text"):
                return json.loads(row["payload_text"])
        except Exception as exc:
            log.debug("SQLite AI Analysis belum siap; gunakan JSON mirror: %s", exc)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default
    if key:
        try:
            db.execute("INSERT INTO ai_analysis_documents(document_key,payload_json,updated_at) VALUES(?,?,?) "
                       "ON CONFLICT(document_key) DO NOTHING",
                       (key, json.dumps(value, ensure_ascii=False, default=str), _now()))
        except Exception as exc:
            log.debug("Migrasi JSON AI Analysis ke SQLite tertunda: %s", exc)
    return value

def _write(path: Path, value):
    global _REPORT_CACHE, _REPORT_CACHE_MTIME_NS
    payload = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    key = _document_key(path)
    if key:
        # SQLite is the transactional copy; JSON remains a human-readable backup.
        db.execute("INSERT INTO ai_analysis_documents(document_key,payload_json,updated_at) VALUES(?,?,?) "
                   "ON CONFLICT(document_key) DO UPDATE SET payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                   (key, payload, _now()))
    path.parent.mkdir(parents=True, exist_ok=True); tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8"); os.replace(tmp, path)
    if key == "ai_analysis_reports":
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = -1
        with _REPORT_CACHE_LOCK:
            _REPORT_CACHE = value
            _REPORT_CACHE_MTIME_NS = stamp
def _state():
    data = _read(QUEUE_FILE, {})
    if not isinstance(data, dict): data = {}
    if not isinstance(data.get("items"), dict): data["items"] = {}
    return data
def _reports():
    """Cache the large report index instead of decoding it for every report GET."""
    global _REPORT_CACHE, _REPORT_CACHE_MTIME_NS
    try:
        stamp = REPORT_FILE.stat().st_mtime_ns
    except OSError:
        stamp = -1
    with _REPORT_CACHE_LOCK:
        if _REPORT_CACHE is not None and stamp == _REPORT_CACHE_MTIME_NS:
            return _REPORT_CACHE
        data = _read(REPORT_FILE, {})
        if not isinstance(data, dict):
            data = {}
        _REPORT_CACHE = data
        try:
            _REPORT_CACHE_MTIME_NS = REPORT_FILE.stat().st_mtime_ns
        except OSError:
            _REPORT_CACHE_MTIME_NS = -1
        return _REPORT_CACHE
def _save_state(data): data["updated_at"] = _now(); _write(QUEUE_FILE, data)
def _delay():
    # Keep one bounded worker to avoid CPU/RAM oversubscription, but do not impose
    # a multi-minute artificial delay between independent videos. Real inference
    # time already provides natural back-pressure.
    try: return max(0, min(600, int(os.getenv("DRONE_VIDEO_ANALYSIS_DELAY_SECONDS", "0"))))
    except ValueError: return 5
def _discovery():
    try: return max(60, min(1800, int(os.getenv("DRONE_VIDEO_ANALYSIS_DISCOVERY_SECONDS", "300"))))
    except ValueError: return 300
def _max_attempts():
    try: return max(0, min(20, int(os.getenv("DRONE_VIDEO_ANALYSIS_MAX_ATTEMPTS", "3"))))
    except ValueError: return 0


def _worker_count():
    """Bound concurrent video analysis by the shared UAIP hardware policy."""
    try:
        from ..core.uaip.resources import resource_snapshot
        maximum = int(resource_snapshot().get("recommendations", {}).get("max_ai_jobs", 1))
    except Exception:
        maximum = 1
    try:
        requested = int(os.getenv("DRONE_VIDEO_ANALYSIS_WORKERS", "0"))
    except (TypeError, ValueError):
        requested = 0
    # An explicit environment override may reduce, never exceed, the global budget.
    if requested > 0:
        return max(1, min(4, maximum, requested))
    return max(1, min(2, maximum))


def _resource_capacity_for_video_analysis() -> tuple[bool, str | None]:
    """Pause inference when CPU/RAM pressure threatens the desktop application."""
    try:
        from ..core.uaip.resources import resource_snapshot
        snapshot = resource_snapshot(force=False)
        summary = snapshot.get("summary") or {}
        available_ram = float(summary.get("available_ram_gb") or 0)
        cpu_load = float(summary.get("cpu_load_percent") or 0)
        min_disk_gb = max(1.0, min(8.0, float(os.getenv("DVP_AI_ANALYSIS_MIN_FREE_DISK_GB", "2.0"))))
        if (snapshot.get("storage", {}).get("free_bytes") or 0) < min_disk_gb*1024**3:
            return False, f"Disk headroom below {min_disk_gb:.1f} GiB."
        if available_ram < 2.2:
            return False, f"RAM headroom {available_ram:.1f} GB (<2.2 GB)."
        if cpu_load >= 82.0:
            return False, f"CPU load {cpu_load:.0f}% (>=82%)."
        # At 75–82% allow only one bounded analysis worker; _worker_count()
        # already clamps the CPU-only profile to a single active video.
        return True, None
    except Exception:
        # If telemetry fails, keep a single worker but do not stop legacy analysis.
        return True, None

def duration_aware_sample_positions(total_frames: int, fps: float, *,
                                    interval_seconds: float | None = None,
                                    max_samples: int | None = None) -> list[int]:
    """Return samples spanning the full recording rather than a fixed frame cap.

    The interval sets the target density; the maximum is only a memory/CPU safety
    limit. Positions are evenly distributed so even a capped sample includes the
    first and final decodable regions of the timeline.
    """
    try:
        frame_total = max(0, int(total_frames))
        frame_rate = float(fps)
    except (TypeError, ValueError, OverflowError):
        return []
    if frame_total <= 0 or frame_rate <= 0:
        return []
    if interval_seconds is None:
        try:
            interval_seconds = float(os.getenv("DRONE_VIDEO_ANALYSIS_SAMPLE_INTERVAL_SECONDS", "30"))
        except (TypeError, ValueError):
            interval_seconds = 30.0
    if max_samples is None:
        try:
            max_samples = int(os.getenv("DRONE_VIDEO_ANALYSIS_MAX_SAMPLES", "900"))
        except (TypeError, ValueError):
            max_samples = 3000
    interval = max(1.0 / 0.7, min(120.0, float(interval_seconds)))
    maximum = max(2, min(10000, int(max_samples)))
    duration = frame_total / frame_rate
    sample_count = max(2, min(maximum, int(math.ceil(duration / interval)) + 1))
    # Decoding every frame of a very short clip costs less than a sampling seek.
    if frame_total <= max(sample_count, 300):
        return list(range(frame_total))
    positions = sorted({int(round(i * (frame_total - 1) / (sample_count - 1)))
                        for i in range(sample_count)})
    return positions


def _signature(path):
    try:
        st = Path(path).expanduser().resolve().stat(); return int(st.st_size), int(st.st_mtime_ns)
    except OSError: return None

def _key(path):
    canonical = os.path.normcase(os.path.realpath(os.path.expanduser(str(path))))
    return hashlib.sha1(canonical.encode("utf-8", "replace")).hexdigest()[:20]

def _is_eligible_transport_drone(row: dict) -> tuple[bool, str]:
    """Validate the source provenance and accept any explicit evidence basis.

    Title, independent metadata, local LLM identity, or a positive visual triage
    may admit the video. A pending visual scan is not a rejection and is never
    silently promoted into a full-analysis job.
    """
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else row.get("source_meta")
    if not isinstance(meta, dict):
        return False, "Metadata sumber tidak tersedia untuk identifikasi video."
    source_type = str(meta.get("source_manager_type") or meta.get("source") or "").casefold()
    source_video_id = str(meta.get("source_video_id") or meta.get("video_id") or "").strip()
    transport_scope = source_type in {"youtube", "whatsapp", "youtube_report", "whatsapp_report", "source_manager"} or bool(source_video_id)
    if not transport_scope:
        return False, "Video bukan bagian dari inventaris sumber pemantauan."

    eligibility = meta.get("analysis_eligibility") if isinstance(meta.get("analysis_eligibility"), dict) else {}
    if eligibility.get("eligible") is True:
        basis = str(eligibility.get("basis") or "accepted_evidence")
        return True, f"Lolos gerbang bukti sumber: {basis}."

    screening = meta.get("metadata_screening") if isinstance(meta.get("metadata_screening"), dict) else {}
    gate = screening.get("title_gate") if isinstance(screening.get("title_gate"), dict) else {}
    if gate.get("valid") is True:
        return True, "Lolos bukti judul simpul/tanggal/jam."
    if screening.get("metadata_match") is True:
        return True, "Lolos kecocokan metadata sumber/nama simpul."
    visual = meta.get("identification_visual_screening") if isinstance(meta.get("identification_visual_screening"), dict) else {}
    if visual.get("status") == "relevant" and visual.get("repeated_vehicle_evidence") is True:
        return True, "Lolos bukti visual transportasi berulang."
    llm = meta.get("llm_identity_match") if isinstance(meta.get("llm_identity_match"), dict) else {}
    if llm.get("matched") is True and float(llm.get("score") or 0) >= 0.82:
        return True, "Lolos pencocokan metadata semantik LLM lokal."
    return False, str(eligibility.get("reason") or screening.get("pipeline_reason") or
                      "Menunggu bukti judul, metadata, LLM lokal atau visual yang cukup; bukan penolakan permanen.")


def _trimmer_preview_report(path, source_refs, sig):
    """Return a compatible summary from an up-to-date Trimmer result, without re-running CV.

    Trimmer provides scene/candidate/detection evidence. Unless a MOT result is present
    in that result, unique vehicle counts deliberately remain unavailable.
    """
    for source in source_refs or []:
        if source.get("type") != "source_videos":
            continue
        try:
            job = db.query_one(
                "SELECT id, result_json, finished_at FROM analysis_jobs WHERE video_id=? AND status='done' "
                "ORDER BY COALESCE(finished_at, started_at) DESC, id DESC LIMIT 1",
                (int(source.get("id") or 0),),
            )
        except Exception:
            job = None
        result = (job or {}).get("result") if isinstance((job or {}).get("result"), dict) else {}
        source_sig = result.get("source_signature") if isinstance(result.get("source_signature"), dict) else {}
        if not source_sig or source_sig.get("size_bytes") != sig[0] or source_sig.get("mtime_ns") != sig[1]:
            continue
        raw_snapshots = result.get("detection_snapshots") if isinstance(result.get("detection_snapshots"), list) else []
        # Reuse applies the same road/context ontology. Train/airplane/boat/ship
        # remain visible in the context group instead of vanishing on reuse.
        classes = {}
        total = 0
        confidence_values = []
        timeline = []
        snapshots = []
        track_observations = {}
        for snap in raw_snapshots:
            raw_detections = snap.get("detections") if isinstance(snap, dict) else []
            raw_detections = raw_detections if isinstance(raw_detections, list) else []
            detections = []
            for det in raw_detections:
                if not isinstance(det, dict) or det.get("classification_candidate"):
                    continue
                clean_det, rejection, canonical = _filter_analysis_detection(det, _ReuseLabelResolver())
                if clean_det is None and rejection == "context_transport":
                    clean_det = _normalize_context_transport_detection(det, canonical)
                if clean_det is None:
                    continue
                merged_detection = {**det, **clean_det}
                detections.append(merged_detection)
                classes[canonical] = classes.get(canonical, 0) + 1
                confidence_values.append(float(clean_det["confidence"]))
                track_id = merged_detection.get("track_id")
                if track_id is not None:
                    try:
                        track_id = int(track_id)
                        row = track_observations.setdefault(track_id, {"label": canonical, "observations": 0})
                        row["observations"] += 1
                    except (TypeError, ValueError):
                        pass
            total += len(detections)
            if isinstance(snap, dict):
                clean_snapshot = {**snap, "detections": detections}
                snapshots.append(clean_snapshot)
                if snap.get("time") is not None:
                    timeline.append({"time": snap.get("time"), "detections": len(detections),
                                     "vehicle_detections": sum(1 for det in detections if det.get("label") in ROAD_MOTOR_LABELS),
                                     "classes": sorted({str(det.get("label") or "") for det in detections}),
                                     "objects": [{"class_id": det.get("class_id", -1),
                                                  "label": det.get("label"),
                                                  "confidence": det.get("confidence"),
                                                  "box": det.get("box"),
                                                  "track_id": det.get("track_id")}
                                                 for det in detections],
                                     "objects_truncated": False,
                                     "evidence_source": "trimmer_vehicle_detection_snapshot"})
        stable_tracks = {track_id: row for track_id, row in track_observations.items()
                         if row.get("observations", 0) >= 2}
        stable_vehicle_tracks = {track_id: row for track_id, row in stable_tracks.items()
                                 if row.get("label") in ROAD_MOTOR_LABELS}
        stable_context_tracks = {track_id: row for track_id, row in stable_tracks.items()
                                 if row.get("label") in NON_ROAD_TRANSPORT_LABELS}
        vehicle_counts_by_class = {}
        for row in stable_vehicle_tracks.values():
            label = row["label"]
            vehicle_counts_by_class[label] = vehicle_counts_by_class.get(label, 0) + 1
        # Recount road-traffic totals only from road-class IDs. The context track
        # registry is emitted separately and never enters vehicle counts.
        tracking = {
            "status": "completed" if stable_tracks else "unavailable",
            "tracker": "reused_filtered_trimmer_track_ids",
            "vehicle_count_unique": len(stable_vehicle_tracks) if stable_tracks else None,
            "vehicle_count_stable_tracks": len(stable_vehicle_tracks),
            "road_user_count_unique": sum(1 for row in stable_tracks.values() if row.get("label") in ROAD_USER_LABELS) if stable_tracks else None,
            "vehicle_counts_by_class": vehicle_counts_by_class,
            "context_transport_count_unique": len(stable_context_tracks) if stable_tracks else None,
            "context_transport_counts_by_class": {label: sum(1 for row in stable_context_tracks.values() if row.get("label") == label)
                                                   for label in sorted({row.get("label") for row in stable_context_tracks.values()})},
            "context_transport_tracking_note": "Train, airplane, boat dan ship dipertahankan pada overlay/timeline/track terpisah; tidak masuk traffic count jalan.",
            "counting_reliability_note": "Jumlah unik road-user dihitung dari track ID road-user saja. Transportasi non-road tetap tersedia pada track konteks terpisah.",
        }
        return {
            "key": _key(path), "detection_policy_version": AI_ANALYSIS_DETECTION_POLICY_VERSION,
            "analysis_pipeline_version": AI_ANALYSIS_DETECTION_POLICY_VERSION,
            "process_id": "shared_visual_evidence_reuse",
            "process_label": "Evidence AI bersama · digunakan ulang dari AI Trimmer",
            "process_role": "reused_trimmer_evidence_no_duplicate_inference",
            "filename": Path(path).name, "sources": source_refs or [],
            "evidence_contract": VISUAL_EVIDENCE_CONTRACT,
            "detector_available": bool(result.get("detector_available", False)),
            "duration_seconds": result.get("duration"), "sampled_frames": result.get("samples"),
            "total_detections": total, "unique_objects": len(stable_tracks) if stable_tracks else None,
            "stable_object_tracks": len(stable_tracks) if stable_tracks else None,
            "unique_objects_by_class": ({label: sum(1 for row in stable_tracks.values() if row["label"] == label)
                                         for label in sorted({row["label"] for row in stable_tracks.values()})} if stable_tracks else {}),
            "mean_confidence": round(sum(confidence_values) / len(confidence_values), 4) if confidence_values else None,
            "detector": result.get("detector"), "device": (result.get("analysis_profile") or {}).get("hardware"),
                        "classes": [{"label": k, "count": v} for k, v in sorted(classes.items(), key=lambda x: x[1], reverse=True)],
            "vehicle_observations_only": True,
            "road_user_observations_only": True,
            "excluded_non_road_object_classes": True,
            "detection_filter": {"policy_version": AI_ANALYSIS_DETECTION_POLICY_VERSION,
                                 "scope": "person_bicycle_car_motorcycle_bus_truck_van_tricycle",
                                 "raw_detector_observations": sum(len(snap.get("detections") or []) for snap in raw_snapshots if isinstance(snap, dict)),
                                 "accepted_road_user_observations": total,
                                 "excluded_non_road_observations": max(0, sum(len(snap.get("detections") or []) for snap in raw_snapshots if isinstance(snap, dict)) - total)},
            "patterns": [], "traffic_visual_assessment": {"status": "available_from_trimmer", "events": result.get("events", [])},
            "traffic_congestion_index_visual": None, "queue_visual_assessment": {"status": "not_derived"},
            "weather_visual_assessment": {"status": "visual_cues_only_not_inferred"},
            "vehicle_presence_ratio": None, "mean_vehicles_per_sample": None,
            "sample_interval_seconds": None, "sampling_strategy": "reused_trimmer_adaptive_analysis",
            "spatial_distribution": {}, "cooccurrence": {}, "timeline": timeline,
            "snapshots": snapshots, "tracking_analysis": tracking,
            "reused_from_trimmer": {"analysis_job_id": job.get("id"), "evidence_version": result.get("source_evidence_version"),
                                    "source_signature": source_sig, "duplicate_inference": False,
                                    "source_passes": result.get("analysis_pipeline") or result.get("passes") or [],
                                    "quality_audit": result.get("quality_audit") or result.get("frame_quality_audit"),
                                    "time_marks": result.get("time_marks") or result.get("time_markers") or []},
            "updated_at": _now(), "size_bytes": sig[0], "mtime_ns": sig[1],
            "quality_note": "Deteksi/snapshot/event berasal dari hasil Trimmer yang sama. Total deteksi adalah observasi frame, bukan jumlah objek unik. MOT/unique count hanya tersedia bila hasil analisis sumber menyimpan tracking ID yang valid."
        }
    return None


def _trimmer_reuse_report(path, source_refs, sig):
    """Reuse the completed Trimmer evidence instead of running a second detector.

    The preview adapter preserves the distinction between frame observations and
    unique tracked objects. It also checks the exact source signature, so a changed
    media file cannot inherit stale detections.
    """
    return _trimmer_preview_report(path, source_refs, sig)


def _preserve_previous_report(key, previous):
    if not isinstance(previous, dict) or not previous:
        return
    payload = json.dumps(previous, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()
    target = BASE / 'report_history' / (digest + '.json')
    if not target.exists():
        _write(target, previous)


def _report_current(report, size, mtime, detector_ready=False):
    return (report.get('size_bytes') == size and report.get('mtime_ns') == mtime
            and report.get('detection_policy_version') == AI_ANALYSIS_DETECTION_POLICY_VERSION
            and report.get('process_id') == 'full_video_analysis'
            and (not detector_ready or bool(report.get('detector_available')) or bool(report.get('detector_upgrade_attempted'))))


def _detector_ready_cached():
    # Inspect existing state; do not load model or run a forward test on discovery.
    from .ai_service import _YOLOX_S_STATE
    return bool(_YOLOX_S_STATE.get('ready'))

def _discover_library_impl(limit=1000):
    """Reconcile Downloader media_library and Trimmer source_videos, deduped by path."""
    limit = max(1, min(5000, int(limit)))
    rows = []
    try:
        rows.extend(db.query("SELECT id,path,filename,metadata_json FROM media_library WHERE status='available' ORDER BY id DESC LIMIT ?", (limit,)))
    except Exception as exc: log.warning("Tidak dapat membaca media_library: %s", exc)
    try:
        rows.extend(db.query("SELECT id,path,filename,source_meta_json FROM source_videos ORDER BY id DESC LIMIT ?", (limit,)))
    except Exception as exc: log.warning("Tidak dapat membaca source_videos: %s", exc)
    # Confirmed older duplicates stay in the archive but are excluded from
    # automatic downstream analysis. Possible duplicates remain eligible until
    # an operator confirms the review result.
    excluded_paths = set()
    excluded_canonical_by_path = {}
    for row in rows:
        meta = row.get("source_meta") if isinstance(row.get("source_meta"), dict) else {}
        duplicate = meta.get("duplicate_detection") if isinstance(meta.get("duplicate_detection"), dict) else {}
        path = str(row.get("path") or "")
        canonical_path = os.path.normcase(os.path.realpath(os.path.expanduser(path))) if path else ""
        # Queue the source immediately. Duplicate screening is allowed a short
        # head start in process_one, but it must never keep a valid video out of
        # the visual queue indefinitely.
        if duplicate.get("status") == "confirmed_duplicate_group" and duplicate.get("is_canonical") is False and canonical_path:
            excluded_paths.add(canonical_path)
            excluded_canonical_by_path[canonical_path] = int(duplicate.get("canonical_video_id") or 0)
    grouped = {}
    for row in rows:
        path = str(row.get("path") or "")
        canonical_path = os.path.normcase(os.path.realpath(os.path.expanduser(path))) if path else ""
        if canonical_path in excluded_paths:
            continue
        eligible, reason = _is_eligible_transport_drone(row)
        if not eligible:
            continue
        sig = _signature(path)
        if not sig: continue
        key = _key(path)
        target = grouped.setdefault(key, {"key": key, "path": str(Path(path).resolve()), "filename": row.get("filename") or Path(path).name,
                                          "size_bytes": sig[0], "mtime_ns": sig[1], "sources": []})
        src = "media_library" if "metadata" in row else "source_videos"
        ref_id = int(row.get("id") or 0)
        if {"type": src, "id": ref_id} not in target["sources"]: target["sources"].append({"type": src, "id": ref_id})
    reusable_reports = {}
    for key, found in grouped.items():
        reusable = _trimmer_reuse_report(found["path"], found.get("sources"),
                                          (found["size_bytes"], found["mtime_ns"]))
        if reusable:
            reusable_reports[key] = reusable
    queued = skipped = changed = 0
    with _LOCK:
        state = _state(); reports = _reports(); items = state["items"]
        # Reconcile queue rows that may have completed before a newer duplicate
        # upload was discovered. Keep their historical reports, but prevent
        # old copies from remaining eligible for downstream processing.
        eligible_keys = set(grouped)
        for item_key, item in items.items():
            if not isinstance(item, dict):
                continue
            existing_path = str(item.get("path") or "")
            canonical_path = os.path.normcase(os.path.realpath(os.path.expanduser(existing_path))) if existing_path else ""
            canonical_id = excluded_canonical_by_path.get(canonical_path)
            if canonical_id:
                item.update({"status": "skipped_duplicate", "canonical_video_id": canonical_id,
                             "updated_at": _now(), "last_error": None,
                             "skip_reason": "Duplikat terkonfirmasi; gunakan unggahan terbaru sebagai sumber kanonis."})
            elif item_key not in eligible_keys and item.get("status") in {"queued", "retry_wait", "waiting_duplicate_scan"}:
                item.update({"status": "waiting_identity_evidence", "updated_at": _now(), "last_error": None,
                             "skip_reason": "Belum ada bukti sumber yang cukup; menunggu metadata/identifikasi visual, bukan dihapus."})
        for key, found in grouped.items():
            item = items.get(key) if isinstance(items.get(key), dict) else {}
            report = reports.get(key) if isinstance(reports.get(key), dict) else {}
            same_signature = item.get("size_bytes") == found["size_bytes"] and item.get("mtime_ns") == found["mtime_ns"]
            report_current = _report_current(report, found["size_bytes"], found["mtime_ns"], _detector_ready_cached())
            if same_signature and report_current:
                item.update({k: found[k] for k in ("filename", "sources", "path")}); item["status"] = "completed"; items[key] = item; skipped += 1; continue
            if key in reusable_reports:
                reports[key] = reusable_reports[key]
                item.update({**found, "process_id": "shared_visual_evidence_reuse",
                             "process_label": "Evidence AI bersama · digunakan ulang dari AI Trimmer",
                             "status": "completed", "reused_from_trimmer": True,
                             "completed_at": _now(), "updated_at": _now(), "last_error": None,
                             "total_detections": reusable_reports[key].get("total_detections"),
                             "detector": reusable_reports[key].get("detector"),
                             "vehicle_count_unique": (reusable_reports[key].get("tracking_analysis") or {}).get("vehicle_count_unique")})
                items[key] = item; skipped += 1; continue
            if _trimmer_analysis_pending(found.get("sources")):
                item.update({**found, "process_id": "waiting_trimmer_evidence",
                             "process_label": "Menunggu hasil Trimmer untuk dipakai ulang",
                             "status": "waiting_trimmer_evidence", "updated_at": _now(),
                             "last_error": None,
                             "skip_reason": "Analisis Trimmer sedang berjalan. AI Analysis akan memakai ulang evidence Trimmer agar CPU tidak menjalankan detektor yang sama dua kali."})
                items[key] = item; skipped += 1; continue
            if same_signature and item.get("status") in {"queued", "processing", "retry_wait", "waiting_duplicate_scan", "waiting_trimmer_evidence"}:
                item.update({"filename": found["filename"], "sources": found["sources"], "path": found["path"]}); items[key] = item; skipped += 1; continue
            items[key] = {**found, "process_id": "full_video_analysis", "process_label": "Analisis visual penuh sepanjang timeline",
                          "status": "queued", "attempt_count": 0, "max_attempts": _max_attempts(),
                          "enqueued_at": _now(), "updated_at": _now(), "next_retry_at": None, "last_error": None}
            queued += 1; changed += int(bool(item))
        state["last_discovery_at"] = _now(); _save_state(state)
        if reusable_reports:
            _write(REPORT_FILE, reports)
    if queued: _WAKE.set()
    return {"discovered": len(grouped), "queued": queued, "skipped": skipped, "changed": changed}


def discover_library(limit=1000):
    """Run one discovery scan at a time to avoid duplicate full-library walks."""
    if not _DISCOVERY_LOCK.acquire(blocking=False):
        return {"state": "already_running", "discovered": 0, "queued": 0, "skipped": 0, "changed": 0}
    try:
        return _discover_library_impl(limit)
    finally:
        _DISCOVERY_LOCK.release()


def _run_requested_discovery():
    global _DISCOVERY_THREAD
    try:
        result = discover_library()
        log.info("Permintaan sinkronisasi AI Analysis selesai: %s", result)
    except Exception as exc:
        log.warning("Permintaan sinkronisasi AI Analysis gagal: %s", exc)
    finally:
        with _DISCOVERY_REQUEST_LOCK:
            _DISCOVERY_THREAD = None


def request_discovery():
    """Schedule library reconciliation and return immediately to the HTTP caller."""
    global _DISCOVERY_THREAD
    with _DISCOVERY_REQUEST_LOCK:
        if _DISCOVERY_THREAD is not None and _DISCOVERY_THREAD.is_alive():
            return {"accepted": False, "state": "running", "message": "Sinkronisasi pustaka sudah berjalan."}
        if _DISCOVERY_LOCK.locked():
            return {"accepted": False, "state": "running", "message": "Worker sedang menemukan pustaka."}
        _DISCOVERY_THREAD = threading.Thread(target=_run_requested_discovery,
                                             name="ai-analysis-discovery-request", daemon=True)
        _DISCOVERY_THREAD.start()
        _WAKE.set()
        return {"accepted": True, "state": "scheduled", "message": "Sinkronisasi pustaka dijadwalkan di background."}

def _resolve_detection_label(detection: dict, detector) -> str:
    """Resolve explicit/custom/COCO labels without coercing non-vehicles to cars."""
    explicit = str(detection.get("label") or "").strip()
    if explicit:
        return explicit.casefold().replace("_", "-").replace(" ", "-")
    try:
        class_id = int(detection.get("class_id", -1))
    except (TypeError, ValueError):
        return ""
    names = getattr(detector, "class_names_by_id", None) or getattr(detector, "class_names", None) or {}
    if isinstance(names, dict):
        value = names.get(class_id, names.get(str(class_id)))
        if value:
            return str(value).strip().casefold().replace("_", "-").replace(" ", "-")
    try:
        from .ai_service import COCO_CLASS_NAMES
        if 0 <= class_id < len(COCO_CLASS_NAMES):
            return str(COCO_CLASS_NAMES[class_id]).casefold().replace("_", "-").replace(" ", "-")
    except Exception:
        pass
    return ""


class _ReuseLabelResolver:
    class_names = {}
    class_names_by_id = {}


def _detector_domain_validation(detector) -> dict:
    """Describe whether the active checkpoint has documented drone-domain validation."""
    detector_name = str(getattr(detector, "name", "YOLO/ONNX"))
    dataset_name = str(getattr(detector, "dataset_name", "") or "")
    note = str(getattr(detector, "model_note", "") or "")
    combined = f"{detector_name} {dataset_name} {note}".casefold()
    generic_coco = "coco" in combined and any(
        token in combined for token in ("yolox", "nanodet", "generic", "not drone", "neither checkpoint")
    )
    return {
        "dataset": dataset_name or None,
        "drone_specialized": False if generic_coco else None,
        "status": "generic_coco_not_drone_validated" if generic_coco else "drone_domain_validation_unverified",
        "note": (
            "Detektor baseline memakai model COCO umum, bukan model yang divalidasi khusus untuk sudut pandang drone. Filter kelas hanya membuang kategori di luar pengguna jalan; filter tidak dapat mengubah prediksi pesawat/kapal/kereta yang sebenarnya merupakan mobil menjadi label mobil. Akurasi aerial tetap perlu checkpoint drone-domain dan evaluasi berlabel."
            if generic_coco else
            "Kesesuaian model terhadap citra drone belum diverifikasi otomatis. Periksa dataset pelatihan, checkpoint, dan hasil uji pada video drone berlabel sebelum memakai metrik sebagai ground truth."
        ),
    }


def _filter_analysis_detection(detection: dict, detector):
    """Return (normalized road-user row, rejection_reason, canonical_label).

    Road users flow into road traffic metrics. Non-road transport is retained by
    the calling workflow as a separate context group for overlays and tracking.
    """
    if not isinstance(detection, dict):
        return None, "invalid_detection", ""
    from .shared_ai.canonical_vehicle_taxonomy import normalize_class_label, class_group, is_non_road_transport
    raw_label = _resolve_detection_label(detection, detector)
    if not raw_label:
        return None, "unknown_class", ""
    canonical = normalize_class_label(raw_label)
    if detection.get("classification_candidate") or detection.get("class_conflict"):
        return None, "classification_uncertain", canonical
    if canonical not in ROAD_USER_LABELS:
        if is_non_road_transport(canonical):
            try:
                confidence = float(detection.get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if math.isfinite(confidence) and confidence >= CONTEXT_TRANSPORT_CONFIDENCE_THRESHOLDS.get(canonical, 0.55):
                return None, "context_transport", canonical
            return None, "low_confidence_context_transport", canonical
        return None, "excluded_non_road_class", canonical
    try:
        confidence = float(detection.get("confidence") or 0.0)
    except (TypeError, ValueError):
        return None, "invalid_confidence", canonical
    if not math.isfinite(confidence) or confidence < ROAD_USER_CONFIDENCE_THRESHOLDS[canonical]:
        return None, "below_class_threshold", canonical
    raw_box = detection.get("box") or []
    if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
        return None, "invalid_box", canonical
    try:
        coords = [float(value) for value in raw_box]
    except (TypeError, ValueError):
        return None, "invalid_box", canonical
    if not all(math.isfinite(value) for value in coords):
        return None, "invalid_box", canonical
    # Shared pipeline outputs normalized xyxy coordinates. Reject likely pixel
    # coordinates instead of silently clamping them into false full-frame boxes.
    if any(value < -0.05 or value > 1.05 for value in coords):
        return None, "out_of_range_box", canonical
    x1, y1, x2, y2 = [max(0.0, min(1.0, value)) for value in coords]
    if x2 <= x1 or y2 <= y1:
        return None, "degenerate_box", canonical
    try:
        class_id = int(detection.get("class_id", -1))
    except (TypeError, ValueError):
        class_id = -1
    row = {
        "class_id": class_id,
        "label": canonical,
        "raw_label": str(raw_label),
        "canonical_class": canonical,
        "class_group": class_group(canonical),
        "confidence": round(confidence, 4),
        "box": [round(value, 6) for value in (x1, y1, x2, y2)],
    }
    if detection.get("track_id") is not None:
        try:
            row["track_id"] = int(detection["track_id"])
        except (TypeError, ValueError):
            pass
    return row, None, canonical


def _normalize_context_transport_detection(detection: dict, canonical_label: str) -> dict | None:
    """Normalize a non-road transport candidate for overlay and its own track set.

    These records remain visible and trackable, but are never added to road-user
    vehicle counts, road occupancy or congestion calculations.
    """
    if canonical_label not in NON_ROAD_TRANSPORT_LABELS or not isinstance(detection, dict):
        return None
    try:
        confidence = float(detection.get("confidence") or 0.0)
        coords = [float(value) for value in (detection.get("box") or [])[:4]]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(confidence) or confidence < CONTEXT_TRANSPORT_CONFIDENCE_THRESHOLDS.get(canonical_label, 0.55):
        return None
    if len(coords) != 4 or not all(math.isfinite(value) for value in coords) or any(value < -0.05 or value > 1.05 for value in coords):
        return None
    x1,y1,x2,y2 = [max(0.0,min(1.0,value)) for value in coords]
    if x2 <= x1 or y2 <= y1: return None
    try: class_id = int(detection.get("class_id",-1))
    except (TypeError,ValueError): class_id = -1
    row = {"class_id":class_id,"label":canonical_label,"raw_label":str(detection.get("label") or canonical_label),
           "canonical_class":canonical_label,"class_group":"non_road_transport","traffic_countable":False,
           "confidence":round(confidence,4),"confidence_state":"uncertain" if confidence < 0.40 else "supported",
           "box":[round(x1,6),round(y1,6),round(x2,6),round(y2,6)]}
    if detection.get("track_id") is not None:
        try: row["track_id"] = int(detection["track_id"])
        except (TypeError,ValueError): pass
    return row


def _load_detector():
    """Load the validated YOLOX-S/approved ensemble or an explicit no-detection fallback.

    The fallback lets AI Analysis complete temporal/image-quality inspection while
    clearly withholding object counts and semantic vehicle claims.
    """
    from . import ai_service
    detector = ai_service.load_ensemble_detector(use_cuda=False)
    if not getattr(detector, "available", False):
        try:
            ai_service.start_detector_bootstrap()
        except Exception as exc:
            log.warning("Bootstrap YOLOX-S belum tersedia; lanjut dengan OpenCV fallback: %s", str(exc)[:180])
        detector = ai_service.load_ensemble_detector(use_cuda=False)
    if not getattr(detector, "available", False) or not hasattr(detector, "detect_regions"):
        detector = ai_service.OpenCVVisualFallbackDetector()
    return detector

def _analyze(item):
    import cv2
    import numpy as np
    path = str(item["path"]); sig = _signature(path)
    if not sig: raise FileNotFoundError("File video tidak ditemukan atau tidak dapat diakses.")
    detector = _load_detector()
    cap = cv2.VideoCapture(path)
    if not cap.isOpened(): cap.release(); raise RuntimeError("Codec/container video tidak dapat dibuka oleh OpenCV.")
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0); total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration = total_frames / fps if fps > 0 and total_frames > 0 else 0.0
        if duration <= 0: raise RuntimeError("Durasi video tidak dapat dibaca; periksa file/codec.")
        # Analysis has a denser temporal-association need than Trimmer's broad
        # baseline. It still resolves through the same hard policy contract.
        from .shared_ai.policy import resolve_sampling_policy
        analysis_policy = resolve_sampling_policy(
            duration, requested_feature_fps=0.7,
            requested_detector_fps=0.7, hardware_mode="cpu",
        )
        analysis_interval = max(1.0 / 0.7, 1.0 / max(0.05, float(analysis_policy["detector_fps"])))
        positions = duration_aware_sample_positions(
            total_frames, fps, interval_seconds=analysis_interval, max_samples=3000
        )
        # Align the deep scan to valid existing Trimmer sampling timestamps where possible.
        # The cache still checks pixels, model, dimensions and file signature, not just time.
        from .transport.priority_tracking import trimmer_sample_positions, align_sample_positions
        trimmer_positions=trimmer_sample_positions(item, sig, fps, total_frames)
        positions=align_sample_positions(positions,trimmer_positions,fps,total_frames)
        from .transport.tracking import IoUObjectTracker, namespace_track_id, deduplicate_frame_tracks
        from .transport.motion import stationary_identity_if_supported
        from .transport.visual_queue import VisualQueue
        from .traffic_intelligence import _estimate_camera_transform, _transform_box_xyxy
        object_tracker = IoUObjectTracker(iou_threshold=0.22, max_age=2)
        tracker_engine = "Camera-compensated sparse IoU tracker"
        visual_queue = VisualQueue()
        prev_gray = None; prev_t = None; epoch = 0; transforms_ok = 0; transforms_failed = 0
        frame_to_reference = np.eye(3, dtype=np.float64)
        queue_candidates = []
        class_counts = {}; unique_track_classes = {}; unique_track_ids = set(); track_observation_counts = {}; spatial_counts = {"kiri": 0, "tengah": 0, "kanan": 0}; cooccurrence = {}; timeline = []; snapshots = []; total_detections = 0; confidence_sum = 0.0; valid_frames = 0; vehicle_counts_per_frame = []; queue_spans = []; brightness_values = []; contrast_values = []; saturation_values = []; lighting_labels = []; lighting_usable_samples = 0
        # Primary scope is road users only. Do not trust model-provided vehicle IDs:
        # custom/COCO registries can accidentally classify boat/ship as vehicles.
        vehicle_labels = ROAD_MOTOR_LABELS
        road_user_labels = ROAD_USER_LABELS
        raw_detector_observations = 0; identity_duplicate_observations = 0; identity_conflicts = 0
        deduplicated_counts = {}  # compatibility name for deduplicated class observations
        deduplicated_class_counts = deduplicated_counts
        excluded_class_counts = {}
        context_transport_counts = {}
        PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        for seq, frame_idx in enumerate(positions):
            from .shared_ai.frame_broker import read_frame_shared
            frame = read_frame_shared(
                cap, path, int(round((frame_idx / fps) * 1000.0)),
                frame_index=frame_idx,
            )
            if frame is None or not frame.size: continue
            h, w = frame.shape[:2]
            try:
                from .visual_condition import assess_frame
                lighting_probe = assess_frame(frame)
                if lighting_probe.get("condition"):
                    lighting_labels.append(str(lighting_probe["condition"]))
                lighting_usable_samples += int(bool(lighting_probe.get("usable_for_detection")))
            except Exception:
                pass
            try:
                hsv_probe = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
                brightness_values.append(float(np.mean(hsv_probe[:, :, 2])))
                saturation_values.append(float(np.mean(hsv_probe[:, :, 1])))
                gray_probe = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                contrast_values.append(float(np.std(gray_probe)))
            except Exception:
                pass
            # Preserve the original frame resolution: the shared detector performs
            # tiled/sliced inference internally so distant aerial vehicles are not
            # erased by a premature full-frame downscale.
            t = (frame_idx / fps) if fps > 0 else 0.0
            from .shared_ai.pipeline import build_frame_evidence
            shared_frame_evidence = build_frame_evidence(
                frame, video_path=path, timestamp_ms=int(round(t * 1000.0)),
                detector=detector, consumer="ai_analysis",
            )
            regions = shared_frame_evidence["detection"]["detections"]
            valid_frames += 1
            frame_items = []; context_frame_items = []; vehicle_count = 0
            for det in regions[:500]:
                raw_detector_observations += 1
                row, rejection, canonical_label = _filter_analysis_detection(det, detector)
                if row is None:
                    if canonical_label:
                        if rejection == "context_transport":
                            context_transport_counts[canonical_label] = context_transport_counts.get(canonical_label, 0) + 1
                            context_row = _normalize_context_transport_detection(det, canonical_label)
                            if context_row is not None:
                                context_frame_items.append(context_row)
                        elif rejection != "low_confidence_context_transport":
                            excluded_class_counts[canonical_label] = excluded_class_counts.get(canonical_label, 0) + 1
                    continue
                frame_items.append(row)
                class_counts[canonical_label] = class_counts.get(canonical_label, 0) + 1
                if canonical_label in vehicle_labels:
                    vehicle_count += 1
                normalized = row["box"]
                conf = float(row["confidence"])
                center_x = (normalized[0] + normalized[2]) / 2
                region_name = "kiri" if center_x < 0.34 else "kanan" if center_x > 0.66 else "tengah"
                spatial_counts[region_name] += 1
                total_detections += 1
                confidence_sum += conf
            tracking_items = frame_items + context_frame_items
            # One tracker for the entire sampled session. Reset IDs on untrusted
            # camera transforms or large gaps; never mix detector/ByteTrack/IoU IDs.
            gray = cv2.cvtColor(cv2.resize(frame, (max(160,w//3),max(90,h//3))),cv2.COLOR_BGR2GRAY)
            if prev_gray is not None:
                matrix, detail = _estimate_camera_transform(cv2,prev_gray,gray,w,h)
                if matrix is None:
                    static = stationary_identity_if_supported(cv2,prev_gray,gray)
                    if static is not None: matrix, detail = static
                if matrix is not None and t-prev_t <= 4:
                    try: frame_to_reference = frame_to_reference @ np.linalg.inv(matrix); transforms_ok += 1
                    except np.linalg.LinAlgError: matrix = None
                else: matrix = None
                if matrix is None:
                    epoch += 1; transforms_failed += 1
                    object_tracker = IoUObjectTracker(iou_threshold=0.22,max_age=2)
                    frame_to_reference = np.eye(3,dtype=np.float64)
            prev_gray=gray; prev_t=t
            for row in tracking_items:
                row.pop('track_id',None)
                x1,y1,x2,y2=row['box']
                row['tracking_box_xyxy']=_transform_box_xyxy([x1*w,y1*h,x2*w,y2*h],frame_to_reference)
            object_tracker.update(tracking_items,seq)
            for row in tracking_items:
                if row.get('track_id') is not None: row['track_id']=namespace_track_id(row['track_id'],epoch)
            tracking_items, duplicate_count, conflict_count = deduplicate_frame_tracks(tracking_items)
            identity_duplicate_observations += duplicate_count
            identity_conflicts += conflict_count
            frame_items=[r for r in tracking_items if r.get('class_group')!='non_road_transport']
            context_frame_items=[r for r in tracking_items if r.get('class_group')=='non_road_transport']
            # Per-frame traffic counters use the deduplicated track observations,
            # while class_counts/total_detections retain raw detector evidence.
            vehicle_count=sum(1 for r in frame_items if r['label'] in vehicle_labels)
            for r in tracking_items:
                label=str(r.get('label') or 'unknown')
                deduplicated_class_counts[label]=deduplicated_class_counts.get(label,0)+1
            queue = visual_queue.update([r for r in frame_items if r['label'] in vehicle_labels],t,epoch)
            if queue['queue_extent_px'] is not None: queue_candidates.append(queue['queue_extent_px'])
            for tracked_row in tracking_items:
                tid = tracked_row.get("track_id")
                if tid is not None:
                    unique_track_ids.add(int(tid))
                    unique_track_classes[int(tid)] = tracked_row["label"]
                    track_observation_counts[int(tid)] = track_observation_counts.get(int(tid), 0) + 1
                    tracked_row["object_id"] = f"{item['key'][:8]}-{int(tid):06d}"
            all_frame_items = frame_items + context_frame_items
            frame_classes = sorted({d["label"] for d in all_frame_items})
            for i, left in enumerate(frame_classes):
                for right in frame_classes[i + 1:]:
                    pair = f"{left} + {right}"; cooccurrence[pair] = cooccurrence.get(pair, 0) + 1
            timeline.append({"time": round(t, 2), "detections": len(all_frame_items),
                            "road_user_detections": len(frame_items), "context_transport_detections": len(context_frame_items),
                            "vehicle_detections": vehicle_count, "classes": frame_classes,
                            "objects": [{"object_id": d.get("object_id"), "track_id": d.get("track_id"),
                                         "class_id": d.get("class_id"), "label": d.get("label"),
                                         "class_group": d.get("class_group"), "traffic_countable": d.get("traffic_countable", True),
                                         "confidence": d.get("confidence"), "box": d.get("box")}
                                        for d in all_frame_items[:80]],
                            "queue_visual_evidence": queue, "camera_epoch": epoch, "objects_truncated": len(all_frame_items) > 80}); vehicle_counts_per_frame.append(vehicle_count)
            if vehicle_count >= 3:
                centers = [((d["box"][0] + d["box"][2]) / 2, (d["box"][1] + d["box"][3]) / 2) for d in frame_items
                           if d["label"] in vehicle_labels]
                if len(centers) >= 3:
                    xspan = max(x for x, _ in centers) - min(x for x, _ in centers)
                    yspan = max(y for _, y in centers) - min(y for _, y in centers)
                    queue_spans.append({"time": round(t, 2), "vehicle_count": len(centers), "normalized_scene_extent": round(float(max(xspan, yspan)), 4)})
            if len(snapshots) < 12:
                annotated = frame.copy()
                for det in all_frame_items:
                    x1,y1,x2,y2 = det["box"]; p1=(int(x1*w),int(y1*h)); p2=(int(x2*w),int(y2*h))
                    is_context = det.get("class_group") == "non_road_transport"
                    color = (190, 135, 245) if is_context else (30,210,150)
                    cv2.rectangle(annotated,p1,p2,color,2)
                    caption=f"{det['label']} {det['confidence']:.2f}"
                    if is_context: caption += " · CONTEXT"
                    if det.get("object_id"):
                        caption += f" ID:{det['object_id'][-6:]}"
                    cv2.putText(annotated,caption,(p1[0],max(18,p1[1]-6)),cv2.FONT_HERSHEY_SIMPLEX,0.48,(30,210,150),1,cv2.LINE_AA)
                preview_name = f"{item['key']}_{len(snapshots)+1:02d}.jpg"
                ok_enc, encoded = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 84])
                if ok_enc: (PREVIEW_DIR / preview_name).write_bytes(encoded.tobytes()); snapshots.append({"time":round(t,2),"detections":len(all_frame_items),"road_user_detections":len(frame_items),"context_transport_detections":len(context_frame_items),"filename":preview_name,"url":f"/api/analysis/previews/{preview_name}"})
        if not valid_frames: raise RuntimeError("Tidak ada frame video yang berhasil dibaca.")
        ranked = sorted(class_counts.items(), key=lambda x:x[1], reverse=True)
        patterns = []
        if ranked: patterns.append({"type":"dominant_objects","label":f"Pengguna jalan dominan: {ranked[0][0]}","detail":f"{ranked[0][1]} observasi pada frame sampel; kelas non-road dikeluarkan dari metrik lalu lintas jalan"})
        if context_transport_counts:
            top_context = max(context_transport_counts.items(), key=lambda pair: pair[1])
            patterns.append({"type":"context_transport", "label":f"Transportasi non-road: {top_context[0]}",
                             "detail":f"{top_context[1]} observasi konteks; tetap ditampilkan dan ditrack terpisah dari lalu lintas jalan"})
        occupied = sum(1 for row in timeline if row["detections"] > 0)
        patterns.append({"type":"temporal_presence","label":"Konsistensi kemunculan objek","detail":f"Objek terdeteksi pada {occupied} dari {len(timeline)} frame sampel"})
        if sum(spatial_counts.values()):
            side, side_count = max(spatial_counts.items(), key=lambda pair: pair[1])
            patterns.append({"type":"spatial_distribution","label":f"Konsentrasi objek: area {side}","detail":f"{side_count} deteksi berada pada sepertiga {side} frame"})
        if cooccurrence:
            pair, pair_count = max(cooccurrence.items(), key=lambda row: row[1])
            patterns.append({"type":"cooccurrence","label":"Kemunculan bersama","detail":f"{pair} terdeteksi bersama pada {pair_count} frame sampel"})
        vehicle_frames = sum(1 for count in vehicle_counts_per_frame if count > 0)
        vehicle_presence = vehicle_frames / max(1, len(vehicle_counts_per_frame))
        mean_vehicles = sum(vehicle_counts_per_frame) / max(1, len(vehicle_counts_per_frame))
        detected_vehicle_labels = sorted(label for label in class_counts if label in vehicle_labels)
        has_vehicle_detections = bool(vehicle_frames or detected_vehicle_labels)
        if not has_vehicle_detections:
            if not getattr(detector, "available", False):
                traffic_assessment = {"level":"detector_unavailable", "label":"Detektor kendaraan belum tersedia", "detail":"Analisis OpenCV tetap memeriksa timeline dan kualitas visual, tetapi model deteksi objek belum aktif. Tidak ada kesimpulan bahwa jalan kosong dan tidak ada hitungan kendaraan yang diterbitkan."}
            else:
                traffic_assessment = {"level":"insufficient_evidence", "label":"Aktivitas kendaraan belum teridentifikasi", "detail":"Tidak ada kelas kendaraan yang terdeteksi pada frame sampel. Hasil nol tidak membuktikan jalan kosong; periksa resolusi, sudut, ukuran objek, dan model yang dipakai."}
        else:
            if vehicle_presence >= 0.75 and mean_vehicles >= 8: level, label = "very_high", "Kepadatan visual kendaraan sangat tinggi"
            elif vehicle_presence >= 0.50 and mean_vehicles >= 4: level, label = "high", "Kepadatan visual kendaraan tinggi"
            elif vehicle_presence >= 0.20: level, label = "moderate", "Aktivitas kendaraan sedang"
            else: level, label = "low", "Aktivitas kendaraan visual rendah"
            traffic_assessment = {"level":level, "label":label, "detail":f"Kendaraan terdeteksi pada {vehicle_frames}/{len(vehicle_counts_per_frame)} frame sampel; rata-rata {mean_vehicles:.1f} kendaraan/frame. Ini indikator visual, bukan arus atau kecepatan terukur."}
            patterns.append({"type":"vehicle_activity", "label":label, "detail":traffic_assessment["detail"]})
        congestion_index = round(min(100.0, 55.0 * vehicle_presence + 6.0 * mean_vehicles), 1) if has_vehicle_detections else None
        queue_assessment = {"status":"detector_unavailable" if not getattr(detector, "available", False) else "stationary_group_candidate" if queue_candidates else "visual_proxy_only" if queue_spans else "insufficient_evidence",
                            "frames_with_multiple_vehicles": len(queue_spans),
                            "maximum_normalized_scene_extent": max((x["normalized_scene_extent"] for x in queue_spans), default=None),
                            "observations": queue_spans[:120], "max_queue_extent_px":max(queue_candidates,default=None), "queue_candidate_frames":len(queue_candidates), "queue_length_m":None,
                            "note":("Kandidat antrean berasal dari kendaraan relatif diam setelah kompensasi kamera; parkir belum dapat dikecualikan. Meter memerlukan kalibrasi." if queue_candidates else "Detektor kendaraan belum aktif; tidak ada estimasi antrean berbasis objek. OpenCV hanya memeriksa timeline/gerak/kualitas visual." if not getattr(detector, "available", False) else "Sebaran kendaraan pada gambar adalah indikator visual antrean; panjang meter memerlukan kalibrasi kamera, perspektif, dan titik ukur lapangan.")}
        # Reuse the tracker observations collected during the primary detector pass.
        # The former second call to traffic_intelligence.analyze_video decoded the
        # complete source and ran detector inference again, nearly doubling work.
        stable_vehicle_tracks = {
            track_id: label for track_id, label in unique_track_classes.items()
            if track_observation_counts.get(track_id, 0) >= 2 and label in vehicle_labels
        }
        stable_context_tracks = {
            track_id: label for track_id, label in unique_track_classes.items()
            if track_observation_counts.get(track_id, 0) >= 2 and label in NON_ROAD_TRANSPORT_LABELS
        }
        vehicle_counts_by_class = {}
        for label in stable_vehicle_tracks.values():
            vehicle_counts_by_class[label] = vehicle_counts_by_class.get(label, 0) + 1
        tracking_analysis = {
            "status": "completed" if getattr(detector, "available", False) else "unavailable",
            "tracker": tracker_engine,
            "vehicle_count_unique": len(stable_vehicle_tracks) if getattr(detector, "available", False) and epoch == 0 and valid_frames >= 2 else None,
            "vehicle_count_stable_tracks": len(stable_vehicle_tracks),
            "vehicle_count_candidate_tracks": len({tid for tid, label in unique_track_classes.items() if label in vehicle_labels}),
            "vehicle_counts_by_class": vehicle_counts_by_class,
            "context_transport_count_unique": len(stable_context_tracks) if getattr(detector, "available", False) and epoch == 0 and valid_frames >= 2 else None,
            "context_transport_counts_by_class": {label: sum(1 for value in stable_context_tracks.values() if value == label)
                                                   for label in sorted(set(stable_context_tracks.values()))},
            "sample_fps": round(valid_frames / max(duration, 1e-6), 4),
            "frames_analyzed": valid_frames,
            "raw_detector_observations": raw_detector_observations,
            "raw_accepted_detections": total_detections,
            "duplicate_observations_removed": identity_duplicate_observations,
            "identity_conflicts_detected": identity_conflicts,
            "unique_id_policy": "one-observation-per-track-per-sampled-frame; class-gated motion/IoU association; IDs are session-local and namespaced by camera-motion epoch",
            "counting_reliability_note": (
                "Track berasal dari deteksi dan asosiasi pada sampel utama AI Analysis. ID dapat terpecah atau berganti akibat oklusi, gerak kamera, scene cut, atau jarak sampling; bukan ground truth dan bukan pengukuran arus."
                if getattr(detector, "available", False) else
                "Detektor objek tidak tersedia; tidak ada jumlah kendaraan unik yang diterbitkan."
            ),
            "flow_measurement": {"available": False, "reason": "Pengukuran arus memerlukan counting line dan kalibrasi Transport Intelligence."},
            "camera_motion_compensation": {"available": transforms_ok > 0, "status": "active" if transforms_ok else "unavailable", "successful_transforms": transforms_ok, "failed_transforms": transforms_failed, "identity_epochs": epoch+1}, "unique_count_status": "unavailable" if not getattr(detector, "available", False) or valid_frames < 2 else "estimated_sampled_tracks" if epoch == 0 else "withheld_discontinuous_identity",
            "calibration": {"valid_for_meter_measurement": False, "reason": "Tidak ada kalibrasi fisik yang diterapkan pada antrean AI Visual Monitoring."},
        }
        tracking_error = None
        tracking_sample_fps = valid_frames / max(duration, 1e-6)
        mean_brightness = float(np.mean(brightness_values)) if brightness_values else None
        mean_contrast = float(np.mean(contrast_values)) if contrast_values else None
        mean_saturation = float(np.mean(saturation_values)) if saturation_values else None
        visibility = "low_light" if mean_brightness is not None and mean_brightness < 55 else "high_glare_or_bright" if mean_brightness is not None and mean_brightness > 220 else "normal_brightness" if mean_brightness is not None else "unknown"
        lighting_distribution = {}
        for label in lighting_labels:
            lighting_distribution[label] = lighting_distribution.get(label, 0) + 1
        dominant_lighting = max(lighting_distribution, key=lighting_distribution.get) if lighting_distribution else "unknown"
        lighting_assessment = {"status": "measured_from_sampled_frames", "dominant_condition": dominant_lighting,
            "condition_distribution": lighting_distribution, "sampled_frames": len(lighting_labels),
            "detection_usable_ratio": round(lighting_usable_samples / max(1, len(lighting_labels)), 4),
            "method": "OpenCV luminance percentiles, clipping and contrast heuristics",
            "note": "Lighting class is a coarse visual estimate; it does not classify rain/fog or recover detail absent from the sensor."}
        weather_assessment = {"status":"visual_cues_only", "visibility":visibility,
                              "mean_brightness":round(mean_brightness,1) if mean_brightness is not None else None,
                              "mean_contrast":round(mean_contrast,1) if mean_contrast is not None else None,
                              "mean_saturation":round(mean_saturation,1) if mean_saturation is not None else None,
                              "note":"Indikator kecerahan/kontras/warna tidak dapat memastikan hujan, kabut, atau jenis cuaca. Perlu classifier cuaca terlatih atau data cuaca eksternal."}
        stable_track_ids = {tid for tid, count in track_observation_counts.items() if count >= 2}
        stable_track_classes = {tid: unique_track_classes[tid] for tid in stable_track_ids if tid in unique_track_classes}
        from .shared_ai.evidence import provenance_for_file
        detector_domain_validation = _detector_domain_validation(detector)
        detector_dataset = detector_domain_validation.get("dataset")
        detector_name = str(getattr(detector, "name", "YOLO/ONNX"))
        report = {"key":item["key"],
                  "detector_dataset": detector_dataset,
                  "detector_domain_validation": detector_domain_validation,
                  "detection_policy_version": AI_ANALYSIS_DETECTION_POLICY_VERSION,
                  "analysis_pipeline_version": AI_ANALYSIS_DETECTION_POLICY_VERSION,
                  "detection_filter": {
                      "policy_version": AI_ANALYSIS_DETECTION_POLICY_VERSION,
                      "scope": "person_bicycle_car_motorcycle_bus_truck_van_tricycle",
                      "raw_detector_observations": raw_detector_observations,
                      "accepted_road_user_observations": total_detections,
                      "excluded_non_road_observations": max(0, raw_detector_observations - total_detections - sum(context_transport_counts.values())),
                      "excluded_class_counts": dict(sorted(excluded_class_counts.items(), key=lambda pair: pair[1], reverse=True)[:20]),
                      "context_non_road_transport_counts": dict(sorted(context_transport_counts.items(), key=lambda pair: pair[1], reverse=True)),
                      "context_non_road_transport_tracking": "enabled_separate_from_road_metrics",
                      "confidence_thresholds": ROAD_USER_CONFIDENCE_THRESHOLDS,
                      "context_transport_confidence_thresholds": CONTEXT_TRANSPORT_CONFIDENCE_THRESHOLDS,
                      "note": "Train/airplane/boat/ship tetap terdeteksi, ditampilkan pada overlay/timeline dan ditrack pada kelompok konteks. Kelas non-road tidak masuk hitungan kendaraan, occupancy, queue, atau congestion jalan."
                  },
                  "road_user_observations_only": True,
                  "context_transport_observations": {"counts": dict(sorted(context_transport_counts.items(), key=lambda pair: pair[1], reverse=True)),
                                                     "supported": sorted(NON_ROAD_TRANSPORT_LABELS),
                                                     "included_in_overlay_and_tracking": True,
                                                     "excluded_from_road_traffic_metrics": True},
                  "evidence_contract":VISUAL_EVIDENCE_CONTRACT,
                  "evidence_provenance": provenance_for_file(
                      path, detector, video_id=item.get("video_id"),
                      sampling_profile=f"ai_analysis_interval_{analysis_interval:.3f}s",
                      inference_profile={"scheduled_frames": len(positions),
                                         "shared_sampling_policy": analysis_policy},
                      producer="ai_analysis",
                  ),
                  "process_id":"full_video_analysis",
                  "process_label":"Analisis visual sampling sepanjang timeline",
                  "process_role":"duration_wide_sampled_video_analysis",
                  "scan_coverage": {
                      "scope": "entire_video_duration_with_temporal_sampling",
                      "sampling_interval_seconds": round(analysis_interval, 3),
                      "shared_sampling_policy": analysis_policy,
                      "sampled_frames": valid_frames,
                      "scheduled_frames": len(positions),
                      "effective_sample_fps": round(valid_frames / max(duration, 1e-6), 4),
                      "full_frame_rate_inference": False,
                      "object_identity_is_estimate": True,
                  },
                  "filename":item["filename"],"sources":item.get("sources",[]),"duration_seconds":round(duration,2),
                  "sampled_frames":valid_frames,"total_detections":total_detections,
                  "deduplicated_class_observations":dict(sorted(deduplicated_class_counts.items(), key=lambda pair: pair[1], reverse=True)),
                  "unique_objects":len(stable_track_ids) if getattr(detector, "available", False) and epoch == 0 and valid_frames >= 2 else None,
                  "candidate_object_tracks":len(unique_track_ids) if getattr(detector, "available", False) else None,
                  "stable_object_tracks":len(stable_track_ids) if getattr(detector, "available", False) else None,
                  "unique_objects_by_class":({label:sum(1 for value in stable_track_classes.values() if value==label) for label in sorted(set(stable_track_classes.values()))} if getattr(detector, "available", False) else {}),
                  "object_identity_policy":f"{tracker_engine}_session_local_track_ids_with_camera_epochs; IDs may split or switch after occlusion, camera motion, sparse sampling, or scene cuts",
                  "unique_objects_scope":"stable tracks observed in the sampled AI Analysis pass; not a guaranteed ground-truth count",
                  "canonical_vehicle_count_source":"tracking_analysis.vehicle_count_unique when tracking_analysis.status=completed",
                  "mean_confidence":round(confidence_sum/max(1,total_detections),4) if total_detections else None,
                  "detector":detector_name,"device":getattr(detector,"runtime",getattr(detector,"device","cpu")),
                  "detector_available":bool(getattr(detector,"available",False)),
                  "detector_inference_performed":bool(getattr(detector,"available",False)),
                  "analysis_mode":getattr(detector,"fallback_mode","neural_object_detection"),
                  "analysis_mode_note":getattr(detector,"model_note","Validated local object detector active."),
                  "classes":[{"label":k,"count":v} for k,v in ranked],
                  "patterns":patterns,"traffic_visual_assessment":traffic_assessment,"traffic_congestion_index_visual":congestion_index,
                  "queue_visual_assessment":queue_assessment,"weather_visual_assessment":weather_assessment,
                  "lighting_assessment":lighting_assessment,
                  "vehicle_presence_ratio":round(vehicle_presence,4),"mean_vehicles_per_sample":round(mean_vehicles,2),
                  "sample_interval_seconds":round(duration / max(1, valid_frames - 1),2) if valid_frames > 1 else duration,
                  "sampling_strategy":"duration_aware_evenly_spaced_full_timeline","spatial_distribution":spatial_counts,"cooccurrence":cooccurrence,"timeline":timeline,"snapshots":snapshots,
                  "tracking_analysis": tracking_analysis,
                  "ai_recommendations": {
                      "tracking_sample_fps": round(float(tracking_analysis.get("sample_fps") or tracking_sample_fps), 2),
                      "tracking_sampling_basis": "Asosiasi temporal menggunakan frame dan deteksi dari pass utama AI Analysis; tidak ada pass detector kedua.",
                      "analysis_sample_interval_seconds": round(duration / max(1, valid_frames - 1), 2) if valid_frames > 1 else duration,
                      "tracking_policy": "stable_track_id_not_frame_detection_sum",
                      "output_duration": "Direkomendasikan terpisah oleh modul Trimmer berdasarkan kandidat footage layak dan kualitas segmen."
                  },
                  "updated_at":_now(),"size_bytes":sig[0],"mtime_ns":sig[1],
                  "quality_note":("MODE FALLBACK: " + str(getattr(detector,"model_note","Detektor neural tidak aktif.")) + " " if not getattr(detector,"available",False) else "") + "Total deteksi adalah observasi bounding box pada frame sampel, bukan jumlah kendaraan unik. Hitungan kendaraan unik hanya diterbitkan saat ID MOT berkesinambungan pada sampel; bila kompensasi kamera gagal dan tracker di-reset, sistem menahan total global agar kendaraan yang sama tidak terhitung ulang lintas epoch. Occlusion/ID-switch tetap dapat terjadi, sehingga hitungan stabil bukan ground truth. Crossing arus dan pengukuran meter/km-jam membutuhkan kalibrasi kamera/counting line yang sesuai."}
        if isinstance(tracking_analysis, dict):
            report["trained_quality_model"] = tracking_analysis.get("trained_quality_model") or {
                "state": "not_available", "available": False,
                "message": "Jalur kualitas temporal tidak mengembalikan skor pada sesi ini."}
        else:
            report["trained_quality_model"] = {"state": "not_available", "available": False,
                "message": tracking_error or "Analisis tracking tidak tersedia untuk quality-model pass."}
        # Transport Intelligence already runs the shared temporal-quality adapter
        # during its pass. Reuse that exact result instead of decoding/scoring the
        # same source a second time. Fall back only when the transport pass did not
        # return a quality result at all.
        shared_quality = (tracking_analysis.get("trained_quality_model")
                          if isinstance(tracking_analysis, dict) else None)
        if isinstance(shared_quality, dict):
            report["trained_quality_model"] = shared_quality
        else:
            try:
                from .trained_quality_pipeline import score_video_windows
                report["trained_quality_model"] = score_video_windows(path, duration, max_windows=8, window_seconds=8.0)
            except Exception as quality_exc:
                report["trained_quality_model"] = {"state": "runtime_unavailable", "available": False,
                    "reason": f"{type(quality_exc).__name__}: {str(quality_exc)[:200]}"}
        report["model_pipeline"] = {
            "detector_registry": "shared_detector_registry",
            "detector": getattr(detector, "name", "unknown"),
            "temporal_quality": report["trained_quality_model"].get("state"),
            "source_media_modified": False,
        }
        return report
    finally: cap.release()

def _mark_failure(key, exc, attempt):
    delays = [60,180,420,900,1800,3600]
    max_attempts = _max_attempts()
    alert_payload = None
    with _LOCK:
        state=_state(); item=state["items"].get(key)
        if not isinstance(item,dict): return
        error_text = f"{type(exc).__name__}: {exc}"[:1000]
        item["last_error"] = error_text; item["updated_at"]=_now()
        permanent = isinstance(exc, FileNotFoundError) or any(token in str(exc).casefold() for token in ("codec/container", "durasi video tidak dapat dibaca", "file video tidak ditemukan"))
        if not permanent and (max_attempts == 0 or attempt <= max_attempts):
            delay=delays[min(max(0,attempt-1),len(delays)-1)]; item["status"]="retry_wait"; item["next_retry_at"]=time.time()+delay
        else: item["status"]="failed"; item["next_retry_at"]=None
        alert_payload = {"title": "Analisis AI gagal — retry otomatis" if item["status"] == "retry_wait" else "Analisis AI gagal permanen",
                         "message": f"{item.get('filename') or item.get('path') or key}: {error_text}. " + (f"Percobaan ke-{attempt}; dicoba kembali dalam {delay} detik." if item["status"] == "retry_wait" else "Periksa file/codec dan antrean analisis."),
                         "status": item["status"], "attempt": attempt, "retry_at": item.get("next_retry_at")}
        _save_state(state)
    try:
        from .alert_service import push_alert
        push_alert("ai_analysis_failed", alert_payload["title"], alert_payload["message"],
                   dedupe_key=f"ai-analysis:{key}", severity="warning" if alert_payload["status"] == "retry_wait" else "error",
                   metadata={"queue_key": key, "attempt": attempt, "status": alert_payload["status"], "retry_at": alert_payload["retry_at"]})
    except Exception as alert_exc:
        log.warning("Peringatan kegagalan analisis tidak tersimpan: %s", alert_exc)
    try:
        from .reporting_service import enqueue_event
        enqueue_event('ai_analysis_failed',alert_payload['title'],alert_payload['message'],f"ai-analysis:{key}")
    except Exception as telegram_exc:
        log.debug("Telegram AI failure event tidak dapat diantrikan: %s",type(telegram_exc).__name__)
def _age_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return max(0.0, (datetime.now().astimezone() - parsed).total_seconds())
    except (TypeError, ValueError):
        return None


def _duplicate_scan_pending(item):
    """Give duplicate screening a short head start, never an unbounded gate."""
    age = _age_seconds(item.get("enqueued_at"))
    if age is None or age >= 60:
        return False
    for source in item.get("sources") or []:
        if source.get("type") != "source_videos":
            continue
        try:
            row = db.get("source_videos", int(source.get("id") or 0))
        except Exception:
            row = None
        if not row:
            continue
        meta = row.get("source_meta") if isinstance(row.get("source_meta"), dict) else {}
        duplicate = meta.get("duplicate_detection") if isinstance(meta.get("duplicate_detection"), dict) else {}
        if not duplicate.get("checked_at"):
            return True
    return False


def _trimmer_analysis_pending(item):
    """Defer duplicate inference while Trimmer is active; accept item or source refs."""
    sources = item.get("sources") or [] if isinstance(item, dict) else (item or [])
    for source in sources:
        if source.get("type") != "source_videos":
            continue
        try:
            row = db.query_one(
                "SELECT bi.status AS item_status, bj.status AS batch_status "
                "FROM source_videos sv LEFT JOIN batch_items bi ON bi.video_id=sv.id "
                "LEFT JOIN batch_jobs bj ON bj.id=bi.batch_id "
                "WHERE sv.id=? ORDER BY bi.id DESC LIMIT 1",
                (int(source.get("id") or 0),),
            ) or {}
        except Exception:
            row = {}
        if str(row.get("item_status") or "").casefold() in {
            "waiting", "analyzing", "analyzed", "processing"
        }:
            return True
        if str(row.get("batch_status") or "").casefold() in {"queued", "running"} and not row.get("item_status"):
            return True
        # Retain the old analysis_jobs safeguard for work not yet represented by a batch item.
        try:
            analysis = db.query_one(
                "SELECT status FROM analysis_jobs WHERE video_id=? ORDER BY id DESC LIMIT 1",
                (int(source.get("id") or 0),),
            )
        except Exception:
            analysis = None
        if analysis and str(analysis.get("status") or "").casefold() in {
            "queued", "running", "processing", "analyzing", "in_progress"
        }:
            return True
    return False


def _defer_job(key: str, status: str, reason: str, delay_seconds: int = 15):
    with _LOCK:
        state = _state()
        item = state["items"].get(str(key))
        if isinstance(item, dict):
            item.update({"status": status, "next_retry_at": time.time() + delay_seconds,
                         "updated_at": _now(), "last_error": None, "skip_reason": reason})
            _save_state(state)


def _confirmed_noncanonical_source(item):
    for source in item.get("sources") or []:
        if source.get("type") != "source_videos":
            continue
        try:
            row = db.get("source_videos", int(source.get("id") or 0))
        except Exception:
            row = None
        meta = (row or {}).get("source_meta") if isinstance((row or {}).get("source_meta"), dict) else {}
        duplicate = meta.get("duplicate_detection") if isinstance(meta.get("duplicate_detection"), dict) else {}
        if duplicate.get("status") == "confirmed_duplicate_group" and duplicate.get("is_canonical") is False:
            return int(duplicate.get("canonical_video_id") or 0)
    return None


def _apply_visual_traffic_naming(item: dict, report: dict) -> dict:
    """Use a visual traffic estimate only when the source has no explicit condition.

    This is a descriptive image-space estimate, not a calibrated real-world traffic
    measurement. Insufficient evidence never overwrites source metadata.
    """
    assessment = report.get("traffic_visual_assessment") if isinstance(report.get("traffic_visual_assessment"), dict) else {}
    level = str(assessment.get("level") or "").casefold()
    condition_by_level = {
        "low": "Kepadatan Visual Rendah",
        "moderate": "Kepadatan Visual Sedang",
        "high": "Kepadatan Visual Tinggi",
        "very_high": "Kepadatan Visual Sangat Tinggi",
    }
    inferred = condition_by_level.get(level)
    if not inferred:
        return {}

    def has_explicit_condition(meta: dict) -> bool:
        report_meta = meta.get("report_metadata") if isinstance(meta.get("report_metadata"), dict) else {}
        candidates = [meta.get("traffic_condition"), meta.get("traffic"),
                      meta.get("recorded_traffic"), meta.get("report_traffic"), report_meta.get("traffic")]
        for value in candidates:
            normalized = str(value or "").strip().casefold()
            if normalized and not any(token in normalized for token in (
                "menunggu analisis", "menungguanalisis", "belum teridentifikasi", "tidak teridentifikasi",
                "unknown", "pending", "none")):
                return True
        return False

    from ..services.monitoring_intelligence import format_canonical_title
    from ..downloader.naming import standard_base_from_metadata, with_extension
    applied = {"condition": inferred, "level": level, "source": "ai_visual_estimate",
               "confidence_type": "descriptive_evidence_index_not_calibrated_probability",
               "note": "Estimasi kepadatan visual berdasarkan kemunculan kendaraan pada frame sampel; bukan pengukuran volume, kecepatan atau panjang antrean lapangan."}
    for source in item.get("sources") or []:
        if not isinstance(source, dict):
            continue
        source_type = str(source.get("type") or "")
        source_id = int(source.get("id") or 0)
        if not source_id:
            continue
        try:
            if source_type == "source_videos":
                row = db.get("source_videos", source_id)
                if not row:
                    continue
                meta = row.get("source_meta") if isinstance(row.get("source_meta"), dict) else {}
                if has_explicit_condition(meta):
                    continue
                location = (meta.get("location") or meta.get("location_name") or meta.get("parsed_location")
                            or meta.get("location_label") or row.get("location_name"))
                event_date = meta.get("event_date") or meta.get("date") or row.get("event_date")
                event_time = meta.get("event_time") or meta.get("time") or row.get("event_time")
                timezone_name = meta.get("event_timezone") or meta.get("timezone")
                canonical = format_canonical_title(location, event_time, event_date, inferred, timezone_name)
                meta.update({"traffic_condition": inferred, "traffic_condition_visual": applied,
                             "traffic_condition_source": "ai_visual_estimate", "canonical_title": canonical,
                             "canonical_title_source": "source_metadata_plus_ai_visual_condition"})
                db.update("source_videos", source_id, {"traffic_condition": inferred, "source_meta_json": meta})
                try:
                    from . import batch_service
                    renamed = batch_service._reapply_standard_video_name(source_id)
                    if renamed and renamed.get("path"):
                        item["path"] = renamed["path"]
                        report["filename"] = Path(renamed["path"]).name
                        report["canonical_title"] = canonical
                        report["traffic_condition_source"] = "ai_visual_estimate"
                except Exception as exc:
                    log.warning("Nama standar pasca-AI untuk video %s belum dapat diperbarui: %s", source_id, exc)
            elif source_type == "media_library":
                row = db.get("media_library", source_id)
                if not row:
                    continue
                raw = row.get("metadata")
                if not isinstance(raw, dict):
                    try:
                        raw = json.loads(row.get("metadata_json") or "{}")
                    except (TypeError, ValueError):
                        raw = {}
                meta = dict(raw or {})
                if has_explicit_condition(meta):
                    continue
                meta.update({"traffic_condition": inferred, "traffic_condition_visual": applied,
                             "traffic_condition_source": "ai_visual_estimate"})
                location = meta.get("location") or meta.get("location_name") or meta.get("location_label")
                event_date = meta.get("event_date") or meta.get("date")
                event_time = meta.get("event_time") or meta.get("time")
                canonical = format_canonical_title(location, event_time, event_date, inferred,
                                                   meta.get("event_timezone") or meta.get("timezone"))
                meta["canonical_title"] = canonical
                path = Path(str(row.get("path") or item.get("path") or "video.mp4"))
                base = standard_base_from_metadata(meta, location_fallback=location)
                filename = with_extension(base, path.suffix.lower() or ".mp4")
                db.update("media_library", source_id, {"filename": filename, "metadata_json": meta,
                                                         "updated_at": db.now_iso()})
                report["canonical_title"] = canonical
                report["traffic_condition_source"] = "ai_visual_estimate"
        except Exception as exc:
            log.warning("Metadata kondisi visual belum tersimpan untuk sumber %s/%s: %s",
                        source_type, source_id, exc)
    report["traffic_naming_update"] = applied
    return applied


def process_one(key, *, _claimed=False):
    key = str(key)
    with _LOCK:
        if key in _ACTIVE_KEYS and not _claimed:
            raise RuntimeError(f"Video {key} sedang diproses worker lain.")
        _ACTIVE_KEYS.add(key)
    try:
        from ..core.uaip.admission import slot
        with slot(stop_event=_STOP, priority="background", role="ai_analysis"):
            return _process_one_claimed(key)
    finally:
        with _LOCK:
            _ACTIVE_KEYS.discard(key)
        _WAKE.set()


def _process_one_claimed(key):
    with _LOCK:
        state=_state(); item=state["items"].get(str(key))
        if not isinstance(item,dict): raise KeyError("Item antrean AI tidak ditemukan.")
        current=dict(item)
    from . import multipc
    if not multipc.ai_item_allowed(current):
        _defer_job(str(key), "retry_wait", "Multi-PC: dimiliki PC lain", 3600)
        return {"key":str(key),"status":"retry_wait","waiting_for":"multipc_owner"}
    if _duplicate_scan_pending(current):
        _defer_job(str(key), "retry_wait",
                   "Memberi waktu singkat untuk pemeriksaan duplikasi; video tidak ditahan tanpa batas.", 15)
        return {"key": str(key), "status": "retry_wait", "waiting_for": "duplicate_scan"}
    if _trimmer_analysis_pending(current):
        # No time-based escape hatch: starting a second detector after an arbitrary
        # 10-minute wait would compete with the CPU-only Trimmer and repeat inference.
        # Startup recovery returns abandoned Trimmer work to its durable queue; once
        # the item completes/fails, this job either reuses evidence or proceeds.
        with _LOCK:
            state = _state(); item = state["items"].get(str(key), {})
            if isinstance(item, dict) and not item.get("shared_evidence_wait_started_at"):
                item["shared_evidence_wait_started_at"] = _now()
                _save_state(state)
        _defer_job(str(key), "retry_wait",
                   "Menunggu PASS Trimmer selesai agar evidence visual yang sama dipakai ulang; inference duplikat tidak dijalankan.", 10)
        return {"key": str(key), "status": "retry_wait", "waiting_for": "trimmer_evidence"}
    canonical_id = _confirmed_noncanonical_source(current)
    if canonical_id:
        with _LOCK:
            state=_state(); item=state["items"].get(str(key), {})
            item.update({"status":"skipped_duplicate", "canonical_video_id":canonical_id,
                         "updated_at":_now(), "last_error":None,
                         "skip_reason":"Duplikat terkonfirmasi; pemrosesan dialihkan ke video unggahan terbaru."})
            state["items"][str(key)]=item; _save_state(state)
        return {"key":str(key), "status":"skipped_duplicate", "canonical_video_id":canonical_id}
    current_sig = _signature(current.get("path") or "")
    if current_sig:
        reusable = _trimmer_reuse_report(current.get("path"), current.get("sources"), current_sig)
        if reusable:
            with _LOCK:
                reports = _reports(); reports[str(key)] = reusable; _write(REPORT_FILE, reports)
                state = _state(); item = state["items"].get(str(key), {})
                item.update({"status": "completed", "reused_from_trimmer": True,
                             "process_label": "Evidence AI bersama · digunakan ulang dari AI Trimmer",
                             "completed_at": _now(), "updated_at": _now(), "last_error": None,
                             "total_detections": reusable.get("total_detections"),
                             "sampled_frames": reusable.get("sampled_frames"),
                             "detector": reusable.get("detector"),
                             "vehicle_count_unique": (reusable.get("tracking_analysis") or {}).get("vehicle_count_unique")})
                state["items"][str(key)] = item; _save_state(state)
            return reusable
    with _LOCK:
        state=_state(); item=state["items"].get(str(key), {})
        item["status"]="processing"; item["attempt_count"]=int(item.get("attempt_count") or 0)+1; item["started_at"]=_now(); item["updated_at"]=_now(); _save_state(state); current=dict(item)
    try:
        report=_analyze(current)
        # One automatic retry when a neural runtime becomes available. Avoid a
        # tight reanalysis loop for clips that fail detector preflight repeatedly.
        old_report = _reports().get(str(key)) or {}
        if (_detector_ready_cached() and not report.get('detector_available')
                and old_report.get('detection_policy_version') == AI_ANALYSIS_DETECTION_POLICY_VERSION
                and not old_report.get('detector_available')):
            report['detector_upgrade_attempted'] = True
        _apply_visual_traffic_naming(current, report)
        with _LOCK:
            reports=_reports(); _preserve_previous_report(key, reports.get(str(key))); reports[str(key)]=report; _write(REPORT_FILE,reports)
            state=_state(); item=state["items"].get(str(key),{})
            item.update({"status":"completed","completed_at":_now(),"updated_at":_now(),"next_retry_at":None,"last_error":None,
                         "sampled_frames":report["sampled_frames"],"total_detections":report["total_detections"],"detector":report["detector"],
                         "vehicle_count_unique":(report.get("tracking_analysis") or {}).get("vehicle_count_unique")})
            state["items"][str(key)]=item; _save_state(state)
        return report
    except Exception as exc:
        _mark_failure(str(key),exc,int(current.get("attempt_count") or 1)); raise

def _next_job():
    """Atomically reserve the oldest due item so two workers cannot claim it."""
    now = time.time()
    with _LOCK:
        state = _state()
        candidates = []
        for key, item in state["items"].items():
            if not isinstance(item, dict) or str(key) in _ACTIVE_KEYS:
                continue
            status = item.get("status")
            due = status in {"queued", "waiting_duplicate_scan", "waiting_trimmer_evidence"} or (
                status == "retry_wait" and float(item.get("next_retry_at") or 0) <= now
            )
            if due:
                from . import multipc
                if not multipc.ai_item_allowed(item): continue
                candidates.append((str(item.get("enqueued_at") or ""), str(key)))
        candidates.sort()
        if not candidates:
            return None
        key = candidates[0][1]
        _ACTIVE_KEYS.add(key)
        return key


def _worker_loop(worker_index=0):
    last_discovery = 0.0
    last_processed = 0.0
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
        if worker_index == 0 and now - last_discovery >= _discovery():
            try:
                discover_library()
            except Exception as exc:
                log.warning("Penemuan pustaka AI gagal: %s", exc)
            last_discovery = now
        key = _next_job()
        if key:
            capacity_ok, capacity_reason = _resource_capacity_for_video_analysis()
            if not capacity_ok:
                with _LOCK:
                    _ACTIVE_KEYS.discard(str(key))
                log.info("AI Analysis menunggu resource headroom: %s", capacity_reason)
                _STOP.wait(10.0)
                continue
            wait = max(0, _delay() - (time.time() - last_processed))
            if wait and _STOP.wait(wait):
                break
            try:
                process_one(key, _claimed=True)
                log.info("Analisis AI selesai: %s", key)
            except Exception as exc:
                log.warning("Analisis AI %s akan dicoba kembali otomatis: %s", key, exc)
            finally:
                with _LOCK:
                    _ACTIVE_KEYS.discard(str(key))
            last_processed = time.time()
            continue
        _WAKE.wait(timeout=min(15, _discovery()))
        _WAKE.clear()

def start_worker():
    global _THREAD, _THREADS
    with _LOCK:
        if any(thread.is_alive() for thread in _THREADS):
            return {"started": False, "state": "running", "worker_count": len([t for t in _THREADS if t.is_alive()])}
        _STOP.clear()
        _ACTIVE_KEYS.clear()
        state = _state()
        reports = _reports()
        for key, item in state["items"].items():
            if not isinstance(item, dict):
                continue
            sig = _signature(item.get("path") or "")
            report = reports.get(str(key)) if isinstance(reports.get(str(key)), dict) else {}
            report_current = bool(sig and _report_current(report, sig[0], sig[1], _detector_ready_cached()))
            if item.get("status") == "processing":
                if report_current:
                    item.update({"status": "completed", "completed_at": item.get("completed_at") or report.get("updated_at") or _now(),
                                 "updated_at": _now(), "last_error": None,
                                 "total_detections": report.get("total_detections"), "detector": report.get("detector")})
                else:
                    item.update({"status": "queued", "updated_at": _now(),
                                 "recovery_note": "Worker berhenti sebelum laporan current tersimpan; pekerjaan dilanjutkan dari checkpoint antrean."})
            elif item.get("status") == "completed" and not report_current:
                item.update({"status": "queued", "attempt_count": 0, "updated_at": _now(),
                             "next_retry_at": None,
                             "recovery_note": f"Laporan lama diinvalidasi: detection policy {AI_ANALYSIS_DETECTION_POLICY_VERSION} berbeda. Video dijadwalkan analisis ulang."})
        _save_state(state)
        count = _worker_count()
        _THREADS = [
            threading.Thread(target=_worker_loop, args=(index,),
                             name=f"ai-analysis-queue-{index + 1}", daemon=True)
            for index in range(count)
        ]
        _THREAD = _THREADS[0] if _THREADS else None
        for thread in _THREADS:
            thread.start()
    # Library discovery can walk a large media tree. Queue it separately so
    # the API caller and module navigation never wait for the filesystem scan.
    discovery = request_discovery()
    _WAKE.set()
    return {"started": True, "state": "running", "worker_count": count,
            "discovery": discovery, "message": "Worker aktif; sinkronisasi pustaka berjalan di background."}


def stop_worker(wait=False):
    _STOP.set()
    _WAKE.set()
    if wait:
        for thread in list(_THREADS):
            if thread.is_alive():
                thread.join(timeout=3)


def queue_health_status() -> dict:
    """Constant-time worker liveness snapshot; deliberately does not read queue JSON/SQLite."""
    threads = tuple(_THREADS)
    alive = sum(1 for thread in threads if thread and thread.is_alive())
    # len(set) is an atomic-ish lightweight CPython read; the detailed queue
    # counters remain available from /queue and are not part of a health probe.
    return {"worker_running": alive > 0, "worker_count": alive,
            "active_jobs": len(_ACTIVE_KEYS), "updated_at": None,
            "health_probe": "lightweight_no_queue_scan"}


def queue_status(limit=200):
    with _LOCK:
        state = _state()
        items = [dict(x) for x in state["items"].values() if isinstance(x, dict)]
        active_workers = len([thread for thread in _THREADS if thread.is_alive()])
        active_jobs = len(_ACTIVE_KEYS)
    items.sort(key=lambda x: (x.get("updated_at") or x.get("enqueued_at") or ""), reverse=True)
    counts = {key: 0 for key in ("queued", "processing", "retry_wait", "waiting_duplicate_scan",
                                 "waiting_trimmer_evidence", "waiting_identity_evidence", "completed",
                                 "failed", "skipped_duplicate", "skipped_irrelevant")}
    for item in items:
        if item.get("status") in counts:
            counts[item["status"]] += 1
    return {"items": items[:max(1, min(1000, int(limit)))], "counts": counts, "total": len(items),
            "worker_running": active_workers > 0, "worker_count": active_workers,
            "configured_worker_count": _worker_count(), "active_jobs": active_jobs,
            "delay_seconds": _delay(), "discovery_interval_seconds": _discovery(),
            "max_attempts": _max_attempts(), "updated_at": state.get("updated_at")}

def get_item_for_path(path):
    """Return the independent AI Analysis queue item associated with a media path."""
    key = _key(path)
    with _LOCK:
        item = _state()["items"].get(key)
        return dict(item) if isinstance(item, dict) else None


def get_report(key):
    report = _reports().get(str(key))
    if not isinstance(report, dict):
        return None
    # Do not display or serve pre-policy COCO reports while the queue is being
    # reconciled and the source video is scheduled for a clean re-analysis.
    if report.get("detection_policy_version") != AI_ANALYSIS_DETECTION_POLICY_VERSION:
        return None
    return report

def purge_path(path):
    """Remove queue/report/preview artifacts for a platform-confirmed deleted file."""
    key = _key(path)
    with _LOCK:
        state = _state(); reports = _reports()
        removed_queue = state.get("items", {}).pop(key, None) is not None
        removed_report = reports.pop(key, None) is not None
        if removed_queue:
            _save_state(state)
        if removed_report:
            _write(REPORT_FILE, reports)
    removed_previews = 0
    try:
        for preview in PREVIEW_DIR.glob(f"{key}_*.jpg"):
            preview.unlink(missing_ok=True); removed_previews += 1
    except OSError as exc:
        log.warning("Preview AI lama tidak seluruhnya terhapus untuk %s: %s", path, exc)
    return {"queue_removed": removed_queue, "report_removed": removed_report,
            "previews_removed": removed_previews}

def get_preview(filename):
    name=Path(filename).name
    if name!=filename or not name.endswith(".jpg"): return None
    path=PREVIEW_DIR/name
    return path if path.is_file() else None
