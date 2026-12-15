from backend.app.services.transport.autonomy import build_video_only_profile


def test_video_only_profile_needs_no_gps_or_operator_calibration():
    profile = build_video_only_profile(width=1920, height=1080, fps=30, duration_s=120,
                                       title="Pemantauan Gerbang Tol")
    assert profile["mode"] == "autonomous_video_only"
    assert profile["gps_required"] is False
    assert profile["operator_calibration_required"] is False
    assert profile["operator_roi_required"] is False
    assert profile["scene_hint"] == "gerbang_tol"
    assert profile["geometry"]["road_roi_mode"] == "whole_frame_fallback"
    assert profile["geometry"]["metric_speed_available"] is False
    assert "relative_queue_candidate" in profile["automatic_outputs"]


def test_optional_legacy_calibration_is_preserved():
    profile = build_video_only_profile(width=1280, height=720, fps=25, duration_s=60,
                                       calibration_present=True, road_reference_present=True)
    assert profile["geometry"]["road_roi_mode"] == "operator_reference"
    assert profile["geometry"]["metric_queue_length_available"] is True
