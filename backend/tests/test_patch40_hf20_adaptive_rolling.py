from __future__ import annotations

import json
from pathlib import Path

from app.downloader.ytdlp import build_format_selector
from app.services import daily_monitoring as dm, duration_scoring, export_service, rolling_compilation, selection_service
from app.api.routes_training import _normalize_youtube_video_label


def test_duration_comparison_supports_only_adaptive_1_2_3_hour_windows():
    assert [duration_scoring._normalize_window_hours(x) for x in (1, 2, 3, 4, 0, None, "2")] == [
        1, 2, 3, 1, 1, 1, 2
    ]


def test_download_selector_never_exceeds_1080p_even_for_best_available():
    best = build_format_selector(0)
    requested = build_format_selector(1440)
    lower = build_format_selector(720)
    assert "height<=1080" in best
    assert "height<=1080" in requested
    assert "height<=720" in lower
    assert "bestvideo/best" not in best
    assert "height<=1440" not in requested


def test_camera_stutter_rejection_reasons_block_trimmer_selection():
    candidate = {
        "stability_score": 0.9,
        "features": {
            "frame_quality_audit": {"auto_cut_passed": True},
            "quality_flags": [],
            "rejection_reasons": ["unstable_camera"],
        },
    }
    assert selection_service.candidate_score(candidate) < 0


def test_camera_motion_numeric_evidence_blocks_old_rows_without_flags():
    candidate = {
        "features": {
            "frame_quality_audit": {"auto_cut_passed": True},
            "quality_flags": [],
            "rejection_reasons": [],
            "unstable_fraction": 0.35,
        },
    }
    assert selection_service.candidate_score(candidate) < 0


def test_youtube_title_becomes_normalized_source_label_not_quality_label():
    label = _normalize_youtube_video_label("  DJI\u00a0Traffic   Monitoring — 4K  ", "abc123")
    assert label == "DJI Traffic Monitoring — 4K"
    assert _normalize_youtube_video_label("", "abc123") == "Video abc123"


def test_crossfade_join_uses_video_and_audio_overlap(monkeypatch, tmp_path):
    captured = {}

    def fake_run(cmd, duration, on_progress=None, **kwargs):
        captured["cmd"] = cmd
        captured["duration"] = duration
        if on_progress:
            on_progress(1.0)
        return 0, ""

    monkeypatch.setattr(export_service, "run_ffmpeg_progress", fake_run)
    monkeypatch.setattr(export_service, "ffmpeg_exe", lambda: "ffmpeg")
    report = export_service._crossfade_concat(
        ["part_a.mp4", "part_b.mp4"], [8.0, 8.0], str(tmp_path / "final.mp4"),
        {"title": "test"}, "libx264", {"export_crf": 18, "export_preset": "veryfast"}, 30.0,
    )
    graph = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
    assert "xfade=transition=fade" in graph
    assert "acrossfade=" in graph
    assert report["video_overlap_used"] is True
    assert report["audio_crossfade_used"] is True
    assert report["joins"] == 1
    assert report["duration_seconds"] < 16.0


def test_rolling_compilation_policy_is_bounded_and_defaults_to_twenty_days():
    cfg = rolling_compilation.policy()
    assert cfg["days"] == 20
    assert cfg["max_duration_seconds"] == 1800
    assert cfg["resolution"] == 1080
    assert cfg["minimum_observed_days"] >= 1


def test_external_dataset_catalogue_does_not_auto_activate_production():
    catalog_path = Path(__file__).resolve().parents[1] / "app" / "core" / "uaip" / "dataset_catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    ids = {row["dataset_id"] for row in catalog}
    assert {"songdo_vision_2026_v2", "au_air_ccby4", "mobdrone_ccby", "m3ot_ccby4"} <= ids
    assert selection_service is not None
    assert all(row.get("metadata", {}).get("production_eligible") is not True
               for row in catalog if row["dataset_id"] != "coco")
    coco = next(row for row in catalog if row["dataset_id"] == "coco")
    assert coco.get("metadata", {}).get("automatic_download") is False
    assert coco.get("status") == "manual_optional"


def test_rolling_plan_uses_saved_scores_and_skips_missing_days(monkeypatch, tmp_path):
    node = "Simpul Uji"
    days = ["2026-01-19", "2026-01-20"]
    rows = []
    groups = {}
    eligible = {}
    for index, day in enumerate(days):
        media = tmp_path / f"hour_{index}.mp4"
        media.write_bytes(b"already-qa-published-segment")
        item = {
            "id": index + 1, "filename": media.name, "path": str(media),
            "time": f"{day}T08:10:00+07:00", "identity": f"video-{index+1}",
            "qa_ready": True, "exported": True, "processing": False, "failed": False,
        }
        groups[(node, day, 8)] = {item["identity"]: item}
        eligible[(node, day, 8)] = {item["identity"]: item}
        rows.append({
            "node": node, "event_date": day, "hour": 8,
            "segment_path": str(media), "sha256": f"sha-{index}", "signature": "sig",
            "duration": 15.0, "status": "published",
        })

    monkeypatch.setattr(rolling_compilation.hourly_production, "_cached_sha", lambda path: "sha-" + Path(path).stem.split("_")[-1])
    monkeypatch.setattr(rolling_compilation.hourly_production, "_signature", lambda items, cfg: "sig")
    monkeypatch.setattr(rolling_compilation.hourly_production, "_has_multiple_unique_sources", lambda items: False)
    monkeypatch.setattr(rolling_compilation.hourly_production, "_duration", lambda path: 15.0)
    monkeypatch.setattr(rolling_compilation, "_score_video",
                        lambda video_id, cache: {"score": 0.9 - 0.1 * (video_id - 1), "candidate_count": 3, "analysis_job_id": 100 + video_id})
    group_bundle = (dm.config(), [node], groups, eligible, 0, 0)
    plan = rolling_compilation.build_plan(
        node, end_date="2026-01-20", days=3, max_duration_seconds=1800, window_hours=2,
        _rows=rows, _groups=group_bundle, _score_cache={},
    )
    assert plan["selected_count"] == 2
    assert plan["window_hours"] == 2
    assert plan["total_duration_seconds"] < 30
    assert plan["missing_days"] == ["2026-01-18"]
    assert plan["visual_reanalysis_performed"] is False
    assert plan["score_source"] == "persisted_completed_analysis_only"


def test_daily_score_reference_groups_local_hours_without_visual_reanalysis(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.database import db as database
    from app.services import monitoring_dashboard

    day = datetime.now(ZoneInfo("Asia/Jakarta")).date().isoformat()
    source = {"id": 5, "project_id": 1, "location_group_id": 1, "location_name": "Node A",
              "event_date": day, "event_time": "08:30:00", "path": "/tmp/source5.mp4",
              "source_meta_json": "{}", "metadata_json": "{}"}
    project = {"name": "Node A", "location_name": "Node A"}
    group = {"event_date": day, "event_time": "08:30:00"}
    sibling_rows = []
    for index, hour in enumerate(range(0, 16, 2), start=1):
        sibling_rows.append({
            "id": index, "path": f"/tmp/source{index}.mp4", "location_name": "Node A",
            "filename": f"source{index}.mp4", "source_meta_json": "{}", "metadata_json": "{}",
            "event_date": day, "event_time": f"{hour:02d}:30:00",
            "group_event_date": day, "group_event_time": f"{hour:02d}:30:00",
            "project_name": "Node A", "project_location": "Node A",
        })
    jobs = [{"id": 100 + index, "video_id": index, "status": "done",
             "started_at": "2026-12-13T00:00:00", "finished_at": "2026-12-13T00:01:00"}
            for index in range(1, 9)]
    candidates = [{"id": index, "video_id": index, "analysis_job_id": 100 + index}
                  for index in range(1, 9)]

    def fake_get(table, ident):
        if table == "source_videos": return source
        if table == "projects": return project
        if table == "location_groups": return group
        return None

    def fake_query(sql, params=()):
        if "FROM source_videos v" in sql: return sibling_rows
        if "FROM analysis_jobs" in sql: return jobs
        if "FROM candidate_segments" in sql: return candidates
        return []

    monkeypatch.setattr(database, "get", fake_get)
    monkeypatch.setattr(database, "query", fake_query)
    monkeypatch.setattr(duration_scoring, "_candidate_mean", lambda rows: (0.8, 3))
    monkeypatch.setattr(duration_scoring, "_configured_window_hours", lambda: 2)
    monkeypatch.setattr(monitoring_dashboard, "config", lambda: {"timezone": "Asia/Jakarta"})
    monkeypatch.setattr(monitoring_dashboard, "registered_nodes_for_values",
                        lambda *args, **kwargs: ["Node A"])
    monkeypatch.setattr(monitoring_dashboard, "canonical_node_key",
                        lambda value, cfg=None: str(value or "").casefold())

    result = duration_scoring.daily_hour_reference(5)
    assert result["window_hours"] == 2
    assert result["available"] is True
    assert result["observed_other_windows"] >= 3
    assert result["visual_reanalysis_performed"] is False
    assert result["hourly_coverage"]["missing_windows_are_not_zero_scores"] is True
    assert all("window_start_hour" in row for row in result["windows"])


def test_hourly_master_uses_saved_adaptive_export_duration_when_available():
    from app.services.hourly_production import _adaptive_seconds
    cfg = {"seconds_per_hour": 15, "adaptive_duration": True}
    assert _adaptive_seconds([{"exported": True, "exported_duration": 35}], cfg) == 35
    assert _adaptive_seconds([{"exported": True, "exported_duration": 62}], cfg) == 60
    assert _adaptive_seconds([{"exported": False, "exported_duration": 50}], cfg) == 15


def test_final_duration_choices_start_at_fifteen_seconds():
    from app.core.config import FINAL_DURATIONS
    assert FINAL_DURATIONS == (15, 20, 25, 30, 35, 40, 45, 50, 55, 60)
