"""OpenCV Zoo YOLOX-S ONNX detector (Apache-2.0 model bundle).

Official OpenCV Zoo preprocessing/postprocessing contract, CPU-only OpenCV DNN.
The model is COCO-pretrained, not drone-specialized. It is used as a second
independent detector and is validated by a real ONNX forward pass before activation.
"""
from __future__ import annotations

import hashlib
import os
import time
import urllib.request
from pathlib import Path
import threading

import cv2
import numpy as np

from .visual_condition import enhance_for_detection

MODEL_URL = "https://huggingface.co/opencv/object_detection_yolox/resolve/main/object_detection_yolox_2022nov.onnx"
MODEL_SHA256 = "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063"
CLASS_NAMES = (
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
VEHICLE_IDS = {1, 2, 3, 5, 7}


def full_coverage_tiles(w, h, tile, budget):
    """Keep every pixel covered; enlarge tiles only when the budget requires it."""
    import math
    tile = max(1, int(tile)); budget = max(1, int(budget))
    while True:
        step = max(1, tile - max(96, int(tile * .20)))
        nx = 1 + math.ceil(max(0, w-tile)/step)
        ny = 1 + math.ceil(max(0, h-tile)/step)
        if nx*ny <= budget:
            xs = [min(i*step,max(0,w-tile)) for i in range(nx)]
            ys = [min(i*step,max(0,h-tile)) for i in range(ny)]
            return tile, [(x,y) for y in ys for x in xs]
        tile = min(max(w,h), max(tile+1, math.ceil(tile*1.15)))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_model(destination: Path, *, force: bool = False) -> tuple[Path | None, str | None]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and not force:
        try:
            if sha256_file(destination) == MODEL_SHA256:
                return destination, None
            quarantine = destination.with_name(destination.name + f".{int(time.time())}.invalid")
            os.replace(destination, quarantine)
        except OSError:
            pass
    temp = destination.with_suffix(destination.suffix + ".part")
    try:
        request = urllib.request.Request(MODEL_URL, headers={"User-Agent": "DroneVideoPlatform/2.50"})
        digest = hashlib.sha256()
        total = 0
        with urllib.request.urlopen(request, timeout=60) as response, temp.open("wb") as out:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 80 * 1024 * 1024:
                    raise ValueError("YOLOX-S ONNX melewati batas 80 MB.")
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != MODEL_SHA256:
            raise ValueError(f"SHA-256 YOLOX-S tidak cocok: {digest.hexdigest()}")
        os.replace(temp, destination)
        return destination, None
    except Exception as exc:
        temp.unlink(missing_ok=True)
        return None, f"{type(exc).__name__}: {str(exc)[:350]}"


class OpenCVZooYoloXDetector:
    name = "OpenCV Zoo YOLOX-S COCO"
    available = True
    validated = True
    runtime_self_tested = True
    runtime = "opencv-dnn-cpu"
    model_license = "Apache-2.0"
    dataset_name = "COCO 2017"
    model_note = "YOLOX-S COCO pretrained; tile inference + lighting-aware preprocessing. Not drone-specific."
    class_names = {i: name for i, name in enumerate(CLASS_NAMES)}
    vehicle_class_ids = VEHICLE_IDS
    person_class_ids = {0}
    fallback_mode = "none"

    def __init__(self, path: str | Path, *, confidence: float = 0.28, nms: float = 0.50,
                 tile_size: int = 800, max_tiles: int = 32, runtime: str = "opencv"):
        self.path = str(path)
        self.net = None
        self.ort_session = None
        self.ort_input_name = None
        self.ov_request = None
        self.ov_input = None
        self.runtime = "opencv-dnn-cpu"
        self.runtime_error = None
        self.cpu_threads = max(1, min(4, int(os.environ.get("DVP_CPU_INFERENCE_THREADS", "4") or 4)))
        try:
            cv2.setNumThreads(self.cpu_threads)
        except Exception:
            pass
        requested_runtime = str(runtime or "auto").casefold()
        if requested_runtime in {"auto", "openvino", "openvino-cpu"}:
            try:
                from ..core.uaip.runtime_paths import activate_runtime
                activate_runtime("openvino")
                import openvino as ov
                core = ov.Core()
                model = core.read_model(self.path)
                try:
                    compiled = core.compile_model(model, "CPU", {
                        "PERFORMANCE_HINT": "LATENCY",
                        "INFERENCE_NUM_THREADS": str(self.cpu_threads),
                    })
                except Exception:
                    compiled = core.compile_model(model, "CPU")
                self.ov_request = compiled.create_infer_request()
                self.ov_input = compiled.input(0)
                self.runtime = "openvino-cpu"
            except Exception as exc:
                self.runtime_error = f"OpenVINO: {type(exc).__name__}: {str(exc)[:220]}"
                self.ov_request = None
        if self.ov_request is None and requested_runtime in {"auto", "onnxruntime", "openvino", "openvino-cpu"}:
            try:
                from ..core.uaip.runtime_paths import activate_runtime
                activate_runtime("onnx")
                import onnxruntime as ort
                options = ort.SessionOptions()
                options.intra_op_num_threads = self.cpu_threads
                options.inter_op_num_threads = 1
                options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                options.enable_cpu_mem_arena = True
                options.add_session_config_entry("session.intra_op.allow_spinning", "0")
                options.add_session_config_entry("session.inter_op.allow_spinning", "0")
                self.ort_session = ort.InferenceSession(str(self.path), sess_options=options,
                                                       providers=["CPUExecutionProvider"])
                self.ort_input_name = self.ort_session.get_inputs()[0].name
                self.runtime = "onnxruntime-cpu"
            except Exception as exc:
                self.runtime_error = (self.runtime_error + " | " if self.runtime_error else "") +                     f"ONNX Runtime: {type(exc).__name__}: {str(exc)[:220]}"
                self.ort_session = None
        if self.ov_request is None and self.ort_session is None:
            self.net = cv2.dnn.readNetFromONNX(self.path)
            self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
            self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
            self.runtime = "opencv-dnn-cpu"
        self.confidence = float(confidence)
        self.nms = float(nms)
        self.tile_size = max(640, min(1600, int(tile_size)))
        self.max_tiles = max(1, min(24, int(max_tiles)))
        self._lock = threading.RLock()
        self.strides = (8, 16, 32)
        grids, strides = [], []
        for stride in self.strides:
            size = 640 // stride
            yy, xx = np.meshgrid(np.arange(size), np.arange(size), indexing="ij")
            grids.append(np.stack((xx, yy), axis=-1).reshape(-1, 2))
            strides.append(np.full((size * size, 1), stride, dtype=np.float32))
        self.grids = np.concatenate(grids, axis=0).astype(np.float32)
        self.expanded_strides = np.concatenate(strides, axis=0).astype(np.float32)

    @staticmethod
    def _letterbox(rgb: np.ndarray) -> tuple[np.ndarray, float]:
        canvas = np.full((640, 640, 3), 114.0, dtype=np.float32)
        scale = min(640.0 / rgb.shape[0], 640.0 / rgb.shape[1])
        resized = cv2.resize(rgb, (max(1, int(rgb.shape[1] * scale)), max(1, int(rgb.shape[0] * scale))),
                             interpolation=cv2.INTER_LINEAR).astype(np.float32)
        canvas[:resized.shape[0], :resized.shape[1]] = resized
        return canvas, scale

    def _infer_tile(self, tile_bgr: np.ndarray, offset_x: int, offset_y: int, full_w: int, full_h: int) -> list[dict]:
        enhanced, light = enhance_for_detection(tile_bgr)
        if not light.get("usable_for_detection", True):
            return []
        rgb = cv2.cvtColor(enhanced, cv2.COLOR_BGR2RGB)
        input_img, scale = self._letterbox(rgb)
        blob = np.transpose(input_img, (2, 0, 1))[None, ...].astype(np.float32)
        raw = self._forward(blob)
        dets = raw.copy()
        return self._decode(dets, scale, offset_x, offset_y, full_w, full_h, tile_bgr.shape[:2], light)

    def _forward(self, blob):
        with self._lock:
            if self.ov_request is not None:
                values = self.ov_request.infer({self.ov_input: blob})
                raw_output = next(iter(values.values()))
            elif self.ort_session is not None:
                raw_output = self.ort_session.run(None, {self.ort_input_name: blob})[0]
            else:
                self.net.setInput(blob)
                raw_output = self.net.forward(self.net.getUnconnectedOutLayersNames())[0]
        raw = np.asarray(raw_output, dtype=np.float32)
        if raw.ndim == 3 and raw.shape[0] == 1:
            raw = raw[0]
        if raw.ndim != 2 or raw.shape[1] != 85 or raw.shape[0] != 8400:
            raise RuntimeError(f"Kontrak YOLOX-S output tidak sesuai: {raw.shape}; diharapkan (1,8400,85).")
        if not np.isfinite(raw).all():
            raise RuntimeError("YOLOX output contains non-finite values")
        return raw

    def _decode(self, dets, scale, offset_x, offset_y, full_w, full_h, tile_shape, light):
        dets[:, :2] = (dets[:, :2] + self.grids) * self.expanded_strides
        dets[:, 2:4] = np.exp(np.clip(dets[:, 2:4], -10, 10)) * self.expanded_strides
        scores = dets[:, 4:5] * dets[:, 5:]
        class_ids = np.argmax(scores, axis=1)
        confidence = np.max(scores, axis=1)
        valid = np.isfinite(confidence) & (confidence >= self.confidence)
        if not np.any(valid):
            return []
        boxes = dets[valid, :4]
        valid_scores=scores[valid]
        class_ids = class_ids[valid]
        confidence = confidence[valid]
        xywh = np.column_stack((boxes[:, 0] - boxes[:, 2] / 2, boxes[:, 1] - boxes[:, 3] / 2,
                                boxes[:, 2], boxes[:, 3])).astype(np.float32)
        kept_indices: list[int] = []
        for cid in np.unique(class_ids):
            idx = np.flatnonzero(class_ids == cid)
            keep = cv2.dnn.NMSBoxes(xywh[idx].tolist(), confidence[idx].astype(float).tolist(),
                                    self.confidence, self.nms)
            if len(keep):
                kept_indices.extend(int(idx[int(k)]) for k in np.asarray(keep).reshape(-1))
        result = []
        tile_h, tile_w = tile_shape
        for idx in kept_indices:
            x, y, bw, bh = (xywh[idx] / scale).tolist()
            # Reject padding-only predictions and clip to actual tile content, not neighboring tiles.
            x1 = offset_x + max(0.0, min(float(tile_w), x))
            y1 = offset_y + max(0.0, min(float(tile_h), y))
            x2 = offset_x + max(0.0, min(float(tile_w), x + bw))
            y2 = offset_y + max(0.0, min(float(tile_h), y + bh))
            if x2 <= x1 or y2 <= y1:
                continue
            cid = int(class_ids[idx])
            # Near-tied vehicle labels from the same anchor are uncertain, even
            # when the highest confidence exceeds the display threshold.
            alt_scores=valid_scores[idx].copy();alt_scores[cid]=-1
            alt=int(np.argmax(alt_scores))
            conflict=cid in VEHICLE_IDS and alt in VEHICLE_IDS and float(alt_scores[alt])>=max(self.confidence,.90*float(confidence[idx]))
            result.append({"class_id": cid, "label": self.class_names.get(cid, str(cid)),
                           "confidence": float(confidence[idx]),
                           "classification_candidate": bool(conflict),
                           "alternative_classes": sorted([self.class_names[cid],self.class_names[alt]]) if conflict else [],
                           "box": [x1 / full_w, y1 / full_h, x2 / full_w, y2 / full_h],
                           "model_source": "yolox_s_opencv_zoo",
                           "inference_runtime": self.runtime,
                           "lighting_condition": light.get("condition"),
                           "lighting_usable": bool(light.get("usable_for_detection", True)),
                           "tile_edge_clipped": bool(x < 0 or y < 0 or x+bw > tile_w or y+bh > tile_h),
                           "detection_preprocess": light.get("preprocess")})
        return result

    def detect_regions(self, frame_bgr: np.ndarray) -> list[dict]:
        if frame_bgr is None or not getattr(frame_bgr, "size", 0):
            return []
        h, w = frame_bgr.shape[:2]
        tile, coords = full_coverage_tiles(w, h, self.tile_size, self.max_tiles)
        detections = []
        for x, y in coords:
            patch = frame_bgr[y:min(h, y + tile), x:min(w, x + tile)]
            detections.extend(self._infer_tile(patch, x, y, w, h))
        # Shared overlap reconciliation preserves the best geometry and flags
        # competing vehicle labels for an almost identical box.
        from .shared_ai.box_fusion import reconcile
        return reconcile(detections, same_class_iou=self.nms)[:500]

    def detect_regions_coarse(self, frame_bgr: np.ndarray) -> list[dict]:
        """Fast full-frame discovery pass; dense tiles remain enabled for PASS 2/verification."""
        if frame_bgr is None or not getattr(frame_bgr, "size", 0):
            return []
        h, w = frame_bgr.shape[:2]
        budget = 8 if max(w, h) >= 3000 or (w * h) >= 7_000_000 else 4
        tile, coords = full_coverage_tiles(w, h, self.tile_size, budget)
        detections = []
        for x, y in coords:
            patch = frame_bgr[y:min(h, y + tile), x:min(w, x + tile)]
            detections.extend(self._infer_tile(patch, x, y, w, h))
        from .shared_ai.box_fusion import reconcile
        rows = reconcile(detections, same_class_iou=self.nms)[:500]
        for row in rows:
            row["inference_pass"] = "coarse_global"
            row["tile_budget"] = budget
        return rows

    def detect(self, frame_bgr: np.ndarray) -> list[tuple[int, float]]:
        return [(int(row["class_id"]), float(row["confidence"])) for row in self.detect_regions(frame_bgr)]

    def self_test(self) -> dict:
        # Bypass lighting gate: explicitly execute backend and validate the tensor.
        raw = self._forward(np.full((1, 3, 640, 640), 114, dtype=np.float32))
        return {"passed": raw.shape == (8400, 85), "output_contract": "8400x85",
                "input_size": [640, 640], "runtime": self.runtime, "actual_forward": True}
