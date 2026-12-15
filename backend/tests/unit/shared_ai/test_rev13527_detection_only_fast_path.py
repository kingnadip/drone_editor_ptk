from __future__ import annotations

import hashlib

import numpy as np

from app.services.shared_ai import pipeline


class FakeDetector:
    available = True
    name = "fake-detector"
    runtime = "cpu"


def test_detection_only_bypasses_outer_visual_dag_and_reuses_frame_digest(monkeypatch, tmp_path):
    frame = np.zeros((32, 48, 3), dtype=np.uint8)
    captured = {}
    monkeypatch.setattr(pipeline, "model_fingerprint", lambda _detector: "model-fingerprint")

    def fake_detect(_detector, frame_value, **kwargs):
        captured["frame_digest"] = kwargs.get("frame_digest")
        captured["frame_bytes"] = hashlib.sha256(memoryview(np.ascontiguousarray(frame_value)).cast("B")).hexdigest()
        return [{"label": "motorbike", "confidence": 0.9, "box": [0.1, 0.1, 0.2, 0.2]}]

    monkeypatch.setattr(pipeline, "detect_regions_shared", fake_detect)
    monkeypatch.setattr(pipeline, "get_shared_orchestrator",
                        lambda: (_ for _ in ()).throw(AssertionError("outer DAG must not be used")))
    result = pipeline.build_frame_evidence(frame, video_path=str(tmp_path / "source.mp4"),
        timestamp_ms=1000, detector=FakeDetector(), consumer="trimmer", detection_only=True)
    assert result["status"] == "completed"
    assert result["orchestration"] == "shared_detection_store_single_flight"
    assert result["feature"] is None and result["quality"] is None and result["scene"] is None
    assert captured["frame_digest"] == captured["frame_bytes"]
    assert result["detection"]["detections"][0]["canonical_class"] == "motorcycle"
