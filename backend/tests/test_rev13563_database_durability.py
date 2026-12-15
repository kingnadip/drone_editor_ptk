from __future__ import annotations

import sqlite3


def test_sqlite_connection_uses_full_wal_durability(monkeypatch, tmp_path):
    from app.database import db

    database = tmp_path / "data" / "database" / "test.db"
    monkeypatch.setattr(db.paths, "database", database)
    monkeypatch.setattr(db.paths, "database_dir", database.parent)
    connection = db._connect()
    try:
        assert int(connection.execute("PRAGMA synchronous").fetchone()[0]) == 2
        assert str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    finally:
        connection.close()


def test_dashboard_hardware_snapshot_does_not_wait_for_probe_lock():
    import time
    from app.services import hardware_service

    previous_running = hardware_service._probe_running
    hardware_service._probe_state_lock.acquire()
    try:
        hardware_service._probe_running = True
    finally:
        hardware_service._probe_state_lock.release()
    hardware_service._lock.acquire()
    try:
        started = time.perf_counter()
        snapshot = hardware_service.dashboard_snapshot()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.1
        assert snapshot["mode"] == "initializing" or "mode" in snapshot
    finally:
        hardware_service._lock.release()
        with hardware_service._probe_state_lock:
            hardware_service._probe_running = previous_running
