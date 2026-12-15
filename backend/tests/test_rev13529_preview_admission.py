from __future__ import annotations

import pytest

from app.core.uaip import admission


def _snapshot(*, ram=8.0, cpu=15.0, free=50 * 1024**3, jobs=2):
    return {
        "summary": {"available_ram_gb": ram, "cpu_load_percent": cpu},
        "storage": {"free_bytes": free},
        "recommendations": {"max_ai_jobs": jobs},
    }


def _reset_admission():
    with admission._cv:
        admission._active = 0
        admission._preview_active = False
        admission._waiting_render = 0
        admission._render_queue.clear()
        admission._production_queue.clear()
        admission._roles.clear()
        admission._wait_roles.clear()
        admission._maintenance = False
        admission._provision_waiters = 0
        admission._shutdown.clear()
        admission._cv.notify_all()


def test_preview_slot_has_separate_bounded_resource_policy(monkeypatch):
    _reset_admission()
    monkeypatch.setattr(admission, "resource_snapshot", lambda force=False: _snapshot())
    with admission.preview_slot(wait_seconds=0):
        state = admission.admission_status()
        assert state["preview_active"] is True
        assert state["active_roles"].get("preview") == 1
    assert admission.admission_status()["preview_active"] is False


def test_preview_slot_defers_with_actionable_reason_when_ram_is_critical(monkeypatch):
    _reset_admission()
    monkeypatch.setattr(admission, "resource_snapshot", lambda force=False: _snapshot(ram=0.8))
    with pytest.raises(admission.AdmissionDeferred, match="RAM tersedia"):
        with admission.preview_slot(wait_seconds=0):
            pytest.fail("Preview must not run below the safety floor")
    assert admission.admission_status()["preview_active"] is False


def test_preview_slot_defers_when_disk_is_critically_low(monkeypatch):
    _reset_admission()
    monkeypatch.setattr(admission, "resource_snapshot", lambda force=False: _snapshot(free=100 * 1024**2))
    with pytest.raises(admission.AdmissionDeferred, match="ruang disk"):
        with admission.preview_slot(wait_seconds=0):
            pytest.fail("Preview must not run with critically low disk space")


def test_preview_does_not_jump_ahead_of_waiting_production(monkeypatch):
    _reset_admission()
    monkeypatch.setattr(admission, "resource_snapshot", lambda force=False: _snapshot())
    with admission._cv:
        admission._waiting_high = 1
    with pytest.raises(admission.AdmissionDeferred, match="slot aman"):
        with admission.preview_slot(wait_seconds=0):
            pytest.fail("Preview must not pre-empt a waiting production task")
    with admission._cv:
        admission._waiting_high = 0


def test_preview_jobs_are_dispatched_to_dedicated_executor(monkeypatch):
    from app.services import export_service

    class FakeExecutor:
        def __init__(self):
            self.submitted = 0
        def submit(self, fn):
            self.submitted += 1
            return object()

    _reset_admission()
    fake = FakeExecutor()
    monkeypatch.setattr(export_service, "_preview_executor", fake)
    monkeypatch.setattr(export_service.db, "get", lambda table, key: {"id": key, "kind": "preview", "final_video_id": 7})
    monkeypatch.setattr(export_service, "_run_job", lambda eid: None)
    export_service._ACTIVE_EXPORT_IDS.discard(99123)
    try:
        assert export_service._submit_export_job(99123, {"id": 7}) is True
        assert fake.submitted == 1
    finally:
        export_service._ACTIVE_EXPORT_IDS.discard(99123)


def test_orphaned_export_worker_is_requeued_without_deleting_source(monkeypatch):
    from app.services import export_service
    import psutil

    updates = []
    monkeypatch.setattr(export_service.db, "query", lambda sql, params=(): [{
        "id": 55, "final_video_id": 9, "kind": "preview", "worker_pid": 987654321,
        "worker_host": "test-host", "updated_at": "2026-12-02T10:00:00", "created_at": "2026-12-02T09:59:00"
    }])
    monkeypatch.setattr(export_service.db, "update", lambda table, row_id, values: updates.append((table, row_id, values)))
    monkeypatch.setattr(export_service.db, "now_iso", lambda: "2026-12-02T12:00:00")
    monkeypatch.setattr(export_service.socket, "gethostname", lambda: "test-host")
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: False)
    assert export_service.recover_orphaned_exports() == 1
    assert updates[0][0:2] == ("export_jobs", 55)
    assert updates[0][2]["status"] == "queued"
    assert updates[0][2]["stage"] == "recovered_after_worker_exit"
    assert updates[0][2]["worker_pid"] is None


def test_unhandled_dispatch_exception_is_persisted_as_retry_reason(monkeypatch):
    from app.services import export_service

    class ImmediateExecutor:
        def submit(self, fn):
            fn()
            return object()

    updates = []
    job = {"id": 99124, "kind": "preview", "final_video_id": 7, "dispatch_failures": 0}
    monkeypatch.setattr(export_service, "_preview_executor", ImmediateExecutor())
    monkeypatch.setattr(export_service.db, "get", lambda table, key: job)
    monkeypatch.setattr(export_service.db, "update", lambda table, row_id, values: updates.append(values))
    monkeypatch.setattr(export_service.db, "now_iso", lambda: "2026-12-02T12:00:00")
    monkeypatch.setattr(export_service.db, "close_thread_conn", lambda: None)
    monkeypatch.setattr(export_service, "_run_job", lambda _eid: (_ for _ in ()).throw(RuntimeError("simulated dispatch failure")))
    export_service._ACTIVE_EXPORT_IDS.discard(99124)
    try:
        assert export_service._submit_export_job(99124, {"id": 7}) is True
        assert updates[-1]["status"] == "queued"
        assert updates[-1]["stage"] == "dispatch_retry"
        assert updates[-1]["dispatch_failures"] == 1
        assert "simulated dispatch failure" in updates[-1]["error"]
    finally:
        export_service._ACTIVE_EXPORT_IDS.discard(99124)


def test_executor_submit_failure_is_persisted_and_retried(monkeypatch):
    from app.services import export_service

    class ClosedExecutor:
        def submit(self, _fn):
            raise RuntimeError("executor closed")

    updates = []
    job = {"id": 99125, "kind": "preview", "final_video_id": 7, "dispatch_failures": 0}
    monkeypatch.setattr(export_service, "_preview_executor", ClosedExecutor())
    monkeypatch.setattr(export_service.db, "get", lambda table, key: job)
    monkeypatch.setattr(export_service.db, "update", lambda table, row_id, values: updates.append(values))
    monkeypatch.setattr(export_service.db, "now_iso", lambda: "2026-12-02T12:00:00")
    export_service._ACTIVE_EXPORT_IDS.discard(99125)
    try:
        assert export_service._submit_export_job(99125, {"id": 7}) is False
        assert updates[-1]["stage"] == "dispatch_retry"
        assert updates[-1]["dispatch_failures"] == 1
        assert "executor closed" in updates[-1]["error"]
    finally:
        export_service._ACTIVE_EXPORT_IDS.discard(99125)
