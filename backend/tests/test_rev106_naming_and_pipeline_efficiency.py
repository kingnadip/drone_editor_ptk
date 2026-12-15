from app.downloader.naming import standard_base_from_metadata


def test_standard_name_prefers_title_location_over_uploader_metadata():
    name = standard_base_from_metadata({
        "source_filename": "21.03_19.00_Pelabuhan Ketapang_Lancar.mp4",
        "location_name": "BPTD Jatim",
        "event_date": "2026-03-21",
        "event_time": "19:00",
        "traffic_condition": "Lancar",
    })
    assert name == "Clipped_21.03_19.00_Pelabuhan Ketapang_Normal Lancar"


def test_standard_name_uses_structured_location_when_title_has_no_node():
    name = standard_base_from_metadata({
        "source_filename": "BPTD Jatim - Laporan.mp4",
        "location": "Pelabuhan Ketapang",
        "event_date": "2026-03-21",
        "event_time": "19:00",
        "traffic": "Padat",
    })
    assert name == "Clipped_21.03_19.00_Pelabuhan Ketapang_Padat"


def test_standard_name_extracts_explicit_date_time_from_title_only():
    name = standard_base_from_metadata({
        "title": "2026-03-21_19.00_Pelabuhan Merak.mp4",
        "traffic": "Ramai",
    })
    assert name == "Clipped_21.03_19.00_Pelabuhan Merak_Ramai"


def test_workers_keep_resource_yield_delays_configurable(monkeypatch):
    from app.services import ai_analysis_queue, duplicate_scan_queue, monitoring_recognition_queue
    monkeypatch.delenv("DRONE_VIDEO_ANALYSIS_DELAY_SECONDS", raising=False)
    monkeypatch.delenv("DRONE_DUPLICATE_SCAN_DELAY_SECONDS", raising=False)
    monkeypatch.delenv("DRONE_METADATA_SCAN_DELAY_SECONDS", raising=False)
    assert ai_analysis_queue._delay() == 0
    assert duplicate_scan_queue._delay_seconds() == 1.0
    monkeypatch.setenv("DRONE_DUPLICATE_SCAN_DELAY_SECONDS", "0")
    assert duplicate_scan_queue._delay_seconds() == 0
    assert monitoring_recognition_queue._delay_seconds() == 0.5
    monkeypatch.setenv("DRONE_METADATA_SCAN_DELAY_SECONDS", "0")
    assert monitoring_recognition_queue._delay_seconds() == 0


def test_focused_pass_skips_redundant_opencv_only_review():
    from types import SimpleNamespace
    from app.services.ai_service import _focused_detection_pass
    result = _focused_detection_pass("unused.mp4", [{"start": 0, "end": 10}],
                                     SimpleNamespace(available=False), None)
    assert result["status"] == "skipped_no_detector"
    assert result["frames_reviewed"] == 0


def test_candidate_pool_is_capped_and_quality_audit_uses_adaptive_fps():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "app/services/ai_service.py").read_text(encoding="utf-8")
    assert 'min(40, int(max_candidates or 40))' in source
    assert 'source_duration >= 600 else 3.0 if source_duration >= 180 else 5.0' in source
    assert 'for sample_index, frame_index in enumerate(planned_global_frames)' in source
    assert 'adaptive_candidate_fps' in source
    assert 'max_candidates=10' in source and 'samples_per_candidate=3' in source
