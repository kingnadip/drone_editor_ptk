from __future__ import annotations

import json
import sqlite3

import pytest

from app.core.storage_integrity import StorageIntegrityError, preflight, record_initialized


def _sqlite(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE IF NOT EXISTS sentinel (id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()


def test_first_install_is_allowed_then_database_is_pinned(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))
    data = tmp_path / "data"
    database = data / "database" / "ai_drone_trimmer.db"
    assert preflight(data, database)["state"] == "first_install"
    _sqlite(database)
    recorded = record_initialized(data, database)
    assert recorded["state"] == "verified"
    assert preflight(data, database)["state"] == "verified"


def test_missing_pinned_database_fails_closed_instead_of_creating_empty_database(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))
    data = tmp_path / "data"
    database = data / "database" / "ai_drone_trimmer.db"
    _sqlite(database)
    record_initialized(data, database)
    database.unlink()
    with pytest.raises(StorageIntegrityError, match="tidak ditemukan"):
        preflight(data, database)
    assert not database.exists()


def test_missing_database_with_project_files_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))
    data = tmp_path / "data"
    project = data / "compiler" / "projects" / "project-1" / "project.json"
    project.parent.mkdir(parents=True)
    project.write_text('{"id":"project-1"}', encoding="utf-8")
    database = data / "database" / "ai_drone_trimmer.db"
    with pytest.raises(StorageIntegrityError, match="file proyek/media"):
        preflight(data, database)
    assert not database.exists()


def test_storage_root_change_is_not_silently_accepted(tmp_path, monkeypatch):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    data = tmp_path / "data"
    database = data / "database" / "ai_drone_trimmer.db"
    _sqlite(database)
    record_initialized(data, database)
    other = tmp_path / "other" / "database.db"
    _sqlite(other)
    with pytest.raises(StorageIntegrityError, match="Lokasi penyimpanan berubah"):
        preflight(data, other)


def test_database_connection_refuses_to_create_file_when_runtime_is_blocked(monkeypatch):
    from app.core import storage_integrity
    from app.database import db

    called = []
    monkeypatch.setattr(db, "_connect", lambda: called.append(True))
    storage_integrity.block_runtime("database path changed")
    try:
        with pytest.raises(StorageIntegrityError, match="database path changed"):
            db.get_conn()
        assert called == []
    finally:
        storage_integrity.clear_runtime_block()


def test_windows_localappdata_anchor_blocks_a_new_empty_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))
    data_a = tmp_path / "data-a"
    database_a = data_a / "database" / "ai_drone_trimmer.db"
    _sqlite(database_a)
    record_initialized(data_a, database_a)

    data_b = tmp_path / "data-b"
    database_b = data_b / "database" / "ai_drone_trimmer.db"
    _sqlite(database_b)
    with pytest.raises(StorageIntegrityError, match="anchor Windows"):
        preflight(data_b, database_b)


def test_storage_status_does_not_unblock_recovery_only_process(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))
    data = tmp_path / "data"
    database = data / "database" / "ai_drone_trimmer.db"
    _sqlite(database)
    record_initialized(data, database)
    from app.core import storage_integrity
    storage_integrity.block_runtime("recovery-only until restart")
    try:
        result = storage_integrity.status(data, database)
        assert result["integrity_state"] == "verified"
        assert result["runtime_blocked"] is True
        with pytest.raises(StorageIntegrityError, match="recovery-only until restart"):
            storage_integrity.ensure_runtime_allowed()
    finally:
        storage_integrity.clear_runtime_block()


def test_empty_active_database_is_blocked_when_another_known_root_has_projects(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))
    active_data = tmp_path / "active" / "data"
    active_db = active_data / "database" / "ai_drone_trimmer.db"
    _sqlite(active_db)
    record_initialized(active_data, active_db)

    legacy_data = tmp_path / "legacy" / "data"
    legacy_db = legacy_data / "database" / "ai_drone_trimmer.db"
    legacy_db.parent.mkdir(parents=True)
    connection = sqlite3.connect(legacy_db)
    connection.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT)")
    connection.execute("INSERT INTO projects(name) VALUES ('Existing project')")
    connection.commit()
    connection.close()
    monkeypatch.setenv("DVP_STORAGE_CANDIDATE_ROOTS", str(legacy_data))

    with pytest.raises(StorageIntegrityError, match="database DVP lain berisi data"):
        preflight(active_data, active_db)
    assert active_db.exists()
    assert legacy_db.exists()


def test_populated_active_database_is_not_blocked_by_an_alternate_candidate(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))
    active_data = tmp_path / "active" / "data"
    active_db = active_data / "database" / "ai_drone_trimmer.db"
    active_db.parent.mkdir(parents=True)
    connection = sqlite3.connect(active_db)
    connection.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT)")
    connection.execute("INSERT INTO projects(name) VALUES ('Active project')")
    connection.commit()
    connection.close()
    record_initialized(active_data, active_db)

    legacy_data = tmp_path / "legacy" / "data"
    legacy_db = legacy_data / "database" / "ai_drone_trimmer.db"
    legacy_db.parent.mkdir(parents=True)
    connection = sqlite3.connect(legacy_db)
    connection.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT)")
    connection.execute("INSERT INTO projects(name) VALUES ('Old project')")
    connection.commit()
    connection.close()
    monkeypatch.setenv("DVP_STORAGE_CANDIDATE_ROOTS", str(legacy_data))

    assert preflight(active_data, active_db)["state"] == "verified_with_alternates"


def test_inventory_limits_are_not_mistaken_for_existing_user_data():
    from app.core.storage_integrity import _inventory_has_data
    assert not _inventory_has_data({"downloader_history_json": 0, "project_json": 0, "media_files_sample": 0, "media_scan_limit_per_root": 500})
    assert _inventory_has_data({"downloader_history_json": 1, "media_scan_limit_per_root": 500})


def test_empty_active_database_is_blocked_when_alternate_root_has_download_history(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))
    active_data = tmp_path / "active" / "data"
    active_db = active_data / "database" / "ai_drone_trimmer.db"
    _sqlite(active_db)
    record_initialized(active_data, active_db)

    legacy_data = tmp_path / "legacy" / "data"
    history = legacy_data / "downloader" / "history"
    history.mkdir(parents=True)
    (history / "batch-old.json").write_text('{"id":"old"}', encoding="utf-8")
    monkeypatch.setenv("DVP_STORAGE_CANDIDATE_ROOTS", str(legacy_data))

    with pytest.raises(StorageIntegrityError, match="Data root aktif kosong"):
        preflight(active_data, active_db)
    assert (history / "batch-old.json").is_file()
