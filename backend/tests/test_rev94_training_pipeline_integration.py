from __future__ import annotations

import json
import sqlite3
from pathlib import Path


def test_training_placeholder_is_blocked_only_in_training_intake():
    from app.services import youtube_source_service as yt
    url = "https://www.youtube.com/playlist?list=PL1234567890"
    assert yt.is_training_placeholder_playlist_url(url) is True
    # The generic production-source parser retains its previous classification;
    # the isolated training queue applies the stricter demo-fixture guard.
    assert yt.is_placeholder_playlist_url(url) is False
    try:
        yt.discover_training_reference(url, max_scan=5, location="Pelabuhan Merak")
    except yt.YouTubeSourceError as exc:
        assert "placeholder" in str(exc).casefold()
    else:
        raise AssertionError("Training placeholder URL must be rejected before network discovery")


def test_training_reference_queue_cleanup_removes_only_exact_placeholder_jobs(tmp_path):
    import importlib.util
    root = Path(__file__).parents[2]
    module_path = root / "scripts/ops/prepare_persistent_data.py"
    spec = importlib.util.spec_from_file_location("prepare_persistent_data_rev94", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db_dir = tmp_path / "database"
    db_dir.mkdir()
    conn = sqlite3.connect(db_dir / "ai_drone_trimmer.db")
    conn.execute("CREATE TABLE training_reference_jobs(job_id TEXT PRIMARY KEY, payload_json TEXT)")
    conn.execute("CREATE TABLE training_reference_items(job_id TEXT, video_id TEXT)")
    conn.executemany("INSERT INTO training_reference_jobs VALUES(?,?)", [
        ("demo1", json.dumps({"source_url": "https://www.youtube.com/playlist?list=PL1234567890"})),
        ("real1", json.dumps({"source_url": "https://www.youtube.com/playlist?list=PLREAL123456789"})),
    ])
    conn.executemany("INSERT INTO training_reference_items VALUES(?,?)", [("demo1", "x"), ("real1", "y")])
    conn.commit(); conn.close()
    removed = module._sanitize_known_demo_source_records(tmp_path)
    conn = sqlite3.connect(db_dir / "ai_drone_trimmer.db")
    jobs = conn.execute("SELECT job_id FROM training_reference_jobs ORDER BY job_id").fetchall()
    items = conn.execute("SELECT job_id FROM training_reference_items ORDER BY job_id").fetchall()
    conn.close()
    assert removed["training_placeholder_jobs"] == 1
    assert removed["training_placeholder_items"] == 1
    assert jobs == [("real1",)] and items == [("real1",)]


def test_trained_quality_pipeline_reports_missing_model_without_claiming_it_runs(tmp_path):
    from app.services import trained_quality_pipeline
    result = trained_quality_pipeline.score_video_windows(tmp_path / "missing.mp4", 30.0)
    assert result["available"] is False
    assert result["state"] in {"not_trained", "runtime_unavailable"}


def test_transport_architecture_status_marks_unimplemented_capabilities_truthfully():
    from app.services.transport.pipeline import architecture_status
    result = architecture_status()
    states = {row["name"]: row["implementation_state"] for row in result["stages"]}
    assert states["vehicle_detection"] == "conditional"
    assert states["forecast"] == "conditional"
    assert states["scene_detection"] == "partial"
    assert result["streaming"]["youtube_live_rolling_buffer"] == "not_implemented"
    assert result["forecast"]["lightgbm_model"] == "not_trained_or_enabled"


def test_training_pipeline_status_exposes_isolated_sources_and_model_routes():
    from app.api.routes_training import training_pipeline_status
    result = training_pipeline_status()
    assert result["source_separation"]["training_reference"]["isolated_from_production_source_manager"] is True
    assert result["source_separation"]["production_monitoring"]["isolated_from_training_reference_queue"] is True
    assert "Trimmer" in result["detector"]["shared_by"]
    assert result["yolox_finetuning"]["requires_reviewed_bounding_box_annotations"] is True


def test_shot_quality_training_endpoint_is_enabled_but_requires_real_labelled_video(monkeypatch):
    from fastapi import HTTPException
    from app.api import routes_training
    monkeypatch.setattr(routes_training, "_shot_quality_video_counts", lambda: {"good": 0, "bad": 0})
    try:
        routes_training.start_shot_quality_training(routes_training.ShotQualityTrainRequest())
    except HTTPException as exc:
        assert exc.status_code == 409
        assert exc.detail["state"] == "insufficient_data"
    else:
        raise AssertionError("Training without real labelled video examples must not start")


def test_ai_analysis_keeps_custom_non_vehicle_detection_labels_without_vehicle_coercion():
    from app.services.ai_analysis_queue import _resolve_detection_label

    class CustomDetector:
        class_names = {1001: "building", 1002: "tree", 2: "car"}
        class_names_by_id = class_names

    detector = CustomDetector()
    assert _resolve_detection_label({"class_id": 1001}, detector) == "building"
    assert _resolve_detection_label({"class_id": 1002}, detector) == "tree"
    assert _resolve_detection_label({"class_id": 2, "label": "airplane"}, detector) == "airplane"


def test_yolox_auto_promotion_requires_independent_test_quality_and_a_passed_baseline(monkeypatch):
    from app.api.routes_training import _yolox_metrics_auto_gate
    from app.services.shared_ai import drone_evaluation_lab

    class PassedBaseline:
        def regression_for(self, _dataset_version_id, _metrics):
            return {"status": "passed", "passed": True, "message": "Held-out baseline regression passed."}

    class MissingBaseline:
        def regression_for(self, _dataset_version_id, _metrics):
            return {"status": "baseline_missing", "passed": False, "message": "Baseline belum ditetapkan."}

    metrics = {
        "test_images": 30, "precision_iou50_mean": 0.75, "recall_iou50_mean": 0.65,
        "mAP_50": 0.52, "mAP_50_95": 0.24,
    }
    monkeypatch.setattr(drone_evaluation_lab, "get_evaluation_lab_store", lambda: PassedBaseline())
    passed, detail = _yolox_metrics_auto_gate(metrics, "dataset-v1")
    assert passed is True and all(detail["checks"].values())

    monkeypatch.setattr(drone_evaluation_lab, "get_evaluation_lab_store", lambda: MissingBaseline())
    passed, detail = _yolox_metrics_auto_gate(metrics, "dataset-v1")
    assert passed is False
    assert detail["checks"]["automatic_quality_regression_passed"] is False
    assert detail["quality_regression"]["status"] == "baseline_missing"

    monkeypatch.setattr(drone_evaluation_lab, "get_evaluation_lab_store", lambda: PassedBaseline())
    weak_metrics = {**metrics, "mAP_50_95": 0.12}
    passed, detail = _yolox_metrics_auto_gate(weak_metrics, "dataset-v1")
    assert passed is False and detail["checks"]["mAP50_95_min_0_20"] is False


def test_persistent_migration_removes_only_exact_whatsapp_streams_demo_source(tmp_path):
    import importlib.util
    root = Path(__file__).parents[2]
    spec = importlib.util.spec_from_file_location("prepare_persistent_data_source_fixture", root / "scripts/ops/prepare_persistent_data.py")
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    manager = tmp_path / "source_manager"; manager.mkdir()
    config = {"youtube": {"sources": [
        {"source_id": "08d56f763dac", "source_url": "https://www.youtube.com/@pantauan-merak/streams",
         "source_origin": "whatsapp_report", "label": "WhatsApp · Streams · Kanal Pantauan"},
        {"source_id": "user-real", "source_url": "https://www.youtube.com/@user-real/streams",
         "source_origin": "whatsapp_report", "label": "Pantauan saya"},
    ], "videos": []}}
    (manager / "config.json").write_text(json.dumps(config), encoding="utf-8")
    removed = module._sanitize_known_demo_source_records(tmp_path)
    result = json.loads((manager / "config.json").read_text(encoding="utf-8"))
    assert removed["sources"] == 1
    assert [row["source_id"] for row in result["youtube"]["sources"]] == ["user-real"]


def test_failed_training_reference_import_retries_same_job_without_duplicate_history(monkeypatch):
    import uuid
    from app.api import routes_training
    from app.database import db
    db.init_db()
    routes_training._ensure_reference_import_db()
    job_id = "retry-test-" + uuid.uuid4().hex[:10]
    job = {"job_id": job_id, "source_purpose": "training_reference_only",
           "source_url": "https://www.youtube.com/playlist?list=PLRETRYTEST0001",
           "location": "Lokasi Uji", "area": "", "status": "failed", "retry_count": 0,
           "created_at": routes_training.datetime.now(routes_training.timezone.utc).isoformat(),
           "updated_at": routes_training.datetime.now(routes_training.timezone.utc).isoformat(),
           "rights_confirmed": True, "items": []}
    routes_training._persist_reference_job(job)
    submitted = []
    monkeypatch.setattr(routes_training._REFERENCE_IMPORT_EXECUTOR, "submit", lambda fn, value: submitted.append((fn, value)))
    result = routes_training.retry_reference_import(job_id)
    saved = routes_training._read_reference_job(job_id)
    assert result["job"]["job_id"] == job_id
    assert saved["status"] == "queued" and saved["retry_count"] == 1
    assert len(submitted) == 1 and submitted[0][1] == job_id
    db.execute("DELETE FROM training_reference_jobs WHERE job_id=?", (job_id,))
