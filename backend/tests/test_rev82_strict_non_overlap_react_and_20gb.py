from pathlib import Path


def test_auto_cut_clips_good_candidate_around_rejected_scene_and_never_overlaps():
    from app.services import editorial_pipeline as ep

    candidates = [
        {"candidate_id": 1, "start": 0.0, "end": 10.0, "recommended_duration": 8.0,
         "quality_score": .95, "target_cues": ["area transportasi"],
         "features": {"eligible": True, "auto_select_eligible": True, "area_validation": "matched_by_local_vision", "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True}}},
        {"candidate_id": 2, "start": 4.0, "end": 6.0, "quality_score": .99,
         "features": {"eligible": False, "auto_select_eligible": False, "quality_flags": ["BLUR_GATE"]}},
        {"candidate_id": 3, "start": 8.0, "end": 14.0, "recommended_duration": 5.0,
         "quality_score": .85, "target_cues": ["area transportasi"],
         "features": {"eligible": True, "auto_select_eligible": True, "area_validation": "matched_by_local_vision", "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True}}},
    ]
    selected, mode = ep._auto_pick_candidates(candidates, 9.0)
    assert selected
    assert mode == "ai_quality_ranked_strict_non_overlapping_gate_exclusion"
    intervals = sorted((float(c["start"]), float(c["start"]) + float(span)) for c, span in selected)
    rejected = (3.75, 6.25)  # rejected interval plus 250 ms safety guard
    for left, right in intervals:
        assert right <= rejected[0] + .001 or left >= rejected[1] - .001
    for previous, current in zip(intervals, intervals[1:]):
        assert current[0] >= previous[1] - .001


def test_auto_export_validator_rejects_clip_that_crosses_rejected_interval():
    from app.services import editorial_pipeline as ep

    plan = {
        "clips": [{"candidate_id": 1, "source_start": 2.0, "source_end": 8.0}],
        "candidates_evaluated": [
            {"candidate_id": 1, "start": 0.0, "end": 10.0,
             "target_cues": ["area transportasi"],
         "features": {"eligible": True, "auto_select_eligible": True, "area_validation": "matched_by_local_vision", "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True}}},
            {"candidate_id": 2, "start": 5.0, "end": 6.0,
             "features": {"eligible": False, "auto_select_eligible": False, "quality_flags": ["BLUR_GATE"]}},
        ],
    }
    result = ep._validate_auto_plan_safety(plan)
    assert result["passed"] is False
    assert "beririsan" in result["reason"]


def test_auto_export_validator_rejects_clean_clip_overlap():
    from app.services import editorial_pipeline as ep

    candidate_rows = [
        {"candidate_id": 1, "start": 0.0, "end": 6.0,
         "target_cues": ["area transportasi"],
         "features": {"eligible": True, "auto_select_eligible": True, "area_validation": "matched_by_local_vision", "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True}}},
        {"candidate_id": 2, "start": 4.0, "end": 10.0,
         "target_cues": ["area transportasi"],
         "features": {"eligible": True, "auto_select_eligible": True, "area_validation": "matched_by_local_vision", "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True}}},
    ]
    plan = {"clips": [{"candidate_id": 1, "source_start": 1.0, "source_end": 5.0},
                       {"candidate_id": 2, "source_start": 4.5, "source_end": 8.5}],
            "candidates_evaluated": candidate_rows}
    result = ep._validate_auto_plan_safety(plan)
    assert result["passed"] is False
    assert "overlap" in result["reason"]


def test_transport_timeline_react_never_renders_detection_object_directly():
    root = Path(__file__).resolve().parents[2]
    ui = (root / "frontend/src/trimmer/pages/Intelligence.jsx").read_text(encoding="utf-8")
    assert "detectionCountValue(row.detections)" in ui
    assert "{report.detector_available === false ? \"—\" : row.detections}" not in ui
    assert '"class_id" in value || "label" in value || "box" in value' in ui


def test_cloud_and_youtube_source_limit_is_20_gib_per_file():
    from app.services import cloud_source_ingestion as cloud
    from app.downloader import ytdlp

    expected = 20 * 1024**3
    assert cloud.MAX_FILE_BYTES == expected
    assert ytdlp.MAX_VIDEO_FILE_BYTES == expected
    assert cloud.MAX_TOTAL_IMPORT_BYTES >= expected


def test_source_manager_api_schema_allows_20_gib_per_file_and_200_gib_batch():
    from app.api.routes_sources import YouTubeSourceBody, InstitutionBody, CloudSourceImportBody

    yt = YouTubeSourceBody(source_url="https://www.youtube.com/@example", media_max_mb=20480)
    institution = InstitutionBody(media_max_mb=20480)
    cloud = CloudSourceImportBody(url="https://drive.google.com/drive/folders/abc123", rights_confirmed=True, max_total_gb=200)
    assert yt.media_max_mb == institution.media_max_mb == 20480
    assert cloud.max_total_gb == 200


def test_monitoring_selection_clips_good_candidate_away_from_rejected_segment():
    from app.services.selection_service import select_segments

    template = {
        "points": [{"code": "1", "name": "Titik 1", "importance": 1.0}],
        "route_outbound": ["1"], "route_return": [], "turnarounds": [],
    }
    route = {"outbound": ["1"], "return": [], "turnarounds": []}
    candidates = [
        {"id": 1, "video_id": 55, "point_code": "1", "direction": "outbound",
         "start": 0.0, "end": 10.0, "quality_score": .95, "relevance_score": .9,
         "stability_score": .9, "sharpness_score": .9, "confidence": .9,
         "target_cues": ["area transportasi"],
         "features": {"eligible": True, "auto_select_eligible": True, "area_validation": "matched_by_local_vision", "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True}}},
        {"id": 2, "video_id": 55, "point_code": "1", "direction": "outbound",
         "start": 4.0, "end": 6.0, "quality_score": .99, "relevance_score": .9,
         "features": {"eligible": False, "auto_select_eligible": False, "quality_flags": ["BLUR_GATE"]}},
    ]
    result = select_segments(candidates, template, route, "one_way", 3.0,
                             {"min_segment_seconds": 3.0, "max_segment_seconds": 20.0,
                              "support_share": 0.0, "min_candidate_score": .1}, available_only=True)
    assert result["segments"]
    for segment in result["segments"]:
        assert segment["end"] <= 3.75 + .001 or segment["start"] >= 6.25 - .001


def test_selection_service_treats_any_positive_source_overlap_as_duplicate():
    from app.services.selection_service import is_duplicate
    a = {"video_id": 1, "start": 0.0, "end": 5.0, "point_code": "1", "direction": "outbound"}
    b = {"video_id": 1, "start": 4.9, "end": 8.0, "point_code": "2", "direction": "outbound"}
    assert is_duplicate(a, b)


def test_youtube_title_match_short_circuits_metadata_stage(monkeypatch):
    from app.api import routes_sources as rs

    monkeypatch.setattr(rs, "_title_gate_evidence", lambda item, source: {
        "valid": True, "node_match": True, "node_match_score": 1.0, "event_date": "2026-11-27",
        "event_time": "08:45", "matched_node_keyword": "KM 57", "separator_count": 3,
        "weekday_written": True, "weekday_corrected_from_source": False,
    })
    def should_not_run(*args, **kwargs):
        raise AssertionError("Metadata stage must be skipped after a positive title match")
    monkeypatch.setattr(rs, "_report_source_name_match", should_not_run)
    item = {"title": "KM 57 | Jumat, 27 November 2026 | 08.45 WIB | Padat", "source_title_raw": "KM 57"}
    result = rs._youtube_metadata_screening(item, {"node_keywords": ["KM 57"]})
    assert result["status"] == "title_match"
    assert result["metadata_match"] is False
    assert result["name_match"]["skipped"] is True


def test_youtube_metadata_stage_runs_only_after_title_gate_rejects(monkeypatch):
    from app.api import routes_sources as rs

    monkeypatch.setattr(rs, "_title_gate_evidence", lambda item, source: {
        "valid": False, "node_match": False, "node_match_score": 0.0, "event_date": None,
        "event_time": None, "matched_node_keyword": None, "separator_count": 0,
        "weekday_written": False, "weekday_corrected_from_source": False,
    })
    called = []
    monkeypatch.setattr(rs, "_report_source_name_match", lambda item, source: called.append(True) or {
        "matched": True, "score": .95, "threshold": .8, "reference_name": "KM 57",
        "matched_name": "KM 57 Rest Area", "matched_field": "channel_title"})
    item = {"title": "Live streaming", "source_title_raw": "Live streaming", "channel_title": "KM 57 Rest Area"}
    result = rs._youtube_metadata_screening(item, {"node_keywords": ["KM 57"]})
    assert called == [True]
    assert result["status"] == "metadata_match"
    assert result["metadata_match"] is True


def test_rendered_output_scan_decodes_every_frame_and_flags_black_or_frozen_runs(tmp_path):
    import pytest
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    from app.services.editorial_pipeline import _scan_rendered_output

    output = tmp_path / "qa_black_freeze.avi"
    writer = cv2.VideoWriter(str(output), cv2.VideoWriter_fourcc(*"MJPG"), 10.0, (160, 90))
    if not writer.isOpened():
        pytest.skip("OpenCV MJPG VideoWriter unavailable")
    try:
        frame = np.zeros((90, 160, 3), dtype=np.uint8)
        for _ in range(25):
            writer.write(frame)
    finally:
        writer.release()
    result = _scan_rendered_output(output, 2.5, 10.0)
    assert result["status"] == "pass"
    assert result["frames_decoded"] == 25
    assert result["black_frame_scan"]["status"] == "warning"
    assert result["duplicate_frame_scan"]["status"] == "warning"
