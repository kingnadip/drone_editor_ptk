from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.services import daily_monitoring as daily


def _item(video_id, *, path=None, processing=False, failed=False):
    return {
        "id": video_id, "filename": f"video-{video_id}.mp4", "path": path,
        "exported": False, "processing": processing, "failed": failed,
        "time": "2026-12-07T10:00:00+07:00", "qa_ready": False,
    }


def _patch_projection(monkeypatch, tmp_path, names, groups, today):
    monkeypatch.setattr(daily, "config", lambda: {"timezone": "Asia/Jakarta"})
    monkeypatch.setattr(daily, "lookup", lambda _cfg: (names, {}))
    monkeypatch.setattr(daily, "_records", lambda *_args: (groups, 0, 0))
    monkeypatch.setattr(daily, "_job", lambda *_args: None)
    monkeypatch.setattr(daily, "_folder", lambda *_args: tmp_path)
    monkeypatch.setattr(daily, "_read", lambda *_args: {})
    monkeypatch.setattr(daily, "_available_event_dates", lambda **_kwargs: [today.isoformat()])
    monkeypatch.setattr(daily, "_period_master_counts", lambda *_args: {
        "master_available": 0, "master_complete": 0, "master_partial": 0,
    })


def test_period_summary_separates_selected_day_rows_from_month_metrics(monkeypatch, tmp_path):
    today = datetime.now(ZoneInfo("Asia/Jakarta")).date()
    names = ["Simpul A", "Simpul B"]
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)
    groups = {
        (names[0], yesterday.isoformat(), 9): {"a": _item(1, path="/local/a.mp4")},
        (names[1], today.isoformat(), 10): {"b": _item(2, processing=True)},
        (names[0], tomorrow.isoformat(), 11): {"c": _item(3, processing=True)},
    }
    _patch_projection(monkeypatch, tmp_path, names, groups, today)
    reports = {
        daily.key_for_node(names[0]): {"reported_total": 2, "reported_future_total": 1},
        daily.key_for_node(names[1]): {"reported_total": 2, "reported_future_total": 0},
    }
    monkeypatch.setattr(daily, "_period_report_counts", lambda *_args: reports)

    result = daily.daily(today.year, today.month, today.day)
    days = daily.calendar.monthrange(today.year, today.month)[1]
    future_days = days - today.day

    assert len(result["rows"]) == 2
    assert {row["date"] for row in result["rows"]} == {today.isoformat()}
    assert result["period_summary"]["batch_rows"] == 2 * days
    assert result["period_summary"]["slot_available"] == 1
    assert result["period_summary"]["slot_processing"] == 3  # local current + local future + one PG/report-only
    assert result["period_summary"]["slot_missing"] == (today.day * 24 * 2) - 3
    assert result["period_summary"]["slot_future"] == (future_days * 24 * 2) - 1
    assert result["period_summary"]["master_available"] == 0


def test_daily_api_projection_keeps_one_row_per_node_for_a_selected_date(monkeypatch, tmp_path):
    today = datetime.now(ZoneInfo("Asia/Jakarta")).date()
    names = ["Simpul A", "Simpul B"]
    groups = {}
    _patch_projection(monkeypatch, tmp_path, names, groups, today)
    monkeypatch.setattr(daily, "_period_report_counts", lambda *_args: {})

    result = daily.daily(today.year, today.month, today.day)
    assert len(result["rows"]) == len(names)
    assert all(row["date"] == today.isoformat() for row in result["rows"])
    assert all(len(row["slots"]) == 24 for row in result["rows"])
    assert result["period_summary"]["batch_rows"] == len(names) * daily.calendar.monthrange(today.year, today.month)[1]


def test_available_dates_merges_postgres_without_making_it_mandatory(monkeypatch):
    from app.services import strategy_postgres

    monkeypatch.setattr(daily.db, "query", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(strategy_postgres, "cached_event_dates", lambda limit=5000: ["2026-12-01", "2026-12-07"])
    values = daily._available_event_dates()
    assert "2026-12-01" in values
    assert "2026-12-07" in values


def test_december_2026_92_node_empty_period_matches_expected_calendar_totals(monkeypatch):
    from datetime import date

    names = [f"Simpul {index:02d}" for index in range(92)]
    monkeypatch.setattr(daily, "_period_report_counts", lambda *_args: {})
    monkeypatch.setattr(daily, "_period_master_counts", lambda *_args: {
        "master_available": 0, "master_complete": 0, "master_partial": 0,
    })
    summary = daily._period_summary(2026, 12, names, {}, 0, 0, date(2026, 12, 7))
    assert summary["batch_rows"] == 2852
    assert summary["slot_missing"] == 15456
    assert summary["slot_future"] == 52992
    assert summary["slot_available"] == 0


def test_daily_api_defaults_to_today_and_month_only_still_selects_one_day(monkeypatch):
    from app.api import routes_uaip_operations as routes
    from app.services import monitoring_dashboard

    today = datetime.now(ZoneInfo("Asia/Jakarta")).date()
    captured = []
    monkeypatch.setattr(monitoring_dashboard, "config", lambda: {"timezone": "Asia/Jakarta"})
    monkeypatch.setattr(daily, "daily_snapshot", lambda year, month, day, node=None: captured.append((year, month, day, node)) or {"ok": True})

    assert routes.daily_monitoring() == {"ok": True}
    assert captured[-1] == (today.year, today.month, today.day, None)
    assert routes.daily_monitoring(year=today.year, month=today.month) == {"ok": True}
    assert captured[-1] == (today.year, today.month, today.day, None)
    assert routes.daily_monitoring(year=2025, month=12) == {"ok": True}
    assert captured[-1] == (2025, 12, 1, None)
