import hashlib


def test_auto_cut_safe_mask_excludes_defect_and_temporal_guard():
    import numpy as np
    from app.services.ai_service import _build_auto_cut_safe_mask

    bad = np.zeros(12, dtype=bool)
    bad[6] = True
    safe = _build_auto_cut_safe_mask(bad, sample_fps=2.0, guard_seconds=0.5)
    assert safe.tolist() == [True, True, True, True, True, False, False, False, True, True, True, True]


def test_dense_frame_audit_rejects_single_blurred_frame_even_when_median_is_sharp():
    from app.services.ai_service import _summarize_frame_quality_audit

    rows = [{"time": i * 0.5, "sharpness": 180.0, "tenengrad": 120.0, "edge_density": 0.02, "contrast": 0.5, "frame_hash": f"frame-{i}"} for i in range(20)]
    rows[11]["sharpness"] = 4.0
    rows[11]["tenengrad"] = 1.0
    result = _summarize_frame_quality_audit(rows, expected_frames=20, blur_floor=20.0)
    assert result["status"] == "repaired_by_temporal_trim"
    assert result["blurred_frame_count"] == 1
    assert result["auto_cut_passed"] is True
    assert result["selected_interval_must_exclude_all_blur_and_glitch"] is True


def test_dense_frame_audit_rejects_sustained_identical_frame_run():
    from app.services.ai_service import _summarize_frame_quality_audit

    hashes = [hashlib.sha1(f"frame-{i}".encode()).hexdigest() for i in range(10)]
    hashes[5] = hashes[4]
    hashes[6] = hashes[4]
    hashes[7] = hashes[4]
    hashes[8] = hashes[4]
    hashes[9] = hashes[4]
    rows = [{"sharpness": 180.0, "edge_density": 0.02, "contrast": 0.5, "frame_hash": value} for value in hashes]
    result = _summarize_frame_quality_audit(rows, expected_frames=10, blur_floor=20.0)
    assert result["freeze_detected"] is True
    assert result["longest_identical_frame_repeat_run"] == 5
    assert result["auto_cut_passed"] is False


def test_incomplete_dense_frame_audit_is_fail_closed():
    from app.services.ai_service import _summarize_frame_quality_audit

    rows = [{"sharpness": 180.0, "edge_density": 0.02, "contrast": 0.5, "frame_hash": f"frame-{i}"} for i in range(5)]
    result = _summarize_frame_quality_audit(rows, expected_frames=20, blur_floor=20.0)
    assert result["status"] == "incomplete"
    assert result["auto_cut_passed"] is False


def test_analysis_uses_only_contiguous_clean_windows_for_auto_candidates():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "app/services/ai_service.py").read_text(encoding="utf-8")
    assert "valid_prefix = np.concatenate([[0], np.cumsum(zone_auto_safe.astype(np.int32))])" in source
    assert 'min_good_fraction = float(np.clip(st.get("min_good_frame_fraction", 0.80), 0.70, 1.0))' in source
    assert "and not used[b] and zone_auto_safe[b]" in source
    assert "FRAME_QUALITY_AUDIT_NOT_RUN" in source
    assert "DENSE_FRAME_BLUR_AUDIT" in source


def test_editorial_auto_cut_requires_explicit_passed_frame_audit():
    from app.services.editorial_pipeline import _candidate_blocks_auto_cut

    base = {"start": 0.0, "end": 5.0,
            "features": {"eligible": True, "auto_select_eligible": True,
                         "quality_flags": []}}
    assert _candidate_blocks_auto_cut(base) is True
    base["features"]["frame_quality_audit"] = {"auto_cut_passed": True}
    assert _candidate_blocks_auto_cut(base) is False
    base["features"]["frame_quality_audit"] = {"auto_cut_passed": False}
    assert _candidate_blocks_auto_cut(base) is True


def test_dense_frame_audit_requires_full_sample_coverage_not_eighty_percent():
    from app.services.ai_service import _summarize_frame_quality_audit

    rows = [{"sharpness": 180.0, "tenengrad": 900.0, "edge_density": 0.02, "contrast": 0.5, "frame_hash": f"frame-{i}"} for i in range(19)]
    result = _summarize_frame_quality_audit(rows, expected_frames=20, blur_floor=25.0)
    assert result["coverage_fraction"] == 0.95
    assert result["status"] == "incomplete"
    assert result["auto_cut_passed"] is False


def test_dense_frame_audit_rejects_timestamp_gaps_as_stutter():
    from app.services.ai_service import _summarize_frame_quality_audit

    rows = [{"sharpness": 180.0, "edge_density": 0.02, "contrast": 0.5,
             "frame_hash": f"frame-{i}", "timestamp_gap": i == 8} for i in range(12)]
    result = _summarize_frame_quality_audit(rows, expected_frames=12, blur_floor=25.0)
    assert result["stutter_detected"] is True
    assert result["timestamp_gap_count"] == 1
    assert result["status"] == "rejected"
    assert result["auto_cut_passed"] is False
    assert result["tolerated_defects"] is False


def test_dense_frame_audit_rejects_severely_clipped_exposure():
    from app.services.ai_service import _summarize_frame_quality_audit

    rows = [{"sharpness": 180.0, "tenengrad": 900.0, "edge_density": 0.02,
             "contrast": 0.5, "frame_hash": f"frame-{i}", "brightness": 0.99,
             "white_pixel_fraction": 0.97, "black_pixel_fraction": 0.0}
            for i in range(8)]
    result = _summarize_frame_quality_audit(rows, expected_frames=8, blur_floor=25.0)
    assert result["severely_overexposed_frame_count"] == 8
    assert result["exposure_rejected"] is True
    assert result["auto_cut_passed"] is False


def test_dense_frame_audit_rejects_severely_underexposed_frames():
    from app.services.ai_service import _summarize_frame_quality_audit

    rows = [{"sharpness": 180.0, "tenengrad": 900.0, "edge_density": 0.02,
             "contrast": 0.5, "frame_hash": f"frame-{i}", "brightness": 0.01,
             "black_pixel_fraction": 0.98, "white_pixel_fraction": 0.0}
            for i in range(8)]
    result = _summarize_frame_quality_audit(rows, expected_frames=8, blur_floor=25.0)
    assert result["severely_underexposed_frame_count"] == 8
    assert result["auto_cut_passed"] is False


def test_candidate_dense_audit_uses_40_candidate_cap_and_adaptive_fps():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "app/services/ai_service.py").read_text(encoding="utf-8")
    block = source[source.index("# PASS 5/8 · Adaptive-FPS technical quality audit"):
                   source.index("# Fail closed regardless of decoder/runtime errors")]
    assert "ranked_rescan = sorted(" in block
    assert "_build_bounded_quality_audit_plan(" in block
    assert "sample_fps=audit_sample_fps" in block
    assert "unique_frame_budget = len(planned_global_frames)" in block
    assert "unique_source_frames" in block
    assert "candidate_ranges_total" in block
    assert '"candidate_rescan_limit": 40' in block
    assert 'source_duration >= 600 else 3.0 if source_duration >= 180 else 5.0' in block


def test_dense_frame_audit_repairs_timestamp_gap_only_when_clean_intervals_are_long_enough():
    from app.services.ai_service import _summarize_frame_quality_audit

    rows = [{"time": i / 30.0, "sharpness": 180.0, "tenengrad": 900.0,
             "edge_density": 0.02, "contrast": 0.5, "brightness": 0.5,
             "frame_hash": f"frame-{i}", "timestamp_gap": i == 200}
            for i in range(400)]
    result = _summarize_frame_quality_audit(rows, expected_frames=400, blur_floor=25.0,
                                            require_full_coverage=True)
    assert result["status"] == "repaired_by_temporal_trim"
    assert result["timestamp_gap_count"] == 1
    assert result["auto_cut_passed"] is True
    assert result["tolerated_defects"] is False
    assert len(result["clean_intervals"]) == 2
    assert all(interval["duration"] >= 3.0 for interval in result["clean_intervals"])
