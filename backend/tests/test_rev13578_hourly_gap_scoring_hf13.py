from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def test_daily_hour_reference_normalizes_offset_timestamps_to_local_day_and_excludes_gaps(monkeypatch):
    from app.services import duration_scoring
    from app.services import monitoring_dashboard as md
    from app.database import db

    sources = [
        # UTC 17:30 on Dec 11 is 00:30 WIB on Dec 12.
        {"id": 1, "location_name": "Pelabuhan Merak", "filename": "current.mp4",
         "event_date": "2026-12-11T17:30:00Z", "event_time": None,
         "source_meta_json": "{}", "metadata_json": "{}", "project_name": "Pelabuhan Merak",
         "project_location": "Pelabuhan Merak", "path": "current.mp4"},
        {"id": 2, "location_name": "Pelabuhan Merak", "filename": "h01.mp4",
         "event_date": "2026-12-12T01:20:00+07:00", "event_time": None,
         "source_meta_json": "{}", "metadata_json": "{}", "project_name": "Pelabuhan Merak",
         "project_location": "Pelabuhan Merak", "path": "h01.mp4"},
        {"id": 3, "location_name": "Pelabuhan Merak", "filename": "h02.mp4",
         "event_date": "2026-12-12T02:20:00+07:00", "event_time": None,
         "source_meta_json": "{}", "metadata_json": "{}", "project_name": "Pelabuhan Merak",
         "project_location": "Pelabuhan Merak", "path": "h02.mp4"},
        {"id": 4, "location_name": "Pelabuhan Merak", "filename": "h03.mp4",
         "event_date": "2026-12-12T03:20:00+07:00", "event_time": None,
         "source_meta_json": "{}", "metadata_json": "{}", "project_name": "Pelabuhan Merak",
         "project_location": "Pelabuhan Merak", "path": "h03.mp4"},
    ]

    monkeypatch.setattr(db, "get", lambda table, ident: (
        {"id": 1, "project_id": 10, "location_group_id": None, "location_name": "Pelabuhan Merak",
         "filename": "current.mp4", "event_date": "2026-12-11T17:30:00Z", "event_time": None,
         "source_meta_json": "{}", "metadata_json": "{}", "path": "current.mp4"}
        if table == "source_videos" else
        {"id": 10, "name": "Pelabuhan Merak", "location_name": "Pelabuhan Merak"}
        if table == "projects" else {}
    ))
    def fake_query(sql, params=()):
        if "FROM source_videos v" in sql:
            return sources
        if "FROM analysis_jobs" in sql:
            return [{"id": ident + 100, "video_id": ident, "status": "done"} for ident in (1, 2, 3, 4)]
        if "FROM candidate_segments" in sql:
            return [{"video_id": ident, "analysis_job_id": ident + 100, "score": score}
                    for ident, score in ((1, .90), (2, .80), (3, .82), (4, .78))]
        raise AssertionError(sql)
    monkeypatch.setattr(db, "query", fake_query)
    monkeypatch.setattr(md, "config", lambda: {"timezone": "Asia/Jakarta"})
    monkeypatch.setattr(md, "canonical_node_key", lambda name, cfg: str(name).casefold())
    monkeypatch.setattr(md, "registered_nodes_for_values",
                        lambda location, project_location, project_name, *args, **kwargs: [location or project_location or project_name])
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 12, 8, 0, tzinfo=tz or ZoneInfo("Asia/Jakarta"))
    monkeypatch.setattr(duration_scoring, "datetime", FixedDateTime)
    monkeypatch.setattr(duration_scoring, "_candidate_mean",
                        lambda rows: (float(rows[0]["score"]), 1) if rows else (None, 0))

    result = duration_scoring.daily_hour_reference(1)
    assert result["event_date"] == "2026-12-12"
    assert result["current_hour"] == 0
    assert result["observed_other_hours"] == 3
    coverage = result["hourly_coverage"]
    assert coverage["expected_completed_hours"] == 8
    assert coverage["scored_hours"] == 4
    assert coverage["missing_hours"] == [4, 5, 6, 7]
    assert coverage["confidence"] == "medium"
    assert coverage["missing_hours_are_not_zero_scores"] is True
    assert [item["hour"] for item in result["hours"]] == [2, 1, 3]


def test_hourly_slot_observation_persists_missing_without_fabricating_video(tmp_path, monkeypatch):
    from app.core.config import paths
    from app.services import hourly_production

    monkeypatch.setattr(paths, "database_dir", tmp_path / "database")
    monkeypatch.setattr(paths, "data", tmp_path)
    cfg = {"seconds_per_hour": 15, "resolution": "1080p"}
    first = hourly_production._record_slot_observation(
        "Pelabuhan Merak", "2026-12-11", 7, "missing_source", [],
        "Tidak ada sumber pada jam ini.", cfg)
    second = hourly_production._record_slot_observation(
        "Pelabuhan Merak", "2026-12-11", 7, "missing_source", [],
        "Tidak ada sumber pada jam ini.", cfg)
    assert first is True
    assert second is False
    with hourly_production._connect() as con:
        row = con.execute(
            "SELECT status,error,segment_path FROM hourly_segments WHERE node_key=? AND event_date=? AND hour=?",
            (hourly_production._node_key("Pelabuhan Merak"), "2026-12-11", 7),
        ).fetchone()
    assert row["status"] == "missing_source"
    assert row["segment_path"] is None
    assert "Tidak ada sumber" in row["error"]


def test_hourly_policy_migrates_old_default_five_hour_lookback_to_full_day(tmp_path, monkeypatch):
    from app.core.config import paths
    from app.services import hourly_production

    monkeypatch.setattr(paths, "data", tmp_path)
    policy_path = tmp_path / "monitoring" / "hourly_production.json"
    policy_path.parent.mkdir(parents=True)
    policy_path.write_text(json.dumps({"lookback_hours": 5}), encoding="utf-8")
    assert hourly_production.policy()["lookback_hours"] == 24


def test_recovery_page_refreshes_automatically_and_on_foreground_restore():
    root = Path(__file__).resolve().parents[2]
    recovery = (root / "frontend/offline/index.html").read_text(encoding="utf-8")
    assert "setInterval(()=>check(false),15000)" in recovery
    assert "document.addEventListener('visibilitychange',()=>{if(!document.hidden)check(true)})" in recovery
    assert "window.addEventListener('online',()=>check(true))" in recovery
    assert "300000" not in recovery


def test_ai_manager_has_one_click_non_agpl_and_does_not_hide_cli_diagnostics():
    root = Path(__file__).resolve().parents[2]
    menu = (root / "scripts/ops/ai_setup_menu.ps1").read_text(encoding="utf-8-sig")
    assert "1. Instal komponen AI non-AGPL" in menu
    assert "2. Lanjutkan/retry SEMUA komponen yang belum READY" in menu
    assert "Invoke-LocalProfile 'all_safe' $false" in menu
    assert "Invoke-LocalProfile 'all_safe' $false | Out-Null" not in menu
    cli = (root / "scripts/ops/ai_provision_cli.py").read_text(encoding="utf-8")
    assert "return provisioning.operator_profile_item_ids(profile, specs)" in cli
    assert "BAGIAN 1/4" in cli


def test_only_one_release_numbered_dronevideoplatform_launcher_remains():
    root = Path(__file__).resolve().parents[2]
    launchers = sorted(p.name for p in root.glob("DroneVideoPlatform*.bat"))
    assert launchers == ["DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat"]
    menu = (root / launchers[0]).read_text(encoding="utf-8-sig")
    assert 'call "%~dp0start.bat" /menu' in menu


def test_start_bat_owns_required_backend_and_frontend_dependency_bootstrap():
    root = Path(__file__).resolve().parents[2]
    start = (root / "start.bat").read_text(encoding="utf-8-sig")
    assert "Bootstrap dependency aplikasi terpadu" in start
    assert "Python venv + requirements" in start
    assert "Node/npm" in start
    assert "bukan prasyarat START" in start


def test_legacy_wib_suffix_event_time_has_a_safe_local_hour_fallback():
    from app.services.duration_scoring import _event_stamp

    stamp = _event_stamp("25-03-2026", "15:59 WIB", {}, "Asia/Jakarta")
    assert stamp is not None
    assert stamp.date().isoformat() == "2026-03-25"
    assert stamp.hour == 15
    assert stamp.utcoffset().total_seconds() == 7 * 3600


def test_duration_scoring_exposes_daily_coverage_and_disables_low_coverage_adjustment(monkeypatch):
    from app.services import duration_scoring

    coverage = {
        "confidence": "low", "coverage_ratio": 0.15, "expected_completed_hours": 20,
        "scored_hours": 3, "missing_hours": [4, 5], "pending_hours": [6],
        "slots": [{"hour": 0, "state": "multiple_sources"}],
    }
    monkeypatch.setattr(
        duration_scoring.selection_service, "select_segments",
        lambda *args, **kwargs: {
            "report": {"total": 15, "slots": [{}], "warnings": []},
            "segments": [{"candidate_id": 1, "allocated": 15, "direction": "outbound", "point_code": "A"}],
        },
    )
    monkeypatch.setattr(duration_scoring.selection_service, "candidate_score", lambda candidate: .9)
    result = duration_scoring.evaluate_duration_options(
        [{"id": 1}], {}, {}, "one_way", {},
        daily_reference={
            "available": True, "observed_other_hours": 4, "reference_median_score": .7,
            "current_hour": 0, "hourly_coverage": coverage,
        },
    )
    assert result["daily_coverage"] == coverage
    assert result["daily_comparison_confidence"] == "low"
    assert all(row["daily_adjustment"] == 0 for row in result["options"])
    assert result["visual_reanalysis_performed"] is False
    assert result["current_hour_multiple_sources"] is True
    assert result["eligible_for_automatic_duration"] is False
    assert result["requires_operator_review"] is True


def test_hourly_coverage_deduplicates_copied_source_rows_but_flags_multiple_unique_videos():
    from app.services.duration_scoring import _unique_source_groups

    groups = _unique_source_groups([
        {"video_id": 1, "source_identity": "youtube:abc"},
        {"video_id": 2, "source_identity": "youtube:abc"},
        {"video_id": 3, "source_identity": "youtube:xyz"},
    ])
    assert len(groups) == 2
    assert len(groups["youtube:abc"]) == 2
    assert len(groups["youtube:xyz"]) == 1


def test_ai_cli_core_profile_uses_manifest_including_rtdetr():
    from app.core.uaip import provisioning
    from scripts.ops.ai_provision_cli import _profile_ids

    specs = {str(item["item_id"]): item for item in provisioning.manifest()["items"]}
    assert "rtdetrv4_s_primary" in _profile_ids("core", specs)


def test_saved_scores_from_last_completed_job_survive_a_later_failed_retry(monkeypatch):
    from app.services import duration_scoring
    from app.services import monitoring_dashboard as md
    from app.database import db

    sources = [
        {"id": 1, "location_name": "Stasiun Bekasi", "filename": "current.mp4",
         "event_date": "2026-12-12T00:30:00+07:00", "event_time": None,
         "source_meta_json": "{}", "metadata_json": "{}", "project_name": "Stasiun Bekasi",
         "project_location": "Stasiun Bekasi", "path": "current.mp4"},
        {"id": 2, "location_name": "Stasiun Bekasi", "filename": "peer.mp4",
         "event_date": "2026-12-12T01:30:00+07:00", "event_time": None,
         "source_meta_json": "{}", "metadata_json": "{}", "project_name": "Stasiun Bekasi",
         "project_location": "Stasiun Bekasi", "path": "peer.mp4"},
    ]
    monkeypatch.setattr(db, "get", lambda table, ident: (
        {"id": 1, "project_id": 10, "location_name": "Stasiun Bekasi",
         "event_date": "2026-12-12T00:30:00+07:00", "source_meta_json": "{}", "metadata_json": "{}", "path": "current.mp4"}
        if table == "source_videos" else
        {"id": 10, "name": "Stasiun Bekasi", "location_name": "Stasiun Bekasi"}
        if table == "projects" else {}
    ))
    def fake_query(sql, params=()):
        if "FROM source_videos v" in sql:
            return sources
        if "FROM analysis_jobs" in sql:
            return [
                {"id": 202, "video_id": 2, "status": "failed"},
                {"id": 201, "video_id": 2, "status": "done"},
                {"id": 101, "video_id": 1, "status": "done"},
            ]
        if "FROM candidate_segments" in sql:
            return [
                {"video_id": 1, "analysis_job_id": 101, "score": .9},
                {"video_id": 2, "analysis_job_id": 201, "score": .8},
            ]
        raise AssertionError(sql)
    monkeypatch.setattr(db, "query", fake_query)
    monkeypatch.setattr(md, "config", lambda: {"timezone": "Asia/Jakarta"})
    monkeypatch.setattr(md, "canonical_node_key", lambda name, cfg: str(name).casefold())
    monkeypatch.setattr(md, "registered_nodes_for_values",
                        lambda location, project_location, project_name, *args, **kwargs: [location or project_location or project_name])
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 12, 3, 0, tzinfo=tz or ZoneInfo("Asia/Jakarta"))
    monkeypatch.setattr(duration_scoring, "datetime", FixedDateTime)
    monkeypatch.setattr(duration_scoring, "_candidate_mean",
                        lambda rows: (float(rows[0]["score"]), 1) if rows else (None, 0))

    result = duration_scoring.daily_hour_reference(1)
    assert result["observed_other_hours"] == 1
    assert result["hours"][0]["hour"] == 1
    assert result["hours"][0]["reference_score"] == .8
    assert result["hourly_coverage"]["slots"][1]["used_prior_completed_analysis"] is True


def test_hourly_compiler_holds_multiple_qa_sources_for_one_node_hour():
    from app.services.hourly_production import _has_multiple_unique_sources

    assert _has_multiple_unique_sources({"youtube:a": {"id": 1}}) is False
    assert _has_multiple_unique_sources({
        "youtube:a": {"id": 1}, "youtube:b": {"id": 2},
    }) is True
    assert _has_multiple_unique_sources([{"identity": "a"}, {"identity": "b"}]) is True


def test_daily_monitoring_slot_exposes_qa_ready_per_hour_for_gap_and_conflict_totals():
    from app.services.daily_monitoring import _slot_with_qa

    groups = {
        ("Pelabuhan Merak", "2026-12-12", 7): {
            "youtube:a": {"id": 1, "path": "a.mp4", "exported": True, "time": "07:10", "qa_ready": True},
            "youtube:b": {"id": 2, "path": "b.mp4", "exported": True, "time": "07:20", "qa_ready": True},
        }
    }
    slot = _slot_with_qa(groups, "Pelabuhan Merak", "2026-12-12", 7)
    assert slot["count"] == 2
    assert slot["qa_ready"] is True
    assert slot["base_status"] == "exported"
    assert slot["status"] == "multiple_sources"
    assert slot["multiple_sources"] is True


def test_daily_period_summary_counts_multi_source_conflicts_separately(monkeypatch):
    from datetime import date
    from app.services import daily_monitoring as dm

    monkeypatch.setattr(dm, "_period_report_counts", lambda year, month: {})
    monkeypatch.setattr(dm, "_period_master_counts", lambda *args: {
        "master_available": 0, "master_complete": 0, "master_partial": 0,
    })
    groups = {
        ("Pelabuhan Merak", "2026-12-01", 7): {
            "youtube:a": {"id": 1, "path": "a.mp4", "exported": True, "time": "07:10", "qa_ready": True},
            "youtube:b": {"id": 2, "path": "b.mp4", "exported": True, "time": "07:20", "qa_ready": True},
        }
    }
    summary = dm._period_summary(2026, 12, ["Pelabuhan Merak"], groups, 0, 0, date(2026, 12, 1))
    assert summary["slot_multiple_sources"] == 1
    assert summary["slot_available"] == 0
