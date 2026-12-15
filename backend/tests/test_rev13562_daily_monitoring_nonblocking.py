from __future__ import annotations


def test_daily_date_projection_uses_cached_postgres_dates(monkeypatch):
    from app.services import daily_monitoring, strategy_postgres

    monkeypatch.setattr(daily_monitoring.db, "query", lambda *_a, **_k: [
        {"event_day": "2026-12-06"}, {"event_day": "2026-12-05"},
    ])
    monkeypatch.setattr(strategy_postgres, "cached_event_dates", lambda limit=5000: ["2026-12-04"])
    monkeypatch.setattr(strategy_postgres, "available_event_dates",
                        lambda **_k: (_ for _ in ()).throw(AssertionError("synchronous PostgreSQL call is forbidden")))

    dates = daily_monitoring._available_event_dates(limit=20)
    assert dates[:3] == ["2026-12-07", "2026-12-06", "2026-12-05"] or "2026-12-04" in dates
    assert "2026-12-04" in dates


def test_cached_strategy_dates_read_local_mirror_without_postgres(monkeypatch):
    import time
    from app.services import strategy_postgres as strategy

    monkeypatch.setattr(strategy,"_EVENT_DATE_CACHE",[])
    monkeypatch.setattr(strategy,"_EVENT_DATE_CACHE_AT",0.0)
    monkeypatch.setattr(strategy.db,"query",lambda *_args:[{"event_date":"2026-12-08"},{"event_date":"2026-12-07"}])
    monkeypatch.setattr(strategy,"_connect",lambda *_args:(_ for _ in ()).throw(AssertionError("remote PostgreSQL must not be opened")))
    started=time.monotonic()
    assert strategy.cached_event_dates()==["2026-12-08","2026-12-07"]
    assert time.monotonic()-started<0.2


def test_daily_snapshot_cold_cache_returns_immediately_and_deduplicates_refresh(monkeypatch, tmp_path):
    import threading
    import time
    from app.services import daily_monitoring as dm

    with dm._DAILY_PROJECTION_LOCK:
        dm._DAILY_PROJECTION_CACHE.clear()
        dm._DAILY_PROJECTION_REFRESHING.clear()
        dm._DAILY_PROJECTION_ACTIVE_KEY = None
        dm._DAILY_PROJECTION_RETRY_AFTER.clear()
    monkeypatch.setattr(dm.paths, "data", tmp_path)
    monkeypatch.setattr(dm, "config", lambda: {"timezone": "Asia/Jakarta"})
    monkeypatch.setattr(dm, "lookup", lambda _cfg: (["Simpul A", "Simpul B"], {}))
    monkeypatch.setattr(dm, "_has_day_activity", lambda *_args: True)
    gate = threading.Event()
    calls = []

    def slow_daily(year, month, day, node=None):
        calls.append((year, month, day, node))
        gate.wait(2)
        return {"year": year, "month": month, "selected_date": f"{year:04d}-{month:02d}-{day:02d}",
                "nodes": ["Simpul A", "Simpul B"], "rows": [], "period_summary": {"batch_rows": 2}}

    monkeypatch.setattr(dm, "_daily_selected_projection", slow_daily)
    monkeypatch.setattr(dm, "_schedule_period_summary_refresh", lambda *_args: False)
    started = time.monotonic()
    first = dm.daily_snapshot(2026, 12, 7)
    elapsed = time.monotonic() - started
    second = dm.daily_snapshot(2026, 12, 7)

    assert elapsed < 0.2
    assert first["snapshot_status"] == "warming"
    assert first["period_summary"] is None
    assert all(slot["status"] == "empty" for row in first["rows"] for slot in row["slots"])
    assert second["snapshot_status"] == "warming"
    assert len(calls) == 1

    gate.set()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        ready = dm.daily_snapshot(2026, 12, 7)
        if ready.get("snapshot_status") == "ready":
            break
        time.sleep(0.02)
    assert ready["snapshot_status"] == "ready"
    assert ready["period_summary"]["batch_rows"] == 2


def test_daily_snapshot_refresh_failure_preserves_last_successful_projection(monkeypatch, tmp_path):
    import time
    from app.services import daily_monitoring as dm

    with dm._DAILY_PROJECTION_LOCK:
        dm._DAILY_PROJECTION_CACHE.clear()
        dm._DAILY_PROJECTION_REFRESHING.clear()
        dm._DAILY_PROJECTION_ACTIVE_KEY = None
        dm._DAILY_PROJECTION_RETRY_AFTER.clear()
    monkeypatch.setattr(dm.paths, "data", tmp_path)
    key = (2026, 12, 7, "*")
    last_good = {
        "year": 2026, "month": 12, "selected_date": "2026-12-07",
        "nodes": ["Simpul A"], "rows": [{"name": "Simpul A", "date": "2026-12-07", "slots": [], "available": 3}],
        "period_summary": {"batch_rows": 92, "slot_available": 3}, "timezone": "Asia/Jakarta",
        "snapshot_status": "ready", "generated_at": "2026-12-08T00:00:00+07:00",
    }
    with dm._DAILY_PROJECTION_LOCK:
        dm._DAILY_PROJECTION_CACHE[key] = {"result": last_good, "saved_at": time.time() - 1200}

    def fail_refresh(*_args, **_kwargs):
        raise RuntimeError("temporary database busy")

    monkeypatch.setattr(dm, "_daily_selected_projection", fail_refresh)
    monkeypatch.setattr(dm, "_schedule_period_summary_refresh", lambda *_args: False)
    first = dm.daily_snapshot(2026, 12, 7)
    assert first["snapshot_status"] == "stale"
    assert first["rows"] == last_good["rows"]

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with dm._DAILY_PROJECTION_LOCK:
            active = key in dm._DAILY_PROJECTION_REFRESHING
        if not active:
            break
        time.sleep(0.01)
    retained = dm.daily_snapshot(2026, 12, 7)
    assert retained["snapshot_status"] == "stale"
    assert retained["rows"] == last_good["rows"]
    assert "temporary database busy" in retained["refresh_error"]

    with dm._DAILY_PROJECTION_LOCK:
        dm._DAILY_PROJECTION_CACHE.clear()
        dm._DAILY_PROJECTION_REFRESHING.clear()
        dm._DAILY_PROJECTION_ACTIVE_KEY = None
        dm._DAILY_PROJECTION_RETRY_AFTER.clear()



def test_daily_selected_projection_queries_only_the_selected_date(monkeypatch):
    from datetime import date
    from app.services import daily_monitoring as dm

    captured=[]
    monkeypatch.setattr(dm,"config",lambda:{"timezone":"Asia/Jakarta"})
    monkeypatch.setattr(dm,"lookup",lambda _cfg:(["Simpul A"],{}))
    monkeypatch.setattr(dm,"_records",lambda start,end,cfg,aliases: captured.append((start,end)) or ({},0,0))
    monkeypatch.setattr(dm,"_job",lambda *_args:None)
    monkeypatch.setattr(dm,"_folder",lambda *_args:__import__("pathlib").Path("/nonexistent/dvp"))
    monkeypatch.setattr(dm,"_read",lambda *_args:{})
    monkeypatch.setattr(dm,"_available_event_dates",lambda **_kwargs:["2026-12-08"])

    result=dm._daily_selected_projection(2026,12,8)
    assert captured==[(date(2026,12,8),date(2026,12,8))]
    assert len(result["rows"])==1 and len(result["rows"][0]["slots"])==24
    assert result["period_summary"] is None
    assert result["period_summary_status"]=="warming"


def test_strategy_event_dates_read_local_mirror_without_postgres(monkeypatch):
    from app.services import strategy_postgres as strategy

    monkeypatch.setattr(strategy,"_read",lambda:{"enabled":True})
    monkeypatch.setattr(strategy,"_source",lambda _cfg:"source-key")
    monkeypatch.setattr(strategy.db,"query",lambda sql,params: [
        {"event_date":"2026-12-08"},{"event_date":"2026-12-07"},{"event_date":"invalid"},
    ])
    monkeypatch.setattr(strategy,"_connect",lambda *_args: (_ for _ in ()).throw(AssertionError("remote PostgreSQL must not be opened")))
    values=strategy.available_event_dates(limit=10)
    assert values==["2026-12-08","2026-12-07"]


def test_daily_projection_allows_two_bounded_cold_date_refreshes(monkeypatch):
    import threading
    import time
    from app.services import daily_monitoring as dm

    gate=threading.Event()
    started=[]
    def hold(key,year,month,day,node):
        started.append(key)
        gate.wait(1)
        with dm._DAILY_PROJECTION_LOCK:
            dm._DAILY_PROJECTION_REFRESHING.discard(key)
            if dm._DAILY_PROJECTION_ACTIVE_KEY==key: dm._DAILY_PROJECTION_ACTIVE_KEY=None

    with dm._DAILY_PROJECTION_LOCK:
        dm._DAILY_PROJECTION_REFRESHING.clear()
        dm._DAILY_PROJECTION_ACTIVE_KEY=None
    monkeypatch.setattr(dm,"_refresh_daily_projection",hold)
    first=(2026,12,7,"*")
    second=(2026,12,8,"*")
    assert dm._schedule_daily_projection_refresh(first,2026,12,7,None)
    assert dm._schedule_daily_projection_refresh(second,2026,12,8,None)
    deadline=time.monotonic()+1
    while time.monotonic()<deadline and len(started)<2: time.sleep(.01)
    assert started == [first,second]
    with dm._DAILY_PROJECTION_LOCK:
        assert len(dm._DAILY_PROJECTION_REFRESHING) == 2
    gate.set()
    deadline=time.monotonic()+1
    while time.monotonic()<deadline:
        with dm._DAILY_PROJECTION_LOCK:
            if not dm._DAILY_PROJECTION_REFRESHING: break
        time.sleep(.01)
    assert not dm._DAILY_PROJECTION_REFRESHING
