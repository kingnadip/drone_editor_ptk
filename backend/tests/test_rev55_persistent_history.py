from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from app.api import routes_sources

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "ops" / "prepare_persistent_data.py"


def test_migration_finds_previous_sibling_revision_and_merges_source_history(tmp_path):
    downloads = tmp_path / "Downloads"
    old_root = downloads / "DroneVideoPlatform_Rev52_Production"
    new_root = downloads / "DroneVideoPlatform_Rev55"
    old_data = old_root / "data"
    target = tmp_path / "AppData" / "Local" / "DroneVideoPlatform" / "data"

    (old_data / "source_manager").mkdir(parents=True)
    (old_data / "downloader" / "history").mkdir(parents=True)
    (old_data / "youtube_downloads" / "source-1").mkdir(parents=True)
    old_config = {
        "youtube": {
            "enabled": True,
            "sources": [{"source_id": "src-old", "scope": "streams", "label": "Simpang Lama"}],
            "videos": [
                {"video_id": "old-video-001", "source_id": "src-old", "title": "Riwayat lama 1"},
                {"video_id": "old-video-002", "source_id": "src-old", "title": "Riwayat lama 2"},
            ],
        }
    }
    (old_data / "source_manager" / "config.json").write_text(json.dumps(old_config), encoding="utf-8")
    batch = {"id": "batch-old", "created_at": "2026-11-20T10:00:00", "jobs": []}
    (old_data / "downloader" / "history" / "batch-old.json").write_text(json.dumps(batch), encoding="utf-8")
    (old_data / "youtube_downloads" / "source-1" / "old-video.mp4").write_bytes(b"video-bytes")

    # Simulate a fresh install that already wrote an empty config into AppData.
    current_config = {"youtube": {"enabled": False, "sources": [], "videos": []}}
    (target / "source_manager").mkdir(parents=True)
    (target / "source_manager" / "config.json").write_text(json.dumps(current_config), encoding="utf-8")
    new_root.mkdir(parents=True)
    (new_root / "data").mkdir()

    result = subprocess.run(
        [sys.executable, str(HELPER), "--root", str(new_root), "--target", str(target)],
        capture_output=True, text=True, check=True,
    )

    migrated = json.loads((target / "source_manager" / "config.json").read_text(encoding="utf-8"))
    assert [x["source_id"] for x in migrated["youtube"]["sources"]] == ["src-old"]
    assert {x["video_id"] for x in migrated["youtube"]["videos"]} == {"old-video-001", "old-video-002"}
    assert migrated["youtube"]["enabled"] is True
    assert (target / "downloader" / "history" / "batch-old.json").is_file()
    from app.downloader.jobs import BatchManager
    manager = BatchManager(None, target / "downloader" / "history")
    assert manager.load_history() == 1
    assert [batch.id for batch in manager.list()] == ["batch-old"]
    assert (target / "youtube_downloads" / "source-1" / "old-video.mp4").read_bytes() == b"video-bytes"
    assert (old_data / "source_manager" / "config.json").is_file()
    assert "DroneVideoPlatform_Rev52_Production" in result.stdout
    assert "1 sumber; 2 video sumber; 1 batch unduhan" in result.stdout


def test_migration_restores_legacy_db_when_new_install_db_is_empty(tmp_path):
    downloads = tmp_path / "Downloads"
    old_data = downloads / "DroneVideoPlatform_Rev52" / "data"
    new_root = downloads / "DroneVideoPlatform_Rev55"
    target = tmp_path / "UserData" / "data"
    old_db = old_data / "database" / "ai_drone_trimmer.db"
    new_db = target / "database" / "ai_drone_trimmer.db"
    old_db.parent.mkdir(parents=True)
    new_db.parent.mkdir(parents=True)

    for path in (old_db, new_db):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT)")
        conn.commit()
        conn.close()
    conn = sqlite3.connect(old_db)
    conn.execute("INSERT INTO projects(name) VALUES ('Project Lama')")
    conn.commit()
    conn.close()
    new_root.mkdir(parents=True)

    subprocess.run([sys.executable, str(HELPER), "--root", str(new_root), "--target", str(target)],
                   capture_output=True, text=True, check=True)

    conn = sqlite3.connect(new_db)
    try:
        assert conn.execute("SELECT name FROM projects").fetchone()[0] == "Project Lama"
    finally:
        conn.close()
    assert list((target / "_migration_conflicts").rglob("ai_drone_trimmer.db"))


def test_source_manager_config_read_preserves_unverified_old_video_history(monkeypatch):
    config = {
        "youtube": {
            "sources": [],
            "videos": [{
                "video_id": "old-video-002",
                "source_id": "removed-or-legacy-source",
                "title": "Video lama belum memiliki visual approval",
                "download_status": "downloaded",
                "downloaded_path": "C:/Videos/old-video.mp4",
            }],
        }
    }
    writes = []
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default: config if name == "config.json" else default)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: writes.append((name, value)))

    result = routes_sources._config()

    assert len(result["youtube"]["videos"]) == 1
    video = result["youtube"]["videos"][0]
    assert video["video_id"] == "old-video-002"
    assert video["download_status"] == "downloaded"
    assert video["downloaded_path"] == "C:/Videos/old-video.mp4"
    assert video.get("legacy_history_only") is None
    assert video["video_id"] == "old-video-002"  # retain old inventory without blocking future reconciliation
    assert any(name == "config.json" for name, _ in writes)


def test_shared_inventory_keeps_videos_from_other_sources_after_refresh():
    existing = {
        "video-1": {"video_id": "video-1", "source_id": "source-a", "title": "A"},
        "video-2": {"video_id": "video-2", "source_id": "source-b", "title": "B"},
        "video-3": {"video_id": "video-3", "source_id": "source-c", "title": "C", "legacy_history_only": True},
    }

    result = routes_sources._shared_video_inventory(existing)

    assert {row["video_id"] for row in result} == {"video-1", "video-2", "video-3"}
    assert len(result) == 3


def test_startup_prints_canonical_persistence_locations():
    startup = (ROOT / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    config = (ROOT / "backend" / "app" / "core" / "config.py").read_text(encoding="utf-8")
    assert 'env["ADT_DATA_DIR"]' in startup
    assert 'self.database = self.database_dir / "ai_drone_trimmer.db"' in config
    assert 'self.data / "models"' in config
    assert startup.index("prepare_persistent_data.py") < startup.index('"--init-db"')


def test_migration_recovers_source_history_from_previous_conflict_archive(tmp_path):
    root = tmp_path / "DroneVideoPlatform_Rev55"
    target = tmp_path / "LocalAppData" / "DroneVideoPlatform" / "data"
    archive = target / "_migration_conflicts" / "20261124-120000"
    (target / "source_manager").mkdir(parents=True)
    (archive / "source_manager").mkdir(parents=True)
    (archive / "downloader" / "history").mkdir(parents=True)
    (target / "source_manager" / "config.json").write_text(
        json.dumps({"youtube": {"sources": [], "videos": []}}), encoding="utf-8"
    )
    (archive / "source_manager" / "config.json").write_text(
        json.dumps({"youtube": {
            "sources": [{"source_id": "archived-source", "scope": "streams"}],
            "videos": [{"video_id": "archived-video", "source_id": "archived-source"}],
        }}), encoding="utf-8"
    )
    (archive / "downloader" / "history" / "archived-batch.json").write_text(
        json.dumps({"id": "archived-batch", "created_at": "2026-11-23T10:00:00", "jobs": []}),
        encoding="utf-8",
    )
    root.mkdir(parents=True)

    result = subprocess.run([sys.executable, str(HELPER), "--root", str(root), "--target", str(target)],
                           capture_output=True, text=True, check=True)

    recovered = json.loads((target / "source_manager" / "config.json").read_text(encoding="utf-8"))
    assert recovered["youtube"]["sources"][0]["source_id"] == "archived-source"
    assert recovered["youtube"]["videos"][0]["video_id"] == "archived-video"
    assert (target / "downloader" / "history" / "archived-batch.json").is_file()
    assert "Arsip migrasi sebelumnya dipulihkan" in result.stdout


def test_operator_menu_delegates_to_single_canonical_launcher():
    menu = (ROOT / "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat").read_text(encoding="utf-8-sig")
    start = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    assert 'call "%~dp0start.bat" /menu' in menu
    assert "launch_application.ps1" in start
    assert r"backend\.venv\Scripts\python.exe" not in menu
    assert not (ROOT / "start-dev.bat").exists()
