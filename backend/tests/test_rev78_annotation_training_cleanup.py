from pathlib import Path


def test_auto_label_creates_unapproved_editable_draft(monkeypatch, tmp_path):
    import cv2
    import numpy as np
    from app.api import routes_training

    job_id, video_id, filename = "jobid12345678", "abcdefghijk", "frame_001.jpg"
    frame_path = tmp_path / filename
    assert cv2.imwrite(str(frame_path), np.zeros((100, 200, 3), dtype=np.uint8))
    monkeypatch.setattr(routes_training, "_resolve_import_frame", lambda *_: (
        {"job_id": job_id, "location": "Merak", "area": "Dermaga"},
        {"video_id": video_id, "title": "Drone Merak", "frames": [{"filename": filename, "timestamp_seconds": 4.0}]},
        frame_path,
    ))
    monkeypatch.setattr(routes_training, "_annotation_dir", lambda: tmp_path / "annotation_workspace")
    monkeypatch.setattr(routes_training, "_read_annotations", lambda: {"version": 1, "annotations": []})

    class FakeDetector:
        available = True
        name = "Fake local ensemble"
        def detect_regions(self, _frame):
            return [{"class_id": 2, "label": "car", "confidence": .91, "box": [.1, .2, .4, .6]}]

    import app.services.ai_service as ai_service
    monkeypatch.setattr(ai_service, "load_ensemble_detector", lambda use_cuda=False: FakeDetector())
    result = routes_training.auto_label_frame(routes_training.AutoLabelFrameBody(
        job_id=job_id, video_id=video_id, frame_filename=filename, confidence_threshold=.2))
    annotation = result["annotation"]
    assert result["detections"] == 1
    assert annotation["status"] == "draft"
    assert annotation["annotation_source"] == "local_detector_auto_label"
    assert annotation["boxes"][0]["class_name"] == "car"
    assert annotation["boxes"][0]["confidence"] == .91


def test_cleanup_preview_and_permanent_cleanup_are_scoped_to_generated_files(monkeypatch, tmp_path):
    from app.api import routes_storage
    from app.core.config import paths

    monkeypatch.setattr(paths, "temporary", tmp_path / "temporary")
    monkeypatch.setattr(paths, "exports", tmp_path / "exports")
    monkeypatch.setattr(paths, "data", tmp_path)
    monkeypatch.setattr(paths, "models", tmp_path / "models")
    monkeypatch.setattr(paths, "dataset", tmp_path / "models" / "dataset")
    monkeypatch.setattr(paths, "logs", tmp_path / "logs")
    temp = paths.temporary / "old_preview.tmp"
    temp.parent.mkdir(parents=True); temp.write_text("temporary")
    original = tmp_path / "uploads" / "original.mp4"
    original.parent.mkdir(parents=True); original.write_bytes(b"source")
    database = tmp_path / "database" / "ai_drone_trimmer.db"
    database.parent.mkdir(parents=True); database.write_bytes(b"db")

    preview = routes_storage.cleanup_preview()
    assert preview["categories"]["temporary"]["count"] == 1
    result = routes_storage.cleanup(routes_storage.CleanupRequest(
        categories=["temporary"], confirmation="HAPUS PERMANEN"))
    assert result["deleted_count"] == 1
    assert not temp.exists()
    assert original.exists() and database.exists()


def test_candidate_review_ui_exposes_explainable_recommendation_score():
    root = Path(__file__).resolve().parents[2]
    ui = (root / "frontend/src/trimmer/pages/Review.jsx").read_text(encoding="utf-8")
    worker = (root / "backend/app/workers/batch_worker.py").read_text(encoding="utf-8")
    assert "c.recommendation.score_percent" in ui
    assert "quality_score_breakdown" in worker
    assert "recommendation_score" in worker


def test_yolox_training_is_isolated_and_test_metrics_are_separate():
    root = Path(__file__).resolve().parents[2]
    runner = (root / "training/yolox/train_local.py").read_text(encoding="utf-8")
    evaluator = (root / "training/yolox/evaluate_onnx_metrics.py").read_text(encoding="utf-8")
    assert "-m", "venv" in runner
    assert "download.pytorch.org/whl/cu118" in runner
    assert "DVP_EVAL_SPLIT" in runner
    assert "instances_test2017.json" in evaluator
    assert "mAP_50_95" in evaluator and "precision_iou50_mean" in evaluator and "recall_iou50_mean" in evaluator


def test_dataset_export_splits_by_source_video_and_balances_lighting_train_only(monkeypatch, tmp_path):
    import json
    import zipfile
    import cv2
    import numpy as np
    from app.api import routes_training

    frames = {}
    annotations = []
    for index, (video_id, light, brightness) in enumerate([
        ("video_source_a", "daylight", 180),
        ("video_source_b", "night_dark", 24),
        ("video_source_c", "night_dark", 32),
        ("video_source_d", "dusk", 85),
        ("video_source_e", "daylight", 160),
        ("video_source_f", "night_dark", 28),
    ]):
        frame = tmp_path / f"{video_id}.jpg"
        image = np.full((80, 120, 3), brightness, dtype=np.uint8)
        assert cv2.imwrite(str(frame), image)
        frames[video_id] = frame
        annotations.append({"id": f"ann_{index}", "job_id": "jobid12345678", "video_id": video_id,
            "frame_filename": frame.name, "frame_sha256": f"hash{index}", "lighting_condition": light,
            "boxes": [{"class_name": "car", "x": .2, "y": .2, "width": .2, "height": .2}]})
    monkeypatch.setattr(routes_training, "_read_dataset_versions", lambda: {"versions": [{
        "version_id": "dataset-v9999-test", "name": "test", "annotations": annotations
    }]})
    monkeypatch.setattr(routes_training, "_annotation_dir", lambda: tmp_path / "annotation_workspace")
    monkeypatch.setattr(routes_training, "_resolve_import_frame", lambda job, video, filename: (
        {"job_id": job}, {"video_id": video}, frames[video]))
    response = routes_training.export_dataset_version("dataset-v9999-test")
    with zipfile.ZipFile(response.path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["training_ready"] is True
        assert manifest["source_video_groups"] == 6
        assert set(manifest["split_counts"]) == {"train", "val", "test"}
        assert manifest["synthetic_lighting_variants"] >= 0
        assert "hanya pada train" in manifest["balancing_note"]
        split_groups = {"train": set(), "val": set(), "test": set()}
        for split in split_groups:
            coco = json.loads(archive.read(f"annotations/instances_{split}2017.json"))
            split_groups[split] = {image["video_id"] for image in coco["images"]}
        assert not (split_groups["train"] & split_groups["val"])
        assert not (split_groups["train"] & split_groups["test"])
        assert not (split_groups["val"] & split_groups["test"])
        test_coco = json.loads(archive.read("annotations/instances_test2017.json"))
        assert all(image.get("is_synthetic") is not True for image in test_coco["images"])
        assert all("/" not in image["file_name"] and "\\" not in image["file_name"] for image in test_coco["images"])
        assert all(f"test2017/{image['file_name']}" in archive.namelist() for image in test_coco["images"])


def test_registered_yolox_class_ids_are_mapped_without_colliding_with_coco():
    import numpy as np
    from app.services.ai_service import RegisteredClassMappedDetector, EnsembleDetector, COCO_CLASS_NAMES

    class FakeDetector:
        available = validated = runtime_self_tested = True
        name = "custom"
        runtime = "opencv-dnn"
        def detect_regions(self, _frame):
            return [
                {"class_id": 0, "label": "car", "confidence": .8, "box": [.1, .1, .2, .2]},
                {"class_id": 1, "label": "road", "confidence": .7, "box": [.4, .4, .8, .8]},
            ]

    mapped = RegisteredClassMappedDetector(FakeDetector(), ["car", "road"], "custom-drone-yolox")
    rows = mapped.detect_regions(np.zeros((10, 10, 3), dtype=np.uint8))
    assert rows[0]["class_id"] == COCO_CLASS_NAMES.index("car")
    assert rows[1]["class_id"] >= 1000
    ensemble = EnsembleDetector([mapped])
    assert rows[0]["class_id"] in ensemble.vehicle_class_ids
    assert rows[1]["class_id"] in ensemble.class_names_by_id


def test_historical_candidates_receive_display_only_recommendation_score():
    from app.services.timeline_service import _cand_public
    row = {"id": 99, "t_start": 0.0, "t_end": 5.0, "quality_score": .75, "sharpness_score": .8,
           "stability_score": .7, "relevance_score": .85, "activity_score": .6,
           "features": {"blur_fraction": .01, "obstruction_fraction": .02, "stutter_fraction": .0,
                        "eligible": True}}
    result = _cand_public(row)
    assert result["recommendation"]["status"] == "review"
    assert 0 <= result["recommendation"]["score_percent"] <= 100
    assert result["quality_score_breakdown"]["version"] == "historical_display_v1"
