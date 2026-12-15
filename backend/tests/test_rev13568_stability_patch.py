from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _reset_admission(gate):
    with gate._cv:
        gate._active = 0
        gate._roles.clear()
        gate._wait_roles.clear()
        gate._waiting_high = 0
        gate._waiting_background = 0
        gate._waiting_render = 0
        gate._render_queue.clear()
        gate._production_queue.clear()
        gate._background_since = None
        gate._maintenance = False
        gate._provision_waiters = 0
        gate._shutdown.clear()


def test_pre_admission_timeout_with_positive_capacity_has_a_reason(monkeypatch):
    from app.core.uaip import admission

    _reset_admission(admission)
    monkeypatch.setattr(admission, "capacity", lambda: 1)
    entered = threading.Event()
    release = threading.Event()

    def hold_slot():
        with admission.slot(role="compiler", wait_seconds=1):
            entered.set()
            release.wait(1)

    holder = threading.Thread(target=hold_slot, daemon=True)
    holder.start()
    assert entered.wait(1)
    try:
        with pytest.raises(admission.AdmissionDeferred, match="Slot resource bersama penuh"):
            with admission.slot(role="trimmer", wait_seconds=0):
                pytest.fail("Slot penuh tidak boleh menerima worker kedua")
    finally:
        release.set()
        holder.join(1)
        _reset_admission(admission)


def test_queue_status_cold_request_is_nonblocking_and_refreshes_in_background(monkeypatch):
    from app.services import trimmer_operations as operations

    with operations._QUEUE_STATUS_LOCK:
        operations._QUEUE_STATUS_CACHE = None
        operations._QUEUE_STATUS_CACHE_AT = 0.0
        operations._QUEUE_STATUS_REFRESHING = False
        operations._QUEUE_STATUS_FAILURES = 0
        operations._QUEUE_STATUS_RETRY_AFTER = 0.0
        operations._QUEUE_STATUS_LAST_ERROR = None

    gate = threading.Event()
    def slow_projection():
        gate.wait(1)
        return {"counts": {"queued": 7}, "examples": [], "updated_at": "test"}

    monkeypatch.setattr(operations, "_load_persisted_queue_status", lambda: None)
    monkeypatch.setattr(operations, "_build_queue_status", slow_projection)
    started = time.monotonic()
    first = operations.queue_status()
    assert time.monotonic() - started < 0.2
    assert first["snapshot_status"] == "warming"
    assert first["refreshing"] is True
    assert first["counts"]["queued"] == 0

    gate.set()
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        with operations._QUEUE_STATUS_LOCK:
            ready = operations._QUEUE_STATUS_CACHE is not None and not operations._QUEUE_STATUS_REFRESHING
        if ready:
            break
        time.sleep(0.01)
    second = operations.queue_status()
    assert second["counts"]["queued"] == 7
    assert second["snapshot_status"] == "ready"
    with operations._QUEUE_STATUS_LOCK:
        operations._QUEUE_STATUS_CACHE = None
        operations._QUEUE_STATUS_CACHE_AT = 0.0
        operations._QUEUE_STATUS_REFRESHING = False
        operations._QUEUE_STATUS_FAILURES = 0
        operations._QUEUE_STATUS_RETRY_AFTER = 0.0
        operations._QUEUE_STATUS_LAST_ERROR = None


def test_responsive_governor_opens_three_lanes_only_with_strong_headroom(monkeypatch):
    from app.core.uaip.resources import _classify_profile

    monkeypatch.setenv("DVP_PERFORMANCE_PROFILE", "responsive")
    cpu = {"logical": 24, "physical": 16, "percent": 12, "identity": {}}
    memory = {"total_bytes": 64 * 1024**3, "available_bytes": 30 * 1024**3}
    gpu = {"available": False, "free_memory_mb": None, "utilization_percent": None}
    _profile, _label, policy = _classify_profile(cpu, memory, gpu, "nt")
    assert policy["recommendations"]["max_ai_jobs"] == 3
    assert policy["recommendations"]["max_trimmer_concurrency"] == 3
    assert policy["recommendations"]["cpu_inference_threads"] >= 1


def test_scheduler_passwordless_logon_and_event_resume_policy_are_consistent():
    installer = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    status = (ROOT / "scripts/ops/status_24_7.ps1").read_text(encoding="utf-8-sig")
    stop = (ROOT / "scripts/ops/stop_24_7.ps1").read_text(encoding="utf-8-sig")

    assert "<LogonType>InteractiveToken</LogonType>" in installer
    assert "<LogonTrigger>" in installer
    assert "<SessionStateChangeTrigger>" in installer
    assert "Power-Troubleshooter" in installer and "EventID=1" in installer
    assert "<WakeToRun>false</WakeToRun>" in installer
    assert "<TimeTrigger>" not in installer and "<Interval>PT5M</Interval>" not in installer
    assert "<LogonType>Password</LogonType>" not in installer
    assert "<LogonType>ServiceAccount</LogonType>" not in installer
    assert "Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force" in installer
    assert "Remove-KnownStaleTask $wakeTaskName" in installer
    assert "Tidak ada password/PIN Windows yang diminta atau disimpan" in installer
    assert "Tidak ada Wake-Recovery task periodik" in status
    assert "DVP-UAIP-Wake-Recovery" in stop


def test_daily_and_postgres_refresh_cadence_is_throttled():
    daily = (ROOT / "backend/app/services/daily_monitoring.py").read_text(encoding="utf-8")
    strategy = (ROOT / "backend/app/services/strategy_postgres.py").read_text(encoding="utf-8")
    ui = (ROOT / "frontend/src/shared/DailyMonitoring.jsx").read_text(encoding="utf-8")
    source_ui = (ROOT / "frontend/public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")

    assert "_DAILY_PROJECTION_TTL_SECONDS" in daily and "_DAILY_PROJECTION_MAX_ACTIVE" in daily
    assert "_DAILY_PROJECTION_MAX_ACTIVE=2" in daily
    assert "_PERIOD_SUMMARY_TTL_SECONDS=1800.0" in daily
    assert "POLL_INTERVAL_SECONDS=60" in strategy
    assert "interval pemeriksaan otomatis tetap 60 detik" in strategy
    assert "status==='stale'||summaryStatus==='stale')?15000" in ui
    assert "status==='error'||summaryStatus==='error'||lastLoadFailed)?30000:30000" in ui
    assert 'value="1 menit"' in source_ui


def test_module_navigation_prefetch_and_queue_snapshot_cache_are_enabled():
    app = (ROOT / "frontend/src/trimmer/App.jsx").read_text(encoding="utf-8")
    batches = (ROOT / "frontend/src/trimmer/pages/Batches.jsx").read_text(encoding="utf-8")
    hooks = (ROOT / "frontend/src/trimmer/hooks/useApi.js").read_text(encoding="utf-8")

    assert "addEventListener('pointerover', prefetch, true)" in app
    assert "useLoad(api.trimmerQueueStatus, [], { persist: true })" in batches
    assert "usePolling(queue.reload, 180000)" in batches
    assert "Math.max(1_000" in hooks


def test_dispatcher_history_cache_merges_newly_completed_event_slots(monkeypatch):
    from app.workers import batch_worker
    from app.services import hourly_slot

    with batch_worker._COMPLETED_SLOT_CACHE_LOCK:
        batch_worker._COMPLETED_SLOT_CACHE = None
        batch_worker._COMPLETED_SLOT_CACHE_AT = 0.0
        batch_worker._COMPLETED_SLOT_OVERLAY.clear()
        batch_worker._COMPLETED_NODE_OVERLAY.clear()
        batch_worker._COMPLETED_LEGACY_NODE_OVERLAY.clear()
    query_calls = []
    monkeypatch.setattr(batch_worker.db, "query", lambda *_a, **_k: query_calls.append(1) or [])
    monkeypatch.setattr(batch_worker.db, "query_one", lambda *_a, **_k: {
        "event_date": "2026-03-26", "event_time": "08:00",
    })
    monkeypatch.setattr(hourly_slot, "row_event_slot_keys", lambda _nodes, _row: {"node-x|2026-03-26|08"})
    cfg = {"nodes": [], "aliases": {}}
    history_cutoff = "2025-12-01T00:00:00"
    first = batch_worker._load_completed_slot_context(cfg, history_cutoff)
    assert query_calls == [1]
    assert first[0] == set()

    with batch_worker._lock:
        batch_worker._active_context[777] = (10, 20, ("node-x",))
    batch_worker._remember_completed_event_slot(777, {"event_date": "2026-03-26"})
    second = batch_worker._load_completed_slot_context(cfg, history_cutoff)
    assert second[0] == {"node-x|2026-03-26|08"}
    assert query_calls == [1]

    with batch_worker._lock:
        batch_worker._active_context.pop(777, None)
    with batch_worker._COMPLETED_SLOT_CACHE_LOCK:
        batch_worker._COMPLETED_SLOT_CACHE = None
        batch_worker._COMPLETED_SLOT_CACHE_AT = 0.0
        batch_worker._COMPLETED_SLOT_OVERLAY.clear()
        batch_worker._COMPLETED_NODE_OVERLAY.clear()
        batch_worker._COMPLETED_LEGACY_NODE_OVERLAY.clear()


def test_responsive_gpu_governor_can_open_three_lanes_with_gpu_headroom(monkeypatch):
    from app.core.uaip.resources import _classify_profile

    monkeypatch.setenv("DVP_PERFORMANCE_PROFILE", "responsive")
    cpu = {"logical": 24, "physical": 16, "percent": 10, "identity": {}}
    memory = {"total_bytes": 64 * 1024**3, "available_bytes": 28 * 1024**3}
    gpu = {"available": True, "free_memory_mb": 16 * 1024, "utilization_percent": 20}
    _profile, _label, policy = _classify_profile(cpu, memory, gpu, "nt")
    assert policy["recommendations"]["max_ai_jobs"] == 3
    assert policy["recommendations"]["max_trimmer_concurrency"] == 3
