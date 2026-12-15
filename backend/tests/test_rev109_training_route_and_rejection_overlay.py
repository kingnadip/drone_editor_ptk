from pathlib import Path


def test_training_reference_is_excluded_from_trimmer_but_kept_for_shared_analysis():
    root = Path(__file__).resolve().parents[2]
    media = (root / "backend/app/services/media_library_service.py").read_text(encoding="utf-8")
    training = (root / "backend/app/api/routes_training.py").read_text(encoding="utf-8")
    queue = (root / "backend/app/services/ai_analysis_queue.py").read_text(encoding="utf-8")
    intelligence = (root / "backend/app/api/routes_intelligence.py").read_text(encoding="utf-8")
    assert 'info.get("trimmer_excluded") is True' in media
    assert 'info.get("source_purpose") == "training_reference_only"' in media
    assert '"trimmer_excluded": True' in training
    assert '"ai_analysis": True' in training and '"transport_intelligence": True' in training
    assert 'ai_analysis_queue.discover_library(limit=1000)' in training
    assert "FROM media_library AS m WHERE m.status='available'" in intelligence
    assert 'source_manager_type' in queue
    from app.services.ai_analysis_queue import _is_eligible_transport_drone
    eligible, _reason = _is_eligible_transport_drone({
        "metadata": {"source": "training_reference_bank", "source_manager_type": "source_manager",
                     "source_video_id": "abcdefghijk", "trimmer_excluded": True,
                     "analysis_eligibility": {"eligible": True, "basis": "reference_bank_intake"}}
    })
    assert eligible is True


def test_trimmer_rejected_segment_overlay_builds_human_reasons_from_audit_and_flags():
    root = Path(__file__).resolve().parents[2]
    review = (root / "frontend/src/trimmer/pages/Review.jsx").read_text(encoding="utf-8")
    player = (root / "frontend/src/trimmer/components/VideoPlayer.jsx").read_text(encoding="utf-8")
    assert "function candidateRejectionReasons(candidate)" in review
    assert "blurred_frame_count" in review and "glitch_frame_count" in review
    assert "freeze_detected" in review and "timestamp_gap_count" in review
    assert "activeWarningText" in player and "rincian penyebab tidak tersedia" in player
    assert "SEGMEN DITOLAK AI" in player


def test_training_register_download_skips_trimmer_mirroring(tmp_path, monkeypatch):
    from app.services import media_library_service

    source = tmp_path / "training.mp4"
    source.write_bytes(b"training-video-placeholder")
    rows = [None, {"id": 77, "path": str(source), "filename": "training.mp4",
                   "metadata": {"source_purpose": "training_reference_only", "trimmer_excluded": True}}]
    monkeypatch.setattr(media_library_service, "_standard_display_filename", lambda *_a, **_k: "TRAIN_TEST.mp4")
    monkeypatch.setattr(media_library_service.db, "query_one", lambda *_a, **_k: rows.pop(0))
    monkeypatch.setattr(media_library_service.db, "execute", lambda *_a, **_k: None)
    monkeypatch.setattr(media_library_service.db, "now_iso", lambda: "2026-11-27T00:00:00+00:00")
    monkeypatch.setattr("app.services.ingestion_intelligence.inspect_video", lambda *_a, **_k: {})
    monkeypatch.setattr(media_library_service, "mirror_to_trimmer_library",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Trimmer mirror must not run")))
    result = media_library_service.register_download(str(source), {
        "source_purpose": "training_reference_only", "trimmer_excluded": True,
        "source_manager_type": "source_manager", "source_video_id": "abcdefghijk",
    })
    assert result["id"] == 77


def test_trimmer_media_library_hides_training_only_rows(tmp_path, monkeypatch):
    from app.services import media_library_service

    normal = tmp_path / "normal.mp4"
    training = tmp_path / "training.mp4"
    normal.write_bytes(b"normal")
    training.write_bytes(b"training")
    rows = [
        {"id": 1, "path": str(normal), "filename": "normal.mp4", "metadata": {}},
        {"id": 2, "path": str(training), "filename": "training.mp4",
         "metadata": {"source_purpose": "training_reference_only", "trimmer_excluded": True}},
    ]
    monkeypatch.setattr(media_library_service.db, "query", lambda *_a, **_k: rows)
    visible = media_library_service.list_media()
    assert [row["id"] for row in visible] == [1]
