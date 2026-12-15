from pathlib import Path


def test_iou_tracker_assigns_distinct_persistent_ids_to_multiple_objects():
    from app.services.transport.tracking import IoUObjectTracker
    tracker = IoUObjectTracker(iou_threshold=0.2, max_age=3)
    first = [
        {"class_id": 2, "label": "car", "box": [0.05, 0.10, 0.18, 0.22]},
        {"class_id": 2, "label": "car", "box": [0.55, 0.10, 0.70, 0.24]},
        {"class_id": 7, "label": "truck", "box": [0.30, 0.55, 0.48, 0.78]},
    ]
    tracker.update(first, 0)
    ids_first = [row["track_id"] for row in first]
    assert len(set(ids_first)) == 3
    second = [
        {"class_id": 2, "label": "car", "box": [0.06, 0.10, 0.19, 0.22]},
        {"class_id": 2, "label": "car", "box": [0.56, 0.10, 0.71, 0.24]},
        {"class_id": 7, "label": "truck", "box": [0.31, 0.55, 0.49, 0.78]},
    ]
    tracker.update(second, 1)
    assert [row["track_id"] for row in second] == ids_first


def test_ai_analysis_preserves_full_resolution_for_tiled_detector_and_emits_object_ids():
    root = Path(__file__).parents[2]
    source = (root / "backend/app/services/ai_analysis_queue.py").read_text(encoding="utf-8")
    assert "build_frame_evidence(" in source
    assert 'consumer="ai_analysis"' in source
    assert "maxw = 1280" not in source
    assert "IoUObjectTracker" in source
    assert '"object_id": d.get("object_id")' in source
    assert '"unique_objects_by_class"' in source


def test_export_policy_disables_enhancement_and_crossfade_but_preserves_truthful_provenance():
    root = Path(__file__).parents[2]
    source = (root / "backend/app/services/export_service.py").read_text(encoding="utf-8")
    assert "_enhancement_requested" not in source
    assert "_concat_smooth" not in source
    assert '"visual_enhancement_applied": False' in source
    assert '"synthetic_frames_added": False' in source
    assert '"technical_normalization"' in source
    assert "footage resolusi rendah memerlukan denoise/upscale konservatif" not in source


def test_training_youtube_is_not_production_source_and_never_auto_labels_unlabelled_videos():
    root = Path(__file__).parents[2]
    source = (root / "backend/app/api/routes_training.py").read_text(encoding="utf-8")
    assert '"trains_neural_weights": False' in source
    assert '"unlabelled_youtube": "never treated as ground-truth labels' in source
    assert '"isolated_from_production_source_manager": True' in source


def test_training_status_distinguishes_runtime_baselines_from_actual_training():
    from app.api.routes_training import training_pipeline_status
    status = training_pipeline_status()
    assert status["baseline_ml"]["status"] == "classical_cv_active_not_trained_ml"
    assert status["baseline_deep_learning"]["automatic_install"].startswith("public checkpoint")
    assert status["training_reference"]["trains_neural_weights"] is False
    assert "unlabelled_youtube" in status["automatic_training_policy"]
