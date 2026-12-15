from __future__ import annotations


def test_daily_monitoring_empty_day_is_ready_and_keeps_all_registered_nodes(monkeypatch, tmp_path):
    from app.services import daily_monitoring as dm

    with dm._DAILY_PROJECTION_LOCK:
        dm._DAILY_PROJECTION_CACHE.clear()
        dm._DAILY_PROJECTION_REFRESHING.clear()
        dm._DAILY_PROJECTION_DIRTY_KEYS.clear()
        dm._DAILY_PROJECTION_DIRTY_REVISION.clear()
        dm._DAILY_PROJECTION_SUMMARY_DIRTY.clear()
        dm._DAILY_PROJECTION_SUMMARY_REVISION.clear()
        dm._DAILY_PROJECTION_ACTIVE_KEY = None
    monkeypatch.setattr(dm.paths, "data", tmp_path)
    monkeypatch.setattr(dm, "config", lambda: {"timezone": "Asia/Jakarta"})
    names = [f"Simpul {index:02d}" for index in range(1, 93)]
    monkeypatch.setattr(dm, "lookup", lambda _cfg: (names, {}))
    monkeypatch.setattr(dm, "_has_day_activity", lambda *_args: False)
    monkeypatch.setattr(dm, "_has_external_month_activity", lambda *_args: False)
    monkeypatch.setattr(dm, "_available_event_dates", lambda **_kwargs: (_ for _ in ()).throw(AssertionError("empty path must not scan history")))

    result = dm.daily_snapshot(2026, 12, 12)

    assert result["snapshot_status"] == "empty"
    assert result["empty_day"] is True
    assert result["nodes"] == names
    assert len(result["rows"]) == 92
    assert all(len(row["slots"]) == 24 for row in result["rows"])
    assert all(slot["status"] == "empty" for row in result["rows"] for slot in row["slots"])
    with dm._DAILY_PROJECTION_LOCK:
        assert not dm._DAILY_PROJECTION_REFRESHING


def test_daily_monitoring_source_event_invalidates_empty_snapshot_without_deleting_it(monkeypatch, tmp_path):
    import time
    from app.services import daily_monitoring as dm

    with dm._DAILY_PROJECTION_LOCK:
        dm._DAILY_PROJECTION_CACHE.clear()
        dm._DAILY_PROJECTION_REFRESHING.clear()
        dm._DAILY_PROJECTION_DIRTY_KEYS.clear()
        dm._DAILY_PROJECTION_DIRTY_REVISION.clear()
        dm._DAILY_PROJECTION_SUMMARY_DIRTY.clear()
        dm._DAILY_PROJECTION_SUMMARY_REVISION.clear()
        dm._DAILY_PROJECTION_ACTIVE_KEY = None
    monkeypatch.setattr(dm.paths, "data", tmp_path)
    key = (2026, 12, 12, "*")
    last = {"year": 2026, "month": 12, "selected_date": "2026-12-12", "nodes": ["Simpul 01"],
            "rows": [{"name": "Simpul 01", "date": "2026-12-12", "slots": [], "available": 0}],
            "period_summary": None, "period_summary_status": "empty", "snapshot_status": "empty", "empty_day": True}
    with dm._DAILY_PROJECTION_LOCK:
        dm._DAILY_PROJECTION_CACHE[key] = {"result": last, "saved_at": time.time()}
    monkeypatch.setattr(dm, "_has_day_activity", lambda *_args: False)
    scheduled = []
    monkeypatch.setattr(dm, "_schedule_daily_projection_refresh", lambda *args: scheduled.append(args) or True)

    invalidation = dm.invalidate_snapshot("2026-12-12", source="test_ingest")
    result = dm.daily_snapshot(2026, 12, 12)

    assert invalidation["invalidated"] is True
    assert scheduled
    assert result["rows"] == last["rows"]
    assert result["snapshot_status"] == "stale"


def test_hourly_ui_snapshot_does_not_build_dashboard_for_empty_day(monkeypatch):
    from app.services import monitoring_dashboard, monitoring_ui_snapshot as snapshot

    with snapshot._LOCK:
        snapshot._CACHE.clear()
        snapshot._INFLIGHT.clear()
        snapshot._DIRTY.clear()
        snapshot._DIRTY_REVISION.clear()
        snapshot._FAILURES.clear()
    names = [f"Simpul {index:02d}" for index in range(1, 93)]
    monkeypatch.setattr(monitoring_dashboard, "config", lambda: {"nodes": names, "timezone": "Asia/Jakarta"})
    monkeypatch.setattr(snapshot, "_has_activity", lambda _day: False)
    monkeypatch.setattr(snapshot, "dashboard", lambda _day: (_ for _ in ()).throw(AssertionError("dashboard scan must not run for empty day")))

    result = snapshot.snapshot("2026-12-12")

    assert result["snapshot_status"] == "empty"
    assert result["empty_day"] is True
    assert len(result["rows"]) == 92
    assert all(row["reported_hours"] == [0] * 24 for row in result["rows"])


def test_monitoring_event_bridge_invalidates_both_projections(monkeypatch):
    from app.services import daily_monitoring, monitoring_refresh, monitoring_ui_snapshot

    calls = []
    monkeypatch.setattr(daily_monitoring, "invalidate_snapshot", lambda day, **kwargs: calls.append(("daily", day, kwargs)))
    monkeypatch.setattr(monitoring_ui_snapshot, "invalidate", lambda day, **kwargs: calls.append(("hourly", day, kwargs)))

    result = monitoring_refresh.notify_monitoring_change("2026-12-12", node="Simpul 01", source="test_ingest")

    assert result["invalidated"] is True
    assert result["dates"] == ["2026-12-12"]
    assert [call[0] for call in calls] == ["daily", "hourly"]
    assert calls[0][2]["node"] == "Simpul 01"
    assert calls[1][2]["source"] == "test_ingest"
