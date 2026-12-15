from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]

from scripts.ops import portable_workspace, startup

BUILD = "Rev135.76.8-patch49-hf29-postgres-source-queue-and-critical-history-recovery"
LAUNCHER = "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat"


def _make_dependency_tree(path: Path) -> None:
    entries = (
        "vite/bin/vite.js",
        "@vitejs/plugin-react/package.json",
        "@tailwindcss/vite/package.json",
        "react/package.json",
        "react-dom/package.json",
        "lucide-react/package.json",
        "typescript/package.json",
        "esbuild/bin/esbuild",
    )
    for entry in entries:
        target = path / entry
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}\n", encoding="utf-8")


def test_portable_migration_recognizes_only_exact_live_parent_owner(tmp_path, monkeypatch):
    root = tmp_path / "D" / "DVP-Patch45"
    home = root / ".dvp"
    runner = root / "scripts" / "ops" / "run_managed.ps1"
    runner.parent.mkdir(parents=True)
    runner.write_text("# runner", encoding="utf-8")
    owner = {
        "schema": 3,
        "pid": 4321,
        "root": str(root),
        "runner": str(runner),
        "owner_token": "session-token-45",
    }
    logs = home / "logs"
    logs.mkdir(parents=True)
    (logs / "managed-owner.lock").write_bytes(b"0")
    (logs / "managed-owner.json").write_text(json.dumps(owner), encoding="utf-8")

    monkeypatch.setenv("DVP_MANAGED_OWNER_PID", "4321")
    monkeypatch.setenv("DVP_MANAGED_OWNER_ROOT", str(root))
    monkeypatch.setenv("DVP_MANAGED_OWNER_TOKEN", "session-token-45")
    monkeypatch.setattr(portable_workspace, "_pid_is_running", lambda pid: pid == 4321)

    assert portable_workspace._is_current_managed_owner(owner, home) is True
    monkeypatch.setenv("DVP_MANAGED_OWNER_TOKEN", "different-session")
    assert portable_workspace._is_current_managed_owner(owner, home) is False
    monkeypatch.setenv("DVP_MANAGED_OWNER_TOKEN", "session-token-45")
    monkeypatch.setenv("DVP_MANAGED_OWNER_ROOT", str(tmp_path / "other-release"))
    assert portable_workspace._is_current_managed_owner(owner, home) is False


def test_frontend_cache_uses_copy_fallback_when_junction_creation_fails(tmp_path, monkeypatch):
    store = tmp_path / "cache" / "node_modules"
    current = tmp_path / "frontend" / "node_modules"
    _make_dependency_tree(store)
    current.mkdir(parents=True)
    (current / "previous-active-tree.txt").write_text("preserve me", encoding="utf-8")

    def junction_failure(_link, _target):
        raise OSError("ERROR_INVALID_NAME from mklink")

    monkeypatch.setattr(startup, "_create_directory_link", junction_failure)
    mode = startup._attach_cached_node_modules(current, store)

    assert mode == "copy_fallback"
    assert (current / "vite/bin/vite.js").is_file()
    backups = list(current.parent.glob("node_modules.previous-*"))
    assert backups and (backups[0] / "previous-active-tree.txt").read_text(encoding="utf-8") == "preserve me"
    # A later copy-fallback repair retains one known-good backup, not an unbounded series.
    startup._attach_cached_node_modules(current, store)
    assert len(list(current.parent.glob("node_modules.previous-*"))) == 1


def test_youtube_bridge_cache_uses_copy_fallback_when_junction_is_blocked(tmp_path, monkeypatch):
    store = tmp_path / "cache" / "node_modules"
    current = tmp_path / "backend" / "youtube_bridge" / "node_modules"
    package = store / "youtubei.js" / "package.json"
    package.parent.mkdir(parents=True)
    package.write_text(json.dumps({"version": "13.0.0"}), encoding="utf-8")
    current.mkdir(parents=True)
    (current / "old.txt").write_text("keep until attach", encoding="utf-8")
    monkeypatch.setattr(startup, "_create_directory_link", lambda *_: (_ for _ in ()).throw(OSError("junction blocked")))

    mode = startup._attach_cached_dependency_tree(
        current, store,
        lambda path: json.loads((path / "youtubei.js" / "package.json").read_text(encoding="utf-8"))["version"] == "13.0.0",
    )
    assert mode == "copy_fallback"
    assert (current / "youtubei.js" / "package.json").is_file()
    backups = list(current.parent.glob("node_modules.previous-*"))
    assert len(backups) == 1 and (backups[0] / "old.txt").is_file()


def test_frontend_cache_restores_previous_tree_if_junction_and_copy_fail(tmp_path, monkeypatch):
    store = tmp_path / "cache" / "node_modules"
    current = tmp_path / "frontend" / "node_modules"
    _make_dependency_tree(store)
    current.mkdir(parents=True)
    (current / "previous-active-tree.txt").write_text("preserve me", encoding="utf-8")
    monkeypatch.setattr(startup, "_create_directory_link", lambda *_: (_ for _ in ()).throw(OSError("junction blocked")))
    monkeypatch.setattr(startup.shutil, "copytree", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("copy blocked")))

    import pytest
    with pytest.raises(RuntimeError, match="copy fallback gagal"):
        startup._attach_cached_node_modules(current, store)
    assert (current / "previous-active-tree.txt").read_text(encoding="utf-8") == "preserve me"


def test_frontend_diagnostic_does_not_mislabel_junction_failure_as_vite_build():
    launcher = SimpleNamespace(
        last_command_output="Gagal membuat junction dependency (exit=1): ERROR_INVALID_NAME",
        last_command_title="Memasang dependency frontend ke cache portable",
        last_spawn_error=None,
    )
    reason, diagnostic = startup._frontend_failure_details(launcher, "fallback")
    assert reason == "dependency_cache_attach_failed"
    assert "ERROR_INVALID_NAME" in diagnostic


def test_full_stop_is_dvp_scoped_and_cleans_only_verified_runtime_locks():
    stop = (ROOT / "scripts/ops/stop_24_7.ps1").read_text(encoding="utf-8")
    start = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    assert "Write-DvpStopMarker 'manual_stop'" in stop
    assert "Stop-ScheduledTask" in stop and "Disable-ScheduledTask" in stop
    assert "taskkill.exe" in stop and "/T /F" in stop
    assert "Get-DvpOwnedProcessSet" in stop and "Test-DvpProcessCommand" in stop
    assert "Test-DvpProcessSnapshot" in stop and "PID-reuse kill" in stop
    assert "state.backend_pid" in stop and "ExecutablePath" in stop
    assert "Remove-DvpUnlockedRuntimeFiles" in stop and "Remove-DvpStaleFrontendStages" in stop
    assert "Get-DvpOwnerRoots" in stop and "Get-ScheduledTask -TaskName $spec.Name" in stop
    assert "DroneVideoPlatform_Rev" in stop and "Get-DvpProcessInventory" in stop
    assert "Write-DvpStopMarkerAt $oldLogDir" in stop and "metadataDirs" in stop
    assert "run_managed|run_backend_managed" in stop and "oldLogs 'managed-owner.lock'" in stop
    assert "oldLogs 'lifecycle-control.lock'" in stop
    assert "stop.request" in stop and "stop-verified.json" in stop
    assert "taskkill /IM" not in stop and "Stop-Process -Name" not in stop
    assert "database" in stop and "source_videos" in stop and "backups" in stop
    assert "STOP penuh" in start and "force-stop pohon proses DVP" in start


def test_scheduler_repair_verifies_current_runner_and_working_directory():
    scheduler = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "Assert-TaskTargetsCurrentRelease" in scheduler
    assert "Get-TaskActionInfo" in scheduler
    assert "Get-DvpTaskActionSummary $Task" in scheduler
    assert "WorkingDirectory salah" in scheduler
    assert "Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force" in scheduler


def test_patch45_release_identity_and_video_only_module_are_preserved():
    identity = (ROOT / "backend/app/core/release_identity.py").read_text(encoding="utf-8")
    version = (ROOT / "VERSION.txt").read_text(encoding="utf-8")
    start = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    launchers = sorted(p.name for p in ROOT.glob("DroneVideoPlatform_Rev*.bat"))
    assert BUILD in identity and BUILD in version and BUILD in start
    assert launchers == [LAUNCHER]
    assert (ROOT / "backend/app/services/transport/autonomy.py").is_file()
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    assert package["allowScripts"] == {"esbuild@0.25.12": True}
    assert "Patch44 — Auto Video-Only Compatibility" in (ROOT / "RELEASE_MANIFEST.md").read_text(encoding="utf-8")



def test_corrupt_legacy_operational_database_is_archived_not_restored(tmp_path, monkeypatch):
    import sqlite3
    root = tmp_path / "DVP"
    home = root / ".dvp"
    data = home / "data"
    data.mkdir(parents=True)
    # Fresh package may contain only empty scaffold directories.
    (data / "database").mkdir()
    legacy = tmp_path / "AppData" / "DroneVideoPlatform"
    legacy_data = legacy / "data"
    (legacy_data / "database").mkdir(parents=True)
    corrupt = legacy_data / "database" / "ai_drone_trimmer.db"
    corrupt.write_bytes(b"not a sqlite database")
    anchor = tmp_path / "AppData" / "DroneVideoPlatform" / "storage-location.json"
    anchor.parent.mkdir(parents=True, exist_ok=True)
    anchor.write_text(json.dumps({"schema": 1, "home": str(legacy), "data": str(legacy_data)}), encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData"))
    monkeypatch.setattr(portable_workspace, "_check_old_runtime_stopped", lambda *_: None)
    result = portable_workspace.prepare(root, home, data)
    assert result["state"] == "prepared"
    assert not (data / "database" / "ai_drone_trimmer.db").exists()
    archived = list((home / "backups").glob("legacy-reset-*/legacy-home/data/database/ai_drone_trimmer.db"))
    assert archived and archived[0].read_bytes() == b"not a sqlite database"
    assert any(x.get("kind") == "corrupt-legacy-db-quarantined" for x in result["archived_sources"])
