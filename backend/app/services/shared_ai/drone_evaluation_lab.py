"""Source-video-grouped drone detector evaluation and persisted quality baselines."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
import uuid
from pathlib import Path
from threading import RLock
from typing import Any, Callable

import cv2
import numpy as np

from .quality_regression import compare_quality
from .canonical_vehicle_taxonomy import normalize_class_label, label_from_class_id


class EvaluationLabStore:
    def __init__(self, db_path: str | Path | None = None):
        self._path = Path(db_path).expanduser() if db_path else None
        self._lock = RLock()
        self._ready: set[str] = set()

    @property
    def path(self) -> Path:
        if self._path is not None:
            return self._path
        override = os.getenv("DVP_DRONE_EVALUATION_DB")
        if override:
            return Path(override).expanduser()
        from ...core.config import paths
        return paths.data / "intelligence" / "model_evaluation" / "evaluation_lab.sqlite3"

    def _connect(self):
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=20.0)
        conn.execute("PRAGMA busy_timeout=20000")
        key = str(path.resolve())
        with self._lock:
            if key not in self._ready:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS evaluation_runs (
                        run_id TEXT PRIMARY KEY,
                        dataset_version_id TEXT NOT NULL,
                        model_id TEXT,
                        status TEXT NOT NULL,
                        progress REAL NOT NULL DEFAULT 0,
                        stage TEXT,
                        result_json TEXT,
                        error TEXT,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_evaluation_runs_dataset
                        ON evaluation_runs(dataset_version_id, created_at DESC);
                    CREATE TABLE IF NOT EXISTS evaluation_baselines (
                        dataset_version_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        metrics_json TEXT NOT NULL,
                        set_at REAL NOT NULL
                    );
                """)
                conn.commit()
                self._ready.add(key)
        return conn

    def create_run(self, dataset_version_id: str, model_id: str | None = None) -> str:
        run_id = "eval-" + uuid.uuid4().hex[:16]
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("INSERT INTO evaluation_runs(run_id,dataset_version_id,model_id,status,progress,stage,created_at,updated_at) VALUES(?,?,?,'queued',0,'Menunggu slot evaluasi',?,?)",
                         (run_id, str(dataset_version_id), str(model_id) if model_id is not None else None, now, now))
            conn.commit()
        finally:
            conn.close()
        return run_id

    def update_run(self, run_id: str, *, status: str | None = None, progress: float | None = None,
                   stage: str | None = None, result: dict | None = None, error: str | None = None) -> None:
        fields, values = [], []
        for key, value in (("status", status), ("progress", progress), ("stage", stage),
                           ("result_json", json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False) if result is not None else None),
                           ("error", error)):
            if value is not None:
                fields.append(f"{key}=?")
                values.append(value)
        if not fields:
            return
        fields.append("updated_at=?")
        values.extend([time.time(), str(run_id)])
        conn = self._connect()
        try:
            conn.execute(f"UPDATE evaluation_runs SET {','.join(fields)} WHERE run_id=?", values)
            conn.commit()
        finally:
            conn.close()

    def get_run(self, run_id: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT run_id,dataset_version_id,model_id,status,progress,stage,result_json,error,created_at,updated_at FROM evaluation_runs WHERE run_id=?",
                               (str(run_id),)).fetchone()
        finally:
            conn.close()
        return _run_row(row) if row else None

    def list_runs(self, limit: int = 20) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT run_id,dataset_version_id,model_id,status,progress,stage,result_json,error,created_at,updated_at FROM evaluation_runs ORDER BY created_at DESC LIMIT ?",
                                (max(1, min(100, int(limit))),)).fetchall()
        finally:
            conn.close()
        return [_run_row(row) for row in rows]

    def mark_orphaned_runs(self, live_run_ids: set[str] | None = None) -> int:
        """Mark queued/running jobs interrupted after process restart; never auto-replay a partial evaluation."""
        live = {str(value) for value in (live_run_ids or set())}
        conn = self._connect()
        now = time.time()
        changed = 0
        try:
            rows = conn.execute("SELECT run_id FROM evaluation_runs WHERE status IN ('queued','running')").fetchall()
            for (run_id,) in rows:
                if str(run_id) in live:
                    continue
                conn.execute("UPDATE evaluation_runs SET status='interrupted',stage='Terputus oleh restart aplikasi',error='Evaluation job tidak dilanjutkan otomatis; jalankan ulang untuk menghindari baseline parsial.',updated_at=? WHERE run_id=?",
                             (now, str(run_id)))
                changed += 1
            conn.commit()
        finally:
            conn.close()
        return changed

    def set_baseline(self, dataset_version_id: str, run_id: str) -> dict:
        run = self.get_run(run_id)
        if not run or run.get("status") != "completed" or not isinstance(run.get("result"), dict):
            raise ValueError("Baseline hanya dapat ditetapkan dari run evaluasi yang selesai.")
        metrics = run["result"].get("metrics") or {}
        required = ("mAP_50", "mAP_50_95", "precision_iou50_mean", "recall_iou50_mean")
        if metrics.get("evaluation_complete") is not True:
            raise ValueError("Evaluasi held-out belum lengkap; baseline tidak dapat ditetapkan.")
        if int(metrics.get("test_images") or 0) < 20 or int(metrics.get("dataset_source_video_groups") or 0) < 5:
            raise ValueError("Baseline memerlukan minimal 20 frame test dan 5 video/sesi sumber independen.")
        if any(_finite(metrics.get(name)) is None for name in required):
            raise ValueError("Metrik held-out tidak lengkap; baseline tidak dapat ditetapkan.")
        if str(run.get("dataset_version_id")) != str(dataset_version_id):
            raise ValueError("Run berasal dari versi dataset yang berbeda.")
        conn = self._connect()
        try:
            conn.execute("INSERT INTO evaluation_baselines(dataset_version_id,run_id,metrics_json,set_at) VALUES(?,?,?,?) ON CONFLICT(dataset_version_id) DO UPDATE SET run_id=excluded.run_id,metrics_json=excluded.metrics_json,set_at=excluded.set_at",
                         (str(dataset_version_id), str(run_id), json.dumps(metrics, separators=(",", ":"), allow_nan=False), time.time()))
            conn.commit()
        finally:
            conn.close()
        return self.get_baseline(dataset_version_id)

    def get_baseline(self, dataset_version_id: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT dataset_version_id,run_id,metrics_json,set_at FROM evaluation_baselines WHERE dataset_version_id=?",
                               (str(dataset_version_id),)).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        try:
            metrics = json.loads(row[2])
        except (TypeError, ValueError):
            return None
        return {"dataset_version_id": row[0], "run_id": row[1], "metrics": metrics, "set_at": row[3]}

    def regression_for(self, dataset_version_id: str, metrics: dict) -> dict:
        baseline = self.get_baseline(dataset_version_id)
        return compare_quality(metrics, baseline.get("metrics") if baseline else None)


def _run_row(row) -> dict:
    try:
        result = json.loads(row[6]) if row[6] else None
    except (TypeError, ValueError):
        result = None
    return {"run_id": row[0], "dataset_version_id": row[1], "model_id": row[2],
            "status": row[3], "progress": float(row[4] or 0), "stage": row[5],
            "result": result, "error": row[7], "created_at": row[8], "updated_at": row[9]}


def _finite(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def source_video_split(version_id: str, groups: list[str]) -> dict[str, str]:
    """Use the exact deterministic source-video grouping policy used by dataset export."""
    ordered = sorted({str(value) for value in groups if str(value)})
    ordered = sorted(ordered, key=lambda value: __import__("hashlib").sha256(f"{version_id}|{value}".encode()).hexdigest())
    if len(ordered) >= 5:
        test_n = max(1, round(len(ordered) * 0.15))
        val_n = max(1, round(len(ordered) * 0.15))
        if test_n + val_n >= len(ordered):
            test_n, val_n = 1, 1
        mapping = {group: "train" for group in ordered}
        for group in ordered[:test_n]:
            mapping[group] = "test"
        for group in ordered[test_n:test_n + val_n]:
            mapping[group] = "val"
        return mapping
    if len(ordered) >= 3:
        mapping = {group: "train" for group in ordered}
        mapping[ordered[0]] = "test"
        mapping[ordered[1]] = "val"
        return mapping
    return {group: "train" for group in ordered}


def _normal_label(value: Any) -> str:
    return normalize_class_label(value or "unknown")


def _iou_xyxy(a, b) -> float:
    ax1, ay1, ax2, ay2 = map(float, a)
    bx1, by1, bx2, by2 = map(float, b)
    ix1, iy1, ix2, iy2 = max(ax1, bx1), max(ay1, by1), min(ax2, bx2), min(ay2, by2)
    intersection = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    return intersection / max(1e-12, area_a + area_b - intersection)


def _ap_101(tp: list[int], fp: list[int], total_gt: int) -> float:
    if total_gt <= 0:
        return float("nan")
    if not tp:
        return 0.0
    tp_cum = np.cumsum(np.asarray(tp, dtype=np.float64))
    fp_cum = np.cumsum(np.asarray(fp, dtype=np.float64))
    recall = tp_cum / max(1, total_gt)
    precision = tp_cum / np.maximum(1.0, tp_cum + fp_cum)
    values = []
    for threshold in np.linspace(0.0, 1.0, 101):
        eligible = precision[recall >= threshold]
        values.append(float(np.max(eligible)) if eligible.size else 0.0)
    return float(np.mean(values))


def _metrics_at_threshold(ground_truths: list[dict], predictions: list[dict], threshold: float,
                          *, small_only: bool = False) -> dict:
    classes = sorted({_normal_label(box["class_name"]) for row in ground_truths for box in row.get("boxes", [])
                      if not small_only or float(box.get("area_px") or 0) <= 32 * 32})
    class_aps, total_tp, total_fp, total_gt = [], 0, 0, 0
    per_class = {}
    for class_name in classes:
        gt_by_image = {}
        count_gt = 0
        for row in ground_truths:
            items = []
            for box in row.get("boxes", []):
                if _normal_label(box.get("class_name")) != class_name:
                    continue
                if small_only and float(box.get("area_px") or 0) > 32 * 32:
                    continue
                items.append(box["box"])
            gt_by_image[str(row["image_id"])] = {"boxes": items, "matched": [False] * len(items)}
            count_gt += len(items)
        if count_gt <= 0:
            continue
        pred_rows = [p for p in predictions if _normal_label(p.get("class_name")) == class_name]
        pred_rows.sort(key=lambda row: float(row.get("confidence") or 0.0), reverse=True)
        tps, fps = [], []
        for pred in pred_rows:
            record = gt_by_image.get(str(pred["image_id"]), {"boxes": [], "matched": []})
            best_iou, best_index = 0.0, -1
            for index, gt_box in enumerate(record["boxes"]):
                if record["matched"][index]:
                    continue
                score = _iou_xyxy(pred["box"], gt_box)
                if score > best_iou:
                    best_iou, best_index = score, index
            if best_iou >= threshold and best_index >= 0:
                record["matched"][best_index] = True
                tps.append(1); fps.append(0)
                total_tp += 1
            else:
                tps.append(0); fps.append(1)
                total_fp += 1
        ap = _ap_101(tps, fps, count_gt)
        class_aps.append(ap)
        total_gt += count_gt
        per_class[class_name] = {"ap": round(ap, 6), "ground_truth": count_gt,
                                 "predictions": len(pred_rows)}
    precision = total_tp / max(1, total_tp + total_fp)
    recall = total_tp / max(1, total_gt)
    return {"ap": float(np.mean(class_aps)) if class_aps else 0.0,
            "precision": precision, "recall": recall, "tp": total_tp,
            "fp": total_fp, "ground_truth": total_gt, "per_class": per_class}


def summarize_detection_metrics(ground_truths: list[dict], predictions: list[dict], *,
                                source_video_groups: int = 0, elapsed_seconds: float = 0.0) -> dict:
    thresholds = [round(0.50 + 0.05 * index, 2) for index in range(10)]
    by_threshold = {threshold: _metrics_at_threshold(ground_truths, predictions, threshold)
                    for threshold in thresholds}
    small50 = _metrics_at_threshold(ground_truths, predictions, 0.50, small_only=True)
    base = by_threshold[0.5]
    return {
        "test_images": len(ground_truths),
        "test_annotations": sum(len(row.get("boxes") or []) for row in ground_truths),
        "test_source_video_groups": int(source_video_groups),
        "prediction_count": len(predictions),
        "precision_iou50_mean": round(base["precision"], 6),
        "recall_iou50_mean": round(base["recall"], 6),
        "mAP_50": round(base["ap"], 6),
        "mAP_50_95": round(float(np.mean([row["ap"] for row in by_threshold.values()])), 6),
        "AP_small_50": round(small50["ap"], 6),
        "latency_ms_per_image": round(elapsed_seconds * 1000.0 / max(1, len(ground_truths)), 3),
        "inference_fps": round(len(ground_truths) / max(1e-9, elapsed_seconds), 3) if elapsed_seconds > 0 else None,
        "per_class_iou50": base["per_class"],
        "iou_thresholds": thresholds,
        "evaluation_protocol": "source_video_grouped_test_only_coco_bbox_ap101_v1",
        "small_object_definition": "ground-truth bbox area <= 32x32 pixels",
    }


def evaluate_detector(detector: Any, annotation_rows: list[dict], *,
                      resolve_frame: Callable[[dict], Path],
                      detect_fn: Callable[[Any, np.ndarray, int], list[dict]] | None = None,
                      progress: Callable[[float, str], None] | None = None,
                      should_stop: Callable[[], bool] | None = None) -> dict:
    """Run a detector on approved, held-out source frames and calculate COCO-style bbox metrics."""
    ground_truths, predictions = [], []
    start = time.perf_counter()
    skipped = []
    inference_errors = 0
    for index, annotation in enumerate(annotation_rows):
        if should_stop and should_stop():
            raise InterruptedError("Evaluasi dihentikan")
        path = resolve_frame(annotation)
        frame = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if frame is None:
            skipped.append({"annotation_id": annotation.get("id"), "reason": "frame_unreadable"})
            continue
        height, width = frame.shape[:2]
        image_id = str(annotation.get("id") or index)
        gt_boxes = []
        for box in annotation.get("boxes") or []:
            try:
                x, y = float(box["x"]), float(box["y"])
                bw, bh = float(box["width"]), float(box["height"])
                if not all(math.isfinite(v) for v in (x, y, bw, bh)) or bw <= 0 or bh <= 0:
                    continue
                x1, y1 = max(0.0, x), max(0.0, y)
                x2, y2 = min(1.0, x + bw), min(1.0, y + bh)
                if x2 <= x1 or y2 <= y1:
                    continue
                gt_boxes.append({"class_name": _normal_label(box.get("class_name")),
                                 "box": [x1, y1, x2, y2],
                                 "area_px": (x2 - x1) * width * (y2 - y1) * height})
            except (TypeError, ValueError, KeyError):
                continue
        ground_truths.append({"image_id": image_id, "boxes": gt_boxes,
                              "source_video_id": str(annotation.get("video_id") or annotation.get("job_id") or "unknown"),
                              "width": width, "height": height})
        try:
            rows = (detect_fn(detector, frame, index) if detect_fn is not None else
                    detector.detect_regions(frame) if hasattr(detector, "detect_regions") else [])
        except Exception as exc:
            inference_errors += 1
            skipped.append({"annotation_id": annotation.get("id"), "reason": f"detector_error:{type(exc).__name__}"})
            rows = []
        for detection in rows or []:
            raw = detection.get("box") or []
            if len(raw) != 4:
                continue
            try:
                x1, y1, x2, y2 = map(float, raw)
                if max(abs(x1), abs(y1), abs(x2), abs(y2)) > 1.5:
                    x1, x2 = x1 / width, x2 / width
                    y1, y2 = y1 / height, y2 / height
                box = [max(0.0, min(1.0, x1)), max(0.0, min(1.0, y1)),
                       max(0.0, min(1.0, x2)), max(0.0, min(1.0, y2))]
                if box[2] <= box[0] or box[3] <= box[1]:
                    continue
                predicted_label = (detection.get("label") or detection.get("class_name")
                                   or label_from_class_id(detection.get("class_id"))
                                   or f"class_{detection.get('class_id', -1)}")
                predictions.append({"image_id": image_id,
                                    "class_name": _normal_label(predicted_label),
                                    "confidence": max(0.0, min(1.0, float(detection.get("confidence") or 0.0))),
                                    "box": box})
            except (TypeError, ValueError, OverflowError):
                continue
        if progress:
            progress((index + 1) / max(1, len(annotation_rows)),
                     f"Evaluasi test set {index + 1}/{len(annotation_rows)}")
    elapsed = time.perf_counter() - start
    metrics = summarize_detection_metrics(
        ground_truths, predictions,
        source_video_groups=len({row["source_video_id"] for row in ground_truths}),
        elapsed_seconds=elapsed,
    )
    metrics.update({"skipped_frames": len(skipped), "inference_errors": inference_errors,
                    "evaluation_complete": bool(not skipped and len(ground_truths) == len(annotation_rows)),
                    "skipped_details": skipped[:50],
                    "model_name": str(getattr(detector, "name", detector.__class__.__name__)),
                    "model_runtime": str(getattr(detector, "runtime", "unknown")),
                    "model_note": str(getattr(detector, "model_note", "") or "")[:300]})
    return metrics


_STORE = EvaluationLabStore()


def get_evaluation_lab_store() -> EvaluationLabStore:
    return _STORE
