"""Analisis video drone secara lokal.

PENTING — batas kemampuan (ditampilkan juga di UI):
* Tanpa GPS, identifikasi titik pemantauan (1, 2, 3, ...) adalah ESTIMASI TEMPORAL:
  lintasan dibagi menurut urutan template dan dirapikan ke batas perubahan adegan.
  Ini bukan pengenalan lokasi oleh model terlatih, sehingga setiap kandidat
  ditandai "perlu verifikasi operator".
* Deteksi putar balik memakai dua sinyal visual yang benar-benar dihitung:
  (1) kemiripan cermin (frame sebelum dan sesudah putar balik saling mirip karena
  drone melewati area yang sama) dan (2) pembalikan arah gerak kamera (phase
  correlation antarframe).
* RT-DETRv4-S COCO ONNX adalah detector utama profil CPU 16 GB sesuai konfigurasi operator.
  YOLOX-S COCO OpenCV Zoo tetap tersedia sebagai fallback otomatis; NanoDet-Plus hanya diagnostik opt-in.
  Model COCO umum bukan model drone khusus; hasil wajib dievaluasi pada data drone berlabel.
"""
from __future__ import annotations

import math
import time
import hashlib
import copy
import json
import os
import shutil
import threading
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from ..core.config import paths
from ..core.logging_setup import get_logger
from ..core.templates_config import point_map
from .shared_ai.policy import resolve_sampling_policy, focused_sample_fractions, candidate_needs_refinement
from .shared_ai.detection import detect_regions_shared
from .shared_ai.evidence import provenance_for_file
from .visual_evidence_contract import VISUAL_EVIDENCE_CONTRACT

log = get_logger("ai")
_PRETRAINED_DETECTOR_LOCK = threading.RLock()
_SHARED_YOLOX_LOCK = threading.RLock()
_SHARED_YOLOX_DETECTOR = None
_SHARED_YOLOX_KEY = None
_PRETRAINED_DETECTOR_NAME = "object_detection_nanodet_2022nov.onnx"
_PRETRAINED_DETECTOR_URL = "https://huggingface.co/opencv/object_detection_nanodet/resolve/main/object_detection_nanodet_2022nov.onnx"
_PRETRAINED_DETECTOR_MIRRORS = (
    _PRETRAINED_DETECTOR_URL,
    "https://huggingface.co/opencv/opencv_zoo/resolve/main/models/object_detection_nanodet/object_detection_nanodet_2022nov.onnx",
)
_PRETRAINED_DETECTOR_SHA256 = "4b82da9944b88577175ee23a459dce2e26e6e4be573def65b1055dc2d9720186"
_PRETRAINED_DETECTOR_SIZE = 3_800_954
_PRETRAINED_DETECTOR_ERROR: str | None = None
_PRETRAINED_DETECTOR_LAST_ATTEMPT = 0.0
_NANODET_DIAGNOSTIC_FAILED = False


def _nanodet_diagnostic_enabled() -> bool:
    """Require a deliberate two-flag diagnostic opt-in for the known incompatible export."""
    return (os.environ.get("DVP_ENABLE_NANODET", "0") == "1"
            and os.environ.get("DVP_NANODET_DIAGNOSTIC_OPT_IN", "0") == "1")
_DETECTOR_BOOTSTRAP_LOCK = threading.RLock()
_DETECTOR_BOOTSTRAP_THREAD: threading.Thread | None = None
_DETECTOR_RUNTIME_STATUS_CACHE: dict | None = None
_DETECTOR_RUNTIME_STATUS_CACHE_AT = 0.0
_DETECTOR_RUNTIME_STATUS_CACHE_TTL = 7.0
_DETECTOR_BOOTSTRAP_STATE = {
    "state": "not_started", "progress_percent": 0, "downloaded_bytes": 0,
    "total_bytes": _PRETRAINED_DETECTOR_SIZE, "model_name": "NanoDet-Plus COCO (OpenCV DNN)",
    "license": "Apache-2.0", "error": None, "started_at": None,
    "completed_at": None, "runtime": None, "retry_count": 0,
    "commercial_permission_status": "model_files_apache_2_0",
    "yolox_candidate": {"state": "legacy_unverified_disabled", "ready": False,
                         "reason": "Checkpoint YOLOX-Nano pihak ketiga tidak digunakan. YOLOX-S OpenCV Zoo dipasang terpisah dengan SHA-256 terverifikasi."},
    
}



def _allow_unverified_yolox() -> bool:
    """Reject unverified custom YOLOX-Nano checkpoints; official OpenCV Zoo YOLOX-S has its own pinned loader."""
    return False


def _resolve_yolox_input_shape(raw_shape) -> list[int]:
    """Resolve symbolic dimensions by NCHW axis while preserving fixed dimensions."""
    expected = [1, 3, 416, 416]
    shape = list(raw_shape or [])
    if len(shape) != 4:
        raise ValueError(f"Kontrak input YOLOX harus rank-4 NCHW, aktual {shape}")
    resolved = [dim if isinstance(dim, int) and dim > 0 else expected[axis]
                for axis, dim in enumerate(shape)]
    if resolved[1] != 3:
        raise ValueError(f"Channel input YOLOX harus 3, aktual {shape}")
    if resolved != expected:
        raise ValueError(f"Dimensi input YOLOX tidak kompatibel dengan Nano 416 NCHW: {shape}")
    return resolved


def _validate_yolox_onnx(path: Path) -> dict:
    """Load and execute the official 416px YOLOX-Nano ONNX graph before activation.

    Dynamic ONNX dimensions are resolved by axis. In particular, a symbolic NCHW
    channel dimension must remain 3 rather than being mistaken for the input size.
    ONNX Runtime is preferred, with OpenCV DNN as a real-forward fallback when ORT
    is unavailable or cannot execute this graph on the current installation.
    """
    import cv2

    blob = np.full((1, 3, 416, 416), 114.0, dtype=np.float32)
    output = None
    runtime = None
    ort_error = None
    try:
        from ..core.uaip.runtime_paths import activate_runtime
        activate_runtime("onnx")
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, min(4, int(os.environ.get("DVP_CPU_INFERENCE_THREADS", "4") or 4)))
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
        input_meta = session.get_inputs()[0]
        raw_shape = list(input_meta.shape or [])
        resolved = _resolve_yolox_input_shape(raw_shape)
        if "float" not in str(getattr(input_meta, "type", "tensor(float)")).casefold():
            raise ValueError(f"Input YOLOX harus float32, aktual {getattr(input_meta, 'type', None)}")
        output = session.run(None, {input_meta.name: blob})[0]
        runtime = "onnxruntime-cpu"
    except Exception as exc:
        ort_error = f"{type(exc).__name__}: {str(exc)[:180]}"
        try:
            net = cv2.dnn.readNetFromONNX(str(path))
            net.setInput(blob)
            output = net.forward()
            runtime = "opencv-dnn-cpu"
        except Exception as cv_exc:
            raise RuntimeError(
                "Forward YOLOX gagal pada ONNX Runtime dan OpenCV DNN; "
                f"ORT={ort_error}; OpenCV={type(cv_exc).__name__}: {str(cv_exc)[:180]}"
            ) from cv_exc
    arr = np.asarray(output)
    squeezed = np.squeeze(arr)
    if squeezed.ndim != 2:
        raise ValueError(f"Output YOLOX tidak 2D setelah squeeze: {arr.shape}")
    if squeezed.shape[1] == 85:
        anchors, channels = squeezed.shape
    elif squeezed.shape[0] == 85:
        anchors, channels = squeezed.shape[1], squeezed.shape[0]
    else:
        raise ValueError(f"Output YOLOX harus memuat 85 kanal COCO, aktual {arr.shape}")
    expected_anchors = sum((416 // stride) ** 2 for stride in (8, 16, 32))
    if anchors != expected_anchors:
        raise ValueError(f"Jumlah anchor YOLOX tidak sesuai input 416: {anchors}, diharapkan {expected_anchors}")
    if not np.isfinite(squeezed).all():
        raise ValueError("Output forward YOLOX memuat nilai NaN/Inf.")
    return {"runtime": runtime, "input_shape": [1, 3, 416, 416],
            "declared_input_shape": raw_shape if 'raw_shape' in locals() else None,
            "output_shape": list(arr.shape), "anchors": int(anchors), "channels": int(channels),
            "forward_pass": True, "onnxruntime_fallback_reason": ort_error if runtime == "opencv-dnn-cpu" else None}


def _quarantine_yolox(path: Path, reason: str) -> Path | None:
    import datetime
    try:
        quarantine = paths.models / "quarantine"
        quarantine.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        target = quarantine / f"{path.name}.{stamp}.invalid"
        os.replace(path, target)
        sidecar = path.with_suffix(path.suffix + ".manifest.json")
        if sidecar.exists():
            os.replace(sidecar, target.with_suffix(target.suffix + ".manifest.json"))
        log.warning("YOLOX invalid dipindahkan ke karantina: %s (%s)", target.name, reason[:180])
        return target
    except OSError as exc:
        log.warning("Berkas YOLOX invalid tidak dapat dikarantina: %s", exc)
        return None


def ensure_pretrained_yolox(*, force: bool = False) -> tuple[Path | None, str | None]:
    """Ensure public YOLOX-Nano ONNX is complete, hashed, forward-tested and atomically activated.

    Existing files are never trusted based on file size alone. A forced refresh downloads
    beside the working file and replaces it only after the new file passes a real forward.
    """
    global _PRETRAINED_DETECTOR_ERROR, _PRETRAINED_DETECTOR_LAST_ATTEMPT
    destination = paths.models / _PRETRAINED_DETECTOR_NAME
    sidecar = destination.with_suffix(destination.suffix + ".manifest.json")
    with _PRETRAINED_DETECTOR_LOCK:
        paths.models.mkdir(parents=True, exist_ok=True)
        if destination.is_file() and not force:
            try:
                if destination.stat().st_size < 500_000 or destination.stat().st_size > 24 * 1024 * 1024:
                    raise ValueError("Ukuran file model di luar batas valid.")
                validation = _validate_yolox_onnx(destination)
                digest = hashlib.sha256(destination.read_bytes()).hexdigest()
                existing = {}
                if sidecar.is_file():
                    try:
                        existing = json.loads(sidecar.read_text(encoding="utf-8"))
                    except (ValueError, OSError):
                        existing = {}
                if existing.get("sha256") and existing["sha256"] != digest:
                    raise ValueError("SHA-256 tidak cocok dengan sidecar model.")
                manifest = {"model_name": _PRETRAINED_DETECTOR_NAME, "source_url": _PRETRAINED_DETECTOR_URL,
                            "code_license": "Apache-2.0", "checkpoint_license": "UNVERIFIED_UPSTREAM_ASSET",
                            "dataset": "COCO (release asset lineage; confirm separately)",
                            "commercial_permission_status": "requires_upstream_confirmation",
                            "redistribution_approved": False, "technical_evaluation_only": True,
                            "size_bytes": destination.stat().st_size,
                            "sha256": digest, "validation": validation, "validated_at": time.time()}
                temp_sidecar = sidecar.with_suffix(".tmp")
                temp_sidecar.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                os.replace(temp_sidecar, sidecar)
                _PRETRAINED_DETECTOR_ERROR = None
                return destination, None
            except Exception as exc:
                _quarantine_yolox(destination, str(exc))
        if not force and _PRETRAINED_DETECTOR_ERROR and time.time() - _PRETRAINED_DETECTOR_LAST_ATTEMPT < 300:
            return None, _PRETRAINED_DETECTOR_ERROR
        _PRETRAINED_DETECTOR_LAST_ATTEMPT = time.time()
        temp = destination.with_name(destination.name + ".download.part")
        try:
            request = urllib.request.Request(
                _PRETRAINED_DETECTOR_URL,
                headers={"User-Agent": "DroneVideoPlatform/Rev57 local-model-bootstrap", "Accept": "application/octet-stream"},
            )
            total = 0
            digest = hashlib.sha256()
            with urllib.request.urlopen(request, timeout=90) as response, temp.open("wb") as output:
                try:
                    content_length = int(response.headers.get("Content-Length") or 0) or None
                except (TypeError, ValueError):
                    content_length = None
                with _DETECTOR_BOOTSTRAP_LOCK:
                    _DETECTOR_BOOTSTRAP_STATE.update({"state": "downloading", "total_bytes": content_length,
                                                      "downloaded_bytes": 0, "progress_percent": 0})
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 24 * 1024 * 1024:
                        raise ValueError("Berkas model melebihi batas 24 MB.")
                    digest.update(chunk)
                    output.write(chunk)
                    with _DETECTOR_BOOTSTRAP_LOCK:
                        _DETECTOR_BOOTSTRAP_STATE["downloaded_bytes"] = total
                        _DETECTOR_BOOTSTRAP_STATE["progress_percent"] = min(98, int(total * 100 / content_length)) if content_length else 0
            if total < 500_000:
                raise ValueError("Unduhan YOLOX terlalu kecil / kemungkinan respons HTML, bukan model ONNX.")
            validation = _validate_yolox_onnx(temp)
            os.replace(temp, destination)
            manifest = {"model_name": _PRETRAINED_DETECTOR_NAME, "source_url": _PRETRAINED_DETECTOR_URL,
                        "code_license": "Apache-2.0", "checkpoint_license": "UNVERIFIED_UPSTREAM_ASSET",
                        "dataset": "COCO (release asset lineage; confirm separately)",
                        "commercial_permission_status": "requires_upstream_confirmation",
                        "redistribution_approved": False, "technical_evaluation_only": True,
                        "size_bytes": total, "sha256": digest.hexdigest(),
                        "validation": validation, "validated_at": time.time()}
            temp_sidecar = sidecar.with_suffix(".tmp")
            temp_sidecar.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            os.replace(temp_sidecar, sidecar)
            _PRETRAINED_DETECTOR_ERROR = None
            log.info("YOLOX-Nano candidate lulus ONNX forward test: %s (%.2f MB, SHA-256 %s)",
                     destination.name, total / 1048576, digest.hexdigest())
            return destination, None
        except Exception as exc:
            _PRETRAINED_DETECTOR_ERROR = f"YOLOX-Nano bootstrap belum tuntas: {type(exc).__name__}: {str(exc)[:220]}"
            log.warning(_PRETRAINED_DETECTOR_ERROR)
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            return None, _PRETRAINED_DETECTOR_ERROR


def adaptive_candidate_capacity(zone_seconds: float, min_segment_seconds: float,
                                scene_changes: int, valid_window_count: int,
                                window_samples: int, gap_samples: int,
                                total_windows: int, safety_ceiling: int = 96) -> int:
    """Estimate safe non-overlapping candidates from duration and valid scene windows.

    The value is content-adaptive; safety_ceiling only protects against pathological
    inputs and is not a target or fixed candidate count.
    """
    zlen = max(0.0, float(zone_seconds))
    min_len = max(1.0, float(min_segment_seconds))
    scenes = max(0, int(scene_changes))
    valid = max(0, int(valid_window_count))
    win = max(1, int(window_samples))
    gap = max(0, int(gap_samples))
    windows = max(0, int(total_windows))
    ceiling = max(1, int(safety_ceiling))
    temporal_capacity = max(0, int(math.floor(zlen / min_len)) + scenes)
    non_overlap_capacity = max(0, int(math.ceil(valid / max(1, win + gap))))
    return min(ceiling, temporal_capacity, non_overlap_capacity, windows)


COCO_RELEVANT = {0: "person", 1: "bicycle", 2: "car", 3: "motorcycle", 4: "airplane", 5: "bus", 6: "train", 7: "truck", 8: "boat", 9: "traffic_light", 11: "stop_sign", 12: "parking_meter", 13: "bench", 14: "bird"}
# Road IDs remain the only IDs counted as road traffic. Non-road COCO transport
# IDs remain available to the visual overlay, context tracks and scene evidence.
VEHICLE_IDS = {1, 2, 3, 5, 7}
NON_ROAD_TRANSPORT_IDS = {4, 6, 8}
TRANSPORT_IDS = VEHICLE_IDS | NON_ROAD_TRANSPORT_IDS
ROAD_OVERLAY_LABELS = {
    "person": "person", "pedestrian": "person", "people": "person", "human": "person",
    "bicycle": "bike", "bike": "bike", "cycle": "bike",
    "car": "car", "motorcycle": "motorcycle", "motorbike": "motorcycle", "motor": "motorcycle",
    "bus": "bus", "truck": "truck", "lorry": "truck", "van": "van", "pickup": "pickup",
    "tricycle": "tricycle", "awning-tricycle": "tricycle",
    "airplane": "airplane", "aeroplane": "airplane", "plane": "airplane",
    "train": "train", "boat": "boat", "ship": "ship",
}
ROAD_OVERLAY_CONFIDENCE = {
    "person": 0.44, "bike": 0.35, "car": 0.40, "motorcycle": 0.35,
    "bus": 0.43, "truck": 0.43, "van": 0.46, "pickup": 0.46, "tricycle": 0.50,
    "airplane": 0.20, "train": 0.20, "boat": 0.20, "ship": 0.20,
}

def _road_overlay_detections(rows, *, limit: int = 24, include_candidates: bool = False) -> list[dict]:
    """Return overlay-ready road users AND non-road transport context objects.

    The legacy function name is retained for compatibility. Non-road labels are
    styled as context and must not flow into road-only traffic metrics.
    """
    clean = []
    for row in rows if isinstance(rows, (list, tuple)) else []:
        if not isinstance(row, dict):
            continue
        raw_label = str(row.get("label") or "").strip().casefold().replace("_", "-").replace(" ", "-")
        if not raw_label:
            try:
                raw_label = {0: "person", 1: "bicycle", 2: "car", 3: "motorcycle", 4: "airplane",
                             5: "bus", 6: "train", 7: "truck", 8: "boat"}.get(int(row.get("class_id", -1)), "")
            except (TypeError, ValueError):
                raw_label = ""
        label = ROAD_OVERLAY_LABELS.get(raw_label)
        if not label:
            continue
        try:
            confidence = float(row.get("confidence") or 0.0)
            box = [float(value) for value in (row.get("box") or [])[:4]]
        except (TypeError, ValueError):
            continue
        if len(box) != 4 or not all(math.isfinite(value) for value in box):
            continue
        threshold = ROAD_OVERLAY_CONFIDENCE.get(label, 0.45)
        if (row.get("classification_candidate") and not include_candidates) or not math.isfinite(confidence) or confidence < (min(threshold, 0.28) if include_candidates else threshold):
            continue
        # Detector boxes are normalized xyxy. Reject malformed / degenerate boxes
        # without imposing a minimum object size (small aerial motorcycles matter).
        if max(abs(value) for value in box) > 1.5:
            continue
        x1, y1, x2, y2 = [max(0.0, min(1.0, value)) for value in box]
        if x2 <= x1 or y2 <= y1:
            continue
        from .shared_ai.canonical_vehicle_taxonomy import class_group, is_road_user_vehicle
        is_context = class_group(label) == "non_road_transport"
        item = dict(row)
        item.update({"label": label, "class_group": class_group(label),
                     "traffic_countable": bool(is_road_user_vehicle(label) and not row.get("classification_candidate") and confidence >= threshold),
                     "context_transport": is_context, "confidence": round(confidence, 4),
                     "classification_candidate": bool(row.get("classification_candidate") or confidence < threshold),
                     "box": [round(x1, 6), round(y1, 6), round(x2, 6), round(y2, 6)]})
        clean.append(item)
    clean.sort(key=lambda item: float(item.get("confidence") or 0.0), reverse=True)
    return clean[:max(1, int(limit))]


# ====================================================================== detektor
class Detector:
    name = "none"
    available = False
    validated = False
    fallback_mode = "unavailable"
    class_names = {}
    vehicle_class_ids = set()
    transport_class_ids = set()

    def detect(self, frame_bgr) -> list[tuple[int, float]]:
        return []

    def detect_regions(self, frame_bgr) -> list[dict]:
        return []

    def detect_regions_coarse(self, frame_bgr) -> list[dict]:
        return self.detect_regions(frame_bgr)


class RegisteredClassMappedDetector(Detector):
    """Map custom training class IDs into a stable, collision-safe global namespace."""
    def __init__(self, inner: Detector, class_names: list[str], model_source: str):
        import hashlib
        self.inner = inner
        self.available = bool(getattr(inner, "available", False))
        self.validated = bool(getattr(inner, "validated", False))
        self.runtime_self_tested = bool(getattr(inner, "runtime_self_tested", False))
        self.name = str(model_source)
        self.runtime = getattr(inner, "runtime", "opencv-dnn")
        self.model_license = "Custom local checkpoint; inspect model and dataset licenses"
        self.dataset_name = "Custom dataset; verify provenance"
        self.model_source = model_source
        canonical = {name.casefold(): index for index, name in enumerate(COCO_CLASS_NAMES)}
        self.id_map = {}
        self.class_names = {}
        self.vehicle_class_ids = set()
        self.transport_class_ids = set()
        self.person_class_ids = set()
        from .shared_ai.canonical_vehicle_taxonomy import is_road_user_vehicle, is_transport_object, normalize_class_label
        person_terms = {"person", "people", "human", "pedestrian"}
        for raw_id, raw_name in enumerate(class_names):
            label = str(raw_name).strip().casefold()
            global_id = canonical.get(label)
            if global_id is None:
                global_id = 1000 + int(hashlib.sha256(label.encode("utf-8")).hexdigest()[:8], 16)
            self.id_map[raw_id] = global_id
            self.class_names[global_id] = label
            if is_road_user_vehicle(label): self.vehicle_class_ids.add(global_id)
            if is_transport_object(label): self.transport_class_ids.add(global_id)
            if normalize_class_label(label) == "person" or label in person_terms: self.person_class_ids.add(global_id)

    def _map_regions(self, rows):
        out = []
        for row in rows if isinstance(rows, list) else []:
            item = dict(row)
            raw_id = int(item.get("class_id", -1))
            if raw_id not in self.id_map: continue
            item["class_id"] = self.id_map[raw_id]
            item["label"] = self.class_names[item["class_id"]]
            item["model_source"] = self.model_source
            out.append(item)
        return out

    def detect_regions(self, frame_bgr):
        return self._map_regions(self.inner.detect_regions(frame_bgr))

    def detect_regions_coarse(self, frame_bgr):
        method = getattr(self.inner, "detect_regions_coarse", None)
        rows = method(frame_bgr) if callable(method) else self.inner.detect_regions(frame_bgr)
        return self._map_regions(rows)

    def detect(self, frame_bgr):
        return [(int(row["class_id"]), float(row["confidence"])) for row in self.detect_regions(frame_bgr)]


class EnsembleDetector(Detector):
    """Merge independent COCO detectors while retaining model provenance."""
    def __init__(self, detectors: list[Detector]):
        self.detectors = [d for d in detectors if getattr(d, "available", False)]
        self.available = bool(self.detectors)
        self.validated = bool(self.detectors) and all(getattr(d, "validated", False) for d in self.detectors)
        self.runtime_self_tested = bool(self.detectors) and all(getattr(d, "runtime_self_tested", False) for d in self.detectors)
        self.name = " + ".join(str(getattr(d, "name", "detector")) for d in self.detectors) or "No detector"
        self.runtime = "opencv-dnn-cpu-ensemble"
        self.model_license = "Apache-2.0 (each model bundle; verify downstream notices)"
        self.dataset_name = "COCO 2017"
        self.class_names = {i: name for i, name in enumerate(COCO_CLASS_NAMES)}
        self.class_names_by_id = self.class_names
        self.vehicle_class_ids = set(VEHICLE_IDS)
        self.transport_class_ids = set(TRANSPORT_IDS)
        self.person_class_ids = {0}
        for detector in self.detectors:
            self.vehicle_class_ids.update(getattr(detector, "vehicle_class_ids", set()) or set())
            self.transport_class_ids.update(getattr(detector, "transport_class_ids", getattr(detector, "vehicle_class_ids", set())) or set())
            self.person_class_ids.update(getattr(detector, "person_class_ids", set()) or set())
            child_names = getattr(detector, "class_names", {}) or {}
            for class_id, label in (child_names.items() if isinstance(child_names, dict) else enumerate(child_names)):
                try: self.class_names_by_id[int(class_id)] = str(label)
                except (TypeError, ValueError): pass
        self.fallback_mode = "none" if self.available else "motion_quality_only"
        self.model_note = "Independent detector union with class-wise overlap fusion; neither checkpoint is drone-specific."

    @staticmethod
    def _iou(a: list[float], b: list[float]) -> float:
        x1, y1 = max(a[0], b[0]), max(a[1], b[1])
        x2, y2 = min(a[2], b[2]), min(a[3], b[3])
        inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
        area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
        area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
        return inter / max(1e-9, area_a + area_b - inter)

    def detect_regions(self, frame_bgr):
        rows = []
        succeeded = 0
        for detector in self.detectors:
            try:
                found = detector.detect_regions(frame_bgr)
                succeeded += 1
                for item in found if isinstance(found, list) else []:
                    if isinstance(item, dict) and isinstance(item.get("box"), (list, tuple)) and len(item["box"]) == 4:
                        rows.append(dict(item))
            except Exception as exc:
                log.warning("Detector ensemble %s gagal pada frame: %s", getattr(detector, "name", "model"), str(exc)[:180])
        if self.detectors and not succeeded:
            raise RuntimeError("Seluruh anggota ensemble gagal inferensi pada sampel ini")
        from .shared_ai.box_fusion import reconcile
        return reconcile(rows)[:500]

    def detect_regions_coarse(self, frame_bgr):
        rows = []
        succeeded = 0
        for detector in self.detectors:
            try:
                method = getattr(detector, "detect_regions_coarse", None)
                found = method(frame_bgr) if callable(method) else detector.detect_regions(frame_bgr)
                succeeded += 1
                for item in found if isinstance(found, list) else []:
                    if isinstance(item, dict) and isinstance(item.get("box"), (list, tuple)) and len(item["box"]) == 4:
                        rows.append(dict(item))
            except Exception as exc:
                log.warning("Detector ensemble coarse %s gagal pada frame: %s", getattr(detector, "name", "model"), str(exc)[:180])
        if self.detectors and not succeeded:
            raise RuntimeError("Seluruh anggota ensemble gagal inferensi coarse pada sampel ini")
        from .shared_ai.box_fusion import reconcile
        return reconcile(rows)[:500]

    def detect(self, frame_bgr):
        return [(int(row["class_id"]), float(row["confidence"])) for row in self.detect_regions(frame_bgr)]


class OpenCVVisualFallbackDetector(Detector):
    """Explicit no-neural-model fallback; never invents semantic object detections.

    Transport analysis can still inspect decodable frames, camera motion, temporal
    continuity and image-space quality. Vehicle counts, tracks, flow and queue
    measurements remain unavailable until a validated object detector is active.
    """
    name = "OpenCV visual fallback (motion/quality only)"
    available = False
    validated = True  # the fallback code path is available, not a trained model
    fallback_mode = "motion_quality_only"
    model_note = (
        "Neural object detector unavailable. OpenCV still analyzes frame decoding, "
        "camera motion and temporal/image quality; no vehicle/object detections are inferred."
    )
    runtime = "opencv-cpu"
    model_license = "OpenCV (Apache-2.0)"
    dataset_name = None
    runtime_self_tested = True
    class_names = {}
    vehicle_class_ids = set()

    def detect_regions(self, frame_bgr) -> list[dict]:
        return []


COCO_CLASS_NAMES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat",
    "traffic light", "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog",
    "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella",
    "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball", "kite",
    "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket", "bottle",
    "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich",
    "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote",
    "keyboard", "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator", "book",
    "clock", "vase", "scissors", "teddy bear", "hair drier", "toothbrush",
)


def _nanodet_active_strides(output_count: int) -> tuple[int, ...]:
    """Legacy export-count helper retained for diagnostics and older tests."""
    if output_count == 6:
        return (8, 16, 32)
    if output_count == 8:
        return (8, 16, 32, 64)
    raise RuntimeError(
        f"Kontrak NanoDet tidak didukung: {output_count} output; "
        "diharapkan 6 atau 8 output (3 atau 4 pasangan cls/bbox)."
    )


def _nanodet_normalize_head(raw, kind: str, class_count: int = 80, reg_max: int = 7):
    """Normalize common ONNX NCHW/NHWC/flattened NanoDet head layouts.

    Return (anchor_count, normalized_array), or None for an auxiliary output.
    Classification becomes (N,80), regression becomes (N,4,8).
    """
    arr = np.asarray(raw, dtype=np.float32)
    # Remove only batch dimensions. Do not squeeze spatial or anchor dimensions.
    while arr.ndim > 2 and arr.shape[0] == 1:
        arr = arr[0]
    if kind == "cls":
        if arr.ndim == 2 and arr.shape[-1] == class_count:
            return int(arr.shape[0]), arr.reshape(-1, class_count)
        if arr.ndim == 2 and arr.shape[0] == class_count:
            out = arr.T
            return int(out.shape[0]), out.reshape(-1, class_count)
        if arr.ndim == 3 and arr.shape[0] == class_count:
            out = arr.transpose(1, 2, 0).reshape(-1, class_count)
            return int(out.shape[0]), out
        if arr.ndim == 3 and arr.shape[-1] == class_count:
            out = arr.reshape(-1, class_count)
            return int(out.shape[0]), out
        return None

    bins = reg_max + 1
    channels = 4 * bins
    if arr.ndim == 3 and arr.shape[-2:] == (4, bins):
        out = arr.reshape(-1, 4, bins)
        return int(out.shape[0]), out
    if arr.ndim == 2 and arr.shape[-2:] == (4, bins):
        out = arr.reshape(-1, 4, bins)
        return int(out.shape[0]), out
    if arr.ndim == 2 and arr.shape[-1] == channels:
        out = arr.reshape(-1, 4, bins)
        return int(out.shape[0]), out
    if arr.ndim == 2 and arr.shape[0] == channels:
        out = arr.T.reshape(-1, 4, bins)
        return int(out.shape[0]), out
    if arr.ndim == 3 and arr.shape[0] == channels:
        out = arr.transpose(1, 2, 0).reshape(-1, 4, bins)
        return int(out.shape[0]), out
    if arr.ndim == 3 and arr.shape[-1] == channels:
        out = arr.reshape(-1, 4, bins)
        return int(out.shape[0]), out
    return None


def _nanodet_pair_outputs(outputs, output_names=(), *, input_size: int = 416,
                           class_count: int = 80, reg_max: int = 7):
    """Pair classification/regression tensors by anchor count, never output index.

    OpenCV may expose auxiliary or reordered ONNX outputs. Pairing by positional
    indexes silently paired unrelated heads and caused the Rev67 (2704 vs 1690)
    stride-8 failure. The number of anchors is part of the NanoDet grid contract.
    """
    if not isinstance(outputs, (list, tuple)):
        outputs = [outputs]
    classes: dict[int, list[np.ndarray]] = {}
    boxes: dict[int, list[np.ndarray]] = {}
    for index, raw in enumerate(outputs):
        name = str(output_names[index]).casefold() if index < len(output_names) else ""
        cls = _nanodet_normalize_head(raw, "cls", class_count, reg_max)
        reg = _nanodet_normalize_head(raw, "bbox", class_count, reg_max)
        # Names can clarify ambiguous export labels, but tensor shape is the
        # source of truth. An output cannot be both a valid 80-class and 32-bin head.
        if cls is not None and ("cls" in name or "score" in name or reg is None):
            classes.setdefault(cls[0], []).append(cls[1])
        elif reg is not None and ("bbox" in name or "box" in name or "dis" in name or cls is None):
            boxes.setdefault(reg[0], []).append(reg[1])
        elif cls is not None:
            classes.setdefault(cls[0], []).append(cls[1])
        elif reg is not None:
            boxes.setdefault(reg[0], []).append(reg[1])

    stride_by_anchors = {int((input_size // stride) ** 2): stride for stride in (8, 16, 32, 64)}
    paired = []
    for anchor_count in sorted(set(classes) & set(boxes), reverse=True):
        stride = stride_by_anchors.get(anchor_count)
        if stride is None:
            continue
        # Duplicate heads with the same anchor count are ambiguous; prefer the
        # first graph output order but record only one pair.
        cls_score = classes[anchor_count][0]
        bbox_pred = boxes[anchor_count][0]
        if cls_score.shape[0] != bbox_pred.shape[0]:
            continue
        paired.append((stride, cls_score, bbox_pred))
    if not paired:
        cls_shapes = sorted(classes.keys(), reverse=True)
        box_shapes = sorted(boxes.keys(), reverse=True)
        raise RuntimeError(
            "Output NanoDet tidak memiliki pasangan cls/bbox dengan grid stride 8/16/32/64. "
            f"Anchor cls={cls_shapes}; bbox={box_shapes}; output={len(outputs)}. "
            "File model mungkin berasal dari ekspor ONNX yang tidak kompatibel."
        )
    paired.sort(key=lambda item: item[0])
    return paired


def _nanodet_output_warnings(outputs, output_names=(), *, input_size: int = 416,
                             class_count: int = 80, reg_max: int = 7) -> list[str]:
    """Describe unpaired/auxiliary heads without making a valid partial export fatal."""
    if not isinstance(outputs, (list, tuple)):
        outputs = [outputs]
    class_counts: list[int] = []
    box_counts: list[int] = []
    ignored: list[str] = []
    for index, raw in enumerate(outputs):
        cls = _nanodet_normalize_head(raw, "cls", class_count, reg_max)
        reg = _nanodet_normalize_head(raw, "bbox", class_count, reg_max)
        name = str(output_names[index]) if index < len(output_names) else f"output_{index}"
        if cls is not None:
            class_counts.append(cls[0])
        elif reg is not None:
            box_counts.append(reg[0])
        else:
            ignored.append(name)
    stride_by_anchors = {int((input_size // stride) ** 2): stride for stride in (8, 16, 32, 64)}
    class_set, box_set = set(class_counts), set(box_counts)
    unpaired_cls = sorted(class_set - box_set, reverse=True)
    unpaired_box = sorted(box_set - class_set, reverse=True)
    warnings = []
    if unpaired_cls or unpaired_box:
        def describe(values):
            return [f"{count} (stride {stride_by_anchors[count]})" if count in stride_by_anchors
                    else str(count) for count in values]
        warnings.append("Head NanoDet dilewati karena jumlah anchor cls/bbox tidak berpasangan; "
                        f"cls={describe(unpaired_cls)}, bbox={describe(unpaired_box)}.")
    if ignored:
        warnings.append("Output tambahan/format tidak dikenal diabaikan: " + ", ".join(ignored[:8]) + ".")
    return warnings


class NanoDetOnnxDetector(Detector):
    """OpenCV Zoo NanoDet-Plus COCO model; CPU-only baseline, no PyTorch/ORT required."""

    def __init__(self, model_path: str, conf: float = 0.28, nms: float = 0.50,
                 tile_size: int = 768, max_tiles: int = 8):
        import cv2
        self.cv2 = cv2
        self.model_path = str(model_path)
        self.net = cv2.dnn.readNetFromONNX(self.model_path)
        self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
        self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
        self._inference_lock = threading.RLock()
        self.name = "NanoDet-Plus COCO · OpenCV DNN CPU"
        self.runtime = "opencv-dnn-cpu"
        self.available = True
        self.validated = True
        self.runtime_self_tested = False
        self.model_license = "Apache-2.0"
        self.redistribution_approved = True
        self.dataset_name = "COCO"
        self.model_note = "Detektor umum COCO; bukan classifier khusus drone/lokasi. Gunakan visual evidence dan verifikasi operator."
        self.conf = float(max(0.05, min(0.90, conf)))
        self.nms = float(max(0.10, min(0.90, nms)))
        self.size = 416
        self.strides = (8, 16, 32, 64)
        self.reg_max = 7
        self.project = np.arange(self.reg_max + 1, dtype=np.float32)
        self.mean = np.array([103.53, 116.28, 123.675], dtype=np.float32).reshape(1, 1, 3)
        self.std = np.array([57.375, 57.12, 58.395], dtype=np.float32).reshape(1, 1, 3)
        self.class_names = {i: name for i, name in enumerate(COCO_CLASS_NAMES)}
        self.vehicle_class_ids = set(VEHICLE_IDS)
        self.transport_class_ids = set(TRANSPORT_IDS)
        self.person_class_ids = {0}
        self.slice_size = max(416, min(1280, int(tile_size)))
        self.max_tiles = max(1, min(16, int(max_tiles)))
        self.output_names = self.net.getUnconnectedOutLayersNames()
        # OpenCV Zoo NanoDet exports three or four (classification, bbox) pairs
        # depending on the ONNX conversion. Both are valid; the optional stride-64
        # pair is absent in the 6-output model currently served by Hugging Face.
        output_count = len(self.output_names)
        # Output order/names are exporter-dependent; validate the graph with a
        # zero-input forward pass and infer supported strides from paired shapes.
        self.active_strides = ()
        self.head_warnings: list[str] = []
        try:
            dummy = self.cv2.dnn.blobFromImage(np.zeros((self.size, self.size, 3), dtype=np.float32))
            self.net.setInput(dummy)
            probe_outputs = self.net.forward(self.output_names)
            pairs = _nanodet_pair_outputs(probe_outputs, self.output_names, input_size=self.size,
                                          class_count=len(COCO_CLASS_NAMES), reg_max=self.reg_max)
            self.active_strides = tuple(row[0] for row in pairs)
            self.head_warnings = _nanodet_output_warnings(
                probe_outputs, self.output_names, input_size=self.size,
                class_count=len(COCO_CLASS_NAMES), reg_max=self.reg_max)
            for warning in self.head_warnings:
                log.warning("NanoDet kompatibilitas parsial: %s", warning)
        except Exception as exc:
            raise RuntimeError(f"Kontrak keluaran NanoDet tidak valid ({output_count} output): {str(exc)[:260]}") from exc

    def _letterbox(self, frame_bgr):
        cv2 = self.cv2
        h, w = frame_bgr.shape[:2]
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        top = left = 0
        new_h = new_w = self.size
        if h != w:
            ratio = h / float(w)
            if ratio > 1:
                new_w = max(1, int(self.size / ratio))
                resized = cv2.resize(rgb, (new_w, new_h), interpolation=cv2.INTER_AREA)
                left = int((self.size - new_w) * 0.5)
                rgb = cv2.copyMakeBorder(resized, 0, 0, left, self.size - new_w - left,
                                         cv2.BORDER_CONSTANT, value=(0, 0, 0))
            else:
                new_h = max(1, int(self.size * ratio))
                resized = cv2.resize(rgb, (new_w, new_h), interpolation=cv2.INTER_AREA)
                top = int((self.size - new_h) * 0.5)
                rgb = cv2.copyMakeBorder(resized, top, self.size - new_h - top, 0, 0,
                                         cv2.BORDER_CONSTANT, value=(0, 0, 0))
        else:
            rgb = cv2.resize(rgb, (self.size, self.size), interpolation=cv2.INTER_AREA)
        return rgb, (top, left, new_h, new_w)

    def _predict_patch(self, patch):
        cv2 = self.cv2
        h, w = patch.shape[:2]
        input_img, letterbox = self._letterbox(patch)
        normalized = (input_img.astype(np.float32) - self.mean) / self.std
        blob = cv2.dnn.blobFromImage(normalized)
        self.net.setInput(blob)
        outputs = self.net.forward(self.output_names)
        if not isinstance(outputs, (list, tuple)) or len(outputs) != len(self.output_names):
            actual = len(outputs) if isinstance(outputs, (list, tuple)) else type(outputs).__name__
            raise RuntimeError(f"Output NanoDet berubah saat inferensi: {actual}; layer names={len(self.output_names)}.")
        pairs = _nanodet_pair_outputs(outputs, self.output_names, input_size=self.size,
                                      class_count=len(COCO_CLASS_NAMES), reg_max=self.reg_max)
        active_strides = tuple(row[0] for row in pairs)
        anchors_all, scores_all = [], []
        for stride, cls_score, bbox_pred in pairs:
            # Distribution focal loss: stable softmax then expectation over bins 0..7.
            logits = bbox_pred - np.max(bbox_pred, axis=2, keepdims=True)
            prob = np.exp(logits)
            prob /= np.maximum(np.sum(prob, axis=2, keepdims=True), 1e-9)
            distances = np.sum(prob * self.project.reshape(1, 1, -1), axis=2) * float(stride)
            feat_h = feat_w = self.size // stride
            yy, xx = np.mgrid[0:feat_h, 0:feat_w]
            centers = np.column_stack(((xx.reshape(-1) * stride) + 0.5 * (stride - 1),
                                       (yy.reshape(-1) * stride) + 0.5 * (stride - 1))).astype(np.float32)
            if centers.shape[0] != cls_score.shape[0]:
                raise RuntimeError(f"Jumlah anchor NanoDet tidak sesuai stride {stride}.")
            if cls_score.shape[0] > 1000:
                top = np.argsort(np.max(cls_score, axis=1))[::-1][:1000]
                centers, distances, cls_score = centers[top], distances[top], cls_score[top]
            boxes = np.column_stack((centers[:, 0] - distances[:, 0],
                                     centers[:, 1] - distances[:, 1],
                                     centers[:, 0] + distances[:, 2],
                                     centers[:, 1] + distances[:, 3])).astype(np.float32)
            boxes[:, [0, 2]] = np.clip(boxes[:, [0, 2]], 0, self.size)
            boxes[:, [1, 3]] = np.clip(boxes[:, [1, 3]], 0, self.size)
            anchors_all.append(boxes)
            scores_all.append(cls_score)
        boxes = np.concatenate(anchors_all, axis=0)
        scores = np.concatenate(scores_all, axis=0)
        class_ids = np.argmax(scores, axis=1).astype(np.int32)
        confidences = np.max(scores, axis=1).astype(np.float32)
        top, left, new_h, new_w = letterbox
        scale_x = w / float(max(1, new_w))
        scale_y = h / float(max(1, new_h))
        boxes[:, [0, 2]] = (boxes[:, [0, 2]] - left) * scale_x
        boxes[:, [1, 3]] = (boxes[:, [1, 3]] - top) * scale_y
        boxes[:, [0, 2]] = np.clip(boxes[:, [0, 2]], 0, w)
        boxes[:, [1, 3]] = np.clip(boxes[:, [1, 3]], 0, h)
        valid = (confidences >= self.conf) & (boxes[:, 2] > boxes[:, 0]) & (boxes[:, 3] > boxes[:, 1])
        return boxes[valid], confidences[valid], class_ids[valid]

    def detect_regions(self, frame_bgr):
        if frame_bgr is None or not getattr(frame_bgr, "size", 0):
            return []
        from .visual_condition import enhance_for_detection
        frame_bgr, lighting = enhance_for_detection(frame_bgr)
        self._last_lighting_assessment = lighting
        if not lighting.get("usable_for_detection", True):
            return []
        h, w = frame_bgr.shape[:2]
        tile = self.slice_size
        overlap = max(64, int(tile * 0.18))
        if max(h, w) <= tile:
            xs, ys = [0], [0]
        else:
            def starts(length):
                if length <= tile:
                    return [0]
                step = max(1, tile - overlap)
                vals = list(range(0, max(1, length - tile + 1), step))
                last = max(0, length - tile)
                if not vals or vals[-1] != last:
                    vals.append(last)
                return vals
            xs, ys = starts(w), starts(h)
            if len(xs) * len(ys) > self.max_tiles:
                # Retain a regular, spatially distributed subset within safety cap.
                xs = xs[:max(1, min(len(xs), self.max_tiles))]
                allowed_y = max(1, self.max_tiles // max(1, len(xs)))
                if len(ys) > allowed_y:
                    pick = np.linspace(0, len(ys) - 1, allowed_y).round().astype(int)
                    ys = [ys[int(i)] for i in sorted(set(pick.tolist()))]
        all_boxes, all_scores, all_ids = [], [], []
        with self._inference_lock:
            for y in ys:
                for x in xs:
                    patch = frame_bgr[y:min(h, y + tile), x:min(w, x + tile)]
                    boxes, scores, ids = self._predict_patch(patch)
                    if len(boxes):
                        boxes[:, [0, 2]] += x
                        boxes[:, [1, 3]] += y
                        all_boxes.append(boxes); all_scores.append(scores); all_ids.append(ids)
        if not all_boxes:
            return []
        boxes = np.concatenate(all_boxes); scores = np.concatenate(all_scores); ids = np.concatenate(all_ids)
        result = []
        for cid in np.unique(ids):
            ix = np.flatnonzero(ids == cid)
            xywh = [[float(b[0]), float(b[1]), max(1.0, float(b[2] - b[0])), max(1.0, float(b[3] - b[1]))]
                    for b in boxes[ix]]
            kept = self.cv2.dnn.NMSBoxes(xywh, scores[ix].astype(float).tolist(), self.conf, self.nms)
            kept = np.asarray(kept).reshape(-1).tolist() if len(kept) else []
            for k in kept:
                i = int(ix[k]); x1, y1, x2, y2 = boxes[i].tolist()
                result.append({"class_id": int(ids[i]), "label": self.class_names.get(int(ids[i]), str(int(ids[i]))),
                               "confidence": float(scores[i]), "model_source": "nanodet_plus_opencv_zoo",
                               "lighting_condition": lighting.get("condition"),
                               "detection_preprocess": lighting.get("preprocess"),
                               "box": [max(0.0, x1) / w, max(0.0, y1) / h,
                                       min(float(w), x2) / w, min(float(h), y2) / h]})
        result.sort(key=lambda row: row["confidence"], reverse=True)
        return result[:200]

    def detect(self, frame_bgr):
        return [(int(row["class_id"]), float(row["confidence"])) for row in self.detect_regions(frame_bgr)]


def ensure_pretrained_nanodet(*, force: bool = False) -> tuple[Path | None, str | None]:
    """Fetch the small public Apache-2.0 ONNX model; verify size, SHA-256 and real forward pass."""
    global _PRETRAINED_DETECTOR_ERROR, _PRETRAINED_DETECTOR_LAST_ATTEMPT
    destination = paths.models / _PRETRAINED_DETECTOR_NAME
    sidecar = destination.with_suffix(destination.suffix + ".manifest.json")
    with _PRETRAINED_DETECTOR_LOCK:
        paths.models.mkdir(parents=True, exist_ok=True)
        if destination.is_file() and not force:
            try:
                size = destination.stat().st_size
                if size != _PRETRAINED_DETECTOR_SIZE:
                    raise ValueError(f"Ukuran NanoDet tidak cocok: {size} byte.")
                digest = hashlib.sha256(destination.read_bytes()).hexdigest()
                if digest != _PRETRAINED_DETECTOR_SHA256:
                    raise ValueError("SHA-256 NanoDet tidak cocok dengan artefak publik resmi.")
                test = NanoDetOnnxDetector(str(destination))
                test.detect_regions(np.zeros((320, 320, 3), dtype=np.uint8))
                test.runtime_self_tested = True
                manifest = {"model_name": _PRETRAINED_DETECTOR_NAME, "source_url": _PRETRAINED_DETECTOR_URL,
                            "code_license": "Apache-2.0", "weights_license": "Apache-2.0",
                            "dataset": "COCO", "gated": False, "login_required": False,
                            "size_bytes": size, "sha256": digest,
                            "runtime": "opencv-dnn-cpu", "forward_test": True, "validated_at": time.time()}
                tmp_side = sidecar.with_suffix(".tmp")
                tmp_side.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                os.replace(tmp_side, sidecar)
                _PRETRAINED_DETECTOR_ERROR = None
                return destination, None
            except Exception as exc:
                try:
                    quarantine = paths.models / "quarantine"
                    quarantine.mkdir(parents=True, exist_ok=True)
                    os.replace(destination, quarantine / f"{destination.name}.{int(time.time())}.invalid")
                except OSError:
                    destination.unlink(missing_ok=True)
                _PRETRAINED_DETECTOR_ERROR = f"Cache NanoDet tidak valid: {type(exc).__name__}: {str(exc)[:180]}"
        if not force and _PRETRAINED_DETECTOR_ERROR and time.time() - _PRETRAINED_DETECTOR_LAST_ATTEMPT < 60:
            return None, _PRETRAINED_DETECTOR_ERROR
        _PRETRAINED_DETECTOR_LAST_ATTEMPT = time.time()
        errors = []
        for attempt in range(1, 5):
            url = _PRETRAINED_DETECTOR_MIRRORS[(attempt - 1) % len(_PRETRAINED_DETECTOR_MIRRORS)]
            temp = destination.with_suffix(destination.suffix + f".{os.getpid()}.part")
            try:
                request = urllib.request.Request(url, headers={"User-Agent": "DroneVideoPlatform/2.0"})
                digest = hashlib.sha256(); total = 0
                with urllib.request.urlopen(request, timeout=45) as response, temp.open("wb") as output:
                    while True:
                        chunk = response.read(64 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > _PRETRAINED_DETECTOR_SIZE + 64 * 1024:
                            raise ValueError("Unduhan NanoDet melebihi ukuran artefak yang diharapkan.")
                        digest.update(chunk); output.write(chunk)
                if total != _PRETRAINED_DETECTOR_SIZE or digest.hexdigest() != _PRETRAINED_DETECTOR_SHA256:
                    raise ValueError(f"Integritas NanoDet gagal: size={total}, sha256={digest.hexdigest()}.")
                test = NanoDetOnnxDetector(str(temp))
                test.detect_regions(np.zeros((320, 320, 3), dtype=np.uint8))
                os.replace(temp, destination)
                manifest = {"model_name": _PRETRAINED_DETECTOR_NAME, "source_url": url,
                            "code_license": "Apache-2.0", "weights_license": "Apache-2.0",
                            "dataset": "COCO", "gated": False, "login_required": False,
                            "size_bytes": total, "sha256": digest.hexdigest(),
                            "runtime": "opencv-dnn-cpu", "forward_test": True, "validated_at": time.time()}
                tmp_side = sidecar.with_suffix(".tmp")
                tmp_side.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                os.replace(tmp_side, sidecar)
                _PRETRAINED_DETECTOR_ERROR = None
                log.info("NanoDet-Plus COCO siap: %.2f MB · Apache-2.0 · OpenCV DNN CPU", total / 1048576)
                return destination, None
            except Exception as exc:
                errors.append(f"{url}: {type(exc).__name__}: {str(exc)[:160]}")
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
                if attempt < 4:
                    time.sleep(min(20, 3 * attempt))
        _PRETRAINED_DETECTOR_ERROR = "NanoDet belum dapat diunduh/divalidasi: " + " | ".join(errors[-2:])
        log.warning(_PRETRAINED_DETECTOR_ERROR)
        return None, _PRETRAINED_DETECTOR_ERROR


class YoloOnnxDetector(Detector):
    """YOLO ONNX via OpenCV DNN, with optional Supervision slicing for aerial tiny objects."""

    def __init__(self, model_path: str, use_cuda: bool, conf: float = 0.3, input_size: int = 640,
                 class_names: list[str] | None = None, slice_small_objects: bool = True,
                 slice_size: int = 960, max_tiles: int = 8, runtime: str = "auto",
                 output_layout: str = "raw_xywh", preprocessing: str = "stretch"):

        import cv2
        self.cv2 = cv2
        self.model_path = model_path
        self.net = None
        self._inference_lock = threading.RLock()
        self.device = "cpu"
        self.conf = float(conf)
        self.output_layout = output_layout
        self.preprocessing = preprocessing
        if output_layout not in {"raw_xywh", "end2end_xyxy"} or preprocessing not in {"stretch", "letterbox"}:
            raise ValueError("Kontrak ONNX tidak didukung")
        self.model_family = "yolox" if "yolox" in Path(model_path).stem.casefold() else "yolo"
        default_size = 416 if self.model_family == "yolox" else 640
        self.size = max(320, min(1280, int(input_size or default_size)))
        self.class_names = {i: str(name).strip().lower() for i, name in enumerate(class_names or [])}
        from .shared_ai.canonical_vehicle_taxonomy import is_road_user_vehicle, normalize_class_label
        if self.class_names:
            from .shared_ai.canonical_vehicle_taxonomy import is_transport_object
            self.vehicle_class_ids = {i for i, name in self.class_names.items() if is_road_user_vehicle(name)}
            self.transport_class_ids = {i for i, name in self.class_names.items() if is_transport_object(name)}
            self.person_class_ids = {i for i, name in self.class_names.items() if normalize_class_label(name) == "person"}
        else:
            self.vehicle_class_ids = set(VEHICLE_IDS)
            self.transport_class_ids = set(TRANSPORT_IDS)
            self.person_class_ids = {0}
        self.obstacle_words = ("tree", "vegetation", "plant", "building", "house", "roof", "bridge",
                               "pole", "wire", "cable", "tower", "wall", "billboard", "crane", "smoke", "fog", "bird")
        self.slice_small_objects = bool(slice_small_objects)
        self.slice_size = max(640, min(1600, int(slice_size)))
        self.max_tiles = max(1, min(16, int(max_tiles)))
        self.runtime = "opencv-dnn"
        self.ort_session = None
        self.ort_input_name = None
        self.ort_provider = None
        requested_runtime = str(runtime or "auto").casefold()
        if requested_runtime in {"auto", "onnxruntime"}:
            try:
                from ..core.uaip.runtime_paths import activate_runtime
                activate_runtime("onnx")
                import onnxruntime as ort  # type: ignore
                available = list(ort.get_available_providers())
                providers = []
                if use_cuda and "CUDAExecutionProvider" in available:
                    providers.append("CUDAExecutionProvider")
                if "CPUExecutionProvider" in available:
                    providers.append("CPUExecutionProvider")
                if not providers:
                    providers = available[:1]
                options = ort.SessionOptions()
                cpu_threads = max(1, min(4, int(os.environ.get("DVP_CPU_INFERENCE_THREADS", "4") or 4)))
                options.intra_op_num_threads = cpu_threads
                options.inter_op_num_threads = 1
                options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                options.enable_cpu_mem_arena = True
                options.add_session_config_entry("session.intra_op.allow_spinning", "0")
                options.add_session_config_entry("session.inter_op.allow_spinning", "0")
                self.ort_session = ort.InferenceSession(model_path, sess_options=options, providers=providers)
                inputs = self.ort_session.get_inputs()
                if len(inputs) != 1 or len(self.ort_session.get_outputs()) != 1:
                    raise ValueError("Model YOLO custom harus memiliki satu input dan satu output")
                inp = inputs[0]
                if len(inp.shape) != 4 or inp.type != "tensor(float)" or any(isinstance(a,int) and a!=b for a,b in zip(inp.shape,[1,3,self.size,self.size])):
                    raise ValueError(f"Input ONNX tidak cocok dengan NCHW float32 1x3x{self.size}x{self.size}")
                self.ort_input_name = inp.name
                active_providers = self.ort_session.get_providers()
                self.ort_provider = active_providers[0] if active_providers else providers[0]
                self.runtime = f"onnxruntime-{self.ort_provider.removesuffix('ExecutionProvider').lower()}"
            except Exception as exc:  # noqa: BLE001
                self.ort_session = None
                if requested_runtime == "onnxruntime": raise
                log.warning("ONNX Runtime tidak tersedia/kompatibel; fallback OpenCV DNN: %s", exc)
        self.class_metadata_verified = False
        if self.ort_session is not None:
            from .onnx_contract import verify_class_metadata
            meta = self.ort_session.get_modelmeta().custom_metadata_map or {}
            self.class_metadata_verified = verify_class_metadata(meta.get("names"),list(self.class_names.values()) or list(COCO_CLASS_NAMES))
        if self.ort_session is None:
            self.net = cv2.dnn.readNetFromONNX(model_path)
            if len(self.net.getUnconnectedOutLayersNames()) != 1: raise ValueError("Model YOLO custom harus memiliki satu output")
            if use_cuda:
                try:
                    self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_CUDA)
                    self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CUDA)
                    self.device = "cuda"
                except Exception:  # noqa: BLE001
                    self.device = "cpu"
        self.name = f"YOLO-ONNX ({Path(model_path).name})"
        self.available = True

    def detect(self, frame_bgr):
        return [(int(x["class_id"]), float(x["confidence"])) for x in self.detect_regions(frame_bgr)
                if int(x["class_id"]) in COCO_RELEVANT]

    def _predict_patch(self, patch):
        """Return local pixel xyxy boxes, confidences and class IDs for one crop."""
        cv2 = self.cv2
        ph, pw = patch.shape[:2]
        letterbox_scale = None
        pad = (0,0)
        if self.model_family == "yolox":
            # Official YOLOX preprocessing preserves aspect ratio and pads top-left
            # with 114; output boxes are decoded in model-input pixel coordinates.
            letterbox_scale = min(self.size / float(pw), self.size / float(ph))
            rw, rh = max(1, int(round(pw * letterbox_scale))), max(1, int(round(ph * letterbox_scale)))
            resized = cv2.resize(patch, (rw, rh), interpolation=cv2.INTER_LINEAR)
            padded = np.full((self.size, self.size, 3), 114, dtype=np.uint8)
            padded[:rh, :rw] = resized
            # Official Megvii YOLOX ONNX preprocessing: BGR uint8 range 0..255,
            # top-left letterbox with 114 padding. Do NOT divide by 255 or swap
            # B/R channels; both changes collapse confidence on this export.
            blob = padded.transpose(2, 0, 1)[None, ...].astype(np.float32, copy=False)
        else:
            if self.preprocessing == "letterbox":
                letterbox_scale = min(self.size / pw, self.size / ph)
                rw,rh=max(1,round(pw*letterbox_scale)),max(1,round(ph*letterbox_scale))
                pad=((self.size-rw)//2,(self.size-rh)//2)
                canvas=np.full((self.size,self.size,3),114,dtype=np.uint8)
                canvas[pad[1]:pad[1]+rh,pad[0]:pad[0]+rw]=cv2.resize(patch,(rw,rh))
                blob=cv2.dnn.blobFromImage(canvas,1/255.0,(self.size,self.size),swapRB=True)
            else:
                blob = cv2.dnn.blobFromImage(patch, 1 / 255.0, (self.size, self.size), swapRB=True)
        if self.ort_session is not None:
            raw = self.ort_session.run(None, {self.ort_input_name: blob.astype(np.float32)})[0]
        else:
            self.net.setInput(blob)
            raw = self.net.forward()
        if self.model_family != "yolox":
            from .onnx_contract import decode
            return decode(raw,len(self.class_names) or 80,self.conf,self.output_layout,self.size,pw,ph,letterbox_scale,pad)
        out = np.squeeze(np.asarray(raw))
        if out.ndim != 2 or not np.isfinite(out).all():
            raise ValueError(f"Unsupported or non-finite detector output: {out.shape}")

        if self.model_family == "yolox":
            # YOLOX ONNX: [anchors, 4 box + objectness + class scores].
            # Public COCO weights use 85 columns; a fine-tuned local detector
            # uses 5 + its registered class count and must not be rejected.
            expected_columns = 5 + (len(getattr(self,"class_names",{})) or 80)
            if out.shape[1] != expected_columns and out.shape[0] == expected_columns:
                out = out.T
            if out.shape[1] != expected_columns:
                raise ValueError(f"Output YOLOX tidak sesuai kontrak [N,{expected_columns}]: {out.shape}")
            # The public Megvii ONNX runtime example calls demo_postprocess
            # after inference; the released Nano graph therefore exposes raw
            # head values. Decode grid/stride exactly once here, matching that
            # official path. (Exports made with --decode_in_inference need a
            # different adapter and are not silently treated as this model.)
            decoded = out.astype(np.float32, copy=True)
            expected_anchors = sum((self.size // stride) ** 2 for stride in (8, 16, 32))
            if decoded.shape[0] == expected_anchors:
                grids, strides = [], []
                for stride in (8, 16, 32):
                    grid_size = self.size // stride
                    yy, xx = np.meshgrid(np.arange(grid_size), np.arange(grid_size), indexing="ij")
                    grids.append(np.stack((xx, yy), axis=-1).reshape(-1, 2))
                    strides.append(np.full((grid_size * grid_size, 1), stride, dtype=np.float32))
                grid = np.concatenate(grids, axis=0).astype(np.float32)
                stride_arr = np.concatenate(strides, axis=0)
                decoded[:, 0:2] = (decoded[:, 0:2] + grid) * stride_arr
                decoded[:, 2:4] = np.exp(np.clip(decoded[:, 2:4], -10, 10)) * stride_arr
            class_scores = decoded[:, 5:]
            cls = class_scores.argmax(axis=1)
            conf = (decoded[:, 4] * class_scores[np.arange(len(cls)), cls]).astype(np.float32)
            keep = conf >= self.conf
            if not np.any(keep):
                return np.empty((0, 4), dtype=np.float32), np.empty(0, dtype=np.float32), np.empty(0, dtype=np.int32)
            vals = decoded[keep, :4].astype(np.float32)
            cls = cls[keep].astype(np.int32)
            conf = conf[keep].astype(np.float32)
            scale = max(1e-9, float(letterbox_scale or 1.0))
            cx, cy, bw, bh = vals[:, 0], vals[:, 1], vals[:, 2], vals[:, 3]
            boxes = np.column_stack(((cx - bw / 2) / scale, (cy - bh / 2) / scale,
                                     (cx + bw / 2) / scale, (cy + bh / 2) / scale)).astype(np.float32)
        boxes[:, [0, 2]] = np.clip(boxes[:, [0, 2]], 0, pw)
        boxes[:, [1, 3]] = np.clip(boxes[:, [1, 3]], 0, ph)
        return boxes, conf, cls

    @staticmethod
    def _positions(length: int, tile: int, overlap: int) -> list[int]:
        if length <= tile:
            return [0]
        step = max(1, tile - overlap)
        positions = list(range(0, max(1, length - tile + 1), step))
        tail = max(0, length - tile)
        if not positions or positions[-1] != tail:
            positions.append(tail)
        return sorted(set(positions))

    def _slice_geometry(self, width: int, height: int) -> tuple[int, int, list[int], list[int]]:
        tile = self.slice_size
        # Grow crops only as much as needed to keep high-resolution CPU work bounded.
        while tile < max(width, height):
            overlap = max(64, int(tile * 0.18))
            xs = self._positions(width, tile, overlap)
            ys = self._positions(height, tile, overlap)
            if len(xs) * len(ys) <= self.max_tiles:
                break
            tile = min(max(width, height), int(tile * 1.18) + 1)
        overlap = max(64, int(tile * 0.18))
        return tile, overlap, self._positions(width, tile, overlap), self._positions(height, tile, overlap)

    def _detect_regions_unlocked(self, frame_bgr):
        """Detect with optional sliced inference and merge duplicated border detections."""
        from .visual_condition import enhance_for_detection
        frame_bgr, lighting = enhance_for_detection(frame_bgr)
        self._last_lighting_assessment = lighting
        h, w = frame_bgr.shape[:2]
        if not self.slice_small_objects or max(h, w) <= self.slice_size or (h * w) <= (self.slice_size ** 2):
            boxes, conf, cls = self._predict_patch(frame_bgr)
            return self._format_detections(boxes, conf, cls, w, h)

        tile, overlap, xs, ys = self._slice_geometry(w, h)
        use_supervision = False
        try:
            import supervision as sv  # type: ignore
            use_supervision = hasattr(sv, "InferenceSlicer") and hasattr(sv, "Detections")
        except Exception:
            sv = None

        all_boxes: list[np.ndarray] = []
        all_conf: list[np.ndarray] = []
        all_cls: list[np.ndarray] = []
        if use_supervision:
            def callback(crop):
                b, c, ids = self._predict_patch(crop)
                return sv.Detections(xyxy=b, confidence=c, class_id=ids)
            try:
                slicer = sv.InferenceSlicer(callback=callback, slice_wh=(tile, tile),
                                             overlap_wh=(overlap, overlap),
                                             overlap_filter="NON_MAX_SUPPRESSION", iou_threshold=0.45,
                                             thread_workers=1)
                det = slicer(frame_bgr)
                if det is not None and len(det) > 0:
                    all_boxes.append(np.asarray(det.xyxy, dtype=np.float32))
                    all_conf.append(np.asarray(det.confidence if det.confidence is not None else np.ones(len(det)), dtype=np.float32))
                    all_cls.append(np.asarray(det.class_id if det.class_id is not None else np.zeros(len(det)), dtype=np.int32))
            except Exception as exc:  # fall back safely if Supervision API/model version differs
                log.debug("Supervision InferenceSlicer fallback to bounded internal slicing: %s", exc)
                all_boxes.clear(); all_conf.clear(); all_cls.clear()
                use_supervision = False
        if not use_supervision:
            for y in ys:
                for x in xs:
                    crop = frame_bgr[y:min(h, y + tile), x:min(w, x + tile)]
                    boxes, conf, cls = self._predict_patch(crop)
                    if len(boxes):
                        boxes[:, [0, 2]] += x
                        boxes[:, [1, 3]] += y
                        all_boxes.append(boxes); all_conf.append(conf); all_cls.append(cls)
        if not all_boxes:
            return []
        boxes = np.concatenate(all_boxes, axis=0)
        conf = np.concatenate(all_conf, axis=0)
        cls = np.concatenate(all_cls, axis=0)
        return self._format_detections(boxes, conf, cls, w, h)

    def _format_detections(self, boxes, conf, cls, width: int, height: int):
        if len(cls) == 0:
            return []
        # Class-wise NMS avoids suppressing a person merely because a vehicle box overlaps it.
        final = []
        for cid in np.unique(cls):
            indices = np.flatnonzero(cls == cid)
            local_boxes = boxes[indices]
            xywh = [[float(x1), float(y1), max(1.0, float(x2 - x1)), max(1.0, float(y2 - y1))]
                    for x1, y1, x2, y2 in local_boxes]
            keep = self.cv2.dnn.NMSBoxes(xywh, conf[indices].astype(float).tolist(), self.conf, 0.45)
            keep = np.asarray(keep).reshape(-1).tolist() if len(keep) else []
            for k in keep:
                i = int(indices[k])
                x1, y1, x2, y2 = boxes[i].tolist()
                label = self.class_names.get(int(cls[i]), COCO_RELEVANT.get(int(cls[i]), str(int(cls[i]))))
                lighting = getattr(self, "_last_lighting_assessment", {}) or {}
                final.append({"class_id": int(cls[i]), "label": label, "confidence": float(conf[i]),
                              "lighting_condition": lighting.get("condition"),
                              "detection_preprocess": lighting.get("preprocess"),
                              "box": [max(0.0, x1) / width, max(0.0, y1) / height,
                                      min(float(width), x2) / width, min(float(height), y2) / height]})
        final.sort(key=lambda row: row["confidence"], reverse=True)
        return final[:500]

    def detect_regions(self, frame_bgr):
        # ONNX Runtime / OpenCV DNN session is shared by Transport, Analysis and Trimmer.
        # Serialize access to mutable OpenCV net state and preserve deterministic output.
        with self._inference_lock:
            return self._detect_regions_unlocked(frame_bgr)


def load_pretrained_yolox_detector(use_cuda: bool = False, *, force_reload: bool = False) -> Detector:
    """Return YOLOX only after explicit technical-evaluation opt-in.

    The Apache-2.0 repository license is not treated as a license grant for the
    separately distributed ONNX checkpoint asset.
    """
    global _SHARED_YOLOX_DETECTOR, _SHARED_YOLOX_KEY
    if not _allow_unverified_yolox():
        log.warning("Custom YOLOX-Nano tidak dimuat: checkpoint belum terverifikasi. YOLOX-S OpenCV Zoo memakai loader SHA-pinned terpisah.")
        return Detector()
    default_path, download_error = ensure_pretrained_yolox()
    if not default_path:
        if download_error:
            log.warning(download_error)
        return Detector()
    try:
        stat = default_path.stat()
        key = (str(default_path), stat.st_size, stat.st_mtime_ns, bool(use_cuda))
        with _SHARED_YOLOX_LOCK:
            if not force_reload and _SHARED_YOLOX_DETECTOR is not None and _SHARED_YOLOX_KEY == key:
                return _SHARED_YOLOX_DETECTOR
            detector = YoloOnnxDetector(str(default_path), use_cuda, conf=0.12, input_size=416,
                                        class_names=[], slice_small_objects=True,
                                        slice_size=768, max_tiles=16, runtime="auto")
            detector.validated = False
            detector.runtime_self_tested = False
            detector.detect_regions(np.zeros((320, 320, 3), dtype=np.uint8))
            detector.detect_regions(np.zeros((480, 640, 3), dtype=np.uint8))
            detector.runtime_self_tested = True
            detector.validated = True
            detector.model_license = "UNVERIFIED_UPSTREAM_CHECKPOINT"
            detector.redistribution_approved = False
            detector.dataset_name = "COCO (release asset lineage; not an independent dataset license grant)"
            detector.model_note = ("YOLOX-Nano ONNX passed structure + forward + 320x320/480x640 runtime self-tests. "
                                   "The source repository is Apache-2.0, but this exact checkpoint asset's "
                                   "commercial/redistribution permission is not independently confirmed. "
                                   "Technical evaluation only; not a drone-specific accuracy claim. "
                                   "SAHI-style overlap slicing enabled.")
            _SHARED_YOLOX_DETECTOR, _SHARED_YOLOX_KEY = detector, key
            return detector
    except Exception as exc:  # noqa: BLE001
        log.warning("Self-test YOLOX-Nano bawaan gagal: %s", exc)
        return Detector()


_SHARED_NANODET_LOCK = threading.RLock()
_SHARED_NANODET_DETECTOR = None
_SHARED_NANODET_KEY = None


def load_primary_detector(use_cuda: bool = False, *, allow_dfine_download: bool = False) -> Detector:
    """Load optional NanoDet only when explicitly enabled for diagnostics."""
    global _SHARED_NANODET_DETECTOR, _SHARED_NANODET_KEY
    if not _nanodet_diagnostic_enabled():
        return Detector()
    model_path = paths.models / _PRETRAINED_DETECTOR_NAME
    if not model_path.is_file():
        start_detector_bootstrap()
        return Detector()
    try:
        stat = model_path.stat()
        key = (str(model_path), stat.st_size, stat.st_mtime_ns)
        with _SHARED_NANODET_LOCK:
            if _SHARED_NANODET_DETECTOR is not None and _SHARED_NANODET_KEY == key:
                return _SHARED_NANODET_DETECTOR
            digest = hashlib.sha256(model_path.read_bytes()).hexdigest()
            if stat.st_size != _PRETRAINED_DETECTOR_SIZE or digest != _PRETRAINED_DETECTOR_SHA256:
                raise ValueError("File NanoDet gagal pemeriksaan ukuran/SHA-256.")
            detector = NanoDetOnnxDetector(str(model_path))
            detector.detect_regions(np.zeros((320, 320, 3), dtype=np.uint8))
            detector.detect_regions(np.zeros((480, 640, 3), dtype=np.uint8))
            detector.runtime_self_tested = True
            detector.validated = True
            _SHARED_NANODET_DETECTOR, _SHARED_NANODET_KEY = detector, key
            return detector
    except Exception as exc:
        log.warning("NanoDet belum dapat dimuat / self-test gagal: %s", str(exc)[:240])
        return Detector()


def validate_detector_on_video(detector: Detector, video_path: str, *, max_samples: int = 5, should_stop=None) -> dict:
    """Probe real source frames for output-shape/runtime compatibility before full analysis.

    This is a runtime health test, not a labelled accuracy benchmark. No detections are
    acceptable for aerial scenes in which COCO objects are absent or too small.
    """
    if not getattr(detector, "available", False):
        return {"ok": True, "skipped": True, "reason": "OpenCV fallback is active"}
    cap = None
    started = time.time()
    sampled = detections = 0
    confidence_sum = 0.0
    try:
        import cv2
        from .video_service import open_capture
        cap = open_capture(str(video_path))
        if not cap.isOpened():
            return {"ok": False, "runtime_error": False, "reason": "Video tidak dapat dibuka untuk preflight detector."}
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if count > 2:
            # Probe distributed points across the source, not only its opening
            # seconds. This is a model/video compatibility check, not the full scan.
            positions = sorted(set(max(0, min(count - 1, int(count * fraction)))
                                   for fraction in ((0.25, 0.75) if max_samples <= 2 else (0.05, 0.25, 0.50, 0.75, 0.95))))
        else:
            positions = [0]
        for frame_index in positions:
            if should_stop and should_stop(): raise InterruptedError("Analisis dihentikan")
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
            ok, frame = cap.read()
            if not ok or frame is None or not frame.size:
                continue
            if hasattr(detector, "detect_regions"):
                found = detector.detect_regions(frame)
                if not isinstance(found, list):
                    raise TypeError("Output detector harus berupa list detections")
                for item in found:
                    if not isinstance(item, dict):
                        raise TypeError("Format detection tidak valid")
                    score = float(item.get("confidence", 0.0) or 0.0)
                    if not np.isfinite(score):
                        raise ValueError("Confidence detector bukan angka finite")
                    confidence_sum += score
            else:
                found = detector.detect(frame)
                if not isinstance(found, list):
                    raise TypeError("Output detector harus berupa list")
                for item in found:
                    if not isinstance(item, (tuple, list)) or len(item) < 2:
                        raise TypeError("Format detection tuple tidak valid")
                    confidence_sum += float(item[1])
            detections += len(found)
            sampled += 1
        if sampled == 0:
            return {"ok": False, "runtime_error": False, "reason": "Tidak ada frame sampel yang dapat dibaca."}
        detector.video_runtime_tested = True
        detector.video_runtime_summary = {"frames": sampled, "detections": detections}
        return {"ok": True, "frames_tested": sampled, "detections": detections,
                "mean_confidence": round(confidence_sum / max(1, detections), 4) if detections else None,
                "elapsed_sec": round(time.time() - started, 3)}
    except InterruptedError:
        raise
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "runtime_error": True, "reason": str(exc)[:240],
                "elapsed_sec": round(time.time() - started, 3)}
    finally:
        if cap is not None:
            cap.release()

_YOLOX_S_LOCK = threading.RLock()
_YOLOX_S_THREAD: threading.Thread | None = None
_YOLOX_S_DETECTOR = None
_YOLOX_S_KEY = None
_YOLOX_S_STATE = {"state": "not_started", "ready": False, "error": None, "progress_percent": 0,
                  "model_name": "OpenCV Zoo YOLOX-S COCO", "license": "Apache-2.0",
                  "requires_login": False, "requires_api_key": False}

_RTDETRV4_LOCK = threading.RLock()
_RTDETRV4_THREAD = None
_RTDETRV4_RETRY_TIMER = None
_RTDETRV4_DETECTOR = None
_RTDETRV4_KEY = None
_RTDETRV4_STATE = {"state": "not_started", "ready": False, "error": None, "progress_percent": 0,
                   "model_id": "libre_rtdetrv4_s_coco", "model_name": "RT-DETRv4-S COCO",
                   "license": "Apache-2.0", "requires_login": False, "requires_api_key": False,
                   "model_size_bytes": 42_192_126,
                   "weights_sha256": "92a1acc12c7e137a38e22d4895436ac0b628859fb408288e5cfa60fadf978078"}


def load_rtdetrv4_detector(force_reload: bool = False):
    """Load RT-DETRv4-S only after pinned SHA-256 and an actual ONNX forward test."""
    global _RTDETRV4_DETECTOR, _RTDETRV4_KEY
    from .rtdetrv4_detector import RTDETRv4OnnxDetector, MODEL_SHA256, sha256_file
    path = paths.models / "LibreRTDETRv4s.onnx"
    if not path.is_file():
        return None
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    with _RTDETRV4_LOCK:
        if not force_reload and _RTDETRV4_DETECTOR is not None and _RTDETRV4_KEY == key:
            return _RTDETRV4_DETECTOR
        if sha256_file(path) != MODEL_SHA256:
            raise ValueError("SHA-256 RT-DETRv4-S tidak cocok dengan checkpoint Apache-2.0 yang dipin.")
        try:
            from ..core.uaip.resources import resource_snapshot
            recommendations = resource_snapshot().get("recommendations", {})
        except Exception:
            recommendations = {}
        detector = RTDETRv4OnnxDetector(
            path,
            confidence=float(os.environ.get("DVP_RTDETRV4_CONFIDENCE", str(recommendations.get("detector_confidence_threshold", 0.25)))),
            tile_size=int(recommendations.get("tile_size", 960)),
            max_tiles=int(recommendations.get("max_tiles_per_frame", 24)),
        )
        detector.self_test_result = detector.self_test()
        if not detector.self_test_result.get("passed"):
            raise RuntimeError("RT-DETRv4-S tidak lolos self-test output ONNX.")
        detector.runtime_self_tested = True
        detector.validated = True  # technical artifact validation, not drone accuracy validation
        detector.artifact_integrity_validated = True
        _RTDETRV4_DETECTOR, _RTDETRV4_KEY = detector, key
        try:
            from ..core.uaip import models as model_registry
            model_registry.update_model_state(
                "libre_rtdetrv4_s_coco", "validated", local_path=str(path),
                sha256=MODEL_SHA256,
                metadata={"runtime_self_tested": True, "runtime": detector.runtime,
                          "domain_validated": False, "drone_specialized": False,
                          "self_test": dict(detector.self_test_result)},
            )
        except Exception as exc:
            log.debug("UAIP model registry RT-DETRv4-S update deferred: %s", str(exc)[:180])
        return detector


def _schedule_rtdetrv4_retry(delay: int = 120) -> None:
    global _RTDETRV4_RETRY_TIMER
    with _RTDETRV4_LOCK:
        if _RTDETRV4_RETRY_TIMER and _RTDETRV4_RETRY_TIMER.is_alive():
            return
        def retry():
            try:
                start_rtdetrv4_bootstrap(force=False)
            except Exception as exc:
                log.warning("Retry RT-DETRv4-S tertunda: %s", str(exc)[:180])
        _RTDETRV4_RETRY_TIMER = threading.Timer(max(30, int(delay)), retry)
        _RTDETRV4_RETRY_TIMER.daemon = True
        _RTDETRV4_RETRY_TIMER.start()


def start_rtdetrv4_bootstrap(*, force: bool = False) -> dict:
    """Install public Apache-2.0 RT-DETRv4-S ONNX without login/API key."""
    global _RTDETRV4_THREAD
    from .rtdetrv4_detector import ensure_model
    with _RTDETRV4_LOCK:
        if _RTDETRV4_THREAD and _RTDETRV4_THREAD.is_alive():
            return dict(_RTDETRV4_STATE)
        path = paths.models / "LibreRTDETRv4s.onnx"
        try:
            detector = load_rtdetrv4_detector()
            if detector is not None and not force:
                _RTDETRV4_STATE.update({"state": "ready", "ready": True, "progress_percent": 100,
                    "error": None, "runtime": detector.runtime, "model_path": str(path),
                    "self_test": dict(detector.self_test_result)})
                return dict(_RTDETRV4_STATE)
        except Exception as exc:
            _RTDETRV4_STATE.update({"state": "invalid_cache", "ready": False, "error": str(exc)[:420]})
        try:
            from ..core.uaip.runtime_paths import activate_runtime
            runtime = activate_runtime("onnx")
            if not runtime.get("available"):
                _RTDETRV4_STATE.update({"state": "waiting_runtime", "ready": False,
                    "error": "Menunggu provisioning ONNX Runtime CPU (onnx_runtime_cpu).", "progress_percent": 0})
                _schedule_rtdetrv4_retry(90)
                return dict(_RTDETRV4_STATE)
        except Exception as exc:
            _RTDETRV4_STATE.update({"state": "waiting_runtime", "ready": False,
                "error": f"ONNX Runtime belum siap: {type(exc).__name__}: {str(exc)[:220]}"})
            _schedule_rtdetrv4_retry(90)
            return dict(_RTDETRV4_STATE)
        _RTDETRV4_STATE.update({"state": "downloading", "ready": False, "progress_percent": 5,
            "error": None, "started_at": time.time(), "completed_at": None})
        try:
            from ..core.uaip import models as model_registry
            model_registry.update_model_state("libre_rtdetrv4_s_coco", "downloading")
        except Exception:
            pass
        def worker():
            try:
                model_path, error = ensure_model(path, force=force)
                if not model_path:
                    raise RuntimeError(error or "Unduhan RT-DETRv4-S gagal.")
                _RTDETRV4_STATE.update({"state": "validating", "progress_percent": 85,
                                        "model_path": str(model_path), "error": None})
                detector = load_rtdetrv4_detector(force_reload=True)
                if detector is None or not getattr(detector, "runtime_self_tested", False):
                    raise RuntimeError("RT-DETRv4-S tidak lulus forward self-test.")
                _RTDETRV4_STATE.update({"state": "ready", "ready": True, "progress_percent": 100,
                    "error": None, "runtime": detector.runtime, "model_path": str(model_path),
                    "self_test": dict(detector.self_test_result), "completed_at": time.time()})
                log.info("RT-DETRv4-S COCO siap; SHA-256 dan ONNX CPU forward test lulus.")
            except Exception as exc:
                _RTDETRV4_STATE.update({"state": "failed", "ready": False, "progress_percent": 0,
                    "error": f"{type(exc).__name__}: {str(exc)[:420]}", "completed_at": time.time()})
                try:
                    from ..core.uaip import models as model_registry
                    model_registry.update_model_state("libre_rtdetrv4_s_coco", "failed",
                        metadata={"last_error": _RTDETRV4_STATE["error"]})
                except Exception:
                    pass
                log.warning("Bootstrap RT-DETRv4-S gagal; checkpoint alternatif tetap tersedia: %s", _RTDETRV4_STATE["error"])
                if _preferred_production_detector_id() == "libre_rtdetrv4_s_coco":
                    try:
                        start_yolox_s_bootstrap(force=False)
                    except Exception as fallback_exc:
                        log.warning("YOLOX-S fallback belum dapat dimulai: %s", str(fallback_exc)[:180])
                    _schedule_rtdetrv4_retry(180)
        _RTDETRV4_THREAD = threading.Thread(target=worker, name="rtdetrv4-s-bootstrap", daemon=True)
        _RTDETRV4_THREAD.start()
    return dict(_RTDETRV4_STATE)


def load_yolox_s_detector(force_reload: bool = False):
    global _YOLOX_S_DETECTOR, _YOLOX_S_KEY
    from .opencv_zoo_yolox import OpenCVZooYoloXDetector, MODEL_SHA256
    path = paths.models / "object_detection_yolox_2022nov.onnx"
    if not path.is_file():
        return None
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    with _YOLOX_S_LOCK:
        if not force_reload and _YOLOX_S_DETECTOR is not None and _YOLOX_S_KEY == key:
            return _YOLOX_S_DETECTOR
        from .opencv_zoo_yolox import sha256_file
        if sha256_file(path) != MODEL_SHA256:
            raise ValueError("SHA-256 YOLOX-S tidak cocok dengan artefak OpenCV Zoo resmi.")
        try:
            from ..core.uaip.resources import resource_snapshot
            recommendations = resource_snapshot().get("recommendations", {})
        except Exception:
            recommendations = {}
        detector = None
        errors = []
        preferred_runtime = str(recommendations.get("preferred_detection_runtime") or "").casefold()
        runtime_order = ("opencv", "auto", "onnxruntime") if "opencv" in preferred_runtime else ("auto", "onnxruntime", "opencv")
        for runtime in runtime_order:
            try:
                candidate = OpenCVZooYoloXDetector(path, tile_size=int(recommendations.get("tile_size", 800)),
                    max_tiles=int(recommendations.get("max_tiles_per_frame", 24)), runtime=runtime)
                candidate.self_test_result = candidate.self_test()
                if not candidate.self_test_result.get("passed"):
                    raise RuntimeError("forward test failed")
                detector = candidate
                break
            except Exception as exc:
                errors.append(f"{runtime}: {exc}")
        if detector is None:
            raise RuntimeError("YOLOX-S gagal forward test: " + "; ".join(errors))
        detector.runtime_self_tested = True
        _YOLOX_S_DETECTOR, _YOLOX_S_KEY = detector, key
        return detector


def start_yolox_s_bootstrap(*, force: bool = False) -> dict:
    """Download and validate the public OpenCV Zoo YOLOX-S model without login/API key."""
    global _YOLOX_S_THREAD
    with _YOLOX_S_LOCK:
        if _YOLOX_S_THREAD and _YOLOX_S_THREAD.is_alive():
            return dict(_YOLOX_S_STATE)
        path = paths.models / "object_detection_yolox_2022nov.onnx"
        try:
            detector = load_yolox_s_detector()
            if detector is not None and not force:
                _YOLOX_S_STATE.update({"state": "ready", "ready": True, "progress_percent": 100,
                                       "error": None, "runtime": detector.runtime, "model_path": str(path), "weights_sha256": "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063", "self_test": dict(detector.self_test_result)})
                return dict(_YOLOX_S_STATE)
        except Exception as exc:
            _YOLOX_S_STATE.update({"state": "invalid_cache", "ready": False, "error": str(exc)[:350]})
        _YOLOX_S_STATE.update({"state": "downloading", "ready": False, "progress_percent": 0, "error": None})
        def worker():
            try:
                from .opencv_zoo_yolox import ensure_model
                model_path, error = ensure_model(path, force=force)
                if not model_path:
                    raise RuntimeError(error or "Unduhan YOLOX-S gagal.")
                detector = load_yolox_s_detector(force_reload=True)
                if detector is None or not detector.runtime_self_tested:
                    raise RuntimeError("YOLOX-S tidak lulus self-test.")
                _YOLOX_S_STATE.update({"state": "ready", "ready": True, "progress_percent": 100,
                    "error": None, "runtime": detector.runtime, "model_path": str(model_path),
                    "weights_sha256": "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063",
                    "self_test": dict(detector.self_test_result)})
                log.info("OpenCV Zoo YOLOX-S aktif; SHA-256 tervalidasi dan forward test lulus.")
            except Exception as exc:
                _YOLOX_S_STATE.update({"state": "failed", "ready": False,
                                       "error": f"{type(exc).__name__}: {str(exc)[:400]}"})
                log.warning("Bootstrap YOLOX-S gagal: %s", _YOLOX_S_STATE["error"])
                if _preferred_production_detector_id() == "opencv_zoo_yolox_s":
                    try:
                        start_rtdetrv4_bootstrap(force=False)
                    except Exception as fallback_exc:
                        log.warning("RT-DETRv4-S fallback belum dapat dimulai: %s", str(fallback_exc)[:180])
        _YOLOX_S_THREAD = threading.Thread(target=worker, name="opencv-zoo-yolox-s-bootstrap", daemon=True)
        _YOLOX_S_THREAD.start()
    return dict(_YOLOX_S_STATE)


def _preferred_production_detector_id() -> str:
    """Return the production detector selected by the active hardware profile.

    A local environment override is explicit and limited to validated built-in
    checkpoints. The 16-GB CPU profile prefers RT-DETRv4-S as requested; YOLOX-S remains
    the automatic fallback. Both remain subject to evidence, confidence, and geometry QA.
    """
    try:
        from ..core.uaip.resources import resource_snapshot
        value = str((resource_snapshot().get("recommendations") or {}).get("production_detector") or "")
    except Exception:
        value = ""
    override = str(os.environ.get("DVP_PRODUCTION_DETECTOR") or "").strip().casefold()
    if override in {"opencv_zoo_yolox_s", "libre_rtdetrv4_s_coco"}:
        return override
    if value in {"opencv_zoo_yolox_s", "libre_rtdetrv4_s_coco"}:
        return value
    return "libre_rtdetrv4_s_coco"


def _load_profile_selected_builtin_detector():
    preferred = _preferred_production_detector_id()
    if preferred == "opencv_zoo_yolox_s":
        try:
            detector = load_yolox_s_detector()
            if detector is not None and getattr(detector, "available", False):
                detector.production_detector_id = preferred
                detector.production_selection_reason = "selected_by_hardware_profile"
                return detector
        except Exception as exc:
            log.warning("YOLOX-S primary override tidak dapat dimuat; mencoba RT-DETRv4-S fallback: %s", str(exc)[:180])
        try:
            detector = load_rtdetrv4_detector()
            if detector is not None and getattr(detector, "available", False):
                detector.production_detector_id = "libre_rtdetrv4_s_coco"
                detector.production_selection_reason = "fallback_after_profile_detector_unavailable"
                return detector
        except Exception as exc:
            log.warning("RT-DETRv4-S fallback belum dapat dimuat: %s", str(exc)[:180])
    else:
        try:
            detector = load_rtdetrv4_detector()
            if detector is not None and getattr(detector, "available", False):
                detector.production_detector_id = preferred
                detector.production_selection_reason = "selected_by_hardware_profile"
                return detector
        except Exception as exc:
            log.warning("RT-DETRv4-S utama belum dapat dimuat; mencoba YOLOX-S fallback: %s", str(exc)[:180])
        try:
            detector = load_yolox_s_detector()
            if detector is not None and getattr(detector, "available", False):
                detector.production_detector_id = "opencv_zoo_yolox_s"
                detector.production_selection_reason = "fallback_after_profile_detector_unavailable"
                return detector
        except Exception as exc:
            log.warning("YOLOX-S fallback belum dapat dimuat: %s", str(exc)[:180])
    return None


def load_ensemble_detector(use_cuda: bool = False) -> Detector:
    diagnostic = load_primary_detector(use_cuda=False, allow_dfine_download=False)
    selected = _load_profile_selected_builtin_detector()
    # Keep the optional diagnostic detector and registered custom checkpoints
    # available, but never load RT-DETRv4-S and YOLOX-S together just to claim an
    # ensemble. That avoids duplicate model RAM without suppressing either path.
    available = [d for d in (diagnostic, selected)
                 if d is not None and getattr(d, "available", False)]
    # Explicitly registered local ONNX detectors (including fine-tuned YOLOX-S)
    # are loaded only when enabled in the local model registry. They are never
    # discovered by scanning arbitrary files on disk.
    try:
        from ..database import db
        registered = db.query("SELECT * FROM model_configurations WHERE kind='detector' AND enabled=1 ORDER BY id DESC")
        known = {str(Path(getattr(d, "model_path", None) or getattr(d, "path", "")).resolve()) for d in available if getattr(d, "model_path", None) or getattr(d, "path", None)}
        for row in registered:
            model_path = Path(str(row.get("path") or "")).expanduser()
            if not model_path.is_file() or str(model_path.resolve()) in known:
                continue
            params = row.get("params") or {}
            try:
                detector = YoloOnnxDetector(
                    str(model_path), use_cuda=False, conf=float(params.get("conf", 0.25)),
                    input_size=int(params.get("input_size", 640)),
                    class_names=list(params.get("class_names") or []),
                    slice_small_objects=bool(params.get("slice_small_objects", True)),
                    slice_size=int(params.get("slice_size", 960)),
                    max_tiles=int(params.get("max_tiles", 8)),
                    runtime=str(params.get("runtime", "auto")),
                    output_layout=str(params.get("output_layout", "raw_xywh")), preprocessing=str(params.get("preprocessing", "stretch")),
                )
                # Runtime smoke test on a neutral frame catches broken ONNX
                # contracts; it does not claim model accuracy validation.
                detector._predict_patch(np.full((detector.size, detector.size, 3), 114, dtype=np.uint8))
                detector.runtime_self_tested = True
                detector.validated = bool(row.get("validated"))
                detector.registry_model_id = row.get("id")
                detector.name = f"{row.get('name') or model_path.name} (registered)"
                class_names = list(params.get("class_names") or [])
                if class_names:
                    detector = RegisteredClassMappedDetector(detector, class_names, detector.name)
                    detector.registry_model_id = row.get("id")
                if params.get("selection") == "primary":
                    return detector
                available.append(detector)
                known.add(str(model_path.resolve()))
            except Exception as exc:
                log.warning("Registered detector %s tidak dapat dimuat: %s", row.get("id"), str(exc)[:220])
    except Exception as exc:
        log.warning("Registri detector lokal belum dapat dibaca: %s", str(exc)[:180])
    if len(available) > 1:
        return EnsembleDetector(available)
    return available[0] if available else Detector()


def clone_detector_for_worker(detector: Detector) -> Detector:
    """Create an isolated inference session for one Trimmer worker thread.

    OpenCV DNN ``Net`` and some provider request objects carry mutable input
    state. Sharing one instance across concurrent videos can serialize or race
    inference. Clones reuse the exact same validated local checkpoint and
    preprocessing contract; they do not change confidence, tiling, classes,
    resolution, or sampling.
    """
    if detector is None or not getattr(detector, "available", False):
        return Detector()

    if isinstance(detector, EnsembleDetector):
        children = [clone_detector_for_worker(child) for child in detector.detectors]
        return EnsembleDetector(children)

    if isinstance(detector, RegisteredClassMappedDetector):
        inner = clone_detector_for_worker(detector.inner)
        names = list((detector.class_names or {}).values())
        clone = RegisteredClassMappedDetector(inner, names, detector.model_source)
        clone.registry_model_id = getattr(detector, "registry_model_id", None)
        clone.validated = bool(getattr(detector, "validated", False) and getattr(inner, "validated", False))
        clone.runtime_self_tested = bool(getattr(detector, "runtime_self_tested", False)
                                         and getattr(inner, "runtime_self_tested", False))
        return clone

    kind = type(detector).__name__
    if kind == "RTDETRv4OnnxDetector":
        from .rtdetrv4_detector import RTDETRv4OnnxDetector
        clone = RTDETRv4OnnxDetector(
            detector.model_path, confidence=float(detector.conf),
            tile_size=int(detector.tile_size), max_tiles=int(detector.max_tiles),
        )
        check = clone.self_test()
        if not check.get("passed"):
            raise RuntimeError("Clone RT-DETRv4-S tidak lulus forward self-test.")
        clone.runtime_self_tested = True
        clone.validated = bool(getattr(detector, "validated", False))
        return clone

    if kind == "OpenCVZooYoloXDetector":
        from .opencv_zoo_yolox import OpenCVZooYoloXDetector
        runtime = ("openvino" if "openvino" in str(detector.runtime).casefold()
                   else "onnxruntime" if "onnxruntime" in str(detector.runtime).casefold()
                   else "opencv")
        clone = OpenCVZooYoloXDetector(
            detector.path, confidence=float(detector.confidence), nms=float(detector.nms),
            tile_size=int(detector.tile_size), max_tiles=int(detector.max_tiles), runtime=runtime,
        )
        check = clone.self_test()
        if not check.get("passed"):
            raise RuntimeError("Clone YOLOX-S tidak lulus forward self-test.")
        clone.runtime_self_tested = True
        clone.validated = bool(getattr(detector, "validated", False))
        return clone

    if kind == "NanoDetOnnxDetector":
        clone = NanoDetOnnxDetector(
            detector.model_path, conf=float(detector.conf), nms=float(detector.nms),
            tile_size=int(detector.slice_size), max_tiles=int(detector.max_tiles),
        )
        clone.runtime_self_tested = bool(getattr(detector, "runtime_self_tested", False))
        clone.validated = bool(getattr(detector, "validated", False))
        return clone

    if isinstance(detector, YoloOnnxDetector):
        runtime = "onnxruntime" if "onnxruntime" in str(detector.runtime).casefold() else "opencv"
        clone = YoloOnnxDetector(
            detector.model_path, use_cuda=(getattr(detector, "device", "cpu") == "cuda"),
            conf=float(detector.conf), input_size=int(detector.size),
            class_names=list((detector.class_names or {}).values()),
            slice_small_objects=bool(detector.slice_small_objects),
            slice_size=int(detector.slice_size), max_tiles=int(detector.max_tiles),
            runtime=runtime, output_layout=str(detector.output_layout),
            preprocessing=str(detector.preprocessing),
        )
        clone.validated = bool(getattr(detector, "validated", False))
        clone.runtime_self_tested = bool(getattr(detector, "runtime_self_tested", False))
        clone.registry_model_id = getattr(detector, "registry_model_id", None)
        return clone

    # Unknown/custom detector types retain their own inference lock. The shared
    # detection service applies a fallback per-instance lock if one is absent.
    return detector


def detector_health_snapshot() -> dict:
    """Cheap health-only detector state; never hashes weights or runs inference.

    Full detector validation remains available through detector_runtime_status().
    Health routes use this snapshot to avoid blocking while a model is loading or
    a custom detector self-test is running.
    """
    preferred = _preferred_production_detector_id()
    yolox = dict(_YOLOX_S_STATE)
    rtdetr = dict(_RTDETRV4_STATE)
    if preferred == "opencv_zoo_yolox_s":
        selected = "opencv_zoo_yolox_s" if yolox.get("ready") else "libre_rtdetrv4_s_coco" if rtdetr.get("ready") else None
    else:
        selected = "libre_rtdetrv4_s_coco" if rtdetr.get("ready") else "opencv_zoo_yolox_s" if yolox.get("ready") else None
    ready = selected is not None
    active = yolox if selected == "opencv_zoo_yolox_s" else rtdetr if selected == "libre_rtdetrv4_s_coco" else None
    bootstrap_state = str(_DETECTOR_BOOTSTRAP_STATE.get("state") or "not_started")
    preferred_state = yolox if preferred == "opencv_zoo_yolox_s" else rtdetr
    return {
        "ready": ready,
        "state": "ready" if ready else str(preferred_state.get("state") or bootstrap_state),
        "active_model": "yolox-s-coco" if selected == "opencv_zoo_yolox_s" else "rtdetrv4-s-coco" if selected == "libre_rtdetrv4_s_coco" else None,
        "model_name": (active or preferred_state).get("model_name") or ("YOLOX-S / RT-DETRv4-S"),
        "model_path": (active or {}).get("model_path"),
        "active_runtime": (active or {}).get("runtime"),
        "active_license": "Apache-2.0" if ready else None,
        "progress_percent": int(max(float(yolox.get("progress_percent") or 0), float(rtdetr.get("progress_percent") or 0))),
        "error": None if ready else (preferred_state.get("error") or None),
        "production_detector_policy": {"preferred": preferred, "selected": selected,
            "selection_reason": "hardware_profile" if selected == preferred else "validated_fallback" if selected else "waiting_for_selected_or_fallback"},
        "yolox_s": yolox, "rtdetrv4_s": rtdetr,
        "health_probe": "cached_bootstrap_state_no_file_hash_no_forward_test",
    }


def detector_runtime_status() -> dict:
    """Report the hardware-profile-selected detector and validated alternate fallback."""
    global _DETECTOR_RUNTIME_STATUS_CACHE, _DETECTOR_RUNTIME_STATUS_CACHE_AT
    now = time.monotonic()
    with _DETECTOR_BOOTSTRAP_LOCK:
        if (_DETECTOR_RUNTIME_STATUS_CACHE is not None
                and now - _DETECTOR_RUNTIME_STATUS_CACHE_AT < _DETECTOR_RUNTIME_STATUS_CACHE_TTL
                and _DETECTOR_RUNTIME_STATUS_CACHE.get("yolox_s") == _YOLOX_S_STATE
                and _DETECTOR_RUNTIME_STATUS_CACHE.get("rtdetrv4_s") == _RTDETRV4_STATE
                and (_DETECTOR_RUNTIME_STATUS_CACHE.get("production_detector_policy") or {}).get("preferred") == _preferred_production_detector_id()):
            return dict(_DETECTOR_RUNTIME_STATUS_CACHE)
        state = dict(_DETECTOR_BOOTSTRAP_STATE)
    nanodet_enabled = _nanodet_diagnostic_enabled()
    model_path = paths.models / _PRETRAINED_DETECTOR_NAME
    nanodet_ready = False
    nanodet_error = None
    # Do not even inspect the known incompatible NanoDet artifact unless the user
    # explicitly enabled its two-flag diagnostic mode.
    if nanodet_enabled and model_path.is_file():
        try:
            stat = model_path.stat()
            nanodet_ready = (stat.st_size == _PRETRAINED_DETECTOR_SIZE
                             and hashlib.sha256(model_path.read_bytes()).hexdigest() == _PRETRAINED_DETECTOR_SHA256)
            if nanodet_ready:
                detector = load_primary_detector(use_cuda=False)
                nanodet_ready = bool(getattr(detector, "available", False) and getattr(detector, "runtime_self_tested", False))
            else:
                nanodet_error = "Cache NanoDet tidak lolos verifikasi integritas ukuran/SHA-256."
        except Exception as exc:
            nanodet_error = f"{type(exc).__name__}: {str(exc)[:180]}"
    rtdetr_ready = bool(_RTDETRV4_STATE.get("ready"))
    yolox_ready = bool(_YOLOX_S_STATE.get("ready"))
    preferred_detector = _preferred_production_detector_id()
    if preferred_detector == "opencv_zoo_yolox_s":
        selected_detector_id = "opencv_zoo_yolox_s" if yolox_ready else "libre_rtdetrv4_s_coco" if rtdetr_ready else None
    else:
        selected_detector_id = "libre_rtdetrv4_s_coco" if rtdetr_ready else "opencv_zoo_yolox_s" if yolox_ready else None
    selected_detector_ready = selected_detector_id is not None
    any_ready = bool(nanodet_ready or selected_detector_ready)
    active_names = []
    if nanodet_ready:
        active_names.append("NanoDet-Plus COCO (diagnostic)")
    if selected_detector_id == "libre_rtdetrv4_s_coco":
        active_names.append("RT-DETRv4-S COCO" if preferred_detector == selected_detector_id else "RT-DETRv4-S COCO (fallback)")
    elif selected_detector_id == "opencv_zoo_yolox_s":
        active_names.append("YOLOX-S COCO" if preferred_detector == selected_detector_id else "YOLOX-S COCO (fallback)")
    if any_ready:
        state_name = "ready"
    elif nanodet_enabled and state.get("state") == "optional_failed" and not selected_detector_ready:
        state_name = "waiting_detector_runtime"
    else:
        preferred_state = _YOLOX_S_STATE if preferred_detector == "opencv_zoo_yolox_s" else _RTDETRV4_STATE
        alternate_state = _RTDETRV4_STATE if preferred_detector == "opencv_zoo_yolox_s" else _YOLOX_S_STATE
        state_name = str(preferred_state.get("state") or alternate_state.get("state") or state.get("state") or "waiting_detector")
    # Main `error` belongs to the selected production detector path. Keep optional
    # NanoDet diagnostic detail separately so it cannot trigger a false platform warning.
    primary_error = None if selected_detector_ready else (
        (_YOLOX_S_STATE if preferred_detector == "opencv_zoo_yolox_s" else _RTDETRV4_STATE).get("error")
        or (_RTDETRV4_STATE if preferred_detector == "opencv_zoo_yolox_s" else _YOLOX_S_STATE).get("error"))
    registered_custom_detectors = []
    try:
        from ..database import db
        for row in db.query("SELECT id,name,path,enabled,validated,params_json FROM model_configurations WHERE kind='detector' AND enabled=1 ORDER BY id DESC"):
            candidate_path = Path(str(row.get("path") or ""))
            file_available = candidate_path.is_file()
            runtime_self_tested = False
            runtime_error = None
            if file_available:
                try:
                    params = row.get("params") or {}
                    custom_probe = YoloOnnxDetector(
                        str(candidate_path), use_cuda=False, conf=float(params.get("conf", 0.25)),
                        input_size=int(params.get("input_size", 640)),
                        class_names=list(params.get("class_names") or []),
                        slice_small_objects=bool(params.get("slice_small_objects", True)),
                        slice_size=int(params.get("slice_size", 960)), max_tiles=int(params.get("max_tiles", 8)),
                        runtime=str(params.get("runtime", "auto")),
                    output_layout=str(params.get("output_layout", "raw_xywh")), preprocessing=str(params.get("preprocessing", "stretch")),
                    )
                    custom_probe.detect_regions(np.zeros((640, 640, 3), dtype=np.uint8))
                    custom_probe.runtime_self_tested = True
                    runtime_self_tested = True
                except Exception as exc:
                    runtime_error = f"{type(exc).__name__}: {str(exc)[:220]}"
            registered_custom_detectors.append({
                "id": row.get("id"), "name": row.get("name"),
                "file_available": file_available, "runtime_self_tested": runtime_self_tested,
                "runtime_error": runtime_error, "validated": bool(row.get("validated")),
                "runtime": getattr(custom_probe,"runtime",None) if runtime_self_tested else None, "loaded_on_demand": True,
                "shared_by": ["Trimmer", "AI Analysis", "Transport Intelligence"],
            })
    except Exception as exc:
        registered_custom_detectors = [{"state": "registry_unavailable", "error": str(exc)[:180]}]
    custom_ready = any(bool(row.get("runtime_self_tested")) for row in registered_custom_detectors if isinstance(row, dict))
    custom_names = [str(row.get("name") or f"Custom detector {row.get('id')}")
                    for row in registered_custom_detectors if isinstance(row, dict) and row.get("runtime_self_tested")]
    any_runtime_ready = bool(any_ready or custom_ready)
    all_active_names = active_names + custom_names
    if custom_ready and not any_ready:
        state_name = "ready_custom_detector"
    # Keep the active default detector metadata separate from legacy NanoDet.
    yolox_path = Path(_YOLOX_S_STATE.get("model_path") or paths.models / "object_detection_yolox_2022nov.onnx")
    rtdetr_path = Path(_RTDETRV4_STATE.get("model_path") or paths.models / "LibreRTDETRv4s.onnx")
    if selected_detector_id == "opencv_zoo_yolox_s":
        primary_path = yolox_path
        primary_hash = _YOLOX_S_STATE.get("weights_sha256")
        selected_runtime = _YOLOX_S_STATE.get("runtime")
    elif selected_detector_id == "libre_rtdetrv4_s_coco":
        primary_path = rtdetr_path
        primary_hash = _RTDETRV4_STATE.get("weights_sha256")
        selected_runtime = _RTDETRV4_STATE.get("runtime")
    elif nanodet_ready:
        primary_path = model_path
        primary_hash = _PRETRAINED_DETECTOR_SHA256
        selected_runtime = "opencv-dnn-cpu"
    else:
        primary_path = None
        primary_hash = None
        selected_runtime = None
    try:
        primary_size = primary_path.stat().st_size if primary_path and primary_path.is_file() else 0
    except OSError:
        primary_size = 0
    state.update({
        "ready": any_runtime_ready, "nanodet_ready": bool(nanodet_ready), "nanodet_diagnostic_enabled": nanodet_enabled,
        "nanodet_diagnostic_error": nanodet_error or (state.get("error") if nanodet_enabled and state.get("state") == "optional_failed" else None),
        "state": state_name,
        "active_model": "ensemble" if len(all_active_names) > 1 else ("custom-onnx" if custom_ready and not any_ready else "rtdetrv4-s-coco" if selected_detector_id == "libre_rtdetrv4_s_coco" else "yolox-s-coco" if selected_detector_id == "opencv_zoo_yolox_s" else "nanodet-plus-coco" if nanodet_ready else None),
        "model_name": " + ".join(all_active_names) if all_active_names else ("RT-DETRv4-S utama; YOLOX-S fallback profil hardware" if preferred_detector == "libre_rtdetrv4_s_coco" else "YOLOX-S utama melalui override; RT-DETRv4-S fallback"),
        "active_runtime": selected_runtime or ("opencv-dnn-cpu" if nanodet_ready else "custom-onnx" if custom_ready else None),
        "active_license": "Apache-2.0" if any_ready else ("Per-model metadata/license; custom registry" if custom_ready else None),
        "commercial_permission_status": "Apache-2.0 model bundle; COCO image/data rights remain separate",
        "model_path": str(primary_path) if primary_path else None,
        "model_size_bytes": primary_size,
        "weights_sha256": primary_hash,
        "total_bytes": primary_size if primary_size else None,
        "progress_percent": 100 if any_runtime_ready else int(_RTDETRV4_STATE.get("progress_percent") or _YOLOX_S_STATE.get("progress_percent") or 0),
        "gated": False, "login_required": False, "requires_pytorch": False,
        "rtdetrv4_s": dict(_RTDETRV4_STATE),
        "production_detector_policy": {
            "preferred": preferred_detector, "selected": selected_detector_id,
            "selection_reason": "hardware_profile" if selected_detector_id == preferred_detector else "validated_fallback" if selected_detector_id else "waiting_for_selected_or_fallback",
            "other_detector_available": bool(yolox_ready if selected_detector_id == "libre_rtdetrv4_s_coco" else rtdetr_ready),
            "profile_override_env": "DVP_PRODUCTION_DETECTOR",
        },
        "dfine_primary": {"state": "not_integrated", "ready": False,
                          "reason": "D-FINE tetap tercatat sebagai kandidat; detektor produksi dipilih dari hardware profile dan tidak memuat dua checkpoint umum sekaligus."},
        "yolox_s": dict(_YOLOX_S_STATE),
        "registered_custom_detectors": registered_custom_detectors,
        "model_registry_shared_pipeline": True,
        "yolox_fallback": {"state": _YOLOX_S_STATE.get("state"), "ready": yolox_ready,
                           "enabled_for_runtime": bool(yolox_ready and selected_detector_id == "opencv_zoo_yolox_s"),
                           "reason": "OpenCV Zoo YOLOX-S Apache-2.0; fallback otomatis untuk RT-DETRv4-S utama bila detector utama gagal self-test atau tidak tersedia."},
        "supports": ["person", "bicycle", "car", "motorcycle", "bus", "truck"],
        "diagnostic_scene_classes": ["train", "boat"],
        "error": None if any_runtime_ready else primary_error,
        "note": ((f"{active_names[-1] if active_names else selected_detector_id} aktif sesuai profil hardware. "
                  "Checkpoint COCO adalah detektor objek umum, bukan model drone khusus. Forward test memvalidasi runtime, bukan AP/IoU pada video operator; evaluasi berlabel tetap diperlukan.")
                 if selected_detector_ready else
                 (primary_error or f"Menunggu detektor pilihan profil {preferred_detector}; model alternatif akan digunakan jika checkpoint utama gagal.")),
    })
    state["rtdetrv4_s"] = dict(_RTDETRV4_STATE)
    with _DETECTOR_BOOTSTRAP_LOCK:
        _DETECTOR_RUNTIME_STATUS_CACHE = dict(state)
        _DETECTOR_RUNTIME_STATUS_CACHE_AT = time.monotonic()
    return state


def start_yolox_evaluation_bootstrap(*, force: bool = False) -> dict:
    """Legacy YOLOX-Nano entry point remains blocked; validated YOLOX-S/RT-DETRv4-S are profile-selected."""
    return {"state": "removed_by_policy", "ready": False,
            "message": "YOLOX-Nano legacy tidak digunakan karena checkpoint belum terverifikasi. YOLOX-S OpenCV Zoo dan RT-DETRv4-S tetap tersedia melalui pemilihan hardware profile."}


_DETECTOR_BOOTSTRAP_RETRY_TIMER = None
_DETECTOR_BOOTSTRAP_RETRY_COUNT = 0


def _schedule_detector_bootstrap_retry() -> None:
    """Retry a small public model download with bounded exponential backoff."""
    global _DETECTOR_BOOTSTRAP_RETRY_TIMER, _DETECTOR_BOOTSTRAP_RETRY_COUNT
    with _DETECTOR_BOOTSTRAP_LOCK:
        if _DETECTOR_BOOTSTRAP_RETRY_TIMER and _DETECTOR_BOOTSTRAP_RETRY_TIMER.is_alive():
            return
        _DETECTOR_BOOTSTRAP_RETRY_COUNT += 1
        delay = min(1800, 60 * (2 ** min(_DETECTOR_BOOTSTRAP_RETRY_COUNT - 1, 5)))
        def retry():
            try:
                start_detector_bootstrap(force=False)
            except Exception as exc:
                log.warning("Retry bootstrap detector tertunda: %s", str(exc)[:220])
                _schedule_detector_bootstrap_retry()
        _DETECTOR_BOOTSTRAP_RETRY_TIMER = threading.Timer(delay, retry)
        _DETECTOR_BOOTSTRAP_RETRY_TIMER.daemon = True
        _DETECTOR_BOOTSTRAP_RETRY_TIMER.start()
        _DETECTOR_BOOTSTRAP_STATE["retry_at"] = time.time() + delay
        _DETECTOR_BOOTSTRAP_STATE["retry_in_seconds"] = delay
        _DETECTOR_BOOTSTRAP_STATE["retry_count"] = _DETECTOR_BOOTSTRAP_RETRY_COUNT


def start_detector_bootstrap(*, force: bool = False) -> dict:
    """Bootstrap the hardware-profile detector first and keep one neural session resident.

    The alternate validated checkpoint remains available as an automatic fallback,
    but is not loaded concurrently with the preferred CPU model. This respects the
    declared 16-GB CPU profile and avoids holding duplicate model sessions in RAM.
    """
    global _DETECTOR_BOOTSTRAP_THREAD, _NANODET_DIAGNOSTIC_FAILED
    preferred = _preferred_production_detector_id()
    if not _nanodet_diagnostic_enabled():
        if preferred == "opencv_zoo_yolox_s":
            selected_state = start_yolox_s_bootstrap(force=force)
            fallback_started = False
            if selected_state.get("state") in {"failed", "invalid_cache"}:
                fallback_state = start_rtdetrv4_bootstrap(force=False)
                fallback_started = bool(fallback_state.get("state") not in {"not_started", None})
            else:
                fallback_state = dict(_RTDETRV4_STATE)
        else:
            selected_state = start_rtdetrv4_bootstrap(force=force)
            fallback_started = False
            if selected_state.get("state") in {"failed", "invalid_cache"}:
                fallback_state = start_yolox_s_bootstrap(force=False)
                fallback_started = bool(fallback_state.get("state") not in {"not_started", None})
            else:
                fallback_state = dict(_YOLOX_S_STATE)
        selected_ready = bool(selected_state.get("ready"))
        fallback_ready = bool(fallback_state.get("ready"))
        chosen_state = selected_state if selected_ready or not fallback_ready else fallback_state
        with _DETECTOR_BOOTSTRAP_LOCK:
            _DETECTOR_BOOTSTRAP_STATE.update({
                "state": "ready" if (selected_ready or fallback_ready) else str(chosen_state.get("state") or "waiting_detector"),
                "ready": bool(selected_ready or fallback_ready),
                "error": None if (selected_ready or fallback_ready) else chosen_state.get("error"),
                "model_name": ("OpenCV Zoo YOLOX-S COCO" if
                    (preferred == "opencv_zoo_yolox_s" and selected_ready) or
                    (not selected_ready and fallback_ready and preferred != "opencv_zoo_yolox_s") else
                    "RT-DETRv4-S COCO" if selected_ready or fallback_ready else str(chosen_state.get("model_name") or preferred)),
                "selected_by_profile": preferred,
                "fallback_started": fallback_started,
                "runtime": chosen_state.get("runtime"),
                "progress_percent": int(chosen_state.get("progress_percent") or 0),
                "completed_at": chosen_state.get("completed_at"),
            })
        return detector_runtime_status()
    with _DETECTOR_BOOTSTRAP_LOCK:
        if _NANODET_DIAGNOSTIC_FAILED and not force:
            return detector_runtime_status()
        if force:
            _NANODET_DIAGNOSTIC_FAILED = False
        if _DETECTOR_BOOTSTRAP_THREAD and _DETECTOR_BOOTSTRAP_THREAD.is_alive():
            return detector_runtime_status()
        current = detector_runtime_status()
        # Preserve the explicit NanoDet diagnostic path; it never replaces the
        # profile-selected production detector unless its separate opt-in is active.
        _DETECTOR_BOOTSTRAP_STATE.update({"state": "downloading_nanodet", "progress_percent": 0,
            "downloaded_bytes": 0, "total_bytes": _PRETRAINED_DETECTOR_SIZE, "error": None,
            "started_at": time.time(), "completed_at": None, "model_name": "NanoDet-Plus COCO (OpenCV DNN)"})
        def worker():
            global _DETECTOR_BOOTSTRAP_RETRY_COUNT, _DETECTOR_BOOTSTRAP_RETRY_TIMER, _NANODET_DIAGNOSTIC_FAILED
            try:
                model_path, error = ensure_pretrained_nanodet(force=force)
                if not model_path:
                    raise RuntimeError(error or "Download NanoDet belum berhasil.")
                detector = load_primary_detector(use_cuda=False)
                if not getattr(detector, "available", False) or not getattr(detector, "runtime_self_tested", False):
                    raise RuntimeError("NanoDet ONNX tidak lulus forward pass/self-test.")
                with _DETECTOR_BOOTSTRAP_LOCK:
                    _DETECTOR_BOOTSTRAP_RETRY_COUNT = 0
                    _DETECTOR_BOOTSTRAP_RETRY_TIMER = None
                    _DETECTOR_BOOTSTRAP_STATE.update({"state": "ready", "ready": True,
                        "progress_percent": 100, "downloaded_bytes": _PRETRAINED_DETECTOR_SIZE,
                        "error": None, "runtime": "opencv-dnn-cpu", "completed_at": time.time(),
                        "model_name": "NanoDet-Plus COCO (OpenCV DNN)", "license": "Apache-2.0",
                        "self_test": {"passed": True, "detector": "nanodet-plus-coco",
                                      "frames": [[320, 320], [480, 640]]}})
                log.info("NanoDet siap: %s", model_path)
            except Exception as exc:
                error = f"{type(exc).__name__}: {str(exc)[:420]}"
                with _DETECTOR_BOOTSTRAP_LOCK:
                    _NANODET_DIAGNOSTIC_FAILED = True
                    _DETECTOR_BOOTSTRAP_STATE.update({"state": "optional_failed", "ready": False,
                        "error": error, "completed_at": time.time(), "progress_percent": 0,
                        "retry_at": None, "retry_in_seconds": None})
                log.warning("Probe NanoDet opsional gagal dan dihentikan; detektor produksi profil tetap aktif: %s", error)
        _DETECTOR_BOOTSTRAP_THREAD = threading.Thread(target=worker, name="nanodet-bootstrap", daemon=True)
        _DETECTOR_BOOTSTRAP_THREAD.start()
    return detector_runtime_status()


def load_traffic_detector(use_cuda: bool = False, *, video_path: str | None = None,
                          template_code: str = "", wait_timeout: float = 0.0) -> Detector:
    """Load the validated hardware-profile detector and its alternate fallback.

    Only one built-in neural checkpoint is resident for ordinary CPU production.
    Model bootstrap is asynchronous; network failure does not block frame-level QA.
    """
    detector = load_ensemble_detector(use_cuda=False)
    if not getattr(detector, "available", False):
        try:
            start_detector_bootstrap()
        except Exception as exc:
            log.warning("Bootstrap NanoDet belum dapat dimulai; fallback OpenCV digunakan: %s", str(exc)[:180])
        detector = load_ensemble_detector(use_cuda=False)
    if not getattr(detector, "available", False):
        fallback = OpenCVVisualFallbackDetector()
        fallback.video_preflight = {"ok": True, "skipped": True, "reason": "Neural detector belum tersedia; OpenCV motion/quality-only mode aktif."}
        return fallback
    if video_path:
        preflight = validate_detector_on_video(detector, video_path)
        if not preflight.get("ok"):
            log.warning("Preflight NanoDet gagal; analisis dilanjutkan dalam fallback OpenCV: %s", preflight.get("reason"))
            fallback = OpenCVVisualFallbackDetector()
            fallback.video_preflight = {"ok": True, "skipped": True, "reason": str(preflight.get("reason") or "Detector preflight failed")}
            return fallback
        detector.video_preflight = preflight
    return detector


def load_detector(model_cfg: dict | None, use_cuda: bool, allow_pretrained_download: bool = True) -> Detector:
    """Load an explicitly selected custom local model, else the RT-DETRv4-S/YOLOX-S default path."""
    # Only an explicitly selected model may override the bundled baseline.
    # Never infer the active model from arbitrary *.onnx files in data/models:
    # incompatible class-index/output contracts can produce a believable zero count.
    candidates = [model_cfg["path"]] if model_cfg and model_cfg.get("path") and model_cfg.get("enabled", True) else []
    seen = set()
    for model_path in candidates:
        if not model_path or str(model_path) in seen:
            continue
        seen.add(str(model_path))
        if Path(model_path).is_file():
            try:
                params = (model_cfg or {}).get("params") or {}
                names = params.get("class_names") or []
                if isinstance(names, str):
                    names = [x.strip() for x in names.split(",") if x.strip()]
                is_yolox = "yolox" in Path(model_path).stem.casefold()
                if is_yolox and not _allow_unverified_yolox():
                    log.warning("Model ONNX YOLOX dikonfigurasi tetapi tidak dimuat tanpa opt-in evaluasi checkpoint.")
                    continue
                detector = YoloOnnxDetector(
                    str(model_path), use_cuda, conf=float(params.get("conf", 0.30)),
                    input_size=int(params.get("input_size", 416 if is_yolox else 640)),
                    class_names=names,
                    slice_small_objects=bool(params.get("slice_small_objects", True)),
                    slice_size=int(params.get("slice_size", 960)),
                    max_tiles=int(params.get("max_tiles", 8)),
                    runtime=str(params.get("runtime", "auto")),
                    output_layout=str(params.get("output_layout", "raw_xywh")), preprocessing=str(params.get("preprocessing", "stretch")),
                )
                detector.validated = bool(model_cfg and model_cfg.get("validated"))
                if is_yolox:
                    detector.model_license = "UNVERIFIED_UPSTREAM_CHECKPOINT"
                    detector.redistribution_approved = False
                detector.runtime_self_tested = False
                detector.detect_regions(np.zeros((320, 320, 3), dtype=np.uint8))
                detector.runtime_self_tested = True
                if not detector.validated and is_yolox:
                    detector.model_note = "Pretrained COCO; runtime self-test passed, not a drone-specific validation."
                return detector
            except Exception as exc:  # noqa: BLE001
                log.warning("Gagal memuat / self-test model %s: %s", model_path, exc)
    if allow_pretrained_download:
        preferred = load_ensemble_detector(use_cuda=False)
        if preferred.available:
            return preferred
        start_detector_bootstrap()
    return Detector()


# ====================================================================== fitur frame
@dataclass
class Samples:
    t: list = field(default_factory=list)
    sharp: list = field(default_factory=list)
    bright: list = field(default_factory=list)
    contrast: list = field(default_factory=list)
    edge: list = field(default_factory=list)
    dx: list = field(default_factory=list)
    dy: list = field(default_factory=list)
    resp: list = field(default_factory=list)
    resid: list = field(default_factory=list)
    hist: list = field(default_factory=list)
    # Lightweight HSV scene cues help reject tree/forest/sky/water-only footage
    # when neural models are still loading or unavailable.
    green_fraction: list = field(default_factory=list)
    blue_fraction: list = field(default_factory=list)
    obj_t: list = field(default_factory=list)
    obj_vehicle: list = field(default_factory=list)
    obj_person: list = field(default_factory=list)
    # Per-detector-frame class counts used for template-aware scene relevance.
    obj_scene: list = field(default_factory=list)
    # Actual detector outputs (normalized xyxy + label + confidence) for the preview overlay.
    detection_snapshots: list = field(default_factory=list)
    obstruction_t: list = field(default_factory=list)
    obstruction_fraction: list = field(default_factory=list)
    obstruction_types: list = field(default_factory=list)
    scale_log: list = field(default_factory=list)
    scale_confidence: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    detector_failed: bool = False
    detector_error_count: int = 0
    detector_consecutive_errors: int = 0
    tracking_summary: dict = field(default_factory=dict)


_PASS1_CACHE_REVISION = "pass1_v8_coarse_global_detection_temporal_area_gate"


def _samples_to_cache_payload(samples: Samples) -> dict:
    """Convert PASS-1 evidence to a safe JSON representation (never pickle)."""
    from dataclasses import fields as dataclass_fields
    payload = {}
    for item in dataclass_fields(Samples):
        value = getattr(samples, item.name)
        if item.name == "hist":
            payload[item.name] = [np.asarray(row, dtype=np.float32).reshape(-1).tolist() for row in value]
        else:
            payload[item.name] = value
    return payload


def _samples_from_cache_payload(payload: dict) -> Samples:
    """Restore a version-checked PASS-1 payload; malformed payloads fail as cache misses."""
    from dataclasses import fields as dataclass_fields
    if not isinstance(payload, dict):
        raise ValueError("PASS-1 cache payload is not an object")
    samples = Samples()
    for item in dataclass_fields(Samples):
        if item.name not in payload:
            raise ValueError(f"PASS-1 cache field missing: {item.name}")
        value = payload[item.name]
        if item.name == "hist":
            value = [np.asarray(row, dtype=np.float32).reshape(-1) for row in (value or [])]
        elif item.name in {"detector_failed"}:
            value = bool(value)
        elif item.name in {"detector_error_count", "detector_consecutive_errors"}:
            value = max(0, int(value or 0))
        elif item.name == "tracking_summary":
            value = value if isinstance(value, dict) else {}
        elif not isinstance(value, list):
            raise ValueError(f"PASS-1 cache field has invalid type: {item.name}")
        setattr(samples, item.name, value)
    if len(samples.t) < 2:
        raise ValueError("PASS-1 cache sample series is incomplete")
    aligned_fields = ("sharp", "bright", "contrast", "edge", "dx", "dy", "resp", "resid",
                      "hist", "green_fraction", "blue_fraction")
    for name in aligned_fields:
        if len(getattr(samples, name)) != len(samples.t):
            raise ValueError(f"PASS-1 cache sample series is misaligned: {name}")
    return samples


def _estimate_global_scale(prev_gray_u8, gray_u8, cv2) -> tuple[float, float]:
    """Estimate apparent scene scale from robust feature tracks (not metric distance)."""
    try:
        p0 = cv2.goodFeaturesToTrack(prev_gray_u8, maxCorners=220, qualityLevel=0.012,
                                     minDistance=7, blockSize=7, useHarrisDetector=False)
        if p0 is None or len(p0) < 18:
            return 0.0, 0.0
        p1, status, _ = cv2.calcOpticalFlowPyrLK(
            prev_gray_u8, gray_u8, p0, None, winSize=(21, 21), maxLevel=3,
            criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 25, 0.01))
        if p1 is None or status is None:
            return 0.0, 0.0
        keep = status.reshape(-1).astype(bool)
        src, dst = p0.reshape(-1, 2)[keep], p1.reshape(-1, 2)[keep]
        if len(src) < 14:
            return 0.0, 0.0
        matrix, inliers = cv2.estimateAffinePartial2D(
            src, dst, method=cv2.RANSAC, ransacReprojThreshold=2.5,
            maxIters=180, confidence=0.99, refineIters=8)
        if matrix is None or inliers is None:
            return 0.0, 0.0
        scale = float(np.sqrt(max(1e-9, abs(float(np.linalg.det(matrix[:, :2].astype(float)))))))
        confidence = float(np.asarray(inliers).reshape(-1).mean()) * min(1.0, len(src) / 60.0)
        if not (0.82 <= scale <= 1.22) or confidence < 0.18:
            return 0.0, confidence
        return float(np.log(scale)), float(np.clip(confidence, 0.0, 1.0))
    except Exception:
        return 0.0, 0.0


def _segment_scale_metrics(samples: Samples, start_index: int, end_index: int, duration: float,
                           threshold_ratio: float = 0.90) -> dict:
    values = np.asarray(samples.scale_log[start_index:end_index], dtype=float)
    conf = np.asarray(samples.scale_confidence[start_index:end_index], dtype=float)
    if len(values) != len(conf) or not len(values):
        return {"scale_ratio": None, "change_pct": None, "confidence": 0.0,
                "negative_fraction": 0.0, "motion": "unknown", "retreating": False}
    valid = conf >= 0.22
    if int(valid.sum()) < max(3, int(np.ceil(len(values) * 0.30))):
        return {"scale_ratio": None, "change_pct": None, "confidence": round(float(conf.mean()), 3),
                "negative_fraction": 0.0, "motion": "unknown", "retreating": False}
    v, c = values[valid], conf[valid]
    ratio = float(np.exp(np.clip(float(np.sum(v)), -1.0, 1.0)))
    negative_fraction = float(np.mean(v < -0.0015))
    positive_fraction = float(np.mean(v > 0.0015))
    mean_conf = float(np.mean(c))
    retreating = bool(ratio <= threshold_ratio and negative_fraction >= 0.70 and mean_conf >= 0.34)
    approaching = bool(ratio >= 1.0 / threshold_ratio and positive_fraction >= 0.70 and mean_conf >= 0.34)
    return {"scale_ratio": round(ratio, 4), "change_pct": round((ratio - 1.0) * 100, 2),
            "confidence": round(mean_conf, 3), "negative_fraction": round(negative_fraction, 3),
            "motion": "retreating" if retreating else "approaching" if approaching else "stable_or_lateral",
            "retreating": retreating, "duration_seconds": round(float(duration), 3)}


def extract_features(frames, detector: Detector, detector_every: float,
                     progress: Callable[[float], None] | None, duration: float,
                     should_stop: Callable[[], bool] | None,
                     analysis_width: int = 480, video_path: str | None = None) -> Samples:
    import cv2
    s = Samples()
    prev_gray = None
    prev_gray_u8 = None
    win = None
    last_det = -1e9
    last_box_bucket = -1
    from .transport.priority_tracking import SampledTracker
    sample_tracker = SampledTracker()
    for t, frame in frames:
        if should_stop and should_stop():
            raise InterruptedError("Analisis dihentikan")
        # Keep source resolution for YOLO tile slicing, but calculate global
        # motion/quality features on a bounded analysis frame to control RAM/CPU.
        source_frame = frame
        frame_h, frame_w = frame.shape[:2]
        if analysis_width > 0 and frame_w > analysis_width:
            analysis_frame = cv2.resize(frame, (analysis_width, max(2, int(frame_h * analysis_width / frame_w))),
                                        interpolation=cv2.INTER_AREA)
        else:
            analysis_frame = frame
        gray = cv2.cvtColor(analysis_frame, cv2.COLOR_BGR2GRAY)
        g = gray.astype(np.float32)
        if win is None:
            win = cv2.createHanningWindow(gray.shape[::-1], cv2.CV_32F)
        s.t.append(float(t))
        s.sharp.append(float(cv2.Laplacian(gray, cv2.CV_64F).var()))
        s.bright.append(float(g.mean() / 255.0))
        s.contrast.append(float(g.std() / 128.0))
        s.edge.append(float((cv2.Canny(gray, 80, 160) > 0).mean()))
        if prev_gray_u8 is not None:
            scale_log, scale_conf = _estimate_global_scale(prev_gray_u8, gray, cv2)
        else:
            scale_log, scale_conf = 0.0, 0.0
        s.scale_log.append(float(scale_log)); s.scale_confidence.append(float(scale_conf))
        # Global scene histogram is a low-resolution feature, not an object detector.
        # Compute it from the same bounded frame used by motion/scene features; keep
        # source_frame untouched for full-resolution detector tiles.
        scene_hsv = cv2.cvtColor(analysis_frame, cv2.COLOR_BGR2HSV)
        h = cv2.calcHist([scene_hsv], [0, 1], None, [16, 8], [0, 180, 0, 256]).flatten()
        green_mask = ((scene_hsv[:, :, 0] >= 28) & (scene_hsv[:, :, 0] <= 92)
                      & (scene_hsv[:, :, 1] >= 42) & (scene_hsv[:, :, 2] >= 28))
        blue_mask = ((scene_hsv[:, :, 0] >= 88) & (scene_hsv[:, :, 0] <= 136)
                     & (scene_hsv[:, :, 1] >= 40) & (scene_hsv[:, :, 2] >= 70))
        s.green_fraction.append(float(green_mask.mean()))
        s.blue_fraction.append(float(blue_mask.mean()))
        h = h / (h.sum() + 1e-9)
        s.hist.append(h.astype(np.float32))
        if prev_gray is not None:
            (dx, dy), resp = cv2.phaseCorrelate(prev_gray, g, win)
            s.dx.append(float(dx))
            s.dy.append(float(dy))
            s.resp.append(float(resp))
            m = np.float32([[1, 0, dx], [0, 1, dy]])
            warped = cv2.warpAffine(prev_gray, m, gray.shape[::-1])
            diff = np.abs(warped - g)
            bh, bw = int(abs(dy)) + 2, int(abs(dx)) + 2
            core = diff[bh:-bh or None, bw:-bw or None] if diff.shape[0] > 2 * bh and diff.shape[1] > 2 * bw else diff
            s.resid.append(float((core > 25).mean()))
        else:
            s.dx.append(0.0)
            s.dy.append(0.0)
            s.resp.append(1.0)
            s.resid.append(0.0)
        prev_gray = g
        prev_gray_u8 = gray.copy()
        if detector.available and not s.detector_failed and t - last_det >= detector_every:
            last_det = t
            try:
                regions = None
                if hasattr(detector, "detect_regions"):
                    if video_path:
                        from .shared_ai.pipeline import build_frame_evidence
                        frame_evidence = build_frame_evidence(
                            source_frame, video_path=video_path,
                            timestamp_ms=int(round(float(t) * 1000.0)),
                            detector=detector, consumer="ai_trimmer", detection_only=True,
                            detection_mode="coarse",
                        )
                        regions = frame_evidence["detection"]["detections"]
                    else:
                        regions = detect_regions_shared(
                            detector, source_frame, timestamp_ms=int(round(float(t) * 1000.0)),
                            inference_mode="coarse",
                        )
                    # Copy shared detections before adding session-local IDs.
                    regions = [dict(r) for r in regions]
                    try:
                        queue_evidence = sample_tracker.update(source_frame, float(t), regions, detector)
                        s.tracking_summary = sample_tracker.summary()
                    except Exception:
                        queue_evidence = None
                        s.tracking_summary = {"scope":"tracking_unavailable"}
                    # Persist empty inference samples too: the player uses them as
                    # negative temporal evidence so old boxes disappear promptly.
                    if isinstance(regions, list) and len(s.detection_snapshots) < 1200:
                        overlay_regions = _road_overlay_detections(regions, limit=500, include_candidates=True)
                        s.detection_snapshots.append({
                            "time": round(float(t), 3), "pass": 1, "model": str(getattr(detector, "name", "YOLO/ONNX")),
                            "frame_width": int(frame_w), "frame_height": int(frame_h),
                            "queue_visual_evidence": queue_evidence,
                            "raw_detection_count": len(regions), "display_detection_count": len(overlay_regions),
                            "detections": [{"class_id": int(x.get("class_id", -1)),
                                            "label": str(x.get("label") or "object")[:48],
                                            "confidence": round(float(x.get("confidence") or 0), 4),
                                            "track_id": x.get("track_id"),
                                            "classification_candidate": x.get("classification_candidate", False),
                                            "alternative_classes": x.get("alternative_classes", []),
                                            "box": [round(float(v), 6) for v in (x.get("box") or [])[:4]]}
                                           for x in overlay_regions]
                        })
                    obstacle_regions = [x for x in regions if any(w in str(x.get("label", "")).lower()
                                         for w in ("tree", "vegetation", "plant", "building", "house", "roof",
                                                   "bridge", "pole", "wire", "cable", "tower", "wall", "billboard",
                                                   "crane", "smoke", "fog", "bird"))]
                    # Raster union prevents overlapping boxes from inflating obstruction area.
                    obstruction_mask = np.zeros((36, 64), dtype=np.uint8)
                    obstacle_types = set()
                    for r in obstacle_regions:
                        box = r.get("box") or []
                        if len(box) != 4:
                            continue
                        x1, y1, x2, y2 = box
                        label = str(r.get("label", "unknown")).lower()
                        area = max(0.0, x2-x1) * max(0.0, y2-y1)
                        if "bird" in label and area < 0.008:
                            continue
                        xa=int(np.clip(x1, 0, 1) * 63); xb=int(np.clip(x2, 0, 1) * 63)
                        ya=int(np.clip(y1, 0, 1) * 35); yb=int(np.clip(y2, 0, 1) * 35)
                        cv2.rectangle(obstruction_mask, (min(xa, xb), min(ya, yb)),
                                      (max(xa, xb), max(yb, ya)), 1, -1)
                        obstacle_types.add(label)
                    obstruct = float(obstruction_mask.mean())
                    s.obstruction_t.append(float(t)); s.obstruction_fraction.append(obstruct)
                    s.obstruction_types.append(sorted(obstacle_types))
                    dets=[(int(x.get("class_id",-1)),float(x.get("confidence",0))) for x in regions if not x.get("classification_candidate")]
                else:
                    dets = detector.detect(frame)
                s.obj_t.append(float(t))
                vehicle_ids = getattr(detector, "vehicle_class_ids", VEHICLE_IDS)
                person_ids = getattr(detector, "person_class_ids", {0})
                s.obj_vehicle.append(sum(1 for c, _ in dets if c in vehicle_ids))
                s.obj_person.append(sum(1 for c, _ in dets if c in person_ids))
                labels_by_id = getattr(detector, "class_names_by_id", None) or getattr(detector, "class_names", {}) or {}
                if not isinstance(labels_by_id, dict): labels_by_id = dict(enumerate(labels_by_id))
                scene_counts = {"vehicle": 0, "person": 0, "boat": 0, "ship": 0, "train": 0, "airplane": 0, "bus": 0}
                tracked_rows = [row for row in (regions or []) if row.get("track_id") is not None
                                and float(row.get("confidence", 0)) >= 0.20]
                tracked_vehicle_rows = [row for row in tracked_rows if (
                    int(row.get("class_id", -1)) in getattr(detector, "vehicle_class_ids", VEHICLE_IDS)
                    or any(term in str(row.get("label", "")).casefold() for term in
                           ("car", "vehicle", "motorcycle", "motorbike", "bicycle", "truck", "van", "bus")))]
                tracked_speeds = [float(row["track_speed_px_norm"]) for row in tracked_vehicle_rows
                                  if row.get("track_speed_px_norm") is not None]
                scene_counts["tracking_available"] = bool(tracked_vehicle_rows)
                scene_counts["stationary_vehicle_fraction"] = (sum(speed < 0.006 for speed in tracked_speeds) / len(tracked_speeds)
                                                                  if tracked_speeds else None)
                scene_counts["moving_vehicle_fraction"] = (sum(speed >= 0.006 for speed in tracked_speeds) / len(tracked_speeds)
                                                              if tracked_speeds else None)
                scene_counts["queue_alignment_score"] = None
                scene_counts["tracked_vehicle_count"] = len(tracked_vehicle_rows)
                target_coverage_mask = np.zeros((36, 64), dtype=np.uint8)
                target_ids = set(vehicle_ids) | set(person_ids) | set(getattr(detector, "transport_class_ids", TRANSPORT_IDS)) | {4, 5, 6, 8}
                target_terms = ("car", "vehicle", "motorcycle", "motorbike", "bicycle", "truck", "van",
                                "bus", "person", "pedestrian", "human", "boat", "ship", "vessel",
                                "train", "locomotive", "airplane", "aeroplane", "plane")
                for class_id, confidence in dets:
                    if float(confidence) < 0.20:
                        continue
                    label = str(labels_by_id.get(int(class_id), COCO_RELEVANT.get(int(class_id), ""))).casefold()
                    if int(class_id) in vehicle_ids or any(x in label for x in ("car", "vehicle", "motorcycle", "motorbike", "bicycle", "truck", "van")):
                        scene_counts["vehicle"] += 1
                    if int(class_id) in person_ids or any(x in label for x in ("person", "pedestrian", "human")):
                        scene_counts["person"] += 1
                    if "boat" in label or "vessel" in label or (int(class_id) == 8 and "ship" not in label):
                        scene_counts["boat"] += 1
                    if "ship" in label:
                        scene_counts["ship"] += 1
                    if int(class_id) == 6 or "train" in label or "locomotive" in label:
                        scene_counts["train"] += 1
                    if int(class_id) == 4 or any(x in label for x in ("airplane", "aeroplane", "plane")):
                        scene_counts["airplane"] += 1
                    if int(class_id) == 5 or "bus" in label:
                        scene_counts["bus"] += 1
                # Count target-object pixel coverage, not just object presence. This helps
                # prevent a tiny distant vehicle inside a dominant mountain/tree view from
                # making the entire candidate look like a road-monitoring scene.
                if regions is not None:
                    for region in regions:
                        class_id = int(region.get("class_id", -1))
                        confidence = float(region.get("confidence", 0.0))
                        label = str(region.get("label", labels_by_id.get(class_id, COCO_RELEVANT.get(class_id, "")))).casefold()
                        if confidence < 0.20 or not (class_id in target_ids or any(term in label for term in target_terms)):
                            continue
                        box = region.get("box") or []
                        if len(box) != 4:
                            continue
                        x1, y1, x2, y2 = [float(v) for v in box]
                        xa, xb = int(np.clip(x1, 0, 1) * 63), int(np.clip(x2, 0, 1) * 63)
                        ya, yb = int(np.clip(y1, 0, 1) * 35), int(np.clip(y2, 0, 1) * 35)
                        cv2.rectangle(target_coverage_mask, (min(xa, xb), min(ya, yb)),
                                      (max(xa, xb), max(yb, ya)), 1, -1)
                    scene_counts["target_coverage"] = float(target_coverage_mask.mean())
                s.obj_scene.append(scene_counts)
                s.detector_consecutive_errors = 0
            except Exception as exc:  # detector rusak tidak boleh menggagalkan analisis seluruh video
                s.detector_error_count += 1
                s.detector_consecutive_errors += 1
                s.detector_failed = s.detector_consecutive_errors >= 3
                warning = f"Detektor {getattr(detector, 'name', 'YOLO/ONNX')} gagal pada {t:.1f}s; " + ("3 kegagalan berurutan; fallback OpenCV: " if s.detector_failed else "sampel berikutnya dicoba kembali: ") + str(exc)[:180]
                s.warnings.append(warning)
                log.warning(warning)
        if progress and duration:
            progress(min(1.0, t / duration))
    return s


# ====================================================================== utilitas
def _smooth(x: np.ndarray, k: int) -> np.ndarray:
    if len(x) == 0 or k <= 1:
        return x
    k = min(k, len(x))
    kernel = np.ones(k) / k
    pad = k // 2
    xp = np.pad(x, (pad, k - 1 - pad), mode="edge")
    return np.convolve(xp, kernel, mode="valid")


def _rank(x: np.ndarray) -> np.ndarray:
    """Normalisasi peringkat persentil 0..1 (tahan terhadap outlier)."""
    if len(x) == 0:
        return x
    order = x.argsort().argsort().astype(float)
    return order / max(1, len(x) - 1)


def _robust01(x: np.ndarray) -> np.ndarray:
    if len(x) == 0:
        return x
    lo, hi = np.percentile(x, 5), np.percentile(x, 95)
    if hi - lo < 1e-9:
        return np.full_like(x, 0.5, dtype=float)
    return np.clip((x - lo) / (hi - lo), 0, 1)


def _resample_feature_vector(values, length: int) -> np.ndarray:
    """Normalize legacy feature vectors of different lengths before comparison."""
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if length <= 0:
        return np.zeros(0, dtype=np.float64)
    if arr.size == 0:
        return np.zeros(length, dtype=np.float64)
    arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    if arr.size != length:
        src = np.linspace(0.0, 1.0, num=arr.size, endpoint=True)
        dst = np.linspace(0.0, 1.0, num=length, endpoint=True)
        arr = np.interp(dst, src, arr)
    return np.clip(arr, 0.0, None)


def _histogram_matrix(histograms, expected_rows: int | None = None) -> np.ndarray:
    """Build a finite matrix from legacy histograms with mixed feature sizes."""
    rows = [np.asarray(value, dtype=np.float64).reshape(-1) for value in (histograms or [])]
    if not rows:
        return np.zeros((0, 0), dtype=np.float64)
    target = max((row.size for row in rows), default=0)
    if target <= 0:
        return np.zeros((len(rows), 0), dtype=np.float64)
    matrix = np.stack([_resample_feature_vector(row, target) for row in rows])
    matrix /= np.maximum(matrix.sum(axis=1, keepdims=True), 1e-12)
    if expected_rows is not None and matrix.shape[0] != expected_rows:
        if matrix.shape[0] > expected_rows:
            matrix = matrix[:expected_rows]
        elif matrix.shape[0] > 0:
            matrix = np.concatenate((matrix, np.repeat(matrix[-1:, :], expected_rows - matrix.shape[0], axis=0)), axis=0)
    return matrix


def hist_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Kemiripan histogram; aman untuk feature vector legacy beda dimensi."""
    aa = np.asarray(a, dtype=np.float64).reshape(-1)
    bb = np.asarray(b, dtype=np.float64).reshape(-1)
    target = max(int(aa.size), int(bb.size), 1)
    aa = _resample_feature_vector(aa, target)
    bb = _resample_feature_vector(bb, target)
    aa /= float(aa.sum() + 1e-12)
    bb /= float(bb.sum() + 1e-12)
    bc = float(np.sum(np.sqrt(aa * bb)))
    return max(0.0, min(1.0, bc))


# ====================================================================== putar balik
def detect_turnaround(s: Samples, sample_fps: float) -> dict:
    """Cari waktu putar balik utama memakai kemiripan cermin + pembalikan gerak."""
    n = len(s.t)
    result = {"found": False, "time": None, "index": None, "confidence": 0.0,
              "mirror_score": None, "motion_reversal": False, "method": "mirror+motion"}
    if n < max(12, int(8 * sample_fps)):
        result["note"] = "Video terlalu pendek untuk deteksi putar balik."
        return result
    # Old analysis records may contain histograms produced by different feature
    # versions (e.g. 163 vs 76 bins). Resample them to a common vector size.
    histogram_matrix = _histogram_matrix(s.hist, expected_rows=n)
    if histogram_matrix.size == 0:
        result["note"] = "Histogram visual tidak tersedia."
        return result
    H = np.sqrt(histogram_matrix)  # sim = dot product (Bhattacharyya coefficient)
    lo, hi = int(n * 0.2), int(n * 0.9)
    scores = np.full(n, np.nan)
    for c in range(lo, hi):
        K = min(c, n - 1 - c)
        if K < 4:
            continue
        ks = np.arange(max(2, K // 4), K + 1, max(1, K // 40))
        mirror = np.einsum("ij,ij->i", H[c - ks], H[c + ks]).mean()
        # pembanding: pasangan berjarak sama tetapi searah waktu (tidak cermin)
        back = np.clip(c - 2 * ks, 0, n - 1)
        baseline = 0.5 * (np.einsum("ij,ij->i", H[back], H[c - ks]).mean() +
                          np.einsum("ij,ij->i", H[c + ks], H[np.clip(c + 2 * ks, 0, n - 1)]).mean())
        scores[c] = mirror - baseline * 0.5
    valid = ~np.isnan(scores)
    if not valid.any():
        return result
    sm = scores.copy()
    sm[valid] = _smooth(scores[valid], max(3, int(sample_fps * 3)))
    c = int(np.nanargmax(sm))
    best = float(sm[c])
    med = float(np.nanmedian(sm))
    spread = float(np.nanstd(sm)) + 1e-6
    z = (best - med) / spread

    # pembalikan arah gerak kamera
    v = np.stack([np.array(s.dx), np.array(s.dy)], axis=1)
    vs = np.stack([_smooth(v[:, 0], int(sample_fps * 4) or 1), _smooth(v[:, 1], int(sample_fps * 4) or 1)], 1)
    before = vs[max(0, c - int(15 * sample_fps)):c].mean(axis=0) if c > 2 else np.zeros(2)
    after = vs[c:min(n, c + int(15 * sample_fps))].mean(axis=0)
    nb, na = np.linalg.norm(before), np.linalg.norm(after)
    cosine = float(np.dot(before, after)) / (nb * na + 1e-9)
    # A genuine route reversal should preserve a meaningful share of camera motion
    # on both sides. This rejects apparent reversals caused by synthetic texture drift,
    # compression noise or a brief shake in a short clip.
    speed_balance = min(nb, na) / max(nb, na, 1e-9)
    reversal = bool(nb > 0.5 and na > 0.5 and cosine < -0.45 and speed_balance >= 0.45)

    conf = 1 / (1 + math.exp(-(z - 2.0)))  # z-score 2 -> 0.5
    if reversal:
        conf = min(1.0, conf + 0.25)
    # Histogram similarity alone can spike on repetitive one-way scenery. A turnaround
    # needs a measured motion reversal, or an exceptionally strong mirror match plus z-score.
    found = bool((reversal and conf >= 0.35) or (best >= 0.25 and z >= 3.0))
    result.update({"found": found, "time": float(s.t[c]) if found else None, "index": c if found else None,
                   "confidence": round(float(conf), 3), "mirror_score": round(best, 4),
                   "zscore": round(float(z), 2), "motion_reversal": reversal})
    return result


def motion_reversals(s: Samples, sample_fps: float, i0: int, i1: int) -> list[float]:
    """Waktu-waktu pembalikan arah gerak kamera dalam rentang indeks (untuk putar balik sekunder)."""
    if i1 - i0 < int(6 * sample_fps):
        return []
    v = np.stack([np.array(s.dx[i0:i1]), np.array(s.dy[i0:i1])], 1)
    k = max(3, int(sample_fps * 3))
    vs = np.stack([_smooth(v[:, 0], k), _smooth(v[:, 1], k)], 1)
    dom = vs[: max(2, len(vs) // 3)].mean(axis=0)
    if np.linalg.norm(dom) < 0.3:
        return []
    proj = vs @ (dom / np.linalg.norm(dom))
    out = []
    for i in range(1, len(proj)):
        if proj[i - 1] > 0.2 and proj[i] <= -0.2:
            out.append(float(s.t[i0 + i]))
    return out


# ====================================================================== zona titik
def scene_change_curve(s: Samples) -> np.ndarray:
    H = np.sqrt(_histogram_matrix(s.hist, expected_rows=len(s.t)))
    if len(H) < 2:
        return np.zeros(len(s.t), dtype=np.float64)
    sim = np.einsum("ij,ij->i", H[1:], H[:-1])
    d = np.concatenate([[0.0], 1 - sim])
    return _smooth(d, 3)


def split_leg(t0: float, t1: float, leg: list[str], pmap: dict, s: Samples,
              change: np.ndarray, times: np.ndarray) -> list[dict]:
    """Bagi rentang waktu satu arah perjalanan menjadi zona titik berurutan."""
    weights = np.array([pmap[c].get("zone_weight", 1.0) for c in leg], float)
    span = t1 - t0
    cum = np.concatenate([[0], np.cumsum(weights) / weights.sum()])
    nominal = [t0 + span * c for c in cum]
    bounds = list(nominal)
    for i in range(1, len(bounds) - 1):
        # batas boleh bergeser ke perubahan adegan terdekat, tetapi tiap zona
        # minimal mempertahankan 80% panjang nominalnya
        tol = min(span * 0.12, 0.2 * (nominal[i] - nominal[i - 1]), 0.2 * (nominal[i + 1] - nominal[i]))
        lo, hi = nominal[i] - tol, nominal[i] + tol
        mask = (times >= max(lo, bounds[i - 1] + 1)) & (times <= hi)
        if mask.any():
            idx = np.where(mask)[0]
            j = idx[int(np.argmax(change[idx]))]
            if change[j] > np.percentile(change, 75):
                bounds[i] = float(times[j])
    zones = []
    for i, code in enumerate(leg):
        point = pmap[code]
        zones.append({"point_code": code, "point_name": point.get("name", code),
                      "point_description": point.get("description", ""),
                      "target_cues": point.get("target_cues", []),
                      "exclude_cues": point.get("exclude_cues", []),
                      "start": round(float(bounds[i]), 3), "end": round(float(bounds[i + 1]), 3)})
    return zones


def _snap_to_source_frame(seconds: float, fps: float) -> float:
    if fps and 0 < fps < 240:
        return round(round(float(seconds) * fps) / fps, 6)
    return round(float(seconds), 6)


def _refine_candidate_bounds(start_idx: int, end_idx: int, zone_start_idx: int, zone_end_idx: int,
                             quality: np.ndarray, stability: np.ndarray,
                             motion_smoothness: np.ndarray, sharpness: np.ndarray,
                             sample_fps: float, minimum_seconds: float,
                             safe_mask: np.ndarray | None = None) -> tuple[int, int]:
    """Geser batas kandidat ke frame sampel yang lebih tenang/tajam di sekitarnya.

    Rentang pencarian dibatasi agar AI tidak mengubah isi kandidat secara drastis.
    Pemotongan akhir tetap di-snap ke frame sumber asli saat disimpan/ekspor.
    """
    if end_idx - start_idx < 2:
        return start_idx, end_idx
    radius = max(1, int(round(0.75 * max(sample_fps, 1.0))))
    boundary = np.clip(0.36 * quality + 0.26 * stability +
                       0.26 * motion_smoothness + 0.12 * sharpness, 0, 1)
    min_samples = max(2, int(math.ceil(minimum_seconds * sample_fps)))

    s_lo = max(zone_start_idx, start_idx - radius)
    s_hi = min(end_idx - min_samples, start_idx + radius)
    best_start = start_idx
    if s_hi >= s_lo:
        candidates = np.arange(s_lo, s_hi + 1)
        penalty = np.abs(candidates - start_idx) / max(radius, 1)
        scores = boundary[candidates] - 0.035 * penalty
        best_start = int(candidates[int(np.argmax(scores))])

    e_lo = max(best_start + min_samples, end_idx - radius)
    e_hi = min(zone_end_idx, end_idx + radius)
    best_end = end_idx
    if e_hi >= e_lo:
        candidates = np.arange(e_lo, e_hi + 1)
        sample_indices = np.clip(candidates - 1, 0, len(boundary) - 1)
        penalty = np.abs(candidates - end_idx) / max(radius, 1)
        scores = boundary[sample_indices] - 0.035 * penalty
        best_end = int(candidates[int(np.argmax(scores))])
    if best_end - best_start < min_samples:
        return start_idx, end_idx
    if safe_mask is not None:
        safe = np.asarray(safe_mask, dtype=bool)
        if not safe[start_idx:end_idx].all() or not safe[best_start:best_end].all():
            return start_idx, end_idx
    return best_start, best_end


# ====================================================================== analisis utama
@dataclass
class AnalysisInput:
    video_id: int
    path: str
    duration: float
    template: dict
    route: dict
    trip_mode: str
    point_mapping: list[str] | None = None
    direction_override: str | None = None
    # Keep settings in its historical positional slot for backward compatibility.
    settings: dict = field(default_factory=dict)
    location_name: str | None = None
    source_fps: float = 30.0


def _select_focused_candidates(candidates: list[dict], limit: int = 10) -> list[tuple[int, dict]]:
    """Select focused candidates with point/direction diversity before score fill."""
    def score(row):
        candidate = row[1]
        return (
            0.30 * float(candidate.get("quality_score") or 0)
            + 0.20 * float(candidate.get("stability_score") or 0)
            + 0.18 * float(candidate.get("motion_smoothness_score") or 0)
            + 0.17 * float(candidate.get("relevance_score") or 0)
            + 0.15 * float(candidate.get("temporal_continuity_score") or 0)
        )
    groups = {}
    for index, candidate in enumerate(candidates):
        if not isinstance(candidate, dict):
            continue
        key = (str(candidate.get("point_code") or "?"),
               str(candidate.get("direction") or "?"))
        groups.setdefault(key, []).append((index, candidate))
    for group in groups.values():
        group.sort(key=score, reverse=True)
    keys = sorted(groups, key=lambda key: score(groups[key][0]), reverse=True)
    selected = []
    depth = 0
    cap = max(1, min(10, int(limit or 10)))
    while len(selected) < cap:
        added = False
        for key in keys:
            if depth < len(groups[key]):
                selected.append(groups[key][depth])
                added = True
                if len(selected) >= cap:
                    break
        if not added:
            break
        depth += 1
    selected.sort(key=lambda row: float(row[1].get("start") or 0.0))
    return selected


def _focused_detection_pass(path: str, candidates: list[dict], detector: Detector,
                            should_stop: Callable[[], bool] | None,
                            progress: Callable[[float, str], None] | None = None,
                            *, max_candidates: int = 10, samples_per_candidate: int = 3) -> dict:
    """Run model-backed object detection on a small, time-ordered candidate pool.

    OpenCV-only visual metrics are already present in PASS 1 and are not repeated.
    """
    detector_ready = bool(getattr(detector, "available", False) and hasattr(detector, "detect_regions"))
    if not detector_ready:
        # Do not spend dozens of random disk seeks on OpenCV-only thumbnail metrics.
        # PASS 1 already contains these inexpensive visual signals; PASS 2 is reserved
        # for genuine model-backed region detections only.
        return {"status": "skipped_no_detector", "frames_reviewed": 0, "snapshots": [],
                "candidate_ranges_reviewed": 0, "model": "not_available",
                "reason": "Detector objek belum aktif; pemeriksaan fokus dilewati agar tidak menghambat audit temporal."}
    try:
        import cv2
        import numpy as np
        from .video_service import open_capture
    except Exception as exc:
        return {"status": "runtime_error", "frames_reviewed": 0, "snapshots": [], "reason": str(exc)[:240]}
    # The same hard cap applies to CPU and GPU. Hardware affects execution speed,
    # not the amount of mandatory candidate evidence.
    ranked = _select_focused_candidates(candidates, max_candidates)
    if not ranked:
        return {"status": "empty_candidate_pool", "frames_reviewed": 0, "snapshots": [],
                "reason": "Belum ada rentang kandidat yang dapat diperiksa."}
    cap = open_capture(path)
    if not cap.isOpened():
        cap.release()
        return {"status": "video_open_failed", "frames_reviewed": 0, "snapshots": [],
                "reason": "Video tidak dapat dibuka kembali untuk pemeriksaan fokus."}
    snapshots: list[dict] = []
    frames_reviewed = 0
    per_candidate: dict[int, dict] = {}
    try:
        sample_fractions = focused_sample_fractions(samples_per_candidate)
        total_base = len(ranked) * len(sample_fractions)
        total_refinement = sum(2 for _idx, row in ranked if candidate_needs_refinement(row)[0])
        total = total_base + total_refinement
        refinement_frames = 0
        for candidate_rank, (original_index, candidate) in enumerate(ranked):
            if should_stop and should_stop():
                raise InterruptedError("Analisis dihentikan")
            start = max(0.0, float(candidate.get("start") or 0))
            end = max(start, float(candidate.get("end") or start))
            span = end - start
            if span < 0.5:
                continue
            candidate_snaps = []
            needs_refinement, refinement_reason = candidate_needs_refinement(candidate)
            candidate_fractions = list(sample_fractions)
            if needs_refinement:
                # Bounded tolerance: at most two additional temporal checks, only
                # for candidates with explicit uncertainty signals.
                candidate_fractions.extend((0.33, 0.67))
                candidate["focused_refinement"] = {
                    "requested": True, "max_extra_samples": 2,
                    "reason": refinement_reason,
                }
            else:
                candidate["focused_refinement"] = {"requested": False, "extra_samples": 0}
            for within in candidate_fractions:
                if should_stop and should_stop():
                    raise InterruptedError("Analisis dihentikan")
                timestamp = start + span * within
                from .shared_ai.frame_broker import read_frame_shared
                frame = read_frame_shared(
                    cap, path, int(round(timestamp * 1000.0))
                )
                frames_reviewed += 1
                if frame is None or not frame.size:
                    continue
                h, w = frame.shape[:2]
                visual_metrics = None
                if detector_ready:
                    from .shared_ai.pipeline import build_frame_evidence
                    shared_frame_evidence = build_frame_evidence(
                        frame, video_path=path, timestamp_ms=int(round(timestamp * 1000.0)),
                        detector=detector, consumer="ai_trimmer", detection_only=True,
                    )
                    regions = shared_frame_evidence["detection"]["detections"]
                    from .shared_ai.canonical_vehicle_taxonomy import normalize_class_label, class_group
                    dets = [{"class_id": int(item.get("class_id", -1)),
                             "label": str(item.get("label") or "object")[:48],
                             "raw_label": str(item.get("label") or "object")[:48],
                             "canonical_class": normalize_class_label(item.get("label")),
                             "class_group": class_group(item.get("label")),
                             "confidence": round(float(item.get("confidence") or 0), 4),
                             "classification_candidate": item.get("classification_candidate", False),
                             "alternative_classes": item.get("alternative_classes", []),
                             "box": [round(float(value), 6) for value in (item.get("box") or [])[:4]]}
                            for item in _road_overlay_detections(regions, limit=500, include_candidates=True)]
                    model_label = str(getattr(detector, "name", "YOLO/ONNX"))
                else:
                    # PASS 2 must still review the candidate ranges when the
                    # optional object detector is offline. This is explicitly
                    # OpenCV technical evidence, never represented as detections.
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
                    edges = cv2.Canny(gray, 70, 150)
                    visual_metrics = {
                        "laplacian_variance": round(lap_var, 3),
                        "edge_density": round(float(np.count_nonzero(edges)) / max(1, edges.size), 5),
                        "brightness_mean": round(float(gray.mean()) / 255.0, 5),
                        "contrast_std": round(float(gray.std()) / 128.0, 5),
                    }
                    dets = []
                    model_label = "OpenCV focused visual review · no object detector"
                snapshot = {"time": round(timestamp, 3), "pass": 2,
                            "sample_fraction": round(float(within), 4),
                            "sample_role": "base" if within in sample_fractions else "refinement",
                            "candidate_index": int(original_index),
                            "candidate_start": round(start, 3), "candidate_end": round(end, 3),
                            "model": model_label,
                            "frame_width": int(w), "frame_height": int(h), "detections": dets,
                            "display_detection_count": len(dets), "raw_detection_count": len(regions) if detector_ready else None}
                if visual_metrics is not None:
                    snapshot["visual_metrics"] = visual_metrics
                snapshots.append(snapshot); candidate_snaps.append(snapshot)
                if within not in sample_fractions:
                    refinement_frames += 1
                if progress:
                    progress(0.40 + 0.18 * min(1.0, frames_reviewed / max(1, total)),
                             f"PASS 2/8 · Pemeriksaan fokus {candidate_rank + 1}/{len(ranked)}")
            base_valid = sum(1 for snap in candidate_snaps if snap.get("sample_role") == "base")
            refinement_valid = sum(1 for snap in candidate_snaps if snap.get("sample_role") == "refinement")
            candidate["focused_detection_coverage"] = {
                "required_base_samples": 3,
                "base_samples_valid": base_valid,
                "refinement_requested": bool(needs_refinement),
                "refinement_samples_valid": refinement_valid,
                "status": ("complete" if base_valid == 3 and (not needs_refinement or refinement_valid == 2)
                           else "incomplete"),
                "auto_accept_allowed": bool(base_valid == 3 and (not needs_refinement or refinement_valid == 2)),
            }
            if not candidate["focused_detection_coverage"]["auto_accept_allowed"]:
                features = candidate.setdefault("features", {})
                if isinstance(features, dict):
                    features["auto_select_eligible"] = False
                    features["review_recommended"] = True
                candidate["focused_detection_incomplete"] = True
            all_detections = [d for snap in candidate_snaps for d in snap["detections"]]
            vehicle_terms = ("car", "vehicle", "motorcycle", "motorbike", "bicycle", "truck", "bus", "van")
            vehicle_dets = [d for d in all_detections if not d.get("classification_candidate") and any(term in d["label"].casefold() for term in vehicle_terms)]
            detector_evidence = (candidate.get("features") or {}).get("detector_scene_evidence") or {}
            stationary_value = detector_evidence.get("stationary_vehicle_fraction")
            mean_stationary = (float(stationary_value)
                               if detector_evidence.get("tracking_available") and stationary_value is not None
                               else None)
            mean_count = (len(vehicle_dets) / max(1, len(candidate_snaps))) if candidate_snaps else 0.0
            traffic = None
            traffic_confidence = 0.0
            evidence = []
            if vehicle_dets:
                evidence.append(f"rata-rata {mean_count:.1f} deteksi kendaraan/frame fokus")
                if mean_stationary is not None:
                    evidence.append(f"proporsi kendaraan relatif diam {mean_stationary:.0%}")
                # No reliable track IDs / camera-motion compensation are available in
                # this pipeline, so object count may suggest visual density only. It
                # must never be promoted to Lancar/Padat/Macet flow classification.
                if mean_count >= 4.0:
                    traffic, traffic_confidence = "Ramai", min(0.62, 0.38 + 0.04 * mean_count)
                else:
                    evidence.append("jumlah objek belum cukup untuk menyimpulkan kepadatan; kecepatan/aliran kendaraan tidak tervalidasi")
            if traffic:
                candidate["traffic_suggestion"] = traffic
                candidate["traffic_recommendation"] = {
                    "label": traffic, "confidence": round(traffic_confidence, 3),
                    "method": "YOLO/ONNX focused vehicle detections · visual density cue only",
                    "evidence": evidence, "scope": "visual_vehicle_density_not_traffic_flow",
                    "operator_confirmation_required": True}
            elif vehicle_dets:
                candidate["traffic_suggestion"] = None
                candidate["traffic_recommendation"] = {
                    "label": None, "status": "insufficient_evidence", "confidence": 0.0,
                    "method": "YOLO/ONNX focused vehicle detections · no validated speed/flow tracking",
                    "evidence": evidence, "scope": "visual_vehicle_density_not_traffic_flow",
                    "operator_confirmation_required": True}
            if candidate_snaps and detector_ready:
                candidate["focused_detection_summary"] = {
                    "frames_reviewed": len(candidate_snaps), "detections": len(all_detections),
                    "vehicle_detections": len(vehicle_dets), "model": getattr(detector, "name", "YOLO/ONNX")}
            elif candidate_snaps:
                metrics_rows = [row.get("visual_metrics") for row in candidate_snaps if row.get("visual_metrics")]
                if metrics_rows:
                    candidate["focused_visual_review"] = {
                        "frames_reviewed": len(metrics_rows), "model": "OpenCV",
                        "mean_laplacian_variance": round(float(np.mean([x["laplacian_variance"] for x in metrics_rows])), 3),
                        "mean_edge_density": round(float(np.mean([x["edge_density"] for x in metrics_rows])), 5),
                        "mean_brightness": round(float(np.mean([x["brightness_mean"] for x in metrics_rows])), 5),
                        "object_detection": "not_available_no_model", "semantic_identity": "not_inferred",
                    }
    finally:
        cap.release()
    return {"status": "done" if detector_ready else "fallback_cv_review",
            "frames_reviewed": frames_reviewed, "base_samples_per_candidate": len(sample_fractions),
            "max_candidates": 10, "max_base_samples": 30,
            "refinement_frames": refinement_frames,
            "candidate_ranges_reviewed": len(ranked),
            "snapshots": snapshots,
            "model": getattr(detector, "name", "YOLO/ONNX") if detector_ready else "OpenCV focused visual review",
            "object_detection_available": detector_ready,
            "reason": ("Maksimal 10 kandidat diperiksa pada 3 titik temporal; hingga 2 sampel tambahan hanya untuk kandidat dengan sinyal ketidakpastian."
                       if detector_ready else
                       "Detector objek belum tersedia; PASS 2 tidak mengarang bounding box dan hasil focused detection dinyatakan tidak tersedia.")}


def _build_zone_issue_mask(zone_bad_sample: np.ndarray, zone_relevance: np.ndarray,
                           threshold: float = 0.16) -> np.ndarray:
    """Combine aligned zone-local defect and relevance masks.

    ``zone_relevance`` is already sliced to the current zone by ``analyze_video``;
    it must not be sliced a second time using global frame indexes.
    """
    bad = np.asarray(zone_bad_sample, dtype=bool).reshape(-1)
    relevance = np.asarray(zone_relevance, dtype=float).reshape(-1)
    if bad.size != relevance.size:
        raise ValueError(
            "Panjang mask defect dan relevansi zona tidak sama "
            f"(defect={bad.size}, relevance={relevance.size})."
        )
    return bad | (relevance < float(threshold))


def _quality_issue_review_windows(issue_mask: np.ndarray, sample_fps: float,
                                  min_seconds: float, max_seconds: float,
                                  *, min_issue_seconds: float = 0.35) -> list[tuple[int, int]]:
    """Return bounded review windows around every sustained technical defect run.

    This is deliberately separate from the auto-pick mask: blur/obstruction/stutter
    intervals must remain browsable even when their quality score is very low.
    Returned indices are half-open relative to the supplied mask.
    """
    mask = np.asarray(issue_mask, dtype=bool).reshape(-1)
    if not len(mask):
        return []
    fps = max(0.1, float(sample_fps or 0.1))
    minimum = max(2, int(np.ceil(max(0.5, min_seconds) * fps)))
    maximum = max(minimum, int(np.floor(max(min_seconds, max_seconds) * fps)))
    min_run = max(1, int(np.ceil(min_issue_seconds * fps)))
    edges = np.diff(np.r_[False, mask, False].astype(np.int8))
    starts = np.flatnonzero(edges == 1).tolist()
    ends = np.flatnonzero(edges == -1).tolist()
    windows: list[list[int]] = []
    for start, end in zip(starts, ends):
        if end - start < min_run:
            continue
        # Never crop a long defect to a centered sample: split it later so every
        # blurred/obstructed frame remains represented in at least one review clip.
        span = max(minimum, end - start)
        center = (start + end) // 2
        a = max(0, center - span // 2)
        b = min(len(mask), a + span)
        a = max(0, b - span)
        if b - a >= 2:
            windows.append([a, b])
    # Merge overlapping issue windows so repeated focus hunting becomes one clip.
    merged: list[list[int]] = []
    for a, b in sorted(windows):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = min(len(mask), max(merged[-1][1], b))
        else:
            merged.append([a, b])
    # Split a very long merged section into editable pieces within max_seconds.
    result: list[tuple[int, int]] = []
    for a, b in merged:
        cursor = a
        while b - cursor > maximum:
            result.append((cursor, cursor + maximum))
            cursor += maximum
        if b - cursor >= 2:
            result.append((cursor, b))
    return result


def _build_auto_cut_safe_mask(bad_sample: np.ndarray, sample_fps: float, guard_seconds: float = 0.25) -> np.ndarray:
    """Fail-closed frame mask for automatic cuts; expand defects by a temporal guard."""
    bad = np.asarray(bad_sample, dtype=bool).reshape(-1)
    if not bad.size:
        return np.zeros(0, dtype=bool)
    radius = max(1, int(math.ceil(max(0.0, float(guard_seconds)) * max(0.1, float(sample_fps or 0.1)))) )
    expanded = bad.copy()
    bad_indices = np.flatnonzero(bad)
    for offset in range(1, radius + 1):
        left = bad_indices - offset
        right = bad_indices + offset
        expanded[left[left >= 0]] = True
        expanded[right[right < len(expanded)]] = True
    return ~expanded


def _build_template_area_confirmed_mask(times: np.ndarray, candidates: list[dict]) -> np.ndarray:
    """Allow filler frames only inside positively verified template transport areas."""
    timeline = np.asarray(times, dtype=float).reshape(-1)
    mask = np.zeros(len(timeline), dtype=bool)
    if not len(timeline):
        return mask
    for candidate in candidates:
        features = candidate.get("features") or {}
        fit = features.get("target_scene_fit") or {}
        try:
            fit_score = float(fit.get("score") or 0.0)
            start, end = float(candidate.get("start")), float(candidate.get("end"))
        except (TypeError, ValueError, OverflowError):
            continue
        area_confirmed = (
            features.get("area_validation") == "matched_by_local_vision"
            or (fit.get("state") == "matched_by_pretrained_scene" and fit_score >= 0.58)
            or (fit.get("state") == "matched_by_detector_temporal"
                and fit.get("detector_temporal_context_confirmed") is True and fit_score >= 0.62)
        )
        if (not area_confirmed or features.get("eligible") is not True
                or features.get("auto_select_eligible") is not True
                or features.get("area_gate_blocked") is True
                or candidate.get("template_area_required") is not True
                or not (candidate.get("target_cues") or features.get("target_cues"))
                or not np.isfinite(start) or not np.isfinite(end) or end <= start):
            continue
        first = max(0, int(np.searchsorted(timeline, start, side="left")))
        last = min(len(mask), int(np.searchsorted(timeline, end, side="right")))
        if last > first:
            mask[first:last] = True
    return mask


_AUTO_CUT_SOFT_QUALITY_FLAGS = {
    "AREA_NOT_VERIFIED",
}


def _summarize_drone_motion_audit(rows: list[dict], start: float, end: float, *,
                                  stationary_threshold_px_s: float = 0.45,
                                  stationary_limit_seconds: float = 3.0) -> dict:
    """Hard gate: reject drone footage with >=3.0 s of effectively static camera.

    Global phase correlation is measured on dense PASS-5 samples. The 3.0-second
    limit has no duration grace period. Every missing/low-confidence motion pair
    breaks a stationary run; insufficient evidence is review-only, never auto-cut.
    """
    # PASS-5 performs image-quality metrics on every native source frame, while
    # the expensive global phase-correlation check uses the retained adaptive
    # 2/3/5-FPS motion cadence. Ignore native-frame rows without a motion sample;
    # only an actual gap >1.25s makes the motion evidence incomplete.
    selected = sorted((r for r in rows if isinstance(r, dict)
                       and start - 0.05 <= float(r.get("time") or 0.0) <= end + 0.05
                       and r.get("camera_motion_px_s") is not None
                       and r.get("camera_motion_response") is not None),
                      key=lambda r: float(r.get("time") or 0.0))
    longest = current = observed = 0.0
    intervals = 0
    previous_time = None
    for row in selected:
        timestamp = float(row.get("time") or 0.0)
        if previous_time is None:
            previous_time = timestamp
            continue
        delta = timestamp - previous_time
        previous_time = timestamp
        try:
            rate = float(row.get("camera_motion_px_s"))
            response = float(row.get("camera_motion_response"))
            valid = math.isfinite(rate) and math.isfinite(response) and response >= 0.08
        except (TypeError, ValueError, OverflowError):
            valid = False
            rate = 0.0
        if not valid or delta <= 0 or delta > 1.25:
            current = 0.0
            continue
        intervals += 1
        observed += delta
        if rate <= stationary_threshold_px_s:
            current += delta
            longest = max(longest, current)
        else:
            current = 0.0
    detected = longest + 1e-6 >= stationary_limit_seconds
    verified = intervals >= 4 and observed >= min(2.0, max(0.0, end - start) * 0.55)
    return {
        "status": "rejected_stationary" if detected else "verified_motion" if verified else "unverified",
        "stationary_detected": bool(detected),
        "longest_stationary_run_seconds": round(longest, 3),
        "stationary_limit_seconds": float(stationary_limit_seconds),
        "stationary_threshold_px_per_second": float(stationary_threshold_px_s),
        "valid_motion_intervals": int(intervals),
        "observed_motion_seconds": round(observed, 3),
        "motion_measurement": "OpenCV phaseCorrelate · dense PASS-5 samples",
        "auto_cut_allowed": bool(verified and not detected),
    }


def _quality_audit_views(frame, *, quality_width: int = 720, motion_width: int = 384):
    """Return sharpness and motion grayscale views without reducing QA coverage.

    Quality metrics use the higher-resolution view to avoid hiding blur/thin area
    details during aggressive downscaling. Motion estimation and fingerprints use
    a smaller view to keep phase-correlation cost bounded.
    """
    import cv2
    if frame is None or not getattr(frame, "size", 0):
        raise ValueError("Frame kosong untuk audit kualitas.")
    h, w = frame.shape[:2]
    def resize_gray(target_width):
        target = max(1, min(int(w), int(target_width)))
        if target != w:
            image = cv2.resize(frame, (target, max(1, round(h * target / w))),
                               interpolation=cv2.INTER_AREA if target < w else cv2.INTER_CUBIC)
        else:
            image = frame
        return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    return resize_gray(quality_width), resize_gray(motion_width)


def _summarize_frame_quality_audit(rows: list[dict], expected_frames: int, blur_floor: float,
                                    require_full_coverage: bool = False) -> dict:
    """Temporal QA; production PASS-5 can require every source frame, not sparse samples."""
    valid = sorted((r for r in rows if isinstance(r, dict) and r.get("sharpness") is not None),
                   key=lambda r: float(r.get("time") or 0.0))
    expected = max(3, int(expected_frames))
    complete = (len(valid) == expected) if require_full_coverage else len(valid) >= int(math.ceil(expected * 0.985))
    sharp = [float(r.get("sharpness") or 0.0) for r in valid]
    median_sharp = float(np.median(sharp)) if sharp else 0.0
    threshold = max(float(blur_floor), 35.0, median_sharp * 0.30)
    ten_values = [float(r.get("tenengrad") or 0.0) for r in valid if r.get("tenengrad") is not None]
    median_ten = float(np.median(ten_values)) if ten_values else 0.0
    ten_threshold = max(45.0, median_ten * 0.24)
    blur_indices, low_texture_indices = [], []
    under, over, timestamp_gaps = [], [], []
    for i, row in enumerate(valid):
        lap = float(row.get("sharpness") or 0.0)
        ten = float(row.get("tenengrad") or 0.0)
        edge_density = float(row.get("edge_density") or 0.0)
        contrast = float(row.get("contrast") or 0.0)
        black = float(row.get("black_pixel_fraction") or 0.0)
        white = float(row.get("white_pixel_fraction") or 0.0)
        brightness = float(row.get("brightness") or 0.0)
        low_texture = edge_density < 0.001 and contrast < 0.03
        if low_texture:
            # Sky, sea, and distant flat scenery can naturally have few edges.
            low_texture_indices.append(i)
        if black >= 0.92 and brightness <= 0.025:
            under.append(i)
        if white >= 0.92 and brightness >= 0.975:
            over.append(i)
        if row.get("timestamp_gap") is True:
            timestamp_gaps.append(i)
        # Blur is a hard temporal defect. Requiring BOTH independent sharpness
        # measures to fall below threshold avoids rejecting low-texture scenes,
        # while the low-texture guard above protects sea/sky/flat surfaces.
        if not low_texture and lap < threshold and ten < ten_threshold:
            blur_indices.append(i)

    # Perceptual-hash triplets catch a one-frame visual corruption/flash: the
    # middle frame differs sharply from both neighbours while the neighbours match.
    perceptual_hashes = [r.get("perceptual_hash") for r in valid]
    exact_hashes = [r.get("frame_hash") for r in valid]
    glitch_indices = []
    def _ham(a, b):
        try: return int(int(a) ^ int(b)).bit_count()
        except (TypeError, ValueError): return 64
    for i in range(1, max(1, len(perceptual_hashes) - 1)):
        if perceptual_hashes[i-1] is None or perceptual_hashes[i] is None or perceptual_hashes[i+1] is None:
            continue
        if _ham(perceptual_hashes[i-1], perceptual_hashes[i]) >= 18 and _ham(perceptual_hashes[i], perceptual_hashes[i+1]) >= 18 and _ham(perceptual_hashes[i-1], perceptual_hashes[i+1]) <= 7:
            glitch_indices.append(i)

    repeat_indices = []
    repeat_run = longest_repeat = run_start = 0
    for i in range(1, len(exact_hashes)):
        if exact_hashes[i] is not None and exact_hashes[i] == exact_hashes[i-1]:
            if repeat_run == 0: run_start = i - 1
            repeat_run += 1
            longest_repeat = max(longest_repeat, repeat_run)
        else:
            if repeat_run >= 5: repeat_indices.extend(range(run_start, i))
            repeat_run = 0
    if repeat_run >= 5:
        repeat_indices.extend(range(run_start, len(exact_hashes)))
    frozen = bool(repeat_indices)

    brightness_values = [float(r.get("brightness") or 0.0) for r in valid]
    brightness_deltas = np.diff(np.asarray(brightness_values, dtype=np.float32)) if len(brightness_values) > 1 else np.asarray([], dtype=np.float32)
    brightness_delta_std = float(np.std(brightness_deltas)) if brightness_deltas.size else 0.0
    bad_set = set(blur_indices) | set(under) | set(over) | set(timestamp_gaps) | set(glitch_indices) | set(repeat_indices)
    bad_indices = sorted(bad_set)
    bad_fraction = len(bad_indices) / max(1, len(valid))
    if len(valid) > 1:
        deltas = [float(valid[i].get("time") or 0) - float(valid[i-1].get("time") or 0)
                  for i in range(1, len(valid))]
        positive = [d for d in deltas if d > 0]
        frame_step = float(np.median(positive)) if positive else 1/30
    else:
        frame_step = 1/30
    guard = max(1, int(math.ceil(0.15 / max(frame_step, 1e-4))))
    expanded = set()
    for index in bad_indices:
        expanded.update(range(max(0, index-guard), min(len(valid), index+guard+1)))
    clean_intervals = []
    cursor = 0
    while cursor < len(valid):
        if cursor in expanded:
            cursor += 1
            continue
        begin = cursor
        while cursor < len(valid) and cursor not in expanded:
            cursor += 1
        finish = cursor
        if finish - begin >= 3:
            a = float(valid[begin].get("time") or 0.0)
            b = float(valid[finish-1].get("time") or a) + frame_step
            if b > a:
                clean_intervals.append({"start": round(a, 3), "end": round(b, 3),
                                        "duration": round(b-a, 3), "frames": finish-begin})
    viable_clean = [x for x in clean_intervals if x["duration"] >= 3.0]
    has_forbidden_visual_defect = bool(blur_indices or glitch_indices)
    has_temporal_discontinuity = bool(timestamp_gaps or frozen)
    if not complete:
        status = "incomplete"
    elif not bad_indices:
        status = "pass"
    elif has_forbidden_visual_defect or has_temporal_discontinuity:
        # Blur, one-frame glitches, freezes and timestamp discontinuities may not
        # be passed through a low-percentage tolerance branch. They must be cut
        # out together with the temporal guard; otherwise the candidate is rejected.
        status = "repaired_by_temporal_trim" if viable_clean else "rejected"
    elif bad_fraction <= 0.30 and viable_clean and (len(under) > 0 or len(over) > 0):
        status = "repaired_by_temporal_trim"
    else:
        status = "rejected"
    return {
        "status": status, "frames_expected": int(expected_frames), "frames_reviewed": len(valid),
        "coverage_fraction": round(len(valid) / max(1, expected_frames), 4),
        "median_laplacian_variance": round(median_sharp, 3), "median_tenengrad": round(median_ten, 3),
        "blur_threshold": round(threshold, 3), "tenengrad_threshold": round(ten_threshold, 3),
        "blurred_frame_count": len(blur_indices), "blurred_frame_fraction": round(len(blur_indices)/max(1,len(valid)),4),
        "low_texture_uncertain_frame_count": len(low_texture_indices),
        "severely_underexposed_frame_count": len(under), "severely_overexposed_frame_count": len(over),
        "exposure_rejected": bool(under or over), "longest_identical_frame_repeat_run": int(longest_repeat),
        "freeze_detected": frozen, "timestamp_gap_count": len(timestamp_gaps),
        "glitch_frame_count": len(glitch_indices), "brightness_delta_std": round(brightness_delta_std, 5),
        "bad_frame_count": len(bad_indices),
        "bad_frame_fraction": round(bad_fraction, 4), "guard_seconds": 0.15,
        "clean_intervals": clean_intervals, "auto_cut_passed": bool(complete and status in {"pass", "pass_with_tolerated_defects", "repaired_by_temporal_trim"}),
        "requires_temporal_trim": status == "repaired_by_temporal_trim",
        "tolerated_defects": status == "pass_with_tolerated_defects",
        "acceptance_policy": "strict_blur_glitch_exclusion_v3_native_frame_coverage",
        "coverage_policy": "exact_native_frame_coverage_required" if require_full_coverage else "minimum_98_5_percent",
        "blur_glitch_hard_reject": True,
        "selected_interval_must_exclude_all_blur_and_glitch": True,
        "stutter_detected": bool(frozen or timestamp_gaps),
    }


def _build_bounded_quality_audit_plan(candidate_ranges, source_fps, sample_fps=2.0,
                                      risk_times=None, risk_scores=None, *,
                                      frame_exhaustive=False, max_unique_frames=None):
    """Build PASS-5 samples; production can scan every native frame in candidate windows.

    Exhaustive mode is fail-closed and bounded by unique source frames. If a whole
    candidate range cannot fit, it is left unaudited for operator review; partial
    evidence is never mislabeled as a full quality audit.
    """
    fps = max(1.0, float(source_fps or 1.0))
    target_fps = fps if frame_exhaustive else max(0.5, min(10.0, float(sample_fps or 2.0)))
    stride = 1 if frame_exhaustive else max(1, int(round(fps / target_fps)))
    planned = []
    all_frames = set()
    risk_t = np.asarray(risk_times if risk_times is not None else [], dtype=float).reshape(-1)
    risk_v = np.asarray(risk_scores if risk_scores is not None else [], dtype=float).reshape(-1)
    if risk_t.size != risk_v.size:
        risk_t = np.asarray([], dtype=float)
        risk_v = np.asarray([], dtype=float)
    risk_summary = {"high": 0, "medium": 0, "low": 0, "additional_frames": 0,
                    "selected_peaks": 0, "baseline_frames": 0}
    for first, last, candidate in candidate_ranges:
        first = int(first)
        last = max(first + 1, int(last))
        # In exhaustive mode every decoded source frame in this candidate interval
        # is required. No sparse seeking can hide a short blur, stutter or wrong shot.
        positions = list(range(first, last)) if frame_exhaustive else list(range(first, last, stride))
        if not positions or positions[0] != first:
            positions.insert(0, first)
        if positions[-1] != last - 1:
            positions.append(last - 1)
        if len(positions) < 3 and last - first >= 3:
            positions.extend(int(x) for x in np.linspace(first, last - 1, 3, dtype=int))
        baseline_positions = set(positions)
        risk_meta = {"level": "low", "max_score": 0.0, "mean_score": 0.0,
                     "selected_peaks": 0, "additional_frames": 0, "reasons": []}
        if risk_t.size:
            start_sec, end_sec = first / fps, last / fps
            local_indices = np.where((risk_t >= start_sec) & (risk_t < end_sec)
                                     & np.isfinite(risk_v))[0]
            if local_indices.size:
                local_scores = np.clip(risk_v[local_indices], 0.0, 1.0)
                maximum = float(np.max(local_scores))
                mean_value = float(np.mean(local_scores))
                p90 = float(np.percentile(local_scores, 90))
                if maximum >= 0.72 or p90 >= 0.58:
                    level, peak_budget = "high", 4
                elif maximum >= 0.42 or p90 >= 0.34:
                    level, peak_budget = "medium", 2
                else:
                    level, peak_budget = "low", 0
                risk_meta.update({"level": level, "max_score": round(maximum, 4),
                                  "mean_score": round(mean_value, 4), "p90_score": round(p90, 4)})
                if level != "low":
                    risk_meta["reasons"] = ["blur", "stutter", "hard_quality_defect", "low_composite_quality"]
                    # Peak candidates must be local maxima and at least 0.75 s apart.
                    ranked = sorted(zip(local_indices.tolist(), local_scores.tolist()),
                                    key=lambda pair: pair[1], reverse=True)
                    selected_peaks = []
                    min_separation = max(1, int(round(0.75 * fps)))
                    for index, score in ranked:
                        if score < (0.25 if level == "medium" else 0.35):
                            break
                        if any(abs(index - prior[0]) < min_separation for prior in selected_peaks):
                            continue
                        selected_peaks.append((index, score))
                        if len(selected_peaks) >= peak_budget:
                            break
                    for index, _score in selected_peaks:
                        center = int(round(float(risk_t[index]) * fps))
                        # Include the anomaly center and short before/after context.
                        positions.extend((center, center - int(round(0.30 * fps)),
                                          center - int(round(0.15 * fps)),
                                          center + int(round(0.15 * fps)),
                                          center + int(round(0.30 * fps))))
                    risk_meta["selected_peaks"] = len(selected_peaks)
        unique = sorted(set(max(first, min(last - 1, int(x))) for x in positions))
        new_frames = set(unique) - all_frames
        if frame_exhaustive and max_unique_frames is not None and len(all_frames) + len(new_frames) > max(0, int(max_unique_frames)):
            candidate["pass5_budget_exceeded"] = {
                "required_unique_frames": len(new_frames),
                "remaining_unique_frames": max(0, int(max_unique_frames) - len(all_frames)),
                "policy": "complete_candidate_or_review_only",
            }
            risk_meta["budget_skipped"] = True
            risk_summary.setdefault("budget_skipped", 0)
            risk_summary["budget_skipped"] += 1
            continue
        risk_meta["frame_exhaustive"] = bool(frame_exhaustive)
        risk_meta["additional_frames"] = max(0, len(set(unique) - baseline_positions))
        risk_summary[risk_meta["level"]] += 1
        risk_summary["additional_frames"] += risk_meta["additional_frames"]
        risk_summary["selected_peaks"] += risk_meta["selected_peaks"]
        risk_summary["baseline_frames"] += len(baseline_positions)
        candidate["pass5_risk_audit"] = risk_meta
        planned.append((first, last, candidate, unique))
        all_frames.update(unique)
    risk_summary["planned_unique_frames"] = len(all_frames)
    # Keep the established two-value helper contract for existing callers/tests;
    # the per-candidate metadata carries the aggregateable risk breakdown.
    return planned, sorted(all_frames)


def _cap_candidate_pool(candidates, max_candidates=40):
    """Cap the segment-candidate pool with point/direction round-robin coverage."""
    limit = max(1, min(40, int(max_candidates or 40)))
    valid = [c for c in candidates if isinstance(c, dict)
             and float(c.get("end", 0) or 0) > float(c.get("start", 0) or 0)]
    def priority(c):
        fx = c.get("features") or {}
        eligible = bool(fx.get("eligible") is True and fx.get("auto_select_eligible") is not False)
        return (
            1 if eligible else 0,
            float(c.get("quality_score") or 0.0),
            float(c.get("relevance_score") or 0.0),
            float(c.get("stability_score") or 0.0),
            float(c.get("confidence") or 0.0),
            float(c.get("temporal_continuity_score") or 0.0),
        )
    groups = {}
    for candidate in valid:
        key = (str(candidate.get("point_code") or "?"),
               str(candidate.get("direction") or "?"))
        groups.setdefault(key, []).append(candidate)
    for group in groups.values():
        group.sort(key=priority, reverse=True)
    ordered_keys = sorted(groups, key=lambda key: priority(groups[key][0]), reverse=True)
    selected = []
    depth = 0
    while len(selected) < limit:
        added = False
        for key in ordered_keys:
            group = groups[key]
            if depth < len(group):
                selected.append(group[depth])
                added = True
                if len(selected) >= limit:
                    break
        if not added:
            break
        depth += 1
    removed = len(valid) - len(selected)
    return selected, {
        "max_candidates": limit,
        "generated_candidates": len(valid),
        "retained_candidates": len(selected),
        "trimmed_candidates": max(0, removed),
        "group_count": len(groups),
        "coverage_policy": "round_robin_point_direction_then_quality_rank",
        "review_only_retained": sum(1 for c in selected
                                    if (c.get("features") or {}).get("eligible") is not True),
    }


def analyze_video(inp: AnalysisInput, detector: Detector,
                  progress: Callable[[float, str], None] | None = None,
                  should_stop: Callable[[], bool] | None = None) -> dict:
    from .video_service import iter_frames, open_capture, capture_timeout_policy
    from .shared_ai.performance_profiler import TrimmerStageProfiler

    st = inp.settings
    stage_profiler = TrimmerStageProfiler()
    requested_fps = max(0.05, float(st.get("analysis_sample_fps", 2.0) or 2.0))
    hardware_mode = str(st.get("_hardware_mode") or "cpu").lower()
    gpu_mode = hardware_mode in {"cuda", "gpu", "directml", "mps"}
    source_duration = max(1.0, float(inp.duration or 1.0))
    cpu_count = max(2, int(__import__("os").cpu_count() or 2))
    max_samples = max(600, int(st.get("max_analysis_samples", 9000) or 9000))
    policy = resolve_sampling_policy(
        source_duration,
        requested_feature_fps=min(requested_fps, 2.0),
        requested_feature_width=min(512, int(st.get("analysis_width", 512) or 512)),
        # Keep the 2 FPS full-video feature scan and dense candidate audit intact.
        # Global detector discovery is later capped to coarse full-coverage tiles;
        # uncertain candidates still receive full-tile focused detection/refinement.
        requested_detector_fps=min(
            float(st.get("detector_sample_fps", 1.0) or 1.0),
            0.50 if source_duration >= 600 else 0.70 if source_duration >= 180 else 1.0,
        ),
        hardware_mode=hardware_mode,
    )
    # Hard policy ceilings are identical for CPU/GPU. Resource pressure may
    # lower the effective rate, but hardware mode cannot silently relax quality
    # or change the mandatory focused-detection sample count.
    sample_fps = min(float(policy["feature_fps"]), max_samples / source_duration)
    # Do not re-raise a duration/cap-derived low rate: that would silently
    # exceed max_analysis_samples on long recordings.
    sample_fps = max(0.001, sample_fps)
    width = int(policy["feature_width"])
    from .shared_ai.policy import trimmer_detector_policy
    production_profile = trimmer_detector_policy(
        source_duration, policy["detector_fps"], st.get("trimmer_profile", "reference"), hardware_mode
    )
    detector_fps = production_profile["detector_fps"]
    policy = {**policy, "requested_detector_fps": policy.get("detector_fps"),
              "detector_fps": detector_fps,
              "global_detection_mode": "coarse_full_coverage_tiles"}
    t_start = time.time()
    pmap = point_map(inp.template)

    def prog(frac, stage):
        stage_profiler.mark(str(stage))
        if progress:
            progress(frac, stage)

    # When a region detector is active, preserve decoded source resolution so
    # aerial small-object slicing sees the original pixels. Feature statistics
    # are independently downscaled inside extract_features().
    preserve_source_resolution = bool(detector.available and hasattr(detector, "detect_regions"))
    prog(0.04, f"PASS 1/8 · {production_profile['profile']} · fitur {sample_fps:.2f} FPS / deteksi global coarse {detector_fps:.3f} FPS; PASS 2 full-tile")
    pass1_cache_status = {"enabled": False, "hit": False, "stored": False, "reason": "not_initialized"}
    pass1_cache_key = None
    pass1_source_signature = None
    pass1_cache_store = None
    s = None
    if not bool(st.get("disable_pass1_feature_cache")):
        try:
            import cv2
            from .shared_ai.detection import model_fingerprint
            from .shared_ai.pass1_feature_cache import make_cache_key, get_pass1_feature_cache
            model_fp = model_fingerprint(detector)
            pass1_cache_key, cache_identity = make_cache_key(
                inp.path, detector_fingerprint=model_fp,
                detector_available=bool(getattr(detector, "available", False)),
                sample_fps=sample_fps, detector_fps=detector_fps,
                analysis_width=width, preserve_source_resolution=preserve_source_resolution,
                duration_seconds=inp.duration, cv2_version=getattr(cv2, "__version__", "unknown"),
                feature_revision=_PASS1_CACHE_REVISION,
            )
            pass1_source_signature = cache_identity.get("source") or {}
            pass1_cache = get_pass1_feature_cache()
            pass1_cache_store = pass1_cache
            pass1_cache_status = {"enabled": True, "hit": False, "stored": False,
                                  "cache_key": pass1_cache_key[:16], "schema": "dvp.trimmer.pass1-features.v1"}
            cached_payload = pass1_cache.get(pass1_cache_key)
            if cached_payload:
                try:
                    s = _samples_from_cache_payload(cached_payload.get("samples") or {})
                    pass1_cache_status.update({"hit": True, "reason": "validated_cache_hit"})
                    prog(0.40, f"PASS 1/8 · Memulihkan {len(s.t)} sampel dari persistent feature cache")
                except Exception as exc:
                    pass1_cache.delete(pass1_cache_key)
                    s = None
                    pass1_cache_status.update({"hit": False, "reason": f"invalid_payload_recomputed:{type(exc).__name__}"})
            else:
                pass1_cache_status["reason"] = "cache_miss"
        except Exception as exc:
            pass1_cache_status = {"enabled": False, "hit": False, "stored": False,
                                  "reason": f"cache_unavailable:{type(exc).__name__}:{str(exc)[:160]}"}
            log.debug("PASS-1 feature cache dilewati: %s", exc)
    else:
        pass1_cache_status = {"enabled": False, "hit": False, "stored": False, "reason": "disabled_by_setting"}

    if s is None:
        frames = iter_frames(inp.path, sample_fps, width, should_stop,
                             preserve_resolution=preserve_source_resolution)
        s = extract_features(frames, detector, 1.0 / detector_fps,
                             (lambda f: prog(0.05 + 0.35 * f, "PASS 1/8 · Scan video, time-mark, dan fitur frame")), inp.duration,
                             should_stop, analysis_width=width, video_path=str(inp.path))
        if should_stop and should_stop():
            raise InterruptedError("Analisis dihentikan")
        if pass1_cache_status.get("enabled") and pass1_cache_key:
            try:
                from .shared_ai.pass1_feature_cache import get_pass1_feature_cache
                cache_result = get_pass1_feature_cache().put(
                    pass1_cache_key, pass1_source_signature or {},
                    {"samples": _samples_to_cache_payload(s), "sample_count": len(s.t),
                     "video_id": str(inp.video_id), "created_at": time.time()},
                )
                pass1_cache_status.update({"stored": bool(cache_result.get("stored")),
                                           "store_result": cache_result,
                                           "reason": "cache_miss_stored" if cache_result.get("stored") else cache_result.get("reason")})
            except Exception as exc:
                pass1_cache_status.update({"stored": False, "reason": f"store_failed:{type(exc).__name__}:{str(exc)[:160]}"})
    if should_stop and should_stop():
        raise InterruptedError("Analisis dihentikan")
    if len(s.t) < 2:
        raise RuntimeError("Frame video tidak dapat dibaca (file rusak atau codec tidak didukung).")
    prog(0.42, "PASS 1/8 · Menyusun time-mark kandidat")
    times = np.asarray(s.t, dtype=float)
    duration = max(inp.duration, float(times[-1]))
    warnings: list[str] = list(getattr(s, "warnings", []))

    # --------------------------------------------------- skor per sampel
    sharp_abs = np.array(s.sharp, dtype=float)
    sharp = _rank(np.log1p(sharp_abs))
    dx = np.array(s.dx, dtype=float); dy = np.array(s.dy, dtype=float)
    # Kecepatan kamera yang tinggi tidak otomatis buruk; yang dihukum ialah hentakan/jerk.
    accel = np.hypot(np.diff(dx, prepend=dx[0]), np.diff(dy, prepend=dy[0]))
    jerk = np.abs(np.diff(accel, prepend=accel[0]))
    resp = np.array(s.resp, dtype=float)
    motion_smoothness = np.clip(1.0 - 0.72 * _robust01(jerk) - 0.28 * _robust01(accel), 0, 1)
    stability = np.clip(1.0 - 0.60 * _robust01(jerk) - 0.40 * (1 - np.clip(resp * 3, 0, 1)), 0, 1)
    bright = np.array(s.bright)
    exposure = np.clip(1 - np.abs(bright - 0.5) * 2, 0, 1) * np.clip(np.array(s.contrast) * 2, 0, 1)
    # Threshold absolut mencegah footage yang sama-sama buruk lolos hanya karena ranking relatif.
    blur_floor = float(st.get("min_blur_laplacian_variance", 15.0))
    blurry = (sharp_abs < blur_floor) | (sharp < 0.025)
    repeat_like = (np.array(s.resid) < 0.0008) & (np.array(s.resp) < 0.03) if len(s.resid)==len(s.t) else np.zeros(len(s.t),bool)
    stutter = (jerk >= np.quantile(jerk, 0.92)) & (resp < 0.12)
    # A repeated-frame run is flagged only when sustained; static hover is not inherently a defect.
    repeated_run = np.zeros(len(times) if 'times' in locals() else len(s.t), dtype=bool)
    run=0
    for ri, val in enumerate(repeat_like):
        run = run + 1 if val else 0
        if run >= 4: repeated_run[max(0,ri-3):ri+1] = True
    stutter = stutter | repeated_run
    quality = np.clip(0.35 * sharp + 0.24 * stability + 0.16 * exposure + 0.25 * motion_smoothness, 0, 1)
    # Start-up/launch: only exclude opening section when its stability is distinctly worse than later flight.
    sample_times = np.asarray(s.t, dtype=float)
    later = stability[sample_times >= min(10.0, max(3.0, inp.duration * 0.2))]
    ref_stability = float(np.median(later)) if len(later) else float(np.median(stability))
    takeoff_mask = np.zeros(len(s.t), dtype=bool); flight_start = None
    opening = sample_times <= min(12.0, max(4.0, inp.duration * 0.25))
    if opening.sum() >= max(4, int(sample_fps * 2)) and ref_stability >= 0.50 and float(np.mean(stability[opening])) < ref_stability - 0.18:
        k = max(2, int(round(sample_fps * 1.5)))
        stable_curve = _smooth(stability, k)
        found = None
        for ix in range(np.where(opening)[0][0], np.where(opening)[0][-1]+1):
            j = min(len(stable_curve), ix+k)
            if j-ix >= k and float(np.mean(stable_curve[ix:j])) >= ref_stability - 0.10 and float(np.mean(blurry[ix:j])) < 0.25:
                found = ix; break
        if found is not None and sample_times[found] >= 1.0:
            flight_start=float(sample_times[found]); takeoff_mask=sample_times < flight_start
            warnings.append(f"Awal penerbangan tidak dipilih sampai gerak stabil pada {flight_start:.1f} dtk (indikasi take-off/settling).")
    times = sample_times
    detector_obstruction = np.zeros(len(times), dtype=float)
    detector_obstruction_types = [[] for _ in times]
    if s.obstruction_t:
        detector_obstruction=np.interp(times,s.obstruction_t,s.obstruction_fraction)
        for idx,tv in enumerate(times):
            near=int(np.argmin(np.abs(np.asarray(s.obstruction_t)-tv)))
            if abs(s.obstruction_t[near]-tv) <= 1.1:
                detector_obstruction_types[idx]=s.obstruction_types[near]
    # Reject windows only on combined hard defects; a single bad sample is tolerated for continuity.
    max_blur_fraction = float(st.get("max_segment_blur_fraction", 0.15))
    max_obstruction = float(st.get("max_obstruction_fraction", 0.18))
    stutter_density = _smooth(stutter.astype(float), max(3, int(round(2.0 * sample_fps))))
    severe_stutter = stutter_density >= 0.28
    # Gerak yang tidak halus menurunkan skor, tetapi tidak otomatis membuang seluruh frame.
    # Hard reject hanya untuk hentakan ekstrem yang juga menunjukkan stabilitas buruk.
    severe_motion_defect = (motion_smoothness < 0.035) & (stability < 0.18)
    # Isolated bad samples are handled by the dense temporal audit. A tree,
    # building, pole or other detector box is not a hard failure unless the
    # obstruction mask dominates most of the image for a sustained interval.
    hard_obstruction_threshold = max(0.65, max_obstruction * 3.0)
    hard_bad_sample = (takeoff_mask | (stability < 0.10) | severe_motion_defect |
                       severe_stutter | (detector_obstruction >= hard_obstruction_threshold))
    # Blur is measured separately: short isolated focus failures are sent to the
    # dense temporal audit, which trims the damaged frames before auto-cut.
    bad_sample = hard_bad_sample
    # One shared global mask ensures candidate creation AND later boundary
    # refinement respect the same 0.25-second defect guard.
    auto_cut_safe_global = _build_auto_cut_safe_mask(bad_sample, sample_fps, 0.25)

    if detector.available and s.obj_t:
        veh = np.interp(times, s.obj_t, s.obj_vehicle)
        per = np.interp(times, s.obj_t, s.obj_person)
        obj = veh + 0.5 * per
        activity = _robust01(obj)
        object_density = obj
        activity_method = "deteksi objek"
    else:
        activity = np.clip(0.6 * _robust01(np.array(s.resid)) + 0.4 * _robust01(np.array(s.edge)), 0, 1)
        object_density = None
        activity_method = "heuristik gerak residual + kepadatan tepi (tanpa model)"

    # --------------------------------------------------- arah & zona
    mapping = inp.point_mapping
    turn = {"found": False}
    legs: list[tuple[str, float, float, list[str]]] = []
    manual = bool(mapping)
    if manual:
        direction = inp.direction_override or "outbound"
        legs.append((direction, 0.0, duration, [str(m) for m in mapping]))
    else:
        turn = detect_turnaround(s, sample_fps)
        if inp.trip_mode == "round_trip":
            if turn.get("time") is None:
                warnings.append("Putar balik tidak terdeteksi; video dibagi dua secara temporal. Perlu verifikasi.")
                tt = duration / 2
            else:
                tt = turn["time"]
                if not turn["found"]:
                    warnings.append("Keyakinan deteksi putar balik rendah; periksa batas pergi/kembali.")
            legs.append(("outbound", 0.0, tt, inp.route["outbound"]))
            legs.append(("return", tt, duration, inp.route["return"]))
        else:
            end = duration
            if turn.get("found") and turn["time"] < duration * 0.95:
                end = turn["time"]
                warnings.append(f"Terdeteksi kemungkinan putar balik pada {end:.1f} dtk; "
                                "bagian setelahnya diabaikan (mode pergi saja).")
            legs.append(("outbound", 0.0, end, inp.route["outbound"]))

    change = scene_change_curve(s)
    zones = []
    for direction, a, b, leg in legs:
        for z in split_leg(a, b, leg, pmap, s, change, times):
            z["direction"] = direction
            zones.append(z)

    # putar balik sekunder (mis. Gerbang Tol titik 4)
    events = []
    if turn.get("time") is not None and inp.trip_mode == "round_trip" and not manual:
        events.append({"type": "turnaround", "time": turn["time"], "point_code": inp.route["outbound"][-1],
                       "confidence": turn["confidence"], "main": True})
    for code in inp.route.get("turnarounds", [])[:-1]:
        for z in zones:
            if z["point_code"] == code and z["direction"] == "outbound":
                i0 = int(np.searchsorted(times, z["start"]))
                i1 = int(np.searchsorted(times, z["end"]))
                for tr in motion_reversals(s, sample_fps, i0, i1):
                    events.append({"type": "turnaround", "time": tr, "point_code": code,
                                   "confidence": 0.4, "main": False})

    # --------------------------------------------------- kandidat
    prog(0.92, "PASS 1/8 · Membentuk kandidat dari time-mark")
    # These are fixed editorial guardrails requested by the operator. The AI
    # adapts sampling/rescan effort per source, never changes segment min/max.
    min_len = 4.0
    max_len = 16.0
    if manual:
        base_conf = 1.0
    elif inp.trip_mode == "round_trip":
        base_conf = 0.35 * (0.6 + 0.4 * float(turn.get("confidence") or 0.5))
    else:
        base_conf = 0.4
    candidates = []
    candidate_generation_stats = []
    H = np.sqrt(_histogram_matrix(s.hist, expected_rows=len(times)))
    continuity_curve = np.ones(len(H), dtype=float)
    if len(H) > 1:
        continuity_curve[1:] = np.clip(np.sum(H[1:] * H[:-1], axis=1), 0, 1)
    # Optional local exemplar bank. New entries are positive visual references
    # labelled only by parent location / area; no good/bad or motion-type labels.
    try:
        from ..api.routes_training import profiles_for_location
    except Exception:  # noqa: BLE001
        profiles_for_location = lambda _names: []
    for z in zones:
        if z["point_code"] == "H" and not st.get("include_home_point", False):
            continue
        i0 = int(np.searchsorted(times, z["start"]))
        i1 = int(np.searchsorted(times, z["end"]))
        if i1 - i0 < 2:
            continue
        zlen = z["end"] - z["start"]
        pos = (times[i0:i1] - z["start"]) / max(zlen, 1e-6)
        centrality = 1 - np.abs(pos - 0.5) * 1.2
        rel = np.clip(0.65 * activity[i0:i1] + 0.35 * np.clip(centrality, 0, 1), 0, 1)
        q = quality[i0:i1]
        point_name = pmap[z["point_code"]].get("name", z["point_code"])
        # Contoh yang dilabeli dengan lokasi induk (mis. "Pelabuhan Merak")
        # berlaku untuk seluruh zona video itu. Contoh yang dilabeli dengan
        # nama simpul tetap berlaku hanya untuk zona yang cocok.
        refs_all = profiles_for_location([inp.location_name or "", point_name, z["point_code"]])
        manual_refs = [ref for ref in refs_all if ref.get("reference_source", "manual_input") != "platform_output"]
        # User-supplied references remain authoritative. Platform outputs are
        # fallback exemplars with a 0.4 similarity multiplier, preventing the
        # system from strongly reinforcing its own previous edits.
        refs = manual_refs if manual_refs else refs_all
        reference_factor = 1.0 if manual_refs else (min([float(r.get("reference_weight", 0.4) or 0.4) for r in refs], default=0.4))
        ref_hists = []
        motion_targets = [float(ref["motion_smoothness"]) for ref in refs
                          if ref.get("motion_smoothness") is not None]
        transition_targets = [float(ref["temporal_continuity"]) for ref in refs
                              if ref.get("temporal_continuity") is not None]
        style_target = float(np.median(motion_targets)) if motion_targets else None
        transition_target = float(np.median(transition_targets)) if transition_targets else None
        # A bank upload is treated as a positive reference; no negative sample
        # label is collected in the UI. Older example_type values remain readable.
        good_edits = refs
        bad_edits = []
        current_sharp_norm = np.clip(1.0 - np.exp(-sharp_abs[i0:i1] / 250.0), 0, 1)
        def edit_match(targets):
            if not targets: return np.full(i1-i0, 0.5, dtype=float)
            pieces=[]
            for key, current in (("motion_smoothness", motion_smoothness[i0:i1]),
                                 ("temporal_continuity", continuity_curve[i0:i1]),
                                 ("sharpness_norm", current_sharp_norm)):
                vals=[float(x.get(key)) for x in targets if x.get(key) is not None]
                if vals: pieces.append(1.0-np.abs(current-float(np.median(vals))))
            return np.clip(np.mean(pieces,axis=0),0,1) if pieces else np.full(i1-i0,0.5,dtype=float)
        good_edit_match = edit_match(good_edits) if good_edits else np.full(i1-i0,0.5,dtype=float)
        bad_edit_similarity = edit_match(bad_edits) if bad_edits else np.zeros(i1-i0,dtype=float)
        for ref in refs:
            if not ref.get("hist"):
                continue
            reference_hist = _resample_feature_vector(ref["hist"], H.shape[1])
            reference_hist /= float(reference_hist.sum() + 1e-12)
            rh = np.sqrt(reference_hist.astype(np.float32))
            rh = rh / (np.linalg.norm(rh) + 1e-9)
            ref_hists.append(rh)
        if ref_hists:
            loc_sim = np.max(H[i0:i1] @ np.stack(ref_hists).T, axis=1) * reference_factor
        else:
            loc_sim = np.zeros(i1 - i0, dtype=float)
        if style_target is not None:
            style_match = np.clip(1.0 - np.abs(motion_smoothness[i0:i1] - style_target), 0, 1)
        else:
            style_match = motion_smoothness[i0:i1]
        if transition_target is not None:
            transition_match = np.clip(1.0 - np.abs(continuity_curve[i0:i1] - transition_target), 0, 1)
        else:
            transition_match = continuity_curve[i0:i1]
        # Reduce raw activity's influence (cars/people are secondary) and raise
        # the weight of visual-location similarity and quality. Hard obstacle,
        # blur, instability and scene-validation gates still apply below.
        raw_score = (0.34 * q + 0.14 * rel + 0.20 * loc_sim + 0.10 * style_match +
                     0.08 * transition_match + 0.14 * good_edit_match)
        local_bad = bad_sample[i0:i1]
        # Keep even problematic image ranges as review candidates. Penalize the
        # ranking, but never set a frame/window to -1 and never trim its bad edge.
        # A low positive floor lets fully blurred/obstructed clips still be browsed.
        local_blur = blurry[i0:i1].astype(float)
        local_takeoff = takeoff_mask[i0:i1].astype(float)
        local_unstable = (stability[i0:i1] < 0.10).astype(float)
        local_obstruction = (detector_obstruction[i0:i1] >= max_obstruction).astype(float)
        local_issue_penalty = (0.20 * local_blur + 0.16 * local_takeoff +
                               0.14 * local_unstable + 0.18 * severe_stutter[i0:i1].astype(float) +
                               0.18 * local_obstruction)
        score = np.maximum(0.01, raw_score - local_issue_penalty)
        # Automatic candidates are formed only from contiguous clean frames.
        # Defect frames and a short temporal guard remain review-only.
        zone_auto_safe = auto_cut_safe_global[i0:i1]
        valid_prefix = np.concatenate([[0], np.cumsum(zone_auto_safe.astype(np.int32))])
        win = max(2, int(round(min(min_len * 1.5, zlen) * sample_fps)))
        if i1 - i0 < win:
            win = i1 - i0
        cums = np.concatenate([[0], np.cumsum(score)])
        wscore = (cums[win:] - cums[:-win]) / win
        used = np.zeros(i1 - i0, bool)
        picked = []
        # Number of alternatives is content-adaptive, not a fixed 12/20-shot cap.
        # Physical capacity is bounded by zone duration, minimum usable shot length,
        # available valid windows, and a generous safety ceiling for pathological footage.
        # Only fully clean windows may become normal auto-cut candidates.
        # Defective intervals are separately retained as review-only candidates.
        min_good_fraction = float(np.clip(st.get("min_good_frame_fraction", 0.80), 0.70, 1.0))
        gap = max(1, int(round(float(st.get("candidate_min_gap_seconds", 1.0)) * sample_fps)))
        valid_window_count = sum(
            1 for j in range(len(wscore))
            if (valid_prefix[j + win] - valid_prefix[j]) / max(1, win) >= min_good_fraction
        )
        distinct_scenes = int(np.count_nonzero(change[max(0, i0):i1] > 0.55))
        candidate_limit = adaptive_candidate_capacity(
            zlen, min_len, distinct_scenes, valid_window_count, win, gap, len(wscore),
            int(st.get("candidate_safety_ceiling_per_zone", 96)),
        )
        peak_window_score = float(max(0.0, np.max(wscore))) if len(wscore) else 0.0
        # The floor follows the strongest moment in this zone. Weak trailing
        # windows stop being candidates even when they contain no hard defect.
        adaptive_score_floor = max(0.005,
                                   peak_window_score * min(0.40, float(st.get("candidate_score_retention", 0.40))))
        for _ in range(candidate_limit):
            ws = wscore.copy()
            for j in range(len(ws)):
                valid_n = valid_prefix[j + win] - valid_prefix[j]
                if used[j:j + win].any() or valid_n / max(1, win) < min_good_fraction:
                    ws[j] = -1
            if len(ws) == 0 or float(ws.max()) < adaptive_score_floor:
                break
            j = int(ws.argmax())
            a, b = j, j + win
            mean = ws[j]
            # perluas selama skor tetap baik
            while (b < len(score) and (b - a) / sample_fps < max_len
                   and score[b] >= 0.65 * mean and not used[b] and zone_auto_safe[b]):
                b += 1
            while (a > 0 and (b - a) / sample_fps < max_len
                   and score[a - 1] >= 0.65 * mean and not used[a - 1] and zone_auto_safe[a - 1]):
                a -= 1
            used[max(0, a - gap):min(len(used), b + gap)] = True
            picked.append((a, b))
        zone_cands = []
        detector_scene_evidence = None
        for a, b in picked:
            ga, gb = i0 + a, i0 + b
            # Preserve original issue frames at both boundaries. Candidate trim
            # handles remain editable; operator can later choose the clean core.
            if gb - ga < max(2, int(math.ceil(min_len * sample_fps))):
                continue
            raw_ga, raw_gb = ga, gb
            ga, gb = _refine_candidate_bounds(ga, gb, i0, i1, quality, stability,
                                               motion_smoothness, sharp, sample_fps, min_len,
                                               safe_mask=auto_cut_safe_global)
            t_a = _snap_to_source_frame(float(times[ga]), float(inp.source_fps or 0))
            t_b = float(times[gb - 1]) + 1.0 / sample_fps
            t_b = _snap_to_source_frame(min(t_b, z["end"], duration), float(inp.source_fps or 0))
            if t_b - t_a < min_len:
                ga, gb = raw_ga, raw_gb
                t_a = _snap_to_source_frame(float(times[ga]), float(inp.source_fps or 0))
                t_b = _snap_to_source_frame(min(float(times[gb - 1]) + 1.0 / sample_fps,
                                                z["end"], duration), float(inp.source_fps or 0))
            if t_b <= t_a:
                continue
            if t_b - t_a < 1.0:
                continue
            qm = float(quality[ga:gb].mean())
            rm = float(rel[a:b].mean())
            loc_match = float(loc_sim[a:b].mean())
            smooth_match = float(motion_smoothness[ga:gb].mean())
            style_match_mean = float(style_match[a:b].mean())
            transition_match_mean = float(transition_match[a:b].mean())
            temporal_continuity_mean = float(continuity_curve[ga:gb].mean())
            mh = H[ga:gb].mean(axis=0)
            mh = mh / (np.linalg.norm(mh) + 1e-9)
            near_duplicate_scene = any(float(np.dot(mh, c["_hist"])) > 0.985 for c in zone_cands)
            # Similar-looking moments are retained as alternatives for manual review.
            # They are flagged for the operator instead of being dropped here.
            blur_frac = float(blurry[ga:gb].mean())
            obstruction_frac = float(detector_obstruction[ga:gb].mean())
            stutter_frac = float(stutter[ga:gb].mean())
            takeoff_frac = float(takeoff_mask[ga:gb].mean())
            unstable_frac = float((stability[ga:gb] < 0.10).mean())
            hard_bad_fraction = float(hard_bad_sample[ga:gb].mean())
            severe_stutter_frac = float(severe_stutter[ga:gb].mean())
            scale_metrics = _segment_scale_metrics(s, ga, gb, max(0.0, t_b - t_a),
                                                   float(st.get("retreat_scale_ratio_threshold", 0.86)))
            obstruction_types = sorted({name for group in detector_obstruction_types[ga:gb] for name in group})
            boundary_mean = float(np.mean((0.36 * quality[ga:gb] + 0.26 * stability[ga:gb] +
                                            0.26 * motion_smoothness[ga:gb] + 0.12 * sharp[ga:gb])))
            reasons = [f"kualitas visual {qm:.2f}", f"stabilitas {float(stability[ga:gb].mean()):.2f}",
                       f"gerak kamera halus {smooth_match:.2f}", f"kualitas batas potong {boundary_mean:.2f}",
                       f"aktivitas {float(activity[ga:gb].mean()):.2f} ({activity_method})"]
            if ref_hists:
                reasons.append(f"kemiripan referensi lokasi {loc_match:.2f}")
            if style_target is not None:
                reasons.append(f"kecocokan gaya gerak contoh {style_match_mean:.2f}")
            if transition_target is not None:
                reasons.append(f"kecocokan kesinambungan contoh transisi {transition_match_mean:.2f}")
            if good_edits:
                reasons.append(f"kemiripan karakter contoh edit baik {float(good_edit_match[a:b].mean()):.2f}")
            if bad_edits:
                reasons.append(f"kemiripan pola contoh edit buruk {float(bad_edit_similarity[a:b].mean()):.2f} (semakin rendah semakin baik)")
            if blur_frac > max_blur_fraction: reasons.append(f"blur {blur_frac:.0%}; tetap dipertahankan dan dinilai pada audit temporal")
            elif blur_frac > 0.0: reasons.append(f"blur lokal {blur_frac:.0%}; menunggu audit frame rapat dan pemangkasan otomatis")
            if obstruction_frac >= 0.35: reasons.append(f"hambatan tinggi {', '.join(obstruction_types) or 'objek'} {obstruction_frac:.0%}; review kualitas")
            if stutter_frac > 0.10 or severe_stutter_frac > 0.10: reasons.append(f"indikasi patah/frame berulang {max(stutter_frac, severe_stutter_frac):.0%}; ditoleransi bila tidak berat")
            if unstable_frac > 0.20: reasons.append(f"getaran kamera {unstable_frac:.0%}; stabilisasi ringan otomatis bila aman")
            if takeoff_frac >= 0.10: reasons.append(f"ditolak: fase take-off/settling {takeoff_frac:.0%}")
            if scale_metrics.get("retreating"):
                reasons.append(f"kamera menjauh / target mengecil ({scale_metrics.get('change_pct')}%); tetap diterima selama target masih terlihat")
            reasons.append("titik diestimasi dari urutan temporal template" if not manual
                           else "titik dari pemetaan manual operator")
            od = float(object_density[ga:gb].mean()) if object_density is not None else None
            traffic = suggest_traffic(od) if od is not None else None
            imp = pmap[z["point_code"]].get("importance", 1.0)
            rec = float(np.clip((t_b - t_a), min_len, min(max_len, 4 + 4 * imp)))
            zone_scene_frames = [dict(row) for sample_time, row in zip(s.obj_t, s.obj_scene)
                                 if float(t_a) - 0.25 <= float(sample_time) <= float(t_b) + 0.25]
            target_profile = pmap[z["point_code"]].get("target_object_profile") or {}
            try:
                from .scene_relevance import score_detector_evidence
                detector_scene_evidence = score_detector_evidence(zone_scene_frames, target_profile)
            except Exception as scene_exc:
                detector_scene_evidence = None
                log.debug("Bukti objek target template dilewati: %s", scene_exc)
            target_scene_mismatch = bool(
                z.get("target_cues") and isinstance(detector_scene_evidence, dict)
                and int(detector_scene_evidence.get("frames_with_detector") or 0) >= 2
                and int(detector_scene_evidence.get("frames_with_target_objects") or 0) == 0
                and float(detector_scene_evidence.get("score") or detector_scene_evidence.get("density_score") or 0.0) < 0.08
            )
            # A clean but semantically wrong view (e.g. sea, mountain, trees,
            # birds without the configured road/port/traffic target) is not an
            # automatic editorial candidate.
            zone_cands.append({
                "point_code": z["point_code"], "point_name": z.get("point_name", point_name),
                "point_description": z.get("point_description", ""),
                "target_cues": z.get("target_cues", []), "exclude_cues": z.get("exclude_cues", []),
                "direction": z["direction"],
                "start": round(t_a, 3), "end": round(t_b, 3),
                "quality_score": round(qm, 4), "relevance_score": round(rm, 4),
                "stability_score": round(float(stability[ga:gb].mean()), 4),
                "motion_smoothness_score": round(smooth_match, 4),
                "motion_reference_match": round(style_match_mean, 4) if style_target is not None else None,
                "transition_reference_match": round(transition_match_mean, 4) if transition_target is not None else None,
                "temporal_continuity_score": round(temporal_continuity_mean, 4),
                "location_similarity_score": round(loc_match, 4),
                "sharpness_score": round(float(sharp[ga:gb].mean()), 4),
                "activity_score": round(float(activity[ga:gb].mean()), 4),
                "object_density": round(od, 3) if od is not None else None,
                "confidence": round(float(base_conf), 3),
                "recommended_duration": round(min(rec, t_b - t_a), 2),
                "reason": "; ".join(reasons),
                "traffic_suggestion": traffic,
                "traffic_suggestion_method": "OpenCV coarse object-density heuristic" if traffic else None,
                "needs_verification": not manual,
                "is_turnaround": any(e["point_code"] == z["point_code"] and t_a <= e["time"] <= t_b
                                     for e in events),
                "features": {"blur_fraction": round(blur_frac, 3), "mean_brightness": round(float(bright[ga:gb].mean()), 3),
                             "hist": [round(float(x), 5) for x in mh], "boundary_quality": round(boundary_mean, 4),
                             "sharpness_laplacian": round(float(sharp_abs[ga:gb].mean()), 2),
                             "obstruction_fraction": round(obstruction_frac, 3), "obstruction_types": obstruction_types,
                             "stutter_fraction": round(stutter_frac, 3), "severe_stutter_fraction": round(severe_stutter_frac, 3),
                             "hard_bad_fraction": round(hard_bad_fraction, 3),
                             "takeoff_fraction": round(takeoff_frac, 3), "unstable_fraction": round(unstable_frac, 3),
                             "camera_scale": scale_metrics,
                             "scene_color_evidence": {
                                 "green_fraction": round(float(np.mean(s.green_fraction[ga:gb])), 4),
                                 "blue_fraction": round(float(np.mean(s.blue_fraction[ga:gb])), 4),
                                 "model": "OpenCV HSV coarse scenery cue",
                             },
                             "retreating_motion_detected": bool(scale_metrics.get("retreating")),
                             "severe_stutter_fraction": round(float(severe_stutter[ga:gb].mean()), 3),
                             "good_edit_reference_match": round(float(good_edit_match[a:b].mean()), 4),
                             "bad_edit_reference_similarity": round(float(bad_edit_similarity[a:b].mean()), 4),
                             "eligible": bool(hard_bad_fraction <= 0.12 and takeoff_frac < 0.35 and
                                              obstruction_frac < 0.65 and stutter_frac <= 0.10
                                              and severe_stutter_frac <= 0.10 and unstable_frac <= 0.20),
                             "area_validation": "pending_local_vision" if z.get("target_cues") else "not_required",
                             "area_match_score": None, "area_review_notes": "" ,
                             "rejection_reasons": (["blur_or_autofocus"] if blur_frac > max_blur_fraction else []) +
                                                  (["takeoff_or_settling"] if takeoff_frac >= 0.10 else []) +
                                                  (["obstruction"] if obstruction_frac >= min(max_obstruction, 0.10) else []) +
                                                  (["stutter"] if stutter_frac > 0.10 or severe_stutter_frac > 0.10 else []) +
                                                  (["unstable_camera"] if unstable_frac > 0.20 else []) +
                                                  (["camera_retreating"] if scale_metrics.get("retreating") else []) +
                                                  (["wrong_monitoring_area"] if target_scene_mismatch else []),
                             "quality_flags": (["AUTOFOCUS_BLUR"] if blur_frac > max_blur_fraction else []) +
                                              (["TAKEOFF_OR_SETTLING"] if takeoff_frac >= 0.10 else []) +
                                              (["OBSTRUCTION"] if obstruction_frac >= min(max_obstruction, 0.10) else []) +
                                              (["FRAME_STUTTER"] if stutter_frac > 0.10 or severe_stutter_frac > 0.10 else []) +
                                              (["UNSTABLE_CAMERA"] if unstable_frac > 0.20 else []) +
                                              (["CAMERA_RETREATING"] if scale_metrics.get("retreating") else []) +
                                              (["WRONG_MONITORING_AREA"] if target_scene_mismatch else []),
                             "near_duplicate_scene_note": bool(near_duplicate_scene),
                             "target_scene_mismatch": target_scene_mismatch,
                             "requires_operator_review": False,
                             "review_recommended": bool(blur_frac > max_blur_fraction or hard_bad_fraction > 0.03 or
                                 takeoff_frac >= 0.10 or obstruction_frac >= 0.35 or stutter_frac > 0.10 or
                                 severe_stutter_frac > 0.10 or unstable_frac > 0.20 or scale_metrics.get("retreating") or target_scene_mismatch),
                             # Similar/overlapping clean alternatives are allowed; overlap alone is not a rejection.
                             "auto_select_eligible": bool(hard_bad_fraction <= 0.12 and takeoff_frac < 0.35
                                 and obstruction_frac < 0.65 and stutter_frac <= 0.10
                                 and severe_stutter_frac <= 0.10 and unstable_frac <= 0.20),
                             "boundary_quality": round(boundary_mean, 4), "source_fps": float(inp.source_fps or 0),
                             "detector_scene_evidence": detector_scene_evidence},
                "_hist": mh,
            })
        # Supplement normal score-ranked shots with explicit review windows around
        # every sustained blur/obstruction/stutter/take-off interval. These clips
        # are intentionally ineligible for automatic selection, but are preserved
        # for the operator to inspect, trim, and reselect later.
        # Include extended periods where the target cues do not match the
        # monitored scene. These may be useful alternative shots, but are always
        # marked WRONG_MONITORING_AREA / review-only rather than auto-selected.
        # The coarse relevance curve is also useful as a review cue when an area
        # template/object profile is not configured. It is not proof of a wrong
        # physical location, so mark unprofiled ranges as AREA_NOT_VERIFIED.
        # ``rel`` is already zone-local (created from activity[i0:i1]); only
        # the global defect array is sliced here. Re-slicing rel with i0/i1
        # shifts the index space and can produce an empty array for later zones.
        issue_mask = _build_zone_issue_mask((bad_sample | blurry)[i0:i1], rel, 0.16)
        issue_windows = _quality_issue_review_windows(
            issue_mask, sample_fps, min_len, max_len)
        supplemental_review_count = 0
        for issue_a, issue_b in issue_windows:
            ga, gb = i0 + issue_a, i0 + issue_b
            t_a = _snap_to_source_frame(float(times[ga]), float(inp.source_fps or 0))
            t_b = _snap_to_source_frame(min(float(times[gb - 1]) + 1.0 / sample_fps,
                                             float(z["end"]), duration), float(inp.source_fps or 0))
            if t_b - t_a < 0.8:
                continue
            # If a score-ranked shot already covers most of this defect, its
            # overlay is sufficient and another duplicate row is unnecessary.
            overlap = False
            for existing in zone_cands:
                inter = max(0.0, min(t_b, float(existing["end"])) - max(t_a, float(existing["start"])))
                if inter / max(0.1, min(t_b - t_a, float(existing["end"]) - float(existing["start"]))) >= 0.55:
                    existing_features = existing.get("features") if isinstance(existing.get("features"), dict) else {}
                    has_visible_review_overlay = bool(existing_features.get("requires_operator_review")
                        or existing_features.get("quality_flags") or existing_features.get("rejection_reasons"))
                    if has_visible_review_overlay:
                        overlap = True
                        break
            if overlap:
                continue
            blur_frac = float(blurry[ga:gb].mean())
            obstruction_frac = float(detector_obstruction[ga:gb].mean())
            stutter_frac = float(stutter[ga:gb].mean())
            takeoff_frac = float(takeoff_mask[ga:gb].mean())
            unstable_frac = float((stability[ga:gb] < 0.10).mean())
            low_area_relevance_fraction = float((rel[issue_a:issue_b] < 0.16).mean())
            scale_metrics = _segment_scale_metrics(s, ga, gb, t_b - t_a,
                                                   float(st.get("retreat_scale_ratio_threshold", 0.86)))
            obstruction_types = sorted({name for group in detector_obstruction_types[ga:gb] for name in group})
            # Compute evidence for this exact supplemental window before it is
            # used to decide whether the target scene is mismatched. The previous
            # order inspected an uninitialized/stale normal-candidate value.
            zone_scene_frames = [dict(row) for sample_time, row in zip(s.obj_t, s.obj_scene)
                                 if t_a - 0.25 <= float(sample_time) <= t_b + 0.25]
            try:
                from .scene_relevance import score_detector_evidence
                detector_scene_evidence = score_detector_evidence(
                    zone_scene_frames, pmap[z["point_code"]].get("target_object_profile") or {})
            except Exception:
                detector_scene_evidence = None
            flags = []
            rejection_reasons = []
            if blur_frac > 0.05:
                flags.append("AUTOFOCUS_BLUR"); rejection_reasons.append("blur")
            if obstruction_frac >= max_obstruction:
                flags.append("OBSTRUCTION"); rejection_reasons.append("obstruction")
            if stutter_frac > 0.10 or float(severe_stutter[ga:gb].mean()) > 0.10:
                flags.append("FRAME_STUTTER"); rejection_reasons.append("stutter")
            if takeoff_frac >= 0.10:
                flags.append("TAKEOFF_OR_SETTLING"); rejection_reasons.append("takeoff")
            if unstable_frac > 0.20:
                flags.append("UNSTABLE_CAMERA"); rejection_reasons.append("unstable_camera")
            if scale_metrics.get("retreating"):
                flags.append("CAMERA_RETREATING"); rejection_reasons.append("camera_retreating")
            detector_profile_mismatch = bool(
                z.get("target_cues") and isinstance(detector_scene_evidence, dict)
                and int(detector_scene_evidence.get("frames_with_detector") or 0) >= 2
                and int(detector_scene_evidence.get("frames_with_target_objects") or 0) == 0
                and float(detector_scene_evidence.get("score") or detector_scene_evidence.get("density_score") or 0.0) < 0.08
            )
            if low_area_relevance_fraction >= 0.50 and detector_profile_mismatch:
                flags.append("WRONG_MONITORING_AREA"); rejection_reasons.append("wrong_monitoring_area")
            elif low_area_relevance_fraction > 0.20:
                # Generic activity/centrality alone cannot prove exact scene identity.
                flags.append("AREA_NOT_VERIFIED"); rejection_reasons.append("area_not_verified")
            if not flags:
                flags.append("QUALITY_REVIEW")
            sharp_value = float(sharp[ga:gb].mean())
            q_value = float(quality[ga:gb].mean())
            rel_value = float(rel[issue_a:issue_b].mean())
            smooth_value = float(motion_smoothness[ga:gb].mean())
            activity_value = float(activity[ga:gb].mean())
            mh = H[ga:gb].mean(axis=0)
            mh = mh / (np.linalg.norm(mh) + 1e-9)
            od = float(object_density[ga:gb].mean()) if object_density is not None else None
            issue_features = {
                "eligible": False, "blur_fraction": round(blur_frac, 3),
                "obstruction_fraction": round(obstruction_frac, 3),
                "obstruction_types": obstruction_types,
                "stutter_fraction": round(stutter_frac, 3),
                "takeoff_fraction": round(takeoff_frac, 3),
                "unstable_fraction": round(unstable_frac, 3),
                "camera_scale": scale_metrics, "retreating_motion_detected": bool(scale_metrics.get("retreating")),
                "area_validation": ("wrong_or_low_relevance_review" if low_area_relevance_fraction >= 0.50 and z.get("target_cues")
                                    else "pending_review" if low_area_relevance_fraction > 0.20
                                    else "pending_local_vision" if z.get("target_cues") else "not_required"),
                "area_relevance_low_fraction": round(low_area_relevance_fraction, 3),
                "area_match_score": None, "area_review_notes": "",
                "rejection_reasons": rejection_reasons, "quality_flags": list(dict.fromkeys(flags)),
                "requires_operator_review": True, "auto_select_eligible": False,
                "detector_scene_evidence": detector_scene_evidence,
                "supplemental_review_candidate": True,
                "scene_color_evidence": {"green_fraction": round(float(np.mean(s.green_fraction[ga:gb])), 4),
                                         "blue_fraction": round(float(np.mean(s.blue_fraction[ga:gb])), 4),
                                         "model": "OpenCV HSV coarse scenery cue"},
            }
            reasons = "Kandidat review tambahan untuk rentang kualitas bermasalah: " + ", ".join(flags)
            if obstruction_types:
                reasons += " (" + ", ".join(obstruction_types) + ")"
            zone_cands.append({
                "point_code": z["point_code"], "point_name": z.get("point_name", point_name),
                "point_description": z.get("point_description", ""),
                "target_cues": list(z.get("target_cues") or []),
                "exclude_cues": list(z.get("exclude_cues") or []),
                "direction": z["direction"], "start": round(t_a, 3), "end": round(t_b, 3),
                "quality_score": round(q_value, 4), "relevance_score": round(rel_value, 4),
                "stability_score": round(float(stability[ga:gb].mean()), 4),
                "motion_smoothness_score": round(smooth_value, 4),
                "temporal_continuity_score": round(float(continuity_curve[ga:gb].mean()), 4),
                "sharpness_score": round(sharp_value, 4), "activity_score": round(activity_value, 4),
                "object_density": round(od, 3) if od is not None else None,
                "confidence": round(float(base_conf), 3),
                "recommended_duration": round(min(t_b - t_a, max(min_len, 3.0)), 2),
                "reason": reasons, "traffic_suggestion": suggest_traffic(od) if od is not None else None,
                "needs_verification": True, "is_turnaround": False,
                "candidate_status": "review_only_quality_flags", "features": issue_features,
                "_hist": mh,
            })
            supplemental_review_count += 1
        candidates.extend(zone_cands)
        candidate_generation_stats.append({
            "point_code": str(z["point_code"]), "direction": str(z["direction"]),
            "zone_seconds": round(float(zlen), 2), "candidate_capacity": int(candidate_limit),
            "candidate_generated": len(zone_cands), "supplemental_review_candidates": supplemental_review_count,
            "window_score_floor": round(float(adaptive_score_floor), 4),
            "distinct_scene_complexity": distinct_scenes,
        })
    # Global cap applies to actual cut-segment candidates, not to frame samples.
    # Round-robin selection protects point/direction coverage before filling by score.
    generated_candidate_count = len(candidates)
    candidate_pool_cap = max(1, min(40, int(st.get("max_candidate_segments", 40) or 40)))
    candidates, candidate_pool_control = _cap_candidate_pool(candidates, candidate_pool_cap)
    candidate_pool_control["generated_before_cap"] = generated_candidate_count
    candidate_pool_control["retained_before_model_passes"] = len(candidates)
    if candidate_pool_control["trimmed_candidates"]:
        warnings.append(
            f"Pool kandidat dibatasi {len(candidates)}/{generated_candidate_count}; "
            "pemilihan menjaga cakupan titik/arah dan memprioritaskan kualitas. Kandidat di luar batas tidak diteruskan ke model lanjutan."
        )
    # PASS 2/8: open only the promising time-marked ranges again and run
    # a focused region-detector inference; this is the source of real overlay boxes.
    focused_pass = _focused_detection_pass(
        inp.path, candidates, detector, should_stop, prog,
        max_candidates=10,
        samples_per_candidate=3)
    detection_snapshots = list(getattr(s, "detection_snapshots", []) or [])
    detection_snapshots.extend(focused_pass.get("snapshots") or [])
    detection_snapshots.sort(key=lambda item: (float(item.get("time") or 0), int(item.get("pass") or 1)))
    detection_snapshots = detection_snapshots[-1320:]
    if focused_pass.get("status") == "fallback_cv_review":
        warnings.append("PASS 2 selesai dengan focused review OpenCV; deteksi objek berbasis model belum aktif sehingga tidak ada bounding box AI.")
    elif focused_pass.get("status") == "skipped_no_detector":
        warnings.append("PASS 2 dilewati: detector model tidak tersedia. Metrik OpenCV PASS 1 dipakai ulang; tidak ada scan OpenCV duplikat.")
    elif focused_pass.get("status") != "done":
        warnings.append("PASS 2 tidak dapat menyelesaikan focused detector review; periksa decoder dan log analisis.")
    prog(0.62, "PASS 3/8 · Verifikasi multimodal kandidat, area, dan kondisi visual")

    # Optional pretrained models enrich the candidate evidence when their local
    # CPU runtime/checkpoints are ready. They never remove review candidates,
    # override operator choices, or enable auto-cut. RT-DETRv4-S/YOLOX-S remains the validated detector path.
    pretrained_info = {"available": False, "status": "optional_not_provisioned", "frames_scored": 0,
                       "message": "MobileNetV3-Small/Torch adalah evidence suite opsional; tidak dipasang saat startup atau analisis normal. Gunakan provisioning/retry secara eksplisit hanya saat RAM/disk mencukupi. RT-DETRv4-S/YOLOX-S tetap menjadi jalur deteksi."}
    pretrained_video_info = {"available": False, "status": "optional_not_provisioned", "scored": 0,
                             "message": "S3D Kinetics-400/Torch adalah evidence temporal opsional; tidak dipasang saat startup atau analisis normal. Aktifkan hanya melalui permintaan operator saat RAM dan CPU memiliki headroom. RT-DETRv4-S/YOLOX-S tetap menjadi jalur deteksi."}
    model_suite_info = {
        "preferred_backbone": "RT-DETRv4-S COCO + MobileNetV3-Small/ImageNet-1K (advisory)",
        "pretrained_visual_inference": pretrained_info,
        "video_temporal": pretrained_video_info,
        "torch_based_suites": "optional_operator_provisioning_only",
        "fallback": "YOLOX-S/OpenCV DNN detector + OpenCV temporal metrics",
    }
    if gpu_mode:
        try:
            from . import pretrained_visual_suite
            pretrained_info = pretrained_visual_suite.analyze_candidates(
                inp.path, candidates, max_candidates=8, frames_per_candidate=3)
            model_suite_info["pretrained_visual_inference"] = pretrained_info
            if pretrained_info.get("available"):
                log.info("MobileNetV3 memberi evidence pada %s kandidat (%s).",
                         pretrained_info.get("candidates_scored", 0), pretrained_info.get("device", "GPU"))
        except Exception as exc:  # noqa: BLE001 — optional model cannot stop Trimmer
            pretrained_info = {"available": False, "status": "runtime_error", "reason": str(exc)[:400],
                               "frames_scored": 0, "fallback_active": True}
            model_suite_info["pretrained_visual_inference"] = pretrained_info
            log.warning("MobileNetV3 tidak tersedia; memakai evidence inti: %s", exc)
        try:
            from . import video_temporal_suite
            pretrained_video_info = video_temporal_suite.analyze_candidates(
                inp.path, candidates, max_candidates=2)
            model_suite_info["video_temporal"] = pretrained_video_info
        except Exception as exc:  # noqa: BLE001 — temporal model is optional
            pretrained_video_info = {"available": False, "status": "runtime_error", "message": str(exc)[:400],
                                     "scored": 0}
            model_suite_info["video_temporal"] = pretrained_video_info
            log.warning("S3D tidak tersedia; memakai sinyal temporal inti: %s", exc)
    else:
        # These two suites are advisory and never required for auto-cut. On a
        # CPU-only 16 GB profile they would serialize extra model loads and frame
        # reads behind the production Trimmer. Defer them rather than lower the
        # primary detector or quality-audit sampling density.
        pretrained_info = {"available": False, "status": "deferred_cpu_resource_policy",
                           "frames_scored": 0, "fallback_active": True,
                           "message": "MobileNetV3 advisory ditunda pada CPU-only; bukti inti Trimmer tetap aktif."}
        pretrained_video_info = {"available": False, "status": "deferred_cpu_resource_policy", "scored": 0,
                                 "message": "S3D advisory ditunda pada CPU-only; tidak memblokir analisis atau auto-export."}
        model_suite_info["pretrained_visual_inference"] = pretrained_info
        model_suite_info["video_temporal"] = pretrained_video_info

    # Evaluasi maksimal 12 kandidat terbaik dengan temporal ONNX untuk menjaga waktu analisis.
    # Kandidat yang belum tervalidasi tetap dapat direview, tetapi tidak diblokir otomatis.
    temporal_model_summary = {"available": False, "auto_cut_ready": False}
    temporal_inference_count = 0
    temporal_runtime_failures = []
    try:
        from .shot_quality_model import score_clip_quality, status as temporal_status
        temporal_model_summary = temporal_status()
        if temporal_model_summary.get("available"):
            ranked_for_temporal = sorted(candidates, key=lambda c: (
                0.55 * float(c.get("quality_score") or 0.0)
                + 0.25 * float(c.get("stability_score") or 0.5)
                + 0.20 * float(c.get("relevance_score") or 0.0)
            ), reverse=True)[:8 if not gpu_mode else 12]
            for candidate in ranked_for_temporal:
                try:
                    scored = score_clip_quality(inp.path, float(candidate.get("start", 0)), float(candidate.get("end", 0)))
                except Exception as exc:
                    scored = {"available": False, "status": "runtime_error", "message": str(exc)[:180]}
                if scored.get("available"):
                    temporal_inference_count += 1
                    feats = candidate.setdefault("features", {})
                    feats["trained_shot_quality"] = scored
                    ready = bool(scored.get("auto_cut_ready") and temporal_model_summary.get("auto_cut_ready"))
                    if ready and scored.get("status") == "rejected":
                        feats["eligible"] = False
                        reason = "trained_shot_quality_rejected"
                        if reason not in feats.setdefault("rejection_reasons", []):
                            feats["rejection_reasons"].append(reason)
                    elif not ready:
                        reason = "trained_shot_quality_needs_review"
                        if reason not in feats.setdefault("review_notes", []):
                            feats["review_notes"].append(reason)
                    candidate["reason"] = (candidate.get("reason", "") +
                        f"; temporal model {scored.get('status')} (good={scored.get('good_probability')})")[:1200]
                elif scored.get("status") not in ("not_trained", "runtime_missing"):
                    message = str(scored.get("message") or scored.get("status"))[:160]
                    temporal_runtime_failures.append(message)
                    candidate.setdefault("features", {}).setdefault("review_notes", []).append(
                        "temporal_model_fallback: " + message)
    except Exception as exc:  # noqa: BLE001
        log.warning("Model temporal opsional tidak dijalankan: %s", exc)
    temporal_ready_and_ran = bool(temporal_model_summary.get("available")
                                  and temporal_model_summary.get("auto_cut_ready")
                                  and temporal_inference_count > 0)
    model_suite_info["temporal_quality_model"] = temporal_model_summary
    model_suite_info["temporal_inference_count"] = temporal_inference_count
    model_suite_info["temporal_runtime_failures"] = temporal_runtime_failures[:4]
    model_suite_info["selected_temporal_architecture"] = (
        temporal_model_summary.get("architecture") if temporal_ready_and_ran
        else (pretrained_video_info.get("model") if pretrained_video_info.get("available")
              else "OpenCV temporal signals + NanoDet object detections"))
    model_suite_info["temporal_auto_cut_enabled"] = temporal_ready_and_ran
    model_suite_info["detector_note"] = getattr(detector, "model_note", None)
    model_suite_info["detector_runtime_self_tested"] = bool(getattr(detector, "runtime_self_tested", False))
    model_suite_info["detector_video_preflight"] = st.get("_detector_preflight")

    # Opsional pemeriksaan semantik memakai Ollama Vision lokal (127.0.0.1 saja).
    # Ketika tidak tersedia, skor CV/ONNX tetap berjalan dan status tidak diklaim sebagai semantic AI.
    semantic_checked = 0
    semantic_frames_checked = 0
    try:
        from .ai_connectors import analyze_candidate_frames, get_config as get_ai_connector_config
        # Give the local vision model the complete target-point vocabulary for this
        # selected route. It can correct a temporal estimate when a clear visual scene
        # belongs to another point in the same monitoring template.
        available_template_points = [{
            "code": str(point.get("code")), "name": str(point.get("name") or point.get("code")),
            "description": str(point.get("description") or ""),
            "target_cues": list(point.get("target_cues") or []),
            "exclude_cues": list(point.get("exclude_cues") or []),
        } for point in (inp.template.get("points") or []) if point.get("code") != "H"]
        template_point_lookup = {str(point.get("code")): point for point in available_template_points}
        for candidate in candidates:
            candidate["_available_template_points"] = available_template_points
            bound_point = template_point_lookup.get(str(candidate.get("point_code") or ""))
            if bound_point:
                candidate["template_area_required"] = True
                candidate["target_cues"] = list(candidate.get("target_cues") or bound_point.get("target_cues") or [])
                candidate["exclude_cues"] = list(candidate.get("exclude_cues") or bound_point.get("exclude_cues") or [])
                candidate["template_point_name"] = bound_point.get("name")
                features = candidate.setdefault("features", {})
                features.setdefault("technical_eligible_before_area_gate", bool(features.get("eligible", True)))
                features.setdefault("technical_auto_select_before_area_gate", bool(features.get("auto_select_eligible", True)))
                features.setdefault("technical_review_before_area_gate", bool(features.get("requires_operator_review", False)))
        semantic_cfg = dict(get_ai_connector_config() or {})
        # Ollama Vision requests are synchronous. Bound the default adaptive budget
        # so a large candidate pool cannot trigger dozens of serial local-model calls.
        semantic_frame_cap = 40 if gpu_mode else 20  # 8 GPU / 4 CPU candidates x five ordered frames
        configured_semantic_cap = int(semantic_cfg.get("max_semantic_frames") or 0)
        semantic_cfg["max_semantic_frames"] = min(configured_semantic_cap, semantic_frame_cap) if configured_semantic_cap else semantic_frame_cap
        semantic_results = analyze_candidate_frames(inp.path, candidates, semantic_cfg)
        by_index = {int(x.get("candidate_index", -1)): x for x in semantic_results}
        semantic_checked = len(by_index)
        semantic_frames_checked = sum(int(x.get("frames_reviewed") or 0) for x in by_index.values())
        for ci, c in enumerate(candidates):
            sem = by_index.get(ci)
            if not sem:
                if c.get("target_cues") or c.get("template_area_required"):
                    feats = c.setdefault("features", {})
                    feats["area_validation"] = "pending_operator_review"
                    # Template points describe a specific transport monitoring area.
                    # Missing local Vision is not proof of a wrong location, but it is
                    # also not evidence that the area is correct: keep review-only.
                    feats["area_gate_blocked"] = True
                    feats["eligible"] = False
                    feats["auto_select_eligible"] = False
                    feats["requires_operator_review"] = True
                    feats["review_recommended"] = True
                    if "AREA_NOT_VERIFIED" not in feats.setdefault("quality_flags", []):
                        feats["quality_flags"].append("AREA_NOT_VERIFIED")
                    notes = feats.setdefault("review_notes", [])
                    if "area_not_verified" not in notes:
                        notes.append("area_not_verified")
                    c["needs_verification"] = True
                    c["reason"] = (c.get("reason", "") + "; area belum diverifikasi Vision; kandidat disimpan untuk review operator")[:1200]
                continue
            feats = c.setdefault("features", {})
            feats["semantic_review"] = {k: sem.get(k) for k in (
                "target_match", "matched_point_code", "best_point_match_score", "scene_labels", "target_notes",
                "obstruction_fraction", "obstruction_types", "flight_phase", "view_quality",
                "framing_distance", "target_coverage_fraction", "target_visibility", "camera_motion",
                "target_scale_trend", "composition_score", "weather_condition", "weather_confidence",
                "notes", "connector", "model", "frames_reviewed")}
            def _safe_sem_float(value, default=None):
                try:
                    number = float(value)
                    return number if np.isfinite(number) else default
                except (TypeError, ValueError, OverflowError):
                    return default
            target_match = float(np.clip(_safe_sem_float(sem.get("target_match"), 0.0), 0.0, 1.0))
            best_score = float(np.clip(_safe_sem_float(sem.get("best_point_match_score"), target_match), 0.0, 1.0))
            matched_code = str(sem.get("matched_point_code") or "")
            point_lookup = {str(point.get("code")): point for point in (inp.template.get("points") or []) if str(point.get("code")) != "H"}
            matched_point = point_lookup.get(matched_code)
            # Reassign a candidate to another existing route point only when the model
            # explicitly returns a valid point and strong visual evidence (>= 0.70).
            if matched_point and best_score >= 0.70 and best_score > target_match + 0.04:
                original_code = c.get("point_code")
                c["point_code"] = matched_code
                c["point_name"] = matched_point.get("name", matched_code)
                c["point_description"] = matched_point.get("description", "")
                c["target_cues"] = list(matched_point.get("target_cues") or [])
                c["exclude_cues"] = list(matched_point.get("exclude_cues") or [])
                c["is_turnaround"] = matched_code in (inp.template.get("turnarounds") or [])
                feats["semantic_point_remapped"] = True
                feats["semantic_original_point_code"] = original_code
                target_match = best_score
            else:
                feats["semantic_point_remapped"] = False
                if matched_point and matched_code == str(c.get("point_code")):
                    target_match = max(target_match, best_score)
            feats["area_match_score"] = round(target_match, 3)
            feats["area_review_notes"] = str(sem.get("target_notes") or sem.get("notes") or "")[:500]
            feats["area_scene_labels"] = list(sem.get("scene_labels") or [])
            if target_match >= 0.70:
                feats["area_validation"] = "matched_by_local_vision"
            elif target_match >= 0.45:
                feats["area_validation"] = "needs_operator_review"
                feats["area_gate_blocked"] = True
                feats["eligible"] = False
                feats["auto_select_eligible"] = False
                feats["requires_operator_review"] = True
                feats["review_recommended"] = True
                notes = feats.setdefault("review_notes", [])
                if "area_match_uncertain" not in notes:
                    notes.append("area_match_uncertain")
                c["needs_verification"] = True
                c["reason"] = (c.get("reason", "") + "; kecocokan area belum cukup kuat; perlu review operator: " +
                                feats["area_review_notes"])[:1200]
            else:
                # Confidence rendah tidak otomatis berarti lokasi salah (dapat berupa
                # sudut kamera, cuaca, atau frame yang tidak representatif). Tahan untuk review.
                feats["area_validation"] = "needs_operator_review"
                feats["area_gate_blocked"] = True
                feats["eligible"] = False
                feats["auto_select_eligible"] = False
                feats["requires_operator_review"] = True
                feats["review_recommended"] = True
                notes = feats.setdefault("review_notes", [])
                if "area_match_uncertain" not in notes:
                    notes.append("area_match_uncertain")
                c["needs_verification"] = True
                c["reason"] = (c.get("reason", "") + "; AI belum cukup yakin dengan kecocokan area; perlu review operator: " +
                                feats["area_review_notes"])[:1200]
            obstruction=max(_safe_sem_float(feats.get("obstruction_fraction"), 0.0),
                            _safe_sem_float(sem.get("obstruction_fraction"), 0.0))
            feats["obstruction_fraction"] = round(obstruction,3)
            feats["obstruction_types"] = sorted(set((feats.get("obstruction_types") or []) + (sem.get("obstruction_types") or [])))
            if sem.get("flight_phase") == "takeoff":
                feats["semantic_flight_phase"] = "takeoff_or_settling"
                feats["review_recommended"] = True
                feats.setdefault("review_notes", []).append("fase_takeoff_perlu_pemeriksaan_batas_segmen")
            framing = str(sem.get("framing_distance") or "unknown").casefold()
            camera_motion = str(sem.get("camera_motion") or "unknown").casefold()
            scale_trend = str(sem.get("target_scale_trend") or "unknown").casefold()
            def _optional_score(key):
                try: return max(0.0, min(1.0, float(sem.get(key)))) if sem.get(key) is not None else None
                except (TypeError, ValueError): return None
            target_coverage = _optional_score("target_coverage_fraction")
            target_visibility = _optional_score("target_visibility")
            composition_score = _optional_score("composition_score")
            scale_retreat = bool((feats.get("camera_scale") or {}).get("retreating"))
            semantic_retreat = camera_motion in {"retreating", "moving_away", "receding"} or scale_trend in {"shrinking", "decreasing"}
            framing_reasons = []
            # A distant view is acceptable unless measured target coverage/visibility is critically low.
            if target_coverage is not None and target_coverage < 0.035: framing_reasons.append("target_coverage_critically_small")
            if target_visibility is not None and target_visibility < 0.12: framing_reasons.append("target_visibility_critically_low")
            if composition_score is not None and composition_score < 0.12: framing_reasons.append("composition_unusable")
            if semantic_retreat or scale_retreat: feats["review_recommended"] = True
            semantic_flags = feats.setdefault("quality_flags", [])
            if target_visibility is not None and target_visibility < 0.30 and "LOW_TARGET_VISIBILITY" not in semantic_flags:
                semantic_flags.append("LOW_TARGET_VISIBILITY")
            if target_coverage is not None and target_coverage < 0.10 and "TARGET_TOO_SMALL_IN_FRAME" not in semantic_flags:
                semantic_flags.append("TARGET_TOO_SMALL_IN_FRAME")
            if framing_reasons and "FRAMING_NOT_FOCUSED" not in semantic_flags:
                semantic_flags.append("FRAMING_NOT_FOCUSED")
            if obstruction >= 0.35 and "OBSTRUCTION" not in semantic_flags:
                semantic_flags.append("OBSTRUCTION")
            if framing_reasons:
                # Low target coverage / distant framing is not proof of a wrong
                # monitoring area. Keep the candidate for dense temporal audit and
                # operator review; only strong area mismatch, severe obstruction,
                # or objectively unusable visual evidence may hard-reject it.
                feats["framing_validation"] = "needs_review"
                feats["review_recommended"] = True
                feats["requires_operator_review"] = True
                for reason in framing_reasons:
                    if reason not in feats.setdefault("review_notes", []): feats["review_notes"].append(reason)
            elif framing in {"usable", "acceptable", "good", "appropriate"} and target_match >= 0.70:
                feats["framing_validation"] = "passed"
            else:
                feats["framing_validation"] = "needs_review"
                feats["review_recommended"] = True
                c["needs_verification"] = True
                if "framing_not_verified" not in feats.setdefault("review_notes", []):
                    feats["review_notes"].append("framing_not_verified")
            sem_view_quality = _safe_sem_float(sem.get("view_quality"), None)
            if framing_reasons or obstruction >= max_obstruction or sem.get("flight_phase") == "takeoff" or (sem_view_quality is not None and sem_view_quality < 0.38):
                c["reason"] = (c.get("reason", "") + "; AI Vision meminta review framing: " +
                               ", ".join(framing_reasons or ["hambatan / kualitas / fase penerbangan"]) + "; " +
                               (sem.get("notes") or "periksa batas segmen dan visibilitas area"))[:1200]
            if obstruction >= 0.65 or (sem_view_quality is not None and sem_view_quality < 0.12):
                feats["eligible"] = False
                reasons=feats.setdefault("rejection_reasons", [])
                if obstruction >= max_obstruction and "semantic_obstruction" not in reasons: reasons.append("semantic_obstruction")
                if sem.get("flight_phase") == "takeoff" and "takeoff" not in reasons: reasons.append("takeoff")
                if sem_view_quality is not None and sem_view_quality < 0.12 and "low_view_quality" not in reasons: reasons.append("low_view_quality")
                c["reason"] = (c.get("reason","") + "; AI lokal: " + (sem.get("notes") or "view ditolak"))[:1200]
    except Exception as exc:  # noqa: BLE001
        log.warning("Pemeriksaan semantik lokal dilewati: %s", exc)

    # Gabungkan bukti deteksi objek COCO dan petunjuk warna/adegan OpenCV.
    # Ini gerbang relevansi template (bukan GPS/landmark detection). Kandidat yang hanya
    # berisi pepohonan, gunung, langit, atau laut tanpa bukti target tidak dipromosikan.
    try:
        from .scene_relevance import score_imagenet_evidence, combine_target_evidence, target_scene_confirms_area
        template_points = {str(point.get("code")): point for point in (inp.template.get("points") or [])}
        for candidate in candidates:
            features = candidate.setdefault("features", {})
            point = template_points.get(str(candidate.get("point_code")), {})
            profile = point.get("target_object_profile") or {}
            visual = features.get("pretrained_visual") or {}
            classifier_evidence = score_imagenet_evidence(visual.get("scene_categories"), profile)
            detector_evidence = features.get("detector_scene_evidence")
            color_evidence = features.get("scene_color_evidence")
            fit = combine_target_evidence(detector_evidence, classifier_evidence, color_evidence)
            if not candidate.get("target_cues"):
                continue
            if fit is None:
                fit = {"score": None, "state": "no_scene_model_evidence",
                       "reason": "Tidak ada bukti kelas objek/adegan dari detector atau MobileNet; perlu review operator.",
                       "is_exact_landmark_detection": False}
            semantic_area = str(features.get("area_validation") or "")
            semantic_match = float(features.get("area_match_score") or 0.0)
            if semantic_area == "matched_by_local_vision" and semantic_match >= 0.70:
                fit["state"] = "matched_by_local_vision"
                fit["score"] = max(float(fit.get("score") or 0.0), semantic_match)
                fit["reason"] = "Ollama Vision mengonfirmasi target area template."
            elif fit.get("state") == "rejected_wrong_area":
                # A strong classifier-backed out-of-scope landscape is a hard
                # mismatch (e.g. mountain/forest scenery for a traffic/port point).
                # Missing/weak evidence remains reviewable and is never a hard reject.
                features["area_validation"] = "rejected_wrong_area"
                features["eligible"] = False
                features["auto_select_eligible"] = False
                features["review_recommended"] = True
                features.setdefault("rejection_reasons", []).append("wrong_monitoring_area")
                features.setdefault("review_notes", []).append("high_confidence_wrong_scene")
                candidate["needs_verification"] = True
                candidate["candidate_status"] = "rejected_wrong_area"
                candidate["reason"] = (str(candidate.get("reason") or "") +
                    "; ditolak otomatis karena bukti adegan kuat tidak sesuai area pantauan")[:1200]
            elif target_scene_confirms_area(fit, minimum_score=0.58):
                if semantic_area != "matched_by_local_vision":
                    features["area_validation"] = (
                        "matched_by_detector_temporal"
                        if fit.get("state") == "matched_by_detector_temporal"
                        else "matched_by_pretrained_scene"
                    )
                features["area_match_score"] = round(float(fit["score"]), 3)
                features["area_validation_mode"] = (
                    "detector_temporal_category_not_landmark"
                    if fit.get("state") == "matched_by_detector_temporal"
                    else "pretrained_scene_plus_detector"
                )
                features["area_match_scope"] = str(fit.get("match_scope") or "transport_scene_category_not_exact_landmark")
                features["area_gate_blocked"] = False
                # A confirmed transport scene may release the area hold, but must
                # never override a pre-existing technical hard failure.
                if candidate.get("template_area_required"):
                    features["eligible"] = bool(features.get("technical_eligible_before_area_gate", False))
                    features["auto_select_eligible"] = bool(features.get("technical_auto_select_before_area_gate", False))
                    features["requires_operator_review"] = bool(features.get("technical_review_before_area_gate", False))
            else:
                if semantic_area != "matched_by_local_vision":
                    features["area_validation"] = "needs_operator_review"
                # A high scalar score is not enough: the explicit two-source area
                # confirmation flag is mandatory. Detector-only or classifier-only
                # evidence stays review-only and cannot enter automatic Trimmer output.
                features["area_gate_blocked"] = True
                features["eligible"] = False
                features["auto_select_eligible"] = False
                features["requires_operator_review"] = True
                features["review_recommended"] = True
                candidate["needs_verification"] = True
                if "template_target_weak" not in features.setdefault("review_notes", []):
                    features["review_notes"].append("template_target_weak")
                if fit.get("score") is not None:
                    features["area_match_score"] = round(float(fit["score"]), 3)
            features["target_scene_fit"] = fit
            if fit.get("state") == "rejected_wrong_area":
                flags = features.setdefault("quality_flags", [])
                if "WRONG_MONITORING_AREA" not in flags:
                    flags.append("WRONG_MONITORING_AREA")
                features["review_recommended"] = True
                features["eligible"] = False
                features["auto_select_eligible"] = False
                features.setdefault("rejection_reasons", []).append("wrong_monitoring_area")
                candidate["candidate_status"] = "rejected_wrong_area"
            elif features.get("eligible") is False:
                candidate["candidate_status"] = "review_only_quality_flags"
            else:
                candidate["candidate_status"] = "candidate_review_ready"
    except Exception as scene_exc:
        log.warning("Penilaian kecocokan template dilewati: %s", scene_exc)

    # PASS 4/8: final quality gate, ranking, overlap-tolerant selection, and
    # per-segment / whole-output duration recommendation.
    prog(0.80, "PASS 4/8 · Quality gate, pemilihan segmen, dan rekomendasi durasi")

    # Keep a visible, non-selectable diagnostic row for a template zone that had
    # enough elapsed time but produced no quality-valid window. This preserves
    # coverage diagnostics without fabricating a usable cut.
    for z in zones:
        has_row = any(c.get("point_code") == z.get("point_code") and
                      c.get("direction") == z.get("direction") for c in candidates)
        zone_duration = float(z.get("end", 0)) - float(z.get("start", 0))
        if has_row or zone_duration < min_len:
            continue
        candidates.append({
            "point_code": z["point_code"], "point_name": z.get("point_name", z["point_code"]),
            "point_description": z.get("point_description", ""),
            "target_cues": list(z.get("target_cues") or []),
            "exclude_cues": list(z.get("exclude_cues") or []),
            "direction": z["direction"], "start": round(float(z["start"]), 3),
            "end": round(float(z["end"]), 3), "quality_score": 0.0,
            "relevance_score": 0.0, "confidence": 0.0, "recommended_duration": 0.0,
            "candidate_status": "review_only_no_usable_window",
            "reason": "Zona terdeteksi dari urutan template, tetapi tidak ada jendela footage yang lolos quality gate. Baris ini hanya diagnostik dan tidak dapat masuk auto-cut.",
            "needs_verification": True,
            "features": {"eligible": False, "area_validation": "not_evaluated_no_usable_window",
                         "rejection_reasons": ["no_usable_quality_window"]},
        })

    # PASS 3 may add diagnostic rows for empty zones. Keep those within the same
    # global 40-row UI/pool ceiling as well; they are low-priority review-only rows.
    if len(candidates) > candidate_pool_cap:
        before_diagnostic_cap = len(candidates)
        candidates, _diagnostic_cap = _cap_candidate_pool(candidates, candidate_pool_cap)
        retained_ids = {id(candidate) for candidate in candidates}
        candidate_pool_control["diagnostic_rows_trimmed"] = before_diagnostic_cap - len(candidates)
        candidate_pool_control["retained_after_diagnostics"] = len(candidates)
    else:
        candidate_pool_control["diagnostic_rows_trimmed"] = 0
        candidate_pool_control["retained_after_diagnostics"] = len(candidates)

    for candidate_index, c in enumerate(candidates):
        c.setdefault("candidate_ref", f"candidate-{candidate_index + 1:04d}")
        features = c.setdefault("features", {})
        if features.get("eligible") is False:
            c.setdefault("candidate_status", "review_only_quality_flags")
            features["review_recommended"] = True
            features["auto_select_eligible"] = False
        else:
            c.setdefault("candidate_status", "candidate_review_ready")
            features.setdefault("auto_select_eligible", True)
        c.pop("_hist", None)
        c.pop("_available_template_points", None)

    # Rentang aman untuk pengisi timeline; tidak mengambil bagian yang sudah diketahui buruk.
    safe_mask = _build_auto_cut_safe_mask(bad_sample | blurry, sample_fps, 0.25)
    area_controlled = any(bool(z.get("target_cues")) for z in zones)
    if area_controlled:
        # Duration fillers must satisfy both technical quality AND affirmative
        # template-area evidence. A technically clean mountain/sea/tree interval
        # outside every confirmed transport candidate must never fill the output.
        area_match_mask = _build_template_area_confirmed_mask(times, candidates)
        safe_mask &= area_match_mask
    # Remove intervals rejected by technical or semantic checks.
    for c in candidates:
        f = c.get("features") or {}
        flags = {str(x).upper() for x in (f.get("quality_flags") or [])}
        blocks_auto_cut = (f.get("eligible") is False or f.get("auto_select_eligible") is False
                           or bool(flags - _AUTO_CUT_SOFT_QUALITY_FLAGS))
        if blocks_auto_cut:
            # Leave a 250 ms guard on both sides so boundary frames from a rejected
            # scene cannot leak into a neighbouring otherwise-good candidate.
            safe_mask[(times >= max(0.0, float(c["start"]) - 0.25))
                      & (times <= min(float(duration), float(c["end"]) + 0.25))] = False
    safe_intervals=[]; begin=None
    min_safe=max(min_len, float(st.get("safe_interval_min_seconds", min_len)))
    for ix, good in enumerate(safe_mask):
        if good and begin is None: begin=ix
        if begin is not None and (not good or ix==len(safe_mask)-1):
            end_ix=ix if not good else ix+1
            if end_ix-begin >= int(math.ceil(min_safe*sample_fps)):
                safe_intervals.append([round(float(times[begin]),3), round(float(min(duration,times[end_ix-1]+1/sample_fps)),3)])
            begin=None

    covered = {(c["point_code"], c["direction"]) for c in candidates
               if (c.get("features") or {}).get("eligible") is not False
               and c.get("candidate_status") != "review_only_no_usable_window"}
    missing = [f"{z['point_code']} ({'pergi' if z['direction'] == 'outbound' else 'kembali'})"
               for z in zones if (z["point_code"], z["direction"]) not in covered
               and (z["point_code"] != "H" or st.get("include_home_point"))]
    if missing:
        warnings.append("Titik tanpa footage layak: " + ", ".join(missing))
    retreat_count=sum(1 for c in candidates if (c.get("features") or {}).get("retreating_motion_detected") or
                      "camera_retreating" in ((c.get("features") or {}).get("rejection_reasons") or []))
    if retreat_count:
        warnings.append(f"{retreat_count} kandidat menunjukkan kamera menjauh; tetap dipertahankan selama objek/area masih terlihat dan tidak terlalu kecil.")
    rejected_count=sum(1 for c in candidates if (c.get("features") or {}).get("eligible") is False)
    if rejected_count: warnings.append(f"{rejected_count} kandidat tidak lolos gerbang kualitas/area untuk pemilihan otomatis; bukti dan metadata tetap disimpan untuk review operator. Blur, glitch, freeze, patahan timestamp, area pantauan yang tidak terkonfirmasi, dan framing yang tidak dapat diverifikasi tidak dipaksakan masuk hasil otomatis.")
    # AI-assisted segment and whole-output duration recommendations. The score is
    # an explainable composite of real model outputs (when available) and measured
    # visual/temporal signals; it is not presented as a trained duration predictor.
    duration_ranked = []
    for candidate in candidates:
        features = candidate.setdefault("features", {})
        span = max(0.0, float(candidate.get("end", 0)) - float(candidate.get("start", 0)))
        blocking_flags = {str(x).upper() for x in (features.get("quality_flags") or [])} - _AUTO_CUT_SOFT_QUALITY_FLAGS
        area_state_for_auto = str(features.get("area_validation") or "")
        target_fit_for_auto = features.get("target_scene_fit") or {}
        area_is_confirmed = (not candidate.get("template_area_required") or
            area_state_for_auto == "matched_by_local_vision" or
            (area_state_for_auto == "matched_by_pretrained_scene" and
             str(target_fit_for_auto.get("state") or "") == "matched_by_pretrained_scene" and
             float(target_fit_for_auto.get("score") or 0.0) >= 0.58) or
            (area_state_for_auto == "matched_by_detector_temporal" and
             str(target_fit_for_auto.get("state") or "") == "matched_by_detector_temporal" and
             target_fit_for_auto.get("detector_temporal_context_confirmed") is True and
             float(target_fit_for_auto.get("score") or 0.0) >= 0.62))
        if (span <= 0 or features.get("eligible") is not True
                or features.get("auto_select_eligible") is False
                or features.get("area_gate_blocked") is True or not area_is_confirmed
                or blocking_flags):
            continue
        feature_data = candidate.get("features") if isinstance(candidate.get("features"), dict) else {}
        semantic_data = feature_data.get("semantic_review") if isinstance(feature_data.get("semantic_review"), dict) else {}
        # Keep the original six normalized signals for the existing duration estimator.
        values = {
            "quality": float(candidate.get("quality_score") or 0),
            "stability": float(candidate.get("stability_score") or 0),
            "smoothness": float(candidate.get("motion_smoothness_score") or 0),
            "continuity": float(candidate.get("temporal_continuity_score") or 0),
            "relevance": float(candidate.get("relevance_score") or 0),
            "sharpness": float(candidate.get("sharpness_score") or 0),
        }
        raw_components = {
            "technical_quality": candidate.get("quality_score"),
            "sharpness": candidate.get("sharpness_score"),
            "camera_stability": candidate.get("stability_score"),
            "motion_smoothness": candidate.get("motion_smoothness_score"),
            "temporal_continuity": candidate.get("temporal_continuity_score"),
            "monitoring_relevance": candidate.get("relevance_score"),
            "area_match": feature_data.get("area_match_score", candidate.get("location_similarity_score")),
            "target_coverage": semantic_data.get("target_coverage_fraction"),
            "target_visibility": semantic_data.get("target_visibility"),
            "composition": semantic_data.get("composition_score"),
        }
        quality_weights = {
            "technical_quality": 0.16, "sharpness": 0.13, "camera_stability": 0.13,
            "motion_smoothness": 0.10, "temporal_continuity": 0.10,
            "monitoring_relevance": 0.12, "area_match": 0.10,
            "target_coverage": 0.06, "target_visibility": 0.06, "composition": 0.04,
        }
        normalized_components = {}
        weighted_sum = 0.0
        available_weight = 0.0
        for key, raw_value in raw_components.items():
            try:
                value = float(raw_value)
                if not np.isfinite(value):
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
            value = float(np.clip(value, 0.0, 1.0))
            normalized_components[key] = round(value * 100, 1)
            weighted_sum += value * quality_weights[key]
            available_weight += quality_weights[key]
        base_score = weighted_sum / available_weight if available_weight > 0 else 0.0
        penalty_components = {
            "blur": min(1.0, max(0.0, float(feature_data.get("blur_fraction") or 0.0))) * 0.18,
            "obstruction": min(1.0, max(0.0, float(feature_data.get("obstruction_fraction") or 0.0))) * 0.24,
            "stutter": min(1.0, max(0.0, float(feature_data.get("stutter_fraction") or 0.0))) * 0.12,
            "takeoff_landing": min(1.0, max(0.0, float(feature_data.get("takeoff_fraction") or 0.0))) * 0.16,
        }
        penalty_total = min(0.55, sum(penalty_components.values()))
        score = float(np.clip(base_score - penalty_total, 0, 1))
        candidate["quality_score_breakdown"] = {
            "version": "comprehensive_quality_v1", "components_percent": normalized_components,
            "weights": quality_weights, "available_weight_percent": round(available_weight * 100, 1),
            "evidence_coverage": round(available_weight / sum(quality_weights.values()), 3),
            "penalties_percent": {key: round(value * 100, 1) for key, value in penalty_components.items()},
            "total_penalty_percent": round(penalty_total * 100, 1),
            "note": "Bobot yang tidak memiliki bukti dinormalisasi keluar; skor bukan probabilitas kebenaran.",
        }
        imp = float((pmap.get(str(candidate.get("point_code"))) or {}).get("importance", 1.0) or 1.0)
        importance_bonus = float(np.clip((imp - 1.0) * 0.8, -0.6, 1.0))
        preferred = 3.0 + (7.5 * score) + importance_bonus
        recommended = float(np.clip(min(span, preferred), min(2.0, span), min(max_len, span)))
        candidate["recommended_duration"] = round(recommended, 2)
        candidate["recommended_duration_score"] = round(score, 3)
        candidate["overall_quality_percent"] = round(score * 100, 1)
        candidate["overall_quality_method"] = "comprehensive_weighted_visual_temporal_evidence_v1"
        candidate["recommended_duration_method"] = "weighted_visual_temporal_quality_relevance"
        candidate["recommended_duration_is_trained_model_prediction"] = False
        candidate["recommended_duration_reason"] = (
            f"Kualitas {values['quality']:.2f}; stabilitas {values['stability']:.2f}; "
            f"kehalusan {values['smoothness']:.2f}; kesinambungan {values['continuity']:.2f}; "
            f"relevansi {values['relevance']:.2f}; rentang tersedia {span:.1f} dtk.")
        candidate["recommendation_score"] = round(score, 4)
        candidate["overall_quality_percent"] = round(score * 100, 1)
        candidate["recommendation"] = {
            "status": "recommended" if score >= 0.65 else "review",
            "score_percent": round(score * 100, 1),
            "auto_select_allowed": True,
            "reason": candidate["recommended_duration_reason"],
            "checks": {"hard_quality_gate": "passed", "visual_evidence_coverage": candidate["quality_score_breakdown"]["evidence_coverage"]},
        }
        duration_ranked.append((score, candidate))
    # Also score rejected/review-only candidates so the operator can understand
    # why they were not recommended. A high composite score never overrides a
    # failed hard gate (blur, obstruction, instability, stutter, wrong area, etc.).
    for candidate in candidates:
        features = candidate.setdefault("features", {})
        if isinstance(candidate.get("recommendation"), dict):
            continue
        raw = {
            "technical_quality": candidate.get("quality_score"),
            "sharpness": candidate.get("sharpness_score"),
            "camera_stability": candidate.get("stability_score"),
            "motion_smoothness": candidate.get("motion_smoothness_score"),
            "temporal_continuity": candidate.get("temporal_continuity_score"),
            "monitoring_relevance": candidate.get("relevance_score"),
            "area_match": features.get("area_match_score", candidate.get("location_similarity_score")),
        }
        weights = {"technical_quality": .20, "sharpness": .14, "camera_stability": .16,
                   "motion_smoothness": .12, "temporal_continuity": .12,
                   "monitoring_relevance": .14, "area_match": .12}
        vals = {}
        weighted = total_weight = 0.0
        for key, value in raw.items():
            try:
                number = float(value)
                if not np.isfinite(number):
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
            number = float(np.clip(number, 0, 1))
            vals[key] = round(number * 100, 1)
            weighted += number * weights[key]
            total_weight += weights[key]
        base = weighted / total_weight if total_weight else 0.0
        penalties = {
            "blur": min(1.0, max(0.0, float(features.get("blur_fraction") or 0))) * .18,
            "obstruction": min(1.0, max(0.0, float(features.get("obstruction_fraction") or 0))) * .24,
            "stutter": min(1.0, max(0.0, float(features.get("stutter_fraction") or 0))) * .12,
            "takeoff_landing": min(1.0, max(0.0, float(features.get("takeoff_fraction") or 0))) * .16,
        }
        score = float(np.clip(base - min(.55, sum(penalties.values())), 0, 1))
        hard_reasons = list(features.get("rejection_reasons") or features.get("quality_flags") or [])
        if features.get("eligible") is False and not hard_reasons:
            hard_reasons.append("Tidak lolos gerbang kualitas/area atau bukti belum mencukupi")
        candidate["quality_score_breakdown"] = {
            "version": "comprehensive_quality_v1", "components_percent": vals,
            "weights": weights, "evidence_coverage": round(total_weight / sum(weights.values()), 3) if total_weight else 0,
            "penalties_percent": {key: round(value * 100, 1) for key, value in penalties.items()},
            "total_penalty_percent": round(min(.55, sum(penalties.values())) * 100, 1),
            "note": "Skor gabungan bukti, bukan probabilitas. Gerbang wajib selalu mengalahkan skor."}
        candidate["recommendation_score"] = round(score, 4)
        candidate["overall_quality_percent"] = round(score * 100, 1)
        eligible = features.get("eligible") is not False
        candidate["recommendation"] = {
            "status": "rejected" if features.get("eligible") is False else "auto_accepted",
            "score_percent": round(score * 100, 1),
            "auto_select_allowed": bool(eligible),
            "reason": "; ".join(hard_reasons) if hard_reasons else "Direkomendasikan dan dipilih otomatis; review operator bersifat opsional setelah hasil tersedia",
            "checks": {"hard_quality_gate": "failed" if features.get("eligible") is False else "passed_or_tolerated",
                       "visual_evidence_coverage": candidate["quality_score_breakdown"]["evidence_coverage"]},
        }
    duration_ranked.sort(key=lambda row: row[0], reverse=True)
    def _chosen_interval(row):
        start = float(row["start"])
        end = float(row["end"])
        span = float(row.get("recommended_duration") or (end - start))
        return start, min(end, start + span)

    chosen_for_duration = []
    chosen_source_intervals = []
    blocked_source_intervals = []
    boundary_guard = 0.25
    for candidate in candidates:
        features = candidate.get("features") or {}
        flags = {str(x).upper() for x in (features.get("quality_flags") or [])}
        if (features.get("eligible") is False or features.get("auto_select_eligible") is False
                or bool(flags - _AUTO_CUT_SOFT_QUALITY_FLAGS)):
            a = max(0.0, float(candidate.get("start") or 0) - boundary_guard)
            b = min(float(duration), float(candidate.get("end") or 0) + boundary_guard)
            if b > a:
                blocked_source_intervals.append((a, b))

    used_duration = 0.0
    for score, candidate in duration_ranked:
        if used_duration >= 60.0 - 0.05:
            break
        start0 = float(candidate.get("start") or 0)
        end0 = float(candidate.get("end") or 0)
        available = [(start0, end0)]
        for block_start, block_end in sorted(blocked_source_intervals + chosen_source_intervals):
            next_available = []
            for left, right in available:
                if block_end <= left or block_start >= right:
                    next_available.append((left, right))
                else:
                    if block_start > left:
                        next_available.append((left, min(right, block_start)))
                    if block_end < right:
                        next_available.append((max(left, block_end), right))
            available = [(a, b) for a, b in next_available if b - a >= min_len - 0.001]
            if not available:
                break
        if not available:
            continue
        left, right = max(available, key=lambda iv: (iv[1] - iv[0], -iv[0]))
        safe_span = right - left
        take = min(safe_span, float(candidate.get("recommended_duration") or safe_span), max_len, 60.0 - used_duration)
        if take < min_len - 0.001:
            continue
        clip_start = left + max(0.0, (safe_span - take) / 2.0)
        clip_end = clip_start + take
        selected_candidate = dict(candidate)
        selected_candidate["start"] = round(clip_start, 3)
        selected_candidate["end"] = round(clip_end, 3)
        selected_candidate["recommended_duration"] = round(take, 3)
        selected_candidate["source_candidate_interval"] = [round(start0, 3), round(end0, 3)]
        selected_candidate["quality_gate_excluded_overlap_seconds"] = round(max(0.0, (end0 - start0) - safe_span), 3)
        chosen_for_duration.append(selected_candidate)
        chosen_source_intervals.append((clip_start, clip_end))
        used_duration += take
    usable_capacity = round(sum(float(c.get("recommended_duration") or 0) for c in chosen_for_duration), 3)
    mean_duration_score = (float(np.mean([score for score, _ in duration_ranked[:max(1, min(8, len(duration_ranked)))] ]))
                           if duration_ranked else 0.0)
    target_raw = min(60.0, usable_capacity * (0.84 + 0.10 * mean_duration_score))
    # Final output choices are 15, 20, ... 60 seconds. A shorter source
    # capacity must not silently lower the requested production standard.
    target_duration = (max(15, min(60, int(round(target_raw / 5.0) * 5)))
                       if duration_ranked and usable_capacity >= 15.0 else 0)
    if duration_ranked and usable_capacity < 15.0:
        warnings.append(
            f"Footage layak non-overlap baru {usable_capacity:.1f} detik; belum cukup untuk target otomatis minimum 15 detik. "
            "Tambahkan footage atau lakukan pemilihan manual."
        )
    recommended_output_duration = {
        "seconds": target_duration, "quality_score": round(mean_duration_score, 3),
        "usable_candidate_count": len(chosen_for_duration),
        "usable_duration_seconds": round(usable_capacity, 2),
        "method": "strict_non_overlapping_quality_gated_intervals_and_composite_quality",
        "model_type": "AI-assisted composite scoring; not a separately trained duration regressor",
        "reason": ((f"Dihitung dari {len(chosen_for_duration)} kandidat layak tanpa overlap dan tanpa irisan dengan kandidat ditolak, "
                    f"kapasitas {usable_capacity:.1f} detik, dan skor kualitas gabungan {mean_duration_score:.2f}. "
                    "Operator tetap dapat menetapkan durasi target sendiri.") if target_duration else
                   f"Footage layak non-overlap baru {usable_capacity:.1f} detik; belum memenuhi minimum output 15 detik. Tambah footage atau lakukan seleksi manual."),
        "user_override_supported": True,
    }

    area_pending = sum(1 for c in candidates if (c.get("features") or {}).get("area_validation") == "pending_operator_review")
    area_uncertain = sum(1 for c in candidates if (c.get("features") or {}).get("area_validation") == "needs_operator_review")
    if area_pending:
        warnings.append(f"{area_pending} kandidat area belum diperiksa Ollama Vision. Kandidat ditahan untuk review area dan tidak masuk pemilihan otomatis.")
    if area_uncertain:
        warnings.append(f"{area_uncertain} kandidat memiliki kecocokan area yang belum meyakinkan; periksa bukti visual sebelum menyetujui hasil final.")
    area_rejected = sum(1 for c in candidates if (c.get("features") or {}).get("area_validation") == "rejected_wrong_area")
    if area_rejected:
        warnings.append(f"{area_rejected} kandidat ditolak karena pemandangan tidak menunjukkan target titik (misalnya hanya kapal/laut/gunung tanpa area operasi yang diminta).")
    if not safe_intervals:
        if area_controlled:
            warnings.append("Tidak ditemukan rentang yang sekaligus lolos kualitas teknis dan terkonfirmasi sesuai area simpul; pengisi durasi otomatis tidak mengambil scenery/area yang belum terbukti.")
        else:
            warnings.append("Tidak ditemukan rentang footage aman yang cukup panjang untuk mengisi durasi otomatis.")

    # kurva skor (ringkas, untuk grafik UI)
    stepc = max(1, len(times) // 600)
    curve = {"t": [round(float(x), 2) for x in times[::stepc]],
             "quality": [round(float(x), 3) for x in quality[::stepc]],
             "activity": [round(float(x), 3) for x in activity[::stepc]]}
    # PASS 5/8 · Adaptive-FPS technical quality audit on the retained candidate pool.
    prog(0.81, "PASS 5/8 · Menyusun audit kualitas kandidat")
    # PASS 1 covers the complete source timeline. PASS 5 adds denser checks only
    # inside the maximum 40 retained cut candidates; it does not re-run detection.
    try:
        import cv2
        q_arr = np.asarray(quality, dtype=np.float32).reshape(-1)
        a_arr = np.asarray(activity, dtype=np.float32).reshape(-1)
        q_mean = float(np.nanmean(q_arr)) if q_arr.size else 0.0
        a_mean = float(np.nanmean(a_arr)) if a_arr.size else 0.0
        q_spread = float(np.clip(np.nanstd(q_arr) / max(1e-6, abs(q_mean)), 0.0, 1.0)) if q_arr.size else 0.0
        a_spread = float(np.clip(np.nanstd(a_arr) / max(1e-6, abs(a_mean)), 0.0, 1.0)) if a_arr.size else 0.0
        scan_complexity = float(np.clip(0.42*q_spread + 0.38*a_spread + 0.20*np.clip(a_mean,0,1), 0.0, 1.0))
        motion_metric_width = 384
        quality_metric_width = 720
        # PASS 1 preserves broad discovery coverage. PASS 5 now decodes every
        # native source frame inside retained candidate intervals. The explicit
        # budget bounds CPU/RAM; intervals that do not fit are review-only, never
        # silently accepted from sparse samples.
        audit_sample_fps = 2.0 if source_duration >= 600 else 3.0 if source_duration >= 180 else 5.0
        # Retain the adaptive candidate-discovery rate as an explicit compatibility
        # and provenance field. PASS 5 itself audits every native frame in retained
        # intervals; this value does not replace or reduce that exhaustive audit.
        adaptive_candidate_fps = float(sample_fps)
        native_audit_budget = int(os.environ.get("DVP_PASS5_NATIVE_FRAME_BUDGET", st.get("pass5_native_frame_budget") or 30000))
        native_audit_budget = max(3000, min(180000, native_audit_budget))
        prog(0.81, "PASS 5/8 · Audit setiap frame kandidat pada FPS sumber")
        adaptive_profile = {
            "first_pass_complexity": round(scan_complexity, 4),
            "quality_metric_width_px": quality_metric_width,
            "motion_metric_width_px": motion_metric_width,
            "frame_quality_audit_mode": "native_fps_exhaustive_candidate_intervals_dual_resolution_quality",
            "frame_quality_audit_sample_fps": None,
            "frame_quality_audit_budget_frames": native_audit_budget, "candidate_rescan_limit": 40,
            "detector_reused_from_pass": 2, "duplicate_detector_inference_in_pass5": False,
            "sample_fps_ceiling": float(sample_fps), "adaptive_candidate_fps": adaptive_candidate_fps,
            "analysis_width_initial": int(width), "detector_fps_initial": float(detector_fps),
            "sampling_policy": policy,
            "global_detector_mode": "coarse_full_coverage_tiles",
            "global_detection_policy": production_profile,
            "focused_detection_policy": {"mode": "full_tile_coverage", "max_candidates": 10, "samples_per_candidate": 3,
                                         "max_base_samples": 30, "max_refinement_samples_per_candidate": 2},
            "min_segment_seconds_fixed": float(min_len),
            "max_segment_seconds_fixed": float(max_len),
            "sampling_accuracy_note": "PASS 1 covers the source timeline; PASS 5 requires every native source frame inside audited candidate intervals. Candidates beyond the frame budget remain review-only. Object detection is reused from PASS 2.",
            "decoder_timeout_policy": capture_timeout_policy(),
        }
        ranked_rescan = sorted(
            [c for c in candidates if (c.get("features") or {}).get("eligible") is True
             and (c.get("features") or {}).get("auto_select_eligible") is True],
            key=lambda c: (float(c.get("quality_score") or 0), float(c.get("sharpness_score") or 0),
                           float(c.get("confidence") or 0)), reverse=True)
        # Use a bounded FFmpeg decoder. OpenCV's default VideoCapture constructor
        # has no read timeout and could leave a worker blocked indefinitely in
        # CAP_PROP_POS_FRAMES/read/grab on damaged or problematic media.
        rescan_cap = open_capture(inp.path)
        source_fps_audit = float(rescan_cap.get(cv2.CAP_PROP_FPS) or 0.0) if rescan_cap.isOpened() else 0.0
        if not rescan_cap.isOpened() or not (1.0 <= source_fps_audit <= 240.0):
            raise RuntimeError("Decoder/fps sumber tidak siap untuk audit frame.")
        candidate_ranges = []
        for candidate in ranked_rescan:
            a = max(0.0, float(candidate.get("start") or 0.0))
            b = min(duration, max(a, float(candidate.get("end") or a)))
            if b-a < 0.5: continue
            first = max(0, int(math.floor(a * source_fps_audit)))
            last = max(first+1, int(math.ceil(b * source_fps_audit)))
            candidate_ranges.append((first, last, candidate))
        risk_scores = (np.asarray(blurry, dtype=float) * 1.0
                       + np.asarray(stutter, dtype=float) * 1.25
                       + np.asarray(bad_sample, dtype=float) * 1.25
                       + np.clip(1.0 - np.asarray(quality, dtype=float), 0.0, 1.0) * 0.5)
        planned_ranges, planned_global_frames = _build_bounded_quality_audit_plan(
            candidate_ranges, source_fps_audit, sample_fps=audit_sample_fps,
            risk_times=times, risk_scores=risk_scores,
            frame_exhaustive=True, max_unique_frames=native_audit_budget)
        risk_rows = [row[2].get("pass5_risk_audit") or {} for row in planned_ranges]
        adaptive_profile["risk_based_audit"] = {
            "high": sum(1 for row in risk_rows if row.get("level") == "high"),
            "medium": sum(1 for row in risk_rows if row.get("level") == "medium"),
            "low": sum(1 for row in risk_rows if row.get("level") == "low"),
            "selected_peaks": sum(int(row.get("selected_peaks") or 0) for row in risk_rows),
            "additional_frames": sum(int(row.get("additional_frames") or 0) for row in risk_rows),
            "planned_unique_frames": len(planned_global_frames),
        }
        audited_candidate_ids = {id(row[2]) for row in planned_ranges}
        skipped_by_budget = 0
        for candidate in ranked_rescan:
            if id(candidate) not in audited_candidate_ids:
                skipped_by_budget += 1
                budget_detail = candidate.get("pass5_budget_exceeded") or {}
                audit_skipped = {"status": "not_audited_native_frame_budget", "auto_cut_passed": False,
                                 "sampling_fps": 0.0, "source_fps": round(source_fps_audit, 3),
                                 "frame_budget": native_audit_budget, "budget_detail": budget_detail,
                                 "reason": "Seluruh frame kandidat tidak muat dalam anggaran audit native-FPS; kandidat wajib review dan tidak boleh auto-cut."}
                candidate["frame_quality_audit"] = audit_skipped
                candidate.setdefault("features", {})["frame_quality_audit"] = audit_skipped
                candidate["features"]["auto_select_eligible"] = False
                candidate["features"]["requires_operator_review"] = True
                candidate["features"].setdefault("quality_flags", []).append("PASS5_NATIVE_FRAME_BUDGET_EXCEEDED")
                candidate["candidate_status"] = "review_only_native_frame_budget"
        candidate_ranges = planned_ranges
        unique_frame_budget = len(planned_global_frames)
        metrics_by_frame = {}
        frames_scanned = 0
        current_frame_index = -1
        previous_audit_gray = None
        previous_audit_time = None
        # Keep per-frame blur/stutter/sharpness auditing exhaustive, but run the
        # expensive optical phase correlation at the original adaptive 2/3/5 FPS.
        motion_interval_frames = max(1, int(round(source_fps_audit / max(0.5, audit_sample_fps))))
        # PASS 5 reads a sparse, sorted set of candidate frames. Use verified
        # seeking across long gaps instead of decoding every native-FPS frame
        # between unrelated candidates. If the backend refuses a seek, bound
        # sequential fallback; incomplete evidence remains review-only.
        decoder_metrics = {
            "seek_attempts": 0, "seek_successes": 0, "seek_failures": 0,
            "seek_errors": 0, "bounded_fallback_rejections": 0,
            "frames_skipped_by_verified_seek": 0, "grabbed_frames": 0,
            "fallback_grab_frames": 0, "grab_failures": 0,
            "position_errors": 0, "stopped_during_advance": 0,
        }
        decoder_position_verified = True
        seek_gap_frames = max(1, int(round(source_fps_audit * 1.5)))
        max_fallback_grabs = max(1, int(round(source_fps_audit * 3.0)))
        decode_position_seconds = 0.0
        decode_read_seconds = 0.0
        quality_metrics_seconds = 0.0
        progress_interval = max(1, int(source_fps_audit * 2))
        for sample_index, frame_index in enumerate(planned_global_frames):
            if should_stop and should_stop():
                raise InterruptedError("Analisis dihentikan")
            # Report the frame about to be decoded, not only the previous
            # completed frame. If a native decoder call blocks, operations
            # telemetry points to the exact in-flight frame.
            if progress and sample_index % progress_interval == 0:
                progress(min(0.94, 0.72 + 0.22 * sample_index / max(1, len(planned_global_frames))),
                         f"PASS 5/8 · Membaca frame asli {sample_index + 1}/{len(planned_global_frames)}")
            target_frame_index = int(frame_index)
            # planned_global_frames is sorted and unique. Small gaps are advanced
            # sequentially; large gaps use exact frame seeking with a bounded
            # fallback. The source timestamp remains tied to the requested index.
            from .video_service import advance_capture
            position_started = time.perf_counter()
            positioned = advance_capture(
                rescan_cap, current_frame_index + 1, target_frame_index, should_stop,
                seek_gap=seek_gap_frames, max_fallback_grabs=max_fallback_grabs,
                metrics=decoder_metrics,
            )
            decode_position_seconds += time.perf_counter() - position_started
            if not positioned:
                decoder_position_verified = False
                break  # incomplete audit remains review-only
            read_started = time.perf_counter()
            ok_frame, frame = rescan_cap.read()
            decode_read_seconds += time.perf_counter() - read_started
            current_frame_index = target_frame_index
            if not ok_frame or frame is None or not frame.size:
                decoder_position_verified = False
                break  # do not label subsequent frames with an unverified decoder position
            metric_started = time.perf_counter()
            timestamp = frame_index / source_fps_audit
            # Sparse random seeking does not provide a reliable basis for freeze or
            # dropped-frame inference. Those temporal defects remain assessed from
            # PASS 1's continuous sample timeline; PASS 5 checks per-frame image quality.
            timestamp_gap = False
            h,w = frame.shape[:2]
            # Sharpness/edge metrics need enough native detail to reveal small
            # blur, compression smear and thin structures in distant transport
            # areas. The 384px motion image remains separate for phase correlation
            # and frame fingerprints, avoiding a large optical-flow cost.
            quality_gray, motion_gray = _quality_audit_views(
                frame, quality_width=quality_metric_width, motion_width=motion_metric_width)
            camera_motion_px_s = None
            camera_motion_response = None
            motion_sample_due = (sample_index % motion_interval_frames == 0
                                 or sample_index + 1 == len(planned_global_frames))
            if motion_sample_due:
                if previous_audit_gray is not None and previous_audit_time is not None:
                    delta_t = float(timestamp - previous_audit_time)
                    if 0.0 < delta_t <= 1.25:
                        try:
                            shift, response = cv2.phaseCorrelate(
                                previous_audit_gray.astype(np.float32), motion_gray.astype(np.float32))
                            response = float(response)
                            displacement = float(math.hypot(float(shift[0]), float(shift[1])))
                            if math.isfinite(response) and math.isfinite(displacement):
                                camera_motion_px_s = round(displacement / delta_t, 5)
                                camera_motion_response = round(response, 5)
                        except Exception:
                            camera_motion_px_s = None
                            camera_motion_response = None
                previous_audit_gray = motion_gray.copy()
                previous_audit_time = timestamp
            lap = float(cv2.Laplacian(quality_gray, cv2.CV_32F).var())
            gx = cv2.Sobel(quality_gray, cv2.CV_32F, 1, 0, ksize=3)
            gy = cv2.Sobel(quality_gray, cv2.CV_32F, 0, 1, ksize=3)
            ten = float(np.mean(gx*gx + gy*gy))
            edge_density = float(np.count_nonzero((np.abs(gx)+np.abs(gy)) > 50.0)/max(1,quality_gray.size))
            dh = cv2.resize(motion_gray, (9,8), interpolation=cv2.INTER_AREA)
            bits = (dh[:,1:] > dh[:,:-1]).reshape(-1)
            dhash = 0
            for bit in bits: dhash = (dhash << 1) | int(bool(bit))
            exact_tiny = cv2.resize(motion_gray, (64,36), interpolation=cv2.INTER_AREA)
            exact_hash = hashlib.sha1(exact_tiny.tobytes()).hexdigest()
            metrics_by_frame[frame_index] = {
                "time": round(timestamp,3), "sharpness": round(lap,3), "tenengrad": round(ten,3),
                "frame_hash": exact_hash, "perceptual_hash": int(dhash), "timestamp_gap": timestamp_gap,
                "identical_to_previous": False,
                "edge_density": round(edge_density,5), "brightness": round(float(quality_gray.mean())/255.0,5),
                "contrast": round(float(quality_gray.std())/128.0,5),
                "quality_metric_width_px": int(quality_gray.shape[1]),
                "motion_metric_width_px": int(motion_gray.shape[1]),
                "camera_motion_px_s": camera_motion_px_s,
                "camera_motion_response": camera_motion_response,
                "black_pixel_fraction": round(float(np.count_nonzero(quality_gray<=8))/max(1,quality_gray.size),5),
                "white_pixel_fraction": round(float(np.count_nonzero(quality_gray>=247))/max(1,quality_gray.size),5),
            }
            frames_scanned += 1
            quality_metrics_seconds += time.perf_counter() - metric_started
            if progress and ((sample_index + 1) % max(1, int(source_fps_audit * 2)) == 0 or sample_index + 1 == len(planned_global_frames)):
                progress(min(0.94, 0.72 + 0.22*(sample_index+1)/max(1,len(planned_global_frames))),
                         f"PASS 5/8 · Audit frame asli {sample_index+1}/{len(planned_global_frames)}")
        rescan_cap.release()
        decoder_metrics.update({
            "decoder_strategy": "verified_native_frame_scan_with_bounded_seek_between_candidate_windows",
            "seek_gap_seconds": round(seek_gap_frames / max(1.0, source_fps_audit), 3),
            "max_fallback_seconds": round(max_fallback_grabs / max(1.0, source_fps_audit), 3),
            "position_seconds": round(decode_position_seconds, 3),
            "read_seconds": round(decode_read_seconds, 3),
            "quality_metrics_seconds": round(quality_metrics_seconds, 3),
            "position_verified": bool(decoder_position_verified),
            "planned_samples": len(planned_global_frames),
            "decoded_samples": frames_scanned,
        })
        adaptive_profile["decoder_access"] = decoder_metrics
        if decoder_metrics["bounded_fallback_rejections"] or not decoder_position_verified:
            warnings.append(
                "PASS 5: posisi/hasil baca decoder tidak dapat diverifikasi dalam batas fallback; "
                "audit kandidat yang belum lengkap dipertahankan sebagai review-only, tanpa "
                "memaksakan decoding seluruh frame perantara."
            )
        reviewed_ranges = 0
        repaired_ranges = 0
        rejected_ranges = 0
        repair_alternatives = []
        for first,last,candidate,planned_indices in candidate_ranges:
            if should_stop and should_stop(): raise InterruptedError("Analisis dihentikan")
            samples = [metrics_by_frame[i] for i in planned_indices if i in metrics_by_frame]
            # Candidate boundaries may not align with the union sampling grid;
            # tolerate that one-frame phase offset without falsely marking a complete
            # sample set as incomplete.
            expected = len(planned_indices)
            audit = _summarize_frame_quality_audit(samples, expected,
                float(st.get("min_blur_laplacian_variance",25.0)), require_full_coverage=True)
            motion_audit = _summarize_drone_motion_audit(
                samples, float(candidate.get("start") or 0.0), float(candidate.get("end") or 0.0),
                stationary_threshold_px_s=float(st.get("drone_stationary_motion_threshold_px_s", 0.45)),
                stationary_limit_seconds=3.0)
            audit["drone_motion_audit"] = motion_audit
            audit["drone_stationary_detected"] = bool(motion_audit.get("stationary_detected"))
            audit["drone_motion_verified"] = bool(motion_audit.get("status") == "verified_motion")
            if motion_audit.get("stationary_detected"):
                audit["status"] = "rejected_drone_stationary_3s"
                audit["auto_cut_passed"] = False
                audit["requires_temporal_trim"] = False
                audit["tolerated_defects"] = False
            elif not motion_audit.get("auto_cut_allowed"):
                audit["status"] = "rejected_drone_motion_unverified"
                audit["auto_cut_passed"] = False
                audit["requires_temporal_trim"] = False
                audit["tolerated_defects"] = False
            audit["sampling_fps"] = round(len(samples) / max(0.5, (last-first) / source_fps_audit), 4)
            audit["source_fps"] = round(source_fps_audit, 3)
            audit["sampling_stride_frames"] = 1
            audit["sampling_mode"] = "native_fps_exhaustive_candidate_interval"
            audit["sampling_budget_total"] = int(native_audit_budget)
            audit["sampling_frames_video_total"] = int(frames_scanned)
            audit["sampling_confidence"] = "exact_native_frame_coverage_with_fail_closed_budget"
            audit["risk_based_sampling"] = copy.deepcopy(candidate.get("pass5_risk_audit") or {})
            audit["full_frame_audit"] = bool(audit.get("coverage_fraction") == 1.0 and len(samples) == expected)
            candidate["frame_quality_audit"] = audit
            features = candidate.setdefault("features", {})
            features["frame_quality_audit"] = audit
            if motion_audit.get("stationary_detected"):
                features["eligible"] = False
                features["auto_select_eligible"] = False
                features["requires_operator_review"] = True
                features["drone_stationary_detected"] = True
                features["drone_motion_audit"] = motion_audit
                features["quality_flags"] = list(dict.fromkeys(list(features.get("quality_flags") or []) + ["DRONE_STATIONARY_3S"]))
                features["rejection_reasons"] = list(dict.fromkeys(list(features.get("rejection_reasons") or []) + ["drone_stationary_at_least_3_seconds"]))
                candidate["candidate_status"] = "rejected_drone_stationary_3s"
            elif not motion_audit.get("auto_cut_allowed"):
                features["eligible"] = False
                features["auto_select_eligible"] = False
                features["requires_operator_review"] = True
                features["drone_motion_audit"] = motion_audit
                features["quality_flags"] = list(dict.fromkeys(list(features.get("quality_flags") or []) + ["DRONE_MOTION_UNVERIFIED"]))
                features["rejection_reasons"] = list(dict.fromkeys(list(features.get("rejection_reasons") or []) + ["drone_motion_not_verified_at_dense_audit"]))
                candidate["candidate_status"] = "review_only_drone_motion_unverified"
            original_start, original_end = float(candidate.get("start") or 0), float(candidate.get("end") or 0)
            # The complement of clean intervals is a global source-time exclusion
            # mask. Another overlapping candidate may not reintroduce these frames.
            clean_source = []
            for interval in audit.get("clean_intervals") or []:
                left = max(original_start, float(interval.get("start") or 0))
                right = min(original_end, float(interval.get("end") or 0))
                if right - left > 0.001:
                    clean_source.append((left, right))
            clean_source.sort()
            excluded_source = []
            cursor_source = original_start
            for left, right in clean_source:
                if left > cursor_source + 0.001:
                    excluded_source.append([round(cursor_source, 3), round(left, 3)])
                cursor_source = max(cursor_source, right)
            if cursor_source < original_end - 0.001:
                excluded_source.append([round(cursor_source, 3), round(original_end, 3)])
            candidate["quality_excluded_intervals"] = excluded_source
            features["quality_excluded_intervals"] = copy.deepcopy(excluded_source)
            viable, best = [], None
            if audit.get("status") == "repaired_by_temporal_trim":
                viable = [row for row in audit.get("clean_intervals", []) if float(row.get("duration") or 0) >= min_len]
                if viable:
                    best = max(viable, key=lambda row: (float(row["duration"]), int(row.get("frames") or 0)))
                    new_start = max(original_start, float(best["start"]))
                    new_end = min(original_end, float(best["end"]))
                    if new_end-new_start >= min_len:
                        candidate["quality_trim"] = {"original_start": round(original_start,3),
                            "original_end": round(original_end,3), "selected_clean_start": round(new_start,3),
                            "selected_clean_end": round(new_end,3),
                            "removed_seconds": round((original_end-original_start)-(new_end-new_start),3),
                            "reason": "blur/glitch/freeze/exposure/timestamp defect dipotong beserta guard 0.15 detik"}
                        features["quality_trim"] = dict(candidate["quality_trim"])
                        candidate["start"], candidate["end"] = round(new_start,3), round(new_end,3)
                        features["original_blur_fraction"] = features.get("blur_fraction", 0.0)
                        features["original_stutter_fraction"] = features.get("stutter_fraction", 0.0)
                        features["original_severe_stutter_fraction"] = features.get("severe_stutter_fraction", 0.0)
                        features["selected_interval_blur_fraction"] = 0.0
                        features["selected_interval_glitch_frames"] = 0
                        features["selected_interval_stutter_fraction"] = 0.0
                        # Downstream ranking reads only the physically selected clean interval;
                        # source-level defect rates remain preserved for audit traceability.
                        features["blur_fraction"] = 0.0
                        features["stutter_fraction"] = 0.0
                        features["severe_stutter_fraction"] = 0.0
                        features["quality_defects_removed"] = {
                            "blurred_frames": int(audit.get("blurred_frame_count") or 0),
                            "glitch_frames": int(audit.get("glitch_frame_count") or 0),
                            "guard_seconds": float(audit.get("guard_seconds") or 0.15),
                        }
                        source_flags = list(features.get("quality_flags") or [])
                        features["original_quality_flags"] = list(source_flags)
                        features["quality_flags"] = [flag for flag in source_flags
                            if str(flag).upper() not in {"AUTOFOCUS_BLUR", "DENSE_FRAME_BLUR_AUDIT", "DENSE_FRAME_GLITCH_AUDIT",
                                "FRAME_STUTTER", "DENSE_FRAME_STUTTER_AUDIT", "DENSE_FRAME_FREEZE_AUDIT"}]
                        features["eligible"] = True
                        features["auto_select_eligible"] = True
                        features["requires_operator_review"] = False
                        candidate["candidate_status"] = "accepted_after_quality_trim"
                        audit["selected_clean_interval"] = [round(new_start,3),round(new_end,3)]
                        audit["auto_cut_passed"] = True
                        repaired_ranges += 1
                    else:
                        audit["auto_cut_passed"] = False
                if not audit.get("auto_cut_passed"):
                    audit["status"] = "rejected_no_viable_clean_interval"
            if audit.get("status") in {"pass", "pass_with_tolerated_defects"}:
                candidate["candidate_status"] = "accepted_quality_verified"
                features["eligible"] = True
                features["auto_select_eligible"] = True
                features["requires_operator_review"] = False
            elif not audit.get("auto_cut_passed"):
                rejected_ranges += 1
                flags = list(features.get("quality_flags") or [])
                reasons = list(features.get("rejection_reasons") or [])
                for key,flag,reason in (("blurred_frame_count","DENSE_FRAME_BLUR_AUDIT","dense_frame_blur_audit"),
                                        ("glitch_frame_count","DENSE_FRAME_GLITCH_AUDIT","dense_frame_glitch_audit"),
                                        ("freeze_detected","DENSE_FRAME_FREEZE_AUDIT","dense_frame_freeze_audit"),
                                        ("timestamp_gap_count","DENSE_FRAME_STUTTER_AUDIT","dense_frame_timestamp_gap"),
                                        ("severely_underexposed_frame_count","DENSE_FRAME_SEVERE_UNDEREXPOSURE","dense_frame_severe_underexposure"),
                                        ("severely_overexposed_frame_count","DENSE_FRAME_SEVERE_OVEREXPOSURE","dense_frame_severe_overexposure")):
                    value = audit.get(key)
                    if value: flags.append(flag); reasons.append(reason)
                if audit.get("status")=="incomplete": flags.append("FRAME_QUALITY_AUDIT_INCOMPLETE"); reasons.append("frame_quality_audit_incomplete")
                features["quality_flags"] = list(dict.fromkeys(flags))
                features["rejection_reasons"] = list(dict.fromkeys(reasons))
                features["eligible"] = False
                features["auto_select_eligible"] = False
                features["review_recommended"] = True
                candidate["candidate_status"] = "rejected_quality"
            # Preserve the explicit drone-motion rejection reason; generic dense-frame
            # rejection must not overwrite this higher-priority hard gate.
            if motion_audit.get("stationary_detected"):
                candidate["candidate_status"] = "rejected_drone_stationary_3s"
                features["eligible"] = False
                features["auto_select_eligible"] = False
            elif not motion_audit.get("auto_cut_allowed"):
                candidate["candidate_status"] = "review_only_drone_motion_unverified"
                features["eligible"] = False
                features["auto_select_eligible"] = False
            if motion_audit.get("stationary_detected"):
                candidate["recommendation"] = {
                    "status": "rejected", "score_percent": float(candidate.get("overall_quality_percent") or 0),
                    "auto_select_allowed": False,
                    "reason": "Ditolak otomatis: drone/kamera terukur diam selama minimal 3.0 detik.",
                    "checks": {"drone_motion_hard_gate": "failed", "stationary_run_seconds": motion_audit.get("longest_stationary_run_seconds")}}
            elif not motion_audit.get("auto_cut_allowed"):
                candidate["recommendation"] = {
                    "status": "review_required", "score_percent": float(candidate.get("overall_quality_percent") or 0),
                    "auto_select_allowed": False,
                    "reason": "Gerak drone tidak dapat diverifikasi pada audit padat; kandidat tidak dipilih otomatis dan perlu review.",
                    "checks": {"drone_motion_hard_gate": "unverified", "valid_intervals": motion_audit.get("valid_motion_intervals")}}
            # Last-resort footage is preserved only for operator review. It is
            # never promoted into automatic output merely to meet the 10-second
            # delivery target. This preserves source evidence without weakening QA.
            tiny_defect_fallback = bool(
                audit.get("status") in {"rejected", "rejected_no_viable_clean_interval"}
                and audit.get("coverage_fraction", 0) >= 0.985
                and audit.get("bad_frame_fraction", 1) <= 0.06
                and int(audit.get("blurred_frame_count") or 0) == 0
                and int(audit.get("glitch_frame_count") or 0) == 0
                and int(audit.get("timestamp_gap_count") or 0) <= 1
                and int(audit.get("severely_underexposed_frame_count") or 0) == 0
                and int(audit.get("severely_overexposed_frame_count") or 0) == 0
                and not audit.get("freeze_detected")
                and not audit.get("drone_stationary_detected")
                and audit.get("drone_motion_verified") is True
                and int(audit.get("longest_identical_frame_repeat_run") or 0) <= 2
            )
            if tiny_defect_fallback:
                audit["status"] = "review_only_tiny_defect"
                audit["fallback_only"] = True
                audit["auto_cut_passed"] = False
                features["eligible"] = False
                features["auto_select_eligible"] = False
                features["fallback_only"] = True
                features["requires_operator_review"] = True
                features["review_recommended"] = True
                features["quality_flags"] = list(dict.fromkeys(list(features.get("quality_flags") or []) + ["LAST_RESORT_TINY_DEFECT_REVIEW_ONLY"]))
                candidate["candidate_status"] = "review_only_tiny_defect"
            # Keep every sufficiently long clean subrange as its own non-overlapping
            # alternative. This avoids throwing away a second good section after a brief glitch.
            if audit.get("status") == "repaired_by_temporal_trim" and best is not None:
                for alt_index, interval in enumerate(viable):
                    if interval is best:
                        continue
                    alt_start = max(original_start, float(interval["start"]))
                    alt_end = min(original_end, float(interval["end"]))
                    if alt_end-alt_start < min_len:
                        continue
                    clone = copy.deepcopy(candidate)
                    clone["candidate_ref"] = f"{candidate.get('candidate_ref','candidate')}-clean-{alt_index+1}"
                    clone["start"], clone["end"] = round(alt_start,3), round(alt_end,3)
                    clone["recommended_duration"] = round(min(alt_end-alt_start, float(candidate.get("recommended_duration") or (alt_end-alt_start))),3)
                    clone_trim = {"original_start": round(original_start,3), "original_end": round(original_end,3),
                        "selected_clean_start": round(alt_start,3), "selected_clean_end": round(alt_end,3),
                        "removed_seconds": round((original_end-original_start)-(alt_end-alt_start),3),
                        "reason": "rentang bersih alternatif setelah defect lokal dipotong"}
                    clone["quality_trim"] = clone_trim
                    clone_features = clone.setdefault("features", {})
                    clone_features["quality_trim"] = dict(clone_trim)
                    clone_features["frame_quality_audit"]["selected_clean_interval"] = [round(alt_start,3),round(alt_end,3)]
                    clone["candidate_status"] = "accepted_after_quality_trim"
                    repair_alternatives.append((clone, float(clone.get("recommendation_score") or clone.get("quality_score") or 0.0)))
            candidate["adaptive_rescan"] = {"frames_reviewed": len(samples), "frame_quality_audit": audit,
                "risk_based_sampling": copy.deepcopy(candidate.get("pass5_risk_audit") or {}),
                "mean_sharpness_laplacian": round(float(np.mean([x["sharpness"] for x in samples])),3) if samples else 0,
                "mean_tenengrad": round(float(np.mean([x["tenengrad"] for x in samples])),3) if samples else 0,
                "mean_edge_density": round(float(np.mean([x["edge_density"] for x in samples])),5) if samples else 0,
                "mean_brightness": round(float(np.mean([x["brightness"] for x in samples])),5) if samples else 0,
                "mean_contrast": round(float(np.mean([x["contrast"] for x in samples])),5) if samples else 0,
                "quality_metric_width_px": quality_metric_width, "motion_metric_width_px": motion_metric_width,
                "detector_reused_from_pass": 2}
            reviewed_ranges += 1
        for alternative, alternative_score in repair_alternatives:
            candidates.append(alternative)
            duration_ranked.append((alternative_score, alternative))
        if len(candidates) > candidate_pool_cap:
            before_repair_cap = len(candidates)
            candidates, post_repair_cap = _cap_candidate_pool(candidates, candidate_pool_cap)
            retained_object_ids = {id(candidate) for candidate in candidates}
            duration_ranked = [row for row in duration_ranked if id(row[1]) in retained_object_ids]
            candidate_pool_control["repair_alternatives_generated"] = len(repair_alternatives)
            candidate_pool_control["repair_candidates_trimmed"] = before_repair_cap - len(candidates)
            candidate_pool_control["retained_after_quality_repair"] = len(candidates)
        else:
            candidate_pool_control["repair_alternatives_generated"] = len(repair_alternatives)
            candidate_pool_control["repair_candidates_trimmed"] = 0
            candidate_pool_control["retained_after_quality_repair"] = len(candidates)
        duration_ranked.sort(key=lambda row: float(row[0]), reverse=True)
        audit_complete = bool(decoder_position_verified and frames_scanned == unique_frame_budget)
        native_budget_skips = sum(1 for candidate in ranked_rescan if candidate.get("pass5_budget_exceeded"))
        adaptive_rescan = {"status": "done" if reviewed_ranges == len(candidate_ranges) and audit_complete and not native_budget_skips else "partial",
            "candidate_ranges": reviewed_ranges, "candidate_ranges_total": len(candidate_ranges),
            "candidate_ranges_skipped_budget": skipped_by_budget,
            "frames_reviewed": frames_scanned, "frame_audit_budget_frames": unique_frame_budget,
            "frames_missing": max(0, unique_frame_budget - frames_scanned),
            "unique_source_frames": frames_scanned, "overlapping_range_decode_savings": 0,
            "repaired_ranges": repaired_ranges, "rejected_ranges": rejected_ranges,
            "object_detections": 0, "object_labels": {}, "detector_used": False,
            "detector_evidence_reused_from_pass2": True, "profile": adaptive_profile,
            "reason": (f"Audit kualitas memeriksa {frames_scanned} frame unik pada {len(candidate_ranges)} kandidat eligible "
                       f"dengan target {audit_sample_fps:.0f} FPS. PASS 1 tetap memberi cakupan temporal seluruh video; "
                       f"deteksi objek dipakai ulang dari PASS 2. {repaired_ranges} rentang dipangkas, {rejected_ranges} ditolak. "
                       f"Metrik ketajaman/area {quality_metric_width}px; metrik gerak/fingerprint {motion_metric_width}px."),
            "sampling_fps_target": round(source_fps_audit, 3), "sampling_stride_frames": 1,
            "full_frame_audit": True, "max_samples_enforced": native_audit_budget,
            "native_frame_budget_skips": native_budget_skips,
            "sampling_confidence": "native_fps_exhaustive_candidate_intervals_fail_closed"}
    except InterruptedError:
        raise
    except Exception as exc:
        try: rescan_cap.release()
        except Exception: pass
        adaptive_rescan = {"status":"partial", "candidate_ranges":0, "frames_reviewed":0,
                           "profile":adaptive_profile if 'adaptive_profile' in locals() else {},
                           "reason":f"Rescan adaptif tidak lengkap: {str(exc)[:220]}"}
        warnings.append(adaptive_rescan["reason"])

    # Fail closed regardless of decoder/runtime errors: no candidate without a
    # completed temporal quality audit may enter the automatic final cut.
    for candidate in candidates:
        features = candidate.setdefault("features", {})
        if features.get("auto_select_eligible") is True and not isinstance(candidate.get("frame_quality_audit"), dict):
            features["eligible"] = False
            features["auto_select_eligible"] = False
            features["review_recommended"] = True
            features["quality_flags"] = list(dict.fromkeys(list(features.get("quality_flags") or []) + ["FRAME_QUALITY_AUDIT_NOT_RUN"]))
            features["rejection_reasons"] = list(dict.fromkeys(list(features.get("rejection_reasons") or []) + ["frame_quality_audit_not_run"]))
            candidate["candidate_status"] = "candidate_review_ready"

    # Rebuild selected clips from the post-audit candidate ranges. This prevents
    # a pre-audit pick from retaining the removed blur/glitch interval and allows
    # a single clean segment to remain exportable with a shorter actual duration.
    candidate_by_ref = {str(c.get("candidate_ref")): c for c in candidates}
    blocked_after_audit = []
    for c in candidates:
        fx = c.get("features") or {}
        flags = {str(x).upper() for x in (fx.get("quality_flags") or [])} - _AUTO_CUT_SOFT_QUALITY_FLAGS
        for excluded in (c.get("quality_excluded_intervals") or fx.get("quality_excluded_intervals") or []):
            try:
                left, right = float(excluded[0]), float(excluded[1])
                if right > left:
                    blocked_after_audit.append((max(0.0, left - 0.15), min(float(duration), right + 0.15)))
            except (TypeError, ValueError, IndexError):
                continue
        if (fx.get("eligible") is False or fx.get("auto_select_eligible") is False
                or flags):
            blocked_after_audit.append((max(0.0,float(c.get("start") or 0)-0.25),
                                        min(float(duration),float(c.get("end") or 0)+0.25)))
    rebuilt, used_after_audit, used_after_duration = [], [], 0.0
    try:
        from .selection_service import is_duplicate as _is_same_angle_duplicate
    except Exception:
        _is_same_angle_duplicate = None
    rebuilt_angle_candidates = []
    for score, source_candidate in duration_ranked:
        ref = str(source_candidate.get("candidate_ref") or "")
        c = candidate_by_ref.get(ref, source_candidate)
        fx = c.get("features") or {}
        if fx.get("fallback_only"):
            continue
        # The editorial timeline must not create two adjacent cuts from the same
        # camera angle merely because PASS-1 emitted two neighbouring windows.
        # Keep the higher-scoring verified shot; the unused candidate remains in
        # the review pool with its original evidence and timestamps.
        source_scoped_candidate = dict(c)
        source_scoped_candidate.setdefault("video_id", str(inp.video_id or inp.path))
        if _is_same_angle_duplicate and any(_is_same_angle_duplicate(source_scoped_candidate, prior)
                                             for prior in rebuilt_angle_candidates):
            c.setdefault("editorial_review_flags", []).append("ADJACENT_SAME_ANGLE_DUPLICATE")
            c["candidate_status"] = "review_only_adjacent_same_angle_duplicate"
            continue
        if (fx.get("eligible") is not True or fx.get("auto_select_eligible") is False
                or not (c.get("frame_quality_audit") or {}).get("auto_cut_passed")):
            continue
        a0,b0=float(c.get("start") or 0),float(c.get("end") or 0)
        available=[(a0,b0)]
        for left_block,right_block in sorted(blocked_after_audit+used_after_audit):
            nxt=[]
            for left,right in available:
                if right_block<=left or left_block>=right: nxt.append((left,right))
                else:
                    if left_block>left: nxt.append((left,min(right,left_block)))
                    if right_block<right: nxt.append((max(left,right_block),right))
            available=[(x,y) for x,y in nxt if y-x>=min_len-0.001]
            if not available: break
        if not available: continue
        left,right=max(available,key=lambda iv:(iv[1]-iv[0],-iv[0]))
        take=min(right-left,float(c.get("recommended_duration") or (right-left)),max_len,60.0-used_after_duration)
        if take<min_len-0.001: continue
        start_pick=left+max(0.0,(right-left-take)/2.0)
        item=dict(c); item["start"]=round(start_pick,3); item["end"]=round(start_pick+take,3)
        item["recommended_duration"]=round(take,3)
        item["source_candidate_interval"]=[round(a0,3),round(b0,3)]
        item.setdefault("video_id", str(inp.video_id or inp.path))
        rebuilt.append(item); rebuilt_angle_candidates.append(source_scoped_candidate)
        used_after_audit.append((start_pick,start_pick+take)); used_after_duration+=take
        if used_after_duration>=60.0-0.05: break
    # No low-quality or unverified footage may be inserted merely to meet the
    # minimum output duration. Review-only candidates remain available to the
    # operator, while automatic output uses only clean, area-confirmed intervals.
    if used_after_duration < min_len - 0.05:
        warnings.append("Footage bersih yang lolos seluruh quality gate belum mencapai durasi minimum. Sistem tidak memaksakan segmen blur, patah-patah, area salah, atau kandidat review-only ke hasil otomatis.")
    chosen_for_duration = rebuilt
    usable_capacity = round(sum(float(c.get("recommended_duration") or 0) for c in chosen_for_duration),3)
    mean_duration_score = (float(np.mean([score for score,c in duration_ranked[:max(1,min(8,len(duration_ranked)))]]))
                           if duration_ranked else 0.0)
    target_raw = min(60.0, usable_capacity*(0.84+0.10*mean_duration_score))
    # Final delivery duration is restricted to 15–60 seconds. Do not create a
    # shorter automatic draft just to fill the minimum; leave it for review.
    target_duration = (max(15,min(60,int(round(target_raw/5.0)*5)))
                       if usable_capacity >= 15.0 else 0)
    fallback_used_count = 0
    recommended_output_duration = {"seconds":target_duration,"quality_score":round(mean_duration_score,3),
        "usable_candidate_count":len(chosen_for_duration),"usable_duration_seconds":round(usable_capacity,2),
        "method":"post_dense_audit_non_overlapping_quality_gated_intervals",
        "model_type":"AI-assisted composite scoring; not a separately trained duration regressor",
        "fallback_tolerated_count":fallback_used_count,
        "reason":(f"{len(chosen_for_duration)} segmen menyediakan {usable_capacity:.1f} detik; "
                  + (f"{fallback_used_count} segmen memakai toleransi defect sangat singkat sebagai opsi terakhir. " if fallback_used_count else "seluruh pilihan berasal dari footage bersih yang lolos audit. ")
                  + ("Footage bersih belum mencapai minimum 15 detik; tidak ditambah footage buruk." if usable_capacity<15 else "Rentang dipilih setelah audit kualitas dan pemeriksaan non-overlap.")),
        "user_override_supported":True,"short_export_allowed":False}
    if 0 < usable_capacity < 15:
        warnings.append(f"Hanya {usable_capacity:.1f} detik footage bersih tersedia; belum cukup untuk output otomatis minimum 15 detik. Kandidat tetap tersedia untuk review manual.")
    prog(0.97, "Rekonsiliasi kandidat bersih dan preflight ekspor")

    # PASS 6/8 · Keep overlap alternatives only among clean candidates. A good
    prog(0.90, "PASS 6/8 · Rekonsiliasi kandidat overlap dan segmen tertolak")
    # candidate must never be grouped with a rejected/review-only interval.
    overlap_groups = []
    clean_candidates = [c for c in candidates
                        if isinstance((c.get("features") or {}).get("frame_quality_audit"), dict)
                        and (c.get("features") or {}).get("frame_quality_audit", {}).get("auto_cut_passed") is True
                        and not (c.get("features") or {}).get("fallback_only")
                        and (c.get("features") or {}).get("eligible") is True
                        and (c.get("features") or {}).get("auto_select_eligible") is True
                        and not ({str(x).upper() for x in ((c.get("features") or {}).get("quality_flags") or [])} - _AUTO_CUT_SOFT_QUALITY_FLAGS)]
    for idx, candidate in enumerate(candidates):
        candidate["candidate_ref"] = str(candidate.get("candidate_ref") or f"candidate-{idx + 1:04d}")
    assigned = set()
    for i, candidate in enumerate(clean_candidates):
        if i in assigned:
            continue
        a0, b0 = float(candidate.get("start") or 0), float(candidate.get("end") or 0)
        members = [i]
        for j in range(i + 1, len(clean_candidates)):
            other = clean_candidates[j]
            a1, b1 = float(other.get("start") or 0), float(other.get("end") or 0)
            overlap = max(0.0, min(b0, b1) - max(a0, a1))
            min_span = max(0.1, min(b0 - a0, b1 - a1))
            if overlap >= 0.15 * min_span:
                members.append(j)
        if len(members) > 1:
            group_id = f"overlap-{len(overlap_groups) + 1:04d}"
            refs = [clean_candidates[k]["candidate_ref"] for k in members]
            overlap_groups.append({"group_id": group_id, "candidate_refs": refs,
                                   "start": round(min(float(clean_candidates[k].get("start") or 0) for k in members), 3),
                                   "end": round(max(float(clean_candidates[k].get("end") or 0) for k in members), 3),
                                   "selection": "clean_non_rejected_alternatives_only"})
            for k in members:
                clean_candidates[k]["overlap_group"] = group_id
                clean_candidates[k]["overlap_alternatives"] = [ref for ref in refs if ref != clean_candidates[k]["candidate_ref"]]
                clean_candidates[k]["overlap_review_available"] = True
                assigned.add(k)
    overlap_review = {"status": "done", "groups": len(overlap_groups),
                      "overlapping_candidates": sum(len(g["candidate_refs"]) for g in overlap_groups),
                      "policy": "review alternatives may overlap only when every member independently passes all quality gates; final auto-cut is strictly non-overlapping and excludes rejected intervals"}

    # PASS 7/8 · Compiler preflight, not an export-completion claim. Validate
    prog(0.94, "PASS 7/8 · Preflight timeline dan kesiapan compiler")
    # timeline bounds and fixed duration limits before the existing compiler job.
    preflight_errors = []
    for selected in chosen_for_duration:
        st = float(selected.get("start") or 0)
        en = float(selected.get("end") or 0)
        if st < 0 or en > duration + 0.05 or en <= st:
            preflight_errors.append(f"{selected.get('candidate_ref')}: rentang waktu di luar sumber")
        if (en - st) < min_len - 0.05 or (en - st) > max_len + 0.05:
            preflight_errors.append(f"{selected.get('candidate_ref')}: durasi melewati batas segmen")
    compile_preflight = {"status": "ready" if not preflight_errors else "review_required",
                         "selected_segments": len(chosen_for_duration), "source_duration": round(float(duration), 3),
                         "min_segment_seconds_fixed": float(min_len), "max_segment_seconds_fixed": float(max_len),
                         "errors": preflight_errors,
                         "reason": "Lolos pemeriksaan awal untuk diteruskan ke compiler Trimmer." if not preflight_errors else "Ada rentang yang perlu dikoreksi sebelum kompilasi."}

    # PASS 8/8 · Validate the final candidate-to-source timeline mapping.
    prog(0.98, "PASS 8/8 · Validasi timestamp sumber, non-overlap, dan integritas timeline")
    pass8_errors = []
    selected_refs = [str(c.get("candidate_ref") or "") for c in chosen_for_duration]
    if len(selected_refs) != len(set(selected_refs)):
        pass8_errors.append("candidate_ref terpilih duplikat")
    ordered_selected = sorted(chosen_for_duration, key=lambda c: (float(c.get("start") or 0), float(c.get("end") or 0)))
    previous_end = -1.0
    for selected in ordered_selected:
        start_value = float(selected.get("start") or 0)
        end_value = float(selected.get("end") or 0)
        if start_value < 0 or end_value > duration + 0.05 or end_value <= start_value:
            pass8_errors.append(f"{selected.get('candidate_ref')}: timestamp sumber tidak valid")
        if start_value < previous_end - 0.001:
            pass8_errors.append(f"{selected.get('candidate_ref')}: overlap pada urutan timeline final")
        previous_end = max(previous_end, end_value)
    pass8_status = "done" if not pass8_errors else "review_required"

    per_point_pool = {}
    for candidate in candidates:
        key = f"{candidate.get('direction')}:{candidate.get('point_code')}"
        row = per_point_pool.setdefault(key, {"point_code": candidate.get("point_code"),
                                               "direction": candidate.get("direction"),
                                               "total": 0, "eligible": 0, "rejected": 0})
        row["total"] += 1
        if (candidate.get("features") or {}).get("eligible") is False:
            row["rejected"] += 1
        else:
            row["eligible"] += 1
    candidate_pool_summary = {
        "policy": "hard_max_40_round_robin_point_direction_then_quality",
        "max_candidate_segments": candidate_pool_control.get("max_candidates", 40),
        "generated_before_cap": candidate_pool_control.get("generated_before_cap", len(candidates)),
        "trimmed_by_global_cap": candidate_pool_control.get("trimmed_candidates", 0),
        "coverage_policy": candidate_pool_control.get("coverage_policy"),
        "total": len(candidates),
        "eligible": sum(1 for c in candidates if (c.get("features") or {}).get("eligible") is True
                         and (c.get("features") or {}).get("auto_select_eligible") is not False
                         and (c.get("features") or {}).get("frame_quality_audit", {}).get("auto_cut_passed") is True),
        "rejected_or_review": sum(1 for c in candidates if not (
            (c.get("features") or {}).get("eligible") is True
            and (c.get("features") or {}).get("auto_select_eligible") is not False
            and (c.get("features") or {}).get("frame_quality_audit", {}).get("auto_cut_passed") is True)),
        "selected_non_overlapping": len(chosen_for_duration),
        "review_recommended": sum(1 for c in candidates if (c.get("features") or {}).get("review_recommended") is True),
        "per_point": list(per_point_pool.values()),
        "zones": candidate_generation_stats,
        "pool_control": candidate_pool_control,
        "note": "Kandidat bersih dipilih lebih dulu. Kandidat dengan defect sangat singkat hanya dipakai sebagai last resort bila footage bersih tidak cukup. Pipeline ekspor tidak menjalankan filter visual; review operator opsional setelah output tersedia.",
        "fallback_tolerated_count": sum(1 for c in chosen_for_duration if c.get("fallback_quality_used")),
        "fallback_available_count": sum(1 for c in candidates if (c.get("features") or {}).get("fallback_only")),
    }
    prog(1.0, "Selesai · 8 pass analisis + QA integritas ekspor")
    performance_profile = stage_profiler.finish()
    pass_durations = {int(row.get("pass")): float(row.get("seconds") or 0.0)
                      for row in performance_profile.get("passes", [])}
    return {
        "video_id": inp.video_id,
        "evidence_contract": VISUAL_EVIDENCE_CONTRACT,
        "evidence_provenance": provenance_for_file(
            inp.path, detector, video_id=inp.video_id,
            sampling_profile=f"trimmer_{production_profile['profile']}_feature_{sample_fps:.4f}_detector_{detector_fps:.4f}_focused_10x3",
            inference_profile={"detector_fps": detector_fps, "feature_fps": sample_fps,
                               "feature_width": width, "focused_candidates_max": 10,
                               "focused_samples_per_candidate": 3},
            producer="ai_trimmer",
        ),
        "duration": duration,
        "samples": len(times),
        "sample_fps": round(sample_fps, 3),
        "analysis_profile": {"hardware": hardware_mode, "sample_fps": round(sample_fps, 3),
                             "analysis_width": width, "detector_fps": round(detector_fps, 3),
                             "global_detector_mode": "coarse_full_coverage_tiles",
                             "focused_detector_mode": "full_tile_coverage",
                             "max_samples": max_samples, "adaptive": True, "sampling_policy_version": policy["policy_version"]},
        "trimmer_production_profile": production_profile,
        "elapsed_sec": round(time.time() - t_start, 2),
        "performance_profile": performance_profile,
        "performance_stage_seconds": {f"PASS {index}": round(pass_durations.get(index, 0.0), 4)
                                       for index in range(1, 9)},
        "pass1_feature_cache": {**pass1_cache_status,
                                 "stats": (pass1_cache_store.stats() if pass1_cache_store is not None else {})},
        "detector": "OpenCV fallback" if s.detector_failed else detector.name,
        "detector_available": bool(detector.available and not s.detector_failed),
        "detector_fallback": bool(s.detector_failed),
        "detector_sample_errors": s.detector_error_count,
        "detection_evidence_revision": "133.3.8-overlap-class-review",
        "is_heuristic": not bool(detector.available and not s.detector_failed),
        "model_suite": model_suite_info,
        "adaptive_rescan": adaptive_rescan,
        "overlap_review": {**overlap_review, "items": overlap_groups},
        "compile_preflight": compile_preflight,
        "analysis_passes": [
            {"number": 1, "name": "Scan penuh, fitur visual, dan time-mark", "status": "done",
             "frames_scanned": len(times), "detector_snapshots": len(getattr(s, "detection_snapshots", []) or []),
             "cache_hit": bool(pass1_cache_status.get("hit")),
             "elapsed_seconds": round(pass_durations.get(1, 0.0), 4)},
            {"number": 2, "name": "Pemeriksaan fokus kandidat dan object detection", "status": focused_pass.get("status"),
             "elapsed_seconds": round(pass_durations.get(2, 0.0), 4),
             "candidate_ranges": int(focused_pass.get("candidate_ranges_reviewed") or 0),
             "frames_reviewed": int(focused_pass.get("frames_reviewed") or 0),
             "candidate_limit": 10,
             "samples_per_candidate": 3,
             "base_sample_budget": 30,
             "refinement_frames": int(focused_pass.get("refinement_frames") or 0),
             "refinement_max_per_candidate": 2,
             "model": focused_pass.get("model"), "reason": focused_pass.get("reason")},
            {"number": 3, "name": "Verifikasi multimodal area, objek, dan cuaca",
             "elapsed_seconds": round(pass_durations.get(3, 0.0), 4),
             "status": "done" if (semantic_checked or
                 (pretrained_info.get("available") and pretrained_info.get("frames_scored")) or
                 (pretrained_video_info.get("available") and pretrained_video_info.get("scored"))) else "partial",
             "semantic_candidates_checked": semantic_checked, "semantic_frames_checked": semantic_frames_checked,
             "pretrained_visual_suite": model_suite_info},
            {"number": 4, "name": "Quality gate, pemeringkatan segmen, dan rekomendasi durasi", "status": "done",
             "elapsed_seconds": round(pass_durations.get(4, 0.0), 4),
             "ranked_candidates": len(duration_ranked), "selected_overlap_eligible": 0,
             "selected_non_overlapping": len(chosen_for_duration),
             "duration_method": "weighted_visual_temporal_quality_relevance"},
            {"number": 5, "name": "Rescan adaptif dan kalibrasi profil per-video",
             "elapsed_seconds": round(pass_durations.get(5, 0.0), 4), **adaptive_rescan},
            {"number": 6, "name": "Kelompok kandidat overlap untuk review operator",
             "elapsed_seconds": round(pass_durations.get(6, 0.0), 4), **overlap_review},
            {"number": 7, "name": "Preflight timeline dan compiler Trimmer",
             "elapsed_seconds": round(pass_durations.get(7, 0.0), 4), **compile_preflight},
            {"number": 8, "name": "Rekonsiliasi timeline, asal frame, dan preflight export", "status": pass8_status,
             "elapsed_seconds": round(pass_durations.get(8, 0.0), 4),
             "source_frames_synthesized": 0, "object_manipulation": False,
             "selected_candidates_checked": len(chosen_for_duration), "errors": pass8_errors,
             "checks": ["candidate_to_timeline_mapping", "non_overlap", "source_timecode", "export_qa_required"]},
        ],
        "export_policy": {"mode": "source_only_trim_and_hard_concat",
                          "visual_enhancement": False, "generative_editing": False,
                          "synthetic_frames": False, "crossfade": False,
                          "technical_reencode_allowed_for_cut_accuracy_or_stream_compatibility": True},
        "detection_snapshots": detection_snapshots,
        "sampled_tracking": getattr(s,"tracking_summary",{}),
        "detection_overlay_available": any(bool(row.get("detections")) for row in detection_snapshots),
        "recommended_output_duration": recommended_output_duration,
        "point_identification": "manual" if manual else "estimasi temporal berbobot template; bukan GPS/geofence",
        "area_validation_mode": "Setiap titik yang terikat ke template transportasi memerlukan bukti area yang terkonfirmasi: local Vision >= 0.70 atau bukti detector/scene yang digabungkan >= 0.58. Area tidak terverifikasi, lemah, ambigu, atau offline hanya disimpan untuk review operator dan tidak masuk pemilihan otomatis. Pemandangan yang terbukti salah area ditolak. Identifikasi titik tetap estimasi temporal berbobot template dan bukti visual, bukan GPS/geofence.",
        "activity_method": activity_method,
        "turnaround": turn,
        "events": events,
        "zones": zones,
        "candidates": candidates,
        "candidate_pool": candidate_pool_summary,
        "warnings": warnings,
        "blurry_fraction": round(float(blurry.mean()), 3),
        "stutter_fraction": round(float(stutter.mean()), 3),
        "severe_stutter_fraction": round(float(severe_stutter.mean()), 3),
        "severe_motion_defect_fraction": round(float(severe_motion_defect.mean()), 3),
        "motion_smoothness_mean": round(float(motion_smoothness.mean()), 3),
        "stability_mean": round(float(stability.mean()), 3),
        "sharpness_laplacian_mean": round(float(sharp_abs.mean()), 2),
        "flight_start_seconds": round(float(flight_start), 3) if flight_start is not None else None,
        "obstruction_detection": "onnx_semantic" if s.obstruction_t else ("ollama_local" if semantic_checked else "not_configured"),
        "semantic_candidates_checked": semantic_checked,
        "semantic_frames_checked": semantic_frames_checked,
        "safe_intervals": safe_intervals,
        "quality_gate": {"min_blur_laplacian_variance": blur_floor, "max_segment_blur_fraction": max_blur_fraction,
                         "max_obstruction_fraction": max_obstruction, "min_segment_seconds": min_len,
                         "max_segment_seconds": max_len},
        "curve": curve,
    }


def suggest_traffic(vehicles_per_frame: float | None) -> str | None:
    """Saran kondisi lalu lintas dari rata-rata jumlah kendaraan per frame.

    Ambang ini BELUM tervalidasi dan hanya ditampilkan sebagai saran; operator
    tetap menentukan kondisi akhir. Tanpa detektor, fungsi tidak dipanggil.
    """
    if vehicles_per_frame is None:
        return None
    v = vehicles_per_frame
    if v < 5:
        return "Lancar"
    if v < 12:
        return "Ramai Lancar"
    if v < 20:
        return "Ramai"
    if v < 30:
        return "Padat"
    if v < 45:
        return "Padat Merayap"
    return "Macet"
