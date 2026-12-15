from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_patch28_adaptive_refresh_and_queue_snapshot_policy():
    batches = (ROOT / "frontend/src/trimmer/pages/Batches.jsx").read_text(encoding="utf-8")
    daily_ui = (ROOT / "frontend/src/shared/DailyMonitoring.jsx").read_text(encoding="utf-8")
    operations = (ROOT / "backend/app/services/trimmer_operations.py").read_text(encoding="utf-8")
    worker = (ROOT / "backend/app/workers/batch_worker.py").read_text(encoding="utf-8")
    assert "usePolling(queue.reload, 180000)" in batches
    assert "status==='warming'" in daily_ui and "status==='stale'" in daily_ui
    assert "?15000:" in daily_ui and "?30000:30000" in daily_ui and "Math.max(delay,60000)" in daily_ui
    assert "Autorefresh data aktif setiap 30 detik" in daily_ui
    assert "_QUEUE_STATUS_TTL_SECONDS = 180.0" in operations
    assert "_COMPLETED_SLOT_CACHE_TTL_SECONDS = 300.0" in worker
    assert "_DISPATCHER_PAGE_SIZE = 750" in worker
    assert "next_interval = 20.0" in worker and "_dispatcher_wakeup.wait(next_interval)" in worker


def test_patch28_shared_resource_and_background_admission_are_bounded():
    resources = (ROOT / "backend/app/core/uaip/resources.py").read_text(encoding="utf-8")
    duplicate = (ROOT / "backend/app/services/duplicate_scan_queue.py").read_text(encoding="utf-8")
    recognition = (ROOT / "backend/app/services/monitoring_recognition_queue.py").read_text(encoding="utf-8")
    cluster = (ROOT / "backend/app/services/cluster_continuity.py").read_text(encoding="utf-8")
    network = (ROOT / "backend/app/services/network_guard.py").read_text(encoding="utf-8")
    assert "_SNAPSHOT_TTL_SECONDS = 15.0" in resources
    assert "_GPU_SNAPSHOT_TTL_SECONDS = 60.0" in resources
    assert "with _SNAPSHOT_LOCK" in resources
    assert "maintenance_slot(wait_seconds=0.5)" in duplicate
    assert "maintenance_slot(wait_seconds=0.5)" in recognition
    assert "CAPABILITY_REFRESH_SECONDS = 300.0" in cluster
    assert "REGISTRY_REQUEST_INTERVAL_SECONDS = 5.0" in cluster
    assert 'os.environ.get("DVP_NETWORK_PROBE_SECONDS", "180")' in network


def test_patch28_reduces_sqlite_and_progress_write_contention_without_weakening_durability():
    database = (ROOT / "backend/app/database/db.py").read_text(encoding="utf-8")
    worker = (ROOT / "backend/app/workers/batch_worker.py").read_text(encoding="utf-8")
    export = (ROOT / "backend/app/services/export_service.py").read_text(encoding="utf-8")
    assert "timeout=15" in database and "PRAGMA busy_timeout=15000" in database
    assert "PRAGMA synchronous=FULL" in database
    assert "now - last_write[0] > 3.0" in worker
    assert 'now - state["last_at"] >= 2.5' in export


def test_patch28_network_probes_are_parallel_and_gpu_probe_is_single_flight(monkeypatch):
    import time
    from types import SimpleNamespace
    from app.services import network_guard
    from app.core.uaip import resources
    monkeypatch.setattr(network_guard, "_notify_transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(network_guard, "_notify_npm_registry_transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(network_guard, "_persist", lambda _state: None)

    def slow_probe(_host, _port):
        time.sleep(0.10)
        return True, None

    started = time.monotonic()
    result = network_guard.probe_once(slow_probe)
    elapsed = time.monotonic() - started
    assert result["online"] is True
    assert len(result["probes"]) == len(network_guard._PROBES)
    assert elapsed < 0.35

    monkeypatch.setattr(resources, "_GPU_SNAPSHOT_CACHE", None)
    monkeypatch.setattr(resources, "_GPU_SNAPSHOT_CACHE_AT", 0.0)
    monkeypatch.setattr(resources.shutil, "which", lambda _name: "nvidia-smi")
    calls = []
    monkeypatch.setattr(resources.subprocess, "run", lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=1, stdout=""))
    first = resources._gpu_snapshot()
    second = resources._gpu_snapshot()
    assert first == second and first["available"] is False
    assert len(calls) == 1


def test_patch28_slows_noncritical_reconcilers_and_bounds_secondary_sqlite_waits():
    orchestrator = (ROOT / "backend/app/core/uaip/orchestrator.py").read_text(encoding="utf-8")
    export = (ROOT / "backend/app/services/export_service.py").read_text(encoding="utf-8")
    reporting = (ROOT / "backend/app/services/reporting_service.py").read_text(encoding="utf-8")
    store = (ROOT / "backend/app/core/uaip/store.py").read_text(encoding="utf-8")
    hourly = (ROOT / "backend/app/services/hourly_production.py").read_text(encoding="utf-8")
    evidence = (ROOT / "backend/app/services/shared_ai/evidence_store.py").read_text(encoding="utf-8")
    dag = (ROOT / "backend/app/services/shared_ai/orchestration.py").read_text(encoding="utf-8")
    assert "while not self._stop.wait(5.0)" in orchestrator
    assert "if job[\"status\"] != \"running\" or job[\"started_at\"] is None" in orchestrator
    assert "interval_seconds: float = 5.0" in export
    assert "_HOURLY_STOP.wait(60)" in reporting
    assert "busy_timeout=15000" in store and "timeout=15" in store
    assert "busy_timeout=15000" in hourly and "timeout=15" in hourly
    assert "maintenance_interval_seconds: float = 300.0" in evidence
    assert "maintenance_write_interval: int = 512" in evidence
    assert "self._maintenance_interval_seconds = 300.0" in dag
    assert "self._maintenance_write_interval = 512" in dag
