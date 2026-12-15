from app.services.ai_service import _summarize_drone_motion_audit


def _rows(rate, count=9, step=0.5, response=0.9):
    return [
        {"time": i * step, "camera_motion_px_s": rate,
         "camera_motion_response": response}
        for i in range(count)
    ]


def test_drone_stationary_three_seconds_is_hard_reject():
    result = _summarize_drone_motion_audit(_rows(0.1, count=9), 0.0, 4.0)
    assert result["stationary_detected"] is True
    assert result["status"] == "rejected_stationary"
    assert result["auto_cut_allowed"] is False
    assert result["longest_stationary_run_seconds"] >= 3.0


def test_drone_motion_over_threshold_can_pass():
    result = _summarize_drone_motion_audit(_rows(1.2, count=9), 0.0, 4.0)
    assert result["stationary_detected"] is False
    assert result["status"] == "verified_motion"
    assert result["auto_cut_allowed"] is True


def test_insufficient_motion_evidence_is_not_auto_selected():
    result = _summarize_drone_motion_audit(_rows(1.2, count=3), 0.0, 1.0)
    assert result["status"] == "unverified"
    assert result["auto_cut_allowed"] is False


def test_exact_three_second_boundary_is_rejected():
    result = _summarize_drone_motion_audit(_rows(0.0, count=7, step=0.5), 0.0, 3.0)
    assert result["stationary_detected"] is True
    assert result["longest_stationary_run_seconds"] == 3.0


def test_native_frame_rows_without_motion_sample_do_not_break_adaptive_motion_audit():
    # Sharpness/blur is still inspected at every native frame by PASS-5, but
    # phase-correlation is intentionally evaluated at 2/3/5 FPS to avoid a
    # needless full-rate optical-flow cost.
    rows = []
    for index in range(36):
        row = {"time": index * 0.1, "camera_motion_px_s": None,
               "camera_motion_response": None}
        if index % 5 == 0:
            row["camera_motion_px_s"] = 0.1
            row["camera_motion_response"] = 0.9
        rows.append(row)
    result = _summarize_drone_motion_audit(rows, 0.0, 3.5)
    assert result["stationary_detected"] is True
    assert result["longest_stationary_run_seconds"] >= 3.0
