from __future__ import annotations

from app.services.shared_ai.drone_evaluation_lab import (
    EvaluationLabStore, source_video_split, summarize_detection_metrics,
)
from app.services.shared_ai.quality_regression import compare_quality


def test_source_video_split_keeps_all_frames_from_same_video_together():
    groups = [f"video-{index}" for index in range(20)]
    split = source_video_split("dataset-v1", groups)
    assert set(split) == set(groups)
    assert {split[group] for group in groups} == {"train", "val", "test"}
    assert len([key for key, value in split.items() if value == "test"]) >= 1


def test_coco_style_metrics_exact_prediction_reaches_one():
    ground_truths = [{"image_id": "a", "boxes": [{"class_name": "car", "box": [0.1, 0.1, 0.4, 0.4], "area_px": 900}]}]
    predictions = [{"image_id": "a", "class_name": "car", "confidence": 0.99, "box": [0.1, 0.1, 0.4, 0.4]}]
    metrics = summarize_detection_metrics(ground_truths, predictions, source_video_groups=1, elapsed_seconds=0.1)
    assert metrics["mAP_50"] == 1.0
    assert metrics["mAP_50_95"] == 1.0
    assert metrics["precision_iou50_mean"] == 1.0
    assert metrics["recall_iou50_mean"] == 1.0


def test_coco_style_metrics_penalize_missing_detection():
    ground_truths = [{"image_id": "a", "boxes": [{"class_name": "truck", "box": [0.1, 0.1, 0.4, 0.4], "area_px": 900}]}]
    metrics = summarize_detection_metrics(ground_truths, [], source_video_groups=1, elapsed_seconds=0.1)
    assert metrics["mAP_50"] == 0.0
    assert metrics["recall_iou50_mean"] == 0.0


def test_quality_regression_requires_baseline_and_detects_material_drop():
    candidate = {"mAP_50": 0.70, "mAP_50_95": 0.50,
                 "precision_iou50_mean": 0.80, "recall_iou50_mean": 0.75}
    missing = compare_quality(candidate, None)
    assert missing["status"] == "baseline_missing" and missing["passed"] is False
    baseline = {"mAP_50": 0.75, "mAP_50_95": 0.55,
                "precision_iou50_mean": 0.80, "recall_iou50_mean": 0.75}
    result = compare_quality(candidate, baseline)
    assert result["status"] == "regressed"
    assert "mAP_50" in result["failed_metrics"]


def test_evaluation_baseline_persists_only_complete_adequate_test_run(tmp_path):
    store = EvaluationLabStore(tmp_path / "evaluation.sqlite3")
    run_id = store.create_run("dataset-v1")
    metrics = {"evaluation_complete": True, "test_images": 25, "dataset_source_video_groups": 8,
               "mAP_50": 0.7, "mAP_50_95": 0.45,
               "precision_iou50_mean": 0.8, "recall_iou50_mean": 0.75}
    store.update_run(run_id, status="completed", progress=1.0, result={"metrics": metrics})
    baseline = store.set_baseline("dataset-v1", run_id)
    assert baseline["run_id"] == run_id
    assert store.regression_for("dataset-v1", metrics)["status"] == "passed"


def test_evaluation_baseline_rejects_incomplete_run(tmp_path):
    store = EvaluationLabStore(tmp_path / "evaluation.sqlite3")
    run_id = store.create_run("dataset-v1")
    metrics = {"evaluation_complete": False, "test_images": 25, "dataset_source_video_groups": 8,
               "mAP_50": 0.7, "mAP_50_95": 0.45,
               "precision_iou50_mean": 0.8, "recall_iou50_mean": 0.75}
    store.update_run(run_id, status="completed", result={"metrics": metrics})
    try:
        store.set_baseline("dataset-v1", run_id)
    except ValueError:
        pass
    else:
        raise AssertionError("Incomplete evaluations must not become baselines")


def test_evaluation_store_marks_stale_jobs_interrupted_instead_of_replaying(tmp_path):
    store = EvaluationLabStore(tmp_path / "evaluation.sqlite3")
    run_id = store.create_run("dataset-v1")
    store.update_run(run_id, status="running", stage="inferensi")
    assert store.mark_orphaned_runs(set()) == 1
    run = store.get_run(run_id)
    assert run["status"] == "interrupted"
    assert "tidak dilanjutkan otomatis" in run["error"]


def test_quality_regression_fails_closed_when_required_metric_is_missing():
    baseline = {"mAP_50": 0.7, "mAP_50_95": 0.5,
                "precision_iou50_mean": 0.8, "recall_iou50_mean": 0.75}
    candidate = {"mAP_50": 0.71, "mAP_50_95": 0.51,
                 "precision_iou50_mean": 0.81}
    result = compare_quality(candidate, baseline)
    assert result["status"] == "insufficient_metrics"
    assert result["passed"] is False
    assert "recall_iou50_mean" in result["missing_metrics"]
