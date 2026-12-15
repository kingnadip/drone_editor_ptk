from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException


def test_reference_video_requires_approval_before_cnn_gru_label(monkeypatch, tmp_path):
    from app.api import routes_training

    monkeypatch.setattr(routes_training, "_read_reference_job", lambda _job: {
        "job_id": "job-1", "rights_confirmed": True, "location": "Pelabuhan Uji"})
    monkeypatch.setattr(routes_training, "_read_reference_item", lambda *_args: {
        "status": "needs_operator_review", "download_path": str(tmp_path / "source.mp4")})
    with pytest.raises(HTTPException) as exc:
        routes_training.label_reference_for_shot_quality(
            "job-1", "video-1", routes_training.ReferenceShotQualityLabelBody(label="good"))
    assert exc.value.status_code == 409


def test_approved_reference_can_be_explicitly_labelled_for_cnn_gru(monkeypatch, tmp_path):
    from app.api import routes_training

    import_root = tmp_path / "reference" / "url_imports" / "job-1"
    videos = import_root / "videos"
    videos.mkdir(parents=True)
    source = videos / "drone.mp4"
    source.write_bytes(b"mock-video-bytes")
    monkeypatch.setattr(routes_training, "_root", lambda: tmp_path / "reference")
    monkeypatch.setattr(routes_training, "_read_reference_job", lambda _job: {
        "job_id": "job-1", "rights_confirmed": True, "location": "Pelabuhan Uji"})
    monkeypatch.setattr(routes_training, "_read_reference_item", lambda *_args: {
        "status": "approved_reference", "download_path": str(source)})

    class FakeCapture:
        def isOpened(self): return True
        def get(self, _prop): return 10
        def release(self): pass

    monkeypatch.setattr(routes_training.cv2, "VideoCapture", lambda _path: FakeCapture())
    dataset_root = tmp_path / "shot-quality-dataset"
    monkeypatch.setattr(routes_training, "_shot_quality_root", lambda: dataset_root)
    rows = []
    monkeypatch.setattr(routes_training, "_shot_quality_rows", lambda: rows)
    monkeypatch.setattr(routes_training, "_write_shot_quality_rows", lambda value: rows.__setitem__(slice(None), value))
    monkeypatch.setattr(routes_training, "_shot_quality_video_counts", lambda: {"good": 1, "bad": 0})
    updated = {}
    monkeypatch.setattr(routes_training, "_set_reference_import_item", lambda _j, _v, payload: updated.update(payload))

    result = routes_training.label_reference_for_shot_quality(
        "job-1", "video-1", routes_training.ReferenceShotQualityLabelBody(label="bad", reason="blurry"))

    assert result["accepted"] is True
    assert result["label"] == "bad"
    assert len(rows) == 1
    assert rows[0]["label"] == "bad"
    assert rows[0]["source_reference_job_id"] == "job-1"
    assert Path(rows[0]["path"]).is_file()
    assert updated["shot_quality_label"] == "bad"
    assert result["auto_training_scheduled"] is False


def test_training_pipeline_status_discloses_explicit_training_handoff():
    from app.api.routes_training import training_pipeline_status

    result = training_pipeline_status()
    assert result["training_reference"]["approved_reference_requires_explicit_quality_label_for_cnn_gru"] is True
    assert result["training_data_routes"]["unlabelled_reference_trains_weights"] is False
    assert result["training_data_routes"]["reference_to_cnn_gru"]["auto_training_threshold_per_class"] == 25
