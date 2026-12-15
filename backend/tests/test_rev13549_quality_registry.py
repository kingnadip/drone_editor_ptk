from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services import editorial_pipeline as ep
from app.services import monitoring_dashboard as monitoring


def _valid_candidate(cid: int, start: float, *, hist=None):
    return {
        "candidate_id": cid, "start": start, "end": start + 10.0, "video_id": 77,
        "features": {
            "eligible": True, "auto_select_eligible": True, "target_cues": ["Pelabuhan"],
            "area_validation": "matched_by_local_vision",
            "frame_quality_audit": {"auto_cut_passed": True, "blurred_frame_count": 0,
                "glitch_frame_count": 0, "timestamp_gap_count": 0, "freeze_detected": 0},
            "hist": hist or [1, 0, 0, 0, 0, 0, 0, 0],
        },
        "editorial": {"auto_select_eligible": True, "review_required": False, "score": .9},
    }


def test_manual_selection_rejects_blur_wrong_area_and_missing_frame_audit(monkeypatch, tmp_path):
    bad = _valid_candidate(1, 0)
    bad["features"]["quality_flags"] = ["AUTOFOCUS_BLUR"]
    area_bad = _valid_candidate(2, 20)
    area_bad["features"]["area_validation"] = "wrong_or_low_relevance_review"
    no_audit = _valid_candidate(3, 40)
    no_audit["features"].pop("frame_quality_audit")
    plan = {"id": "p", "source": {"video_id": 77}, "settings": {"output_duration_target": 30},
        "candidates_evaluated": [bad, area_bad, no_audit], "clips": [],
        "engines": {"timeline_transition": {"output": {}}, "rendering": {"input": {}}, "final_quality_assurance": {}}}
    monkeypatch.setattr(ep, "get_plan", lambda _id: plan)
    monkeypatch.setattr(ep, "_PLANS_FILE", tmp_path / "plans.json")
    with pytest.raises(ValueError, match="quality gate"):
        ep.update_plan_selection("p", [1, 2, 3])


def test_manual_selection_rejects_near_contiguous_and_same_angle_clips(monkeypatch, tmp_path):
    a = _valid_candidate(1, 20, hist=[1, 0, 0, 0, 0, 0, 0, 0])
    b = _valid_candidate(2, 31, hist=[1, 0, 0, 0, 0, 0, 0, 0])
    c = _valid_candidate(3, 55, hist=[0, 1, 0, 0, 0, 0, 0, 0])
    plan = {"id": "p", "source": {"video_id": 77}, "settings": {"output_duration_target": 40},
        "candidates_evaluated": [a, b, c], "clips": [],
        "engines": {"timeline_transition": {"output": {}}, "rendering": {"input": {}}, "final_quality_assurance": {}}}
    monkeypatch.setattr(ep, "get_plan", lambda _id: plan)
    monkeypatch.setattr(ep, "_PLANS_FILE", tmp_path / "plans.json")
    saved = ep.update_plan_selection("p", [1, 2, 3])
    assert [x["candidate_id"] for x in saved["clips"]] == [1, 3]
    assert saved["selection_safety"]["minimum_source_gap_seconds"] == 5.0
    assert saved["clips"][0]["timeline_start"] == 0
    assert saved["clips"][1]["timeline_start"] == saved["clips"][0]["duration"]
    assert saved["clips"][0]["video_fade_in"] == pytest.approx(.25)
    assert saved["clips"][1]["timeline_start"] >= 0


def test_auto_selection_has_five_second_source_gap_and_no_video_overlap():
    assert "minimum_source_gap = 5.0" in Path(ep.__file__).read_text(encoding="utf-8")
    assert "crossfade_overlap_0_25s" in Path(ep.__file__).read_text(encoding="utf-8")


def test_16gb_profile_keeps_quality_and_uses_single_concurrent_ai_job():
    root = Path(__file__).resolve().parents[2]
    profile = json.loads((root / "config/uaip/hardware_profiles.json").read_text(encoding="utf-8"))["profiles"]["cpu_only_16gb_8core"]
    assert profile["models"]["production_detector"] == "libre_rtdetrv4_s_coco"
    assert profile["models"]["fallback_detectors"] == ["opencv_zoo_yolox_s"]
    assert profile["execution"]["concurrent_ai_jobs"] == 1
    assert profile["analysis"]["keep_original_resolution_for_tiled_detection"] is True
    assert profile["analysis"]["max_tiles_per_frame"] == 24


def test_selection_service_requires_verified_template_area_for_point_candidates():
    from app.services.selection_service import candidate_score

    candidate = {
        "video_id": 77, "point_code": "3", "direction": "outbound",
        "start": 20.0, "end": 35.0, "quality_score": .99,
        "features": {
            "eligible": True, "auto_select_eligible": True,
            "frame_quality_audit": {"auto_cut_passed": True},
            "blur_fraction": 0.0, "stutter_fraction": 0.0,
        },
    }
    assert candidate_score(candidate) < 0


def test_selection_service_enforces_five_second_source_gap_without_histograms():
    from app.services.selection_service import is_duplicate, source_gap_too_small

    first = {"video_id": 77, "point_code": "3", "direction": "outbound", "start": 23.0, "end": 84.0}
    second = {"video_id": 77, "point_code": "3", "direction": "outbound", "start": 85.0, "end": 120.0}
    assert source_gap_too_small(first, second, 5.0)
    assert is_duplicate(first, second)
    third = {**second, "start": 89.0, "end": 124.0}
    assert not source_gap_too_small(first, third, 5.0)


def test_selection_service_filler_reserves_five_second_gap_from_existing_clips():
    from app.services.selection_service import fill_from_source

    existing = [{"video_id": 77, "start": 40.0, "end": 50.0, "point_code": "3"}]
    result, warnings = fill_from_source(
        existing, 77, 100.0, 30.0,
        {"min_segment_seconds": 3.0, "max_segment_seconds": 20.0},
        safe_intervals=[[0.0, 100.0]],
    )
    assert len(result) > 1
    for added in result[1:]:
        gap = max(0.0, max(existing[0]["start"], added["start"]) - min(existing[0]["end"], added["end"]))
        assert gap >= 5.0


def test_duration_filler_mask_requires_positive_template_area_evidence():
    import numpy as np
    from app.services.ai_service import _build_template_area_confirmed_mask

    times = np.arange(0.0, 20.0, 1.0)
    candidates = [
        {"start": 2.0, "end": 6.0, "template_area_required": True,
         "target_cues": ["area dermaga"],
         "features": {"eligible": True, "auto_select_eligible": True,
                      "area_validation": "matched_by_local_vision"}},
        {"start": 10.0, "end": 15.0, "template_area_required": True,
         "target_cues": ["area dermaga"],
         "features": {"eligible": False, "auto_select_eligible": False,
                      "area_validation": "needs_operator_review", "area_gate_blocked": True}},
    ]
    mask = _build_template_area_confirmed_mask(times, candidates)
    assert mask[2:7].all()
    assert not mask[10:16].any()
    assert mask.sum() == 5


def test_multi_segment_export_uses_micro_dip_and_reencodes_unless_copy_is_forced(monkeypatch):
    from app.services import export_service

    monkeypatch.setattr(export_service.db, "get", lambda _table, _id: {
        "codec": "h264", "width": 1920, "height": 1080, "fps": 30.0,
        "audio_codec": "aac", "path": "C:/source.mp4",
    })
    segments = [
        {"video_id": 1, "start": 0.0, "end": 5.0},
        {"video_id": 1, "start": 10.0, "end": 15.0},
    ]
    ok, reason = export_service.can_stream_copy(segments, {"export_mode": "auto"})
    assert ok is False
    assert "crossfade" in reason
    forced, forced_reason = export_service.can_stream_copy(segments, {"export_mode": "copy"})
    assert forced is True
    assert "transisi fade dilewati" in forced_reason


def test_render_part_applies_short_video_and_audio_fades_without_overlay(monkeypatch, tmp_path):
    from app.services import export_service

    captured = {}
    monkeypatch.setattr(export_service, "ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(export_service, "run_ffmpeg_progress",
                        lambda command, duration, on_progress=None: captured.update(command=command) or (0, ""))
    export_service._render_part(
        {"path": "C:/source.mp4", "filename": "source.mp4", "width": 1920,
         "height": 1080, "audio_codec": "aac"},
        0.0, 5.0, str(tmp_path / "part.mp4"),
        {"width": 1920, "height": 1080, "fps": 30, "uniform_fps": True},
        "libx264", {}, transition_seconds=0.08,
    )
    command = captured["command"]
    vf = command[command.index("-vf") + 1]
    af = command[command.index("-af") + 1]
    assert "fade=t=in" in vf and "fade=t=out" in vf
    assert "afade=t=in" in af and "afade=t=out" in af
    assert "xfade" not in vf
