from types import SimpleNamespace
import sys

import numpy as np

from app.services.rtdetrv4_detector import (
    COCO_CLASS_NAMES,
    MODEL_REVISION,
    MODEL_SHA256,
    MODEL_SIZE_BYTES,
    MODEL_URL,
    RTDETRv4OnnxDetector,
    full_coverage_tiles,
)
from app.services.transport.tracking import create_bytetrack


def test_rtdetrv4_checkpoint_is_pinned_and_public_apache_bundle():
    assert MODEL_REVISION == "33df78ccfd11fd5109cde6100672e55eedd7fcbb"
    assert MODEL_URL.endswith(f"/{MODEL_REVISION}/LibreRTDETRv4s.onnx")
    assert len(MODEL_SHA256) == 64
    assert MODEL_SIZE_BYTES == 42_192_126
    assert len(COCO_CLASS_NAMES) == 80


def test_rtdetrv4_preprocess_contract_matches_pillow_bilinear():
    import cv2
    from PIL import Image
    frame = np.zeros((120, 240, 3), dtype=np.uint8)
    frame[:, :120] = (0, 0, 255)  # BGR red half
    blob = RTDETRv4OnnxDetector._preprocess(frame)
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    expected = np.asarray(Image.fromarray(rgb).resize((640, 640), Image.Resampling.BILINEAR))
    assert blob.shape == (1, 3, 640, 640)
    assert blob.dtype == np.float32
    np.testing.assert_allclose(blob[0].transpose(1, 2, 0), expected.astype(np.float32) / 255.0, atol=1e-6)


def test_rtdetrv4_detr_decoder_maps_boxes_and_classes_to_normalized_frame():
    detector = object.__new__(RTDETRv4OnnxDetector)
    detector.conf = 0.20
    detector.class_names = {index: name for index, name in enumerate(COCO_CLASS_NAMES)}
    logits = np.full((300, 80), -20.0, dtype=np.float32)
    logits[0, 2] = 4.0  # car
    boxes = np.zeros((300, 4), dtype=np.float32)
    boxes[0] = [0.5, 0.5, 0.4, 0.2]
    detector._forward = lambda _blob: (logits, boxes)
    rows = detector._decode_tile(np.zeros((640, 640, 3), dtype=np.uint8), 0, 0, 640, 640)
    car = next(row for row in rows if row["class_id"] == 2)
    assert car["label"] == "car"
    assert car["confidence"] > 0.95
    np.testing.assert_allclose(car["box"], [0.3, 0.4, 0.7, 0.6], atol=1e-6)
    assert car["model_source"] == "libre_rtdetrv4_s_coco"


def test_rtdetrv4_tiling_covers_frame_edges_and_has_overlap():
    tile, points = full_coverage_tiles(1920, 1080, tile_size=960, max_tiles=24)
    assert tile >= 960
    assert points
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    assert min(xs) == 0 and min(ys) == 0
    assert max(xs) + tile >= 1920
    assert max(ys) + tile >= 1080
    if len(xs) > 1:
        assert sorted(set(xs))[1] < tile + sorted(set(xs))[0]


def test_bytetrack_buffer_is_calibrated_to_effective_sample_fps(monkeypatch):
    captured = {}

    class FakeByteTrack:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    fake_supervision = SimpleNamespace(ByteTrack=FakeByteTrack, Detections=object)
    monkeypatch.setitem(sys.modules, "supervision", fake_supervision)
    tracker, module = create_bytetrack(frame_rate=4.6)
    assert isinstance(tracker, FakeByteTrack)
    assert module is fake_supervision
    assert captured["frame_rate"] == 5
    assert captured["lost_track_buffer"] == 90
    assert captured["minimum_matching_threshold"] == 0.80


def test_batch_detector_cache_switches_from_yolox_to_rtdetrv4_when_primary_finishes(monkeypatch):
    from app.services import ai_service
    from app.workers import batch_worker

    monkeypatch.setattr(batch_worker.db, "query", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(batch_worker, "_detector_cache", {})
    monkeypatch.setattr(ai_service, "load_ensemble_detector", lambda **_kwargs: SimpleNamespace(available=True, name="YOLOX-S fallback"))
    monkeypatch.setattr(ai_service, "_RTDETRV4_STATE", {"ready": False})
    monkeypatch.setattr(ai_service, "_YOLOX_S_STATE", {"ready": True})
    first = batch_worker._get_detector(allow_pretrained_download=False)
    assert first.name == "YOLOX-S fallback"

    monkeypatch.setattr(ai_service, "load_ensemble_detector", lambda **_kwargs: SimpleNamespace(available=True, name="RT-DETRv4-S primary"))
    monkeypatch.setattr(ai_service, "_RTDETRV4_STATE", {"ready": True})
    second = batch_worker._get_detector(allow_pretrained_download=False)
    assert second.name == "RT-DETRv4-S primary"


def test_uaip_model_registry_pins_the_rtdetrv4_checkpoint_hash():
    from app.core.uaip import models as model_registry
    entry = model_registry._verified_manifest_entries()[MODEL_URL]
    assert entry["sha256"] == MODEL_SHA256
    assert entry["checkpoint_license"] == "Apache-2.0"
