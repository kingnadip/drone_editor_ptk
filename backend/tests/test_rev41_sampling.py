from app.services.ai_analysis_queue import duration_aware_sample_positions


def test_duration_aware_sampling_covers_one_hour_and_exceeds_120_frames():
    positions = duration_aware_sample_positions(30 * 60 * 60, 30.0, interval_seconds=15, max_samples=3000)
    assert len(positions) == 241
    assert positions[0] == 0
    assert positions[-1] == 30 * 60 * 60 - 1
    assert len(positions) > 120


def test_duration_aware_sampling_respects_cap_without_losing_last_frame():
    total_frames = 30 * 60 * 60 * 3
    positions = duration_aware_sample_positions(total_frames, 30.0, interval_seconds=5, max_samples=180)
    assert len(positions) == 180
    assert positions[0] == 0
    assert positions[-1] == total_frames - 1


def test_duration_aware_sampling_uses_all_frames_for_short_clips():
    positions = duration_aware_sample_positions(5, 25.0, interval_seconds=15, max_samples=3000)
    assert positions == [0, 1, 2, 3, 4]


def test_shared_ai_queue_requires_same_strict_source_gate_as_source_manager():
    from app.services.ai_analysis_queue import _is_eligible_transport_drone

    valid = {
        "metadata": {
            "source_manager_type": "youtube",
            "original_youtube_title": "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Padat",
            "canonical_title": "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Padat",
            "location": "Rest Area KM 57", "date": "2026-11-24", "time": "08:45",
            "metadata_screening": {
                "pipeline_eligible": True,
                "status": "title_match",
                "title_gate": {
                    "valid": True,
                    "matched_node_keyword": "Rest Area KM 57",
                    "event_date": "2026-11-24",
                    "event_time": "08.45",
                    "weekday_written": True,
                    "separator_count": 3,
                },
                "evidence": {
                    "title_only_gate": True,
                    "title_node_match": True,
                    "separator_pipe": True,
                    "weekday_written": True,
                    "title_date": "2026-11-24",
                    "title_time": "08.45",
                },
            },
        }
    }
    invalid = {"metadata": {**valid["metadata"], "metadata_screening": {"pipeline_eligible": False}}}
    assert _is_eligible_transport_drone(valid)[0] is True
    assert _is_eligible_transport_drone(invalid)[0] is False
