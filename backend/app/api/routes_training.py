"""Bank referensi contoh positif lokal berdasarkan lokasi induk dan area spesifik.

Ini menyimpan fitur contoh positif (exemplar/reference bank), bukan mengklaim melatih ulang
bobot neural network. Label yang digunakan adalah lokasi/area; ekstraksi fitur lokal memakai OpenCV.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import uuid
import subprocess
import sys
import time
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import cv2
import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..core.config import paths, ROOT_DIR
from ..core.storage_layout import resolve_storage_layout
from ..core.logging_setup import get_logger
from ..database import db

router = APIRouter(prefix="/api/training", tags=["Training Referensi Lokal"])
log = get_logger("training")
_lock = threading.RLock()
MAX_UPLOAD = 512 * 1024 * 1024
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".mts", ".webm"}
KINDS = {"place"}  # Rev. 11 labels new and exported examples by location/area only.

SHOT_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
SHOT_VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".mts", ".webm"}
SHOT_BAD_REASONS = {"obstructed", "too_far", "retreating", "wrong_area", "blurry", "unstable", "takeoff_landing", "other"}
_quality_training_process: subprocess.Popen | None = None
_quality_training_thread: threading.Thread | None = None
_quality_training_state: dict[str, Any] = {"status": "idle", "stage": "Belum ada training", "progress_percent": 0}
_quality_training_lock = threading.RLock()
_yolox_training_process: subprocess.Popen | None = None
_yolox_training_lock = threading.RLock()
_yolox_auto_threads: dict[str, threading.Thread] = {}
_yolox_monitor_threads: dict[str, threading.Thread] = {}
_yolox_promotion_lock = threading.RLock()
_yolox_auto_serial_lock = threading.Lock()
_rtdetrv4_training_process: subprocess.Popen | None = None
_rtdetrv4_training_lock = threading.RLock()
_drone_eval_threads: dict[str, threading.Thread] = {}
_drone_eval_lock = threading.RLock()


def _root() -> Path:
    p = paths.dataset / "reference_bank"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _index_path() -> Path:
    return _root() / "index.json"


def _read() -> dict:
    try:
        data = json.loads(_index_path().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
        data.setdefault("version", 1)
        data.setdefault("examples", [])
        data.setdefault("hashes", {})
        data.setdefault("reference_import_jobs", [])
        return data
    except (OSError, ValueError):
        return {"version": 1, "examples": [], "hashes": {}, "reference_import_jobs": []}


def _write(data: dict) -> None:
    p = _index_path()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _slug(value: str) -> str:
    value = re.sub(r"[^\w.-]+", "_", value.strip(), flags=re.UNICODE).strip("._")
    return (value[:80] or "simpul_tidak_diketahui")


def _feature_from_frames(frames: list[np.ndarray], motion_pairs: list[tuple[np.ndarray, np.ndarray]]) -> dict:
    histograms, sharpness, brightness, contrasts = [], [], [], []
    for frame in frames:
        h, w = frame.shape[:2]
        scale = min(1.0, 640 / max(h, w))
        if scale < 1:
            frame = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        hist = cv2.calcHist([hsv], [0, 1], None, [16, 8], [0, 180, 0, 256]).flatten().astype(np.float32)
        hist /= float(hist.sum() + 1e-9)
        histograms.append(hist.tolist())
        sharpness.append(float(cv2.Laplacian(gray, cv2.CV_64F).var()))
        brightness.append(float(gray.mean() / 255.0))
        contrasts.append(float(gray.std() / 128.0))
    smooth_vals = []
    for a, b in motion_pairs:
        a = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
        b = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)
        a = cv2.resize(a, (320, 180), interpolation=cv2.INTER_AREA)
        b = cv2.resize(b, (320, 180), interpolation=cv2.INTER_AREA)
        flow = cv2.calcOpticalFlowFarneback(a, b, None, 0.5, 3, 15, 3, 5, 1.2, 0)
        mag = np.linalg.norm(flow, axis=2)
        smooth_vals.append(float(1.0 / (1.0 + np.std(mag) / (np.mean(mag) + 1e-3))))
    # OpenCV returns 128 bins for this feature version. Normalize legacy or
    # corrupted vectors defensively before aggregating/comparing them.
    def _fit_histogram(values, bins: int = 128) -> np.ndarray:
        arr = np.asarray(values, dtype=np.float64).reshape(-1)
        if arr.size == 0:
            return np.zeros(bins, dtype=np.float32)
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        if arr.size != bins:
            arr = np.interp(np.linspace(0.0, 1.0, bins), np.linspace(0.0, 1.0, arr.size), arr)
        arr = np.clip(arr, 0.0, None)
        arr /= float(arr.sum() + 1e-9)
        return arr.astype(np.float32)

    normalized_histograms = [_fit_histogram(value) for value in histograms]
    hmean = np.mean(np.stack(normalized_histograms), axis=0) if normalized_histograms else np.zeros(128, dtype=np.float32)
    hmean /= float(hmean.sum() + 1e-9)
    sharp = float(np.median(sharpness)) if sharpness else 0.0
    continuity = []
    for left, right in zip(normalized_histograms[:-1], normalized_histograms[1:]):
        # Bhattacharyya coefficient as a simple temporal-continuity feature.
        continuity.append(float(np.sum(np.sqrt(np.clip(left, 0, None) * np.clip(right, 0, None)))))
    try:
        from ..services.visual_condition import assess_video_frames
        lighting_summary = assess_video_frames(frames)
    except Exception:
        lighting_summary = {"condition": "unknown", "samples": len(frames), "usable_for_detection": False}
    return {
        "lighting": lighting_summary,
        "hist": hmean.tolist(),
        "temporal_continuity": float(np.mean(continuity)) if continuity else None,
        "sharpness": sharp,
        "sharpness_norm": float(1.0 - np.exp(-sharp / 250.0)),
        "brightness": float(np.mean(brightness)) if brightness else 0.5,
        "contrast": float(np.mean(contrasts)) if contrasts else 0.0,
        "motion_smoothness": float(np.mean(smooth_vals)) if smooth_vals else None,
        "sample_count": len(frames),
    }


def _extract(path: Path) -> dict:
    ext = path.suffix.lower()
    if ext in IMAGE_EXT:
        frame = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError("Gambar tidak dapat dibaca oleh OpenCV.")
        return {"media_type": "image", **_feature_from_frames([frame], [])}
    if ext not in VIDEO_EXT:
        raise ValueError("Format harus gambar JPG/PNG/WEBP atau video MP4/MOV/MKV/AVI.")
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise ValueError("Video tidak dapat dibuka.")
    count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
    dur = count / fps if count > 0 and fps > 0 else 0
    positions = sorted(set([0, .2, .4, .6, .8, .95]))
    frames, pairs = [], []
    prev = None
    for frac in positions:
        if dur > 0:
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0, (dur * frac) * 1000))
        ok, frame = cap.read()
        if not ok:
            continue
        frames.append(frame)
        if prev is not None:
            pairs.append((prev, frame))
        prev = frame
    cap.release()
    if not frames:
        raise ValueError("Tidak ada frame video yang dapat diekstrak.")
    return {"media_type": "video", "duration_seconds": round(dur, 3), "fps": fps,
            **_feature_from_frames(frames, pairs)}


@router.get("")
def training_summary():
    with _lock:
        data = _read()
    examples = data.get("examples", [])
    locations = sorted({a.get("location", x.get("location", ""))
                        for x in examples for a in (x.get("associations") or [{"location": x.get("location", "")}])
                        if a.get("location", x.get("location"))})
    kinds = {k: sum(1 for x in examples if x.get("example_type") == k) for k in sorted(KINDS)}
    manual_count = sum(1 for x in examples if x.get("reference_source", "manual_input") != "platform_output")
    platform_count = sum(1 for x in examples if x.get("reference_source") == "platform_output")
    return {"version": data.get("version", 1), "count": len(examples), "locations": locations,
            "manual_count": manual_count, "platform_count": platform_count,
            "by_type": kinds, "dataset_dir": str(_root()), "dedup_hashes": len(data.get("hashes", {})),
            "examples": [{k: v for k, v in x.items() if k != "features"} for x in examples]}


@router.post("/examples")
async def upload_example(file: UploadFile = File(...), location: str = Form(...), area: str = Form(""),
                        example_type: str = Form("place"), notes: str = Form("")):
    location = location.strip(); area = area.strip()
    if not location or len(location) > 120 or len(area) > 120:
        raise HTTPException(400, "Nama lokasi wajib diisi; lokasi dan area maksimal 120 karakter.")
    reference_location = f"{location} - {area}" if area else location
    # New Rev. 11 uploads use only a location/area label. The form field is
    # accepted for compatibility with older clients but no longer defines a sample category.
    example_type = "place"
    ext = Path(file.filename or "").suffix.lower()
    if ext not in IMAGE_EXT | VIDEO_EXT:
        raise HTTPException(415, "Format file tidak didukung. Gunakan gambar atau video umum.")
    target_dir = _root() / "manual_inputs" / _slug(location) / (_slug(area) if area else "umum") / example_type
    target_dir.mkdir(parents=True, exist_ok=True)
    tmp = target_dir / f".upload_{uuid.uuid4().hex}.tmp"
    sha = hashlib.sha256()
    size = 0
    try:
        with tmp.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(413, "Ukuran file contoh maksimal 512 MB.")
                sha.update(chunk)
                out.write(chunk)
        if size == 0:
            raise HTTPException(400, "File kosong.")
        digest = sha.hexdigest()
        with _lock:
            data = _read()
            existing_id = data.get("hashes", {}).get(digest)
            if existing_id:
                existing = next((x for x in data.get("examples", []) if x.get("id") == existing_id), None)
                if existing and Path(existing.get("path", "")).is_file():
                    associations = existing.setdefault("associations", [{
                        "location": existing.get("location", ""), "location_slug": existing.get("location_slug", ""),
                        "example_type": existing.get("example_type", "place"), "notes": existing.get("notes", "")
                    }])
                    assoc = {"location": reference_location, "location_parent": location, "area": area,
                             "location_slug": _slug(reference_location), "example_type": example_type, "notes": notes[:1000]}
                    added_association = not any(a.get("location_slug") == assoc["location_slug"] and a.get("example_type") == example_type for a in associations)
                    if added_association:
                        associations.append(assoc)
                        _write(data)
                    tmp.unlink(missing_ok=True)
                    return {"duplicate": True, "associated": added_association,
                            "message": "File identik tidak diekstrak ulang; label lokasi/area ditautkan ke fitur referensi yang sudah tersimpan.",
                            "example": {k: v for k, v in existing.items() if k != "features"}}
            final_name = re.sub(r"[^\w.-]+", "_", Path(file.filename or "example").name)[:150]
            final = target_dir / f"{digest[:12]}_{final_name}"
            os.replace(tmp, final)
            try:
                features = _extract(final)
            except Exception:
                final.unlink(missing_ok=True)
                raise
            item = {"id": uuid.uuid4().hex, "sha256": digest, "filename": final.name,
                    "path": str(final), "location": location, "area": area, "reference_location": reference_location,
                    "location_slug": _slug(reference_location), "example_type": example_type,
                    "reference_source": "manual_input", "reference_weight": 1.0,
                    "notes": notes[:1000], "size_bytes": size,
                    "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "feature_version": 1, "features": features}
            data.setdefault("examples", []).append(item)
            data.setdefault("hashes", {})[digest] = item["id"]
            _write(data)
        return {"duplicate": False, "message": "Contoh tersimpan dan fitur visual lokal selesai diekstrak.",
                "example": {k: v for k, v in item.items() if k != "features"}}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Contoh gagal diproses: {exc}")
    finally:
        tmp.unlink(missing_ok=True)
        await file.close()


class ReferenceShotQualityLabelBody(BaseModel):
    label: Literal["good", "bad"]
    reason: str = Field(default="other", max_length=80)
    notes: str = Field(default="", max_length=1000)


class ShotQualityTrainRequest(BaseModel):
    epochs: int = Field(default=20, ge=4, le=50)
    batch_size: int = Field(default=2, ge=1, le=8)
    sequence_length: int = Field(default=8, ge=4, le=16)
    architecture: Literal["cnn_gru", "lrcn_lstm", "convlstm", "cnn3d_gru", "cnn_transformer"] = "cnn_gru"
    device: str = Field(default="auto", pattern="^(auto|cpu|0)$")
    allow_cpu: bool = False



# URL reference collection is intentionally a separate, low-priority worker.
# It downloads only public videos the user confirms they own or are authorized
# to use; raw extracted frames are held for operator review before entering the
# positive exemplar bank or affecting inference.
_REFERENCE_IMPORT_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dvp-reference-import")
_REFERENCE_IMPORT_LOCK = threading.RLock()
_REFERENCE_IMPORT_MAX_BYTES = 1024 * 1024 * 1024
_REFERENCE_IMPORT_DB_MIGRATED = False


def _ensure_reference_import_db() -> None:
    """Migrate legacy JSON manifests once; SQLite is authoritative for import jobs/items."""
    global _REFERENCE_IMPORT_DB_MIGRATED
    if _REFERENCE_IMPORT_DB_MIGRATED:
        return
    with _REFERENCE_IMPORT_LOCK, _lock:
        if _REFERENCE_IMPORT_DB_MIGRATED:
            return
        # The FastAPI lifespan initializes/migrates SQLite before route use. Do not
        # silently create a database in a default path from a request handler.
        table_exists = bool(db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='training_reference_jobs'"))
        if not table_exists:
            raise RuntimeError("Database aplikasi belum diinisialisasi; jalankan startup/migrasi SQLite terlebih dahulu.")
        legacy = _read().get("reference_import_jobs", [])
        for raw in legacy if isinstance(legacy, list) else []:
            if not isinstance(raw, dict) or not raw.get("job_id"):
                continue
            job = dict(raw)
            items = job.pop("items", [])
            job_id = str(job["job_id"])
            now = str(job.get("updated_at") or db.now_iso())
            created = str(job.get("created_at") or now)
            db.execute("""INSERT OR IGNORE INTO training_reference_jobs(job_id,status,payload_json,created_at,updated_at)
                          VALUES (?,?,?,?,?)""", (job_id, str(job.get("status") or "queued"),
                          json.dumps(job, ensure_ascii=False, default=str), created, now))
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict) or not item.get("video_id"):
                    continue
                item.setdefault("job_id", job_id)
                db.execute("""INSERT OR IGNORE INTO training_reference_items(job_id,video_id,status,payload_json,updated_at)
                              VALUES (?,?,?,?,?)""", (job_id, str(item["video_id"]), str(item.get("status") or "queued"),
                              json.dumps(item, ensure_ascii=False, default=str), now))
        _REFERENCE_IMPORT_DB_MIGRATED = True


def _read_reference_job(job_id: str, *, include_items: bool = False, item_limit: int = 200, item_offset: int = 0) -> dict | None:
    _ensure_reference_import_db()
    row = db.query_one("SELECT payload_json AS payload_text FROM training_reference_jobs WHERE job_id=?", (job_id,))
    if not row:
        return None
    try:
        job = json.loads(row.get("payload_text") or row.get("payload_json") or "{}")
    except (TypeError, ValueError):
        job = {}
    if include_items:
        total_items = int(db.scalar("SELECT COUNT(*) FROM training_reference_items WHERE job_id=?", (job_id,)) or 0)
        items = db.query("SELECT payload_json AS payload_text FROM training_reference_items WHERE job_id=? ORDER BY rowid LIMIT ? OFFSET ?",
                         (job_id, max(1, min(1000, int(item_limit))), max(0, int(item_offset))))
        parsed = []
        for item_row in items:
            try:
                parsed.append(json.loads(item_row.get("payload_text") or "{}"))
            except (TypeError, ValueError):
                continue
        job["items"] = parsed
        job["item_count"] = total_items
        job["items_truncated"] = total_items > len(parsed)
    return job


def _read_reference_item(job_id: str, video_id: str) -> dict | None:
    _ensure_reference_import_db()
    row = db.query_one("SELECT payload_json AS payload_text FROM training_reference_items WHERE job_id=? AND video_id=?",
                       (job_id, video_id))
    if not row:
        return None
    try:
        return json.loads(row.get("payload_text") or "{}")
    except (TypeError, ValueError):
        return None


def _existing_training_fingerprints(current_job_id: str, current_video_id: str) -> list[dict]:
    _ensure_reference_import_db()
    rows = db.query("""SELECT job_id,video_id,payload_json AS payload_text FROM training_reference_items
                      WHERE NOT (job_id=? AND video_id=?) AND status IN ('indexed_shared_pipeline','needs_operator_review','approved_reference')
                      ORDER BY updated_at DESC LIMIT 5000""", (current_job_id, current_video_id))
    output = []
    for row in rows:
        try:
            item = json.loads(row.get("payload_text") or "{}")
            if isinstance(item.get("fingerprint"), dict) and item["fingerprint"].get("hashes"):
                item.setdefault("job_id", row.get("job_id"))
                item.setdefault("video_id", row.get("video_id"))
                output.append(item)
        except (TypeError, ValueError):
            continue
    return output


def _persist_reference_job(job: dict) -> None:
    _ensure_reference_import_db()
    payload = {k: v for k, v in job.items() if k != "items"}
    now = str(job.get("updated_at") or db.now_iso())
    created = str(job.get("created_at") or now)
    db.execute("""INSERT INTO training_reference_jobs(job_id,status,payload_json,created_at,updated_at)
                  VALUES (?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET status=excluded.status,
                  payload_json=excluded.payload_json,updated_at=excluded.updated_at""",
               (str(job["job_id"]), str(job.get("status") or "queued"),
                json.dumps(payload, ensure_ascii=False, default=str), created, now))



class ReferenceUrlImportBody(BaseModel):
    source_url: str = Field(..., min_length=8, max_length=2048)
    location: str = Field(..., min_length=2, max_length=160)
    area: str = Field(default="", max_length=160)
    notes: str = Field(default="", max_length=1000)
    # 0 = all publicly discoverable results in the current source pass (app safety cap 50,000).
    max_videos: int = Field(default=0, ge=0, le=50000)
    rights_confirmed: bool = False


class ReferenceImportReviewBody(BaseModel):
    accept: bool
    location: str | None = Field(default=None, max_length=160)
    area: str | None = Field(default=None, max_length=160)
    notes: str = Field(default="", max_length=1000)


def reset_legacy_reference_import_history_once() -> dict:
    """Rev95: clear legacy YouTube training URL jobs once, preserving approved references."""
    marker = paths.models / "reference_import_history_reset_rev95.json"
    if marker.is_file():
        try:
            return json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    with _REFERENCE_IMPORT_LOCK, _lock:
        _ensure_reference_import_db()
        jobs_before = int(db.scalar("SELECT COUNT(*) FROM training_reference_jobs") or 0)
        items_before = int(db.scalar("SELECT COUNT(*) FROM training_reference_items") or 0)
        db.execute("DELETE FROM training_reference_items")
        db.execute("DELETE FROM training_reference_jobs")
        data = _read()
        legacy_count = len(data.get("reference_import_jobs") or [])
        data["reference_import_jobs"] = []
        _write(data)
        # Remove only URL-import directories not referenced by an approved bank example.
        import_root = _root() / "url_imports"
        referenced = []
        for example in data.get("examples", []):
            raw = str(example.get("path") or "")
            if raw:
                try:
                    referenced.append(Path(raw).resolve())
                except OSError:
                    pass
        removed_dirs = 0
        if import_root.is_dir():
            for child in import_root.iterdir():
                if not child.is_dir():
                    continue
                root_resolved = child.resolve()
                if any(path == root_resolved or root_resolved in path.parents for path in referenced):
                    continue
                shutil.rmtree(child, ignore_errors=True)
                removed_dirs += 1
    result = {"version": 95, "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "removed_jobs": jobs_before, "removed_items": items_before,
              "removed_legacy_json_jobs": legacy_count, "removed_unreferenced_import_dirs": removed_dirs,
              "approved_reference_examples_preserved": len(data.get("examples", []))}
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    log.warning("Rev95 training URL history reset completed: %s", result)
    return result


def _reference_jobs() -> list[dict]:
    _ensure_reference_import_db()
    rows = db.query("SELECT job_id FROM training_reference_jobs ORDER BY created_at DESC LIMIT 100")
    jobs = []
    for row in reversed(rows):
        job = _read_reference_job(str(row.get("job_id") or ""), include_items=True, item_limit=200)
        if job:
            jobs.append(job)
    return jobs


def _update_reference_job(job_id: str, updates: dict) -> dict | None:
    with _REFERENCE_IMPORT_LOCK, _lock:
        job = _read_reference_job(job_id)
        if job is None:
            return None
        job.update(updates)
        job["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _persist_reference_job(job)
        return dict(job)


def _set_reference_import_item(job_id: str, video_id: str, updates: dict) -> None:
    with _REFERENCE_IMPORT_LOCK, _lock:
        _ensure_reference_import_db()
        row = db.query_one("SELECT payload_json AS payload_text FROM training_reference_items WHERE job_id=? AND video_id=?",
                           (job_id, video_id))
        try:
            item = json.loads(row.get("payload_text") or row.get("payload_json") or "{}") if row else {"video_id": video_id}
        except (TypeError, ValueError):
            item = {"video_id": video_id}
        item.setdefault("job_id", job_id)
        item.setdefault("video_id", video_id)
        item.update(updates)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        db.execute("""INSERT INTO training_reference_items(job_id,video_id,status,payload_json,updated_at)
                      VALUES (?,?,?,?,?) ON CONFLICT(job_id,video_id) DO UPDATE SET status=excluded.status,
                      payload_json=excluded.payload_json,updated_at=excluded.updated_at""",
                   (job_id, video_id, str(item.get("status") or "queued"),
                    json.dumps(item, ensure_ascii=False, default=str), now))
        db.execute("UPDATE training_reference_jobs SET updated_at=? WHERE job_id=?", (now, job_id))


def _shot_quality_training_resource_gate(snapshot: dict | None = None) -> tuple[bool, str]:
    """Conservative CPU-training gate; never borrow production inference headroom.

    The temporal trainer loads a pretrained backbone and backpropagates through
    video batches. It therefore needs more headroom than the streaming inference
    baseline. The values can be tuned by an operator, but are clamped to safe
    ranges so an accidental environment override cannot disable the guard.
    """
    try:
        from ..core.uaip.resources import resource_snapshot
        data = snapshot if isinstance(snapshot, dict) else resource_snapshot(force=True)
        summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
        storage = data.get("storage") if isinstance(data.get("storage"), dict) else {}
        ram = float(summary.get("available_ram_gb") or 0.0)
        cpu = float(summary.get("cpu_load_percent") if summary.get("cpu_load_percent") is not None else 100.0)
        free_bytes = int(storage.get("free_bytes") or 0)
        try:
            min_ram = float(os.environ.get("DVP_TRAINING_MIN_FREE_RAM_GB", "4.5"))
        except (TypeError, ValueError, OverflowError):
            min_ram = 4.5
        min_ram = max(4.0, min(8.0, min_ram))
        try:
            max_cpu = float(os.environ.get("DVP_TRAINING_MAX_CPU_PERCENT", "80"))
        except (TypeError, ValueError, OverflowError):
            max_cpu = 80.0
        max_cpu = max(50.0, min(90.0, max_cpu))
        min_disk = 4 * 1024**3
        if ram < min_ram:
            return False, f"Training ditunda: RAM bebas {ram:.1f} GB; diperlukan minimal {min_ram:.1f} GB."
        if cpu >= max_cpu:
            return False, f"Training ditunda: CPU {cpu:.0f}%; batas training {max_cpu:.0f}%."
        if free_bytes < min_disk:
            return False, "Training ditunda: ruang disk bebas kurang dari 4 GB."
        return True, f"Headroom training aman (RAM {ram:.1f} GB, CPU {cpu:.0f}%, disk {free_bytes / 1024**3:.1f} GB)."
    except Exception as exc:
        return False, f"Training ditunda karena telemetry resource gagal dibaca: {type(exc).__name__}."


def _analysis_is_busy() -> bool:
    """Keep reference extraction behind active analysis/compiler work."""
    try:
        from ..services import ai_analysis_queue
        counts = ai_analysis_queue.queue_status(limit=1).get("counts", {})
        if int(counts.get("processing", 0) or 0) > 0:
            return True
    except Exception:
        pass
    try:
        from ..workers import batch_worker
        if batch_worker.active_items():
            return True
    except Exception:
        pass
    return False


def _extract_reference_frames(video_path: Path, frame_dir: Path) -> list[dict]:
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        cap.release()
        raise ValueError("Video hasil unduhan tidak dapat dibuka untuk ekstraksi frame.")
    frame_dir.mkdir(parents=True, exist_ok=True)
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
    count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    duration = count / fps if count > 0 and fps > 0 else 0.0
    if duration <= 0:
        cap.release()
        raise ValueError("Durasi video tidak dapat ditentukan.")
    rows: list[dict] = []
    # Reference-bank previews use the same adaptive temporal coverage principle
    # as Trimmer/Transport AI: 12-60 representative frames depending on duration.
    # Full inference is queued separately on the shared analysis engine below.
    target_count = max(12, min(60, int(round(duration / 8.0)) + 1))
    fractions = [0.97 * i / max(1, target_count - 1) for i in range(target_count)]
    try:
        for fraction in fractions:
            timestamp = max(0.0, min(duration, duration * fraction))
            cap.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None or not frame.size:
                continue
            h, w = frame.shape[:2]
            scale = min(1.0, 720.0 / max(h, w))
            if scale < 1.0:
                frame = cv2.resize(frame, (max(1, int(round(w * scale))), max(1, int(round(h * scale)))), interpolation=cv2.INTER_AREA)
            filename = f"frame_{len(rows) + 1:02d}_{timestamp:07.2f}s.jpg"
            target = frame_dir / filename
            if cv2.imwrite(str(target), frame, [cv2.IMWRITE_JPEG_QUALITY, 88]):
                rows.append({"filename": filename, "timestamp_seconds": round(timestamp, 2),
                             "url_path": filename, "width": int(frame.shape[1]), "height": int(frame.shape[0])})
    finally:
        cap.release()
    if len(rows) < 3:
        raise ValueError("Kurang dari tiga frame referensi berhasil diekstrak.")
    return rows



def _normalize_youtube_video_label(title: str, video_id: str = "") -> str:
    """Use the YouTube title as a stable, human-readable per-video training label.

    This is a source/name label only. It is deliberately not a good/bad ground
    truth label; those still require a separate quality decision.
    """
    value = unicodedata.normalize("NFKC", str(title or ""))
    value = re.sub(r"[\u200b-\u200f\ufeff]", "", value)
    value = re.sub(r"\s+", " ", value).strip(" ._-")
    if not value:
        value = f"Video {str(video_id or 'tanpa-id').strip()}"
    return value[:160].strip()



def _training_standard_filename(location: str, area: str, date_value: str, time_value: str,
                                lighting: str, video_id: str, extension: str) -> str:
    """Stable identity filename for training media; source title remains in metadata."""
    def token(value: str, fallback: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "_", str(value or "").strip()).strip("_").upper()[:48] or fallback
    date_token = re.sub(r"[^0-9]", "", str(date_value or ""))[:8] or "UNDATED"
    time_token = re.sub(r"[^0-9]", "", str(time_value or ""))[:6] or "UNTIMED"
    light_token = token(lighting, "UNKNOWN")
    ext = extension.lower() if extension.lower() in VIDEO_EXT else ".mp4"
    return f"TRAIN_LOC-{token(location, 'UNKNOWN')}_AREA-{token(area, 'GENERAL')}_{date_token}_{time_token}_{light_token}_VID-{token(video_id, 'UNKNOWN')}{ext}"


def _candidate_recorded_datetime(candidate: dict, metadata: dict) -> tuple[str, str]:
    # Do not mistake a YouTube publication/upload timestamp for the event or
    # recording time. Only embedded creation metadata or explicit recorded fields qualify.
    raw = metadata.get("creation_time") or candidate.get("recorded_at") or candidate.get("event_datetime") or ""
    parsed = None
    if raw:
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            parsed = None
    if parsed is None:
        return "UNDATED", "UNTIMED"
    return parsed.strftime("%Y%m%d"), parsed.strftime("%H%M%S")



def _training_event_datetime(candidate: dict, media_metadata: dict, job: dict) -> tuple[str, str, dict]:
    """Use canonical title/metadata event identity first; publication time is provenance only."""
    event = {}
    try:
        from .routes_sources import _youtube_event_fields
        source = {"location_label": str(job.get("location") or ""),
                  "node_keywords": [str(job.get("location") or "")] if job.get("location") else [],
                  "report_metadata": {"location": job.get("location"), "date": candidate.get("event_date"),
                                      "time": candidate.get("event_time"), "timezone": candidate.get("timezone")}}
        event = _youtube_event_fields(candidate, source)
    except Exception:
        event = {}
    date_value = str(event.get("date") or candidate.get("event_date") or "")
    time_value = str(event.get("time") or candidate.get("event_time") or "")
    if date_value or time_value:
        date_digits = re.sub(r"[^0-9]", "", date_value)[:8]
        time_digits = re.sub(r"[^0-9]", "", time_value)[:6]
        if len(date_digits) == 8:
            return date_digits, time_digits or "UNTIMED", event
    fallback_date, fallback_time = _candidate_recorded_datetime(candidate, media_metadata)
    return fallback_date, time_digits if time_value and len(time_digits) >= 4 else fallback_time, event


def _reference_import_worker(job_id: str) -> None:
    try:
        with _REFERENCE_IMPORT_LOCK, _lock:
            job = _read_reference_job(job_id)
        if not job:
            return
        _update_reference_job(job_id, {"status": "waiting_for_capacity", "stage": "Menunggu slot CPU prioritas rendah",
                                       "message": "Pengambilan referensi menunggu analisis utama selesai agar tidak mengganggu pipeline produksi."})
        _update_reference_job(job_id, {"status": "running", "stage": "Discovery sumber YouTube", "progress_percent": 2})
        from ..services import youtube_source_service
        source_url = str(job.get("source_url") or "")
        # Training intake has its own URL queue, database tables and media store.
        # Only the low-level public YouTube parser/downloader is shared.
        discovered = youtube_source_service.discover_training_reference(
            source_url, max_scan=int(job.get("max_videos") or 0),
            location=str(job.get("location") or ""), area=str(job.get("area") or ""),
        )
        candidates = [x for x in (discovered.get("items") or []) if isinstance(x, dict) and x.get("video_id")]
        requested_limit = int(job.get("max_videos") or 0)
        if requested_limit > 0:
            candidates = candidates[:requested_limit]
        # A restarted import resumes from item state. Reviewed/rejected files are
        # never downloaded or extracted a second time; unfinished items may resume
        # from a previously downloaded physical file when it is still present.
        processed_rows = db.query("""SELECT video_id,status,payload_json AS payload_text FROM training_reference_items
                                   WHERE job_id=? AND status IN ('indexed_shared_pipeline','needs_operator_review','approved_reference','rejected_by_operator')""", (job_id,))
        completed_ids: set[str] = set()
        completed_success_count = 0
        for row in processed_rows:
            video_id_done = str(row.get("video_id") or "")
            status_done = str(row.get("status") or "")
            try:
                payload_done = json.loads(row.get("payload_text") or "{}")
            except (TypeError, ValueError):
                payload_done = {}
            path_done = Path(str(payload_done.get("download_path") or "")) if payload_done.get("download_path") else None
            if status_done in {"indexed_shared_pipeline", "approved_reference", "rejected_by_operator"} or (status_done == "needs_operator_review" and path_done and path_done.is_file()):
                completed_ids.add(video_id_done)
                if status_done in {"indexed_shared_pipeline", "needs_operator_review", "approved_reference"}:
                    completed_success_count += 1
            elif status_done == "needs_operator_review":
                _set_reference_import_item(job_id, video_id_done, {"status": "file_missing", "resume_required": True})
        candidates = [item for item in candidates if str(item.get("video_id")) not in completed_ids]
        completed_count = len(completed_ids)
        if not candidates:
            if completed_success_count:
                _update_reference_job(job_id, {"status": "completed", "stage": "Semua video tersimpan di bank dan pipeline AI bersama",
                    "total_items": completed_count, "processed_items": completed_count, "success_count": completed_success_count,
                    "progress_percent": 100, "discovery": {k: v for k, v in discovered.items() if k != "items"},
                    "message": f"{completed_success_count} video sebelumnya sudah tersimpan permanen dan tetap terhubung ke antrean AI bersama; tidak ada unduhan ulang setelah restart."})
            elif completed_count:
                _update_reference_job(job_id, {"status": "completed", "stage": "Tidak ada referensi yang disetujui",
                    "total_items": completed_count, "processed_items": completed_count, "success_count": 0,
                    "progress_percent": 100, "discovery": {k: v for k, v in discovered.items() if k != "items"},
                    "message": f"{completed_count} video sebelumnya ditolak operator; tidak diunduh ulang."})
            else:
                _update_reference_job(job_id, {"status": "failed", "stage": "Discovery kosong",
                    "message": "; ".join(discovered.get("warnings") or [])[:1000] or "Tidak ada video publik yang selesai dan dapat diproses.",
                    "discovery": {k: v for k, v in discovered.items() if k != "items"}, "progress_percent": 100})
            return
        total_candidates = completed_count + len(candidates)
        _update_reference_job(job_id, {"stage": "Mengunduh video referensi", "total_items": total_candidates,
                                       "processed_items": completed_count,
                                       "discovery": {k: v for k, v in discovered.items() if k != "items"}})
        from ..downloader.ytdlp import YtDlpDownloader, ProgressInfo
        class _BoundedReferenceDownloader(YtDlpDownloader):
            def _base_opts(self, quality: int) -> dict:
                options = super()._base_opts(quality)
                options["max_filesize"] = _REFERENCE_IMPORT_MAX_BYTES
                return options
        downloader = _BoundedReferenceDownloader()
        job_root = _root() / "url_imports" / job_id
        videos_dir = job_root / "videos"
        successes = 0
        failures = []
        for idx, candidate in enumerate(candidates, start=1):
            # Downloads are independent of inference; the shared bounded AI queue
            # applies back-pressure after registration instead of blocking intake.
            video_id = str(candidate.get("video_id") or "")[:80]
            watch_url = str(candidate.get("watch_url") or candidate.get("url")
                             or f"https://www.youtube.com/watch?v={video_id}")
            title = str(candidate.get("title") or video_id)[:240]
            videos_dir.mkdir(parents=True, exist_ok=True)
            _set_reference_import_item(job_id, video_id, {"title": title, "status": "downloading",
                                                         "watch_url": watch_url, "channel": candidate.get("channel_title") or candidate.get("uploader")})
            last_percent = [-1]
            def _progress(info: ProgressInfo, *, _video_id=video_id, _idx=idx):
                percent = int(info.percent or 0)
                if percent >= last_percent[0] + 10:
                    last_percent[0] = percent
                    _set_reference_import_item(job_id, _video_id, {"progress_percent": percent,
                                                                    "stage": info.stage})
                    _update_reference_job(job_id, {"progress_percent": round(((_idx - 1) + percent / 100) / len(candidates) * 100, 1)})
            try:
                existing_item = _read_reference_item(job_id, video_id) or {}
                existing_path = Path(str(existing_item.get("download_path") or "")) if existing_item.get("download_path") else None
                if not (existing_path and existing_path.is_file()):
                    # Recover a file written just before an interrupted worker was
                    # able to persist its final item status.
                    recovered = sorted(videos_dir.glob(f"*VID-{video_id.upper()}*")) if videos_dir.exists() else []
                    if not recovered and videos_dir.exists():
                        recovered = sorted(videos_dir.glob(f"reference_{video_id}.*"))
                    existing_path = recovered[0] if recovered else None
                if existing_path and existing_path.is_file():
                    final_path = existing_path.resolve(strict=True)
                    _set_reference_import_item(job_id, video_id, {"status": "resuming_existing_download",
                        "download_path": str(final_path), "resume_from_existing_file": True})
                else:
                    downloaded = downloader.download(watch_url, videos_dir, f"reference_{video_id}", 720, _progress, threading.Event())
                    final_path = Path(downloaded.path).resolve(strict=True)
                if not final_path.is_relative_to(job_root.resolve()):
                    raise ValueError("File training ditemukan di luar folder job; file eksternal tidak diubah atau dihapus.")
                if final_path.stat().st_size > _REFERENCE_IMPORT_MAX_BYTES:
                    raise ValueError("Video melebihi batas ukuran 1 GB per file.")
                features = _extract(final_path)
                try:
                    from ..services.ingestion_intelligence import inspect_video
                    ingestion = inspect_video(final_path)
                    media_metadata = dict(ingestion.get("media_metadata") or {})
                    visual_condition = dict(ingestion.get("visual_condition") or {})
                except Exception as meta_exc:
                    ingestion = {"ingestion_pipeline": {"metadata_enriched": False, "warning": str(meta_exc)[:220]}}
                    media_metadata = {"metadata_probe": "unavailable", "metadata_warning": str(meta_exc)[:220]}
                    visual_condition = dict(features.get("lighting") or {})
                lighting = dict(features.get("lighting") or visual_condition)
                date_token, time_token, event_identity = _training_event_datetime(candidate, media_metadata, job)
                standard_name = _training_standard_filename(str(job.get("location") or ""),
                    str(job.get("area") or ""), date_token, time_token,
                    str(lighting.get("condition") or "unknown"), video_id, final_path.suffix)
                standardized_path = videos_dir / standard_name
                if standardized_path.exists():
                    standardized_path = videos_dir / f"{Path(standard_name).stem}_{job_id[:6]}{Path(standard_name).suffix}"
                if final_path != standardized_path:
                    os.replace(final_path, standardized_path)
                    final_path = standardized_path
                try:
                    from ..services.video_fingerprint import compute_video_fingerprint, compare_fingerprints
                    fingerprint = compute_video_fingerprint(final_path)
                    prior_items = _existing_training_fingerprints(job_id, video_id)
                    duplicate_matches = []
                    for prior in prior_items:
                        comparison = compare_fingerprints(fingerprint, prior["fingerprint"])
                        if comparison.get("candidate"):
                            duplicate_matches.append({"job_id": prior.get("job_id"), "video_id": prior.get("video_id"),
                                                      "comparison": comparison})
                            if len(duplicate_matches) >= 5:
                                break
                except Exception as fingerprint_exc:
                    fingerprint = {"error": f"{type(fingerprint_exc).__name__}: {str(fingerprint_exc)[:180]}"}
                    duplicate_matches = []
                frame_dir = job_root / "frames" / _slug(video_id)
                frames = _extract_reference_frames(final_path, frame_dir)
                # The reference bank is an intake/source role, not a separate AI
                # engine. Register the exact same physical file in the shared media
                # media_library so AI Analysis and Transport Intelligence can use
                # the shared analysis tools. Training references are deliberately
                # excluded from Trimmer source_videos/batches and editing workflows.
                shared_registration = None
                shared_queue = None
                try:
                    from ..services import media_library_service, ai_analysis_queue
                    shared_registration = media_library_service.register_download(str(final_path), {
                        "source": "training_reference_bank", "source_manager_type": "source_manager",
                        "source_purpose": "training_reference_only", "trimmer_excluded": True,
                        "workflow_visibility": {"trimmer": False, "ai_analysis": True,
                                                "transport_intelligence": True, "training_studio": True},
                        "analysis_profile": "shared_transport_visual_analysis",
                        "source_video_id": video_id, "source_title_raw": title,
                        "source_label": normalized_label, "training_label": normalized_label,
                        "training_label_source": "youtube_title",
                        "reference_job_id": job_id, "reference_location": job.get("location"),
                        "reference_area": job.get("area"), "rights_confirmed": True,
                        "analysis_eligibility": {"eligible": True, "basis": "reference_bank_intake"},
                    })
                    ai_analysis_queue.discover_library(limit=1000)
                    shared_queue = ai_analysis_queue.get_item_for_path(str(final_path))
                    ai_analysis_queue.start_worker()
                except Exception as shared_exc:
                    log.warning("Referensi %s tersimpan tetapi antrean AI bersama perlu retry: %s", video_id, shared_exc)
                    shared_queue = {"status": "waiting_retry", "error": str(shared_exc)[:240]}
                _set_reference_import_item(job_id, video_id, {
                    "title": title, "original_title": title,
                    "label": normalized_label, "normalized_label": normalized_label,
                    "label_source": "youtube_title",
                    "channel": candidate.get("channel_title") or candidate.get("uploader"),
                    "status": "indexed_shared_pipeline", "review_status": "available_for_operator_review", "progress_percent": 100,
                    "download_path": str(final_path), "filename": final_path.name,
                    "standardized_filename": standard_name, "standardized_identity": standard_name.rsplit(".", 1)[0],
                    "naming_schema": "TRAIN_LOC_AREA_YYYYMMDD_HHMMSS_LIGHT_VID_v1",
                    "size_bytes": int(final_path.stat().st_size), "duration_seconds": features.get("duration_seconds"),
                    "media_metadata": media_metadata, "ingestion": ingestion,
                    "event_identity": event_identity, "lighting": lighting, "fingerprint": fingerprint,
                    "possible_duplicates": duplicate_matches,
                    "features_preview": {k: features.get(k) for k in ("sharpness_norm", "brightness", "contrast", "motion_smoothness", "temporal_continuity", "sample_count")},
                    "frames": frames, "frame_folder": str(frame_dir),
                    "shared_media_library_id": int(shared_registration.get("id") or 0) if isinstance(shared_registration, dict) and shared_registration.get("id") else None,
                    "trimmer_editing_import": {"status": "excluded_by_design", "editable": False},
                    "shared_ai_analysis": shared_queue or {"status": "queued"},
                    "shared_analysis_tools": ["shared_detector_registry", "OpenCV_visual_quality",
                                              "trained_shot_quality_pipeline", "AI_Analysis_queue",
                                              "Transport_Intelligence_catalog"],
                    "review_message": "Video tersimpan permanen pada jalur training. Analisis AI bersama dan Transport Intelligence tetap dapat memprosesnya; video tidak masuk Trimmer atau editing.",
                })
                successes += 1
            except Exception as exc:
                failure = f"{video_id}: {type(exc).__name__}: {str(exc)[:240]}"
                failures.append(failure)
                _set_reference_import_item(job_id, video_id, {"title": title, "status": "failed",
                                                               "error": failure, "progress_percent": 0})
            _update_reference_job(job_id, {"processed_items": completed_count + idx,
                                           "progress_percent": round((completed_count + idx) / max(1, total_candidates) * 100, 1),
                                           "stage": f"Ekstraksi frame {idx}/{len(candidates)}"})
        total_successes = completed_success_count + successes
        status = "completed" if total_successes and not failures else "partial" if total_successes else "completed" if completed_count and not failures else "failed"
        _update_reference_job(job_id, {"status": status, "stage": "Referensi tersimpan · analisis AI bersama berjalan otomatis" if total_successes else "Selesai dengan kegagalan",
                                       "success_count": total_successes, "failure_count": len(failures),
                                       "errors": failures[:50], "processed_items": completed_count + len(candidates), "progress_percent": 100,
                                       "message": (f"{total_successes} video dan frame tersimpan permanen serta masuk pipeline analisis AI bersama. Operator dapat mereview/merevisi; persetujuan tidak menghambat analisis. Training bobot neural tetap memerlukan label/anotasi berkualitas."
                                                   if total_successes else "Tidak ada video yang berhasil diimpor; cek metadata, izin akses, FFmpeg, dan koneksi." )})
    except Exception as exc:
        _update_reference_job(job_id, {"status": "failed", "stage": "Import gagal",
                                       "message": f"{type(exc).__name__}: {str(exc)[:500]}", "progress_percent": 100})


@router.get("/pipeline/status")
def training_pipeline_status():
    """Expose real model readiness and downstream integrations, not UI placeholders."""
    try:
        from ..services import ai_service, pretrained_visual_suite, video_temporal_suite
        detector = ai_service.detector_health_snapshot()
        visual = pretrained_visual_suite.suite_status(quick=True)
        temporal = video_temporal_suite.status(quick=True)
    except Exception as exc:
        detector, visual, temporal = ({"ready": False, "error": str(exc)[:240]},
                                      {"model_available": False}, {"available": False})
    try:
        from ..services.shot_quality_model import status as quality_status
        quality = quality_status()
    except Exception as exc:
        quality = {"available": False, "auto_cut_ready": False, "error": str(exc)[:240]}
    try:
        counts = _shot_quality_video_counts()
    except Exception:
        counts = {"good": 0, "bad": 0}
    try:
        reference_counts = {
            "jobs": int(db.scalar("SELECT COUNT(*) FROM training_reference_jobs") or 0),
            "queued": int(db.scalar("SELECT COUNT(*) FROM training_reference_jobs WHERE status IN ('queued','running','waiting_for_capacity')") or 0),
            "items": int(db.scalar("SELECT COUNT(*) FROM training_reference_items") or 0),
        }
    except Exception:
        reference_counts = {"jobs": 0, "queued": 0, "items": 0}
    try:
        from .routes_adobe import adobe_health
        adobe_status = adobe_health()
    except Exception as exc:
        adobe_status = {"premiere_plugin_online": False, "error": str(exc)[:180]}
    try:
        yolox_jobs_state = yolox_training_status()
        latest_yolox_job = (yolox_jobs_state.get("active_job") or
                            ((yolox_jobs_state.get("jobs") or [None])[0]))
    except Exception as exc:
        yolox_jobs_state, latest_yolox_job = {"running": False}, {"status": "status_unavailable", "error": str(exc)[:180]}
    technology_stack = [
        {"name": "Python + FastAPI", "status": "active", "role": "backend API and workers"},
        {"name": "React + Vite", "status": "active", "role": "multi-module frontend and build pipeline"},
        {"name": "TypeScript", "status": "configured_and_partially_used", "role": "type-check configuration; majority of module UI remains JSX/JavaScript"},
        {"name": "Tailwind CSS", "status": "installed_and_imported_in_downloader_styles", "role": "utility styling; other modules also use shared/custom CSS"},
        {"name": "SQLite", "status": "active", "role": "persistent jobs, models, annotations and application metadata"},
        {"name": "WebSocket", "status": "active_in_downloader", "role": "real-time batch snapshots"},
        {"name": "OpenCV + NumPy", "status": "active", "role": "frame decode, quality metrics, detection and tracking geometry"},
        {"name": "FFmpeg", "status": "active", "role": "trim, concat, re-encode, filters and post-render decode validation"},
        {"name": "yt-dlp", "status": "core_dependency_installed_by_startup", "role": "YouTube/public source discovery and download"},
        {"name": "Supervision / ByteTrack", "status": "conditional", "role": "tracking when supported runtime API is available; IoU fallback otherwise"},
        {"name": "PyTorch + TorchVision", "status": "isolated_cpu_runtime_bootstrap", "role": "MobileNet/S3D pretrained inference and CNN-GRU training"},
        {"name": "ONNX Runtime CPU", "status": "isolated_required_detector_runtime", "role": "Profile-selected RT-DETRv4-S primary / YOLOX-S fallback object detection and trained ONNX inference; CPUExecutionProvider with bounded thread count"},
        {"name": "Transformers", "status": "not_installed_or_routed", "role": "Qwen2.5-VL is not part of the current runtime"},
        {"name": "Ultralytics", "status": "optional_training_script_only", "role": "YOLO11n/YOLOv8n fine-tuning/export; not active in production inference by default"},
        {"name": "OpenTimelineIO", "status": "schema_writer_implemented", "role": "writes OTIO Timeline.1 interchange JSON; does not require Python OTIO package"},
        {"name": "Adobe Premiere UXP", "status": "plugin_online" if adobe_status.get("premiere_plugin_online") else "bridge_available_plugin_not_online",
         "role": "local file-queue bridge; requires UXP panel installed/open in Premiere"},
    ]
    module_integrations = {
        "dashboard": {"status": "implemented", "role": "system and activity summary"},
        "downloader": {"status": "implemented", "role": "persistent download queue, history and batch WebSocket"},
        "ai_analysis": {"status": "implemented_sampled_conditional_detector", "role": "duration-wide sampled object/quality analysis; object IDs are session-local and sparse-sampling estimates"},
        "ai_video_trimmer": {"status": "implemented_conditional_models", "role": "shared detector and OpenCV QA; optional pretrained context and validated trained shot-quality evidence"},
        "transport_intelligence": {"status": "implemented_with_conditional_metrics", "role": "shared detector and tracking; metric speed/flow/queue outputs require validated calibration and sampling confidence"},
        "video_compiler": {"status": "implemented", "role": "timeline preparation and FFmpeg export with post-render verification"},
        "source_management": {"status": "implemented", "role": "production monitoring sources and WhatsApp parser"},
        "adobe_premiere_uxp": {"status": "online" if adobe_status.get("premiere_plugin_online") else "bridge_available_waiting_for_panel",
                               "queue": adobe_status.get("queue", 0), "processing": adobe_status.get("processing", 0),
                               "last_heartbeat": adobe_status.get("plugin_last_seen")},
    }
    model_inventory = [
        {"id": "rtdetrv4_s_coco", "status": "active" if (detector.get("rtdetrv4_s") or {}).get("ready") else str((detector.get("rtdetrv4_s") or {}).get("state") or "waiting"),
         "role": "preferred COCO object detection; not drone-domain validated", "used_by": ["Trimmer", "AI Analysis", "Transport Intelligence"]},
        {"id": "yolox_s_coco", "status": "fallback_ready" if (detector.get("yolox_s") or {}).get("ready") else str((detector.get("yolox_s") or {}).get("state") or "waiting"),
         "role": "fallback object detection", "used_by": ["Trimmer", "AI Analysis", "Transport Intelligence"]},
        {"id": "registered_custom_yolox", "status": "active" if any(row.get("file_available") for row in detector.get("registered_custom_detectors", []) if isinstance(row, dict)) else "no_enabled_custom_model",
         "role": "fine-tuned object detection", "used_by": ["Trimmer", "AI Analysis", "Transport Intelligence"]},
        {"id": "mobilenet_v3_small", "status": "active" if visual.get("model_available") else str(visual.get("state") or "waiting"),
         "role": "generic ImageNet visual embedding/classification", "used_by": ["Trimmer"]},
        {"id": str(temporal.get("model_id") or "s3d_kinetics400"), "status": "active" if temporal.get("available") else str(temporal.get("state") or "waiting"),
         "role": "generic Kinetics temporal context", "used_by": ["Trimmer"]},
        {"id": "swin3d_t_kinetics400", "status": "active" if temporal.get("available") and temporal.get("model_id") == "swin3d_t_kinetics400" else "optional_not_selected_or_not_available",
         "role": "higher-compute temporal transformer alternative", "used_by": ["Trimmer"]},
        {"id": "cnn_gru_shot_quality", "status": "active" if quality.get("available") else "not_trained_or_runtime_missing",
         "role": "user-labelled temporal footage quality", "auto_cut_ready": bool(quality.get("auto_cut_ready")),
         "used_by": ["Trimmer", "AI Analysis", "Transport Intelligence"]},
        {"id": "nanodet_plus", "status": "optional_diagnostic_disabled_by_default" if not detector.get("nanodet_diagnostic_enabled") else "optional_diagnostic",
         "role": "legacy optional detector diagnostic", "used_by": []},
        {"id": "dfine_s", "status": "not_integrated", "role": "alternative detector", "used_by": []},
        {"id": "moondream", "status": "optional_ollama_connector_not_probed", "role": "local multimodal scene review; requires configured Ollama runtime", "used_by": ["Trimmer"]},
        {"id": "qwen2_5_vl", "status": "not_installed_or_routed", "role": "alternative VLM", "used_by": []},
        {"id": "yolo11n_yolov8n", "status": "training_scripts_only_not_production_runtime", "role": "alternative training families", "used_by": []},
    ]
    return {
        "model_inventory": model_inventory,
        "technology_stack": technology_stack,
        "module_integrations": module_integrations,
        "source_separation": {
            "training_reference": {"api": "/api/training/reference-imports", "storage": "training_reference_jobs/items + reference_bank/url_imports", "isolated_from_production_source_manager": True},
            "production_monitoring": {"api": "/api/sources", "storage": "Source Management / Downloader inventory", "isolated_from_training_reference_queue": True},
            "shared_component": "low_level_youtube_parser_and_downloader_only",
        },
        "training_reference": {**reference_counts, "worker_limit": 1, "review_required_before_reference_activation": False,
                               "trains_neural_weights": False, "approved_reference_requires_explicit_quality_label_for_cnn_gru": True,
                               "approved_reference_requires_approved_bounding_boxes_for_yolox": True,
                               "role": "persistent reference intake indexed into the same Trimmer/AI Analysis/Transport Intelligence pipeline; review is optional and never blocks inference"},
        "training_data_routes": {
            "reference_to_cnn_gru": {"api": "/api/training/reference-imports/{job_id}/items/{video_id}/shot-quality-label",
                                      "requires": ["approved_reference", "rights_confirmed", "explicit_good_or_bad_label"],
                                      "auto_training_threshold_per_class": 25},
            "reference_to_yolox": {"api": "/api/training/annotations", "requires": ["approved_frame_annotations", "dataset_version", "independent_source_split", "CUDA_for_auto_training"]},
            "unlabelled_reference_trains_weights": False,
        },
        "baseline_ml": {"status": "classical_cv_active_not_trained_ml", "is_trained_machine_learning": False,
                        "model_type": "classical_computer_vision_and_tracking_algorithms",
                        "components": ["OpenCV temporal/quality features", "IoUObjectTracker fallback", "ByteTrack when installed"],
                        "used_by": ["AI Analysis", "Transport Intelligence"],
                        "limitations": "Ini baseline computer vision, bukan model ML yang dilatih dari dataset pengguna. Tracking IDs bersifat lokal per video dan dapat terpecah saat oklusi, gerak kamera, atau sampling jarang."},
        "baseline_deep_learning": {"model": "RT-DETRv4-S COCO ONNX (YOLOX-S OpenCV Zoo fallback)",
                                   "status": "active" if bool((detector.get("rtdetrv4_s") or {}).get("ready") or (detector.get("yolox_s") or {}).get("ready")) else str((detector.get("rtdetrv4_s") or {}).get("state") or "bootstrapping"),
                                   "runtime": "RT-DETRv4-S on ONNX Runtime CPU; YOLOX-S OpenCV DNN fallback; no paid API/login",
                                   "automatic_install": "public checkpoint download + pinned SHA-256 + actual ONNX forward self-test",
                                   "used_by": ["Trimmer", "AI Analysis", "Transport Intelligence"]},
        "automatic_training_policy": {"shot_quality": "CNN-GRU training is queued automatically only after >=25 independent labelled videos in each good/bad class; model promotion requires held-out validation.",
                                      "object_detector": "YOLOX fine-tuning is queued only after reviewed bounding boxes, >=3 independent source videos and CUDA; promotion requires held-out precision/recall/mAP gates.",
                                      "unlabelled_youtube": "never treated as ground-truth labels; training-reference intake remains isolated until human review/annotation."},
        "detector": {"ready": bool(detector.get("ready")), "name": detector.get("model_name"),
                     "runtime": detector.get("active_runtime"), "rtdetrv4_s": detector.get("rtdetrv4_s"), "yolox_s": detector.get("yolox_s"),
                     "registered_custom_detectors": detector.get("registered_custom_detectors", []),
                     "shared_by": ["Trimmer", "AI Analysis", "Transport Intelligence"]},
        "pretrained_visual": {"ready": bool(visual.get("model_available")), "state": visual.get("state"),
                              "model": "MobileNetV3-Small/ImageNet-1K", "used_in": ["Trimmer candidate ranking"],
                              "role": "advisory generic visual embedding/classification"},
        "pretrained_temporal_context": {"ready": bool(temporal.get("available")), "state": temporal.get("state"),
                                         "model": temporal.get("model_id") or "S3D Kinetics-400", "used_in": ["Trimmer candidate ranking"],
                                         "role": "advisory action/context classification"},
        "trained_shot_quality": {"available": bool(quality.get("available")), "auto_cut_ready": bool(quality.get("auto_cut_ready")),
                                 "architecture": quality.get("architecture"), "source_counts": counts,
                                 "training_status": dict(_quality_training_state),
                                 "used_in": ["Trimmer candidate scoring", "AI Analysis quality pass", "Transport Intelligence quality validation"]},
        "yolox_finetuning": {"implemented": True, "requires_reviewed_bounding_box_annotations": True,
                             "requires_independent_source_splits": True, "requires_nvidia_cuda": True,
                             "auto_train_after_approved_dataset_version": True,
                             "auto_activate_after_heldout_metrics_pass": True,
                             "auto_activation_thresholds": {"test_images": 20, "precision_iou50_mean": 0.70,
                                 "recall_iou50_mean": 0.60, "mAP_50": 0.45, "mAP_50_95": 0.20},
                             "auto_train_from_unlabeled_youtube": False,
                             "running": bool(yolox_jobs_state.get("running")),
                             "latest_job": latest_yolox_job,
                             "reason": "Setelah operator menyetujui bounding box dan membuat versi dataset dari minimal tiga sumber video independen, training otomatis dijadwalkan jika GPU NVIDIA CUDA tersedia. Model hanya diaktifkan bila metrik test independen melewati seluruh ambang."},
        "integration_policy": {"trained_detector": "shared registry; used by all three downstream modules when enabled",
                               "trained_shot_quality": "advisory in AI Analysis/Transport; candidate evidence in Trimmer",
                               "source_video_modified": False, "synthetic_frames": False},
    }


@router.get("/reference-imports")
def list_reference_imports():
    with _REFERENCE_IMPORT_LOCK, _lock:
        jobs = [dict(x) for x in _reference_jobs() if isinstance(x, dict)]
    return {"jobs": jobs[-100:], "active_worker_limit": 1, "max_discovery_per_pass": 50000,
            "dataset_dir": str(_root() / "url_imports"),
            "note": "Pekerjaan dan setiap item video disimpan terpisah di SQLite. Maks. 0 berarti semua hasil publik dalam satu pass (batas pengaman 50.000); worker tetap mengunduh satu per satu."}


@router.post("/reference-imports")
def create_reference_import(body: ReferenceUrlImportBody):
    if not body.rights_confirmed:
        raise HTTPException(400, "Konfirmasi kepemilikan atau izin penggunaan video wajib diberikan.")
    try:
        from ..services import youtube_source_service
        normalized_url = youtube_source_service.normalize_youtube_url(body.source_url)
        scope, _, _ = youtube_source_service.classify_source(normalized_url, "auto")
    except Exception as exc:
        raise HTTPException(400, f"URL YouTube tidak valid: {str(exc)[:300]}")
    if scope not in {"video", "playlist", "channel", "streams"}:
        raise HTTPException(400, "Gunakan URL video, playlist, channel, atau tab Streams/live.")
    if youtube_source_service.is_training_placeholder_playlist_url(normalized_url):
        raise HTTPException(422, "URL playlist ini adalah placeholder PL1234567890, bukan playlist sungguhan. Ganti dengan URL publik yang valid; sistem tidak akan membuat pekerjaan gagal berulang.")
    # Idempotency: a repeated click/reload must not create another copy of the
    # same training job while a matching job is active or recently failed.
    with _REFERENCE_IMPORT_LOCK, _lock:
        _ensure_reference_import_db()
        rows = db.query("SELECT job_id,payload_json AS payload_text FROM training_reference_jobs ORDER BY created_at DESC LIMIT 500")
        for row in rows:
            try:
                prior = json.loads(row.get("payload_text") or "{}")
            except (TypeError, ValueError):
                continue
            same = (str(prior.get("source_url") or "") == normalized_url
                    and str(prior.get("location") or "").casefold() == body.location.strip().casefold()
                    and str(prior.get("area") or "").casefold() == body.area.strip().casefold())
            recent = False
            try:
                stamp = datetime.fromisoformat(str(prior.get("updated_at") or prior.get("created_at") or "").replace("Z", "+00:00"))
                recent = (datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds() < 86400
            except Exception:
                pass
            if same and str(prior.get("status")) in {"queued", "running", "waiting_for_capacity", "awaiting_operator_review"}:
                return {"job": prior, "duplicate": True,
                        "message": "URL training sudah tercatat; pekerjaan aktif/menunggu review digunakan agar tidak membuat antrean duplikat."}
            if same and str(prior.get("status")) == "failed" and recent and int(prior.get("retry_count") or 0) < 3:
                prior.update({"status": "queued", "stage": "Retry otomatis saat URL dimasukkan ulang",
                              "progress_percent": 0, "error": None,
                              "retry_count": int(prior.get("retry_count") or 0) + 1,
                              "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
                _persist_reference_job(prior)
                _REFERENCE_IMPORT_EXECUTOR.submit(_reference_import_worker, str(prior.get("job_id")))
                return {"job": prior, "duplicate": True, "retried": True,
                        "message": "Pekerjaan training gagal sebelumnya dimasukkan ulang ke antrean yang sama; riwayat duplikat tidak dibuat."}
    job_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    job = {"job_id": job_id, "source_purpose": "training_reference_only",
           "queue_name": "training_reference_imports", "source_url": normalized_url, "source_scope": scope,
           "location": body.location.strip(), "area": body.area.strip(), "notes": body.notes[:1000],
           "max_videos": int(body.max_videos), "status": "queued", "stage": "Menunggu worker prioritas rendah",
           "created_at": now, "updated_at": now, "progress_percent": 0, "items": [],
           "rights_confirmed": True, "rights_confirmed_at": now}
    with _REFERENCE_IMPORT_LOCK, _lock:
        _persist_reference_job(job)
    _REFERENCE_IMPORT_EXECUTOR.submit(_reference_import_worker, job_id)
    limit_label = "semua video publik yang ditemukan (maks. 50.000 per pass)" if int(body.max_videos) == 0 else f"maksimal {int(body.max_videos)} video"
    return {"job": job, "message": f"URL masuk antrean import referensi. Discovery, unduhan satu per satu ({limit_label}), ekstraksi frame dan review berjalan di worker prioritas rendah."}


@router.post("/reference-imports/{job_id}/retry")
def retry_reference_import(job_id: str):
    """Retry one failed training-only source without creating another history row."""
    with _REFERENCE_IMPORT_LOCK, _lock:
        job = _read_reference_job(job_id)
        if not job:
            raise HTTPException(404, "Pekerjaan training tidak ditemukan.")
        if str(job.get("status") or "") != "failed":
            raise HTTPException(409, "Hanya pekerjaan berstatus failed yang dapat dicoba ulang.")
        if int(job.get("retry_count") or 0) >= 3:
            raise HTTPException(429, "Batas tiga percobaan ulang tercapai. Periksa URL dan akses publik sumber terlebih dahulu.")
        from ..services import youtube_source_service
        if youtube_source_service.is_training_placeholder_playlist_url(str(job.get("source_url") or "")):
            raise HTTPException(422, "URL placeholder tidak dapat dicoba ulang. Ganti dengan URL YouTube publik yang sebenarnya.")
        db.execute("DELETE FROM training_reference_items WHERE job_id=?", (job_id,))
        job.update({"status": "queued", "stage": "Mengantre ulang discovery sumber training",
                    "progress_percent": 0, "success_count": 0, "failure_count": 0,
                    "error": None, "retry_count": int(job.get("retry_count") or 0) + 1,
                    "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        _persist_reference_job(job)
    _REFERENCE_IMPORT_EXECUTOR.submit(_reference_import_worker, job_id)
    return {"job": job, "message": "Pekerjaan yang sama dimasukkan ulang tanpa membuat riwayat duplikat."}


@router.get("/reference-imports/{job_id}/items")
def list_reference_import_items(job_id: str, offset: int = 0, limit: int = 200):
    if offset < 0 or limit < 1 or limit > 1000:
        raise HTTPException(400, "Offset/limit item tidak valid.")
    job = _read_reference_job(job_id)
    if not job:
        raise HTTPException(404, "Pekerjaan training tidak ditemukan.")
    total = int(db.scalar("SELECT COUNT(*) FROM training_reference_items WHERE job_id=?", (job_id,)) or 0)
    rows = db.query("SELECT payload_json AS payload_text FROM training_reference_items WHERE job_id=? ORDER BY rowid LIMIT ? OFFSET ?",
                    (job_id, limit, offset))
    items = []
    for row in rows:
        try:
            items.append(json.loads(row.get("payload_text") or "{}"))
        except (TypeError, ValueError):
            continue
    return {"job_id": job_id, "items": items, "offset": offset, "limit": limit,
            "total": total, "has_more": offset + len(items) < total}


@router.get("/reference-imports/{job_id}/frames/{video_id}/{filename}")
def get_reference_import_frame(job_id: str, video_id: str, filename: str):
    if Path(filename).name != filename or Path(video_id).name != video_id:
        raise HTTPException(400, "Path frame tidak valid.")
    target = (_root() / "url_imports" / job_id / "frames" / _slug(video_id) / filename)
    root = (_root() / "url_imports").resolve()
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        raise HTTPException(404, "Frame belum tersedia.")
    if not resolved.is_relative_to(root) or not resolved.is_file() or resolved.suffix.lower() not in {".jpg", ".jpeg"}:
        raise HTTPException(404, "Frame tidak ditemukan.")
    return FileResponse(str(resolved), media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


@router.post("/reference-imports/{job_id}/items/{video_id}/review")
def review_reference_import_item(job_id: str, video_id: str, body: ReferenceImportReviewBody):
    with _REFERENCE_IMPORT_LOCK, _lock:
        data = _read()
        job = _read_reference_job(job_id)
        item = _read_reference_item(job_id, video_id)
        if not job or not item:
            raise HTTPException(404, "Pekerjaan atau video referensi tidak ditemukan.")
        if item.get("status") not in {"indexed_shared_pipeline", "needs_operator_review", "rejected_by_operator", "approved_reference"}:
            raise HTTPException(409, "Video belum siap untuk direview.")
        if not body.accept:
            item.update({"status": "rejected_by_operator", "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            _set_reference_import_item(job_id, video_id, item)
            return {"accepted": False, "message": "Video ditolak operator; tidak masuk referensi aktif."}
        video_path = Path(item.get("download_path") or "").resolve(strict=False)
        import_root = (_root() / "url_imports" / job_id).resolve()
        if not video_path.is_file() or not video_path.is_relative_to(import_root):
            raise HTTPException(404, "File sumber tidak ditemukan atau berada di luar folder referensi.")
        location = (body.location or job.get("location") or "").strip()
        area = (body.area if body.area is not None else job.get("area") or "").strip()
        if not location:
            raise HTTPException(400, "Lokasi induk wajib diisi saat menyetujui referensi.")
        notes = body.notes.strip() or str(job.get("notes") or "")
        features = _extract(video_path)
        digest_hash = hashlib.sha256()
        with video_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest_hash.update(chunk)
        digest = digest_hash.hexdigest()
        existing_id = data.get("hashes", {}).get(digest)
        existing = next((x for x in data.get("examples", []) if x.get("id") == existing_id), None)
        if not existing:
            ref = {"id": uuid.uuid4().hex, "sha256": digest, "filename": video_path.name,
                   "path": str(video_path), "location": location, "area": area,
                   "reference_location": f"{location} - {area}" if area else location,
                   "location_slug": _slug(f"{location} {area}"), "example_type": "place",
                   "reference_source": "youtube_url_operator_approved", "reference_weight": 1.0,
                   "notes": notes[:1000], "size_bytes": video_path.stat().st_size,
                   "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "feature_version": 1, "features": features,
                   "frame_paths": [str((_root() / "url_imports" / job_id / "frames" / _slug(video_id) / f.get("filename", "")).resolve())
                                   for f in item.get("frames", [])]}
            data.setdefault("examples", []).append(ref)
            data.setdefault("hashes", {})[digest] = ref["id"]
        item.update({"status": "approved_reference", "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     "review_location": location, "review_area": area, "review_notes": notes,
                     "active_reference_id": existing.get("id") if existing else ref["id"]})
        _write(data)
        _set_reference_import_item(job_id, video_id, item)
    return {"accepted": True, "reference_id": item.get("active_reference_id"),
            "message": "Referensi video disetujui dan masuk bank fitur lokasi. Bobot model neural tidak berubah; frame referensi tersimpan dan dapat dipakai untuk evaluasi lokal."}


@router.post("/reference-imports/{job_id}/items/{video_id}/shot-quality-label")
def label_reference_for_shot_quality(job_id: str, video_id: str, body: ReferenceShotQualityLabelBody):
    """Explicitly promote an approved training-reference video into the CNN-GRU dataset.

    Approval as a location reference is not a quality label. A second explicit
    operator action is required so an unlabelled YouTube item never becomes
    neural-training ground truth by accident.
    """
    job = _read_reference_job(job_id)
    item = _read_reference_item(job_id, video_id)
    if not job or not item:
        raise HTTPException(404, "Pekerjaan atau video referensi tidak ditemukan.")
    if item.get("status") != "approved_reference":
        raise HTTPException(409, "Setujui video sebagai referensi terlebih dahulu.")
    if not job.get("rights_confirmed"):
        raise HTTPException(403, "Konfirmasi hak penggunaan sumber tidak tersedia.")
    if body.label == "bad" and body.reason not in SHOT_BAD_REASONS:
        raise HTTPException(400, "Alasan label buruk tidak valid.")
    source = Path(str(item.get("download_path") or "")).resolve(strict=False)
    import_root = (_root() / "url_imports" / job_id).resolve()
    if not source.is_file() or not source.is_relative_to(import_root):
        raise HTTPException(404, "File video referensi tidak ditemukan atau berada di luar folder training.")
    if source.suffix.lower() not in SHOT_VIDEO_EXT:
        raise HTTPException(415, "Training CNN-GRU hanya menerima video; gambar tetap menjadi referensi visual.")
    try:
        sha = hashlib.sha256()
        with source.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                sha.update(chunk)
        digest = sha.hexdigest()
        with _quality_training_lock:
            rows = _shot_quality_rows()
            existing = next((row for row in rows if row.get("sha256") == digest), None)
            if existing:
                existing.update({"label": body.label, "reason": body.reason if body.label == "bad" else "good_reference",
                                  "point": str(job.get("location") or "")[:160],
                                  "notes": body.notes[:1000],
                                  "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                  "source_reference_job_id": job_id, "source_reference_video_id": video_id})
                _write_shot_quality_rows(rows)
                target = Path(str(existing.get("path") or source))
            else:
                root = _shot_quality_root() / body.label / (body.reason if body.label == "bad" else "good_reference")
                root.mkdir(parents=True, exist_ok=True)
                safe_name = re.sub(r"[^\w.-]+", "_", source.name, flags=re.UNICODE)[:120]
                target = root / f"{digest[:12]}_{safe_name}"
                if not target.exists():
                    shutil.copy2(source, target)
                cap = cv2.VideoCapture(str(target))
                valid = cap.isOpened() and cap.get(cv2.CAP_PROP_FRAME_COUNT) > 0
                cap.release()
                if not valid:
                    target.unlink(missing_ok=True)
                    raise HTTPException(422, "Video tidak dapat dibaca untuk dataset kualitas.")
                rows.append({"id": uuid.uuid4().hex, "sha256": digest, "filename": target.name,
                             "path": str(target.resolve()), "label": body.label,
                             "reason": body.reason if body.label == "bad" else "good_reference",
                             "point": str(job.get("location") or "")[:160], "notes": body.notes[:1000],
                             "media_type": "video", "size_bytes": target.stat().st_size,
                             "source_reference_job_id": job_id, "source_reference_video_id": video_id,
                             "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
                _write_shot_quality_rows(rows)
        counts = _shot_quality_video_counts()
        auto_scheduled = False
        if min(counts.values()) >= 25:
            prior_path = paths.models / "shot_quality_auto_training.json"
            try:
                prior_counts = json.loads(prior_path.read_text(encoding="utf-8")).get("trained_counts", {})
            except Exception:
                prior_counts = {}
            due = (not prior_counts or min(counts.get(k, 0) - int(prior_counts.get(k, 0) or 0)
                                           for k in ("good", "bad")) >= 10)
            if due:
                auto_scheduled = _schedule_shot_quality_training(ShotQualityTrainRequest(
                    epochs=8, batch_size=1, sequence_length=8, architecture="cnn_gru", device="auto", allow_cpu=True
                ), automatic=True)
        _set_reference_import_item(job_id, video_id, {
            "shot_quality_label": body.label, "shot_quality_labelled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "shot_quality_dataset_path": str(target), "shot_quality_training_status": "queued" if auto_scheduled else "collected"})
        return {"accepted": True, "label": body.label, "counts": counts,
                "auto_training_scheduled": auto_scheduled,
                "message": ("Video training referensi diberi label dan dijadwalkan untuk CNN-GRU." if auto_scheduled else
                            "Video training referensi berhasil masuk dataset CNN-GRU setelah label eksplisit. Training otomatis dimulai setelah 25 video independen per kelas; sebelumnya data dikumpulkan.")}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Promosi video ke dataset kualitas gagal: {type(exc).__name__}: {str(exc)[:300]}") from exc


@router.on_event("startup")
def resume_reference_import_jobs():
    """Clean known synthetic URL fixtures, then resume real training-only imports."""
    with _REFERENCE_IMPORT_LOCK, _lock:
        resumable = []
        _ensure_reference_import_db()
        # Exact known demo playlist only. User-created real source jobs are retained.
        placeholders = db.query("SELECT job_id FROM training_reference_jobs WHERE payload_json LIKE ?", ("%PL1234567890%",))
        for placeholder in placeholders:
            placeholder_id = str(placeholder.get("job_id") or "")
            if placeholder_id:
                db.execute("DELETE FROM training_reference_items WHERE job_id=?", (placeholder_id,))
                db.execute("DELETE FROM training_reference_jobs WHERE job_id=?", (placeholder_id,))
        rows = db.query("SELECT job_id,payload_json AS payload_text FROM training_reference_jobs WHERE status IN ('queued','running','waiting_for_capacity')")
        for row in rows:
            try:
                job = json.loads(row.get("payload_text") or "{}")
            except (TypeError, ValueError):
                continue
            job["status"] = "queued"
            job["stage"] = "Melanjutkan setelah restart"
            job["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            _persist_reference_job(job)
            resumable.append(str(job.get("job_id")))
    for job_id in resumable:
        _REFERENCE_IMPORT_EXECUTOR.submit(_reference_import_worker, job_id)
    # Resume automatic shot-quality fine-tuning after restart only when there is
    # enough independently sourced labelled video and a newer dataset revision.
    try:
        counts = _shot_quality_video_counts()
        prior_path = paths.models / "shot_quality_auto_training.json"
        try: prior_counts = json.loads(prior_path.read_text(encoding="utf-8")).get("trained_counts", {})
        except Exception: prior_counts = {}
        due = (not prior_counts or min(counts.get(k, 0) - int(prior_counts.get(k, 0) or 0) for k in ("good", "bad")) >= 10)
        if min(counts.values()) >= 25 and due:
            _schedule_shot_quality_training(ShotQualityTrainRequest(
                epochs=8, batch_size=1, sequence_length=8, architecture="cnn_gru", device="auto", allow_cpu=True
            ), automatic=True)
    except Exception as exc:
        log.warning("Auto-training shot-quality tidak dijadwalkan saat startup: %s", exc)
    try:
        ready, _reason = _cuda_training_available()
        if ready:
            for version in _read_dataset_versions().get("versions", []):
                if version.get("auto_training_status") in {"waiting_for_cuda", "queued_behind_active_job"} and int(version.get("source_video_count") or 0) >= 3:
                    _schedule_yolox_auto_training(str(version.get("version_id") or ""))
    except Exception as exc:
        log.warning("Resume auto-training YOLOX tidak dijadwalkan: %s", exc)

def _shot_quality_root() -> Path:
    root = paths.models / "shot_quality_dataset"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _shot_quality_manifest() -> Path:
    return _shot_quality_root() / "index.jsonl"


def _shot_quality_rows() -> list[dict]:
    p = _shot_quality_manifest()
    if not p.is_file(): return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try: item = json.loads(line)
        except ValueError: continue
        if isinstance(item, dict) and item.get("label") in {"good", "bad"}:
            rows.append(item)
    return rows


def _write_shot_quality_rows(rows: list[dict]) -> None:
    p = _shot_quality_manifest()
    tmp = p.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + ("\n" if rows else ""), encoding="utf-8")
    os.replace(tmp, p)


@router.get("/shot-quality")
def shot_quality_summary():
    rows = _shot_quality_rows()
    existing = [x for x in rows if Path(x.get("path", "")).is_file()]
    video_exts = SHOT_VIDEO_EXT
    videos = [x for x in existing if Path(x.get("path", "")).suffix.lower() in video_exts]
    stills = [x for x in existing if Path(x.get("path", "")).suffix.lower() in SHOT_IMAGE_EXT]
    good = sum(1 for x in videos if x.get("label") == "good")
    bad = sum(1 for x in videos if x.get("label") == "bad")
    image_good = sum(1 for x in stills if x.get("label") == "good")
    image_bad = sum(1 for x in stills if x.get("label") == "bad")
    by_reason = {}
    for row in videos:
        if row.get("label") == "bad":
            key = row.get("reason", "other")
            by_reason[key] = by_reason.get(key, 0) + 1
    try:
        from ..services.shot_quality_model import status as model_status
        model = model_status()
    except Exception as exc:
        model = {"available": False, "message": str(exc)[:200]}
    architectures = [
        {"id": "cnn_gru", "label": "CNN–GRU (disarankan, lebih ringan)"},
        {"id": "lrcn_lstm", "label": "LRCN / CNN–LSTM"},
        {"id": "convlstm", "label": "ConvLSTM (spatial-temporal)"},
        {"id": "cnn3d_gru", "label": "3D CNN + GRU"},
        {"id": "cnn_transformer", "label": "CNN–Transformer (lebih berat)"},
    ]
    return {"good": good, "bad": bad, "total": good + bad,
            "video_examples": good + bad, "image_examples": len(stills),
            "image_good": image_good, "image_bad": image_bad,
            "by_reason": by_reason, "architectures": architectures,
            "sequence_length_default": 8,
            "dataset_dir": str(_shot_quality_root()), "manifest": str(_shot_quality_manifest()),
            "minimum_per_class": 10, "recommended_per_class": 30, "model": model}


@router.post("/shot-quality/examples")
async def upload_shot_quality_example(file: UploadFile = File(...), label: str = Form(...),
                                      reason: str = Form("good_reference"), point: str = Form(""),
                                      notes: str = Form("")):
    label = label.strip().lower()
    reason = reason.strip().lower()
    if label not in {"good", "bad"}:
        raise HTTPException(400, "Label harus Baik (good) atau Buruk (bad).")
    if label == "bad" and reason not in SHOT_BAD_REASONS:
        raise HTTPException(400, "Alasan footage buruk tidak valid.")
    if label == "good": reason = "good_reference"
    ext = Path(file.filename or "").suffix.lower()
    if ext not in SHOT_IMAGE_EXT | SHOT_VIDEO_EXT:
        raise HTTPException(415, "Gunakan gambar JPG/PNG/WEBP atau video MP4/MOV/MKV/AVI.")
    root = _shot_quality_root()
    tmp = root / f".upload_{uuid.uuid4().hex}.tmp"
    digest = hashlib.sha256(); size = 0
    try:
        with tmp.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk: break
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(413, "Maksimum ukuran satu contoh 512 MB.")
                digest.update(chunk); out.write(chunk)
        if not size: raise HTTPException(400, "File kosong.")
        sha = digest.hexdigest()
        with _quality_training_lock:
            rows = _shot_quality_rows()
            existing = next((x for x in rows if x.get("sha256") == sha), None)
            if existing:
                existing.update({"label": label, "reason": reason, "point": point[:160],
                                 "notes": notes[:1000], "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
                _write_shot_quality_rows(rows)
                tmp.unlink(missing_ok=True)
                return {"duplicate": True, "relabeled": True, "message": "Contoh identik ditemukan; labelnya diperbarui.",
                        "summary": shot_quality_summary()}
            safe_name = re.sub(r"[^\w.-]+", "_", Path(file.filename or "drone_sample").name, flags=re.UNICODE)[:120]
            folder = root / label / reason
            folder.mkdir(parents=True, exist_ok=True)
            final = folder / f"{sha[:12]}_{safe_name}"
            os.replace(tmp, final)
            # Validate decodability before adding it to the training manifest.
            if ext in SHOT_IMAGE_EXT:
                image = cv2.imread(str(final))
                valid = image is not None and image.size > 0
            else:
                cap = cv2.VideoCapture(str(final))
                valid = cap.isOpened() and cap.get(cv2.CAP_PROP_FRAME_COUNT) > 0
                cap.release()
            if not valid:
                final.unlink(missing_ok=True)
                raise HTTPException(422, "Media tidak dapat dibaca oleh OpenCV/FFmpeg.")
            row = {"id": uuid.uuid4().hex, "sha256": sha, "filename": final.name,
                   "path": str(final.resolve()), "label": label, "reason": reason,
                   "point": point[:160], "notes": notes[:1000], "media_type": "image" if ext in SHOT_IMAGE_EXT else "video",
                   "size_bytes": size, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            rows.append(row); _write_shot_quality_rows(rows)
        counts = _shot_quality_video_counts()
        auto_scheduled = False
        # Automatic fine-tuning starts only with >=25 independent video sources
        # per class; a new run requires at least 10 additional sources per class.
        if min(counts.values()) >= 25:
            prior_path = paths.models / "shot_quality_auto_training.json"
            try: prior_counts = json.loads(prior_path.read_text(encoding="utf-8")).get("trained_counts", {})
            except Exception: prior_counts = {}
            due = (not prior_counts or min(counts.get(k, 0) - int(prior_counts.get(k, 0) or 0) for k in ("good", "bad")) >= 10)
            if due:
                auto_scheduled = _schedule_shot_quality_training(ShotQualityTrainRequest(
                    epochs=8, batch_size=1, sequence_length=8, architecture="cnn_gru", device="auto", allow_cpu=True
                ), automatic=True)
        return {"duplicate": False, "message": "Contoh kualitas tersimpan ke dataset fine-tuning.",
                "example": {k:v for k,v in row.items() if k != "path"}, "summary": shot_quality_summary(),
                "auto_training_scheduled": auto_scheduled,
                "auto_training_note": "Training otomatis dijadwalkan setelah minimal 25 video independen per label tersedia." if auto_scheduled else None}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Contoh gagal disimpan: {exc}")
    finally:
        tmp.unlink(missing_ok=True)
        await file.close()


def _shot_quality_training_site() -> Path:
    path = resolve_storage_layout().torch_training
    os.environ.setdefault("DVP_TRAINING_SITE", str(path))
    return path


def _shot_quality_video_counts() -> dict[str, int]:
    rows = [row for row in _shot_quality_rows()
            if row.get("media_type") == "video" and Path(str(row.get("path") or "")).is_file()]
    return {label: len({str(row.get("sha256") or row.get("id") or row.get("path"))
                       for row in rows if row.get("label") == label})
            for label in ("good", "bad")}


def _quality_training_status_path() -> Path:
    return paths.models / "shot_quality_training_status.json"


def _quality_training_progress_path() -> Path:
    return paths.models / "shot_quality_training_progress.json"


def _quality_training_checkpoint_path() -> Path:
    return paths.models / "shot_quality_training_state.pt"


def _shot_quality_training_config(body: ShotQualityTrainRequest) -> dict:
    return {
        "epochs": int(body.epochs), "batch_size": int(body.batch_size),
        "sequence_length": int(body.sequence_length), "architecture": str(body.architecture),
        "device": str(body.device), "allow_cpu": bool(body.allow_cpu),
    }


def _persist_quality_training_state() -> None:
    """Atomically persist progress/metrics/config so UI state survives restarts."""
    try:
        paths.models.mkdir(parents=True, exist_ok=True)
        with _quality_training_lock:
            payload = dict(_quality_training_state)
        path = _quality_training_status_path()
        temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        log.exception("Gagal menyimpan status training temporal secara persisten")


def _training_pid_alive(pid: Any) -> bool:
    try:
        value = int(pid or 0)
        if value <= 0:
            return False
        os.kill(value, 0)
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False


def _refresh_quality_training_progress(log_path: Path) -> None:
    """Merge the trainer's last durable epoch metrics into the UI status snapshot."""
    progress_path = _quality_training_progress_path()
    progress = {}
    try:
        if progress_path.is_file():
            loaded = json.loads(progress_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                progress = loaded
    except (OSError, ValueError, TypeError):
        progress = {}
    if progress:
        total = max(1, int(progress.get("total_epochs") or 1))
        epoch = max(0, int(progress.get("completed_epoch") or 0))
        _quality_training_state.update({
            "current_epoch": epoch, "total_epochs": total,
            "best_epoch": progress.get("best_epoch"), "best_f1": progress.get("best_f1"),
            "latest_metrics": progress.get("best_metrics"),
            "checkpoint_path": progress.get("checkpoint_path") or str(_quality_training_checkpoint_path()),
            "dataset_fingerprint": progress.get("dataset_fingerprint"),
            "progress_percent": (100 if progress.get("status") == "completed"
                                 else min(94, 25 + round(65 * epoch / total))),
            "stage": (f"CNN-GRU epoch {epoch}/{total}" if progress.get("status") != "completed"
                      else "Ekspor model dan validasi checkpoint selesai"),
        })
        if progress.get("status") == "completed":
            _quality_training_state.update({
                "status": "completed", "trainer_status": "completed",
                "stage": "Trainer selesai; model dan checkpoint tersimpan.",
                "progress_percent": 100,
                "finished_at": progress.get("updated_at") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "model_checkpoint_path": progress.get("model_path"),
            })
        return
    try:
        if log_path.is_file():
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in reversed(lines[-100:]):
                match = re.search(r"Epoch\s+(\d+)/(\d+)\s+loss=([0-9.]+)\s+val_acc=([0-9.]+).*?f1_good=([0-9.]+)", line)
                if match:
                    epoch, total = int(match.group(1)), max(1, int(match.group(2)))
                    _quality_training_state.update({
                        "current_epoch": epoch, "total_epochs": total,
                        "latest_metrics": {"loss": float(match.group(3)), "accuracy": float(match.group(4)),
                                           "f1_good": float(match.group(5))},
                        "progress_percent": min(94, 25 + round(65 * epoch / total)),
                        "stage": f"CNN-GRU epoch {epoch}/{total}",
                    })
                    break
    except OSError:
        pass


def _shot_quality_training_worker(body: ShotQualityTrainRequest, *, automatic: bool = False,
                                  resume: bool = False) -> None:
    global _quality_training_process, _quality_training_state
    log_path = paths.models / "shot_quality_training.log"
    status_path = _quality_training_status_path()
    config = _shot_quality_training_config(body)
    try:
        paths.models.mkdir(parents=True, exist_ok=True)
        _quality_training_state.update({
            "status": "waiting_runtime", "stage": "Menyiapkan runtime PyTorch/TorchVision CPU",
            "progress_percent": 2, "automatic": automatic, "resume_requested": resume,
            "training_config": config, "checkpoint_path": str(_quality_training_checkpoint_path()),
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        _persist_quality_training_state()
        from ..services import pretrained_visual_suite
        requested_runtime = pretrained_visual_suite.start_auto_install()
        if requested_runtime.get("state") == "deferred_resource":
            _quality_training_state.update({"status": "deferred_resource", "stage": "Training ditunda · resource belum cukup",
                "progress_percent": 0, "message": requested_runtime.get("message"),
                "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "automatic": automatic})
            return
        deadline = time.time() + 2400
        while time.time() < deadline:
            runtime = pretrained_visual_suite.suite_status()
            if runtime.get("torch_installed"):
                break
            state = str((runtime.get("auto_install") or {}).get("state") or runtime.get("state") or "")
            if state == "deferred_resource":
                _quality_training_state.update({"status": "deferred_resource", "stage": "Training ditunda · resource belum cukup",
                    "progress_percent": 0, "message": (runtime.get("auto_install") or {}).get("error") or runtime.get("message"),
                    "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "automatic": automatic})
                return
            if state == "failed_fallback_active":
                raise RuntimeError(str((runtime.get("auto_install") or {}).get("error") or runtime.get("message") or "Runtime PyTorch gagal dipasang."))
            _persist_quality_training_state()
            time.sleep(4)
        else:
            raise TimeoutError("Menunggu instalasi runtime PyTorch/TorchVision lebih dari 40 menit.")

        # Keep export/inference dependencies in a separate short-path target so
        # the core backend environment is not replaced or destabilized.
        training_site = _shot_quality_training_site()
        training_stage = training_site.with_name(training_site.name + "-staging")
        training_backup = training_site.with_name(training_site.name + "-previous")
        runtime_ready = (training_site / "onnxruntime").is_dir() and (training_site / "onnx").is_dir() and (training_site / "onnxscript").is_dir()
        torch_site = str(pretrained_visual_suite._torch_site_dir())
        env = os.environ.copy()
        env["DVP_TORCH_SITE"] = torch_site
        env["DVP_TRAINING_SITE"] = str(training_site)
        env["TORCH_HOME"] = str(pretrained_visual_suite._torch_cache_dir())
        env["PYTHONPATH"] = os.pathsep.join([str(training_site), torch_site, env.get("PYTHONPATH", "")]).strip(os.pathsep)
        if not runtime_ready:
            shutil.rmtree(training_stage, ignore_errors=True)
            training_stage.mkdir(parents=True, exist_ok=True)
            _quality_training_state.update({"status": "installing_dependencies", "stage": "Memasang runtime inferensi (hanya karena belum tersedia)", "progress_percent": 12})
            _persist_quality_training_state()
            install = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                                      "--retries", "5", "--timeout", "60", "--target", str(training_stage),
                                      "--no-deps", "numpy==1.26.4", "onnx>=1.15,<2", "onnxscript>=0.3", "onnxruntime>=1.20",
                                      "protobuf>=4.25", "flatbuffers>=23.5", "packaging>=23", "ml_dtypes>=0.3",
                                      "sympy>=1.13", "coloredlogs>=15", "humanfriendly>=10"],
                                     capture_output=True, text=True, timeout=1800, check=False, env=env)
            with log_path.open("a", encoding="utf-8") as log_file:
                log_file.write("\n[Training runtime dependencies]\n" + (install.stdout or "") + "\n" + (install.stderr or ""))
            if install.returncode != 0:
                shutil.rmtree(training_stage, ignore_errors=True)
                raise RuntimeError("Pemasangan onnx/onnxscript/onnxruntime gagal: " + ((install.stderr or install.stdout or "")[-1200:]))
            try:
                if training_site.exists(): os.replace(training_site, training_backup)
                os.replace(training_stage, training_site)
                shutil.rmtree(training_backup, ignore_errors=True)
            except Exception:
                if training_site.exists(): shutil.rmtree(training_site, ignore_errors=True)
                if training_backup.exists(): os.replace(training_backup, training_site)
                raise
        else:
            _quality_training_state.update({"status": "runtime_reused", "stage": "Runtime ML/DL terpasang; menggunakan instalasi persisten", "progress_percent": 18})
            _persist_quality_training_state()

        from ..core.uaip import admission
        _quality_training_state.update({"status": "waiting_capacity",
            "stage": "Menunggu antrean produksi kosong dan headroom CPU/RAM",
            "progress_percent": max(20, int(_quality_training_state.get("progress_percent") or 0))})
        _persist_quality_training_state()
        script = ROOT_DIR / "training" / "shot_quality" / "train_export.py"
        command = [sys.executable, str(script), "--dataset-dir", str(_shot_quality_root()),
                   "--output-dir", str(paths.models), "--epochs", str(body.epochs),
                   "--batch-size", str(body.batch_size), "--sequence-length", str(body.sequence_length),
                   "--architecture", body.architecture, "--device", body.device]
        if body.allow_cpu:
            command.append("--allow-cpu")
        if resume:
            command.append("--resume")
        env["OMP_NUM_THREADS"] = "2"
        env["MKL_NUM_THREADS"] = "2"
        env["OPENBLAS_NUM_THREADS"] = "1"
        env["NUMEXPR_NUM_THREADS"] = "2"
        return_code = None
        last_capacity_reason = "Menunggu slot produksi selesai."
        capacity_deadline = time.time() + 1800
        while time.time() < capacity_deadline:
            if _analysis_is_busy():
                last_capacity_reason = "Menunggu analisis/Compiler produksi selesai."
                _quality_training_state.update({"status": "waiting_capacity", "stage": last_capacity_reason,
                                                "progress_percent": max(20, int(_quality_training_state.get("progress_percent") or 0)),
                                                "capacity_reason": last_capacity_reason})
                _persist_quality_training_state()
                time.sleep(5)
                continue
            with admission.maintenance_slot(wait_seconds=0) as admitted:
                if not admitted:
                    last_capacity_reason = "Slot lokal masih digunakan atau ada pekerjaan produksi yang menunggu."
                else:
                    allowed, last_capacity_reason = _shot_quality_training_resource_gate(
                        admission.resource_snapshot(force=True))
                    if allowed and not _analysis_is_busy():
                        _quality_training_state.update({"status": "training",
                            "stage": "Melanjutkan checkpoint temporal" if resume else "Fine-tuning CNN-GRU temporal · slot eksklusif resource",
                            "progress_percent": max(25, int(_quality_training_state.get("progress_percent") or 0)),
                            "capacity_reason": last_capacity_reason})
                        _persist_quality_training_state()
                        with log_path.open("a", encoding="utf-8") as log_file:
                            _quality_training_process = subprocess.Popen(command, cwd=str(ROOT_DIR), env=env,
                                stdout=log_file, stderr=subprocess.STDOUT,
                                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0))
                            _quality_training_state.update({"pid": _quality_training_process.pid})
                            _persist_quality_training_state()
                            while True:
                                return_code = _quality_training_process.poll()
                                _refresh_quality_training_progress(log_path)
                                _persist_quality_training_state()
                                if return_code is not None:
                                    break
                                time.sleep(2)
                        break
            _quality_training_state.update({"status": "waiting_capacity",
                "stage": "Training ditahan agar tidak mengganggu produksi",
                "progress_percent": max(20, int(_quality_training_state.get("progress_percent") or 0)),
                "capacity_reason": last_capacity_reason})
            _persist_quality_training_state()
            time.sleep(10)
        if return_code is None:
            _quality_training_state.update({"status": "deferred_resource",
                "stage": "Training ditunda · slot/headroom belum aman", "progress_percent": 0,
                "message": last_capacity_reason,
                "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "automatic": automatic})
            return
        if return_code != 0:
            raise RuntimeError(f"Trainer berhenti dengan exit code {return_code}. Periksa log training/checkpoint.")
        from ..services.shot_quality_model import status as model_status
        model = model_status()
        counts = _shot_quality_video_counts()
        if automatic:
            (paths.models / "shot_quality_auto_training.json").write_text(json.dumps({
                "trained_counts": counts, "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds")
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        _quality_training_state.update({"status": "completed" if model.get("auto_cut_ready") else "completed_review_only",
            "stage": "Training selesai; hasil dan checkpoint persisten tersimpan", "progress_percent": 100,
            "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": model,
            "source_counts": counts, "automatic": automatic,
            "checkpoint_path": str(_quality_training_checkpoint_path()),
            "model_checkpoint_path": str(paths.models / "shot_quality_temporal_checkpoint.pt"),
            "training_config": config})
    except Exception as exc:
        _quality_training_state.update({"status": "failed", "stage": "Training gagal", "progress_percent": 100,
            "error": f"{type(exc).__name__}: {str(exc)[:1000]}",
            "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "automatic": automatic,
            "training_config": config, "checkpoint_path": str(_quality_training_checkpoint_path())})
        log.exception("Shot-quality training gagal: %s", exc)
    finally:
        _persist_quality_training_state()


def _schedule_shot_quality_training(body: ShotQualityTrainRequest, *, automatic: bool = False,
                                    resume: bool = False) -> bool:
    global _quality_training_thread, _quality_training_state
    with _quality_training_lock:
        if _quality_training_thread is not None and _quality_training_thread.is_alive():
            return False
        proc = _quality_training_process
        if proc is not None and proc.poll() is None:
            return False
        _quality_training_state = {
            "status": "queued", "stage": "Melanjutkan training tersimpan" if resume else "Training masuk antrean",
            "progress_percent": 20 if resume else 0, "automatic": automatic,
            "resume_requested": resume, "training_config": _shot_quality_training_config(body),
            "checkpoint_path": str(_quality_training_checkpoint_path()),
            "source_counts": _shot_quality_video_counts(),
        }
        _persist_quality_training_state()
        _quality_training_thread = threading.Thread(target=_shot_quality_training_worker, args=(body,),
            kwargs={"automatic": automatic, "resume": resume}, name="shot-quality-training", daemon=True)
        _quality_training_thread.start()
        return True


def resume_interrupted_shot_quality_training() -> dict:
    """Resume an interrupted temporal training run from its last saved epoch."""
    path = _quality_training_status_path()
    if not path.is_file():
        return {"resumed": False, "reason": "Belum ada status training persisten."}
    try:
        persisted = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {"resumed": False, "reason": "Status training persisten tidak dapat dibaca."}
    state = str(persisted.get("status") or "").casefold()
    try:
        progress_snapshot = json.loads(_quality_training_progress_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        progress_snapshot = {}
    if isinstance(progress_snapshot, dict) and progress_snapshot.get("status") == "completed":
        _quality_training_state.update({**persisted, "status": "completed", "trainer_status": "completed",
                                        "progress_percent": 100,
                                        "stage": "Trainer selesai sebelum backend restart; hasil tersimpan.",
                                        "model_checkpoint_path": progress_snapshot.get("model_path"),
                                        "finished_at": progress_snapshot.get("updated_at")})
        _persist_quality_training_state()
        return {"resumed": False, "completed": True, "reason": "Checkpoint sudah menyelesaikan seluruh epoch."}
    resumable_states = {"training", "training_external_process", "waiting_capacity", "waiting_runtime",
                        "runtime_reused", "installing_dependencies", "queued", "interrupted",
                        "interrupted_resumable"}
    if state not in resumable_states:
        return {"resumed": False, "reason": f"Status terakhir {state or 'unknown'} bukan pekerjaan yang perlu dilanjutkan."}
    if _training_pid_alive(persisted.get("pid")):
        _quality_training_state.update({**persisted, "status": "training_external_process",
                                        "stage": "Proses training sebelumnya masih berjalan; backend memantau checkpoint yang sama."})
        _persist_quality_training_state()
        return {"resumed": False, "external_process_alive": True, "pid": persisted.get("pid")}
    config = persisted.get("training_config")
    if not isinstance(config, dict):
        return {"resumed": False, "reason": "Parameter training lama tidak tersimpan; tidak aman menebak konfigurasi untuk resume."}
    try:
        body = ShotQualityTrainRequest(**config)
    except Exception as exc:
        return {"resumed": False, "reason": f"Parameter training tersimpan tidak valid: {str(exc)[:240]}"}
    _quality_training_state.update({**persisted, "status": "interrupted_resumable",
                                    "stage": "Backend restart terdeteksi; melanjutkan dari checkpoint epoch terakhir."})
    _persist_quality_training_state()
    scheduled = _schedule_shot_quality_training(
        body, automatic=bool(persisted.get("automatic")), resume=True
    )
    return {"resumed": bool(scheduled), "checkpoint_path": str(_quality_training_checkpoint_path()),
            "training_config": config, "reason": "Training dijadwalkan melanjutkan checkpoint." if scheduled
            else "Worker training lain masih aktif."}


@router.get("/shot-quality/training/status")
def shot_quality_training_status():
    global _quality_training_process, _quality_training_state
    with _quality_training_lock:
        status_path = _quality_training_status_path()
        if _quality_training_state.get("status") == "idle" and status_path.is_file():
            try:
                persisted = json.loads(status_path.read_text(encoding="utf-8"))
                if isinstance(persisted, dict):
                    _quality_training_state = persisted
            except (OSError, ValueError, TypeError):
                pass
        proc = _quality_training_process
        pid = proc.pid if proc else _quality_training_state.get("pid")
        thread_running = bool(_quality_training_thread and _quality_training_thread.is_alive())
        process_running = bool(proc and proc.poll() is None)
        external_process_running = bool(not process_running and not thread_running and _training_pid_alive(pid))
        running = bool(thread_running or process_running or external_process_running)
        log_path = paths.models / "shot_quality_training.log"
        tail = ""
        try:
            if log_path.is_file():
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                tail = "\n".join(lines[-30:])
            if running:
                _refresh_quality_training_progress(log_path)
                if external_process_running:
                    _quality_training_state.update({"status": "training_external_process",
                        "stage": "Training tetap berjalan di proses lokal sebelumnya; checkpoint dipantau."})
                _persist_quality_training_state()
            elif _quality_training_state.get("status") in {
                "training", "training_external_process", "waiting_capacity", "waiting_runtime",
                "installing_dependencies", "runtime_reused"
            }:
                _quality_training_state.update({"status": "interrupted_resumable",
                    "stage": "Proses training terputus; checkpoint epoch terakhir siap dilanjutkan.",
                    "resume_available": _quality_training_checkpoint_path().is_file()})
                _persist_quality_training_state()
        except OSError:
            pass
        try:
            from ..services.shot_quality_model import status as model_status
            model = model_status()
        except Exception: model = {"available": False}
        return {"running": running, "pid": pid,
                "return_code": proc.poll() if proc else None, "log_tail": tail,
                "training": dict(_quality_training_state), "model": model,
                "runtime_site": str(_shot_quality_training_site())}


@router.post("/shot-quality/train")
def start_shot_quality_training(body: ShotQualityTrainRequest):
    counts = _shot_quality_video_counts()
    if min(counts.values()) < 10:
        raise HTTPException(409, {"state": "insufficient_data", "source_counts": counts,
            "minimum_per_class": 10, "message": "Training temporal memerlukan minimal 10 video sumber Baik dan 10 video sumber Buruk yang masih tersedia."})
    if body.device == "cpu" and not body.allow_cpu:
        raise HTTPException(400, "Training CPU memerlukan konfirmasi allow_cpu=true karena proses dapat memakan waktu lama.")
    started = _schedule_shot_quality_training(body, automatic=False)
    if not started:
        raise HTTPException(409, "Training kualitas footage sudah berjalan atau sedang disiapkan.")
    return {"status": "queued", "message": "Training CNN-GRU temporal diminta operator. Runtime PyTorch/TorchVision diprovisikan pada lokasi terisolasi hanya untuk pekerjaan ini; proses menunggu antrean produksi dan resource admission (RAM/disk/CPU) selesai.",
            "source_counts": counts, "automatic": False}


class PlatformReferenceBody(BaseModel):
    path: str = Field(..., min_length=1, max_length=2000)
    location: str = Field(..., min_length=1, max_length=160)
    area: str = Field(default="", max_length=160)
    notes: str = Field(default="", max_length=1000)


@router.post("/examples/from-platform")
def register_platform_output_reference(body: PlatformReferenceBody):
    """Index a validated platform-produced final video in a separate, lower-weight bank."""
    source = Path(body.path).expanduser()
    try:
        resolved = source.resolve(strict=True)
    except OSError:
        raise HTTPException(404, "File hasil platform tidak ditemukan.")
    allowed_roots = [paths.exports.resolve(), (paths.data / "automation").resolve(),
                     (ROOT_DIR / "adobe").resolve()]
    if source.is_symlink() or not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise HTTPException(403, "Hasil platform harus berasal dari folder output yang diizinkan.")
    if not resolved.is_file() or resolved.suffix.lower() not in VIDEO_EXT or resolved.stat().st_size <= 1024:
        raise HTTPException(415, "Referensi platform harus berupa file video final yang valid.")
    if resolved.stat().st_size > MAX_UPLOAD:
        raise HTTPException(413, "Video referensi platform maksimal 512 MB.")
    location = body.location.strip()
    area = body.area.strip()
    reference_location = area or location
    target_dir = _root() / "platform_outputs" / _slug(location) / (_slug(area) if area else "umum") / "place"
    target_dir.mkdir(parents=True, exist_ok=True)
    digest_hash = hashlib.sha256()
    with resolved.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest_hash.update(chunk)
    digest = digest_hash.hexdigest()
    with _lock:
        data = _read()
        existing_id = data.get("hashes", {}).get(digest)
        existing = next((x for x in data.get("examples", []) if x.get("id") == existing_id), None)
        if existing and Path(existing.get("path", "")).is_file():
            return {"duplicate": True, "example": {k: v for k, v in existing.items() if k != "features"}}
        final = target_dir / f"{digest[:12]}_{resolved.name}"
        if not final.exists():
            shutil.copy2(resolved, final)
        try:
            features = _extract(final)
        except Exception as exc:
            final.unlink(missing_ok=True)
            raise HTTPException(400, f"Fitur referensi hasil platform gagal diekstrak: {exc}")
        item = {"id": uuid.uuid4().hex, "sha256": digest, "filename": final.name,
                "path": str(final), "location": location, "area": area,
                "reference_location": reference_location, "location_slug": _slug(reference_location),
                "example_type": "place", "reference_source": "platform_output", "reference_weight": 0.4,
                "source_output_path": str(resolved), "notes": body.notes[:1000], "size_bytes": final.stat().st_size,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "feature_version": 1, "features": features}
        data.setdefault("examples", []).append(item)
        data.setdefault("hashes", {})[digest] = item["id"]
        _write(data)
    return {"duplicate": False, "message": "Hasil platform disimpan di bank referensi terpisah dengan bobot lebih rendah (0.4).",
            "example": {k: v for k, v in item.items() if k != "features"}}


class DeleteExampleBody(BaseModel):
    confirmation: str = Field(..., min_length=1, max_length=40)


@router.delete("/examples/{example_id}")
def delete_example(example_id: str, body: DeleteExampleBody):
    if body.confirmation != "HAPUS CONTOH PERMANEN":
        raise HTTPException(400, 'Ketik persis "HAPUS CONTOH PERMANEN" untuk menghapus contoh.')
    with _lock:
        data = _read()
        item = next((x for x in data.get("examples", []) if x.get("id") == example_id), None)
        if not item:
            raise HTTPException(404, "Contoh tidak ditemukan.")
        p = Path(item.get("path", ""))
        root = _root().resolve()
        try:
            resolved = p.resolve(strict=True)
            if not resolved.is_relative_to(root) or p.is_symlink():
                raise HTTPException(400, "Path contoh tidak aman; file tidak dihapus.")
            size = resolved.stat().st_size
            resolved.unlink()
        except FileNotFoundError:
            size = 0
        data["examples"] = [x for x in data.get("examples", []) if x.get("id") != example_id]
        data.get("hashes", {}).pop(item.get("sha256"), None)
        _write(data)
    return {"deleted": True, "freed_bytes": size}


@router.post("/reindex")
def reindex_missing_features():
    """Idempotent: hanya mengekstrak ulang jika fitur hilang atau versi berubah."""
    changed, skipped, errors = 0, 0, []
    with _lock:
        data = _read()
        for item in data.get("examples", []):
            path = Path(item.get("path", ""))
            if not path.is_file():
                errors.append({"id": item.get("id"), "error": "file tidak ditemukan"})
                continue
            if item.get("feature_version") == 1 and item.get("features"):
                skipped += 1
                continue
            try:
                item["features"] = _extract(path)
                item["feature_version"] = 1
                changed += 1
            except Exception as exc:
                errors.append({"id": item.get("id"), "error": str(exc)})
        _write(data)
    return {"reindexed": changed, "skipped_cached": skipped, "errors": errors}



class AnnotationBoxBody(BaseModel):
    class_name: str = Field(..., min_length=1, max_length=80)
    x: float = Field(..., ge=0.0, le=1.0)
    y: float = Field(..., ge=0.0, le=1.0)
    width: float = Field(..., gt=0.0, le=1.0)
    height: float = Field(..., gt=0.0, le=1.0)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class SaveAnnotationBody(BaseModel):
    job_id: str = Field(..., min_length=8, max_length=80)
    video_id: str = Field(..., min_length=6, max_length=32)
    frame_filename: str = Field(..., min_length=4, max_length=120)
    timestamp_seconds: float = Field(default=0.0, ge=0.0)
    location: str = Field(default="", max_length=120)
    area: str = Field(default="", max_length=120)
    notes: str = Field(default="", max_length=1000)
    boxes: list[AnnotationBoxBody] = Field(default_factory=list, max_length=100)
    status: Literal["draft", "approved"] = "draft"


class DatasetVersionBody(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    notes: str = Field(default="", max_length=1000)
    annotation_ids: list[str] = Field(default_factory=list, max_length=10000)


def _annotation_dir() -> Path:
    path = _root() / "annotation_workspace"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _annotation_index_path() -> Path:
    return _annotation_dir() / "annotations.json"


def _dataset_versions_path() -> Path:
    return _annotation_dir() / "dataset_versions.json"


def _read_annotations() -> dict:
    try:
        data = json.loads(_annotation_index_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("version", 1); data.setdefault("annotations", [])
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "annotations": []}


def _write_annotations(data: dict) -> None:
    target = _annotation_index_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def _read_dataset_versions() -> dict:
    try:
        data = json.loads(_dataset_versions_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("version", 1); data.setdefault("versions", []); data.setdefault("active_version_id", None)
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "versions": [], "active_version_id": None}


def _write_dataset_versions(data: dict) -> None:
    target = _dataset_versions_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def _resolve_import_frame(job_id: str, video_id: str, filename: str) -> tuple[dict, dict, Path]:
    if (Path(filename).name != filename or Path(job_id).name != job_id or Path(video_id).name != video_id
            or "\\" in filename or "/" in filename or "\\" in job_id or "/" in job_id
            or "\\" in video_id or "/" in video_id):
        raise HTTPException(400, "Identitas frame tidak valid.")
    data = _read()
    job = next((x for x in data.get("reference_import_jobs", [])
                if isinstance(x, dict) and x.get("job_id") == job_id), None)
    item = next((x for x in (job or {}).get("items", [])
                 if isinstance(x, dict) and x.get("video_id") == video_id), None)
    if not job or not item:
        raise HTTPException(404, "Job import atau video referensi tidak ditemukan.")
    frame = next((x for x in (item.get("frames") or [])
                  if isinstance(x, dict) and x.get("filename") == filename), None)
    if not frame:
        raise HTTPException(404, "Frame tidak terdaftar dalam manifest import.")
    frame_root = (_root() / "url_imports").resolve()
    path = (_root() / "url_imports" / job_id / "frames" / _slug(video_id) / filename)
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise HTTPException(404, "File frame tidak ditemukan.")
    if not resolved.is_relative_to(frame_root) or not resolved.is_file() or resolved.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise HTTPException(400, "Path frame berada di luar folder referensi atau format tidak didukung.")
    return job, item, resolved


@router.get("/annotation-workspace")
def annotation_workspace():
    """List sampled frames from existing reference imports for box annotation."""
    with _lock:
        data = _read()
        annotations = _read_annotations().get("annotations", [])
    by_key = {(x.get("job_id"), x.get("video_id"), x.get("frame_filename")): x
              for x in annotations if isinstance(x, dict)}
    frames = []
    for job in data.get("reference_import_jobs", []):
        if not isinstance(job, dict):
            continue
        for item in job.get("items", []):
            if not isinstance(item, dict):
                continue
            for frame in item.get("frames", []):
                if not isinstance(frame, dict) or not frame.get("filename"):
                    continue
                record = by_key.get((job.get("job_id"), item.get("video_id"), frame.get("filename")))
                frames.append({
                    "job_id": job.get("job_id"), "video_id": item.get("video_id"),
                    "title": item.get("title") or item.get("video_id"),
                    "location": job.get("location") or "", "area": job.get("area") or "",
                    "frame_filename": frame.get("filename"),
                    "timestamp_seconds": float(frame.get("timestamp_seconds") or 0),
                    "frame_url": f"/api/training/reference-imports/{job.get('job_id')}/frames/{item.get('video_id')}/{frame.get('filename')}",
                    "annotation_id": record.get("id") if record else None,
                    "annotation_status": record.get("status") if record else "not_annotated",
                    "box_count": len(record.get("boxes") or []) if record else 0,
                })
    versions = _read_dataset_versions()
    return {"frames": frames[-5000:], "frame_count": len(frames),
            "annotation_count": len(annotations), "approved_count": sum(1 for x in annotations if x.get("status") == "approved"),
            "active_dataset_version_id": versions.get("active_version_id")}


class AutoLabelFrameBody(BaseModel):
    job_id: str = Field(..., min_length=8, max_length=80)
    video_id: str = Field(..., min_length=6, max_length=32)
    frame_filename: str = Field(..., min_length=4, max_length=120)
    confidence_threshold: float = Field(default=0.20, ge=0.05, le=0.95)


@router.post("/annotations/auto-label")
def auto_label_frame(body: AutoLabelFrameBody):
    """Generate editable draft boxes from the locally installed detector ensemble."""
    job, item, frame_path = _resolve_import_frame(body.job_id, body.video_id, body.frame_filename)
    frame = cv2.imread(str(frame_path), cv2.IMREAD_COLOR)
    if frame is None:
        raise HTTPException(400, "Frame tidak dapat dibaca untuk auto-label.")
    try:
        from ..services.ai_service import load_ensemble_detector
        detector = load_ensemble_detector(use_cuda=False)
        if not getattr(detector, "available", False):
            raise RuntimeError("Model deteksi lokal belum siap. Tunggu bootstrap model atau periksa AI Studio.")
        detections = detector.detect_regions(frame)
    except Exception as exc:
        raise HTTPException(503, f"Auto-label tidak tersedia: {str(exc)[:260]}") from exc
    h, w = frame.shape[:2]
    boxes = []
    for det in detections or []:
        confidence = float(det.get("confidence") or 0.0)
        if confidence < body.confidence_threshold:
            continue
        raw = det.get("box") or []
        if len(raw) != 4:
            continue
        x1, y1, x2, y2 = [float(v) for v in raw]
        # Detectors in this platform return normalized xyxy coordinates.
        if max(abs(x1), abs(y1), abs(x2), abs(y2)) > 1.5:
            x1, x2 = x1 / w, x2 / w
            y1, y2 = y1 / h, y2 / h
        x1, y1 = max(0.0, min(1.0, x1)), max(0.0, min(1.0, y1))
        x2, y2 = max(0.0, min(1.0, x2)), max(0.0, min(1.0, y2))
        if x2 <= x1 or y2 <= y1:
            continue
        boxes.append({"class_name": str(det.get("label") or f"class_{det.get('class_id', 0)}"),
                      "x": round(x1, 6), "y": round(y1, 6),
                      "width": round(x2 - x1, 6), "height": round(y2 - y1, 6),
                      "confidence": round(confidence, 5)})
    key = (body.job_id, body.video_id, body.frame_filename)
    with _lock:
        data = _read_annotations()
        rows = data.setdefault("annotations", [])
        row = next((x for x in rows if (x.get("job_id"), x.get("video_id"), x.get("frame_filename")) == key), None)
        if row is None:
            row = {"id": uuid.uuid4().hex, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            rows.append(row)
        try:
            from ..services.visual_condition import assess_video_frames
            lighting = assess_video_frames([frame])
        except Exception:
            lighting = {"condition": "unknown"}
        row.update({"job_id": body.job_id, "video_id": body.video_id, "frame_filename": body.frame_filename,
                    "frame_path": str(frame_path), "frame_sha256": hashlib.sha256(frame_path.read_bytes()).hexdigest(),
                    "timestamp_seconds": float(next((f.get("timestamp_seconds", 0) for f in item.get("frames", [])
                                                       if f.get("filename") == body.frame_filename), 0)),
                    "location": job.get("location") or "", "area": job.get("area") or "",
                    "video_title": item.get("title") or body.video_id, "boxes": boxes,
                    "status": "draft", "annotation_source": "local_detector_auto_label",
                    "detector_name": getattr(detector, "name", "local_detector_ensemble"),
                    "lighting_condition": lighting.get("condition", "unknown"), "lighting_assessment": lighting,
                    "notes": "Usulan AI; wajib diperiksa dan disetujui operator sebelum menjadi ground truth.",
                    "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "annotation_schema": "normalized_xywh_v1"})
        _write_annotations(data)
        result = dict(row)
    result.pop("frame_path", None)
    return {"annotation": result, "detections": len(boxes), "approved": False,
            "message": "Bounding box usulan AI disimpan sebagai draft. Operator harus memeriksa dan menyetujui sebelum training."}


@router.get("/annotations")
def list_annotations():
    with _lock:
        rows = _read_annotations().get("annotations", [])
    public_rows = [{k: v for k, v in row.items() if k != "frame_path"} for row in rows[-10000:]]
    return {"annotations": public_rows, "count": len(rows)}


@router.post("/annotations")
def save_annotation(body: SaveAnnotationBody):
    job, item, frame_path = _resolve_import_frame(body.job_id, body.video_id, body.frame_filename)
    boxes = []
    for box in body.boxes:
        if box.x + box.width > 1.000001 or box.y + box.height > 1.000001:
            raise HTTPException(400, "Bounding box harus berada di dalam frame.")
        boxes.append(box.model_dump())
    if body.status == "approved" and not boxes:
        raise HTTPException(400, "Anotasi yang disetujui harus memiliki minimal satu bounding box.")
    key = (body.job_id, body.video_id, body.frame_filename)
    with _lock:
        data = _read_annotations()
        rows = data.setdefault("annotations", [])
        row = next((x for x in rows if (x.get("job_id"), x.get("video_id"), x.get("frame_filename")) == key), None)
        if row is None:
            row = {"id": uuid.uuid4().hex, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            rows.append(row)
        try:
            from ..services.visual_condition import assess_video_frames
            frame = cv2.imread(str(frame_path), cv2.IMREAD_COLOR)
            lighting = assess_video_frames([frame]) if frame is not None else {"condition": "unknown"}
        except Exception:
            lighting = {"condition": "unknown"}
        row.update({
            "job_id": body.job_id, "video_id": body.video_id, "frame_filename": body.frame_filename,
            "frame_path": str(frame_path), "frame_sha256": hashlib.sha256(frame_path.read_bytes()).hexdigest(),
            "timestamp_seconds": body.timestamp_seconds, "location": body.location or job.get("location") or "",
            "area": body.area or job.get("area") or "", "video_title": item.get("title") or body.video_id,
            "notes": body.notes, "boxes": boxes, "status": body.status,
            "lighting_condition": lighting.get("condition", "unknown"),
            "lighting_assessment": lighting,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "annotation_schema": "normalized_xywh_v1",
        })
        _write_annotations(data)
        result = dict(row)
    result.pop("frame_path", None)
    return {"annotation": result, "message": "Anotasi tersimpan. Dataset/model produksi tidak berubah sampai versi dataset diaktifkan secara eksplisit."}


@router.get("/datasets/versions")
def list_dataset_versions():
    with _lock:
        data = _read_dataset_versions()
    return {"active_version_id": data.get("active_version_id"),
            "versions": [{k: v for k, v in row.items() if k != "annotations"} for row in data.get("versions", [])]}


class DroneEvaluationRequest(BaseModel):
    dataset_version_id: str = Field(..., min_length=6, max_length=100)
    model_config_id: int | None = Field(default=None, ge=1)


def _load_drone_evaluation_detector(model_config_id: int | None, *, use_cuda: bool = False):
    from ..services.ai_service import load_ensemble_detector, YoloOnnxDetector
    if model_config_id is None:
        detector = load_ensemble_detector(use_cuda=bool(use_cuda))
        if not getattr(detector, "available", False):
            raise RuntimeError("Detector aktif belum siap untuk evaluasi. Periksa Model AI dan runtime lokal.")
        return detector
    row = db.get("model_configurations", int(model_config_id))
    if not row or str(row.get("kind") or "") != "detector":
        raise ValueError("Konfigurasi detector yang dipilih tidak ditemukan.")
    model_path = Path(str(row.get("path") or "")).expanduser()
    if not model_path.is_absolute():
        candidates = (ROOT_DIR / model_path, paths.models / model_path)
        model_path = next((candidate for candidate in candidates if candidate.is_file()), model_path)
    if not model_path.is_file():
        raise ValueError("Checkpoint model kandidat tidak ditemukan pada path yang terdaftar.")
    params = row.get("params") or row.get("params_json") or {}
    if isinstance(params, str):
        try: params = json.loads(params)
        except ValueError: params = {}
    detector = YoloOnnxDetector(
        str(model_path), use_cuda=bool(use_cuda), conf=float(params.get("conf", 0.25)),
        input_size=int(params.get("input_size", 640)),
        class_names=list(params.get("class_names") or []),
        slice_small_objects=bool(params.get("slice_small_objects", True)),
        slice_size=int(params.get("slice_size", 960)), max_tiles=int(params.get("max_tiles", 8)),
        runtime=str(params.get("runtime", "auto")),
        output_layout=str(params.get("output_layout", "raw_xywh")),
        preprocessing=str(params.get("preprocessing", "stretch")),
    )
    if not getattr(detector, "available", False):
        raise RuntimeError("Checkpoint model kandidat tidak dapat dimuat pada runtime lokal.")
    # Runtime smoke test only verifies the model contract, not accuracy.
    detector._predict_patch(np.full((detector.size, detector.size, 3), 114, dtype=np.uint8))
    detector.runtime_self_tested = True
    detector.name = str(row.get("name") or model_path.name)
    detector.registry_model_id = int(model_config_id)
    return detector


def _run_drone_evaluation_job(run_id: str, version_id: str, model_config_id: int | None) -> None:
    from ..services.shared_ai.drone_evaluation_lab import (
        get_evaluation_lab_store, source_video_split, evaluate_detector,
    )
    store = get_evaluation_lab_store()
    try:
        store.update_run(run_id, status="running", progress=0.01, stage="Memvalidasi dataset dan split sumber video")
        with _lock:
            versions = _read_dataset_versions()
            version = next((row for row in versions.get("versions", []) if str(row.get("version_id")) == str(version_id)), None)
            snapshot = json.loads(json.dumps(version)) if version else None
        if not snapshot:
            raise ValueError("Versi dataset tidak ditemukan.")
        annotations = [row for row in (snapshot.get("annotations") or [])
                       if isinstance(row, dict) and row.get("status") == "approved" and row.get("boxes")]
        groups = [str(row.get("video_id") or row.get("job_id") or row.get("id")) for row in annotations]
        split_map = source_video_split(version_id, groups)
        if len(set(groups)) < 3:
            raise ValueError("Evaluasi drone memerlukan minimal 3 video/sesi sumber independen untuk split train/validation/test.")
        test_rows = [row for row in annotations
                     if split_map.get(str(row.get("video_id") or row.get("job_id") or row.get("id"))) == "test"]
        if not test_rows:
            raise ValueError("Split test kosong. Tambahkan anotasi approved dari video sumber independen.")
        store.update_run(run_id, progress=0.04, stage=f"Memuat detector dan menyiapkan {len(test_rows)} frame test")
        from ..services.shared_ai.scheduler import get_shared_scheduler
        from ..core.uaip.resources import resource_snapshot
        scheduler = get_shared_scheduler()
        snapshot_resources = resource_snapshot(force=True)
        gpu_available = bool((snapshot_resources.get("gpu") or {}).get("available")
                             and int((snapshot_resources.get("recommendations") or {}).get("max_gpu_jobs") or 0) > 0)
        detector = _load_drone_evaluation_detector(model_config_id, use_cuda=gpu_available)
        runtime = str(getattr(detector, "runtime", "cpu")).casefold()
        inference_resource = "gpu" if (getattr(detector, "device", "") == "cuda"
            or (gpu_available and any(token in runtime for token in ("cuda", "gpu", "directml", "mps")))) else "cpu"

        def _resolve_frame(row):
            _job, _item, frame_path = _resolve_import_frame(
                str(row.get("job_id") or ""), str(row.get("video_id") or ""),
                str(row.get("frame_filename") or ""))
            return frame_path

        admission_wait_reported = {"value": False}
        def _detect(current_detector, frame, index):
            if not admission_wait_reported["value"]:
                gate_key = "gpu_gate" if inference_resource == "gpu" else "cpu_gate"
                gate_status = (scheduler.status().get(gate_key) or {})
                if int(gate_status.get("capacity") or 0) <= int(gate_status.get("active") or 0):
                    admission_wait_reported["value"] = True
                    store.update_run(run_id, stage=f"Menunggu resource admission {inference_resource.upper()} · produksi mendapat prioritas")
            return scheduler.run_once(
                f"drone-eval:{run_id}:{index}",
                lambda: current_detector.detect_regions(frame) if hasattr(current_detector, "detect_regions") else [],
                resource=inference_resource, priority=25,
            )

        last_progress_bucket = {"value": -1}
        def _progress(fraction, stage):
            bucket = min(20, max(0, int(float(fraction) * 20)))
            if bucket > last_progress_bucket["value"] or bucket == 20:
                last_progress_bucket["value"] = bucket
                store.update_run(run_id, progress=0.05 + 0.90 * float(fraction), stage=stage)

        metrics = evaluate_detector(detector, test_rows, resolve_frame=_resolve_frame,
                                    detect_fn=_detect, progress=_progress)
        metrics["dataset_source_video_groups"] = len(set(groups))
        metrics["dataset_version_id"] = version_id
        metrics["test_split_source_groups"] = sorted({str(row.get("video_id") or row.get("job_id") or row.get("id")) for row in test_rows})
        metrics["model_config_id"] = model_config_id
        metrics["inference_resource_admission"] = {"resource": inference_resource,
            "scheduler": scheduler.status(), "resource_profile": snapshot_resources.get("hardware_profile")}
        regression = store.regression_for(version_id, metrics)
        result = {"metrics": metrics, "regression": regression,
                  "split": {"train_groups": sum(1 for value in split_map.values() if value == "train"),
                            "validation_groups": sum(1 for value in split_map.values() if value == "val"),
                            "test_groups": sum(1 for value in split_map.values() if value == "test"),
                            "total_source_groups": len(set(groups)),
                            "protocol": "deterministic_source_video_grouped_70_15_15_no_frame_leakage"},
                  "model": {"id": model_config_id, "name": getattr(detector, "name", detector.__class__.__name__),
                            "runtime": getattr(detector, "runtime", "unknown")}}
        status = "completed" if metrics.get("evaluation_complete") else "completed_with_warnings"
        store.update_run(run_id, status=status, progress=1.0, stage="Evaluasi selesai · quality regression diperiksa", result=result)
    except Exception as exc:
        store.update_run(run_id, status="failed", stage="Evaluasi gagal", error=f"{type(exc).__name__}: {str(exc)[:800]}")


@router.post("/evaluation/runs")
def start_drone_evaluation(body: DroneEvaluationRequest):
    from ..services.shared_ai.drone_evaluation_lab import get_evaluation_lab_store
    with _lock:
        data = _read_dataset_versions()
        version = next((row for row in data.get("versions", []) if str(row.get("version_id")) == body.dataset_version_id), None)
    if not version:
        raise HTTPException(404, "Versi dataset tidak ditemukan.")
    annotations = [row for row in (version.get("annotations") or [])
                   if isinstance(row, dict) and row.get("status") == "approved" and row.get("boxes")]
    source_groups = {str(row.get("video_id") or row.get("job_id") or row.get("id")) for row in annotations}
    if len(source_groups) < 3:
        raise HTTPException(409, "Minimal 3 video/sesi sumber independen diperlukan untuk evaluasi held-out.")
    store = get_evaluation_lab_store()
    with _drone_eval_lock:
        for key, thread in list(_drone_eval_threads.items()):
            if not thread.is_alive():
                _drone_eval_threads.pop(key, None)
        active_threads = [thread for thread in _drone_eval_threads.values() if thread.is_alive()]
        store.mark_orphaned_runs(set(_drone_eval_threads.keys()))
        if active_threads:
            raise HTTPException(409, "Evaluasi model lain sedang berjalan. Tunggu sampai selesai agar resource produksi tetap terlindungi.")
        run_id = store.create_run(body.dataset_version_id, str(body.model_config_id) if body.model_config_id else None)
        thread = threading.Thread(target=_run_drone_evaluation_job,
            args=(run_id, body.dataset_version_id, body.model_config_id),
            name=f"drone-evaluation-{run_id}", daemon=True)
        _drone_eval_threads[run_id] = thread
        thread.start()
    return {"run_id": run_id, "status": "queued", "dataset_version_id": body.dataset_version_id,
            "source_video_groups": len(source_groups), "message": "Evaluasi held-out dimasukkan antrean; inferensi memakai shared resource admission dengan prioritas background."}


@router.get("/evaluation/runs")
def list_drone_evaluation_runs(limit: int = 20):
    from ..services.shared_ai.drone_evaluation_lab import get_evaluation_lab_store
    store = get_evaluation_lab_store()
    with _drone_eval_lock:
        live_ids = {run_id for run_id, thread in _drone_eval_threads.items() if thread.is_alive()}
    store.mark_orphaned_runs(live_ids)
    rows = store.list_runs(limit)
    baselines = {}
    for version_id in {str(row.get("dataset_version_id")) for row in rows}:
        baselines[version_id] = store.get_baseline(version_id)
    return {"runs": rows, "baselines": baselines}


@router.get("/evaluation/runs/{run_id}")
def get_drone_evaluation_run(run_id: str):
    from ..services.shared_ai.drone_evaluation_lab import get_evaluation_lab_store
    row = get_evaluation_lab_store().get_run(run_id)
    if not row:
        raise HTTPException(404, "Run evaluasi tidak ditemukan.")
    return row


@router.post("/evaluation/runs/{run_id}/set-baseline")
def set_drone_evaluation_baseline(run_id: str):
    from ..services.shared_ai.drone_evaluation_lab import get_evaluation_lab_store
    run = get_evaluation_lab_store().get_run(run_id)
    if not run:
        raise HTTPException(404, "Run evaluasi tidak ditemukan.")
    try:
        baseline = get_evaluation_lab_store().set_baseline(run["dataset_version_id"], run_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"baseline": baseline, "message": "Baseline held-out ditetapkan. Evaluasi berikutnya otomatis dibandingkan terhadap baseline ini."}


def _dataset_version_auto_state(version_id: str, status: str, **details) -> None:
    with _lock:
        data = _read_dataset_versions()
        row = next((x for x in data.get("versions", []) if x.get("version_id") == version_id), None)
        if not row:
            return
        row["auto_training_status"] = status
        row["auto_training_updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        row.update(details)
        _write_dataset_versions(data)


def _cuda_training_available() -> tuple[bool, str]:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return False, "nvidia-smi tidak ditemukan; training YOLOX otomatis menunggu GPU NVIDIA CUDA."
    try:
        result = subprocess.run([executable, "-L"], capture_output=True, text=True, timeout=8, check=False)
        if result.returncode == 0 and "GPU" in (result.stdout or "").upper():
            return True, (result.stdout or "NVIDIA CUDA tersedia").strip()[:240]
        return False, (result.stderr or result.stdout or "GPU NVIDIA tidak terdeteksi.")[-240:]
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:200]}"


def _register_yolox_model(job_id: str, *, enable: bool, automatic: bool = False) -> dict:
    """Register a completed candidate; automatic activation is only called after held-out gates pass."""
    if Path(job_id).name != job_id:
        raise ValueError("Identitas job tidak valid.")
    job_dir = paths.models / "yolox_training_jobs" / job_id
    status_path = job_dir / "status.json"
    if not job_dir.is_dir() or not status_path.is_file():
        raise ValueError("Job training tidak ditemukan.")
    status = json.loads(status_path.read_text(encoding="utf-8"))
    if status.get("status") != "completed":
        raise ValueError("Hanya model kandidat yang selesai dapat didaftarkan.")
    if status.get("promotion_status") in {"promoted", "auto_promoted"}:
        return {"already_promoted": True, "model_config_id": status.get("model_config_id"), "enabled": True}
    model_path = Path(str(status.get("onnx_path") or "")).resolve()
    trained_root = (paths.models / "trained").resolve()
    if not model_path.is_file() or not model_path.is_relative_to(trained_root):
        raise ValueError("File ONNX kandidat tidak berada di folder model hasil training.")
    classes = list(status.get("classes") or [])
    if not classes:
        raise ValueError("Daftar kelas model tidak tersedia di manifest job.")
    metrics = status.get("metrics") or {}
    if enable:
        dataset_version_id = status.get("dataset_version_id")
        if not dataset_version_id:
            raise ValueError("Aktivasi model ditahan: job tidak terikat pada dataset version untuk baseline held-out.")
        try:
            from ..services.shared_ai.drone_evaluation_lab import get_evaluation_lab_store
            regression = get_evaluation_lab_store().regression_for(str(dataset_version_id), metrics)
            if regression.get("status") != "passed" or regression.get("passed") is not True:
                raise ValueError("Aktivasi model ditahan: baseline held-out harus tersedia dan regression harus berstatus passed. "
                                 + str(regression.get("message") or regression.get("status")))
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Quality regression gate tidak dapat diverifikasi: {type(exc).__name__}: {str(exc)[:180]}") from exc
    params = {"conf": 0.25, "input_size": 640, "class_names": classes,
              "slice_small_objects": True, "slice_size": 960, "max_tiles": 8,
              "runtime": "opencv", "training_job_id": job_id,
              "metrics": {k: metrics.get(k) for k in ("precision_iou50_mean", "recall_iou50_mean", "mAP_50_95", "mAP_50", "mAP_75")}}
    with _yolox_promotion_lock:
        if enable:
            db.execute("UPDATE model_configurations SET enabled=0 WHERE kind='detector'")
        existing_id = status.get("model_config_id")
        existing = db.get("model_configurations", int(existing_id)) if existing_id else None
        if existing:
            db.update("model_configurations", int(existing_id), {"enabled": int(enable), "params_json": params,
                "path": str(model_path), "validated": 0})
            model_id = int(existing_id)
        else:
            model_id = db.insert("model_configurations", {"kind": "detector", "name": f"YOLOX-S Drone {job_id}",
                "path": str(model_path), "enabled": int(enable), "params_json": params,
                "validated": 0, "created_at": db.now_iso()})
        status.update({"promotion_status": "auto_promoted" if automatic and enable else "promoted" if enable else "registered_disabled",
                       "model_config_id": model_id, "registered_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "auto_promoted": bool(automatic and enable)})
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"model": db.get("model_configurations", model_id), "enabled": enable,
            "automatic": automatic, "message": "Model terdaftar melalui shared detector registry."}


def _yolox_metrics_auto_gate(metrics: dict, dataset_version_id: str | None = None) -> tuple[bool, dict]:
    try:
        test_images = int(metrics.get("test_images") or 0)
        precision = float(metrics.get("precision_iou50_mean"))
        recall = float(metrics.get("recall_iou50_mean"))
        map50 = float(metrics.get("mAP_50"))
        map5095 = float(metrics.get("mAP_50_95"))
    except (TypeError, ValueError):
        test_images, precision, recall, map50, map5095 = 0, 0.0, 0.0, 0.0, 0.0
    checks = {"test_images_min_20": test_images >= 20, "precision_iou50_min_0_70": precision >= 0.70,
              "recall_iou50_min_0_60": recall >= 0.60, "mAP50_min_0_45": map50 >= 0.45,
              "mAP50_95_min_0_20": map5095 >= 0.20}
    regression = {"status": "baseline_required", "passed": False,
                  "message": "Baseline held-out belum ditetapkan untuk dataset version ini."}
    if dataset_version_id:
        try:
            from ..services.shared_ai.drone_evaluation_lab import get_evaluation_lab_store
            regression = get_evaluation_lab_store().regression_for(str(dataset_version_id), metrics)
        except Exception as exc:
            regression = {"status": "verification_error", "passed": False,
                          "message": f"{type(exc).__name__}: {str(exc)[:180]}"}
    # Auto activation is intentionally blocked until a baseline exists and the
    # held-out regression result explicitly passes. A missing baseline is not
    # equivalent to a passed comparison.
    checks["automatic_quality_regression_passed"] = (
        regression.get("status") == "passed" and regression.get("passed") is True
    )
    return all(checks.values()), {"checks": checks, "test_images": test_images,
        "precision_iou50_mean": precision, "recall_iou50_mean": recall,
        "mAP_50": map50, "mAP_50_95": map5095, "quality_regression": regression}


def _monitor_yolox_training(job_id: str) -> None:
    status_path = paths.models / "yolox_training_jobs" / job_id / "status.json"
    deadline = time.time() + 24 * 60 * 60
    while time.time() < deadline:
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception:
            time.sleep(5); continue
        if status.get("status") in {"failed", "interrupted", "cancelled"}:
            try:
                from ..services import telegram_alerts
                telegram_alerts.enqueue_message(
                    f"UAIP · TRAINING YOLOX {str(status.get('status')).upper()}\nJob: {job_id}\nTahap: {status.get('stage') or '—'}\nError: {str(status.get('error') or '')[:350]}",
                    dedupe_key=f"yolox-training-terminal:{job_id}:{status.get('status')}")
            except Exception: pass
            return
        if status.get("status") == "completed":
            if status.get("promotion_status") in {"promoted", "auto_promoted"}:
                return
            passed, gate = _yolox_metrics_auto_gate(
                status.get("metrics") or {}, status.get("dataset_version_id"))
            status["auto_promotion_gate"] = gate
            if passed:
                try:
                    result = _register_yolox_model(job_id, enable=True, automatic=True)
                    status["auto_promotion_status"] = "auto_promoted"
                    status["promotion_status"] = "auto_promoted"
                    status["auto_promotion_message"] = "Held-out test metrics passed all automatic gates; model enabled in shared Trimmer/AI Analysis/Transport detector registry."
                    status["model_config_id"] = result.get("model", {}).get("id") if isinstance(result.get("model"), dict) else result.get("model_config_id")
                except Exception as exc:
                    status["auto_promotion_status"] = "registration_failed"
                    status["auto_promotion_message"] = f"{type(exc).__name__}: {str(exc)[:400]}"
            else:
                status["auto_promotion_status"] = "review_required"
                regression_status = str((gate.get("quality_regression") or {}).get("status") or "")
                if regression_status == "baseline_missing":
                    status["auto_promotion_message"] = (
                        "Baseline held-out belum ditetapkan; kandidat tetap disabled. "
                        "Jalankan evaluasi model produksi sebagai baseline pada dataset version ini, "
                        "lalu evaluasi kandidat kembali sebelum aktivasi."
                    )
                else:
                    status["auto_promotion_message"] = "Held-out test metrics atau baseline regression tidak lulus semua gate; kandidat tetap disabled untuk review."
            status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                from ..services import telegram_alerts
                telegram_alerts.enqueue_message(
                    f"UAIP · TRAINING YOLOX SELESAI\nJob: {job_id}\nPromotion: {status.get('promotion_status') or status.get('auto_promotion_status') or 'review_required'}\nPesan: {str(status.get('auto_promotion_message') or status.get('stage') or '')[:350]}",
                    dedupe_key=f"yolox-training-completed:{job_id}")
            except Exception: pass
            return
        time.sleep(5)


def _schedule_yolox_auto_training(version_id: str) -> bool:
    prior = _yolox_auto_threads.get(version_id)
    if prior and prior.is_alive():
        return False
    def worker():
        try:
            # Serialize auto jobs so multiple approved dataset versions never
            # start competing CUDA installers/training processes at once.
            with _yolox_auto_serial_lock:
                wait_deadline = time.time() + 24 * 60 * 60
                while yolox_training_status().get("running") and time.time() < wait_deadline:
                    _dataset_version_auto_state(version_id, "queued_behind_active_job",
                        auto_training_reason="Menunggu job YOLOX lain selesai agar GPU tidak dipakai dua training sekaligus.")
                    time.sleep(15)
                ready, reason = _cuda_training_available()
                if not ready:
                    _dataset_version_auto_state(version_id, "waiting_for_cuda", auto_training_reason=reason)
                    return
                _dataset_version_auto_state(version_id, "queued", auto_training_reason="Dataset berisi anotasi approved dari minimal tiga sumber video independen; CUDA tersedia.")
                result = start_yolox_training(version_id, YOLOXTrainRequest(epochs=30, batch_size=4, workers=2))
                job_id = str(result.get("job_id") or "")
                _dataset_version_auto_state(version_id, "running", auto_training_job_id=job_id,
                    auto_training_reason="Training YOLOX otomatis berjalan; model akan diaktifkan hanya jika held-out test metrics lulus.")
                status_path = paths.models / "yolox_training_jobs" / job_id / "status.json"
                deadline = time.time() + 24 * 60 * 60
                while job_id and time.time() < deadline:
                    try: job_status = json.loads(status_path.read_text(encoding="utf-8"))
                    except Exception: job_status = {}
                    if job_status.get("status") in {"completed", "failed", "interrupted", "cancelled"}:
                        # Allow the independent metrics monitor to write its activation decision.
                        time.sleep(6)
                        try: job_status = json.loads(status_path.read_text(encoding="utf-8"))
                        except Exception: pass
                        _dataset_version_auto_state(version_id, "completed" if job_status.get("status") == "completed" else "failed",
                            auto_training_job_id=job_id,
                            auto_training_promotion_status=job_status.get("auto_promotion_status") or job_status.get("promotion_status"),
                            auto_training_reason=job_status.get("auto_promotion_message") or job_status.get("error") or "Training selesai; cek metrik held-out.")
                        return
                    time.sleep(15)
                _dataset_version_auto_state(version_id, "interrupted", auto_training_job_id=job_id,
                    auto_training_reason="Monitoring training melewati batas waktu 24 jam; periksa status job YOLOX.")
        except Exception as exc:
            _dataset_version_auto_state(version_id, "failed", auto_training_reason=f"{type(exc).__name__}: {str(exc)[:500]}")
    thread = threading.Thread(target=worker, name=f"yolox-auto-{version_id}", daemon=True)
    _yolox_auto_threads[version_id] = thread
    thread.start()
    return True


@router.post("/datasets/versions")
def create_dataset_version(body: DatasetVersionBody):
    with _lock:
        annotation_data = _read_annotations()
        annotations = [x for x in annotation_data.get("annotations", []) if isinstance(x, dict)]
        if body.annotation_ids:
            wanted = set(body.annotation_ids)
            selected = [x for x in annotations if x.get("id") in wanted]
            if len(selected) != len(wanted):
                raise HTTPException(404, "Satu atau lebih anotasi tidak ditemukan.")
        else:
            selected = [x for x in annotations if x.get("status") == "approved"]
        selected = [x for x in selected if x.get("status") == "approved" and x.get("boxes")]
        if not selected:
            raise HTTPException(400, "Belum ada anotasi berstatus approved untuk membuat versi dataset.")
        versions_data = _read_dataset_versions()
        version_number = max([int(x.get("version_number") or 0) for x in versions_data.get("versions", [])] + [0]) + 1
        version_id = f"dataset-v{version_number:04d}-{uuid.uuid4().hex[:8]}"
        snapshot = {
            "version_id": version_id, "version_number": version_number, "name": body.name.strip(),
            "notes": body.notes, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "status": "staged", "annotation_count": len(selected),
            "box_count": sum(len(x.get("boxes") or []) for x in selected),
            "source_video_count": len({str(x.get("video_id") or x.get("job_id") or x.get("id")) for x in selected}),
            "lighting_distribution": {condition: sum(1 for x in selected if str(x.get("lighting_condition") or "unknown") == condition)
                                      for condition in sorted({str(x.get("lighting_condition") or "unknown") for x in selected})},
            "class_names": sorted({str(box.get("class_name") or "object") for x in selected for box in x.get("boxes", [])}),
            "annotations": json.loads(json.dumps(selected)),
        }
        versions_data.setdefault("versions", []).append(snapshot)
        _write_dataset_versions(versions_data)
    if int(snapshot.get("source_video_count") or 0) >= 3:
        _schedule_yolox_auto_training(version_id)
        refreshed = _read_dataset_versions()
        snapshot = next((x for x in refreshed.get("versions", []) if x.get("version_id") == version_id), snapshot)
    else:
        _dataset_version_auto_state(version_id, "waiting_for_three_sources",
            auto_training_reason="Training otomatis memerlukan minimal tiga video/sesi sumber independen dengan bounding box yang sudah disetujui.")
        snapshot["auto_training_status"] = "waiting_for_three_sources"
    return {k: v for k, v in snapshot.items() if k != "annotations"}


@router.post("/datasets/versions/{version_id}/activate")
def activate_dataset_version(version_id: str):
    with _lock:
        data = _read_dataset_versions()
        row = next((x for x in data.get("versions", []) if x.get("version_id") == version_id), None)
        if not row:
            raise HTTPException(404, "Versi dataset tidak ditemukan.")
        data["active_version_id"] = version_id
        row["status"] = "active"
        row["activated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for other in data.get("versions", []):
            if other.get("version_id") != version_id and other.get("status") == "active":
                other["status"] = "archived"
        _write_dataset_versions(data)
    return {"activated": True, "active_version_id": version_id,
            "message": "Versi dataset aktif untuk referensi/export. Bobot model produksi tidak berubah otomatis; lakukan training dan validasi terpisah."}


@router.get("/datasets/versions/{version_id}/export")
def export_dataset_version(version_id: str):
    """Export group-split COCO + YOLO labels, with train-only mild lighting balance."""
    with _lock:
        data = _read_dataset_versions()
        version = next((x for x in data.get("versions", []) if x.get("version_id") == version_id), None)
        if not version:
            raise HTTPException(404, "Versi dataset tidak ditemukan.")
        snapshot = json.loads(json.dumps(version))
    annotations = snapshot.get("annotations") or []
    classes = sorted({str(box.get("class_name") or "object") for row in annotations for box in row.get("boxes", [])})
    if not classes:
        raise HTTPException(400, "Versi dataset tidak memiliki kelas anotasi.")
    export_root = _annotation_dir() / "exports"
    export_root.mkdir(parents=True, exist_ok=True)
    zip_path = export_root / f"{version_id}.zip"
    temp_root = export_root / f".build_{uuid.uuid4().hex}"
    temp_root.mkdir(parents=True, exist_ok=True)
    try:
        # Keep all frames from the same source video in one split to prevent
        # adjacent-frame leakage between train/validation/test.
        from ..services.shared_ai.drone_evaluation_lab import source_video_split
        groups = sorted({str(row.get("video_id") or row.get("job_id") or row.get("id")) for row in annotations})
        split_by_group = source_video_split(version_id, groups)
        split_names = {"train": "train2017", "val": "val2017", "test": "test2017"}
        class_index = {name: index for index, name in enumerate(classes)}
        categories = [{"id": i + 1, "name": name, "supercategory": "object"} for i, name in enumerate(classes)]
        coco = {name: {"info": {"description": "Drone Video Platform reviewed video dataset", "version": version_id},
                       "licenses": [], "images": [], "annotations": [], "categories": categories}
                for name in split_names}
        for split, dirname in split_names.items():
            (temp_root / dirname).mkdir(parents=True, exist_ok=True)
            (temp_root / "images" / split).mkdir(parents=True, exist_ok=True)  # YOLO-format compatibility
            (temp_root / "labels" / split).mkdir(parents=True, exist_ok=True)
        lighting_counts = {k: 0 for k in split_names}
        class_counts = {k: {name: 0 for name in classes} for k in split_names}
        image_rows = []
        image_id = 1
        ann_id = 1
        for index, row in enumerate(annotations):
            _, _, frame_path = _resolve_import_frame(str(row.get("job_id")), str(row.get("video_id")), str(row.get("frame_filename")))
            group = str(row.get("video_id") or row.get("job_id") or row.get("id"))
            split = split_by_group.get(group, "train")
            lighting = str(row.get("lighting_condition") or "unknown").casefold()
            if lighting == "unknown":
                try:
                    frame = cv2.imread(str(frame_path), cv2.IMREAD_COLOR)
                    from ..services.visual_condition import assess_video_frames
                    lighting = str((assess_video_frames([frame]) if frame is not None else {}).get("condition") or "unknown")
                except Exception:
                    lighting = "unknown"
            lighting_counts[split] += 1
            digest = hashlib.sha256(f"{row.get('id')}|{row.get('frame_sha256') or frame_path.name}".encode()).hexdigest()
            stem = f"frame_{index:07d}_{digest[:8]}"
            image_name = stem + ".jpg"
            frame = cv2.imread(str(frame_path), cv2.IMREAD_COLOR)
            if frame is None:
                continue
            out_path = temp_root / split_names[split] / image_name
            if not cv2.imwrite(str(out_path), frame, [cv2.IMWRITE_JPEG_QUALITY, 96]):
                raise HTTPException(500, f"Frame {frame_path.name} gagal ditulis ke dataset.")
            shutil.copy2(out_path, temp_root / "images" / split / image_name)
            h, w = frame.shape[:2]
            # YOLOX COCODataset prepends the split folder (`name`) to file_name.
            image_record = {"id": image_id, "file_name": image_name,
                            "width": w, "height": h, "video_id": group,
                            "lighting_condition": lighting, "source_annotation_id": row.get("id"),
                            "is_synthetic": False}
            coco[split]["images"].append(image_record)
            label_lines = []
            for box in row.get("boxes", []):
                cls_name = str(box.get("class_name") or "object")
                x = float(box["x"]); y = float(box["y"]); bw = float(box["width"]); bh = float(box["height"])
                x = max(0.0, min(1.0, x)); y = max(0.0, min(1.0, y))
                bw = max(0.0, min(1.0 - x, bw)); bh = max(0.0, min(1.0 - y, bh))
                if bw <= 0 or bh <= 0: continue
                cx, cy = x + bw / 2, y + bh / 2
                label_lines.append(f"{class_index[cls_name]} {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f}")
                coco[split]["annotations"].append({"id": ann_id, "image_id": image_id,
                    "category_id": class_index[cls_name] + 1,
                    "bbox": [x * w, y * h, bw * w, bh * h], "area": bw * w * bh * h,
                    "iscrowd": 0, "segmentation": []})
                class_counts[split][cls_name] += 1
                ann_id += 1
            (temp_root / "labels" / split / f"{stem}.txt").write_text("\n".join(label_lines) + ("\n" if label_lines else ""), encoding="utf-8")
            image_rows.append({"split": split, "lighting": lighting, "image_path": out_path,
                               "labels": list(label_lines), "image_id": image_id, "group": group})
            image_id += 1
        # Mild brightness/contrast variants only for training images. Validation
        # and test stay untouched. The cap prevents synthetic data dominating originals.
        train_by_light: dict[str, list[dict]] = {}
        for item in image_rows:
            if item["split"] == "train": train_by_light.setdefault(item["lighting"], []).append(item)
        nonzero = [len(v) for v in train_by_light.values() if v]
        target = max(nonzero, default=0)
        synthetic_count = 0
        if len(train_by_light) > 1 and target > 0:
            for light, rows in sorted(train_by_light.items(), key=lambda kv: len(kv[1])):
                deficit = min(target - len(rows), len(rows) * 2)
                if deficit <= 0: continue
                variants = [(0.88, -3), (1.12, 3)]
                for j in range(deficit):
                    source = rows[j % len(rows)]
                    gamma, beta = variants[j % len(variants)]
                    image = cv2.imread(str(source["image_path"]), cv2.IMREAD_COLOR)
                    if image is None: continue
                    adjusted = cv2.convertScaleAbs(image, alpha=gamma, beta=beta)
                    syn_id = image_id
                    syn_name = f"balanced_{syn_id:07d}_{light}.jpg"
                    syn_path = temp_root / "train2017" / syn_name
                    if not cv2.imwrite(str(syn_path), adjusted, [cv2.IMWRITE_JPEG_QUALITY, 95]): continue
                    shutil.copy2(syn_path, temp_root / "images" / "train" / syn_name)
                    h, w = adjusted.shape[:2]
                    coco["train"]["images"].append({"id": syn_id, "file_name": syn_name,
                        "width": w, "height": h, "video_id": source["group"],
                        "lighting_condition": light, "is_synthetic": True})
                    label_lines = source["labels"]
                    (temp_root / "labels" / "train" / f"{Path(syn_name).stem}.txt").write_text(
                        "\n".join(label_lines) + ("\n" if label_lines else ""), encoding="utf-8")
                    # Clone source annotations with new image_id; geometry is unchanged.
                    source_ann = [a for a in coco["train"]["annotations"] if a["image_id"] == source["image_id"]]
                    for a in source_ann:
                        copied = dict(a); copied["id"] = ann_id; copied["image_id"] = syn_id
                        coco["train"]["annotations"].append(copied); ann_id += 1
                    image_id += 1; synthetic_count += 1
        for split in split_names:
            (temp_root / "annotations").mkdir(parents=True, exist_ok=True)
            (temp_root / "annotations" / f"instances_{split_names[split]}.json").write_text(
                json.dumps(coco[split], ensure_ascii=False), encoding="utf-8")
        names_json = json.dumps(classes, ensure_ascii=False)
        (temp_root / "classes.json").write_text(names_json, encoding="utf-8")
        (temp_root / "data.yaml").write_text(
            f"path: .\ntrain: images/train\nval: images/val\ntest: images/test\nnames: {names_json}\n", encoding="utf-8")
        distinct_groups = len(groups)
        training_ready = distinct_groups >= 3 and bool(coco["train"]["images"] and coco["val"]["images"] and coco["test"]["images"])
        manifest = {
            "version_id": version_id, "name": snapshot.get("name"), "class_names": classes,
            "annotation_count": len(annotations), "box_count": sum(len(x.get("boxes") or []) for x in annotations),
            "source_video_groups": distinct_groups, "split_by_source_video": split_by_group,
            "split_counts": {k: len(coco[k]["images"]) for k in split_names},
            "lighting_counts_before_augmentation": lighting_counts,
            "class_counts": class_counts, "synthetic_lighting_variants": synthetic_count,
            "training_ready": training_ready,
            "training_block_reason": None if training_ready else "Diperlukan minimal 3 video/sesi sumber independen agar train, validation, dan test terpisah.",
            "balancing_note": "Augmentasi gamma/brightness ringan hanya pada train; tidak mengubah validation/test dan tidak menambah ground-truth baru.",
            "annotations": [{k: v for k, v in row.items() if k != "frame_path"} for row in annotations],
        }
        (temp_root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        readme = ("YOLOX COCO dataset\n" + f"Version: {version_id}\n" +
                  f"Independent source videos: {distinct_groups}\n" +
                  f"Training ready: {training_ready}\n" +
                  "No synthetic samples are placed in validation or test. Keep the test split untouched until final evaluation.\n")
        (temp_root / "README_TRAINING.txt").write_text(readme, encoding="utf-8")
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path in temp_root.rglob("*"):
                if path.is_file(): archive.write(path, path.relative_to(temp_root).as_posix())
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
    return FileResponse(str(zip_path), media_type="application/zip", filename=f"{version_id}.zip")


class YOLOXTrainRequest(BaseModel):
    epochs: int = Field(default=30, ge=5, le=300)
    batch_size: int = Field(default=4, ge=1, le=16)
    workers: int = Field(default=2, ge=0, le=8)


class RTDETRv4TrainRequest(BaseModel):
    epochs: int = Field(default=58, ge=5, le=300)
    batch_size: int = Field(default=2, ge=1, le=8)
    workers: int = Field(default=2, ge=0, le=8)


@router.get("/rtdetrv4/training/status")
def rtdetrv4_training_status():
    root = paths.models / "rtdetrv4_training_jobs"
    root.mkdir(parents=True, exist_ok=True)
    jobs = []
    for status_file in sorted(root.glob("*/status.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
        try:
            row = json.loads(status_file.read_text(encoding="utf-8"))
            row["job_id"] = status_file.parent.name
            log_path = status_file.parent / "training.log"
            if log_path.is_file():
                row["log_tail"] = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:])
            jobs.append(row)
        except Exception:
            continue
    active = next((row for row in jobs if row.get("status") in {"preparing", "installing", "validating", "training", "evaluating"}), None)
    return {"running": bool(active), "active_job": active, "jobs": jobs,
            "runtime_dir": str(paths.models / "rtdetrv4_training_runtime"),
            "policy": "Candidate only; no automatic production promotion before independent source-video QA."}


@router.post("/datasets/versions/{version_id}/train-rtdetrv4")
def start_rtdetrv4_training(version_id: str, body: RTDETRv4TrainRequest):
    global _rtdetrv4_training_process
    with _rtdetrv4_training_lock:
        status_root = paths.models / "rtdetrv4_training_jobs"
        status_root.mkdir(parents=True, exist_ok=True)
        for status_file in status_root.glob("*/status.json"):
            try:
                prior = json.loads(status_file.read_text(encoding="utf-8"))
                if prior.get("status") in {"preparing", "installing", "validating", "training", "evaluating"}:
                    pid = int(prior.get("pid") or 0)
                    alive = False
                    if pid:
                        try: os.kill(pid, 0); alive = True
                        except OSError: pass
                    if alive:
                        raise HTTPException(409, f"Training RT-DETRv4 {status_file.parent.name} masih berjalan.")
                    prior.update({"status": "interrupted", "stage": "Worker training terputus; kandidat tidak dipromosikan."})
                    status_file.write_text(json.dumps(prior, ensure_ascii=False, indent=2), encoding="utf-8")
            except HTTPException:
                raise
            except Exception:
                continue
        # Keep all detector training frameworks serialized to avoid CUDA/RAM contention.
        for other_root in (paths.models / "yolox_training_jobs",):
            for prior_status in (other_root.glob("*/status.json") if other_root.exists() else []):
                try:
                    prior = json.loads(prior_status.read_text(encoding="utf-8"))
                    if prior.get("status") in {"preparing", "installing", "training", "exporting", "evaluating"}:
                        pid = int(prior.get("pid") or 0)
                        if pid:
                            try: os.kill(pid, 0)
                            except OSError: continue
                        raise HTTPException(409, "Training YOLOX sedang aktif; tunggu selesai sebelum menjalankan RT-DETRv4.")
                except HTTPException: raise
                except Exception: continue
        cuda_ready, cuda_reason = _cuda_training_available()
        if not cuda_ready:
            raise HTTPException(409, "Training RT-DETRv4-S membutuhkan GPU NVIDIA CUDA. " + cuda_reason)
        export_response = export_dataset_version(version_id)
        zip_path = Path(getattr(export_response, "path", ""))
        if not zip_path.is_file():
            raise HTTPException(500, "Ekspor dataset untuk RT-DETRv4 tidak berhasil dibuat.")
        try:
            with zipfile.ZipFile(zip_path) as archive:
                manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        except Exception as exc:
            raise HTTPException(400, f"Manifest dataset tidak valid: {type(exc).__name__}: {str(exc)[:200]}") from exc
        if not manifest.get("training_ready") or int(manifest.get("source_video_groups") or 0) < 3:
            raise HTTPException(400, manifest.get("training_block_reason") or "Diperlukan minimal tiga video sumber independen.")
        job_id = f"rtdetrv4-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
        job_dir = status_root / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        status_path = job_dir / "status.json"
        status_path.write_text(json.dumps({"status":"preparing","progress":0,"stage":"Menyiapkan fine-tuning RT-DETRv4-S",
            "dataset_version_id":version_id,"dataset_zip":str(zip_path),"dataset_license":manifest.get("dataset_license"),
            "created_at":datetime.now(timezone.utc).isoformat(),"framework":"LibreYOLO"},ensure_ascii=False,indent=2),encoding="utf-8")
        log_handle = (job_dir / "training.log").open("a",encoding="utf-8")
        script = ROOT_DIR / "training" / "rtdetrv4" / "train_local.py"
        command = [sys.executable,str(script),"--dataset-zip",str(zip_path),"--job-dir",str(job_dir),
                   "--runtime-dir",str(paths.models / "rtdetrv4_training_runtime"),"--epochs",str(body.epochs),
                   "--batch-size",str(body.batch_size),"--workers",str(body.workers)]
        try:
            _rtdetrv4_training_process = subprocess.Popen(command,cwd=str(ROOT_DIR),stdout=log_handle,
                stderr=subprocess.STDOUT,creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name=="nt" else 0))
        except Exception as exc:
            log_handle.close()
            raise HTTPException(500,f"Tidak dapat memulai training RT-DETRv4-S: {type(exc).__name__}: {str(exc)[:300]}") from exc
        log_handle.close()
        status = json.loads(status_path.read_text(encoding="utf-8")); status.update({"job_id":job_id,"pid":_rtdetrv4_training_process.pid})
        status_path.write_text(json.dumps(status,ensure_ascii=False,indent=2),encoding="utf-8")
        try:
            from ..services import telegram_alerts
            telegram_alerts.enqueue_message(f"UAIP · TRAINING RT-DETRv4 DIMULAI\nDataset version: {version_id}\nJob: {job_id}", dedupe_key=f"rtdetrv4-training-start:{job_id}")
        except Exception: pass
        threading.Thread(target=_notify_external_rtdetrv4_completion,
            args=(job_id, _rtdetrv4_training_process, status_path, f"Dataset version {version_id}", "catalog", version_id),
            daemon=True, name=f"rtdetrv4-notify-{job_id}").start()
        return {"job_id":job_id,"pid":_rtdetrv4_training_process.pid,"status":"preparing",
                "message":"Fine-tuning RT-DETRv4-S dimulai pada runtime terisolasi. Kandidat tidak akan aktif otomatis sebelum evaluasi independen dan kompatibilitas inference lulus."}


def _notify_external_rtdetrv4_completion(job_id: str, process, status_path: Path, dataset_name: str, dataset_id: str, version: str):
    try:
        while process.poll() is None:
            time.sleep(5)
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception:
            status = {"status": "failed", "stage": "Status file training tidak dapat dibaca."}
        final_state = str(status.get("status") or ("completed" if process.returncode == 0 else "failed"))
        metrics = status.get("metrics") or status.get("evaluation") or {}
        message = (f"UAIP · TRAINING {'SELESAI' if final_state == 'completed' else 'GAGAL/TERHENTI'}\n"
                   f"Dataset: {dataset_name} ({dataset_id}:{version})\nModel: RT-DETRv4-S\nJob: {job_id}\n"
                   f"Status: {final_state} · {status.get('stage') or '—'}\n"
                   f"Evaluasi: {json.dumps(metrics, ensure_ascii=False)[:700]}")
        try:
            from ..services import telegram_alerts
            telegram_alerts.enqueue_message(message, dedupe_key=f"dataset-training-finished:{job_id}:{final_state}")
        except Exception:
            pass
    except Exception as exc:
        log.warning("Training completion notifier failed: %s", type(exc).__name__)


@router.post("/external-datasets/{dataset_id}/{version}/train-rtdetrv4")
def start_external_dataset_rtdetrv4_training(dataset_id: str, version: str, body: RTDETRv4TrainRequest):
    """Train RT-DETRv4-S from a verified external YOLO dataset package.

    The source dataset is never modified. The dataset must have passed the
    Dataset Manager checks and the operator must attest source-grouped splits.
    Research-only data can be trained for research but is not production-promotable.
    """
    global _rtdetrv4_training_process
    from ..services import dataset_manager
    try:
        dataset = dataset_manager.get_dataset(dataset_id, version)
    except (KeyError, ValueError) as exc:
        raise HTTPException(404, str(exc)) from exc
    if not dataset.get("training_ready") or dataset.get("status") != "prepared":
        raise HTTPException(409, "Dataset belum berstatus prepared dan training_ready. Jalankan verifikasi, ekstraksi, serta persiapan dataset terlebih dahulu.")
    if dataset.get("license_status") not in {"commercial_allowed", "research_only"}:
        raise HTTPException(403, "Status lisensi belum mengizinkan training. Lengkapi review hak penggunaan dataset terlebih dahulu.")
    package = Path(str(dataset.get("training_package_path") or "")).resolve(strict=True)
    processed_root = (paths.data / "datasets" / "processed").resolve()
    if not package.is_dir() or not package.is_relative_to(processed_root) or not (package / "manifest.json").is_file() or not (package / "data.yaml").is_file():
        raise HTTPException(409, "Paket training eksternal tidak ditemukan atau berada di luar storage Dataset Manager.")
    with _rtdetrv4_training_lock:
        status_root = paths.models / "rtdetrv4_training_jobs"
        status_root.mkdir(parents=True, exist_ok=True)
        active_states = {"preparing", "installing", "validating", "training", "evaluating"}
        for prior_status in status_root.glob("*/status.json"):
            try:
                prior = json.loads(prior_status.read_text(encoding="utf-8"))
                if prior.get("status") in active_states:
                    pid = int(prior.get("pid") or 0)
                    alive = False
                    if pid:
                        try: os.kill(pid, 0); alive = True
                        except OSError: pass
                    if alive:
                        raise HTTPException(409, f"Training RT-DETRv4 {prior_status.parent.name} masih berjalan.")
                    prior.update({"status": "interrupted", "stage": "Worker training terputus; kandidat tidak dipromosikan."})
                    prior_status.write_text(json.dumps(prior, ensure_ascii=False, indent=2), encoding="utf-8")
            except HTTPException:
                raise
            except Exception:
                continue
        for other_root in (paths.models / "yolox_training_jobs",):
            for prior_status in (other_root.glob("*/status.json") if other_root.exists() else []):
                try:
                    prior = json.loads(prior_status.read_text(encoding="utf-8"))
                    if prior.get("status") in active_states:
                        pid = int(prior.get("pid") or 0)
                        if pid:
                            try: os.kill(pid, 0)
                            except OSError: continue
                        raise HTTPException(409, "Training YOLOX sedang aktif; tunggu selesai sebelum menjalankan RT-DETRv4.")
                except HTTPException:
                    raise
                except Exception:
                    continue
        cuda_ready, cuda_reason = _cuda_training_available()
        if not cuda_ready:
            raise HTTPException(409, "Training RT-DETRv4-S membutuhkan GPU NVIDIA CUDA. " + cuda_reason)
        job_id = f"rtdetrv4-ext-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
        job_dir = status_root / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        status_path = job_dir / "status.json"
        status_path.write_text(json.dumps({
            "status": "preparing", "progress": 0, "stage": "Menyiapkan training dataset eksternal",
            "dataset_id": dataset_id, "dataset_version": version,
            "dataset_package": str(package), "dataset_license": dataset.get("license"),
            "license_status": dataset.get("license_status"),
            "production_promotion_allowed": dataset.get("license_status") == "commercial_allowed",
            "source_group_count_declared": dataset.get("source_video_groups"),
            "source_grouping_attested": bool(dataset.get("preparation", {}).get("source_grouping_confirmed")),
            "created_at": datetime.now(timezone.utc).isoformat(), "framework": "LibreYOLO / RT-DETRv4-S",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        log_handle = (job_dir / "training.log").open("a", encoding="utf-8")
        script = ROOT_DIR / "training" / "rtdetrv4" / "train_local.py"
        command = [sys.executable, str(script), "--dataset-dir", str(package), "--job-dir", str(job_dir),
                   "--runtime-dir", str(paths.models / "rtdetrv4_training_runtime"),
                   "--epochs", str(body.epochs), "--batch-size", str(body.batch_size), "--workers", str(body.workers)]
        try:
            _rtdetrv4_training_process = subprocess.Popen(command, cwd=str(ROOT_DIR), stdout=log_handle,
                stderr=subprocess.STDOUT, creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0))
        except Exception as exc:
            log_handle.close()
            raise HTTPException(500, f"Tidak dapat memulai training dataset eksternal: {type(exc).__name__}: {str(exc)[:300]}") from exc
        log_handle.close()
        status = json.loads(status_path.read_text(encoding="utf-8"))
        status.update({"job_id": job_id, "pid": _rtdetrv4_training_process.pid})
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            from ..services import telegram_alerts
            telegram_alerts.enqueue_message(
                f"UAIP · TRAINING DIMULAI\nDataset: {dataset.get('name')} ({dataset_id}:{version})\nModel: RT-DETRv4-S\nLisensi: {dataset.get('license_status')}\nJob: {job_id}",
                dedupe_key=f"dataset-training-start:{job_id}")
        except Exception:
            pass
        threading.Thread(target=_notify_external_rtdetrv4_completion,
            args=(job_id, _rtdetrv4_training_process, status_path, str(dataset.get("name") or dataset_id), dataset_id, version),
            daemon=True, name=f"rtdetrv4-external-notify-{job_id}").start()
        return {"job_id": job_id, "pid": _rtdetrv4_training_process.pid, "status": "preparing",
                "dataset_id": dataset_id, "dataset_version": version,
                "production_promotion_allowed": dataset.get("license_status") == "commercial_allowed",
                "message": "Fine-tuning RT-DETRv4-S dimulai. Source dataset tidak diubah; kandidat tetap menunggu evaluasi independen dan quality gate sebelum dapat dipromosikan."}


@router.get("/yolox/training/status")
def yolox_training_status():
    jobs_root = paths.models / "yolox_training_jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    jobs = []
    for status_file in sorted(jobs_root.glob("*/status.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
        try:
            row = json.loads(status_file.read_text(encoding="utf-8"))
            if row.get("status") in {"preparing", "installing", "training", "exporting", "evaluating"}:
                pid = int(row.get("pid") or 0)
                if pid:
                    try: os.kill(pid, 0)
                    except OSError:
                        row.update({"status": "interrupted", "stage": "Proses training terhenti sebelum menulis status akhir."})
                        status_file.write_text(json.dumps(row, indent=2), encoding="utf-8")
            row["job_id"] = status_file.parent.name
            log_path = status_file.parent / "training.log"
            if log_path.is_file():
                row["log_tail"] = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-25:])
            jobs.append(row)
        except Exception:
            continue
    running = next((row for row in jobs if row.get("status") in {"preparing", "installing", "training", "exporting", "evaluating"}), None)
    return {"running": bool(running), "active_job": running, "jobs": jobs,
            "runtime_dir": str(paths.models / "yolox_training_runtime"),
            "model_output_dir": str(paths.models / "trained")}


@router.post("/datasets/versions/{version_id}/train-yolox")
def start_yolox_training(version_id: str, body: YOLOXTrainRequest):
    global _yolox_training_process
    with _yolox_training_lock:
        if _yolox_training_process and _yolox_training_process.poll() is None:
            raise HTTPException(409, "Training YOLOX lain sedang berjalan. Pantau job aktif terlebih dahulu.")
        active_states = {"preparing", "installing", "training", "exporting", "evaluating"}
        jobs_root = paths.models / "yolox_training_jobs"
        for prior_status in (jobs_root.glob("*/status.json") if jobs_root.exists() else []):
            try:
                prior = json.loads(prior_status.read_text(encoding="utf-8"))
                pid = int(prior.get("pid") or 0)
                alive = False
                if pid > 0:
                    try:
                        os.kill(pid, 0)
                        alive = True
                    except OSError:
                        alive = False
                if prior.get("status") in active_states and alive:
                    raise HTTPException(409, f"Training YOLOX {prior_status.parent.name} masih berjalan (PID {pid}).")
                if prior.get("status") in active_states and not alive:
                    prior.update({"status": "interrupted", "stage": "Proses training terputus; aman untuk memulai job baru."})
                    prior_status.write_text(json.dumps(prior, indent=2), encoding="utf-8")
            except HTTPException:
                raise
            except Exception:
                continue
        dataset_dir = None
        zip_path = None
        # Dataset operator: group split by source video, mild lighting augmentation train-only.
        export_response = export_dataset_version(version_id)
        zip_path = Path(getattr(export_response, "path", ""))
        if not zip_path.is_file():
            raise HTTPException(500, "Dataset export tidak berhasil dibuat.")
        try:
            with zipfile.ZipFile(zip_path) as archive:
                manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        except Exception as exc:
            raise HTTPException(400, f"Manifest dataset tidak valid: {exc}") from exc
        if not manifest.get("training_ready"):
            raise HTTPException(400, manifest.get("training_block_reason") or "Dataset belum siap training.")
        job_id = f"yolox-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
        job_dir = paths.models / "yolox_training_jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        status_path = job_dir / "status.json"
        status_path.write_text(json.dumps({"status": "preparing", "progress": 0, "stage": "Menyiapkan training lokal",
            "dataset_version_id": version_id, "dataset_zip": str(zip_path) if zip_path else None,
            "dataset_dir": str(dataset_dir) if dataset_dir else None,
            "dataset_license": manifest.get("dataset_license"),
            "created_at": datetime.now(timezone.utc).isoformat()}, indent=2), encoding="utf-8")
        log_handle = (job_dir / "training.log").open("a", encoding="utf-8")
        script = ROOT_DIR / "training" / "yolox" / "train_local.py"
        dataset_args = ["--dataset-dir", str(dataset_dir)] if dataset_dir else ["--dataset-zip", str(zip_path)]
        command = [sys.executable, str(script), *dataset_args, "--job-dir", str(job_dir),
                   "--data-root", str(paths.data), "--epochs", str(body.epochs),
                   "--batch-size", str(body.batch_size), "--workers", str(body.workers)]
        try:
            _yolox_training_process = subprocess.Popen(command, cwd=str(ROOT_DIR), stdout=log_handle,
                stderr=subprocess.STDOUT, creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0))
        except Exception as exc:
            log_handle.close()
            raise HTTPException(500, f"Tidak dapat memulai training lokal: {exc}") from exc
        # Parent retains the process handle; the child writes durable status independently.
        log_handle.close()
        status = json.loads(status_path.read_text(encoding="utf-8"))
        status.update({"job_id": job_id, "pid": _yolox_training_process.pid})
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            from ..services import telegram_alerts
            telegram_alerts.enqueue_message(f"UAIP · TRAINING YOLOX DIMULAI\nDataset version: {version_id}\nJob: {job_id}", dedupe_key=f"yolox-training-start:{job_id}")
        except Exception: pass
        monitor = threading.Thread(target=_monitor_yolox_training, args=(job_id,),
                                   name=f"yolox-monitor-{job_id}", daemon=True)
        _yolox_monitor_threads[job_id] = monitor
        monitor.start()
        return status


class YOLOXPromoteRequest(BaseModel):
    confirmation: str = Field(..., min_length=1, max_length=40)
    enable: bool = Field(default=False)


@router.post("/yolox/jobs/{job_id}/promote")
def promote_yolox_model(job_id: str, body: YOLOXPromoteRequest):
    if body.confirmation != "TINJAU DAN DAFTARKAN MODEL":
        raise HTTPException(400, 'Ketik persis "TINJAU DAN DAFTARKAN MODEL" untuk mendaftarkan kandidat.')
    try:
        return _register_yolox_model(job_id, enable=body.enable, automatic=False)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def profiles_for_location(location: str | list[str] | tuple[str, ...] | None) -> list[dict]:
    """Ambil referensi untuk nama lokasi induk dan/atau nama simpul.

    Pencocokan memakai slug persis (bukan substring) agar contoh Pelabuhan A
    tidak ikut diterapkan ke Pelabuhan AB. Satu file yang diasosiasikan ke
    beberapa label tetap dikembalikan satu kali per label/jenis.
    """
    if isinstance(location, str):
        requested = [location]
    else:
        requested = list(location or [])
    keys = {_slug(str(value)).casefold() for value in requested if value and str(value).strip()}
    if not keys:
        return []
    with _lock:
        data = _read()
    out: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for item in data.get("examples", []):
        if not item.get("features"):
            continue
        associations = item.get("associations") or [{
            "location": item.get("reference_location", item.get("location", "")),
            "location_parent": item.get("location", ""), "area": item.get("area", ""),
            "example_type": item.get("example_type", "place"), "notes": item.get("notes", ""),
        }]
        for assoc in associations:
            label = str(assoc.get("location", ""))
            match_keys = {_slug(label).casefold(), _slug(str(assoc.get("location_parent", ""))).casefold(),
                          _slug(str(assoc.get("area", ""))).casefold()}
            if not (match_keys & keys):
                continue
            kind = "place"  # Ignore legacy semantic categories; all references are positive location/area exemplars.
            marker = (str(item.get("sha256", item.get("id", ""))), kind, _slug(label).casefold())
            if marker in seen:
                continue
            seen.add(marker)
            out.append({**item["features"], "reference_type": kind,
                        "notes": assoc.get("notes", item.get("notes", "")),
                        "reference_location": label, "location_parent": assoc.get("location_parent", item.get("location", "")),
                        "area": assoc.get("area", item.get("area", "")), "reference_id": item.get("id"),
                        "reference_source": item.get("reference_source", "manual_input"),
                        "reference_weight": float(item.get("reference_weight", 1.0) or 1.0)})
    return out


@router.get("/export")
def export_reference_dataset():
    """Export dataset referensi visual berlabel ke JSONL; ini bahan pelatihan, bukan model weights."""
    with _lock: data = _read()
    out = paths.dataset / "reference_bank_training.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    lines=[]
    for item in data.get("examples", []):
        for assoc in item.get("associations") or [{"location": item.get("reference_location", item.get("location", "")),
                 "area": item.get("area", ""), "example_type": item.get("example_type", "place"), "notes": item.get("notes", "") }]:
            row={"id":item.get("id"),"sha256":item.get("sha256"),"file":item.get("path"),
                 "location":assoc.get("location",item.get("reference_location",item.get("location"))),
                 "location_parent":assoc.get("location_parent",item.get("location")),
                 "area":assoc.get("area",item.get("area","")),
                 "label":assoc.get("location",item.get("reference_location",item.get("location"))),
                 "label_type":"location_area_reference",
                 "notes":assoc.get("notes",item.get("notes","")),
                 "features":item.get("features",{}),"created_at":item.get("created_at")}
            lines.append(json.dumps(row,ensure_ascii=False))
    out.write_text("\n".join(lines)+("\n" if lines else ""),encoding="utf-8")
    return {"records":len(lines),"file":str(out),"note":"JSONL berisi label lokasi/area dan fitur referensi positif. Ini bukan dataset bounding box dan tidak otomatis mengubah bobot model."}


