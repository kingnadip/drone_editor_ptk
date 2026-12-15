from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path


def test_admission_status_exposes_live_slot_owner_and_age(monkeypatch):
    from app.core.uaip import admission

    monkeypatch.setattr(admission, "_active", 1)
    monkeypatch.setattr(admission, "_roles", {"ai_analysis": 1})
    monkeypatch.setattr(admission, "_active_records", {})
    token = object()
    with admission._cv:
        admission._record_active_slot(token, role="ai_analysis", priority="background")
    try:
        status = admission.admission_status(include_capacity=False)
        assert status["active_slots"] == 1
        assert status["active_work_telemetry_complete"] is True
        assert status["active_work"][0]["role"] == "ai_analysis"
        assert status["active_work"][0]["priority"] == "background"
        assert status["active_work"][0]["active_seconds"] >= 0
        assert status["active_work"][0]["thread_name"]
    finally:
        with admission._cv:
            admission._release_active_slot(token)


def test_queue_status_uses_degraded_live_fallback_when_full_snapshot_is_stale(monkeypatch):
    from app.services import trimmer_operations as service

    monkeypatch.setattr(service, "_QUEUE_STATUS_CACHE", {"marker": "old"})
    monkeypatch.setattr(service, "_QUEUE_STATUS_CACHE_AT", time.monotonic() - 60)
    monkeypatch.setattr(service, "_QUEUE_STATUS_TTL_SECONDS", 0.0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESHING", False)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_STARTED_AT", 0.0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_GENERATION", 0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_THREADS", set())
    monkeypatch.setattr(service, "_QUEUE_STATUS_RECOVERY_THREAD", None)
    monkeypatch.setattr(service, "_QUEUE_STATUS_FAILURES", 0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_RETRY_AFTER", 0.0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_LAST_ERROR", None)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESHER_STOP", threading.Event())
    monkeypatch.setattr(service, "_build_queue_status_live_fallback", lambda: {
        "counts": {"active": 2, "queued": 11, "retry": 0},
        "snapshot_source": "bounded_sqlite_live_fallback",
    })

    response = service.queue_status()

    assert response["snapshot_status"] == "degraded"
    assert response["counts"]["active"] == 2
    assert response["counts"]["queued"] == 11
    assert response["snapshot_source"] == "bounded_sqlite_live_fallback"
    assert response["full_snapshot_age_seconds"] >= 60


def test_queue_status_schedules_hard_recovery_when_both_refresh_threads_are_stuck(monkeypatch):
    from app.services import trimmer_operations as service

    started = threading.Event()
    release = threading.Event()

    class AliveThread:
        def is_alive(self):
            return True

    def isolated(generation):
        started.set()
        release.wait(2)
        with service._QUEUE_STATUS_LOCK:
            if generation == service._QUEUE_STATUS_REFRESH_GENERATION:
                service._QUEUE_STATUS_CACHE = {"marker": "isolated-fresh"}
                service._QUEUE_STATUS_CACHE_AT = time.monotonic()
                service._QUEUE_STATUS_REFRESHING = False
                service._QUEUE_STATUS_REFRESH_STARTED_AT = 0.0
            service._QUEUE_STATUS_RECOVERY_THREAD = None

    monkeypatch.setattr(service, "_QUEUE_STATUS_CACHE", {"marker": "old"})
    monkeypatch.setattr(service, "_QUEUE_STATUS_CACHE_AT", time.monotonic() - 60)
    monkeypatch.setattr(service, "_QUEUE_STATUS_TTL_SECONDS", 0.0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESHING", True)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_STARTED_AT", time.monotonic() - 5)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_GENERATION", 0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_THREADS", {AliveThread(), AliveThread()})
    monkeypatch.setattr(service, "_QUEUE_STATUS_RECOVERY_THREAD", None)
    monkeypatch.setattr(service, "_QUEUE_STATUS_FAILURES", 0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_RETRY_AFTER", 0.0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_LAST_ERROR", None)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESHER_STOP", threading.Event())
    monkeypatch.setattr(service, "_refresh_queue_status_isolated", isolated)
    monkeypatch.setattr(service, "_build_queue_status_live_fallback", lambda: {
        "counts": {"active": 1, "queued": 4},
        "snapshot_source": "bounded_sqlite_live_fallback",
    })
    monkeypatch.setattr(service, "queue_status_refresher_status", lambda: {"running": True})

    response = service.queue_status()
    recovery_thread = service._QUEUE_STATUS_RECOVERY_THREAD

    try:
        assert started.wait(1)
        assert recovery_thread is not None
        assert response["snapshot_status"] == "degraded"
        assert response["refresh_recovery_active"] is True
        assert response["refresh_worker_count"] >= 1
    finally:
        release.set()
        if recovery_thread is not None:
            recovery_thread.join(timeout=2)


def test_live_queue_fallback_reads_only_aggregate_counts_with_short_deadline(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.services import trimmer_operations as service

    database = tmp_path / "queue-fallback.sqlite3"
    conn = sqlite3.connect(database)
    conn.executescript("""
        CREATE TABLE batch_jobs (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE batch_items (
            id INTEGER PRIMARY KEY, batch_id INTEGER, status TEXT,
            retry_after REAL, queue_entered_at REAL, last_progress_at TEXT,
            started_at TEXT, stage TEXT, progress REAL
        );
        INSERT INTO batch_jobs(id,status) VALUES (1,'running');
        INSERT INTO batch_items(id,batch_id,status,retry_after) VALUES
            (1,1,'analyzing',NULL),
            (2,1,'waiting',NULL),
            (3,1,'waiting',9999999999);
    """)
    conn.commit()
    conn.close()
    monkeypatch.setattr(paths, "database", database)
    from app.workers import batch_worker
    monkeypatch.setattr(batch_worker, "active_items", lambda: [1])
    monkeypatch.setattr(batch_worker, "_worker_activity_snapshot", lambda: {
        "worker_activity": [], "stall_watchdog": {"enabled": True}
    })

    result = service._build_queue_status_live_fallback()

    assert result is not None
    assert result["counts"]["pending_total"] == 3
    assert result["counts"]["active"] == 1
    assert result["counts"]["queued"] == 1
    assert result["counts"]["retry"] == 1
    assert result["snapshot_source"] == "bounded_sqlite_live_fallback"


def test_isolated_snapshot_worker_result_is_generation_fenced(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.services import trimmer_operations as service

    monkeypatch.setattr(paths, "temporary", tmp_path)
    monkeypatch.setattr(service, "_QUEUE_STATUS_RECOVERY_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_GENERATION", 77)
    monkeypatch.setattr(service, "_QUEUE_STATUS_CACHE", {"marker": "old"})
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESHING", True)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_STARTED_AT", time.monotonic())
    monkeypatch.setattr(service, "_QUEUE_STATUS_RECOVERY_THREAD", threading.current_thread())
    monkeypatch.setattr(service, "_QUEUE_STATUS_RECOVERY_PROCESS", None)
    monkeypatch.setattr(service, "_QUEUE_STATUS_RECOVERY_LAST_ERROR", None)
    monkeypatch.setattr(service, "_persist_queue_status", lambda _result: None)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESHER_STOP", threading.Event())
    from app.workers import batch_worker
    monkeypatch.setattr(batch_worker, "queue_snapshot_context", lambda: {
        "active_item_ids": [101], "active_node_keys": ["node-a"],
        "active_project_ids": [5], "active_batch_ids": [8],
        "worker_status": {"active_item_count": 1},
    })
    monkeypatch.setattr(service.admission, "admission_status", lambda include_capacity=False: {
        "active_slots": 1, "active_work": [{"role": "trimmer", "active_seconds": 15}],
    })

    class FakeProcess:
        pid = 12345
        returncode = 0
        def __init__(self, command, **_kwargs):
            context = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
            assert context["active_item_ids"] == [101]
            Path(command[-2]).write_text(json.dumps({
                "marker": "fresh", "context_active_item_ids": context["active_item_ids"]
            }), encoding="utf-8")
        def poll(self):
            return 0
    monkeypatch.setattr(service.subprocess, "Popen", FakeProcess)

    service._refresh_queue_status_isolated(77)

    assert service._QUEUE_STATUS_CACHE == {"marker": "fresh", "context_active_item_ids": [101]}
    assert service._QUEUE_STATUS_REFRESHING is False
    assert service._QUEUE_STATUS_RECOVERY_PROCESS is None
    assert service._QUEUE_STATUS_RECOVERY_LAST_ERROR is None


def test_snapshot_child_uses_read_only_database_connection(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db
    from app.services import trimmer_operations, trimmer_snapshot_worker

    database = tmp_path / "readonly.sqlite3"
    conn = sqlite3.connect(database)
    conn.execute("CREATE TABLE stable (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    output = tmp_path / "snapshot.json"
    context_path = tmp_path / "context.json"
    context_path.write_text(json.dumps({
        "active_item_ids": [], "active_node_keys": [], "active_project_ids": [],
        "active_batch_ids": [], "worker_status": {"active_item_count": 0},
        "admission": {"active_slots": 0, "active_roles": {}},
    }), encoding="utf-8")
    monkeypatch.setattr(paths, "database", database)
    monkeypatch.setattr(trimmer_snapshot_worker.sys, "argv", [
        "trimmer_snapshot_worker", str(output), str(context_path)
    ])

    def attempt_write():
        db.get_conn().execute("CREATE TABLE must_not_exist (id INTEGER)")
        return {"ok": True}

    monkeypatch.setattr(trimmer_operations, "_build_queue_status", attempt_write)
    db.close_thread_conn()

    assert trimmer_snapshot_worker.main() == 1
    check = sqlite3.connect(database)
    try:
        names = {row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        check.close()
    assert "must_not_exist" not in names
    assert not output.exists()


def test_existing_package_local_workspace_is_adopted_without_reset(tmp_path, monkeypatch):
    from scripts.ops import portable_workspace

    package_root = tmp_path / "D" / "DroneVideoPlatform"
    home = package_root / ".dvp"
    data = home / "data"
    database = data / "database" / "ai_drone_trimmer.db"
    database.parent.mkdir(parents=True)
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT)")
    connection.execute("INSERT INTO projects(name) VALUES ('Existing production project')")
    connection.commit()
    connection.close()
    media = data / "media" / "source.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"existing-user-media")
    old_home = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local" / "DVP"
    old_home.mkdir(parents=True)
    (old_home / "legacy-marker.txt").write_text("leave legacy source untouched", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(old_home.parent))
    monkeypatch.setattr(portable_workspace, "_check_old_runtime_stopped", lambda _home: None)

    result = portable_workspace.prepare(package_root, home, data)

    assert result["state"] == "existing_package_data_adopted"
    assert result["operational_database"] == "preserved_existing_package_data"
    assert result["archive"] is None
    assert database.is_file()
    assert media.read_bytes() == b"existing-user-media"
    assert (old_home / "legacy-marker.txt").is_file()
    marker = json.loads((home / "portable-workspace-v1.json").read_text(encoding="utf-8"))
    assert marker["project_data_reset"] is False
    assert marker["operational_database_preserved"] is True
    with sqlite3.connect(database) as check:
        assert check.execute("SELECT name FROM projects").fetchone()[0] == "Existing production project"


def test_existing_package_data_without_database_fails_closed(tmp_path, monkeypatch):
    from scripts.ops import portable_workspace
    import pytest

    package_root = tmp_path / "D" / "DroneVideoPlatform"
    home = package_root / ".dvp"
    data = home / "data"
    evidence = data / "media" / "keep.bin"
    evidence.parent.mkdir(parents=True)
    evidence.write_bytes(b"keep-this-data")
    monkeypatch.setattr(portable_workspace, "_check_old_runtime_stopped", lambda _home: None)

    with pytest.raises(RuntimeError, match="database operasional tidak ditemukan"):
        portable_workspace.prepare(package_root, home, data)

    assert evidence.read_bytes() == b"keep-this-data"
    assert not (home / "portable-workspace-v1.json").exists()


def test_corrupt_existing_package_database_fails_closed(tmp_path, monkeypatch):
    from scripts.ops import portable_workspace
    import pytest

    package_root = tmp_path / "D" / "DroneVideoPlatform"
    home = package_root / ".dvp"
    data = home / "data"
    database = data / "database" / "ai_drone_trimmer.db"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"not-a-sqlite-database")
    keep = data / "projects" / "keep.json"
    keep.parent.mkdir()
    keep.write_text('{"keep":true}', encoding="utf-8")
    monkeypatch.setattr(portable_workspace, "_check_old_runtime_stopped", lambda _home: None)

    with pytest.raises(RuntimeError, match="tidak lolos quick_check"):
        portable_workspace.prepare(package_root, home, data)

    assert database.read_bytes() == b"not-a-sqlite-database"
    assert keep.is_file()
    assert not (home / "portable-workspace-v1.json").exists()


def test_queue_snapshot_context_carries_parent_reservations(monkeypatch):
    from app.workers import batch_worker

    monkeypatch.setattr(batch_worker, "_active", {12})
    monkeypatch.setattr(batch_worker, "_active_nodes", {"node-a": {12}})
    monkeypatch.setattr(batch_worker, "_active_projects", {5: {12}})
    monkeypatch.setattr(batch_worker, "_active_batches", {8: {12}})
    monkeypatch.setattr(batch_worker, "_dispatcher_diagnostics", {
        "last_cluster_slot_status": {"mode": "folder", "enforced": True, "free_slots": 1}
    })
    monkeypatch.setattr(batch_worker, "_worker_activity_snapshot", lambda: {
        "worker_activity": [{"item_id": 12, "seconds_since_progress": 4}],
        "stall_watchdog": {"enabled": True, "active_workers": 1},
    })
    monkeypatch.setattr(batch_worker, "_thread", None)
    monkeypatch.setattr(batch_worker, "_watchdog_thread", None)

    context = batch_worker.queue_snapshot_context()

    assert context["active_item_ids"] == [12]
    assert context["active_node_keys"] == ["node-a"]
    assert context["active_project_ids"] == [5]
    assert context["active_batch_ids"] == [8]
    assert context["worker_status"]["cluster_analysis_slots"]["enforced"] is True
    assert context["worker_status"]["worker_activity"][0]["item_id"] == 12
