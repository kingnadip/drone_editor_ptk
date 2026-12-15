from app.core.uaip import admission
from app.services import export_service


def test_history_exports_use_separate_executor(monkeypatch):
    monkeypatch.setattr(admission, "today_event_date", lambda: "2026-12-01")
    assert export_service._executor_for_final({"event_date": "2026-12-01"}) is export_service._executor
    assert export_service._executor_for_final({"event_date": "2025-12-01"}) is export_service._history_executor
    # Missing event dates are conservative: they stay in the production lane.
    assert export_service._executor_for_final({}) is export_service._executor
