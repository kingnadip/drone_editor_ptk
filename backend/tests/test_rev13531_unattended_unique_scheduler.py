from __future__ import annotations

from pathlib import Path


def _prepare(monkeypatch, tmp_path, suffix):
    from app.core.config import paths
    from app.database import db
    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / suffix))
    paths.refresh()
    db.init_db()
    now = db.now_iso()
    template = db.scalar("SELECT code FROM templates LIMIT 1")
    return paths, old_data, db, now, template


def _insert_project_batch(db, now, template, tmp_path, project_name, node, *, batch_name="Batch"):
    project_id = db.insert("projects", {
        "name": project_name, "location_name": node, "template_code": template,
        "created_at": now, "updated_at": now,
    })
    video_id = db.insert("source_videos", {
        "project_id": project_id, "filename": f"{project_name}.mp4",
        "path": str(tmp_path / f"{project_name}.mp4"), "uploaded_at": now,
        "location_name": node, "event_date": "2026-12-03", "event_time": "08:00",
    })
    batch_id = db.insert("batch_jobs", {
        "project_id": project_id, "name": batch_name, "template_code": template,
        "final_duration": 30, "trip_mode": "round_trip", "concurrency": 3,
        "metadata_mode": "shared", "status": "running", "created_at": now,
    })
    item_id = db.insert("batch_items", {"batch_id": batch_id, "video_id": video_id, "status": "waiting"})
    return project_id, batch_id, item_id


def _mock_dispatch(monkeypatch, db, item_ids):
    from app.core.uaip import admission
    from app.services import multipc
    from app.workers import batch_worker

    class Executor:
        def __init__(self):
            self.submitted = []
        def submit(self, fn, item_id):
            self.submitted.append(item_id)

    executor = Executor()
    monkeypatch.setattr(batch_worker, "_executor", executor)
    monkeypatch.setattr(batch_worker.hardware_service, "detect", lambda: {"max_concurrency": 3})
    monkeypatch.setattr(admission, "capacity", lambda: 3)
    monkeypatch.setattr(multipc, "allows", lambda *_args: True)
    monkeypatch.setattr(multipc, "priority_rank", lambda *_args: 99)
    monkeypatch.setattr(batch_worker, "_active", set())
    monkeypatch.setattr(batch_worker, "_active_nodes", {})
    monkeypatch.setattr(batch_worker, "_active_projects", {})
    monkeypatch.setattr(batch_worker, "_active_batches", {})
    monkeypatch.setattr(batch_worker, "_active_context", {})
    batch_worker._stop.clear()
    db.set_settings({"default_concurrency": 3, "adaptive_trimmer_concurrency": True})
    return batch_worker, executor


def _cleanup(batch_worker, db, paths, old_data):
    batch_worker._active.clear()
    batch_worker._active_nodes.clear()
    batch_worker._active_projects.clear()
    batch_worker._active_batches.clear()
    batch_worker._active_context.clear()
    db.close_thread_conn()
    paths.data = old_data


def test_three_slots_require_three_distinct_nodes_and_three_distinct_projects(monkeypatch, tmp_path):
    from app.services import monitoring_dashboard
    paths, old_data, db, now, template = _prepare(monkeypatch, tmp_path, "unique-three")
    nodes = monitoring_dashboard.config()["nodes"][:3]
    item_ids = [
        _insert_project_batch(db, now, template, tmp_path, f"Project-{i}", node)[2]
        for i, node in enumerate(nodes)
    ]
    worker, executor = _mock_dispatch(monkeypatch, db, item_ids)
    try:
        assert worker._dispatch_once() == 3
        assert set(executor.submitted) == set(item_ids)
        assert len(worker._active_nodes) == len(worker._active_projects) == len(worker._active_batches) == 3
    finally:
        _cleanup(worker, db, paths, old_data)


def test_same_transport_node_across_different_projects_uses_only_one_slot(monkeypatch, tmp_path):
    paths, old_data, db, now, template = _prepare(monkeypatch, tmp_path, "same-node-projects")
    node = "GT Cilegon Timur"
    item_ids = [
        _insert_project_batch(db, now, template, tmp_path, f"Project-{i}", node)[2]
        for i in range(3)
    ]
    worker, executor = _mock_dispatch(monkeypatch, db, item_ids)
    try:
        assert worker._dispatch_once() == 1
        assert len(executor.submitted) == 1
        assert sum(db.get("batch_items", item_id)["status"] == "analyzing" for item_id in item_ids) == 1
    finally:
        _cleanup(worker, db, paths, old_data)


def test_same_project_across_multiple_batches_uses_only_one_slot(monkeypatch, tmp_path):
    from app.services import monitoring_dashboard
    paths, old_data, db, now, template = _prepare(monkeypatch, tmp_path, "same-project-batches")
    nodes = monitoring_dashboard.config()["nodes"][:3]
    project_id = db.insert("projects", {
        "name": "One Project", "location_name": nodes[0], "template_code": template,
        "created_at": now, "updated_at": now,
    })
    item_ids = []
    for idx, node in enumerate(nodes):
        video_id = db.insert("source_videos", {
            "project_id": project_id, "filename": f"video-{idx}.mp4",
            "path": str(tmp_path / f"video-{idx}.mp4"), "uploaded_at": now,
            "location_name": node, "event_date": "2026-12-03", "event_time": f"08:0{idx}",
        })
        batch_id = db.insert("batch_jobs", {
            "project_id": project_id, "name": f"Batch-{idx}", "template_code": template,
            "final_duration": 30, "trip_mode": "round_trip", "concurrency": 3,
            "metadata_mode": "shared", "status": "running", "created_at": now,
        })
        item_ids.append(db.insert("batch_items", {"batch_id": batch_id, "video_id": video_id, "status": "waiting"}))
    worker, executor = _mock_dispatch(monkeypatch, db, item_ids)
    try:
        assert worker._dispatch_once() == 1
        assert len(executor.submitted) == 1
        assert sum(db.get("batch_items", item_id)["status"] == "analyzing" for item_id in item_ids) == 1
    finally:
        _cleanup(worker, db, paths, old_data)


def test_windows_execution_state_uses_unsigned_dword_signature(monkeypatch):
    from ctypes import wintypes
    from app.core import power_awake

    class FakeCall:
        argtypes = None
        restype = None
        received = None
        def __call__(self, flags):
            self.received = int(flags.value)
            return 1

    call = FakeCall()
    class FakeKernel:
        SetThreadExecutionState = call

    monkeypatch.setattr(power_awake.os, "name", "nt")
    monkeypatch.setattr(power_awake.ctypes, "WinDLL", lambda *_a, **_k: FakeKernel(), raising=False)
    assert power_awake._set_thread_execution_state(power_awake.ES_CONTINUOUS | power_awake.ES_SYSTEM_REQUIRED)
    assert call.argtypes == [wintypes.DWORD]
    assert call.restype is wintypes.DWORD
    assert call.received == 0x80000001


def test_system_awake_guard_reports_active_only_after_win32_accepts_request(monkeypatch):
    from app.core import power_awake

    class FakeCall:
        argtypes = None
        restype = None
        def __call__(self, _flags):
            return 1

    class FakeKernel:
        SetThreadExecutionState = FakeCall()

    monkeypatch.setattr(power_awake.os, "name", "nt")
    monkeypatch.setattr(power_awake.ctypes, "WinDLL", lambda *_a, **_k: FakeKernel(), raising=False)
    guard = power_awake.SystemAwakeGuard()
    started = guard.start()
    assert started["enabled"] is True
    assert started["active"] is True
    assert started["automatic_idle_sleep_blocked"] is True
    stopped = guard.stop()
    assert stopped["active"] is False
    assert stopped["thread_running"] is False


def test_unattended_install_registers_independent_recovery_watchdog_and_chrome_is_ui_only():
    root = Path(__file__).resolve().parents[2]
    install = (root / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8")
    browser = (root / "scripts/ops/browser_launch.ps1").read_text(encoding="utf-8")
    runner = (root / "scripts/ops/run_managed.ps1").read_text(encoding="utf-8")
    # Backend and dashboard remain separate; the hidden watchdog is a short
    # recovery check, not a periodic restart of the backend.
    assert "-RepetitionInterval (New-TimeSpan -Minutes 5)" not in install
    assert "Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force" in install
    assert "Remove-KnownStaleTask $wakeTaskName" in install
    assert "<TimeTrigger>" not in install and "<Interval>PT5M</Interval>" not in install
    assert "<LogonTrigger>" in install and "<LogonType>InteractiveToken</LogonType>" in install
    assert "<LogonTrigger>" in install and "<LogonType>InteractiveToken</LogonType>" in install
    assert "<Count>255</Count>" in install and "<Interval>PT1M</Interval>" in install
    assert "<WakeToRun>false</WakeToRun>" in install
    assert "Remove-KnownStaleTask $wakeTaskName" in install and "Test-DvpWakeRecoveryAction" not in install
    # The dedicated DVP profile keeps UI timers responsive; backend refresh is independent.
    assert "--disable-background-timer-throttling" in browser
    assert "--disable-renderer-backgrounding" in browser
    assert "chrome_window_dedicated_profile" in browser
    assert "--new-tab" in browser
    assert "function Find-DvpChrome" in browser
    assert "function Refresh-DvpDashboard" in browser
    assert "--remote-debugging-port=9222" in browser
    assert "refreshPending" in runner and "backend_or_platform_switch" in runner
    assert "DVP_OPEN_BROWSER" in runner
    assert "layar mati" in install.lower() and "automatic idle sleep" in install.lower()
    assert "backend berjalan setelah user login" in install.lower()


def test_global_worker_target_defaults_to_three_and_legacy_setting_stays_compatible(monkeypatch):
    from app.core.config import DEFAULT_SETTINGS
    from app.api import routes_core
    from app.schemas.models import SettingsUpdate

    assert DEFAULT_SETTINGS["global_trimmer_concurrency"] == 3
    saved = {}
    monkeypatch.setattr(routes_core.db, "set_settings", lambda values: saved.update(values) or values)
    result = routes_core.update_settings(SettingsUpdate(values={"default_concurrency": 2}))
    assert result["values"]["default_concurrency"] == 2
    assert result["values"]["global_trimmer_concurrency"] == 2
    result = routes_core.update_settings(SettingsUpdate(values={
        "default_concurrency": 1, "global_trimmer_concurrency": 3,
    }))
    assert result["values"]["default_concurrency"] == 3
    assert result["values"]["global_trimmer_concurrency"] == 3
