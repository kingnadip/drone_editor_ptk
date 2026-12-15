from __future__ import annotations

import hashlib

import numpy as np

from app.services.video_service import advance_capture


class FakeCapture:
    def __init__(self, *, refuse_seek: bool = False):
        self.position = 0
        self.grabs = 0
        self.seeks = 0
        self.refuse_seek = refuse_seek

    def set(self, _property, value):
        self.seeks += 1
        if self.refuse_seek:
            return False
        self.position = int(value)
        return True

    def get(self, _property):
        return self.position

    def grab(self):
        self.position += 1
        self.grabs += 1
        return True


def test_pass5_sparse_seek_skips_large_native_frame_gaps_without_grabbing_them():
    capture = FakeCapture()
    metrics = {}
    assert advance_capture(
        capture, 1, 18_001, seek_gap=45, max_fallback_grabs=90, metrics=metrics
    )
    assert capture.seeks == 1
    assert capture.grabs == 0
    assert metrics["seek_successes"] == 1
    assert metrics["frames_skipped_by_verified_seek"] == 18_000


def test_pass5_bounds_sequential_fallback_when_decoder_refuses_long_seek():
    capture = FakeCapture(refuse_seek=True)
    capture.position = 1  # CAP_PROP_POS_FRAMES reports the next readable frame.
    metrics = {}
    assert not advance_capture(
        capture, 1, 18_001, seek_gap=45, max_fallback_grabs=90, metrics=metrics
    )
    assert capture.grabs == 0
    assert metrics["seek_failures"] == 1
    assert metrics["bounded_fallback_rejections"] == 1


def test_small_seek_fallback_remains_compatible_when_backend_refuses_seek():
    capture = FakeCapture(refuse_seek=True)
    metrics = {}
    assert advance_capture(
        capture, 0, 80, seek_gap=30, max_fallback_grabs=90, metrics=metrics
    )
    assert capture.grabs == 80
    assert metrics["fallback_grab_frames"] == 80


def test_detection_cache_accepts_precomputed_frame_and_model_fingerprints():
    from app.services.shared_ai import detection

    frame = np.zeros((24, 32, 3), dtype=np.uint8)

    class Detector:
        available = True
        name = "test-detector"
        runtime = "cpu"

        def detect_regions(self, _frame):
            return []

    detector = Detector()
    digest = hashlib.sha256(memoryview(np.ascontiguousarray(frame)).cast("B")).hexdigest()
    fingerprint = detection.model_fingerprint(detector)
    normal = detection._key("source.mp4", 1000, frame, detector)
    reused = detection._key(
        "source.mp4", 1000, frame, detector,
        frame_digest=digest, detector_fingerprint=fingerprint,
    )
    assert normal == reused


def test_detection_only_pipeline_skips_redundant_outer_dag_transactions(monkeypatch):
    from app.services.shared_ai import pipeline

    frame = np.zeros((24, 32, 3), dtype=np.uint8)

    class Detector:
        available = True
        name = "test-detector"

        def detect_regions(self, _frame):
            return []

    detector = Detector()
    calls = []

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Detection-only Trimmer path must not register redundant DAG transactions")

    def fake_detect(_detector, _frame, **kwargs):
        calls.append(kwargs)
        return [{"label": "car", "class_id": 2, "confidence": 0.9, "box": [0.1, 0.2, 0.4, 0.6]}]

    monkeypatch.setattr(pipeline, "get_shared_scheduler", forbidden)
    monkeypatch.setattr(pipeline, "get_shared_orchestrator", forbidden)
    monkeypatch.setattr(pipeline, "get_visual_evidence_store", forbidden)
    monkeypatch.setattr(pipeline, "detect_regions_shared", fake_detect)
    monkeypatch.setattr(pipeline, "_source_identity", lambda _path: "source-signature")
    result = pipeline.build_frame_evidence(
        frame, video_path="source.mp4", timestamp_ms=1200,
        detector=detector, consumer="ai_trimmer", detection_only=True,
    )
    assert len(calls) == 1
    assert len(calls[0]["frame_digest"]) == 64
    assert calls[0]["detector_fingerprint"]
    assert result["feature"] is None and result["quality"] is None and result["scene"] is None
    assert result["detection"]["detections"][0]["canonical_class"] == "car"
    assert result["orchestration"] == "shared_detection_store_single_flight"


def test_detection_evidence_store_persists_and_releases_lease_atomically(tmp_path):
    from app.services.shared_ai.evidence_store import SharedDetectionEvidenceStore

    store = SharedDetectionEvidenceStore(db_path=tmp_path / "detection.sqlite3")
    status, token, cached = store.acquire_lease("sample-key", wait_seconds=0)
    assert status == "owner" and token and cached is None
    rows = [{"label": "car", "confidence": 0.9}]
    store.put_and_release("sample-key", rows, token)
    status, next_token, cached = store.acquire_lease("sample-key", wait_seconds=0)
    assert status == "cached"
    assert next_token is None
    assert cached == rows
