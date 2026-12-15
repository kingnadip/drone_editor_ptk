from __future__ import annotations

import sqlite3

import pytest

from app.core.uaip import provisioning, store


def test_readonly_connection_never_creates_missing_ledger(monkeypatch, tmp_path):
    missing = tmp_path / "not-created" / "uaip.sqlite3"
    monkeypatch.setenv("DVP_UAIP_DB", str(missing))
    with pytest.raises(FileNotFoundError):
        store.connect(readonly=True)
    assert not missing.exists()
    assert not missing.parent.exists()


def test_readonly_connection_rejects_writes_and_preserves_database_bytes(monkeypatch, tmp_path):
    database = tmp_path / "uaip.sqlite3"
    with sqlite3.connect(database) as con:
        con.execute("CREATE TABLE marker(value TEXT)")
        con.execute("INSERT INTO marker(value) VALUES('keep')")
    monkeypatch.setenv("DVP_UAIP_DB", str(database))
    before = database.read_bytes()
    before_mtime = database.stat().st_mtime_ns

    with store.connect(readonly=True) as con:
        assert con.execute("SELECT value FROM marker").fetchone()[0] == "keep"
        with pytest.raises(sqlite3.OperationalError):
            con.execute("INSERT INTO marker(value) VALUES('must-not-write')")

    assert database.read_bytes() == before
    assert database.stat().st_mtime_ns == before_mtime


def test_provisioning_status_readonly_skips_manifest_sync_and_schema_creation(monkeypatch, tmp_path):
    database = tmp_path / "existing-ledger.sqlite3"
    with sqlite3.connect(database) as con:
        con.execute("CREATE TABLE marker(value TEXT)")
        con.execute("INSERT INTO marker(value) VALUES('preserve')")
    monkeypatch.setenv("DVP_UAIP_DB", str(database))
    monkeypatch.setenv("DVP_DATA_DIR", str(tmp_path / "data"))

    def forbidden_sync():
        raise AssertionError("read-only status must not synchronize the manifest")

    monkeypatch.setattr(provisioning, "sync_manifest", forbidden_sync)
    before = database.read_bytes()
    before_mtime = database.stat().st_mtime_ns
    status = provisioning.provisioning_status(read_only=True)

    assert status["total"] == 0
    assert database.read_bytes() == before
    assert database.stat().st_mtime_ns == before_mtime
    assert not (tmp_path / "data").exists()
    assert not database.with_name(database.name + "-wal").exists()
    assert not database.with_name(database.name + "-shm").exists()
