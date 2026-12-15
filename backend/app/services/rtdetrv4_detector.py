"""RT-DETRv4-S COCO ONNX detector with integrity-gated CPU inference and a shared persistent session.

The checkpoint is a public Apache-2.0 model bundle published by LibreYOLO.
It is COCO-pretrained (general-view imagery), not drone-domain validated.
The detector uses ONNX Runtime CPU, full-coverage overlapping tiles, and
DETR top-k decoding (no NMS in the model graph).
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import cv2
import numpy as np

MODEL_ID = "libre_rtdetrv4_s_coco"
MODEL_NAME = "RT-DETRv4-S COCO (LibreYOLO ONNX)"
MODEL_REVISION = "33df78ccfd11fd5109cde6100672e55eedd7fcbb"
MODEL_URL = f"https://huggingface.co/LibreYOLO/LibreRTDETRv4s/resolve/{MODEL_REVISION}/LibreRTDETRv4s.onnx"
MODEL_SHA256 = "92a1acc12c7e137a38e22d4895436ac0b628859fb408288e5cfa60fadf978078"
MODEL_SIZE_BYTES = 42_192_126
INPUT_SIZE = 640
MAX_QUERIES = 300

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
VEHICLE_CLASS_IDS = {1, 2, 3, 5, 7}
TRANSPORT_CLASS_IDS = {1, 2, 3, 4, 5, 6, 7, 8}


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_model(destination: str | Path, *, force: bool = False) -> tuple[Path | None, str | None]:
    """Download atomically and accept the checkpoint only at the pinned SHA-256."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and not force:
        try:
            if sha256_file(destination) == MODEL_SHA256:
                return destination, None
            quarantine = destination.with_name(f"{destination.name}.{int(time.time())}.invalid")
            os.replace(destination, quarantine)
        except OSError:
            pass
    temp = destination.with_name(destination.name + ".download.part")
    try:
        request = urllib.request.Request(
            MODEL_URL,
            headers={"User-Agent": "DroneVideoPlatform/Rev133.10", "Accept": "application/octet-stream"},
        )
        digest = hashlib.sha256()
        total = 0
        with urllib.request.urlopen(request, timeout=90) as response, temp.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 80 * 1024 * 1024:
                    raise ValueError("RT-DETRv4-S ONNX melebihi batas 80 MB.")
                digest.update(chunk)
                output.write(chunk)
                output.flush()
        actual = digest.hexdigest()
        if total != MODEL_SIZE_BYTES:
            raise ValueError(f"Ukuran RT-DETRv4-S tidak cocok: {total} bytes; expected {MODEL_SIZE_BYTES}.")
        if actual != MODEL_SHA256:
            raise ValueError(f"SHA-256 RT-DETRv4-S tidak cocok: {actual}")
        os.replace(temp, destination)
        return destination, None
    except Exception as exc:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        return None, f"{type(exc).__name__}: {str(exc)[:420]}"


def full_coverage_tiles(width: int, height: int, tile_size: int = 960, max_tiles: int = 24):
    """Create overlapping tiles that cover the complete frame without gaps."""
    import math
    tile = max(640, int(tile_size))
    budget = max(1, min(48, int(max_tiles)))
    while True:
        step = max(1, tile - max(96, int(tile * 0.20)))
        nx = 1 + math.ceil(max(0, width - tile) / step)
        ny = 1 + math.ceil(max(0, height - tile) / step)
        if nx * ny <= budget or tile >= max(width, height):
            xs = [min(i * step, max(0, width - tile)) for i in range(nx)]
            ys = [min(i * step, max(0, height - tile)) for i in range(ny)]
            return tile, [(x, y) for y in ys for x in xs]
        tile = min(max(width, height), max(tile + 1, int(np.ceil(tile * 1.15))))


class RTDETRv4OnnxDetector:
    """Apache-2.0 RT-DETRv4-S checkpoint served through isolated ONNX Runtime CPU."""

    name = MODEL_NAME
    available = True
    validated = True  # weights hash + ONNX graph forward self-test; not drone accuracy validation
    runtime_self_tested = True
    domain_validated = False
    drone_specialized = False
    artifact_integrity_validated = True
    runtime = "onnxruntime-cpu"
    model_license = "Apache-2.0 (RT-DETRv4-S ONNX checkpoint bundle)"
    dataset_name = "COCO 2017"
    model_source = MODEL_ID
    model_path = ""
    input_size = INPUT_SIZE
    size = INPUT_SIZE
    conf = 0.20
    class_names = {index: name for index, name in enumerate(COCO_CLASS_NAMES)}
    class_names_by_id = class_names
    vehicle_class_ids = VEHICLE_CLASS_IDS
    transport_class_ids = TRANSPORT_CLASS_IDS
    person_class_ids = {0}
    fallback_mode = "none"
    model_note = (
        "RT-DETRv4-S COCO pretrained. LibreYOLO reports 52.8 mAP50-95 on a 500-image "
        "COCO val2017 benchmark subset (10.32M parameters); this is not a drone-specific "
        "checkpoint and has not been accuracy-validated "
        "on the operator's footage. Tile inference improves object pixel scale but "
        "does not substitute for drone-domain labeled evaluation."
    )

    def __init__(self, model_path: str | Path, *, confidence: float = 0.25,
                 tile_size: int = 960, max_tiles: int = 24):
        from ..core.uaip.runtime_paths import activate_runtime

        runtime = activate_runtime("onnx")
        if not runtime.get("available"):
            raise RuntimeError("ONNX Runtime CPU belum tersedia di runtime terisolasi.")
        import onnxruntime as ort

        self.model_path = str(Path(model_path).resolve())
        self.path = self.model_path
        self.conf = float(max(0.01, min(0.95, confidence)))
        self.tile_size = max(640, min(1600, int(tile_size)))
        self.max_tiles = max(1, min(24, int(max_tiles)))
        self._lock = threading.RLock()
        self._tile_layout = full_coverage_tiles

        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, min(4, int(os.environ.get("DVP_CPU_INFERENCE_THREADS", "4") or 4)))
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.enable_cpu_mem_arena = True
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        options.add_session_config_entry("session.inter_op.allow_spinning", "0")
        # Keep one validated ONNX session per immutable model/runtime contract.
        # Worker clones share this thread-safe ORT session rather than allocating
        # another copy of the 42 MB model and its CPU memory arena.
        from .onnx_session_pool import get_or_create
        options_fingerprint = (f"ort={getattr(ort, '__version__', 'unknown')}"
                               f";intra={options.intra_op_num_threads};inter={options.inter_op_num_threads}"
                               f";execution=sequential;graph=all;arena=1")
        self.session, self.session_cache = get_or_create(
            self.model_path, ["CPUExecutionProvider"], options_fingerprint,
            lambda: ort.InferenceSession(self.model_path, sess_options=options,
                                         providers=["CPUExecutionProvider"]),
        )
        inputs = self.session.get_inputs()
        outputs = self.session.get_outputs()
        if len(inputs) != 1:
            raise ValueError(f"RT-DETRv4-S harus memiliki satu input, ditemukan {len(inputs)}.")
        self.input_name = inputs[0].name
        self.output_names = [item.name for item in outputs]
        if not {"pred_logits", "pred_boxes"}.issubset(set(self.output_names)):
            raise ValueError(f"Output RT-DETRv4-S tidak sesuai kontrak DETR: {self.output_names}")
        self.runtime = "onnxruntime-cpu"
        self.available = True

    @staticmethod
    def _sigmoid(values: np.ndarray) -> np.ndarray:
        values = np.clip(values.astype(np.float32, copy=False), -30.0, 30.0)
        return 1.0 / (1.0 + np.exp(-values))

    @staticmethod
    def _preprocess(tile_bgr: np.ndarray) -> np.ndarray:
        if tile_bgr is None or not getattr(tile_bgr, "size", 0):
            raise ValueError("Tile frame kosong.")
        from PIL import Image
        rgb = cv2.cvtColor(tile_bgr, cv2.COLOR_BGR2RGB)
        # RT-DETRv4's published ONNX contract specifically uses Pillow BILINEAR,
        # not OpenCV INTER_LINEAR. Keep that interpolation for checkpoint parity.
        resized = np.asarray(Image.fromarray(rgb).resize(
            (INPUT_SIZE, INPUT_SIZE), resample=Image.Resampling.BILINEAR))
        return np.transpose(resized, (2, 0, 1))[None].astype(np.float32) / 255.0

    def _forward(self, blob: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        with self._lock:
            outputs = self.session.run(self.output_names, {self.input_name: blob})
        mapped = dict(zip(self.output_names, outputs))
        logits = np.asarray(mapped["pred_logits"], dtype=np.float32)
        boxes = np.asarray(mapped["pred_boxes"], dtype=np.float32)
        if logits.ndim == 3:
            logits = logits[0]
        if boxes.ndim == 3:
            boxes = boxes[0]
        if logits.shape != (MAX_QUERIES, len(COCO_CLASS_NAMES)):
            raise ValueError(f"pred_logits shape tidak valid: {logits.shape}")
        if boxes.shape != (MAX_QUERIES, 4):
            raise ValueError(f"pred_boxes shape tidak valid: {boxes.shape}")
        if not np.isfinite(logits).all() or not np.isfinite(boxes).all():
            raise ValueError("Output RT-DETRv4-S mengandung NaN/Inf.")
        return logits, boxes

    def self_test(self) -> dict[str, Any]:
        logits, boxes = self._forward(np.zeros((1, 3, INPUT_SIZE, INPUT_SIZE), dtype=np.float32))
        return {
            "passed": logits.shape == (300, 80) and boxes.shape == (300, 4),
            "input_shape": [1, 3, INPUT_SIZE, INPUT_SIZE],
            "pred_logits_shape": list(logits.shape),
            "pred_boxes_shape": list(boxes.shape),
            "runtime": self.runtime,
            "checkpoint_sha256": MODEL_SHA256,
            "test_scope": "ONNX graph/runtime contract only; not accuracy validation",
        }

    def _decode_tile(self, tile_bgr: np.ndarray, offset_x: int, offset_y: int,
                     frame_width: int, frame_height: int) -> list[dict[str, Any]]:
        logits, boxes = self._forward(self._preprocess(tile_bgr))
        scores = self._sigmoid(logits)
        flat = scores.reshape(-1)
        keep = np.flatnonzero(flat > self.conf)
        if keep.size == 0:
            return []
        # Match LibreYOLO's DETR decoder: top-300 over query × class, no NMS.
        if keep.size > MAX_QUERIES:
            selected = keep[np.argpartition(flat[keep], -MAX_QUERIES)[-MAX_QUERIES:]]
        else:
            selected = keep
        selected = selected[np.argsort(flat[selected])[::-1]]
        query_ids = selected // len(COCO_CLASS_NAMES)
        class_ids = selected % len(COCO_CLASS_NAMES)
        tile_h, tile_w = tile_bgr.shape[:2]
        result = []
        for flat_index, query_id, class_id in zip(selected, query_ids, class_ids):
            confidence = float(flat[flat_index])
            cx, cy, bw, bh = (float(value) for value in boxes[int(query_id)])
            x1_raw = (cx - bw / 2.0) * tile_w
            y1_raw = (cy - bh / 2.0) * tile_h
            x2_raw = (cx + bw / 2.0) * tile_w
            y2_raw = (cy + bh / 2.0) * tile_h
            if x2_raw <= x1_raw or y2_raw <= y1_raw:
                continue
            clipped = bool(x1_raw < 0 or y1_raw < 0 or x2_raw > tile_w or y2_raw > tile_h)
            x1 = offset_x + max(0.0, min(float(tile_w), x1_raw))
            y1 = offset_y + max(0.0, min(float(tile_h), y1_raw))
            x2 = offset_x + max(0.0, min(float(tile_w), x2_raw))
            y2 = offset_y + max(0.0, min(float(tile_h), y2_raw))
            if x2 <= x1 or y2 <= y1:
                continue
            cid = int(class_id)
            # Keep close competing road-user classes as review candidates rather
            # than silently turning an ambiguous box into a traffic count.
            query_scores = scores[int(query_id)]
            alternative = int(np.argsort(query_scores)[-2])
            alt_score = float(query_scores[alternative])
            class_conflict = ((cid in VEHICLE_CLASS_IDS or alternative in VEHICLE_CLASS_IDS)
                              and alt_score >= max(self.conf, 0.90 * confidence))
            result.append({
                "class_id": cid,
                "label": self.class_names[cid],
                "confidence": confidence,
                "classification_candidate": bool(class_conflict),
                "alternative_classes": sorted([self.class_names[cid], self.class_names[alternative]]) if class_conflict else [],
                "box": [x1 / frame_width, y1 / frame_height, x2 / frame_width, y2 / frame_height],
                "model_source": MODEL_ID,
                "inference_runtime": self.runtime,
                "tile_edge_clipped": clipped,
            })
        return result

    def detect_regions(self, frame_bgr: np.ndarray) -> list[dict[str, Any]]:
        if frame_bgr is None or not getattr(frame_bgr, "size", 0):
            return []
        height, width = frame_bgr.shape[:2]
        tile_size, coordinates = self._tile_layout(width, height, self.tile_size, self.max_tiles)
        rows: list[dict[str, Any]] = []
        for x, y in coordinates:
            tile = frame_bgr[y:min(height, y + tile_size), x:min(width, x + tile_size)]
            if tile.size:
                rows.extend(self._decode_tile(tile, x, y, width, height))
        from .shared_ai.box_fusion import reconcile
        return reconcile(rows, same_class_iou=0.65, conflict_iou=0.85)[:500]

    def detect_regions_coarse(self, frame_bgr: np.ndarray) -> list[dict[str, Any]]:
        """Low-cost global discovery; candidate verification still uses full tile coverage."""
        if frame_bgr is None or not getattr(frame_bgr, "size", 0):
            return []
        height, width = frame_bgr.shape[:2]
        budget = 8 if max(width, height) >= 3000 or (width * height) >= 7_000_000 else 4
        tile_size, coordinates = full_coverage_tiles(width, height, self.tile_size, budget)
        rows: list[dict[str, Any]] = []
        for x, y in coordinates:
            tile = frame_bgr[y:min(height, y + tile_size), x:min(width, x + tile_size)]
            if tile.size:
                rows.extend(self._decode_tile(tile, x, y, width, height))
        from .shared_ai.box_fusion import reconcile
        result = reconcile(rows, same_class_iou=0.65, conflict_iou=0.85)[:500]
        for row in result:
            row["inference_pass"] = "coarse_global"
            row["tile_budget"] = budget
        return result

    def detect(self, frame_bgr: np.ndarray) -> list[tuple[int, float]]:
        return [(int(row["class_id"]), float(row["confidence"])) for row in self.detect_regions(frame_bgr)]
