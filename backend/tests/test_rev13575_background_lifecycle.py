from __future__ import annotations
from datetime import date
from pathlib import Path
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_bootstrap_contains_only_schema_critical_work():
    source = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    bootstrap = source[source.index("def bootstrap()") : source.index("# Non-critical initialization")]
    assert "storage_integrity.preflight" in bootstrap
    assert "db.init_db()" in bootstrap
    for expensive in ("ensure_persistent_node_registry", "synchronize_catalog", "normalize_existing_project_names", "recover_on_startup", "hardware_service.detect"):
        assert expensive not in bootstrap
    assert "monitoring_ui_auto_refresh" in source and "strategy_postgres" in source


def test_calendar_bounds_are_enforced_in_all_snapshot_services():
    from app.core.calendar_bounds import validate_calendar_date
    from app.services.daily_monitoring import _period
    from app.services.monitoring_dashboard import dashboard
    from app.services.monitoring_ui_snapshot import snapshot

    assert _period(2000, 1, 1) == (date(2000, 1, 1), date(2000, 1, 1))
    assert _period(2050, 12, 31) == (date(2050, 12, 31), date(2050, 12, 31))
    assert validate_calendar_date("2026-12-11") == date(2026, 12, 11)
    for year in (1999, 2051):
        with pytest.raises(ValueError):
            _period(year, 1, 1)
        with pytest.raises(ValueError):
            dashboard(year=year)
    with pytest.raises(ValueError):
        dashboard(day="2051-01-01")
    with pytest.raises(ValueError):
        snapshot("1999-12-31")
    with pytest.raises(ValueError):
        snapshot("2051-01-01")


def test_api_models_reject_dates_outside_server_range():
    from datetime import date
    from pydantic import ValidationError
    from app.api.routes_uaip_operations import DailyRenderBody, InstitutionalOptions, ComparisonBody, BriefingSource

    assert DailyRenderBody(node="A", date="2000-01-01").date == "2000-01-01"
    with pytest.raises(ValidationError):
        DailyRenderBody(node="A", date="2051-01-01")
    with pytest.raises(ValidationError):
        InstitutionalOptions(reference_date=date(1999, 12, 31))
    with pytest.raises(ValidationError):
        ComparisonBody(node="A", date="2026-01-01", other_node="B", other_date=date(2051, 1, 1))
    with pytest.raises(ValidationError):
        BriefingSource(node="A", date=date(1999, 1, 1), hour=1)


def test_ai_worker_start_schedules_library_discovery_in_background(monkeypatch):
    from app.services import ai_analysis_queue as queue

    class FakeThread:
        def __init__(self, *args, **kwargs):
            self.args, self.kwargs, self.started = args, kwargs, False
        def start(self): self.started = True
        def is_alive(self): return self.started

    monkeypatch.setattr(queue.threading, "Thread", FakeThread)
    monkeypatch.setattr(queue, "_THREADS", [])
    monkeypatch.setattr(queue, "_THREAD", None)
    monkeypatch.setattr(queue, "_state", lambda: {"items": {}})
    monkeypatch.setattr(queue, "_reports", lambda: {})
    monkeypatch.setattr(queue, "_save_state", lambda _state: None)
    monkeypatch.setattr(queue, "_worker_count", lambda: 1)
    monkeypatch.setattr(queue, "_detector_ready_cached", lambda: False)
    monkeypatch.setattr(queue, "discover_library", lambda: (_ for _ in ()).throw(AssertionError("sync discovery must not run")))
    monkeypatch.setattr(queue, "request_discovery", lambda: {"accepted": True, "state": "scheduled"})
    result = queue.start_worker()
    assert result["started"] is True
    assert result["worker_count"] == 1
    assert result["discovery"]["accepted"] is True
    queue._THREADS = []
    queue._THREAD = None
    queue._STOP.set()


def test_strategy_source_and_downloader_date_inputs_share_server_bounds():
    from fastapi import HTTPException
    from app.api.routes_sources import _parse_api_date, YouTubeSourceBody
    from app.services.strategy_postgres import _validate, StrategyConfigError
    from app.downloader.router import EntryIn, BatchCreate
    from pydantic import ValidationError

    assert _parse_api_date("2000-01-01") is not None
    with pytest.raises(HTTPException):
        _parse_api_date("1999-12-31")
    with pytest.raises(ValidationError):
        YouTubeSourceBody(source_url="https://www.youtube.com/@sample", date_from="2051-01-01")
    with pytest.raises(StrategyConfigError) as exc:
        _validate({"date_from": "1999-12-31", "date_to": "2000-01-01"})
    assert exc.value.code == "invalid_dates"
    with pytest.raises(ValidationError):
        EntryIn(date="2051-01-01")
    with pytest.raises(ValidationError):
        BatchCreate(entries=[{"date": "2026-01-01"}], output_dir="C:/DVP", report_date="2051-01-01")


def test_monitoring_ui_backend_refresh_worker_starts_and_stops(monkeypatch):
    from app.services import monitoring_ui_snapshot as snapshot_service
    from app.services import process_control
    import threading

    refreshed = threading.Event()
    monkeypatch.setattr(snapshot_service, "snapshot", lambda _day=None: refreshed.set() or {"snapshot_status": "warming"})
    monkeypatch.setattr(process_control, "is_paused", lambda: False)
    monkeypatch.setattr(process_control, "is_stopping", lambda: False)
    monkeypatch.setattr(snapshot_service, "_AUTO_REFRESH_INTERVAL", 0.05)
    snapshot_service.stop_worker(wait=True)
    result = snapshot_service.start_worker()
    try:
        assert result["worker_running"] is True
        assert refreshed.wait(1.0)
    finally:
        stopped = snapshot_service.stop_worker(wait=True)
    assert stopped["worker_running"] is False


def test_windows_unlock_watcher_uses_dotnet_with_wmi_fallback():
    managed = (ROOT / "scripts/ops/run_managed.ps1").read_text(encoding="utf-8")
    installer = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "Microsoft.Win32.SystemEvents" in managed
    assert "SessionSwitchReason]::SessionUnlock" in managed
    assert "Win32_SessionChangeEvent" in managed  # compatibility fallback only
    assert "remove_SessionSwitch" in managed
    assert "SessionUnlock" in installer


def test_strategy_and_ai_background_work_are_bounded():
    from app.services import strategy_postgres
    assert strategy_postgres.MAX_PAGES_PER_SYNC == 2
    source = (ROOT / "backend/app/services/strategy_postgres.py").read_text(encoding="utf-8")
    assert "connect_timeout=5" in source
    assert "statement_timeout=8000" in source
    assert "lock_timeout=2000" in source
    runner = (ROOT / "scripts/ops/run_backend_managed.ps1").read_text(encoding="utf-8-sig")
    startup = (ROOT / "scripts/ops/startup.py").read_text(encoding="utf-8")
    assert "DRONE_VIDEO_ANALYSIS_WORKERS = '3'" in runner
    assert 'DRONE_VIDEO_ANALYSIS_WORKERS", "3"' in startup
