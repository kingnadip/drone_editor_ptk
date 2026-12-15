"""D-FINE-S COCO-only detector adapter.

The model is loaded from its public Hugging Face COCO-only checkpoint without
login and is the approved production detector. YOLOX is maintained as a separate,
explicitly gated evaluation path because the exact upstream checkpoint license
has not been independently verified.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

from ..core.config import paths
from ..core.logging_setup import get_logger

log = get_logger("dfine_detector")
MODEL_ID = "ustc-community/dfine-small-coco"
MODEL_LICENSE = "Apache-2.0"
DATASET = "MS COCO"
_MODEL_LOCK = threading.RLock()
_INFERENCE_LOCK = threading.RLock()
_SHARED_DETECTOR = None
_SHARED_KEY: tuple | None = None
_LAST_STATUS: dict[str, Any] = {
    "model_id": MODEL_ID, "license": MODEL_LICENSE, "dataset": DATASET,
    "state": "not_prepared", "available": False, "runtime_self_tested": False,
    "error": None,
}


def _cache_dir() -> Path:
    target = paths.models / "huggingface"
    target.mkdir(parents=True, exist_ok=True)
    return target


def model_status() -> dict:
    with _MODEL_LOCK:
        status = dict(_LAST_STATUS)
    status["cache_dir"] = str(_cache_dir())
    status["ready"] = bool(status.get("available") and status.get("runtime_self_tested"))
    return status


class DFineDetector:
    name = "D-FINE-S COCO"
    model_family = "dfine"
    model_license = MODEL_LICENSE
    dataset_name = DATASET
    available = False
    validated = False

    def __init__(self, model, processor, torch_module, use_cuda: bool = False,
                 confidence_threshold: float = 0.18, tile_threshold_px: int = 1500,
                 max_tiles: int = 8):
        self.model = model
        self.processor = processor
        self.torch = torch_module
        self.device = "cuda" if use_cuda and torch_module.cuda.is_available() else "cpu"
        self.model.to(self.device)
        self.model.eval()
        self.confidence_threshold = float(confidence_threshold)
        self.tile_threshold_px = int(tile_threshold_px)
        self.max_tiles = max(1, min(16, int(max_tiles)))
        self.id2label = {int(k): str(v).strip().lower() for k, v in
                         (getattr(self.model.config, "id2label", {}) or {}).items()}
        if not self.id2label:
            self.id2label = {int(k): str(v).strip().lower() for k, v in
                             (getattr(self.model.config, "id2label", {}) or {}).items()}
        self.class_names = self.id2label
        terms = {"car", "motorcycle", "motorbike", "bus", "truck", "bicycle"}
        self.vehicle_class_ids = {idx for idx, label in self.id2label.items()
                                  if label.replace("_", " ").strip() in terms}
        self.person_class_ids = {idx for idx, label in self.id2label.items()
                                 if label in {"person", "pedestrian"}}
        self.runtime = f"pytorch-{self.device}"
        self.model_note = (
            "D-FINE-S COCO-only public checkpoint; Apache-2.0 checkpoint declaration. "
            "COCO pretrained baseline, not aerial-domain benchmark or drone-specific accuracy claim."
        )
        self.available = True
        self.validated = False
        self.runtime_self_tested = False

    @staticmethod
    def _tile_positions(length: int, tile: int, overlap: int) -> list[int]:
        if length <= tile:
            return [0]
        step = max(1, tile - overlap)
        values = list(range(0, max(1, length - tile + 1), step))
        tail = max(0, length - tile)
        if not values or values[-1] != tail:
            values.append(tail)
        return sorted(set(values))

    def _predict(self, frame_bgr) -> list[dict]:
        import cv2
        from PIL import Image
        h, w = frame_bgr.shape[:2]
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        image = Image.fromarray(rgb)
        inputs = self.processor(images=image, return_tensors="pt")
        inputs = {key: value.to(self.device) if hasattr(value, "to") else value
                  for key, value in inputs.items()}
        with self.torch.inference_mode():
            outputs = self.model(**inputs)
        target_sizes = self.torch.tensor([[h, w]], device=self.device)
        results = self.processor.post_process_object_detection(
            outputs, target_sizes=target_sizes, threshold=self.confidence_threshold)[0]
        rows = []
        scores = results.get("scores", [])
        labels = results.get("labels", [])
        boxes = results.get("boxes", [])
        for score, label_id, box in zip(scores, labels, boxes):
            confidence = float(score.detach().cpu().item() if hasattr(score, "detach") else score)
            class_id = int(label_id.detach().cpu().item() if hasattr(label_id, "detach") else label_id)
            coords = box.detach().cpu().numpy().astype(float).tolist() if hasattr(box, "detach") else list(map(float, box))
            if len(coords) != 4 or not np.isfinite(coords).all():
                continue
            x1, y1, x2, y2 = coords
            x1, x2 = max(0.0, min(w, x1)), max(0.0, min(w, x2))
            y1, y2 = max(0.0, min(h, y1)), max(0.0, min(h, y2))
            if x2 <= x1 or y2 <= y1:
                continue
            label = self.id2label.get(class_id, f"class_{class_id}")
            rows.append({"class_id": class_id, "label": label, "confidence": confidence,
                         "box": [x1 / w, y1 / h, x2 / w, y2 / h],
                         "box_xyxy": [x1, y1, x2, y2]})
        return rows

    def detect_regions(self, frame_bgr) -> list[dict]:
        """Run the full frame first; use bounded overlapping tiles only for large aerial frames."""
        h, w = frame_bgr.shape[:2]
        with _INFERENCE_LOCK:
            full = self._predict(frame_bgr)
            if max(h, w) < self.tile_threshold_px:
                return full[:300]
            # Bound CPU/RAM load: no more than max_tiles per frame.
            tile = min(1280, max(768, self.tile_threshold_px - 128))
            overlap = max(96, int(tile * 0.20))
            xs = self._tile_positions(w, tile, overlap)
            ys = self._tile_positions(h, tile, overlap)
            if len(xs) * len(ys) > self.max_tiles:
                scale = (self.max_tiles / max(1, len(xs) * len(ys))) ** 0.5
                tile = min(max(w, h), int(tile / max(0.4, scale)))
                overlap = max(96, int(tile * 0.18))
                xs = self._tile_positions(w, tile, overlap)
                ys = self._tile_positions(h, tile, overlap)
            tiled = []
            for y in ys:
                for x in xs:
                    crop = frame_bgr[y:min(h, y + tile), x:min(w, x + tile)]
                    if crop.size == 0:
                        continue
                    for item in self._predict(crop):
                        box = item["box_xyxy"]
                        x1, y1, x2, y2 = box
                        x1 += x; x2 += x; y1 += y; y2 += y
                        tiled.append({**item, "box": [x1 / w, y1 / h, x2 / w, y2 / h],
                                      "box_xyxy": [x1, y1, x2, y2]})
            # Class-wise OpenCV NMS merges overlapping tile duplicates.
            merged = []
            for class_id in sorted({int(x["class_id"]) for x in tiled}):
                rows = [x for x in tiled if int(x["class_id"]) == class_id]
                if not rows:
                    continue
                boxes = [[r["box_xyxy"][0], r["box_xyxy"][1],
                          r["box_xyxy"][2] - r["box_xyxy"][0],
                          r["box_xyxy"][3] - r["box_xyxy"][1]] for r in rows]
                indexes = cv2.dnn.NMSBoxes(boxes, [float(r["confidence"]) for r in rows],
                                           self.confidence_threshold, 0.48)
                for index in (np.asarray(indexes).reshape(-1).tolist() if len(indexes) else []):
                    merged.append(rows[int(index)])
            # Whole-frame detections are retained; NMS merges same-class duplicates.
            candidates = full + merged
            merged_all = []
            for class_id in sorted({int(x["class_id"]) for x in candidates}):
                rows = [x for x in candidates if int(x["class_id"]) == class_id]
                boxes = [[r["box_xyxy"][0], r["box_xyxy"][1],
                          r["box_xyxy"][2] - r["box_xyxy"][0],
                          r["box_xyxy"][3] - r["box_xyxy"][1]] for r in rows]
                indexes = cv2.dnn.NMSBoxes(boxes, [float(r["confidence"]) for r in rows],
                                           self.confidence_threshold, 0.55)
                for index in (np.asarray(indexes).reshape(-1).tolist() if len(indexes) else []):
                    item = rows[int(index)]
                    merged_all.append({key: item[key] for key in ("class_id", "label", "confidence", "box")})
            return sorted(merged_all, key=lambda row: row["confidence"], reverse=True)[:300]

    def detect(self, frame_bgr):
        return [(int(row["class_id"]), float(row["confidence"])) for row in self.detect_regions(frame_bgr)]


def load_dfine_detector(*, use_cuda: bool = False, allow_download: bool = False,
                        local_files_only: bool = False, confidence_threshold: float = 0.18):
    """Load D-FINE-S COCO checkpoint; return None on optional-runtime failure."""
    global _SHARED_DETECTOR, _SHARED_KEY
    try:
        import torch
        from transformers import AutoImageProcessor, DFineForObjectDetection
    except Exception as exc:
        with _MODEL_LOCK:
            _LAST_STATUS.update({"state": "dependencies_unavailable", "available": False,
                                 "runtime_self_tested": False, "error": f"{type(exc).__name__}: {str(exc)[:240]}"})
        return None
    offline = bool(local_files_only or os.environ.get("DVP_OFFLINE", "").strip() == "1")
    cache = _cache_dir()
    # Local cache first unless caller explicitly requests network bootstrap.
    modes = [True] if offline else ([True, False] if allow_download else [True])
    last_error = None
    for only_local in modes:
        try:
            processor = AutoImageProcessor.from_pretrained(
                MODEL_ID, cache_dir=str(cache), local_files_only=only_local,
                trust_remote_code=False)
            model = DFineForObjectDetection.from_pretrained(
                MODEL_ID, cache_dir=str(cache), local_files_only=only_local,
                trust_remote_code=False, use_safetensors=True)
            device = "cuda" if use_cuda and torch.cuda.is_available() else "cpu"
            model.to(device).eval()
            key = (MODEL_ID, device, str(cache))
            with _MODEL_LOCK:
                if _SHARED_DETECTOR is not None and _SHARED_KEY == key:
                    return _SHARED_DETECTOR
            detector = DFineDetector(model, processor, torch, use_cuda=use_cuda,
                                     confidence_threshold=confidence_threshold)
            # A forward pass is the gate. A blank image is allowed to yield zero objects.
            probe = np.zeros((480, 640, 3), dtype=np.uint8)
            rows = detector._predict(probe)
            detector.runtime_self_tested = isinstance(rows, list)
            detector.validated = detector.runtime_self_tested
            detector.model_note += " Runtime tensor/post-process self-test passed; no aerial accuracy claim."
            with _MODEL_LOCK:
                _SHARED_DETECTOR, _SHARED_KEY = detector, key
                _LAST_STATUS.update({"state": "ready", "available": True,
                                     "runtime_self_tested": True, "error": None,
                                     "device": detector.device, "runtime": detector.runtime,
                                     "model_name": detector.name, "model_cache": str(cache),
                                     "self_test_detections": len(rows), "completed_at": time.time()})
            return detector
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {str(exc)[:280]}"
            if only_local:
                continue
            break
    with _MODEL_LOCK:
        _LAST_STATUS.update({"state": "load_failed", "available": False,
                             "runtime_self_tested": False, "error": last_error})
    log.warning("D-FINE-S COCO primary belum aktif; production detection remains unavailable unless a separately gated model is approved: %s", last_error)
    return None


def prepare_dfine_model(*, allow_download: bool = True) -> dict:
    """Prepare public COCO-only checkpoint and write SHA-256/license cache manifest."""
    detector = load_dfine_detector(allow_download=allow_download, local_files_only=not allow_download)
    status = model_status()
    if detector is None:
        return status
    cache = _cache_dir()
    checkpoint_files = sorted(cache.rglob("*.safetensors"))
    hashes = []
    for file in checkpoint_files:
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        hashes.append({"path": str(file.relative_to(cache)), "size_bytes": file.stat().st_size,
                       "sha256": digest})
    manifest = {
        "model_id": MODEL_ID, "code_license": MODEL_LICENSE, "checkpoint_license": MODEL_LICENSE,
        "dataset": DATASET, "dataset_lineage": "COCO-only checkpoint; Objects365 variants excluded",
        "requires_login": False, "requires_api_key": False, "offline_after_download": True,
        "files": hashes, "validated_at": datetime_iso(), "runtime_self_tested": True,
    }
    target = cache / "drone_video_platform_dfine_manifest.json"
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, target)
    status = model_status()
    status["checkpoint_files"] = hashes
    status["manifest_path"] = str(target)
    return status


def datetime_iso() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")
