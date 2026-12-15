from __future__ import annotations

import cv2
import numpy as np

from app.api import routes_training
from app.services.shared_ai.drone_evaluation_lab import evaluate_detector


def test_evaluation_lab_routes_are_registered_on_training_router():
    paths = {route.path for route in routes_training.router.routes}
    assert "/api/training/evaluation/runs" in paths
    assert "/api/training/evaluation/runs/{run_id}" in paths
    assert "/api/training/evaluation/runs/{run_id}/set-baseline" in paths


def test_yolox_auto_gate_honors_regression_when_baseline_exists(monkeypatch):
    class Store:
        def regression_for(self, _dataset_version_id, _metrics):
            return {"status": "regressed", "passed": False,
                    "message": "mAP50 turun di luar toleransi"}

    from app.services.shared_ai import drone_evaluation_lab
    monkeypatch.setattr(drone_evaluation_lab, "get_evaluation_lab_store", lambda: Store())
    metrics = {"test_images": 100, "precision_iou50_mean": 0.9,
               "recall_iou50_mean": 0.85, "mAP_50": 0.8, "mAP_50_95": 0.55}
    passed, detail = routes_training._yolox_metrics_auto_gate(metrics, "dataset-v1")
    assert passed is False
    assert detail["checks"]["automatic_quality_regression_passed"] is False
    assert detail["quality_regression"]["status"] == "regressed"


def test_evaluation_lab_runs_detector_against_a_real_local_fixture(tmp_path):
    image_path = tmp_path / "frame.jpg"
    image = np.zeros((100, 100, 3), dtype=np.uint8)
    assert cv2.imwrite(str(image_path), image)

    class Detector:
        available = True
        name = "Fixture detector"
        runtime = "cpu-fixture"

    def detect(_detector, _frame, _index):
        return [{"label": "car", "confidence": 0.99, "box": [10, 10, 40, 40]}]

    annotation = {"id": "ann-1", "video_id": "video-1", "boxes": [
        {"class_name": "car", "x": 0.1, "y": 0.1, "width": 0.3, "height": 0.3}
    ]}
    result = evaluate_detector(Detector(), [annotation], resolve_frame=lambda _row: image_path, detect_fn=detect)
    assert result["evaluation_complete"] is True
    assert result["test_images"] == 1
    assert result["mAP_50"] == 1.0
