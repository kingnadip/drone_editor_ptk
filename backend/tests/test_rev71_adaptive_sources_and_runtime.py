from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import inspect


def test_youtube_report_intake_limits_are_per_request_and_flexible():
    from app.api.routes_sources import YouTubeReportIntakeBody, YouTubeSourceBody
    report_fields = YouTubeReportIntakeBody.model_fields
    assert report_fields["entries"].metadata[0].max_length == 5000
    assert report_fields["max_channel_playlists"].default == 1000
    source_fields = YouTubeSourceBody.model_fields
    assert source_fields["max_channel_playlists"].default == 1000
    assert any(getattr(rule, "le", None) == 5000 for rule in source_fields["max_channel_playlists"].metadata)


def test_institution_api_batch_limit_is_configurable_to_ten_thousand():
    from app.api.routes_sources import InstitutionBody
    field = InstitutionBody.model_fields["max_items_per_poll"]
    assert field.default == 5000
    assert any(getattr(rule, "le", None) == 10000 for rule in field.metadata)


def test_source_download_queue_can_drain_without_waiting_for_discovery_poll(monkeypatch):
    from app.api import routes_sources
    now = datetime.now(timezone.utc)
    queue = [{"source_id": "s1", "video_id": "abcdefghijk", "queue_status": "queued",
              "next_attempt_at": (now - timedelta(seconds=1)).isoformat()}]
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default=None: queue if name == "youtube_download_queue.json" else default)
    assert routes_sources._source_has_due_download_queue("s1", now) is True
    assert routes_sources._source_has_due_download_queue("s2", now) is False
    source = inspect.getsource(routes_sources._run_youtube_source)
    assert "persistent_source_download_queue" in source
    assert "queue_drain_only" in source


def test_playlist_discovery_uses_default_one_thousand_and_hard_cap_five_thousand():
    from app.services import youtube_source_service
    source = inspect.getsource(youtube_source_service.discover_channel_playlists)
    assert "max_scan: int = 1000" in source
    assert "min(int(max_scan or 1000), 5000)" in source


def test_playlist_expansion_refills_metadata_jobs_in_batches():
    from app.api import routes_sources
    source = inspect.getsource(routes_sources.run_due_youtube_sources)
    assert "queued_rows[:10]" in source
    assert "metadata_refill_scheduled" in source


def test_windows_backend_runtime_uses_short_path_and_persistent_pip_cache():
    root = Path(__file__).resolve().parents[2]
    startup = (root / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    assert "DVP-Runtime" in startup
    assert 'layout.runtime / "pip-cache"' in startup
    assert '"--prefer-binary"' in startup
    assert "runtime path pendek" in startup
    assert "runtime-repair-backoff.json" in startup


def test_automation_worker_uses_short_runtime_path_before_legacy_venv():
    root = Path(__file__).resolve().parents[2]
    worker = (root / "automation" / "auto_pipeline.py").read_text(encoding="utf-8")
    assert "DVP-Runtime" in worker
    assert "legacy_python" in worker


def test_annotation_workspace_dataset_snapshot_and_yolo_export(monkeypatch, tmp_path):
    import zipfile
    import cv2
    import numpy as np
    from app.api import routes_training

    job_id = "jobid12345678"
    video_id = "abcdefghijk"
    filename = "frame_000.jpg"
    frame_path = tmp_path / "url_imports" / job_id / "frames" / video_id / filename
    frame_path.parent.mkdir(parents=True)
    assert cv2.imwrite(str(frame_path), np.zeros((360, 640, 3), dtype=np.uint8))
    job = {"job_id": job_id, "location": "Pelabuhan Merak", "area": "Dermaga 1",
           "items": [{"video_id": video_id, "title": "Video Merak", "frames": [
               {"filename": filename, "timestamp_seconds": 12.5}
           ]}]}
    monkeypatch.setattr(routes_training, "_root", lambda: tmp_path)
    monkeypatch.setattr(routes_training, "_read", lambda: {"reference_import_jobs": [job]})

    body = routes_training.SaveAnnotationBody(
        job_id=job_id, video_id=video_id, frame_filename=filename,
        timestamp_seconds=12.5, location="Pelabuhan Merak", area="Dermaga 1",
        boxes=[routes_training.AnnotationBoxBody(class_name="car", x=0.1, y=0.2, width=0.3, height=0.25)],
        status="approved",
    )
    saved = routes_training.save_annotation(body)
    assert saved["annotation"]["status"] == "approved"
    assert len(saved["annotation"]["boxes"]) == 1

    version = routes_training.create_dataset_version(
        routes_training.DatasetVersionBody(name="Dataset Merak v1", notes="test")
    )
    assert version["annotation_count"] == 1
    activated = routes_training.activate_dataset_version(version["version_id"])
    assert activated["activated"] is True

    response = routes_training.export_dataset_version(version["version_id"])
    export_path = Path(response.path)
    assert export_path.is_file()
    with zipfile.ZipFile(export_path) as archive:
        names = archive.namelist()
        assert "data.yaml" in names
        assert any(name.startswith("labels/train/") for name in names)
        assert any(name.startswith("images/train/") for name in names)


def test_annotation_approval_requires_bounding_box(monkeypatch, tmp_path):
    from app.api import routes_training
    from fastapi import HTTPException

    job_id = "jobid12345678"
    video_id = "abcdefghijk"
    filename = "frame_000.jpg"
    frame_path = tmp_path / "url_imports" / job_id / "frames" / video_id / filename
    frame_path.parent.mkdir(parents=True)
    frame_path.write_bytes(b"frame")
    job = {"job_id": job_id, "location": "Test", "items": [{"video_id": video_id,
           "frames": [{"filename": filename, "timestamp_seconds": 1}]}]}
    monkeypatch.setattr(routes_training, "_root", lambda: tmp_path)
    monkeypatch.setattr(routes_training, "_read", lambda: {"reference_import_jobs": [job]})
    body = routes_training.SaveAnnotationBody(job_id=job_id, video_id=video_id,
        frame_filename=filename, status="approved", boxes=[])
    try:
        routes_training.save_annotation(body)
    except HTTPException as exc:
        assert exc.status_code == 400
    else:
        raise AssertionError("approved annotation without boxes should be rejected")


def test_whatsapp_frontend_uses_the_registered_report_intake_endpoint():
    root = Path(__file__).resolve().parents[2]
    client = (root / "frontend" / "src" / "downloader" / "services" / "api.ts").read_text(encoding="utf-8")
    assert '"/api/sources/youtube/report-intake"' in client
    assert '"/api/sources/youtube/sources/from-report"' not in client


def test_source_manager_and_whatsapp_share_the_authorized_per_video_downloader():
    from app.api import routes_sources
    source_worker = inspect.getsource(routes_sources._run_youtube_source)
    report_worker = inspect.getsource(routes_sources._run_report_video_job)
    assert "_download_youtube_authorized(row, source, _on_download_progress)" in source_worker
    assert "_download_youtube_authorized(item, source)" in report_worker


def test_clip_quality_score_has_explainable_components_and_coverage():
    from app.services import ai_service
    source = inspect.getsource(ai_service)
    assert "comprehensive_quality_v1" in source
    assert "quality_score_breakdown" in source
    for component in ("sharpness", "camera_stability", "motion_smoothness", "temporal_continuity",
                      "monitoring_relevance", "area_match", "target_coverage", "target_visibility", "composition"):
        assert f'"{component}"' in source
    assert "evidence_coverage" in source


def test_source_manager_and_whatsapp_download_queues_share_retry_and_archive_contract():
    from app.api import routes_sources
    source = inspect.getsource(routes_sources._run_youtube_source)
    downloader = inspect.getsource(routes_sources._download_youtube_authorized)
    assert "queue_drain_only" in source
    assert "retry_wait" in source and "next_attempt_at" in source
    assert "postflight" in downloader or "postflight" in source
    assert "_download_youtube_authorized" in source
