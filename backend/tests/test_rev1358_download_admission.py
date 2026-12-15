import threading
import time

import pytest

from app.core.uaip import download_admission as gate


def _resource_snapshot(limit=1):
    return {
        "summary": {"available_ram_gb": 8.0, "cpu_load_percent": 15.0},
        "storage": {"free_bytes": 80 * 1024 ** 3},
        "recommendations": {"max_concurrent_downloads": limit},
    }


def test_global_download_slots_cap_cross_queue_concurrency(monkeypatch):
    monkeypatch.setattr(gate, "resource_snapshot", lambda: _resource_snapshot(1))
    gate.reset_shutdown()
    active = 0
    peak = 0
    lock = threading.Lock()
    barrier = threading.Barrier(3)

    def worker(role):
        nonlocal active, peak
        barrier.wait()
        with gate.slot(role=role):
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.12)
            with lock:
                active -= 1

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("batch_download", "source_manager")]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=3)
    assert all(not thread.is_alive() for thread in threads)
    assert peak == 1
    assert gate.status()["active"] == 0


def test_waiting_download_can_be_cancelled(monkeypatch):
    monkeypatch.setattr(gate, "resource_snapshot", lambda: _resource_snapshot(1))
    gate.reset_shutdown()
    entered = threading.Event()
    release = threading.Event()
    cancel = threading.Event()
    outcome = []

    def holder():
        with gate.slot(role="holder"):
            entered.set()
            release.wait(2)

    def waiter():
        try:
            with gate.slot(stop_event=cancel, role="cancelled_waiter"):
                outcome.append("entered")
        except gate.DownloadAdmissionStopped:
            outcome.append("cancelled")

    first = threading.Thread(target=holder)
    first.start()
    assert entered.wait(2)
    second = threading.Thread(target=waiter)
    second.start()
    time.sleep(0.1)
    cancel.set()
    second.join(timeout=2)
    release.set()
    first.join(timeout=2)
    assert outcome == ["cancelled"]
    assert gate.status()["active"] == 0


def test_background_priority_uses_event_date_and_fails_safe_on_unknown(monkeypatch):
    from app.core.uaip import admission
    monkeypatch.setattr(admission, "today_event_date", lambda: "2026-12-01")
    assert admission.event_priority("2026-12-01") == "production"
    assert admission.event_priority("2025-12-01") == "background"
    assert admission.event_priority(None) == "production"


def test_historical_batch_can_exclude_its_own_claim_from_production_gate(monkeypatch):
    from app.core.uaip import admission
    monkeypatch.setattr(admission, "capacity", lambda: 1)
    monkeypatch.setattr(admission, "production_pending", lambda exclude_item_id=None: exclude_item_id is None)
    with admission.slot(priority="background", role="history_test", defer_if_production=True, ignore_item_id=77):
        assert True
    with pytest.raises(admission.AdmissionDeferred):
        with admission.slot(priority="background", role="history_test", defer_if_production=True):
            pass
