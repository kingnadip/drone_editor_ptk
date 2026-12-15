from pathlib import Path


def test_reference_import_limit_is_not_24_and_zero_means_all():
    from app.api.routes_training import ReferenceUrlImportBody

    base = {"source_url": "https://www.youtube.com/watch?v=abcdefghijk",
            "location": "Pelabuhan Merak", "rights_confirmed": True}
    assert ReferenceUrlImportBody(**base).max_videos == 0
    assert ReferenceUrlImportBody(**{**base, "max_videos": 240}).max_videos == 240
    try:
        ReferenceUrlImportBody(**{**base, "max_videos": 50001})
    except Exception:
        pass
    else:
        raise AssertionError("Safety cap 50,000 must be enforced")


def test_training_filename_contains_location_date_light_and_video_identity():
    from app.api.routes_training import _training_standard_filename

    name = _training_standard_filename("Pelabuhan Merak", "Dermaga 1", "20261127", "193015",
                                       "night_dark", "abcdefghijk", ".mp4")
    assert name == "TRAIN_LOC-PELABUHAN_MERAK_AREA-DERMAGA_1_20261127_193015_NIGHT_DARK_VID-ABCDEFGHIJK.mp4"
    from app.api.routes_training import _candidate_recorded_datetime
    assert _candidate_recorded_datetime({"published_at": "2026-11-27T19:30:15Z"}, {}) == ("UNDATED", "UNTIMED")


def test_training_reference_jobs_and_items_are_separate_sqlite_rows(tmp_path, monkeypatch):
    import os
    from app.core.config import paths
    from app.database import db
    from app.api import routes_training

    previous = os.environ.get("ADT_DATA_DIR")
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "data"))
    paths.refresh()
    db.close_thread_conn()
    db.init_db()
    monkeypatch.setattr(routes_training, "_read", lambda: {"reference_import_jobs": [], "examples": [], "hashes": {}})
    routes_training._REFERENCE_IMPORT_DB_MIGRATED = False
    try:
        job = {"job_id": "rev77-training-job", "status": "queued", "max_videos": 0,
               "created_at": db.now_iso(), "updated_at": db.now_iso(), "items": []}
        routes_training._persist_reference_job(job)
        routes_training._set_reference_import_item("rev77-training-job", "abcdefghijk", {
            "status": "needs_operator_review", "standardized_filename": "TRAIN_LOC_A.mp4"})
        loaded = routes_training._read_reference_job("rev77-training-job", include_items=True)
        assert loaded["max_videos"] == 0
        assert loaded["items"][0]["standardized_filename"] == "TRAIN_LOC_A.mp4"
        assert db.scalar("SELECT COUNT(*) FROM training_reference_jobs WHERE job_id=?", ("rev77-training-job",)) == 1
        assert db.scalar("SELECT COUNT(*) FROM training_reference_items WHERE job_id=?", ("rev77-training-job",)) == 1
    finally:
        db.close_thread_conn()
        routes_training._REFERENCE_IMPORT_DB_MIGRATED = False
        if previous is None:
            os.environ.pop("ADT_DATA_DIR", None)
        else:
            os.environ["ADT_DATA_DIR"] = previous
        paths.refresh()


def test_visual_condition_assesses_day_night_and_preserves_source_frame():
    import numpy as np
    from app.services.visual_condition import assess_frame, enhance_for_detection

    dark = np.full((180, 320, 3), 18, dtype=np.uint8)
    rng = np.random.default_rng(77)
    day = np.clip(150 + rng.normal(0, 35, (180, 320, 3)), 0, 255).astype(np.uint8)
    assert assess_frame(dark)["condition"] in {"night_very_dark", "night_dark"}
    assert assess_frame(day)["condition"] == "daylight"
    original = dark.copy()
    enhanced, meta = enhance_for_detection(dark)
    assert enhanced.shape == dark.shape
    assert np.array_equal(dark, original)
    assert meta["source_frame_preserved"] is True


def test_yolox_s_model_manifest_is_public_apache_and_sha_pinned():
    from app.services.opencv_zoo_yolox import MODEL_URL, MODEL_SHA256, OpenCVZooYoloXDetector
    assert "huggingface.co/opencv/object_detection_yolox/resolve/main/" in MODEL_URL
    assert MODEL_SHA256 == "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063"
    import numpy as np
    letterboxed, scale = OpenCVZooYoloXDetector._letterbox(np.zeros((360, 640, 3), dtype=np.uint8))
    assert letterboxed.shape == (640, 640, 3)
    assert 0 < scale <= 1


def test_ensemble_merges_cross_model_consensus_without_dropping_unique_boxes():
    import numpy as np
    from app.services.ai_service import EnsembleDetector

    class FakeDetector:
        available = validated = runtime_self_tested = True
        name = "fake"
        def __init__(self, source, rows):
            self.source, self.rows = source, rows
        def detect_regions(self, _frame):
            return [dict(row, model_source=self.source) for row in self.rows]

    rows_a = [{"class_id": 2, "label": "car", "confidence": .80, "box": [.1, .1, .3, .3]},
              {"class_id": 7, "label": "truck", "confidence": .70, "box": [.6, .6, .8, .8]}]
    rows_b = [{"class_id": 2, "label": "car", "confidence": .75, "box": [.11, .1, .31, .3]}]
    ensemble = EnsembleDetector([FakeDetector("nano", rows_a), FakeDetector("yolox", rows_b)])
    result = ensemble.detect_regions(np.zeros((100, 100, 3), dtype=np.uint8))
    assert len(result) == 2
    car = next(row for row in result if row["class_id"] == 2)
    assert car["ensemble_consensus"] is True
    assert set(car["supporting_models"]) == {"nano", "yolox"}


def test_rev77_schema_and_media_ingestion_metadata_enrichment_are_present():
    root = Path(__file__).parents[1]
    schema = (root / "app" / "database" / "schema.sql").read_text(encoding="utf-8")
    db_source = (root / "app" / "database" / "db.py").read_text(encoding="utf-8")
    media_source = (root / "app" / "services" / "media_library_service.py").read_text(encoding="utf-8")
    ingestion_source = (root / "app" / "services" / "ingestion_intelligence.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS training_reference_jobs" in schema
    assert "CREATE TABLE IF NOT EXISTS training_reference_items" in schema
    assert "SCHEMA_VERSION = 12" in db_source
    assert "inspect_video" in media_source and "media_metadata" in ingestion_source and "visual_condition" in ingestion_source
