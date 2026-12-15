from app.services.ai_service import _summarize_frame_quality_audit


def _rows(n=100):
    return [{
        "time": i * 0.1, "sharpness": 100.0, "tenengrad": 120.0,
        "frame_hash": f"frame-{i}", "perceptual_hash": i * 3,
        "edge_density": 0.02, "brightness": 0.5, "contrast": 0.2,
        "black_pixel_fraction": 0.0, "white_pixel_fraction": 0.0,
        "timestamp_gap": False,
    } for i in range(n)]


def test_any_blurred_frame_requires_temporal_trim_not_tolerance():
    rows = _rows()
    rows[45]["sharpness"] = 1.0
    rows[45]["tenengrad"] = 1.0
    result = _summarize_frame_quality_audit(rows, 100, 25.0)
    assert result["blurred_frame_count"] == 1
    assert result["status"] == "repaired_by_temporal_trim"
    assert result["auto_cut_passed"] is True
    assert result["blur_glitch_hard_reject"] is True
    assert all(not (x["start"] <= 4.5 < x["end"]) for x in result["clean_intervals"])


def test_any_glitch_requires_temporal_trim_not_tolerance():
    rows = _rows(100)
    for i, value in enumerate([7, 7, 7, (1 << 64) - 1, 7, 7, 7, 7]):
        rows[i]["perceptual_hash"] = value
    result = _summarize_frame_quality_audit(rows, 100, 25.0)
    assert result["glitch_frame_count"] == 1
    assert result["status"] == "repaired_by_temporal_trim"
    assert result["auto_cut_passed"] is True


def test_blur_cannot_enter_last_resort_fallback():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "app/services/ai_service.py").read_text(encoding="utf-8")
    assert 'int(audit.get("blurred_frame_count") or 0) == 0' in source
    assert 'int(audit.get("glitch_frame_count") or 0) == 0' in source


def test_node_name_is_parsed_from_video_title_not_channel_or_description():
    from app.services.monitoring_intelligence import normalize_monitoring_title
    result = normalize_monitoring_title(
        "Pel. Ketapang | Jumat, 27 November 2026 | 08:30 WIB | Ramai Lancar",
        description="Pelabuhan Merak monitoring", channel_title="Channel Pantauan Merak")
    assert result["node_name"] == "Pelabuhan Ketapang"
    assert "Merak" not in result["node_name"]


def test_node_prefix_abbreviations_are_normalized_from_title():
    from app.services.monitoring_intelligence import normalize_monitoring_title
    cases = {
        "Sta. Gambir | 27 November 2026 | 09:00 WIB": "Stasiun Gambir",
        "Jl. Sudirman | 27 November 2026 | 09:00 WIB": "Jalan Sudirman",
        "RA. KM 57 | 27 November 2026 | 09:00 WIB": "Rest Area KM 57",
    }
    for title, expected in cases.items():
        result = normalize_monitoring_title(title, channel_title="Uploader Name")
        assert result["node_name"] == expected


def test_editorial_auto_pick_does_not_reintroduce_excluded_blur_glitch_window():
    from app.services.editorial_pipeline import _auto_pick_candidates

    candidate_a = {
        "candidate_id": 1, "start": 0.0, "end": 4.0,
        "quality_score": 0.9, "relevance_score": 0.8, "stability_score": 0.9,
        "sharpness_score": 0.9, "recommended_duration": 4.0,
        "features": {
            "eligible": True, "auto_select_eligible": True,
            "quality_excluded_intervals": [[4.0, 5.0]],
            "frame_quality_audit": {
                "auto_cut_passed": True, "blurred_frame_count": 1,
                "glitch_frame_count": 0, "selected_clean_interval": [0.0, 4.0],
            },
        },
    }
    candidate_b = {
        "candidate_id": 2, "start": 3.0, "end": 10.0,
        "quality_score": 0.8, "relevance_score": 0.8, "stability_score": 0.8,
        "sharpness_score": 0.8, "recommended_duration": 7.0,
        "features": {
            "eligible": True, "auto_select_eligible": True,
            "frame_quality_audit": {"auto_cut_passed": True, "blurred_frame_count": 0, "glitch_frame_count": 0},
        },
    }
    selected, _ = _auto_pick_candidates([candidate_a, candidate_b], 10.0)
    assert selected
    for item, _duration in selected:
        assert not (float(item["start"]) < 5.15 and float(item["end"]) > 3.85)


def test_uniformly_blurred_candidate_is_rejected_when_no_clean_window_exists():
    rows = _rows(100)
    for row in rows:
        row["sharpness"] = 1.0
        row["tenengrad"] = 1.0
    result = _summarize_frame_quality_audit(rows, 100, 25.0)
    assert result["blurred_frame_count"] == 100
    assert result["status"] == "rejected"
    assert result["auto_cut_passed"] is False
    assert result["clean_intervals"] == []


def test_youtube_event_name_never_falls_back_to_channel_or_generic_source_label():
    from app.api.routes_sources import _youtube_event_fields
    result = _youtube_event_fields(
        {"title": "Pel. Ketapang | Jumat, 27 November 2026 | 08:30 WIB",
         "channel_title": "Channel Pantauan Merak"},
        {"location_label": "Channel Pantauan Merak", "node_keywords": []},
    )
    assert result["location"] == "Pelabuhan Ketapang"
    assert "Merak" not in result["location"]
