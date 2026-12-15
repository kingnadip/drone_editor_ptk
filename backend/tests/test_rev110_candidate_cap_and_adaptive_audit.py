from app.services.ai_service import _build_bounded_quality_audit_plan, _cap_candidate_pool


def _candidate(point, direction, quality, eligible=True):
    return {
        "point_code": point, "direction": direction, "start": 0.0, "end": 10.0,
        "quality_score": quality, "relevance_score": quality, "stability_score": quality,
        "confidence": quality, "temporal_continuity_score": quality,
        "features": {"eligible": eligible, "auto_select_eligible": eligible},
    }


def test_candidate_pool_hard_cap_40_and_preserves_point_direction_coverage():
    candidates = []
    for point in range(1, 9):
        for direction in ("outbound", "return"):
            for rank in range(5):
                candidates.append(_candidate(str(point), direction, 1.0 - rank * 0.05))
    selected, stats = _cap_candidate_pool(candidates, 40)
    assert len(selected) == 40
    assert stats["generated_candidates"] == 80
    assert stats["trimmed_candidates"] == 40
    assert len({(c["point_code"], c["direction"]) for c in selected}) == 16


def test_adaptive_audit_plan_uses_target_fps_and_covers_all_candidates():
    fps = 25.0
    ranges = [
        (0, int(10 * fps), _candidate("A", "outbound", 0.9)),
        (int(20 * fps), int(30 * fps), _candidate("B", "return", 0.8)),
    ]
    planned, unique = _build_bounded_quality_audit_plan(ranges, fps, sample_fps=2.0)
    assert len(planned) == 2
    assert len(planned[0][3]) >= 20
    assert len(planned[1][3]) >= 20
    assert len(unique) >= 40
    assert planned[0][3][0] == 0
    assert planned[0][3][-1] == int(10 * fps) - 1


def test_candidate_cap_cannot_be_raised_above_40():
    candidates = [_candidate("A", "outbound", i / 100) for i in range(75)]
    selected, stats = _cap_candidate_pool(candidates, 100)
    assert len(selected) == 40
    assert stats["max_candidates"] == 40



def test_pass5_adds_pass1_risk_peaks_without_re_scanning_the_whole_source():
    ranges = [(0, 500, _candidate("A", "outbound", 0.9))]
    planned, unique = _build_bounded_quality_audit_plan(
        ranges, 25.0, sample_fps=2.0,
        risk_times=[2.0, 8.0, 12.0], risk_scores=[0.1, 0.95, 0.1],
    )
    assert round(8.0 * 25) in unique
    assert round((8.0 - 0.15) * 25) in unique
    assert round((8.0 + 0.15) * 25) in unique
