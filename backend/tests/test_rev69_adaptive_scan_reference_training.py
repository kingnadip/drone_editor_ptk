from __future__ import annotations

from pathlib import Path
import json

import pytest
from fastapi import HTTPException


def _make_test_video(path: Path, *, frames: int = 36, fps: int = 12) -> Path:
    import cv2
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), fps, (160, 90))
    if not writer.isOpened():
        pytest.skip("OpenCV VideoWriter MJPG tidak tersedia pada lingkungan tes ini")
    for index in range(frames):
        frame = np.zeros((90, 160, 3), dtype=np.uint8)
        frame[:, :, 0] = (index * 7) % 255
        frame[15:70, (index * 3) % 130:(index * 3) % 130 + 25, 1] = 180
        writer.write(frame)
    writer.release()
    return path


def test_local_vision_identity_is_not_mislabeled_as_repeated_vehicle_detection(monkeypatch, tmp_path):
    from app.downloader.ytdlp import YtDlpDownloader
    from app.core.config import paths
    from app.services import ai_connectors, source_identification_vision, video_relevance
    from app.api import routes_sources

    monkeypatch.setattr(paths, "data", tmp_path / "data")

    def fake_preview(_self, _url, out_dir, duration_seconds=20, max_height=480):
        out_dir.mkdir(parents=True, exist_ok=True)
        preview = out_dir / "preview.mp4"
        preview.write_bytes(b"preview stub for isolated unit test")
        return preview

    monkeypatch.setattr(YtDlpDownloader, "download_preview", fake_preview)
    monkeypatch.setattr(video_relevance, "check_video_content", lambda *_a, **_k: {
        "status": "pending", "sampled_frames": 3, "detector_ready": False,
        "visual_metrics": [{"sharpness_laplacian": 80.0}],
        "reason": "No object detector loaded",
    })
    monkeypatch.setattr(ai_connectors, "classify_aerial_transport_monitoring", lambda *_a, **_k: {
        "available": True, "relevant": True, "confidence": 0.91,
        "reason": "Aerial drone view and road/vehicle monitoring scene verified",
    })

    result = source_identification_vision.scan_source_identification_preview(
        {"watch_url": "https://www.youtube.com/watch?v=abcdefghijk"}, duration_seconds=8, samples=3,
    )
    assert result["status"] == "relevant"
    assert result["aerial_transport_identity_evidence"] is True
    assert result.get("repeated_vehicle_evidence") is None
    assert result["aerial_vehicle_evidence"] is False
    assert result["sampled_frames"] == 3

    screening = {
        "title_gate": {"valid": False, "node_match_score": 0.0, "separator_count": 0},
        "metadata_match": False,
        "name_match": {},
    }
    item = {"title": "Live camera", "metadata_screening": screening,
            "identification_visual_screening": result}
    monkeypatch.setattr(routes_sources, "_youtube_event_fields", lambda *_a, **_k: {
        "date": None, "time": None, "location": None, "canonical_title": None,
        "canonical_title_complete": False,
    })
    eligible, detail = routes_sources._youtube_pipeline_eligibility(item, {})
    assert eligible is True
    assert detail["accepted_by_visual"] is True
    assert detail["basis"] == "visual_transport_evidence"


def test_pass2_skips_duplicate_opencv_review_when_detector_is_offline():
    from types import SimpleNamespace
    from app.services.ai_service import _focused_detection_pass

    result = _focused_detection_pass("unused.mp4", [{"start": 0.0, "end": 2.8}],
                                     SimpleNamespace(available=False), None)
    assert result["status"] == "skipped_no_detector"
    assert result["frames_reviewed"] == 0
    assert result["snapshots"] == []


def test_reference_url_import_queue_persists_job_and_requires_rights(monkeypatch, tmp_path):
    from app.api import routes_training
    from app.services import youtube_source_service
    from app.database import db
    import uuid
    db.init_db()
    playlist_id = "PLTRAINING" + uuid.uuid4().hex[:12]

    root = tmp_path / "reference_bank"
    root.mkdir()
    monkeypatch.setattr(routes_training, "_root", lambda: root)
    monkeypatch.setattr(youtube_source_service, "normalize_youtube_url", lambda _url: f"https://www.youtube.com/playlist?list={playlist_id}")
    monkeypatch.setattr(youtube_source_service, "classify_source", lambda _url, _scope: ("playlist", playlist_id, "playlist"))

    submitted = []
    monkeypatch.setattr(routes_training._REFERENCE_IMPORT_EXECUTOR, "submit",
                        lambda fn, job_id: submitted.append((fn.__name__, job_id)))

    with pytest.raises(HTTPException) as error:
        routes_training.create_reference_import(routes_training.ReferenceUrlImportBody(
            source_url=f"https://www.youtube.com/playlist?list={playlist_id}",
            location="Pelabuhan Merak", rights_confirmed=False,
        ))
    assert error.value.status_code == 400

    response = routes_training.create_reference_import(routes_training.ReferenceUrlImportBody(
        source_url=f"https://www.youtube.com/playlist?list={playlist_id}",
        location="Pelabuhan Merak", area="Gerbang masuk", max_videos=5,
        rights_confirmed=True,
    ))
    assert response["job"]["status"] == "queued"
    assert response["job"]["source_scope"] == "playlist"
    assert submitted and submitted[0][0] == "_reference_import_worker"
    from app.database import db
    saved = db.query_one("SELECT job_id,status,payload_json AS payload_text FROM training_reference_jobs WHERE job_id=?",
                         (response["job"]["job_id"],))
    assert saved["job_id"] == response["job"]["job_id"]
    assert saved["status"] == "queued"
    assert '"max_videos": 5' in saved["payload_text"]
    assert '"source_purpose": "training_reference_only"' in saved["payload_text"]
    duplicate = routes_training.create_reference_import(routes_training.ReferenceUrlImportBody(
        source_url=f"https://www.youtube.com/playlist?list={playlist_id}",
        location="Pelabuhan Merak", area="Gerbang masuk", max_videos=5,
        rights_confirmed=True,
    ))
    assert duplicate["duplicate"] is True
    assert len(submitted) == 1


def test_reference_url_import_extracts_multiple_frames_for_operator_review(tmp_path):
    from app.api import routes_training

    video = _make_test_video(tmp_path / "reference.avi", frames=48, fps=12)
    rows = routes_training._extract_reference_frames(video, tmp_path / "frames")
    assert len(rows) >= 3
    assert len(rows) <= 60
    assert all((tmp_path / "frames" / row["filename"]).is_file() for row in rows)
    assert all(row["timestamp_seconds"] >= 0 for row in rows)


def test_pass5_uses_bounded_adaptive_candidate_audit_and_preserves_clip_limits():
    import inspect
    from app.services import ai_service

    source = inspect.getsource(ai_service.analyze_video)
    assert "_build_bounded_quality_audit_plan(" in source
    assert '"frame_quality_audit_mode": "adaptive_candidate_sampling"' in source
    assert '"candidate_rescan_limit": 40' in source
    assert "_summarize_frame_quality_audit" in source
    assert "FRAME_QUALITY_AUDIT_NOT_RUN" in source
    assert "min_segment_seconds_fixed" in source
    assert "max_segment_seconds_fixed" in source
    planned, unique = ai_service._build_bounded_quality_audit_plan(
        [(0, 250, {"quality_score": 0.9})], 25.0, sample_fps=2.0)
    assert planned and len(planned[0][3]) >= 20
    assert unique[0] == 0 and unique[-1] == 249


def test_trimmer_output_and_custom_filename_use_requested_standard():
    from datetime import datetime
    from app.services import naming_service

    filename = naming_service.build_filename(
        datetime(2026, 3, 18, 17, 30), "Pelabuhan Penyeberangan Merak", "Menunggu Analisis AI"
    )
    assert filename == "Clipped_18.03_17.30_Pelabuhan Penyeberangan Merak_Menunggu Analisis AI.mp4"
    assert naming_service.is_valid_standard(filename) is True
    assert naming_service.sanitize_custom(filename) == filename
    assert naming_service.is_valid_standard("Clipped_PelabuhanMerak_2026-03-18_17.30_Padat.mp4") is False
    with pytest.raises(ValueError):
        naming_service.sanitize_custom("Clipped_18.03_25.80_Pelabuhan Merak_Padat.mp4")


def test_short_and_long_node_labels_resolve_to_same_source_master_node():
    from app.api import routes_sources

    source = {"node_keywords": ["MERAK"], "location_label": "Pelabuhan Penyeberangan Merak"}
    short = routes_sources._youtube_event_fields({
        "title": "LIVE MERAK | Rabu, 18 Maret 2026 | JAM 17.30 WIB"
    }, source)
    long = routes_sources._youtube_event_fields({
        "title": "LIVE PELABUHAN PENYEBERANGAN MERAK | Rabu, 18 Maret 2026 | JAM 17.30 WIB"
    }, source)
    assert short["location"] == long["location"] == "Pelabuhan Penyeberangan Merak"
    assert short["canonical_title"] == long["canonical_title"]


def test_failed_frame_read_is_not_reported_as_a_completed_visual_scan(monkeypatch, tmp_path):
    from app.downloader.ytdlp import YtDlpDownloader
    from app.core.config import paths
    from app.services import ai_connectors, source_identification_vision, video_relevance

    monkeypatch.setattr(paths, "data", tmp_path / "data")

    def fake_preview(_self, _url, out_dir, duration_seconds=20, max_height=480):
        out_dir.mkdir(parents=True, exist_ok=True)
        preview = out_dir / "unreadable.mp4"
        preview.write_bytes(b"unreadable test input")
        return preview

    monkeypatch.setattr(YtDlpDownloader, "download_preview", fake_preview)
    monkeypatch.setattr(video_relevance, "check_video_content", lambda *_a, **_k: {
        "status": "pending", "reason": "Tidak ada frame yang dapat dibaca", "sampled_frames": 0,
    })
    monkeypatch.setattr(ai_connectors, "classify_aerial_transport_monitoring", lambda *_a, **_k: {
        "available": False, "relevant": None, "confidence": 0.0, "frames_reviewed": 0,
    })

    result = source_identification_vision.scan_source_identification_preview(
        {"watch_url": "https://www.youtube.com/watch?v=abcdefghijk"}, duration_seconds=8, samples=3,
    )
    assert result["sampled_frames"] == 0
    assert result["visual_scan_performed"] is False
    assert result["status"] == "pending"
