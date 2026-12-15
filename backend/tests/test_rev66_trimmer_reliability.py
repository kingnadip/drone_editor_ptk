from __future__ import annotations

import inspect
import os
import sys
import types
from pathlib import Path


def test_video_probe_falls_back_to_opencv_when_ffprobe_is_missing(monkeypatch, tmp_path):
    from app.services import video_service

    source = tmp_path / "sample.mp4"
    source.write_bytes(b"fake container for resolver test")
    monkeypatch.setattr(video_service, "find_ffprobe", lambda: None)
    monkeypatch.setattr(video_service, "_probe_opencv", lambda _path: {
        "duration": 12.5, "width": 1920, "height": 1080, "fps": 30.0,
        "codec": "avc1", "audio_codec": None, "creation_time": None,
        "metadata_probe": "opencv_fallback",
    })

    meta = video_service.probe(source)

    assert meta["duration"] == 12.5
    assert meta["metadata_probe"] == "opencv_fallback"
    assert "opencv" in meta["metadata_warning"].lower()
    assert meta["ffprobe_fallback_reason"] == "Executable FFprobe tidak tersedia"


def test_ffmpeg_resolver_uses_imageio_bundle_when_path_is_empty(monkeypatch, tmp_path):
    from app.services import video_service

    bundled = tmp_path / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    bundled.write_bytes(b"fake executable")
    fake = types.SimpleNamespace(get_ffmpeg_exe=lambda: str(bundled))
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", fake)
    monkeypatch.setattr(video_service.shutil, "which", lambda _name: None)
    for key in ("DVP_FFMPEG_BINARY", "FFMPEG_BINARY", "IMAGEIO_FFMPEG_EXE", "FFMPEG_LOCATION"):
        monkeypatch.delenv(key, raising=False)

    assert video_service.find_ffmpeg() == str(bundled.resolve())


def test_ffprobe_resolver_finds_sibling_of_explicit_ffmpeg(monkeypatch, tmp_path):
    from app.services import video_service

    ffmpeg = tmp_path / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    ffprobe = tmp_path / ("ffprobe.exe" if os.name == "nt" else "ffprobe")
    ffmpeg.write_bytes(b"ffmpeg")
    ffprobe.write_bytes(b"ffprobe")
    monkeypatch.setenv("DVP_FFMPEG_BINARY", str(ffmpeg))
    monkeypatch.delenv("DVP_FFPROBE_BINARY", raising=False)
    monkeypatch.delenv("FFPROBE_BINARY", raising=False)
    monkeypatch.setattr(video_service.shutil, "which", lambda _name: None)

    assert video_service.find_ffprobe() == str(ffprobe.resolve())


def test_analysis_error_classification_separates_permanent_and_transient_failures():
    from app.workers.batch_worker import _classify_analysis_error

    missing = _classify_analysis_error(FileNotFoundError("source gone"), "Membaca metadata")
    transient = _classify_analysis_error(TimeoutError("read timed out"), "Scan video")
    missing_reference = _classify_analysis_error(LookupError("batch reference missing"), "Load queue")

    assert missing["code"] == "SOURCE_FILE_NOT_FOUND"
    assert missing["retryable"] is False
    assert transient["code"] == "TEMPORARY_IO_FAILURE"
    assert transient["retryable"] is True
    assert missing_reference["code"] == "QUEUE_REFERENCE_MISSING"
    assert missing_reference["retryable"] is False
    assert missing_reference["recommendation"]


def test_worker_records_missing_queue_reference_without_leaving_active_item(monkeypatch):
    from app.workers import batch_worker

    updates = []
    closed = []
    monkeypatch.setattr(batch_worker.db, "get", lambda *_args: None)
    monkeypatch.setattr(batch_worker.db, "get_settings", lambda: {"analysis_retry_attempts": 2})
    monkeypatch.setattr(batch_worker.db, "update", lambda table, row_id, values: updates.append((table, row_id, values)))
    monkeypatch.setattr(batch_worker.db, "close_thread_conn", lambda: closed.append(True))

    batch_worker.process_item(987654321)

    item_updates = [entry[2] for entry in updates if entry[0] == "batch_items"]
    assert item_updates
    assert item_updates[-1]["status"] == "failed"
    assert item_updates[-1]["error_code"] == "QUEUE_REFERENCE_MISSING"
    assert item_updates[-1]["error_recommendation"]
    assert 987654321 not in batch_worker.active_items()
    assert closed


def test_retry_dispatcher_honours_backoff_and_manual_retry_clears_old_error():
    from app.workers import batch_worker

    dispatcher = inspect.getsource(batch_worker._dispatch_once)
    manual_retry = inspect.getsource(batch_worker.analyze_now)
    assert "i.retry_after IS NULL OR i.retry_after<=?" in dispatcher
    assert "i.retry_after IS NULL OR i.retry_after<=?" in dispatcher
    assert "error_code=NULL" in manual_retry
    assert "error_recommendation=NULL" in manual_retry
    assert "retry_after=NULL" in manual_retry


def test_batch_item_schema_and_migration_include_structured_failure_diagnostics():
    root = Path(__file__).resolve().parents[1]
    schema = (root / "app" / "database" / "schema.sql").read_text(encoding="utf-8")
    db_source = (root / "app" / "database" / "db.py").read_text(encoding="utf-8")
    assert "retry_after REAL" in schema
    assert "error_code TEXT" in schema
    assert "error_stage TEXT" in schema
    assert "error_recommendation TEXT" in schema
    assert "SCHEMA_VERSION = 17" in db_source
    assert '("error_recommendation", "TEXT")' in db_source


def test_trimmer_ui_exposes_actionable_error_detail_and_manual_retry():
    root = Path(__file__).resolve().parents[2]
    source = (root / "frontend" / "src" / "trimmer" / "pages" / "BatchDetail.jsx").read_text(encoding="utf-8")
    assert "x.error_code" in source
    assert "x.error_stage" in source
    assert "x.error_recommendation" in source
    assert "Coba lagi" in source
    assert "api.analyze(x.video_id)" in source


def test_zone_issue_mask_uses_zone_local_relevance_without_double_slicing():
    import numpy as np
    from app.services.ai_service import _build_zone_issue_mask

    global_bad = np.array([False, False, True, False, True, False], dtype=bool)
    local_relevance = np.array([0.10, 0.80, 0.05, 0.90], dtype=float)
    mask = _build_zone_issue_mask(global_bad[2:6], local_relevance)

    assert mask.tolist() == [True, False, True, False]


def test_supplemental_candidate_scene_evidence_is_initialized_and_scored_before_mismatch_gate():
    from app.services import ai_service

    source = inspect.getsource(ai_service.analyze_video)
    init = source.index("detector_scene_evidence = None")
    picked_loop = source.index("for a, b in picked:")
    fresh_evidence = source.index("detector_scene_evidence = score_detector_evidence(", picked_loop)
    mismatch_gate = source.index("detector_profile_mismatch = bool(", picked_loop)
    assert init < picked_loop < fresh_evidence < mismatch_gate


def test_manual_batch_retry_resets_all_rev66_failure_fields():
    from app.services import batch_service

    start_source = inspect.getsource(batch_service.start_batch)
    retry_source = inspect.getsource(batch_service.retry_failed_items)
    for field in ("retry_after=NULL", "error_code=NULL", "error_stage=NULL", "error_recommendation=NULL"):
        assert field in start_source
    for field in ('"retry_after": None', '"error_code": None', '"error_stage": None', '"error_recommendation": None'):
        assert field in retry_source


def test_short_synthetic_mp4_completes_real_trimmer_worker_without_ffprobe(monkeypatch, tmp_path):
    import cv2
    import numpy as np
    import pytest

    from app.core.templates_config import all_templates
    from app.database import db
    from app.services import (batch_service, editorial_pipeline, pretrained_visual_suite,
                              video_service, video_temporal_suite, ai_service)
    from app.workers import batch_worker

    db.close_thread_conn()
    data_root = tmp_path / "dvp-data"
    for attr, value in {
        "data": data_root, "projects": data_root / "projects", "uploads": data_root / "uploads",
        "temporary": data_root / "temporary", "exports": data_root / "exports",
        "models": data_root / "models", "dataset": data_root / "models" / "dataset",
        "database_dir": data_root / "database", "database": data_root / "database" / "smoke.db",
        "logs": data_root / "logs",
    }.items():
        monkeypatch.setattr(db.paths, attr, value)

    media = tmp_path / "smoke-drone.mp4"
    writer = cv2.VideoWriter(str(media), cv2.VideoWriter_fourcc(*"mp4v"), 24.0, (640, 360))
    if not writer.isOpened():
        writer.release()
        pytest.skip("OpenCV VideoWriter MP4 codec tidak tersedia pada lingkungan tes ini")
    for i in range(24 * 8):
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        cv2.rectangle(frame, (30 + (i % 180), 180), (600, 340), (80, 110, 130), -1)
        cv2.line(frame, (320, 0), (320 + (i % 30), 359), (220, 220, 220), 3)
        cv2.circle(frame, (int(320 + 80 * np.sin(i / 12)), 100), 18, (0, 180, 255), -1)
        writer.write(frame)
    writer.release()

    monkeypatch.setattr(video_service, "find_ffprobe", lambda: None)
    monkeypatch.setattr(batch_worker, "_get_detector", lambda *_a, **_kw: ai_service.Detector())
    monkeypatch.setattr(ai_service, "validate_detector_on_video",
                        lambda *_a, **_kw: {"ok": True, "skipped": True, "reason": "test heuristic"})
    monkeypatch.setattr(pretrained_visual_suite, "analyze_candidates",
                        lambda *_a, **_kw: {"available": False, "status": "test_fallback", "frames_scored": 0})
    monkeypatch.setattr(video_temporal_suite, "analyze_candidates",
                        lambda *_a, **_kw: {"available": False, "status": "test_fallback", "scored": 0})
    monkeypatch.setattr(editorial_pipeline, "create_auto_plan", lambda _video_id: None)

    try:
        db.init_db()
        template_code = all_templates()[0]["code"]
        project = batch_service.create_project("Rev66 smoke", template_code, location_name="Lokasi Smoke")
        batch = batch_service.create_batch(project["id"], "Analisis smoke", 10, "outbound", 1, "shared")
        registered = batch_service.add_local_paths(batch["id"], [str(media)])[0]
        item_id = registered["item"]["id"]

        source = db.get("source_videos", registered["id"])
        assert source["metadata"]["metadata_probe"] == "opencv_fallback"

        batch_worker.process_item(item_id)
        item = db.get("batch_items", item_id)
        assert item["status"] == "review", (item["status"], item.get("error"), item.get("stage"))
        assert item["error"] is None
        assert item["candidate_count"] >= 0
        assert db.scalar("SELECT COUNT(*) FROM analysis_jobs WHERE batch_item_id=? AND status='done'", (item_id,)) == 1
    finally:
        db.close_thread_conn()
