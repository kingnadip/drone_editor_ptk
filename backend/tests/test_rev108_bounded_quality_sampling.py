from app.services.ai_service import _build_bounded_quality_audit_plan, _cap_candidate_pool


def _ranges(count, length=250, gap=20):
    return [(i * (length + gap), i * (length + gap) + length, {
        "quality_score": 0.9 - i * 0.01, "candidate": i,
    }) for i in range(count)]


def test_pass5_audits_all_retained_candidates_at_target_fps():
    planned, frames = _build_bounded_quality_audit_plan(_ranges(18), 25.0, sample_fps=2.0)
    assert len(planned) == 18
    assert len(frames) > 30
    assert all(len(row[3]) >= 20 for row in planned)


def test_pass5_sampling_rate_changes_for_medium_and_short_sources():
    long_plan, _ = _build_bounded_quality_audit_plan(_ranges(1), 25.0, sample_fps=2.0)
    medium_plan, _ = _build_bounded_quality_audit_plan(_ranges(1), 25.0, sample_fps=3.0)
    short_plan, _ = _build_bounded_quality_audit_plan(_ranges(1), 25.0, sample_fps=5.0)
    assert len(short_plan[0][3]) > len(medium_plan[0][3]) > len(long_plan[0][3])


def test_candidate_pool_is_capped_at_40_with_point_direction_coverage():
    candidates = []
    for point in range(1, 9):
        for direction in ("outbound", "return"):
            for rank in range(5):
                candidates.append({
                    "point_code": str(point), "direction": direction, "start": 0, "end": 10,
                    "quality_score": 1 - rank * 0.05, "relevance_score": 0.8,
                    "features": {"eligible": True, "auto_select_eligible": True},
                })
    selected, stats = _cap_candidate_pool(candidates, 40)
    assert len(selected) == 40
    assert stats["generated_candidates"] == 80
    assert stats["trimmed_candidates"] == 40
    assert len({(row["point_code"], row["direction"]) for row in selected}) == 16
