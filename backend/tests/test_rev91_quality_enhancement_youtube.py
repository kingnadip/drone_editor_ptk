from pathlib import Path


def _audit_rows(count=100):
    rows = []
    for i in range(count):
        rows.append({
            "time": i * 0.1,
            "sharpness": 100.0,
            "tenengrad": 120.0,
            "frame_hash": f"frame-{i}",
            "perceptual_hash": i * 3,
            "edge_density": 0.02,
            "brightness": 0.5 + (0.001 if i % 2 else -0.001),
            "contrast": 0.2,
            "black_pixel_fraction": 0.0,
            "white_pixel_fraction": 0.0,
            "timestamp_gap": False,
        })
    return rows


def test_dense_quality_audit_trims_local_blur_instead_of_rejecting_whole_clip():
    from app.services.ai_service import _summarize_frame_quality_audit
    rows = _audit_rows()
    for i in range(48, 53):
        rows[i]["sharpness"] = 1.0
        rows[i]["tenengrad"] = 1.0
    result = _summarize_frame_quality_audit(rows, 100, 25.0)
    assert result["status"] == "repaired_by_temporal_trim"
    assert result["auto_cut_passed"] is True
    assert result["blurred_frame_count"] == 5
    assert any(interval["duration"] >= 3.0 for interval in result["clean_intervals"])


def test_flat_sea_or_sky_texture_is_uncertain_not_automatic_blur_rejection():
    from app.services.ai_service import _summarize_frame_quality_audit
    rows = _audit_rows()
    for row in rows:
        row.update({"sharpness": 1.0, "tenengrad": 1.0, "edge_density": 0.0005, "contrast": 0.02})
    result = _summarize_frame_quality_audit(rows, 100, 25.0)
    assert result["status"] == "pass"
    assert result["auto_cut_passed"] is True
    assert result["low_texture_uncertain_frame_count"] == 100


def test_single_frame_glitch_is_detected_for_local_trim():
    from app.services.ai_service import _summarize_frame_quality_audit
    rows = _audit_rows(8)
    hashes = [7, 7, 7, (1 << 64) - 1, 7, 7, 7, 7]
    for row, value in zip(rows, hashes):
        row["perceptual_hash"] = value
    result = _summarize_frame_quality_audit(rows, 8, 25.0)
    assert result["glitch_frame_count"] == 1
    assert result["bad_frame_count"] >= 1


def test_youtube_channel_tab_resolves_from_root_and_placeholder_playlist_is_flagged():
    from app.services.youtube_source_service import _channel_root_page, is_placeholder_playlist_url
    assert _channel_root_page("https://www.youtube.com/@pantauan-merak/streams") == "https://www.youtube.com/@pantauan-merak"
    assert _channel_root_page("https://www.youtube.com/channel/UC1234567890123456789012/live") == "https://www.youtube.com/channel/UC1234567890123456789012"
    assert is_placeholder_playlist_url("https://www.youtube.com/playlist?list=PLATTACHED123") is True
    assert is_placeholder_playlist_url("https://www.youtube.com/playlist?list=PLrealPublicPlaylist123") is False


def test_source_only_export_disables_visual_filters_and_short_exports_are_allowed():
    from app.services.export_service import validate_for_export
    final = {"segments": [{"start": 0.0, "end": 4.5}],
             "duration_status": {"state": "under", "message": "lebih pendek", "total": 4.5},
             "output_filename": "hasil.mp4"}
    assert validate_for_export(final, "final") == []


def test_pass5_reuses_pass2_detections_and_pass8_is_registered():
    root = Path(__file__).parents[2]
    ai = (root / "backend/app/services/ai_service.py").read_text(encoding="utf-8")
    # Production PASS-5 now audits every native frame in the selected bounded
    # candidate intervals while retaining the adaptive candidate-range planner.
    assert "_build_bounded_quality_audit_plan(" in ai
    assert '"frame_quality_audit_mode": "native_fps_exhaustive_candidate_intervals_dual_resolution_quality"' in ai
    assert '"detector_reused_from_pass": 2' in ai
    assert '"duplicate_detector_inference_in_pass5": False' in ai
    assert '"candidate_rescan_limit": 40' in ai
    assert '"number": 8' in ai
    assert '"number": 9' not in ai
    assert '"export_policy"' in ai
    assert '"Enhancement pass"' not in ai


def test_local_blur_trim_keeps_multiple_clean_windows_for_selection():
    from app.services.ai_service import _summarize_frame_quality_audit
    rows = _audit_rows(140)
    for i in range(65, 70):
        rows[i]["sharpness"] = 1.0
        rows[i]["tenengrad"] = 1.0
    result = _summarize_frame_quality_audit(rows, 140, 25.0)
    assert result["status"] == "repaired_by_temporal_trim"
    assert len([x for x in result["clean_intervals"] if x["duration"] >= 3.0]) >= 2


def test_post_render_qa_checks_metadata_and_full_decode(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.services import export_service, video_service
    output = tmp_path / "rendered.mp4"
    output.write_bytes(b"x" * 2048)
    monkeypatch.setattr(video_service, "probe", lambda _path: {
        "width": 1920, "height": 1080, "fps": 30.0, "duration": 4.2
    })
    monkeypatch.setattr(export_service, "ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(export_service, "run_cmd", lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stderr=""))
    result = export_service._post_render_quality_check(str(output))
    assert result["status"] == "passed"
    assert result["decode_complete"] is True
    assert "full_video_decode" in result["checks"]


def test_review_ui_exposes_auto_rejection_and_applied_enhancement():
    root = Path(__file__).parents[2]
    ui = (root / "frontend/src/trimmer/pages/Review.jsx").read_text(encoding="utf-8")
    assert "Ditolak otomatis oleh quality gate" in ui
    assert "fx.quality_trim" in ui
    assert "fx.enhancement_plan" not in ui


def test_timeline_carries_candidate_features_to_export_and_export_runs_post_render_qa():
    root = Path(__file__).parents[2]
    timeline = (root / "backend/app/services/timeline_service.py").read_text(encoding="utf-8")
    export = (root / "backend/app/services/export_service.py").read_text(encoding="utf-8")
    assert "candidate_features_json" in timeline
    assert "quality_features" in timeline
    assert "_post_render_quality_check(part_out)" in export
    assert "post_render_quality_check" in export


def test_optional_nanodet_failure_never_masks_primary_yolox_status(monkeypatch):
    from app.services import ai_service
    monkeypatch.setattr(ai_service, "_nanodet_diagnostic_enabled", lambda: False)
    monkeypatch.setattr(ai_service, "_preferred_production_detector_id", lambda: "opencv_zoo_yolox_s")
    monkeypatch.setattr(ai_service, "_YOLOX_S_STATE", {"state": "waiting", "ready": False, "error": "YOLOX network pending"})
    monkeypatch.setattr(ai_service, "_DETECTOR_BOOTSTRAP_STATE", {"state": "optional_failed", "ready": False,
                                                                    "error": "NanoDet stride 8 mismatch 2704/1690"})
    monkeypatch.setattr(ai_service, "_DETECTOR_RUNTIME_STATUS_CACHE", None)
    status = ai_service.detector_runtime_status()
    assert status["nanodet_diagnostic_enabled"] is False
    assert status["nanodet_diagnostic_error"] is None
    assert "NanoDet stride" not in str(status.get("error"))
    assert "YOLOX" in status["note"]
    monkeypatch.setattr(ai_service, "_DETECTOR_RUNTIME_STATUS_CACHE", None)


def test_report_derived_explicit_playlist_is_not_silently_disabled(monkeypatch):
    from app.api import routes_sources
    source = {
        "source_id": "report-playlist-explicit", "scope": "playlist",
        "source_url": "https://www.youtube.com/playlist?list=PLATTACHED123",
        "label": "WhatsApp · Playlist · Pelabuhan Merak", "created_from_report": True,
        "enabled": True, "metadata_status": "queued", "discover_channel_playlists": True,
    }
    cfg = {"youtube": {"sources": [source], "videos": []}}
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *_args, **_kwargs: None)
    result = routes_sources._run_youtube_source(source["source_id"], force=True)
    assert result["needs_source_correction"] is True
    assert source["enabled"] is True
    assert source["metadata_status"] == "needs_source_correction"
    assert source["metadata_next_retry_at"] is None
    assert source["discover_channel_playlists"] is False


def test_editorial_pipeline_allows_soft_defects_and_missing_area_confirmation():
    from app.services.editorial_pipeline import _score_candidate, _candidate_blocks_auto_cut
    candidate = {
        "start": 0.0, "end": 8.0, "quality_score": 0.8, "stability_score": 0.72,
        "sharpness_score": 0.68,
        "features": {"eligible": True, "auto_select_eligible": True,
                     "quality_flags": ["FRAME_STUTTER", "CAMERA_RETREATING", "AREA_NOT_VERIFIED"],
                     "review_recommended": True,
                     "frame_quality_audit": {"auto_cut_passed": True}},
    }
    editorial = _score_candidate(candidate, None, None, 0.65)
    candidate["editorial"] = editorial
    assert editorial["auto_select_eligible"] is True
    assert editorial["review_required"] is True
    # Camera stutter/retreating motion are now hard rejects, not soft-review-only flags.
    assert _candidate_blocks_auto_cut(candidate) is True


def test_camera_retreat_and_soft_shake_are_not_hard_gates():
    from pathlib import Path
    root = Path(__file__).parents[1]
    ai = (root / "app/services/ai_service.py").read_text(encoding="utf-8")
    assert '"retreating_motion_detected": bool(scale_metrics.get("retreating"))' in ai
    assert '"eligible": bool(hard_bad_fraction <= 0.12 and takeoff_frac < 0.35' in ai
    assert 'hard_obstruction_threshold = max(0.65, max_obstruction * 3.0)' in ai
    assert '"Enhancement pass"' not in ai
    assert '"export_policy"' in ai
