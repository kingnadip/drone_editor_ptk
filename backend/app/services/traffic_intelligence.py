"""Local traffic detection, tracking, calibration and queue-length measurement.

Meter values are returned ONLY when a user-supplied planar calibration and road
centerline are valid and the footage appears static enough for that calibration.
No cloud API or login is used. A detector must be locally installed/available.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from ..core.config import paths
from ..core.logging_setup import get_logger
from ..database import db
from .visual_evidence_contract import VISUAL_EVIDENCE_CONTRACT, matches_current_file

log = get_logger("traffic_intelligence")
BASE_DIR = paths.data / "intelligence"
CALIBRATION_DIR = BASE_DIR / "calibrations"
REPORT_DIR = BASE_DIR / "traffic_reports"
JOB_STATE_FILE = BASE_DIR / "traffic_jobs.json"
_LOCK = threading.RLock()
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="traffic-ai")
_JOBS: dict[str, dict] = {}


def _ensure_dirs() -> None:
    CALIBRATION_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    JOB_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)


def _read_job_state() -> dict:
    """SQLite is authoritative; JSON remains a migration/recovery mirror."""
    _ensure_dirs()
    try:
        records = db.query("SELECT job_id, payload_json AS payload_text FROM transport_ai_jobs ORDER BY updated_at DESC")
        if records:
            restored = {}
            for record in records:
                try:
                    value = json.loads(record.get("payload_text") or "{}")
                    if isinstance(value, dict):
                        restored[str(record["job_id"])] = value
                except (TypeError, ValueError):
                    continue
            # Preserve any job written to the legacy mirror during a DB outage.
            try:
                mirror = json.loads(JOB_STATE_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                mirror = {}
            if isinstance(mirror, dict):
                for legacy_id, legacy_row in mirror.items():
                    if str(legacy_id) not in restored and isinstance(legacy_row, dict):
                        restored[str(legacy_id)] = legacy_row
                        db.execute("INSERT INTO transport_ai_jobs(job_id,status,payload_json,created_at,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(job_id) DO NOTHING",
                                   (str(legacy_id), str(legacy_row.get("status") or "unknown"), json.dumps(legacy_row, ensure_ascii=False, default=str),
                                    str(legacy_row.get("created_at") or ""), str(legacy_row.get("updated_at") or legacy_row.get("created_at") or "")))
            return restored
    except Exception as exc:
        log.debug("SQLite transport_ai_jobs belum siap; gunakan JSON mirror: %s", exc)
    try:
        value = json.loads(JOB_STATE_FILE.read_text(encoding="utf-8"))
        value = value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}
    # Copy-only migration from the pre-Rev76 JSON index.
    try:
        for job_id, row in value.items():
            if not isinstance(row, dict):
                continue
            db.execute("INSERT INTO transport_ai_jobs(job_id,status,payload_json,created_at,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(job_id) DO NOTHING",
                       (str(job_id), str(row.get("status") or "unknown"), json.dumps(row, ensure_ascii=False, default=str),
                        str(row.get("created_at") or ""), str(row.get("updated_at") or row.get("created_at") or "")))
    except Exception as exc:
        log.debug("Migrasi transport_ai_jobs ke SQLite tertunda: %s", exc)
    return value


def _save_job_state(job_id: str, values: dict) -> None:
    """Atomically persist small job metadata; full reports live in traffic_reports."""
    _ensure_dirs()
    data = _read_job_state()
    safe_id = _safe_key(job_id)
    compact = {k: v for k, v in values.items() if k not in {"report"}}
    data[safe_id] = compact
    # SQLite stores every job state independently of the bounded JSON mirror.
    try:
        db.execute("INSERT INTO transport_ai_jobs(job_id,status,payload_json,created_at,updated_at) VALUES(?,?,?,?,?) "
                   "ON CONFLICT(job_id) DO UPDATE SET status=excluded.status,payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                   (safe_id, str(compact.get("status") or "unknown"), json.dumps(compact, ensure_ascii=False, default=str),
                    str(compact.get("created_at") or ""), str(compact.get("updated_at") or compact.get("created_at") or "")))
    except Exception as exc:
        log.warning("Status Transport AI tidak dapat ditulis ke SQLite; mirror JSON tetap disimpan: %s", exc)
    # Bound only the JSON mirror; SQLite retains the full durable job index.
    if len(data) > 2000:
        ordered = sorted(data.items(), key=lambda item: str(item[1].get("updated_at") or item[1].get("created_at") or ""), reverse=True)
        data = dict(ordered[:2000])
    temp = JOB_STATE_FILE.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, JOB_STATE_FILE)


def _safe_key(value: str) -> str:
    import re
    token = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "")).strip("_")
    if not token:
        raise ValueError("Kode simpul/kamera wajib diisi.")
    return token[:90]


def _tracking_identity_continuity(camera_transform_failures: int, sampled_frames: int) -> dict[str, Any]:
    """Be conservative: never publish one global unique count across ID resets."""
    reliable = int(camera_transform_failures or 0) == 0 and int(sampled_frames or 0) >= 2
    note = (
        "ID tracker berkesinambungan sepanjang sampel; hitungan adalah jumlah track stabil "
        "(minimal dua observasi), bukan ground truth."
        if reliable else
        "Kontinuitas ID tidak terjamin karena kompensasi gerak kamera gagal/reset atau sampel "
        "temporal kurang. Total kendaraan unik tidak diterbitkan agar satu kendaraan tidak "
        "dihitung ulang lintas epoch."
    )
    return {"reliable": reliable, "note": note}


def validate_calibration(payload: dict) -> dict:
    """Validate homography correspondences and centerline in normalized image coordinates."""
    if not isinstance(payload, dict):
        raise ValueError("Kalibrasi harus berupa objek JSON.")
    node_key = _safe_key(str(payload.get("node_key") or payload.get("camera_key") or ""))
    image_points = np.asarray(payload.get("image_points") or [], dtype=np.float64)
    world_points = np.asarray(payload.get("world_points_m") or [], dtype=np.float64)
    centerline = np.asarray(payload.get("centerline_image_points") or [], dtype=np.float64)
    road_polygon = np.asarray(payload.get("road_polygon_image") or [], dtype=np.float64)
    if image_points.ndim != 2 or image_points.shape[1:] != (2,) or len(image_points) < 4:
        raise ValueError("image_points harus berisi minimal 4 titik [x,y] ternormalisasi (0–1).")
    if world_points.shape != image_points.shape:
        raise ValueError("world_points_m harus memiliki jumlah titik yang sama dengan image_points; satuan meter lokal [x,y].")
    if not np.isfinite(image_points).all() or not np.isfinite(world_points).all():
        raise ValueError("Titik kalibrasi harus berupa angka finite.")
    if np.any(image_points < 0) or np.any(image_points > 1):
        raise ValueError("image_points harus berada pada rentang 0 sampai 1.")
    if len(centerline) < 2 or centerline.shape[1:] != (2,) or not np.isfinite(centerline).all():
        raise ValueError("centerline_image_points minimal dua titik [x,y] ternormalisasi.")
    if np.any(centerline < 0) or np.any(centerline > 1):
        raise ValueError("centerline_image_points harus berada pada rentang 0 sampai 1.")
    if len(road_polygon) and (road_polygon.ndim != 2 or road_polygon.shape[1:] != (2,) or len(road_polygon) < 3):
        raise ValueError("road_polygon_image harus kosong atau minimal tiga titik [x,y].")
    if len(road_polygon) and (not np.isfinite(road_polygon).all() or np.any(road_polygon < 0) or np.any(road_polygon > 1)):
        raise ValueError("road_polygon_image harus finite dan berada pada rentang 0 sampai 1.")
    # Basic non-collinearity guard; cv2.findHomography does the robust solve later.
    if np.linalg.matrix_rank(image_points - image_points.mean(axis=0)) < 2:
        raise ValueError("Titik kalibrasi gambar kolinear; pilih titik yang menyebar pada bidang jalan.")
    if np.linalg.matrix_rank(world_points - world_points.mean(axis=0)) < 2:
        raise ValueError("world_points_m kolinear; titik referensi lapangan harus menyebar pada bidang jalan.")
    name = str(payload.get("name") or node_key).strip()[:120]
    lane_lines_raw = payload.get("lane_centerlines_image_points") or []
    lane_lines = []
    for lane in lane_lines_raw:
        lane_arr = np.asarray(lane, dtype=np.float64)
        if lane_arr.ndim != 2 or lane_arr.shape[1:] != (2,) or len(lane_arr) < 2 or not np.isfinite(lane_arr).all() or np.any(lane_arr < 0) or np.any(lane_arr > 1):
            raise ValueError("Setiap lane_centerlines_image_points harus berisi minimal dua titik [x,y] ternormalisasi.")
        lane_lines.append(lane_arr.tolist())
    if not lane_lines:
        lane_lines = [centerline.tolist()]
    counting_line = payload.get("counting_line_station_m")
    if counting_line is not None:
        try:
            counting_line = float(counting_line)
        except (TypeError, ValueError) as exc:
            raise ValueError("counting_line_station_m harus berupa angka meter.") from exc
        if not np.isfinite(counting_line):
            raise ValueError("counting_line_station_m harus berupa angka finite.")
        if counting_line < 0:
            raise ValueError("counting_line_station_m harus berupa angka meter non-negatif.")
    return {
        "node_key": node_key, "name": name,
        "image_points": image_points.tolist(), "world_points_m": world_points.tolist(),
        "centerline_image_points": centerline.tolist(), "lane_centerlines_image_points": lane_lines,
        "road_polygon_image": road_polygon.tolist() if len(road_polygon) else [],
        "coordinate_note": "Koordinat world adalah bidang lokal meter; origin dan orientasi ditentukan operator.",
        "measurement_mode": "planar_homography_static_camera",
        "min_queue_vehicles": max(3, min(30, int(payload.get("min_queue_vehicles", 3)))),
        "slow_speed_threshold_kmh": max(1.0, min(20.0, float(payload.get("slow_speed_threshold_kmh", 5.0)))),
        "max_vehicle_gap_m": max(5.0, min(100.0, float(payload.get("max_vehicle_gap_m", 28.0)))),
        "lane_buffer_m": max(2.0, min(30.0, float(payload.get("lane_buffer_m", 12.0)))),
        "counting_line_station_m": counting_line,
        "direction_positive_label": str(payload.get("direction_positive_label") or "Menuju ekor centerline")[:80],
        "direction_negative_label": str(payload.get("direction_negative_label") or "Menuju kepala centerline")[:80],
        "queue_head_visible_confirmed": bool(payload.get("queue_head_visible_confirmed", False)),
        "queue_tail_visible_confirmed": bool(payload.get("queue_tail_visible_confirmed", False)),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "id": str(payload.get("id") or node_key),
    }


def save_calibration(payload: dict) -> dict:
    _ensure_dirs()
    data = validate_calibration(payload)
    target = CALIBRATION_DIR / f"{data['node_key']}.json"
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)
    return data


def get_calibration(node_key: str) -> dict | None:
    _ensure_dirs()
    target = CALIBRATION_DIR / f"{_safe_key(node_key)}.json"
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return validate_calibration(data)
    except Exception as exc:
        log.warning("Kalibrasi %s tidak valid: %s", node_key, exc)
        return None


def list_calibrations() -> list[dict]:
    _ensure_dirs()
    result = []
    for path in sorted(CALIBRATION_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            result.append({k: data.get(k) for k in ("id", "node_key", "name", "updated_at", "measurement_mode")})
        except Exception:
            continue
    return result


def _project_to_polyline(point: np.ndarray, polyline: np.ndarray) -> tuple[float, float]:
    """Return chainage and lateral offset in meters for closest segment."""
    best = (float("inf"), 0.0)
    chainage_base = 0.0
    for a, b in zip(polyline[:-1], polyline[1:]):
        vec = b - a
        length = float(np.linalg.norm(vec))
        if length < 1e-6:
            continue
        t = float(np.clip(np.dot(point - a, vec) / (length * length), 0.0, 1.0))
        proj = a + t * vec
        lateral = float(np.linalg.norm(point - proj))
        station = chainage_base + t * length
        if lateral < best[0]:
            best = (lateral, station)
        chainage_base += length
    return best[1], best[0]


def _transform_points(cv2, points: np.ndarray, homography: np.ndarray) -> np.ndarray:
    return cv2.perspectiveTransform(points.astype(np.float32).reshape(-1, 1, 2), homography).reshape(-1, 2)


class _IoUTracker:
    """Small dependency-free tracking fallback; used only when ByteTrack IDs are absent."""
    def __init__(self):
        self.next_id = 1
        self.tracks: dict[int, dict] = {}

    @staticmethod
    def _iou(a, b):
        x1, y1 = max(a[0], b[0]), max(a[1], b[1])
        x2, y2 = min(a[2], b[2]), min(a[3], b[3])
        inter = max(0.0, x2-x1) * max(0.0, y2-y1)
        aa = max(0.0, a[2]-a[0]) * max(0.0, a[3]-a[1])
        bb = max(0.0, b[2]-b[0]) * max(0.0, b[3]-b[1])
        return inter / max(1e-8, aa + bb - inter)

    def assign(self, rows: list[dict], frame_index: int) -> list[dict]:
        used: set[int] = set()
        for row in rows:
            box = row.get("tracking_box_xyxy") or row.get("box_xyxy")
            best_id, best_score = None, 0.0
            if box:
                for tid, track in self.tracks.items():
                    if tid in used or frame_index - track["frame"] > 3:
                        continue
                    if int(track.get("class_id", -1)) != int(row.get("class_id", -1)):
                        continue
                    score = self._iou(box, track["box"])
                    if score > best_score:
                        best_id, best_score = tid, score
            if best_id is not None and best_score >= 0.12:
                tid = best_id
            else:
                tid = self.next_id
                self.next_id += 1
            used.add(tid)
            row["track_id"] = tid
            self.tracks[tid] = {"box": box, "frame": frame_index,
                                "class_id": int(row.get("class_id", -1))}
        if len(self.tracks) > 5000:
            self.tracks = {k: v for k, v in self.tracks.items() if frame_index - v["frame"] <= 5}
        return rows


def _vehicle_class_ids(detector) -> set[int]:
    # Standard COCO road motor vehicles only: car, motorcycle, bus, truck.
    return {2, 3, 5, 7}


def _canonical_road_vehicle(row: dict) -> tuple[str | None, float]:
    from .shared_ai.canonical_vehicle_taxonomy import normalize_class_label, is_road_motor_vehicle
    label = normalize_class_label(row.get("canonical_class") or row.get("label"))
    floors = {"car": 0.38, "motorcycle": 0.58, "bus": 0.42,
              "truck": 0.42, "van": 0.48, "tricycle": 0.52}
    return (label, floors.get(label, 1.0)) if is_road_motor_vehicle(label) else (None, 1.0)


def _confidence_index(avg_detection: float, persistence: float, calibration_quality: float,
                      visibility: float) -> tuple[int, dict]:
    parts = {
        "detection_confidence": round(max(0.0, min(1.0, avg_detection)) * 100),
        "tracking_persistence": round(max(0.0, min(1.0, persistence)) * 100),
        "geometric_calibration": round(max(0.0, min(1.0, calibration_quality)) * 100),
        "road_visibility": round(max(0.0, min(1.0, visibility)) * 100),
    }
    score = round(parts["detection_confidence"] * 0.30 + parts["tracking_persistence"] * 0.25
                  + parts["geometric_calibration"] * 0.25 + parts["road_visibility"] * 0.20)
    return score, parts


def _detect_camera_motion(cv2, prev_gray, gray) -> float:
    if prev_gray is None:
        return 0.0
    try:
        p0 = cv2.goodFeaturesToTrack(prev_gray, maxCorners=120, qualityLevel=0.01, minDistance=10, blockSize=7)
        if p0 is None or len(p0) < 12:
            return 0.0
        p1, status, _ = cv2.calcOpticalFlowPyrLK(prev_gray, gray, p0, None)
        if p1 is None or status is None:
            return 0.0
        good0 = p0[status.reshape(-1) == 1].reshape(-1, 2)
        good1 = p1[status.reshape(-1) == 1].reshape(-1, 2)
        if len(good0) < 8:
            return 0.0
        motions = np.linalg.norm(good1 - good0, axis=1)
        return float(np.median(motions)) if len(motions) else 0.0
    except Exception:
        return 0.0


def _estimate_camera_transform(cv2, prev_gray, gray, frame_width: int, frame_height: int):
    """Estimate previous-frame -> current-frame camera motion using robust affine fitting.

    Points are detected on a 1/3-resolution grayscale image. The returned matrix is
    converted back to full-resolution pixel coordinates and rejected when support,
    inlier ratio, scale, or residual quality is weak.
    """
    if prev_gray is None or gray is None:
        return None, {"status": "initial_frame", "inliers": 0, "inlier_ratio": 0.0}
    try:
        p0 = cv2.goodFeaturesToTrack(prev_gray, maxCorners=500, qualityLevel=0.01,
                                    minDistance=7, blockSize=7)
        if p0 is None or len(p0) < 12:
            return None, {"status": "insufficient_features", "inliers": 0, "inlier_ratio": 0.0}
        p1, status, _ = cv2.calcOpticalFlowPyrLK(prev_gray, gray, p0, None,
                                                 winSize=(21, 21), maxLevel=3)
        if p1 is None or status is None:
            return None, {"status": "optical_flow_failed", "inliers": 0, "inlier_ratio": 0.0}
        mask = status.reshape(-1) == 1
        old_pts = p0.reshape(-1, 2)[mask]
        new_pts = p1.reshape(-1, 2)[mask]
        if len(old_pts) < 10:
            return None, {"status": "insufficient_tracks", "inliers": int(len(old_pts)), "inlier_ratio": 0.0}
        matrix, inlier_mask = cv2.estimateAffinePartial2D(
            old_pts, new_pts, method=cv2.RANSAC, ransacReprojThreshold=2.5,
            maxIters=2000, confidence=0.99, refineIters=10)
        if matrix is None or inlier_mask is None:
            return None, {"status": "affine_fit_failed", "inliers": 0, "inlier_ratio": 0.0}
        inliers = inlier_mask.reshape(-1).astype(bool)
        inlier_count = int(inliers.sum())
        inlier_ratio = inlier_count / max(1, len(old_pts))
        predicted = cv2.transform(old_pts.reshape(-1, 1, 2), matrix).reshape(-1, 2)
        residual = np.linalg.norm(predicted[inliers] - new_pts[inliers], axis=1) if inlier_count else np.asarray([])
        median_residual = float(np.median(residual)) if len(residual) else float("inf")
        a, b = float(matrix[0, 0]), float(matrix[1, 0])
        scale = float(np.sqrt(a*a + b*b))
        translation = float(np.hypot(matrix[0, 2], matrix[1, 2]))
        if (inlier_count < 8 or inlier_ratio < 0.30 or median_residual > 3.5
                or not 0.75 <= scale <= 1.30
                or translation > max(prev_gray.shape[1], prev_gray.shape[0]) * 0.45):
            return None, {"status": "rejected_low_quality", "inliers": inlier_count,
                          "inlier_ratio": round(inlier_ratio, 3), "median_residual_px": round(median_residual, 3),
                          "scale": round(scale, 4)}
        # Similarity transform from thumbnail pixels to full video pixels.
        small_h, small_w = prev_gray.shape[:2]
        sx = frame_width / max(1.0, float(small_w))
        sy = frame_height / max(1.0, float(small_h))
        to_full = np.asarray([[sx, 0.0, 0.0], [0.0, sy, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
        small_to_small = np.vstack([matrix.astype(np.float64), [0.0, 0.0, 1.0]])
        full_matrix = to_full @ small_to_small @ np.linalg.inv(to_full)
        return full_matrix, {"status": "ok", "inliers": inlier_count,
                             "inlier_ratio": round(inlier_ratio, 3),
                             "median_residual_px": round(median_residual, 3),
                             "scale": round(scale, 4), "translation_thumbnail_px": round(translation, 2)}
    except Exception as exc:
        return None, {"status": "error", "reason": str(exc)[:240], "inliers": 0, "inlier_ratio": 0.0}


def _transform_box_xyxy(box, matrix: np.ndarray) -> list[float]:
    x1, y1, x2, y2 = [float(v) for v in box]
    corners = np.asarray([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.float64)
    projected = (matrix @ np.column_stack([corners, np.ones(4)]).T).T[:, :2]
    return [float(projected[:, 0].min()), float(projected[:, 1].min()),
            float(projected[:, 0].max()), float(projected[:, 1].max())]


def _build_transport_sample_times(scan_end_s: float, sample_fps: float, max_sample_frames: int) -> dict:
    """Build a bounded, whole-duration sample schedule for CPU-friendly analysis."""
    end_s = max(0.0, float(scan_end_s))
    fps = max(0.25, min(15.0, float(sample_fps)))
    max_frames = max(1, int(max_sample_frames))
    interval = 1.0 / fps
    whole_intervals = int(math.floor(end_s / interval))
    requested_count = max(1, whole_intervals + 1)
    last_requested = whole_intervals * interval
    if end_s - last_requested > 1e-6:
        requested_count += 1
    capped = requested_count > max_frames
    if capped:
        # Preserve first and final valid sample without allocating the uncapped
        # timestamp list for multi-hour recordings.
        values = np.linspace(0.0, end_s, num=max_frames, dtype=np.float64).tolist()
    else:
        values = [index * interval for index in range(whole_intervals + 1)]
        if not values or end_s - values[-1] > 1e-6:
            values.append(end_s)
    effective_fps = ((len(values) - 1) / max(end_s, 1e-6)) if len(values) > 1 else 0.0
    return {
        "sample_times": values,
        "requested_total_samples": requested_count,
        "sampling_capped": capped,
        "max_sample_frames": max_frames,
        "effective_sample_fps": effective_fps,
    }


def analyze_video(video_path: str | Path, detector, *, calibration: dict | None = None,
                  road_reference: dict | None = None, sample_fps: float = 2.0,
                  max_seconds: float = 0.0, progress=None, should_stop=None,
                  cached_detection_timeline: list[dict] | None = None,
                  cached_detector_available: bool | None = None) -> dict:
    """Analyze video locally. Meters/speed require static calibrated camera + road centerline."""
    import cv2
    from .transport.road_reference import validate_road_reference
    from .transport.measurements import (point_in_polygon, line_crossing, summarize_image_space,
                                         summarize_image_space_queue)
    from .transport.motion import stationary_identity_if_supported
    from .transport.tracking import create_bytetrack, namespace_track_id, assign_byte_track, deduplicate_frame_tracks
    from .transport.quality import build_measurement_quality
    from .transport.forecast import trend_forecast
    from .transport.calibration import validate_metric_homography
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError("Video tidak ditemukan.")
    if not hasattr(detector, "detect_regions"):
        raise RuntimeError("Adapter detector tidak kompatibel: detect_regions(frame) tidak tersedia.")
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError("Video tidak dapat dibuka oleh OpenCV.")
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    duration = frame_count / fps if fps > 0 and frame_count > 0 else 0.0
    if duration <= 0:
        cap.release()
        raise RuntimeError("Durasi video tidak dapat dibaca; pemeriksaan seluruh isi video tidak dapat dilanjutkan.")
    sample_fps = max(0.25, min(15.0, float(sample_fps)))
    max_seconds = max(0.0, min(86400.0, float(max_seconds)))
    # 0 means complete duration. Keep temporal coverage, but cap expensive CV
    # inference passes so very long recordings do not monopolize the CPU worker.
    effective_duration = duration if max_seconds <= 0 else min(duration, max_seconds)
    last_frame_time_s = max(0.0, (frame_count - 1) / fps)
    scan_end_s = min(effective_duration, last_frame_time_s)
    try:
        max_sample_frames = max(120, min(2000, int(os.getenv("DVP_TRANSPORT_MAX_SAMPLE_FRAMES", "480"))))
    except (TypeError, ValueError):
        max_sample_frames = 480
    schedule = _build_transport_sample_times(scan_end_s, sample_fps, max_sample_frames)
    sample_times = schedule["sample_times"]
    requested_total_samples = schedule["requested_total_samples"]
    sampling_capped = schedule["sampling_capped"]
    max_sample_frames = schedule["max_sample_frames"]
    total_samples = max(1, len(sample_times))
    effective_sample_fps = schedule["effective_sample_fps"]
    calibrated = False
    homography = None
    world_centerline = None
    calibration_quality = 0.0
    calibration_name = None
    calibration_validation_mode = "not_available"
    calibration_validation_rmse_m = None
    centerline_length_m = None
    counting_line_valid = False
    if calibration:
        cal = validate_calibration(calibration)
        image_points = np.asarray(cal["image_points"], dtype=np.float32)
        world_points = np.asarray(cal["world_points_m"], dtype=np.float32)
        image_line = np.asarray(cal["centerline_image_points"], dtype=np.float32)
        frame_w = max(1, int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)))
        frame_h = max(1, int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        image_line_px = np.column_stack((image_line[:, 0] * frame_w, image_line[:, 1] * frame_h))
        lane_lines_px = []
        for lane in cal.get("lane_centerlines_image_points") or [cal["centerline_image_points"]]:
            lane_arr = np.asarray(lane, dtype=np.float32)
            lane_px = np.column_stack((lane_arr[:, 0] * frame_w, lane_arr[:, 1] * frame_h))
            lane_lines_px.append(lane_px)
        image_points_px = image_points.copy()
        image_points_px[:, 0] *= frame_w
        image_points_px[:, 1] *= frame_h
        # Homography is only a candidate until independent leave-one-out
        # validation passes. Four-point fits are never sufficient for metric output.
        calibration_result = validate_metric_homography(cv2, image_points_px, world_points)
        calibration_validation_mode = calibration_result.get("validation_mode", "invalid_input")
        calibration_validation_rmse_m = calibration_result.get("leave_one_out_rmse_m")
        calibration_quality = float(calibration_result.get("quality") or 0.0)
        calibration_inlier_ratio = float(calibration_result.get("inlier_ratio") or 0.0)
        calibrated = bool(calibration_result.get("valid"))
        calibration_name = cal.get("name")
        if calibrated:
            homography = np.asarray(calibration_result["homography"], dtype=np.float64)
            line_world = _transform_points(cv2, image_line_px, homography)
            world_centerline = line_world
            world_lane_lines = [_transform_points(cv2, lane, homography) for lane in lane_lines_px]
            centerline_length_m = float(sum(np.linalg.norm(b - a) for a, b in zip(world_centerline[:-1], world_centerline[1:])))
            count_station = cal.get("counting_line_station_m")
            counting_line_valid = bool(count_station is not None and 0 <= float(count_station) <= centerline_length_m)
        else:
            homography = None
            world_centerline = None
            world_lane_lines = []
    else:
        cal = None
        world_lane_lines = []
    road_ref = validate_road_reference(road_reference) if road_reference else None
    frame_width = max(1, int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)))
    frame_height = max(1, int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
    road_ref_warning = None
    if road_ref:
        ref_size = road_ref.get("frame_size") or {}
        ref_w, ref_h = ref_size.get("width"), ref_size.get("height")
        if ref_w and ref_h:
            ref_ratio = float(ref_w) / max(1.0, float(ref_h))
            video_ratio = frame_width / max(1.0, frame_height)
            if abs(ref_ratio - video_ratio) / max(ref_ratio, video_ratio, 1e-6) > 0.03:
                road_ref_warning = "Aspect ratio video berbeda lebih dari 3% dari frame referensi; ROI/lajur tidak diterapkan."
                road_ref = None
    road_polygon = (road_ref or {}).get("road_polygon_image") or (road_ref or {}).get("detection_zone_polygon") or []
    detection_zone_polygon = (road_ref or {}).get("detection_zone_polygon") or road_polygon
    count_line_visual = (road_ref or {}).get("virtual_counting_line")
    lane_corridors = (road_ref or {}).get("lane_corridors") or []
    settings_visual = (road_ref or {}).get("settings") or {}
    tracker = _IoUTracker()
    byte_tracker, sv_module = create_bytetrack(frame_rate=max(1.0, effective_sample_fps))
    byte_track_used = False
    vehicle_ids = _vehicle_class_ids(detector)
    class_names = getattr(detector, "class_names", {}) or {}
    tracks: dict[int, list[dict]] = {}
    flow_crossed_tracks: set[int] = set()
    flow_crossings: list[dict] = []
    visual_flow_crossed: set[tuple[int, int]] = set()
    image_flow_crossings: list[dict] = []
    frame_summaries: list[dict] = []
    snapshot_records: list[dict] = []
    detection_confidences = []
    camera_motion_values = []
    prev_gray = None
    frame_to_reference = np.eye(3, dtype=np.float64)
    track_epoch = 0
    camera_transform_successes = 0
    camera_transform_failures = 0
    camera_transform_diagnostics = []
    frame_index = 0
    sampled = 0
    cached_frames_used = 0
    detector_frames_inferred = 0
    cached_rows = sorted(
        [row for row in (cached_detection_timeline or []) if isinstance(row, dict)
         and row.get("time", row.get("time_s")) is not None],
        key=lambda row: float(row.get("time", row.get("time_s") or 0)),
    )
    cached_times = [float(row.get("time", row.get("time_s") or 0)) for row in cached_rows]
    used_cache_indices: set[int] = set()
    if len(cached_times) > 1:
        cache_gaps = [right - left for left, right in zip(cached_times, cached_times[1:]) if right > left]
        cache_tolerance = max(0.25, min(1.6, (float(np.median(cache_gaps)) * 0.55) if cache_gaps else 0.75))
    else:
        cache_tolerance = 0.5
    last_snapshot_second = -999
    snapshot_dir = None
    detector_track_ids_seen = False
    identity_engines = set()
    identity_scope = uuid.uuid4().hex
    identity_duplicates = identity_conflicts = 0
    roi_occupancy_values = []
    try:
        _ensure_dirs()
        job_scratch_id = uuid.uuid4().hex[:12]
        snapshot_dir = REPORT_DIR / f"{job_scratch_id}_snapshots"
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        while sampled < total_samples:
            visual_crossings_this_frame = 0
            if should_stop and should_stop():
                raise RuntimeError("Analisis dibatalkan.")
            timestamp_s = sample_times[sampled]
            from .shared_ai.frame_broker import read_frame_shared
            frame = read_frame_shared(
                cap, str(path), int(round(timestamp_s * 1000.0))
            )
            if frame is None:
                break
            h, w = frame.shape[:2]
            gray = cv2.cvtColor(cv2.resize(frame, (max(160, w // 3), max(90, h // 3))), cv2.COLOR_BGR2GRAY)
            motion = _detect_camera_motion(cv2, prev_gray, gray)
            if prev_gray is not None:
                camera_motion_values.append(motion)
                prev_to_current, cmc_detail = _estimate_camera_transform(cv2, prev_gray, gray, w, h)
                if prev_to_current is None:
                    static_result = stationary_identity_if_supported(cv2, prev_gray, gray)
                    if static_result is not None:
                        prev_to_current, static_detail = static_result
                        cmc_detail = {**cmc_detail, **static_detail}
                if prev_to_current is not None:
                    try:
                        frame_to_reference = frame_to_reference @ np.linalg.inv(prev_to_current)
                        camera_transform_successes += 1
                    except np.linalg.LinAlgError:
                        prev_to_current = None
                if prev_to_current is None:
                    camera_transform_failures += 1
                    # Uncertain scene motion starts a new identity epoch; never bridge IDs speculatively.
                    track_epoch += 1
                    frame_to_reference = np.eye(3, dtype=np.float64)
                    tracker = _IoUTracker()
                    byte_tracker, sv_module = create_bytetrack(frame_rate=max(1.0, effective_sample_fps))
                    cmc_detail = {**cmc_detail, "tracker_reset": True, "epoch": track_epoch}
                else:
                    cmc_detail = {**cmc_detail, "tracker_reset": False, "epoch": track_epoch}
                if len(camera_transform_diagnostics) < 50:
                    camera_transform_diagnostics.append({"time_s": round(timestamp_s, 2), **cmc_detail})
            else:
                cmc_detail = {"status": "initial_frame", "tracker_reset": False, "epoch": track_epoch}
            prev_gray = gray
            raw_rows = None
            if cached_rows:
                import bisect
                insertion = bisect.bisect_left(cached_times, timestamp_s)
                nearby = [index for index in (insertion - 1, insertion) if 0 <= index < len(cached_rows)]
                nearby.sort(key=lambda index: abs(cached_times[index] - timestamp_s))
                cache_index = next((index for index in nearby
                                    if index not in used_cache_indices
                                    and abs(cached_times[index] - timestamp_s) <= cache_tolerance
                                    and not bool(cached_rows[index].get("objects_truncated"))), None)
                if cache_index is not None:
                    cached_row = cached_rows[cache_index]
                    raw_rows = [
                        {"class_id": obj.get("class_id", -1), "label": obj.get("label"),
                         "confidence": obj.get("confidence", 0), "box": obj.get("box")}
                        for obj in (cached_row.get("objects") or []) if isinstance(obj, dict)
                    ]
                    used_cache_indices.add(cache_index)
                    cached_frames_used += 1
            if raw_rows is None:
                from .shared_ai.pipeline import build_frame_evidence
                shared_frame_evidence = build_frame_evidence(
                    frame, video_path=str(path), timestamp_ms=int(round(timestamp_s * 1000.0)),
                    detector=detector, consumer="ai_transport_intelligence",
                )
                raw_rows = shared_frame_evidence["detection"]["detections"]
                detector_frames_inferred += int(bool(getattr(detector, "available", False)))
            current_rows = []
            for row in raw_rows:
                if row.get("classification_candidate") or row.get("class_conflict"):
                    continue
                try:
                    cls = int(row.get("class_id", -1))
                    road_label, confidence_floor = _canonical_road_vehicle(row)
                    if road_label is None:
                        continue
                    box = row.get("box")
                    if not isinstance(box, (list, tuple)) or len(box) != 4:
                        continue
                    x1, y1, x2, y2 = [float(v) for v in box]
                    if max(abs(x1), abs(y1), abs(x2), abs(y2)) <= 1.5:
                        x1, x2, y1, y2 = x1*w, x2*w, y1*h, y2*h
                    x1, x2 = max(0.0, min(w-1.0, x1)), max(0.0, min(w-1.0, x2))
                    y1, y2 = max(0.0, min(h-1.0, y1)), max(0.0, min(h-1.0, y2))
                    if x2 <= x1 or y2 <= y1:
                        continue
                    conf = max(0.0, min(1.0, float(row.get("confidence", 0))))
                    if conf < confidence_floor:
                        continue
                    detection_confidences.append(conf)
                    label = road_label
                    anchor_x, anchor_y = float((x1+x2)/2), float(y2)
                    anchor = np.asarray([[anchor_x, anchor_y]], dtype=np.float64)
                    anchor_reference_h = frame_to_reference @ np.asarray([anchor_x, anchor_y, 1.0], dtype=np.float64)
                    anchor_reference = (anchor_reference_h[:2] / anchor_reference_h[2]).tolist()
                    anchor_reference_norm = [anchor_reference[0] / max(1, frame_width),
                                             anchor_reference[1] / max(1, frame_height)]
                    in_road_roi = point_in_polygon(anchor_reference_norm, road_polygon) if road_polygon else True
                    if road_polygon and not in_road_roi:
                        continue
                    in_detection_zone = point_in_polygon(anchor_reference_norm, detection_zone_polygon) if detection_zone_polygon else in_road_roi
                    world = None
                    station = lateral = None
                    lane_id = None
                    if calibrated and homography is not None and world_centerline is not None:
                        world = _transform_points(cv2, anchor, homography)[0]
                        projected = [_project_to_polyline(world, lane) for lane in (world_lane_lines or [world_centerline])]
                        lane_id = int(np.argmin([x[1] for x in projected]))
                        station, lateral = projected[lane_id]
                    elif lane_corridors:
                        for lane in lane_corridors:
                            if point_in_polygon(anchor_reference_norm, lane["polygon"]):
                                lane_id = int(lane["lane_id"])
                                break
                    tracking_box = _transform_box_xyxy([x1, y1, x2, y2], frame_to_reference)
                    current_rows.append({
                        "class_id": cls, "label": label, "confidence": conf,
                        "box": [round(x1/w, 6), round(y1/h, 6), round(x2/w, 6), round(y2/h, 6)],
                        "box_xyxy": [x1, y1, x2, y2], "tracking_box_xyxy": tracking_box,
                        "anchor_px": [anchor_x, anchor_y], "anchor_reference_px": anchor_reference,
                        "anchor_reference_norm": anchor_reference_norm,
                        "in_road_roi": bool(in_road_roi), "in_detection_zone": bool(in_detection_zone),
                        "world_m": world.tolist() if world is not None else None,
                        "station_m": station, "lateral_m": lateral, "lane_id": lane_id,
                        "track_id": row.get("track_id"),
                    })
                except (TypeError, ValueError, OverflowError):
                    continue
            if any(r.get("track_id") is not None for r in current_rows):
                detector_track_ids_seen = True
                for r in current_rows:
                    if r.get('track_id') is not None: r['_identity_engine']=0
            if current_rows and all(r.get("track_id") is None for r in current_rows) and byte_tracker is not None:
                try:
                    byte_track_used = assign_byte_track(byte_tracker, sv_module, current_rows) or byte_track_used
                    for r in current_rows:
                        if r.get('track_id') is not None: r['_identity_engine']=1
                except Exception as exc:
                    log.warning("ByteTrack gagal; fallback asosiasi IoU digunakan: %s", exc)
                    byte_tracker, sv_module = None, None
            if any(r.get("track_id") is None for r in current_rows):
                fallback_rows = [r for r in current_rows if r.get("track_id") is None]
                tracker.assign(fallback_rows, frame_index)
                for r in fallback_rows: r['_identity_engine']=2
            for row in current_rows:
                # Detector IDs, ByteTrack IDs, and IoU fallback IDs occupy one
                # collision-free namespace across camera-motion reset epochs.
                engine=row.pop('_identity_engine',2)
                identity_engines.add(engine)
                row["track_id"] = namespace_track_id(int(row["track_id"]), track_epoch*3+engine)
            current_rows, duplicates, conflicts = deduplicate_frame_tracks(current_rows)
            identity_duplicates += duplicates
            identity_conflicts += conflicts
            for row in current_rows:
                tid = int(row["track_id"])
                from .transport.tracking import object_identity_uid
                row['object_uid'] = object_identity_uid(identity_scope, track_epoch, tid)
                row['global_object_id'] = row['object_uid']
                row['counting_identity'] = row['object_uid']
                hist = tracks.setdefault(tid, [])
                prev = hist[-1] if hist else None
                speed_kmh = None
                speed_px_s = None
                direction = "unknown"
                dt = timestamp_s - float(prev["time_s"]) if prev else 0.0
                if dt > 0 and prev:
                    prev_ref = prev.get("anchor_reference_px")
                    curr_ref = row.get("anchor_reference_px")
                    if prev_ref and curr_ref:
                        dx = float(curr_ref[0]) - float(prev_ref[0])
                        dy = float(curr_ref[1]) - float(prev_ref[1])
                        speed_px_s = float(math.hypot(dx, dy) / dt)
                        if abs(dx) > abs(dy):
                            direction = "positive_x" if dx > 0 else "negative_x" if dx < 0 else "stationary"
                        else:
                            direction = "positive_y" if dy > 0 else "negative_y" if dy < 0 else "stationary"
                    if calibrated and row.get("world_m") is not None and prev.get("world_m") is not None:
                        speed_kmh = float(np.linalg.norm(np.asarray(row["world_m"]) - np.asarray(prev["world_m"])) / dt * 3.6)
                        if row.get("station_m") is not None and prev.get("station_m") is not None:
                            station_delta = float(row["station_m"]) - float(prev["station_m"])
                            if station_delta > 0.5:
                                direction = "positive"
                            elif station_delta < -0.5:
                                direction = "negative"
                            else:
                                direction = "stationary"
                row["speed_kmh"] = speed_kmh
                row["speed_px_s"] = speed_px_s
                row["direction"] = direction
                row["time_s"] = timestamp_s
                slow_px = float(settings_visual.get("slow_motion_px_per_second", 4.0))
                previous_streak = int(prev.get("stopped_streak") or 0) if prev else 0
                is_slow = speed_px_s is not None and speed_px_s <= slow_px
                stopped_since = (float(prev.get("stopped_since_s")) if prev and prev.get("stopped_since_s") is not None
                                 else (timestamp_s if is_slow else None))
                if not is_slow:
                    stopped_since = None
                row["stopped_since_s"] = stopped_since
                row["stopped_streak"] = previous_streak + 1 if is_slow else 0
                required_stopped_s = float(settings_visual.get("stopped_confirm_seconds", 3.0))
                stopped_duration = max(0.0, timestamp_s - stopped_since) if stopped_since is not None else 0.0
                row["stopped_status"] = "confirmed_stopped" if is_slow and stopped_duration >= required_stopped_s else ("candidate_stopped" if is_slow else "moving")
                if prev and prev.get("station_m") is not None and row.get("station_m") is not None and calibrated:
                    if cal and counting_line_valid and cal.get("counting_line_station_m") is not None and tid not in flow_crossed_tracks:
                        gate = float(cal["counting_line_station_m"])
                        before, after = float(prev["station_m"]), float(row["station_m"])
                        if (before < gate <= after) or (before > gate >= after):
                            flow_crossed_tracks.add(tid)
                            flow_crossings.append({"time_s": round(timestamp_s, 2), "track_id": tid,
                                                   "label": row.get("label"), "direction": "positive" if after > before else "negative"})
                if prev and count_line_visual and prev.get("anchor_reference_norm") and row.get("anchor_reference_norm"):
                    crossing_direction = line_crossing(prev["anchor_reference_norm"], row["anchor_reference_norm"], count_line_visual)
                    crossing_key = (tid, crossing_direction)
                    if crossing_direction and crossing_key not in visual_flow_crossed and row.get("in_road_roi"):
                        visual_flow_crossed.add(crossing_key)
                        image_flow_crossings.append({"time_s": round(timestamp_s, 3), "track_id": tid,
                                                     "vehicle_class": row.get("label"), "lane_id": row.get("lane_id"),
                                                     "direction_sign": crossing_direction, "unit": "image_space"})
                        visual_crossings_this_frame += 1
                hist.append({k: row.get(k) for k in ("time_s", "world_m", "station_m", "lateral_m", "speed_kmh",
                            "speed_px_s", "anchor_reference_px", "anchor_reference_norm", "stopped_streak",
                            "stopped_status", "stopped_since_s", "in_road_roi", "in_detection_zone",
                            "lane_id", "label", "confidence", "direction")})
                if len(hist) > 50:
                    del hist[:-50]
            active_rows = []
            for row in current_rows:
                hist = tracks.get(int(row["track_id"]), [])
                row["track_observations"] = len(hist)
                if len(hist) >= 3 and row.get("speed_kmh") is not None:
                    recent_speeds = [x["speed_kmh"] for x in hist[-3:] if x.get("speed_kmh") is not None]
                    row["median_speed_kmh"] = float(np.median(recent_speeds)) if recent_speeds else None
                else:
                    row["median_speed_kmh"] = None
                recent_px = [x["speed_px_s"] for x in hist[-3:] if x.get("speed_px_s") is not None]
                row["median_speed_px_s"] = float(np.median(recent_px)) if recent_px else row.get("speed_px_s")
                active_rows.append(row)
            roi_rows = [row for row in active_rows if row.get("in_road_roi")]
            zone_rows = [row for row in active_rows if row.get("in_detection_zone")]
            queue_result = {"available": False, "reason": "Kalibrasi geometri meter dan garis tengah jalan belum tersedia.",
                            "queue_length_m": None, "vehicle_count": 0}
            if calibrated and cal:
                stable = [r for r in active_rows if r.get("median_speed_kmh") is not None
                          and r["median_speed_kmh"] <= cal["slow_speed_threshold_kmh"]
                          and r.get("station_m") is not None and (r.get("lateral_m") or 0) <= cal["lane_buffer_m"]]
                lane_results = []
                for lane_id in sorted({int(r.get("lane_id") or 0) for r in stable}):
                    lane_rows = sorted([r for r in stable if int(r.get("lane_id") or 0) == lane_id], key=lambda r: float(r["station_m"]))
                    clusters = []
                    for row in lane_rows:
                        if not clusters or float(row["station_m"]) - float(clusters[-1][-1]["station_m"]) > cal["max_vehicle_gap_m"]:
                            clusters.append([row])
                        else:
                            clusters[-1].append(row)
                    for cluster in clusters:
                        if len(cluster) >= cal["min_queue_vehicles"]:
                            head, tail = cluster[0], cluster[-1]
                            lane_results.append({
                                "lane_id": lane_id + 1, "queue_length_m": round(max(0.0, float(tail["station_m"]) - float(head["station_m"])), 1),
                                "visible_queue_span_m": round(max(0.0, float(tail["station_m"]) - float(head["station_m"])), 1),
                                "head": {"track_id": head["track_id"], "station_m": round(float(head["station_m"]), 1)},
                                "tail": {"track_id": tail["track_id"], "station_m": round(float(tail["station_m"]), 1)},
                                "vehicle_count": len(cluster),
                                "mean_speed_kmh": round(float(np.mean([r["median_speed_kmh"] for r in cluster])), 1),
                            })
                if lane_results:
                    best = max(lane_results, key=lambda x: (x["queue_length_m"], x["vehicle_count"]))
                    full_queue_confirmed = bool(cal.get("queue_head_visible_confirmed") and cal.get("queue_tail_visible_confirmed"))
                    queue_result = {
                        "available": True, "reason": None,
                        "queue_length_m": best["queue_length_m"] if full_queue_confirmed else None,
                        "visible_queue_span_m": best["queue_length_m"],
                        "full_queue_length_confirmed": full_queue_confirmed,
                        "measurement_note": "Jarak sepanjang centerline antar anchor kendaraan pertama dan terakhir yang terlihat; panjang ini tidak mengekstrapolasi antrean di luar frame.",
                        "head": best["head"], "tail": best["tail"], "vehicle_count": best["vehicle_count"],
                        "mean_speed_kmh": best["mean_speed_kmh"],
                        "slow_vehicle_ratio": round(len(stable) / max(1, len(active_rows)), 3),
                        "lane_results": lane_results,
                    }
                else:
                    queue_result = {"available": False, "reason": "Belum ditemukan kelompok kendaraan lambat berurutan yang memenuhi ambang minimum pada lajur mana pun.",
                                    "queue_length_m": None, "vehicle_count": len(stable),
                                    "slow_vehicle_ratio": round(len(stable) / max(1, len(active_rows)), 3), "lane_results": []}
            # Keep an image-space queue candidate alongside metric queue estimates.
            # If a later camera-quality check invalidates physical calibration, the
            # report can still expose an explicitly pixel-based fallback.
            image_queue_result = summarize_image_space_queue(
                roi_rows, min_queue_vehicles=int(settings_visual.get("min_queue_vehicles", 3))) if road_ref else {
                    "available": False, "measurement_mode": "image_space_only", "queue_length_m": None,
                    "queue_extent_px": None, "queued_vehicle_count": 0, "lane_results": [],
                    "quality_status": "unavailable", "reason": "Road ROI/lane reference belum dibuat."}
            if queue_result.get("available") and queue_result.get("measurement_mode") != "image_space_only":
                queue_result["image_space_fallback"] = image_queue_result
            elif not queue_result.get("available"):
                queue_result = image_queue_result
            occupancy = None
            roi_polygon_for_mask = road_polygon or ((cal or {}).get("road_polygon_image") or [])
            if roi_polygon_for_mask:
                try:
                    roi = np.zeros((frame_height, frame_width), dtype=np.uint8)
                    poly = np.asarray([[int(x*frame_width), int(y*frame_height)] for x, y in roi_polygon_for_mask], dtype=np.int32)
                    cv2.fillPoly(roi, [poly], 255)
                    covered = np.zeros((frame_height, frame_width), dtype=np.uint8)
                    for row in roi_rows:
                        x1, y1, x2, y2 = [int(v) for v in row["tracking_box_xyxy"]]
                        cv2.rectangle(covered, (max(0,x1), max(0,y1)), (min(frame_width-1,x2), min(frame_height-1,y2)), 255, -1)
                    roi_area = int(cv2.countNonZero(roi))
                    occupancy = round(cv2.countNonZero(cv2.bitwise_and(covered, roi)) / max(1, roi_area) * 100, 2)
                    roi_occupancy_values.append(occupancy)
                except Exception:
                    occupancy = None
            frame_summaries.append({"time_s": round(timestamp_s, 2), "detections": len(current_rows),
                                    "active_vehicle_count": len({int(row["track_id"]) for row in roi_rows}),
                                    "detection_zone_vehicle_count": len(zone_rows),
                                    "unique_tracks_visible": len({r["track_id"] for r in roi_rows}),
                                    "confirmed_stopped_vehicles": sum(1 for r in roi_rows if r.get("stopped_status") == "confirmed_stopped"),
                                    "line_crossings": visual_crossings_this_frame,
                                    "queue": queue_result, "vehicle_bbox_occupancy_pct": occupancy,
                                    "visual_road_coverage_pct": occupancy,
                                    "time_occupancy_sample": bool(zone_rows),
                                    "camera_motion_median_px": round(motion, 2)})
            # Draw real inference results only, keeping evidence sparse and inspectable.
            if timestamp_s - last_snapshot_second >= 5 or sampled == 0:
                annotated = frame.copy()
                for row in current_rows:
                    x1, y1, x2, y2 = [int(v) for v in row["box_xyxy"]]
                    cv2.rectangle(annotated, (x1, y1), (x2, y2), (35, 205, 125), 2)
                    cv2.putText(annotated, f"{row['label']} #{row['track_id']} {row['confidence']:.0%}",
                                (x1, max(18, y1-6)), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (35, 205, 125), 1, cv2.LINE_AA)
                snapshot_name = f"frame_{sampled:05d}_{int(timestamp_s*1000):09d}.jpg"
                snapshot_path = snapshot_dir / snapshot_name
                cv2.imwrite(str(snapshot_path), annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 86])
                snapshot_records.append({"time_s": round(timestamp_s, 2), "filename": snapshot_name,
                                         "detections": len(current_rows), "queue_available": bool(queue_result.get("available")),
                                         "queue_length_m": queue_result.get("queue_length_m"),
                                         "visible_queue_span_m": queue_result.get("visible_queue_span_m")})
                last_snapshot_second = timestamp_s
            sampled += 1
            frame_index += 1
            if progress:
                progress(min(0.94, sampled / max(1, total_samples) * 0.94), f"Memindai frame {sampled}/{total_samples}")
    finally:
        cap.release()
    avg_det = float(np.mean(detection_confidences)) if detection_confidences else 0.0
    all_tracks = {k: v for k, v in tracks.items()
                  if len(v) >= 2 and any(bool(obs.get("in_road_roi", True)) for obs in v)}
    # A tracker reset creates a new ID epoch. Those IDs are deliberately not
    # merged by guesswork: the same vehicle may reappear in a later epoch.
    # Report a global unique total only when the full sampled timeline stayed in
    # one continuous identity space and at least two samples were inspected.
    tracking_continuity = _tracking_identity_continuity(camera_transform_failures, sampled)
    tracking_continuity_reliable = tracking_continuity["reliable"] and len(identity_engines)<=1 and not identity_conflicts
    tracking_continuity_note = tracking_continuity["note"] if len(identity_engines)<=1 else "Tracker engines mixed; unique count withheld to prevent double counting."
    detector_runtime_available = bool(getattr(detector, "available", False))
    detector_active = detector_runtime_available or bool(cached_detector_available)
    if identity_conflicts: tracking_continuity_note = "Conflicting observations share an ID; unique total withheld."
    global_unique_vehicle_count = (len(all_tracks) if tracking_continuity_reliable else None) if detector_active else None
    persistence = min(1.0, (sum(min(5, len(v)) for v in all_tracks.values()) / max(1, len(all_tracks)*5)))
    camera_motion_median = float(np.median(camera_motion_values)) if camera_motion_values else 0.0
    camera_static = camera_motion_median <= 2.5
    if not camera_static:
        calibrated = False
        for snapshot in snapshot_records:
            snapshot["queue_available"] = False
            snapshot["queue_length_m"] = None
            snapshot["visible_queue_span_m"] = None
    valid_metric_calibration = bool(calibrated and camera_static and tracking_continuity_reliable)
    if not camera_static:
        # Per-frame candidates were calculated before clip-level camera stability
        # was known. Preserve only explicitly pixel-based queue observations.
        for frame_summary in frame_summaries:
            queue_candidate = frame_summary.get("queue") or {}
            pixel_candidate = queue_candidate.get("image_space_fallback")
            if not pixel_candidate and queue_candidate.get("measurement_mode") == "image_space_only":
                pixel_candidate = queue_candidate
            frame_summary["queue"] = pixel_candidate or {
                "available": False, "measurement_mode": "image_space_only",
                "queue_length_m": None, "visible_queue_span_m": None,
                "queue_extent_px": None, "quality_status": "unavailable",
                "reason": "Kamera bergerak; kandidat antrean perlu dihitung ulang pada referensi visual yang stabil.",
            }
        for snapshot in snapshot_records:
            snapshot["queue_length_m"] = None
            snapshot["visible_queue_span_m"] = None
            snapshot["queue_measurement_status"] = "unavailable_camera_motion"
    image_roi_area = None
    if road_polygon:
        try:
            poly = np.asarray([[int(x*frame_width), int(y*frame_height)] for x, y in road_polygon], dtype=np.int32)
            mask = np.zeros((frame_height, frame_width), dtype=np.uint8)
            cv2.fillPoly(mask, [poly], 255)
            image_roi_area = float(cv2.countNonZero(mask))
        except Exception:
            image_roi_area = None
    image_space_metrics = summarize_image_space(
        frame_summaries, tracks, observed_duration_s=(frame_summaries[-1]["time_s"] - frame_summaries[0]["time_s"]
        if len(frame_summaries) >= 2 else effective_duration), roi_area_pixels=image_roi_area,
        continuity_reliable=tracking_continuity_reliable, line_crossing_available=bool(count_line_visual))
    measurement_quality = build_measurement_quality(
        detection_confidence=avg_det, tracking_continuity=tracking_continuity_reliable,
        camera_compensation="valid" if camera_transform_failures == 0 else "partial_or_unreliable",
        road_reference_valid=bool(road_ref and road_polygon), calibration_valid=valid_metric_calibration,
        frame_drop_ratio=max(0.0, (total_samples - sampled) / max(1, total_samples)),
        roi_confidence=0.85 if road_ref and road_polygon else None)
    relative_forecast = trend_forecast([{"time_s": row.get("time_s"), "value": row.get("active_vehicle_count", 0)}
                                        for row in frame_summaries])
    # Final queue estimate from the latest valid frame (and timeline of prior frames).
    valid_queue_frames = [x for x in frame_summaries if x.get("queue", {}).get("available")
                          and x.get("queue", {}).get("visible_queue_span_m") is not None]
    if not tracking_continuity_reliable:
        valid_queue_frames = []
        for frame_summary in frame_summaries:
            frame_summary["queue"] = {
                "available": False, "queue_length_m": None, "visible_queue_span_m": None,
                "reason": tracking_continuity_note,
            }
        for snapshot in snapshot_records:
            snapshot["queue_available"] = False
            snapshot["queue_length_m"] = None
            snapshot["visible_queue_span_m"] = None
    queue_values = [float(x["queue"]["visible_queue_span_m"]) for x in valid_queue_frames]
    queue_max = max(queue_values) if queue_values else None
    queue_median = float(np.median(queue_values)) if queue_values else None
    max_queue_frame = max(valid_queue_frames, key=lambda item: float(item["queue"].get("visible_queue_span_m") or 0)) if valid_queue_frames else None
    max_queue_detail = (max_queue_frame or {}).get("queue") or {}
    vehicle_counts: dict[str, int] = {}
    lane_vehicle_counts: dict[str, int] = {}
    for hist in all_tracks.values():
        if hist:
            label = str(hist[-1].get("label") or "unknown")
            vehicle_counts[label] = vehicle_counts.get(label, 0) + 1
            lane = hist[-1].get("lane_id")
            if lane is not None:
                lane_key = str(int(lane))
                lane_vehicle_counts[lane_key] = lane_vehicle_counts.get(lane_key, 0) + 1
    lane_crossings: dict[str, dict[str, int]] = {}
    for event in image_flow_crossings:
        lane = event.get("lane_id")
        if lane is None:
            continue
        lane_key = str(int(lane))
        item = lane_crossings.setdefault(lane_key, {"positive_direction": 0, "negative_direction": 0, "total": 0})
        item["positive_direction" if int(event.get("direction_sign") or 0) > 0 else "negative_direction"] += 1
        item["total"] += 1
    per_track_speeds = []
    for hist in all_tracks.values():
        samples = [float(x["speed_kmh"]) for x in hist[-5:] if x.get("speed_kmh") is not None]
        if samples:
            per_track_speeds.append(float(np.median(samples)))
    median_speed = float(np.median(per_track_speeds)) if per_track_speeds else None
    slow_ratio = None
    traffic_suggestion = None
    if calibrated and median_speed is not None and len(all_tracks) >= 5:
        slow_ratio = sum(1 for x in per_track_speeds if x <= (cal.get("slow_speed_threshold_kmh", 5.0))) / max(1, len(per_track_speeds))
        if median_speed <= 5 and slow_ratio >= 0.55:
            traffic_suggestion = "Macet"
        elif median_speed <= 15 and slow_ratio >= 0.40:
            traffic_suggestion = "Padat Merayap"
        elif median_speed <= 25:
            traffic_suggestion = "Padat"
        elif median_speed <= 40:
            traffic_suggestion = "Ramai"
        else:
            traffic_suggestion = "Lancar"
    calibration_factor = calibration_quality if calibrated else 0.0
    visibility = min(1.0, len(snapshot_records) / 5) * (0.9 if frame_summaries else 0.0)
    confidence, confidence_parts = _confidence_index(avg_det, persistence, calibration_factor, visibility)
    if not calibrated:
        confidence = min(confidence, 59)
    if not camera_static and calibration:
        confidence = min(confidence, 35)
    if not tracking_continuity_reliable:
        confidence = min(confidence, 35)
    if not frame_summaries:
        confidence = 0
    if not detector_active:
        confidence = min(confidence, 20)
    full_queue_confirmed = bool(calibrated and camera_static and tracking_continuity_reliable and cal
                                and cal.get("queue_head_visible_confirmed")
                                and cal.get("queue_tail_visible_confirmed"))
    boundary_coverage = (int(bool(cal and cal.get("queue_head_visible_confirmed")))
                         + int(bool(cal and cal.get("queue_tail_visible_confirmed")))) / 2.0
    queue_temporal_support = min(1.0, len(valid_queue_frames) / max(3, min(8, total_samples)))
    queue_confidence_components = {
        "detection_confidence": round(avg_det * 100),
        "tracking_persistence": round(persistence * 100),
        "geometric_calibration": round((calibration_quality if calibrated else 0.0) * 100),
        "temporal_support": round(queue_temporal_support * 100),
        "head_tail_visibility_confirmation": round(boundary_coverage * 100),
    }
    queue_confidence = (round(queue_confidence_components["detection_confidence"] * 0.25
                              + queue_confidence_components["tracking_persistence"] * 0.20
                              + queue_confidence_components["geometric_calibration"] * 0.25
                              + queue_confidence_components["temporal_support"] * 0.15
                              + queue_confidence_components["head_tail_visibility_confirmation"] * 0.15)
                       if valid_queue_frames and camera_static and tracking_continuity_reliable else 0)
    track_summaries = []
    for track_id, history in all_tracks.items():
        if not history:
            continue
        last = history[-1]
        track_summaries.append({
            "track_id": int(track_id), "object_uid": f"{identity_scope}:{track_id}", "vehicle_class": last.get("label", "unknown"),
            "first_seen_s": float(history[0].get("time_s", 0)),
            "last_seen_s": float(last.get("time_s", 0)),
            "observations": len(history), "lane_id": last.get("lane_id"),
            "direction": last.get("direction"), "stopped_status": last.get("stopped_status"),
            "mean_detection_confidence": round(sum(float(x.get("confidence") or 0) for x in history) / len(history), 4),
            "track_history": history[-50:],
        })
    visual_events = []
    for previous, current in zip(frame_summaries, frame_summaries[1:]):
        dt = max(1e-6, float(current["time_s"]) - float(previous["time_s"]))
        old_stopped = int(previous.get("confirmed_stopped_vehicles") or 0)
        new_stopped = int(current.get("confirmed_stopped_vehicles") or 0)
        if new_stopped >= 3 and new_stopped > old_stopped:
            visual_events.append({"type": "queue_formation_or_growth", "start_s": previous["time_s"],
                                  "end_s": current["time_s"], "delta_stopped_vehicles": new_stopped-old_stopped,
                                  "quality_status": "estimated", "evidence": "Pertambahan track dengan gerak relatif rendah dalam road ROI."})
        elif old_stopped >= 3 and new_stopped < old_stopped:
            visual_events.append({"type": "possible_queue_dissipation", "start_s": previous["time_s"],
                                  "end_s": current["time_s"], "delta_stopped_vehicles": new_stopped-old_stopped,
                                  "quality_status": "estimated", "evidence": "Penurunan track confirmed-stopped; bukan inferensi insiden."})
        flow_delta = int(current.get("line_crossings") or 0)
        if flow_delta:
            visual_events.append({"type": "visual_line_crossing", "start_s": current["time_s"],
                                  "end_s": current["time_s"], "count": flow_delta,
                                  "quality_status": "valid" if tracking_continuity_reliable else "unreliable"})
    from .shared_ai.evidence import provenance_for_file
    report = {
        "evidence_contract": VISUAL_EVIDENCE_CONTRACT,
        "evidence_provenance": provenance_for_file(
            path, detector, sampling_profile="transport_specialized",
            inference_profile={"requested_sample_fps": sample_fps,
                               "effective_sample_fps": effective_sample_fps,
                               "frames_analyzed": len(frame_summaries)},
            producer="transport_intelligence",
        ),
        "status": "completed", "video": path.name, "video_duration_s": round(duration, 2),
        "video_fps": round(fps, 2), "sample_fps": sample_fps,
        "effective_sample_fps": round(effective_sample_fps, 4), "frames_analyzed": len(frame_summaries),
        "detector": str(getattr(detector, "name", "YOLO/ONNX")),
        "detector_model_note": str(getattr(detector, "model_note", "")),
        "detector_video_preflight": getattr(detector, "video_preflight", None),
        "detector_video_preflight_note": getattr(detector, "video_preflight_note", None),
        "detector_available": detector_active,
        "detector_runtime_available": detector_runtime_available,
        "detector_inference_performed": detector_frames_inferred > 0,
        "detection_cache_usage": {"source": "AI Analysis" if cached_frames_used else None,
                                  "cached_frames_used": cached_frames_used,
                                  "detector_frames_inferred": detector_frames_inferred,
                                  "duplicate_detector_inference_avoided": cached_frames_used},
        "analysis_mode": ("shared_cached_detections_plus_detector" if cached_frames_used and detector_frames_inferred
                          else "shared_cached_detections_only" if cached_frames_used
                          else getattr(detector, "fallback_mode", "neural_object_detection")),
        "analysis_mode_note": str(getattr(detector, "model_note", "Validated local object detector active.")),
        "model_identity": {"name": str(getattr(detector, "name", "unknown")),
                           "license": getattr(detector, "model_license", None),
                           "dataset": getattr(detector, "dataset_name", "COCO"),
                           "runtime": getattr(detector, "runtime", None),
                           "runtime_self_tested": bool(getattr(detector, "runtime_self_tested", False)),
                           "note": str(getattr(detector, "model_note", ""))},
        "road_reference": {"available": bool(road_ref), "node_key": (road_ref or {}).get("node_key"),
                           "scene_key": (road_ref or {}).get("scene_key"),
                           "road_roi_available": bool(road_polygon),
                           "lane_count": len(lane_corridors),
                           "counting_line_available": bool(count_line_visual),
                           "warning": road_ref_warning,
                           "coordinate_space": "normalized_image_space_only"},
        "image_space_metrics": image_space_metrics,
        "measurement_quality": measurement_quality,
        "forecast": {"active_vehicle_count_trend": relative_forecast},
        "traffic_events": visual_events,
        "visual_line_crossings": {"available": bool(count_line_visual and tracking_continuity_reliable),
                                   "count": len(image_flow_crossings) if count_line_visual and tracking_continuity_reliable else None,
                                   "vehicles_per_minute": round(len(image_flow_crossings) / max(1e-6, effective_duration/60), 2) if count_line_visual and tracking_continuity_reliable else None,
                                   "vehicles_per_hour_estimate": round(len(image_flow_crossings) / max(1e-6, effective_duration/3600), 2) if count_line_visual and tracking_continuity_reliable else None,
                                   "events": image_flow_crossings if count_line_visual and tracking_continuity_reliable else [],
                                   "unit_basis": "visual_virtual_line_crossing",
                                   "quality_status": "estimated_from_sampled_crossings" if count_line_visual and tracking_continuity_reliable else "unavailable"},
        "lane_measurements": {"available": bool(lane_corridors), "reference_lanes": len(lane_corridors),
                              "unique_tracks_by_lane": lane_vehicle_counts,
                              "visual_crossings_by_lane": lane_crossings,
                              "status": "image_space_estimated" if lane_corridors else "unavailable_no_lane_reference",
                              "note": "Lajur mengikuti polygon referensi visual per scene; pergantian scene memerlukan road reference baru."},
        "tracker": ("ByteTrack model/detector IDs" if detector_track_ids_seen else "ByteTrack" if byte_track_used else "IoU box-association fallback"),
        "camera_motion_compensation": {
            "method": "OpenCV Lucas-Kanade optical flow + affine RANSAC",
            "status": "active" if camera_transform_successes and camera_transform_failures == 0 else "partial_or_unavailable",
            "successful_transforms": camera_transform_successes,
            "failed_transforms": camera_transform_failures,
            "success_ratio": round(camera_transform_successes / max(1, camera_transform_successes + camera_transform_failures), 3),
            "tracking_epochs": track_epoch + 1,
            "identity_continuity_reliable": tracking_continuity_reliable,
            "diagnostics": camera_transform_diagnostics,
            "note": "Transformasi hanya digunakan bila dukungan inlier dan residual lolos ambang; saat tidak valid tracker di-reset agar ID tidak disambung secara spekulatif. Jika terjadi reset, total kendaraan unik lintas epoch tidak diterbitkan."
        },
        "calibration": {"available": bool(calibration), "valid_for_meter_measurement": valid_metric_calibration,
                        "name": calibration_name, "camera_static_check": camera_static,
                        "median_global_frame_motion_px": round(camera_motion_median, 2),
                        "quality_index": round(calibration_quality * 100),
                        "validation_mode": calibration_validation_mode,
                        "leave_one_out_rmse_m": round(calibration_validation_rmse_m, 3) if calibration_validation_rmse_m is not None else None,
                        "centerline_length_m": round(centerline_length_m, 2) if centerline_length_m is not None else None,
                        "counting_line_valid": counting_line_valid,
                        "reason": None if calibrated and camera_static and tracking_continuity_reliable else (
                            tracking_continuity_note if not tracking_continuity_reliable else
                            "Kamera/scene tampak bergerak; kalibrasi bidang statis tidak aman untuk mengukur meter." if not camera_static
                            else "Kalibrasi tidak tersedia atau tidak memenuhi kualitas minimum." )},
        "identity_scope": identity_scope,
        "identity_duplicate_observations": identity_duplicates,
        "identity_conflicts": identity_conflicts,
        "identity_note": "IDs scoped to this analysis run; not physical identity across recordings.",
        "vehicle_count_unique": global_unique_vehicle_count,
        "vehicle_count_stable_tracks": len(all_tracks) if detector_active else None,
        "vehicle_count_candidate_tracks": len(tracks) if detector_active else None,
        "track_summaries": track_summaries,
        "short_lived_track_count_excluded": len(tracks) - len(all_tracks),
        "counting_completeness": "continuous_track_ids" if tracking_continuity_reliable else "unknown_across_tracking_resets",
        "counting_reliability_note": tracking_continuity_note,
        "vehicle_counts_by_class": vehicle_counts if detector_active else {},
        "image_space_direction_counts": {
            "positive_x": sum(1 for hist in all_tracks.values() if hist and hist[-1].get("direction") == "positive_x"),
            "negative_x": sum(1 for hist in all_tracks.values() if hist and hist[-1].get("direction") == "negative_x"),
            "positive_y": sum(1 for hist in all_tracks.values() if hist and hist[-1].get("direction") == "positive_y"),
            "negative_y": sum(1 for hist in all_tracks.values() if hist and hist[-1].get("direction") == "negative_y"),
            "basis": "relative movement in stabilized image-reference pixels; not cardinal/compass direction",
        },
        "vehicle_directions": {
            "positive": sum(1 for hist in all_tracks.values() if hist and hist[-1].get("direction") == "positive"),
            "negative": sum(1 for hist in all_tracks.values() if hist and hist[-1].get("direction") == "negative"),
            "stationary": sum(1 for hist in all_tracks.values() if hist and hist[-1].get("direction") == "stationary"),
            "positive_label": (cal or {}).get("direction_positive_label", "Menuju ekor centerline"),
            "negative_label": (cal or {}).get("direction_negative_label", "Menuju kepala centerline"),
        },
        "flow_measurement": {
            "available": bool(valid_metric_calibration and cal and counting_line_valid and cal.get("counting_line_station_m") is not None and duration > 0),
            "counting_line_station_m": (cal or {}).get("counting_line_station_m"),
            "crossings": len(flow_crossings) if tracking_continuity_reliable else None,
            "vehicles_per_minute": round(len(flow_crossings) / max(1e-6, effective_duration / 60.0), 2)
                                  if valid_metric_calibration and cal and counting_line_valid and cal.get("counting_line_station_m") is not None else None,
            "crossing_events": flow_crossings if tracking_continuity_reliable else [],
            "note": tracking_continuity_note if not tracking_continuity_reliable else "Hanya track yang benar-benar melintasi counting line terkalibrasi; tanpa counting line, volume arus tidak dihitung.",
        },
        "vehicle_bbox_occupancy_mean_pct": round(float(np.mean(roi_occupancy_values)), 2) if roi_occupancy_values else None,
        "visual_road_coverage_mean_pct": image_space_metrics.get("visual_road_coverage_mean_pct"),
        "median_relative_speed_px_s": image_space_metrics.get("median_relative_speed_px_s"),
        "time_occupancy_sampled_pct": image_space_metrics.get("time_occupancy_sampled_pct"),
        "relative_density_vehicles_per_1000_pixels": image_space_metrics.get("relative_density_vehicles_per_1000_pixels"),
        "physical_metric_status": image_space_metrics.get("physical_metric_status"),
        "median_speed_kmh": round(median_speed, 1) if valid_metric_calibration and median_speed is not None else None,
        "traffic_condition_suggestion": (traffic_suggestion if valid_metric_calibration and tracking_continuity_reliable
                                          else image_space_metrics.get("congestion_visual_estimate", {}).get("value")),
        "traffic_condition_basis": ("Median speed track hasil transformasi bidang terkalibrasi dan proporsi kendaraan lambat; saran tetap perlu verifikasi operator."
                                     if traffic_suggestion and valid_metric_calibration else
                                     "Estimasi visual image-space berbasis jumlah aktif, okupansi sampel, dan kendaraan berhenti; bukan pengukuran fisik."),
        "traffic_condition_recommendation": _traffic_condition_recommendation(
            frame_summaries, traffic_suggestion if camera_static and tracking_continuity_reliable else None),
        "queue_growth": {
            "change_m_per_min": round((queue_values[-1] - queue_values[0]) / max(1e-6, (valid_queue_frames[-1]["time_s"] - valid_queue_frames[0]["time_s"]) / 60.0), 2) if len(queue_values) >= 2 and valid_queue_frames[-1]["time_s"] > valid_queue_frames[0]["time_s"] and camera_static else None,
            "trend": ("increasing" if queue_values[-1] - queue_values[0] > 10 else "decreasing" if queue_values[-1] - queue_values[0] < -10 else "stable") if len(queue_values) >= 2 and camera_static else "insufficient_temporal_evidence",
            "note": "Tren deskriptif rentang antrean yang terlihat antara frame valid pertama dan terakhir; bukan panjang total di luar frame dan bukan ramalan masa depan."},
        "image_space_flow_measurement": {
            "available": bool(count_line_visual and tracking_continuity_reliable),
            "crossings": len(image_flow_crossings) if count_line_visual and tracking_continuity_reliable else None,
            "vehicles_per_minute": round(len(image_flow_crossings) / max(1e-6, effective_duration / 60.0), 3) if count_line_visual and tracking_continuity_reliable else None,
            "vehicles_per_hour_estimate": round(len(image_flow_crossings) / max(1e-6, effective_duration / 3600.0), 2) if count_line_visual and tracking_continuity_reliable else None,
            "observed_duration_s": round(effective_duration, 3),
            "status": "estimated_from_virtual_line_crossings" if count_line_visual and tracking_continuity_reliable else "unavailable_no_valid_counting_line_or_track_continuity",
            "events": image_flow_crossings if count_line_visual and tracking_continuity_reliable else [],
        },
        "image_space_queue_measurement": {
            "available": any((row.get("queue") or {}).get("measurement_mode") == "image_space_only"
                              and (row.get("queue") or {}).get("available") for row in frame_summaries)
                or any((row.get("queue") or {}).get("image_space_fallback", {}).get("available") for row in frame_summaries),
            "max_queue_extent_px": max((float(((row.get("queue") or {}).get("image_space_fallback") or row.get("queue") or {}).get("queue_extent_px") or 0)
                                         for row in frame_summaries), default=0) or None,
            "max_queued_vehicle_count": max((int(((row.get("queue") or {}).get("image_space_fallback") or row.get("queue") or {}).get("queued_vehicle_count") or 0)
                                              for row in frame_summaries), default=0),
            "lane_results": next(((((row.get("queue") or {}).get("image_space_fallback") or row.get("queue") or {}).get("lane_results"))
                                   for row in reversed(frame_summaries)
                                   if (((row.get("queue") or {}).get("image_space_fallback") or row.get("queue") or {}).get("available"))), []),
            "unit": "pixels_in_camera_compensated_reference_frame; not meters",
            "quality_status": "estimated" if tracking_continuity_reliable and (road_ref or not road_polygon) else "unavailable",
            "analysis_scope": "operator_road_reference" if road_ref else "whole_frame_not_road_only",
        },
        "queue_measurement": {
            "available": bool(valid_queue_frames and camera_static and tracking_continuity_reliable),
            "full_queue_length_available": full_queue_confirmed and queue_max is not None,
            "queue_length_max_m": round(queue_max, 1) if queue_max is not None and full_queue_confirmed else None,
            "queue_length_median_m": round(queue_median, 1) if queue_median is not None and full_queue_confirmed else None,
            "visible_queue_span_max_m": round(queue_max, 1) if queue_max is not None and camera_static and tracking_continuity_reliable else None,
            "visible_queue_span_median_m": round(queue_median, 1) if queue_median is not None and camera_static and tracking_continuity_reliable else None,
            "valid_queue_frames": len(valid_queue_frames),
            "max_queue_vehicle_count": max((int(x["queue"].get("vehicle_count") or 0) for x in valid_queue_frames), default=0),
            "head": max_queue_detail.get("head"),
            "tail": max_queue_detail.get("tail"),
            "head_visibility_confirmed": bool(cal and cal.get("queue_head_visible_confirmed")),
            "tail_visibility_confirmed": bool(cal and cal.get("queue_tail_visible_confirmed")),
            "confidence_index": queue_confidence,
            "confidence_type": "visible_queue_evidence_index_not_calibrated_probability",
            "confidence_components": queue_confidence_components,
            "estimate_only": True,
            "value_type": "estimated_visible_queue_span",
            "interpretation": ("Estimasi rentang antrean penuh dari head ke tail yang dikonfirmasi operator berada di dalam frame; tetap memerlukan verifikasi lapangan."
                               if full_queue_confirmed else
                               "Hanya rentang antrean yang terlihat di dalam frame yang diukur. Total antrean dapat lebih panjang bila kepala atau ekor berada di luar frame/tertutup."),
            "head_tail_definition": "Proyeksi titik anchor kendaraan ke centerline dari titik awal (kepala) ke titik akhir (ekor).",
            "limitation": "Angka meter merupakan estimasi antar-anchor kendaraan pertama/terakhir yang terlihat; panjang antar-anchor tidak menambahkan panjang bodi kendaraan atau ekstrapolasi di luar frame. Memerlukan kamera statis, homography planar, centerline, serta konfirmasi batas untuk mengestimasi rentang penuh."},
        "confidence_index": confidence, "confidence_type": "explainable_evidence_index_not_calibrated_probability",
        "confidence_components": confidence_parts,
        "camera_motion_detected": not camera_static,
        "duration_s": round(duration, 2),
        "analyzed_duration_s": round(effective_duration, 2),
        "sample_fps": sample_fps,
        "effective_sample_fps": round(effective_sample_fps, 4),
        "sampling_capped": bool(sampling_capped),
        "requested_sample_frames": int(requested_total_samples),
        "max_sample_frames": int(max_sample_frames),
        "last_decodable_frame_time_s": round(last_frame_time_s, 3),
        "sampled_until_s": round(sample_times[max(0, min(sampled - 1, len(sample_times) - 1))], 3) if sampled else 0.0,
        "sampled_frames": sampled,
        "planned_sample_frames": total_samples,
        "coverage_fraction": round(min(1.0, effective_duration / max(duration, 1e-6)), 4),
        "coverage_complete": bool(effective_duration >= duration - 0.05 and sampled >= total_samples),
        "analysis_scope": "entire_video_duration" if effective_duration >= duration - 0.05 else "limited_duration_prefix",
        "analysis_note": ("Bukti deteksi dari AI Analysis digunakan ulang; frame yang tidak memiliki pasangan cache diperiksa oleh detector yang tersedia. " if cached_frames_used else "") + ("OpenCV memeriksa seluruh rentang durasi melalui sampling temporal, gerak kamera dan kualitas frame. Detektor kendaraan neural belum aktif; tidak ada hitungan objek/arus/antrean yang disimpulkan. " if not detector_active else "Seluruh rentang durasi video diperiksa dengan sampling temporal sesuai FPS yang dipilih; ini bukan inferensi pada setiap frame asli. Deteksi tile multi-skala hanya dipicu pada frame resolusi tinggi oleh adapter detector. ") + "Sampling gap yang terlalu panjang dapat melewatkan kendaraan cepat; angka metrik yang tersedia adalah estimasi dan perlu verifikasi.",
        "sampling_policy": {"mode": "uniform_full_duration_with_sample_cap",
                            "configured_sample_fps": sample_fps,
                            "effective_sample_fps": round(effective_sample_fps, 4),
                            "max_sample_frames": max_sample_frames,
                            "requested_sample_frames": requested_total_samples,
                            "sampling_capped": bool(sampling_capped),
                            "max_supported_sample_fps": 15.0,
                            "max_observation_gap_s": round(scan_end_s / max(1, total_samples - 1), 4) if total_samples > 1 else None,
                            "full_frame_rate_inference": False,
                            "adaptive_temporal_rescheduler": False,
                            "note": "Sampling dibatasi secara seragam agar seluruh durasi tetap terwakili tanpa membuat jumlah inferensi tidak terbatas. Kendaraan yang lewat di antara sampel masih dapat terlewat."},
        "timeline": frame_summaries, "snapshots": snapshot_records,
        "snapshot_directory_id": snapshot_dir.name if snapshot_dir else None,
        "warnings": ((["Detektor neural belum tersedia. OpenCV menjalankan pemeriksaan frame, gerak kamera dan kontinuitas temporal saja; deteksi kendaraan, tracking kendaraan, volume arus, dan antrean berbasis objek ditahan."] if not detector_active else [])
                     + (["Tidak ada kalibrasi fisik scene: km/jam, meter, dan kendaraan/km/lajur tidak diterbitkan. Image-space tetap dihitung."] if not valid_metric_calibration else [])
                     + (["Road ROI/lane reference belum tersedia: hitungan dibatasi pada deteksi tanpa klaim pemisahan lajur."] if not road_ref else [])
                     + (["Virtual counting line belum tersedia: volume arus crossing tidak diterbitkan."] if not count_line_visual else [])
                     + (["Frame sampling bukan inferensi setiap frame asli; kendaraan yang melintas di antara sampel dapat terlewat."] if sample_fps < min(15.0, max(1.0, fps * 0.5)) else []))
                    + ([road_ref_warning] if road_ref_warning else [])
                    + (["Road ROI visual belum disimpan; metrik image-space menggunakan seluruh frame dan tidak boleh dianggap khusus permukaan jalan."] if not road_ref else [])
                    + ([str(calibration_result.get("reason") or "Validasi kalibrasi fisik belum lolos; hanya metrik image-space yang diterbitkan.")]
                       if calibration and not calibrated else [])
                    + (["Garis hitung berada di luar panjang centerline; penghitungan arus dinonaktifkan."]
                       if cal and cal.get("counting_line_station_m") is not None and not counting_line_valid else [])
                    + (["Pergerakan kamera terdeteksi; hasil meter/kecepatan dinonaktifkan karena kalibrasi statis tidak berlaku."] if not camera_static else [])
                    + (["Kontinuitas ID tracker terputus; total kendaraan unik dan flow crossing dinonaktifkan agar tidak terjadi hitung ganda lintas epoch."] if not tracking_continuity_reliable else [])
                    + (["Detector tidak mengembalikan kendaraan pada sampel video."] if not tracks else [])
                    + (["Analisis dibatasi pada sebagian durasi video sesuai pengaturan maksimum."] if effective_duration < duration - 0.05 else [])
                    + (["Pembacaan frame berakhir sebelum seluruh titik sampling selesai; periksa codec atau kerusakan file."] if sampled < total_samples else []),
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        from .transport.autonomy import build_video_only_profile
        report["autonomous_video_profile"] = build_video_only_profile(
            width=frame_width, height=frame_height, fps=fps, duration_s=duration,
            title=Path(video_path).stem, template_code=node_key,
            calibration_present=bool(valid_metric_calibration),
            road_reference_present=bool(road_ref),
        )
        report["autonomous_video_profile"]["analysis_scope"] = (
            "whole_frame_with_optional_legacy_references"
            if not road_ref else "optional_operator_reference_applied"
        )
    except Exception as exc:
        report["autonomous_video_profile"] = {
            "mode": "autonomous_video_only", "state": "profile_unavailable",
            "reason": f"{type(exc).__name__}: {str(exc)[:200]}",
            "gps_required": False, "operator_calibration_required": False,
        }
    try:
        from .trained_quality_pipeline import score_video_windows
        report["trained_quality_model"] = score_video_windows(
            video_path, duration, max_windows=4, window_seconds=8.0)
    except Exception as exc:
        report["trained_quality_model"] = {"state": "runtime_unavailable", "available": False,
            "reason": f"{type(exc).__name__}: {str(exc)[:240]}",
            "policy": "advisory_only_no_effect_on_vehicle_counts_or_source_frames"}
    report["model_pipeline"] = {
        "detector_registry": "shared_detector_registry",
        "detector": getattr(detector, "name", "unknown"),
        "trained_temporal_quality": report["trained_quality_model"].get("state"),
        "source_media_modified": False,
    }
    return report


def _traffic_condition_recommendation(frame_summaries: list[dict], calibrated_suggestion: str | None) -> dict:
    """Produce a cautious fill-in suggestion; it is not an official traffic measurement."""
    counts = [max(0, int(item.get("active_vehicle_count") or 0)) for item in frame_summaries]
    if not counts:
        return {"value": "Tidak Teridentifikasi", "evidence_level": "rendah", "method": "insufficient_samples",
                "basis": "Tidak tersedia frame valid untuk menilai kepadatan visual.", "review_required": True}
    presence = sum(value > 0 for value in counts) / len(counts)
    mean_count = sum(counts) / len(counts)
    if calibrated_suggestion:
        return {"value": calibrated_suggestion, "evidence_level": "sedang-tinggi",
                "method": "calibrated_speed_and_tracking", "presence_ratio": round(presence, 3),
                "mean_active_vehicles_in_road_roi_per_sample": round(mean_count, 2),
                "basis": "Saran berasal dari kecepatan track dan proporsi kendaraan lambat pada kamera terkalibrasi; tetap harus diverifikasi operator.",
                "review_required": True}
    if mean_count >= 8 and presence >= 0.70:
        value, level = "Padat", "sedang"
    elif mean_count >= 3 and presence >= 0.45:
        value, level = "Ramai", "sedang"
    elif mean_count > 0 and presence >= 0.10:
        value, level = "Lancar", "rendah"
    else:
        value, level = "Tidak Teridentifikasi", "rendah"
    return {"value": value, "evidence_level": level, "method": "visual_density_heuristic",
            "presence_ratio": round(presence, 3), "mean_vehicle_detections_per_sample": round(mean_count, 2),
            "basis": "Isian awal berdasarkan jumlah dan konsistensi deteksi kendaraan pada frame sampel. Tanpa kalibrasi kecepatan, sistem tidak menyimpulkan Macet atau Padat Merayap; ini bukan pengukuran arus maupun kecepatan.",
            "review_required": True}


def _shared_ai_analysis_report(video_path: str | Path) -> dict | None:
    """Return current AI Analysis evidence for the same physical file, if available."""
    try:
        from . import ai_analysis_queue
        path = Path(video_path).expanduser().resolve()
        stat = path.stat()
        item = ai_analysis_queue.get_item_for_path(path)
        if not item or item.get("status") != "completed":
            return None
        report = ai_analysis_queue.get_report(str(item.get("key") or ""))
        if not isinstance(report, dict):
            return None
        if not matches_current_file(report, size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns):
            return None
        return report
    except (OSError, TypeError, ValueError, RuntimeError):
        return None


def _build_transport_report_from_shared_evidence(
    shared: dict, *, job_id: str, video_path: str | Path,
    video_id: int | None, node_key: str | None, scene_key: str | None,
) -> dict:
    """Adapt AI Analysis evidence to Transport Intelligence without a second detector pass.

    This adapter intentionally publishes image-space evidence only. Metric distance,
    speed, lane flow and full queue length still require a validated calibration/ROI pass.
    """
    import shutil
    from . import ai_analysis_queue

    _ensure_dirs()
    snapshot_directory_id = f"{job_id}_snapshots"
    snapshot_dir = REPORT_DIR / snapshot_directory_id
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    snapshots = []
    for index, snapshot in enumerate(shared.get("snapshots") or [], start=1):
        if not isinstance(snapshot, dict):
            continue
        source = ai_analysis_queue.get_preview(str(snapshot.get("filename") or ""))
        if not source:
            continue
        filename = f"frame_{index:02d}.jpg"
        try:
            shutil.copy2(source, snapshot_dir / filename)
        except OSError:
            continue
        snapshots.append({"time_s": snapshot.get("time", snapshot.get("time_s")),
                          "detections": snapshot.get("detections", 0), "filename": filename})

    timeline = []
    for row in shared.get("timeline") or []:
        if not isinstance(row, dict):
            continue
        timeline.append({
            "time_s": row.get("time", row.get("time_s")),
            "detections": row.get("detections", 0),
            "active_vehicle_count": row.get("vehicle_detections", row.get("active_vehicle_count", 0)),
            "confirmed_stopped_vehicles": None,
            "classes": row.get("classes") or [],
            "objects": row.get("objects") or [],
            "queue": {"visible_queue_span_m": None, "queue_length_m": None,
                      "vehicle_count": None, "full_queue_length_available": False,
                      **{k:v for k,v in (row.get("queue_visual_evidence") or {}).items() if k in ("queue_extent_px","vehicle_count","status","stationary_candidates","note")}},
            "camera_motion_median_px": row.get("camera_motion_median_px"),
            "queue_visual_evidence": row.get("queue_visual_evidence") or row.get("queue"),
            "evidence_source": "shared_ai_analysis_timeline",
        })

    tracking = shared.get("tracking_analysis") if isinstance(shared.get("tracking_analysis"), dict) else {}
    visual = shared.get("traffic_visual_assessment") if isinstance(shared.get("traffic_visual_assessment"), dict) else {}
    weather = shared.get("weather_visual_assessment") if isinstance(shared.get("weather_visual_assessment"), dict) else {}
    condition = visual.get("label") or "Tidak Teridentifikasi"
    confidence = shared.get("mean_confidence")
    confidence_pct = round(float(confidence) * 100, 1) if isinstance(confidence, (int, float)) else None
    return {
        "job_id": job_id, "video_id": video_id, "node_key": node_key,
        "scene_key": scene_key or "scene_001", "video": Path(video_path).name,
        "detector": shared.get("detector"), "detector_available": shared.get("detector_available", False),
        "detector_inference_performed": shared.get("detector_inference_performed", False),
        "analysis_mode": "shared_ai_analysis_evidence_reuse",
        "analysis_mode_note": "Deteksi objek, asosiasi temporal, dan frame bukti digunakan ulang dari AI Analysis; tidak ada inferensi detector kedua.",
        "analysis_engine": "shared_visual_evidence_contract",
        "evidence_contract": VISUAL_EVIDENCE_CONTRACT,
        "shared_evidence_reuse": {"source": "AI Analysis", "duplicate_inference": False,
                                  "source_key": shared.get("key"), "source_updated_at": shared.get("updated_at")},
        "duration_seconds": shared.get("duration_seconds"),
        "analyzed_duration_s": shared.get("duration_seconds"),
        "sampled_frames": shared.get("sampled_frames", 0),
        "total_detections": shared.get("total_detections", 0),
        "vehicle_count_unique": tracking.get("vehicle_count_unique"),
        "tracker": tracking.get("tracker") or "shared AI Analysis tracker",
        "confidence_index": confidence_pct,
        "confidence_components": {"detection_confidence": confidence_pct,
                                   "tracking_persistence": None, "geometric_calibration": 0,
                                   "road_visibility": None},
        "calibration": {"valid_for_meter_measurement": False,
                        "validation_mode": "not_applied_shared_evidence",
                        "reason": "Kalibrasi fisik tidak dijalankan ulang. Gunakan analisis khusus setelah titik ukur lapangan tervalidasi."},
        "image_space_metrics": {"measurement_mode": "image_space_only_shared_evidence",
                                 "meters_available": False, "speed_available": False,
                                 "active_vehicle_count_mean": shared.get("mean_vehicles_per_sample"),
                                 "active_vehicle_count_max": max((r["active_vehicle_count"] for r in timeline if r["active_vehicle_count"] is not None),default=None),
                                 "unique_track_count": tracking.get("vehicle_count_unique"),
                                 "unique_track_count_status": tracking.get("unique_count_status")},
        "image_space_queue_measurement": {"max_queue_extent_px": (shared.get("queue_visual_assessment") or {}).get("max_queue_extent_px"),
            "candidate_frames": (shared.get("queue_visual_assessment") or {}).get("queue_candidate_frames"),
            "quality_status": "stationary_group_candidate_not_validated_lane", "unit": "px"},
        "queue_measurement": {"queue_length_max_m": None, "visible_queue_span_max_m": None,
                              "full_queue_length_available": False,
                              "note": "Rentang antrean meter tidak disimpulkan dari bukti image-space tanpa kalibrasi."},
        "queue_growth": {"trend": "not_calculated_without_metric_calibration", "change_m_per_min": None},
        "vehicle_directions": {"positive": 0, "negative": 0,
                                "positive_label": "Belum dikalibrasi", "negative_label": "Belum dikalibrasi"},
        "traffic_condition_recommendation": {"value": condition,
            "evidence_level": "sedang" if visual.get("level") in {"medium", "sedang"} else "rendah",
            "method": "shared_ai_visual_estimate", "basis": visual.get("detail") or "Estimasi visual dari AI Analysis; perlu verifikasi operator."},
        "weather_visual_assessment": weather,
        "timeline": timeline, "snapshots": snapshots,
        "snapshot_directory_id": snapshot_directory_id,
        "patterns": shared.get("patterns") or [],
        "classes": shared.get("classes") or [], "tracking_analysis": tracking,
        "traffic_visual_assessment": visual, "queue_visual_assessment": shared.get("queue_visual_assessment"),
        "spatial_distribution": shared.get("spatial_distribution"), "scan_coverage": shared.get("scan_coverage"),
        "evidence_provenance": shared.get("evidence_provenance"),
        "recommendations": [{"priority": "info", "action": "Gunakan kalibrasi kamera dan referensi lajur untuk memperoleh metrik meter/km/jam.",
                             "basis": "Laporan ini menggunakan ulang bukti visual tanpa pengukuran geometrik."}],
        "warnings": ["Bukti visual digunakan ulang dari AI Analysis; meter, km/jam, arus lajur, dan panjang antrean penuh tidak tersedia tanpa kalibrasi."],
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }


def _submit_shared_evidence_job(shared: dict, video_path: str | Path, *,
                                video_id: int | None, node_key: str | None,
                                scene_key: str | None) -> dict:
    job_id = uuid.uuid4().hex[:16]
    report = _build_transport_report_from_shared_evidence(
        shared, job_id=job_id, video_path=video_path, video_id=video_id,
        node_key=node_key, scene_key=scene_key)
    target = REPORT_DIR / f"{job_id}.json"
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)
    now = datetime.now().isoformat(timespec="seconds")
    job = {"job_id": job_id, "status": "completed", "progress": 1.0,
           "stage": "Bukti AI digunakan ulang · tanpa inferensi detector kedua",
           "error": None, "created_at": now, "updated_at": now, "finished_at": now,
           "video_path": str(Path(video_path).resolve()), "video_id": video_id,
           "node_key": node_key, "scene_key": scene_key or "scene_001",
           "report": report, "report_path": str(target), "reused_shared_evidence": True}
    with _LOCK:
        _JOBS[job_id] = job
        _save_job_state(job_id, job)
    return dict(job)


def submit_job(video_path: str | Path, detector_factory, *, calibration: dict | None = None,
               road_reference: dict | None = None, sample_fps: float = 2.0, max_seconds: float = 0.0,
               video_id: int | None = None, node_key: str | None = None,
               scene_key: str | None = None) -> dict:
    shared = _shared_ai_analysis_report(video_path)
    if calibration is None and road_reference is None and shared is not None:
        return _submit_shared_evidence_job(shared, video_path, video_id=video_id,
                                           node_key=node_key, scene_key=scene_key)
    job_id = uuid.uuid4().hex[:16]
    job = {"job_id": job_id, "status": "queued", "progress": 0.0, "stage": "Antrean", "error": None,
           "created_at": datetime.now().isoformat(timespec="seconds"), "report": None}
    job.update({"video_path": str(video_path), "video_id": video_id, "node_key": node_key,
                "scene_key": scene_key, "sample_fps": float(sample_fps), "max_seconds": float(max_seconds),
                "calibration": calibration, "road_reference": road_reference,
                "updated_at": job["created_at"]})
    try:
        stat = Path(video_path).expanduser().resolve().stat()
        job["source_signature"] = {"size_bytes": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)}
    except OSError:
        job["source_signature"] = None
    with _LOCK:
        _JOBS[job_id] = job
        _save_job_state(job_id, job)
    cached_timeline = shared.get("timeline") if isinstance(shared, dict) else None
    cached_detector_available = bool(shared.get("detector_available")) if isinstance(shared, dict) else None
    _EXECUTOR.submit(_run_job, job_id, str(video_path), detector_factory, calibration, road_reference,
                     sample_fps, max_seconds, video_id, node_key, scene_key,
                     cached_timeline, cached_detector_available)
    return dict(job)


def _run_job(job_id, video_path, detector_factory, calibration, road_reference, sample_fps, max_seconds,
             video_id=None, node_key=None, scene_key=None, cached_detection_timeline=None,
             cached_detector_available=None):
    from ..core.uaip.admission import AdmissionStopped, slot
    try:
        with slot(priority='background', role='traffic_intelligence'):
            return _run_job_admitted(job_id, video_path, detector_factory, calibration, road_reference, sample_fps, max_seconds, video_id, node_key, scene_key, cached_detection_timeline, cached_detector_available)
    except AdmissionStopped:
        return

def _run_job_admitted(job_id, video_path, detector_factory, calibration, road_reference, sample_fps, max_seconds,
             video_id=None, node_key=None, scene_key=None, cached_detection_timeline=None,
             cached_detector_available=None):
    with _LOCK:
        _JOBS[job_id].update(status="running", stage="Menunggu model AI Transport siap / terunduh", progress=0.01,
                             updated_at=datetime.now().isoformat(timespec="seconds"))
        _save_job_state(job_id, _JOBS[job_id])
    try:
        detector = detector_factory()
        with _LOCK:
            if job_id in _JOBS:
                _JOBS[job_id].update(stage="Model siap; memindai seluruh timeline video", progress=0.03,
                                     updated_at=datetime.now().isoformat(timespec="seconds"))
                _save_job_state(job_id, _JOBS[job_id])
        last_persisted = {"progress": 0.03, "stage": ""}
        def progress(value, stage):
            now_value = float(value)
            with _LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id].update(progress=now_value, stage=str(stage),
                                         updated_at=datetime.now().isoformat(timespec="seconds"))
                    if str(stage) != last_persisted["stage"] or now_value - last_persisted["progress"] >= 0.05:
                        _save_job_state(job_id, _JOBS[job_id])
                        last_persisted.update(progress=now_value, stage=str(stage))
        report = analyze_video(video_path, detector, calibration=calibration, road_reference=road_reference,
                               sample_fps=sample_fps, max_seconds=max_seconds, progress=progress,
                               cached_detection_timeline=cached_detection_timeline,
                               cached_detector_available=cached_detector_available)
        report["video_id"] = video_id
        report["node_key"] = node_key
        report["scene_key"] = scene_key or (road_reference or {}).get("scene_key") or "scene_001"
        report["road_reference_id"] = (road_reference or {}).get("id")
        progress(0.96, "Memeriksa kondisi cuaca visual (opsional)")
        try:
            from .ai_connectors import assess_visual_weather
            report["weather_visual_assessment"] = assess_visual_weather(video_path)
        except Exception as weather_exc:
            report["weather_visual_assessment"] = {"available": False, "weather_condition": "unknown",
                                                     "reason": str(weather_exc)[:240], "method": "not_available"}
        # Rule-based anomaly flags are descriptive evidence, not an additional AI prediction.
        timeline = report.get("timeline") or []
        anomalies = []
        valid_q = [(i, row) for i, row in enumerate(timeline)
                   if row.get("queue", {}).get("visible_queue_span_m") is not None]
        for (i0, prev), (i1, curr) in zip(valid_q, valid_q[1:]):
            old = float(prev["queue"]["visible_queue_span_m"]); new = float(curr["queue"]["visible_queue_span_m"])
            delta = new - old
            pct = (delta / max(1.0, old)) * 100.0
            if delta >= 50.0 or pct >= 40.0:
                anomalies.append({"type": "sudden_queue_growth", "from_s": prev["time_s"], "to_s": curr["time_s"],
                                  "delta_m": round(delta, 1), "change_pct": round(pct, 1),
                                  "evidence": "Perubahan rentang antrean yang terlihat antar-frame valid; periksa konsistensi kalibrasi dan apakah kepala/ekor tetap berada di dalam frame."})
        report["anomalies"] = anomalies
        recommendations = []
        queue_summary = report.get("queue_measurement") or {}
        if report.get("camera_motion_detected"):
            recommendations.append({"priority": "high", "action": "Lakukan kalibrasi dinamis/per frame atau gunakan footage kamera statis sebelum menerbitkan ukuran meter.", "basis": "Pergerakan kamera terdeteksi."})
        elif not report.get("calibration", {}).get("valid_for_meter_measurement"):
            recommendations.append({"priority": "high", "action": "Lengkapi pasangan titik kalibrasi lapangan dan centerline agar panjang antrean dapat diperkirakan dalam meter.", "basis": "Kalibrasi geometrik belum valid."})
        if queue_summary.get("queue_length_max_m") is not None and queue_summary["queue_length_max_m"] >= 500:
            recommendations.append({"priority": "high", "action": "Prioritaskan verifikasi kondisi antrean dan pantau perubahan pada interval berikutnya.", "basis": f"Panjang antrean maksimum terukur {queue_summary['queue_length_max_m']} m."})
        elif queue_summary.get("visible_queue_span_max_m") is not None and queue_summary["visible_queue_span_max_m"] >= 500:
            recommendations.append({"priority": "high", "action": "Periksa cakupan kamera dan konfirmasi batas kepala/ekor; rentang antrean yang terlihat sudah panjang.", "basis": f"Rentang di dalam frame mencapai {queue_summary['visible_queue_span_max_m']} m; total antrean dapat lebih panjang dan belum boleh disebut panjang penuh."})
        growth = report.get("queue_growth") or {}
        if growth.get("change_m_per_min") is not None and growth["change_m_per_min"] >= 20:
            recommendations.append({"priority": "high", "action": "Tingkatkan frekuensi pemantauan; antrean menunjukkan pertumbuhan cepat pada sampel ini.", "basis": f"Perubahan deskriptif {growth['change_m_per_min']} m/menit."})
        if report.get("confidence_index", 0) < 50:
            recommendations.append({"priority": "medium", "action": "Lakukan tinjauan manual pada frame bukti dan validasi hasil deteksi sebelum digunakan dalam laporan.", "basis": f"Confidence index {report.get('confidence_index', 0)}% dan bukti terbatas."})
        if not recommendations:
            recommendations.append({"priority": "info", "action": "Pertahankan pemantauan berkala dan bandingkan hasil dengan periode sebelumnya.", "basis": "Tidak ditemukan pemicu tindakan otomatis dari ambang analisis saat ini."})
        report["recommendations"] = recommendations
        report["recommendation_method"] = "transparent_rule_based_not_generative_ai"
        _ensure_dirs()
        report["job_id"] = job_id
        target = REPORT_DIR / f"{job_id}.json"
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, target)
        # Persist a queryable traffic session and time windows in the shared SQLite database.
        try:
            from ..database import db
            db.init_db()
            with db.transaction() as conn:
                conn.execute("""INSERT INTO traffic_sessions(job_id, video_id, node_key, scene_key, detector_name, measurement_mode,
                            status, report_path, observed_duration_s, summary_json, quality_json, created_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(job_id) DO UPDATE SET status=excluded.status, report_path=excluded.report_path,
                            observed_duration_s=excluded.observed_duration_s, summary_json=excluded.summary_json,
                            quality_json=excluded.quality_json""",
                             (job_id, video_id, node_key, report.get("scene_key"), report.get("detector"), report.get("image_space_metrics", {}).get("measurement_mode"),
                              "completed", str(target), float(report.get("analyzed_duration_s") or 0),
                              json.dumps(report.get("image_space_metrics") or {}, ensure_ascii=False),
                              json.dumps(report.get("measurement_quality") or {}, ensure_ascii=False),
                              report.get("created_at") or datetime.now().isoformat(timespec="seconds")))
                conn.execute("DELETE FROM traffic_metric_windows WHERE job_id = ?", (job_id,))
                conn.execute("DELETE FROM traffic_events WHERE job_id = ?", (job_id,))
                conn.execute("DELETE FROM traffic_vehicle_tracks WHERE job_id = ?", (job_id,))
                for window in report.get("timeline") or []:
                    conn.execute("""INSERT INTO traffic_metric_windows(job_id, media_time_s, active_vehicle_count,
                                stopped_vehicle_count, visual_road_coverage_pct, time_occupancy_sample,
                                queue_extent_px, metric_json) VALUES(?,?,?,?,?,?,?,?)""",
                                 (job_id, float(window.get("time_s") or 0), int(window.get("active_vehicle_count") or 0),
                                  int(window.get("confirmed_stopped_vehicles") or 0), window.get("visual_road_coverage_pct"),
                                  int(bool(window.get("time_occupancy_sample"))),
                                  (window.get("queue") or {}).get("queue_extent_px"),
                                  json.dumps(window, ensure_ascii=False)))
                for event in report.get("traffic_events") or []:
                    conn.execute("""INSERT INTO traffic_events(job_id, event_type, start_s, end_s, quality_status, event_json)
                                VALUES(?,?,?,?,?,?)""",
                                 (job_id, event.get("type"), event.get("start_s"), event.get("end_s"),
                                  event.get("quality_status"), json.dumps(event, ensure_ascii=False)))
                for track in report.get("track_summaries") or []:
                    conn.execute("""INSERT INTO traffic_vehicle_tracks(job_id, track_id, vehicle_class, first_seen_s,
                                last_seen_s, observations, lane_id, direction, stopped_status, mean_detection_confidence,
                                track_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                                 (job_id, track.get("track_id"), track.get("vehicle_class"), track.get("first_seen_s"),
                                  track.get("last_seen_s"), track.get("observations"), track.get("lane_id"),
                                  track.get("direction"), track.get("stopped_status"),
                                  track.get("mean_detection_confidence"), json.dumps(track, ensure_ascii=False)))
        except Exception as persist_exc:
            log.warning("Laporan tersimpan tetapi indeks SQLite traffic belum dapat diperbarui: %s", str(persist_exc)[:240])
        with _LOCK:
            _JOBS[job_id].update(status="completed", progress=1.0, stage="Selesai", report=report,
                                 report_path=str(target), finished_at=datetime.now().isoformat(timespec="seconds"),
                                 updated_at=datetime.now().isoformat(timespec="seconds"))
            _save_job_state(job_id, _JOBS[job_id])
    except Exception as exc:
        log.exception("Analisis lalu lintas %s gagal", job_id)
        with _LOCK:
            if job_id in _JOBS:
                _JOBS[job_id].update(status="failed", stage="Gagal", error=str(exc)[:600], progress=1.0,
                                     finished_at=datetime.now().isoformat(timespec="seconds"),
                                     updated_at=datetime.now().isoformat(timespec="seconds"))
                _save_job_state(job_id, _JOBS[job_id])


def list_reports(node_key: str | None = None, limit: int = 100) -> list[dict]:
    _ensure_dirs()
    rows = []
    for path in sorted(REPORT_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if node_key and str(data.get("node_key") or "").casefold() != str(node_key).casefold():
                continue
            rows.append({k: data.get(k) for k in ("job_id", "video_id", "node_key", "video", "created_at",
                                                  "vehicle_count_unique", "median_speed_kmh", "traffic_condition_suggestion",
                                                  "confidence_index", "queue_measurement", "queue_growth")})
            if len(rows) >= max(1, min(500, int(limit))):
                break
        except Exception:
            continue
    return rows


def get_job(job_id: str) -> dict | None:
    safe_id = _safe_key(job_id)
    with _LOCK:
        found = _JOBS.get(safe_id)
        if found:
            return dict(found)
    path = REPORT_DIR / f"{safe_id}.json"
    if path.is_file():
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            return {"job_id": safe_id, "status": "completed", "progress": 1.0,
                    "stage": "Selesai", "report": report, "report_path": str(path)}
        except Exception:
            pass
    saved = _read_job_state().get(safe_id)
    if not isinstance(saved, dict):
        return None
    restored = dict(saved)
    restored["job_id"] = safe_id
    if restored.get("status") in {"queued", "running"}:
        restored.update({
            "status": "interrupted", "stage": "Terhenti saat aplikasi dimulai ulang",
            "error": "Proses analisis terhenti karena aplikasi ditutup/restart. Video dan data sumber tetap tersimpan; jalankan ulang analisis untuk melanjutkan.",
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        _save_job_state(safe_id, restored)
    return restored


def get_job_status(job_id: str) -> dict | None:
    """Return lightweight status metadata without serializing the full report."""
    safe_id = _safe_key(job_id)
    fields = ("job_id", "status", "progress", "stage", "error", "created_at", "updated_at",
              "finished_at", "video_id", "node_key", "scene_key")
    with _LOCK:
        found = _JOBS.get(safe_id)
        if isinstance(found, dict):
            return {key: found.get(key) for key in fields}
    # Recovery path for jobs loaded from a previous process. This is not the
    # hot polling path, because active jobs live in _JOBS.
    saved = _read_job_state().get(safe_id)
    if not isinstance(saved, dict):
        report_path = REPORT_DIR / f"{safe_id}.json"
        if report_path.is_file():
            return {"job_id": safe_id, "status": "completed", "progress": 1.0,
                    "stage": "Selesai", "error": None}
        return None
    status = {key: saved.get(key) for key in fields}
    status["job_id"] = safe_id
    if status.get("status") in {"queued", "running"}:
        status.update({"status": "interrupted", "stage": "Terhenti saat aplikasi dimulai ulang",
                       "error": "Analisis terhenti saat aplikasi ditutup atau dimulai ulang. Jalankan ulang pekerjaan untuk melanjutkan."})
    return status


def get_job_report(job_id: str) -> dict | None:
    """Load a completed report only when the UI actually opens its results."""
    safe_id = _safe_key(job_id)
    with _LOCK:
        found = _JOBS.get(safe_id)
        if isinstance(found, dict) and isinstance(found.get("report"), dict):
            return found["report"]
    path = REPORT_DIR / f"{safe_id}.json"
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def snapshot_path(job_id: str, filename: str) -> Path | None:
    safe_job = _safe_key(job_id)
    safe_file = Path(filename).name
    report = get_job(safe_job)
    data = (report or {}).get("report") or {}
    directory = data.get("snapshot_directory_id")
    if not directory or not safe_file.startswith("frame_"):
        return None
    target = (REPORT_DIR / _safe_key(directory) / safe_file).resolve()
    try:
        target.relative_to(REPORT_DIR.resolve())
    except ValueError:
        return None
    return target if target.is_file() else None
