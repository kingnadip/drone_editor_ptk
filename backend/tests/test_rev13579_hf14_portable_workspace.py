from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.storage_layout import resolve_storage_layout
from app.core import storage_integrity
from scripts.ops import portable_workspace

BUILD = "Rev135.76.8-patch45-hf25-startup-stop-recovery"


def _make_db(path: Path, *, projects: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as con:
        if projects:
            con.execute("CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT)")
            con.execute("INSERT INTO projects(name) VALUES ('Bundled legacy project')")
        else:
            con.execute("CREATE TABLE provisioning_state(id INTEGER PRIMARY KEY, state TEXT)")
            con.execute("INSERT INTO provisioning_state(state) VALUES ('ready')")


def test_portable_layout_ignores_old_appdata_anchor_and_inherited_paths(tmp_path):
    root = tmp_path / "D" / "DroneVideoPlatform"
    old_home = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local" / "DVP"
    local = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local"
    anchor = local / "DroneVideoPlatform" / "storage-location.json"
    anchor.parent.mkdir(parents=True)
    anchor.write_text(json.dumps({"schema": 1, "home": str(old_home), "data": str(old_home / "data")}), encoding="utf-8")

    env = {
        "DVP_PORTABLE_MODE": "1",
        "DVP_PORTABLE_ROOT": str(root),
        "DVP_HOME": str(old_home),
        "DVP_DATA_DIR": str(old_home / "data"),
        "LOCALAPPDATA": str(local),
    }
    layout = resolve_storage_layout(env=env, app_root=root, anchor_path=anchor)
    assert layout.home == root / ".dvp"
    assert layout.data == root / ".dvp" / "data"
    assert layout.runtime == root / ".dvp" / "runtime"
    assert layout.python_env == root / ".dvp" / "runtime" / "backend-venv"
    assert layout.logs == root / ".dvp" / "logs"
    assert layout.secrets == root / ".dvp" / "secrets"
    assert layout.environment()["DVP_PORTABLE_MODE"] == "1"
    layout.ensure()
    assert anchor.read_text(encoding="utf-8").find(str(old_home)) >= 0, "portable mode must not rewrite the old global anchor"
    assert layout.data.is_dir()


def test_portable_integrity_ignores_retired_roots_and_non_project_state(tmp_path, monkeypatch):
    root = tmp_path / "D" / "DroneVideoPlatform"
    active = root / ".dvp" / "data"
    old_data = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local" / "DVP" / "data"
    old_data.mkdir(parents=True)
    _make_db(old_data / "database" / "ai_drone_trimmer.db", projects=True)
    active.mkdir(parents=True)
    _make_db(active / "database" / "uaip_control_plane.sqlite3")
    (active / "monitoring").mkdir()
    (active / "monitoring" / "nodes.json").write_text('{"nodes":[]}', encoding="utf-8")
    (active / "multipc").mkdir()
    (active / "multipc" / "identity.json").write_text('{"pc_id":"pc-a"}', encoding="utf-8")
    (active / "secrets").mkdir()
    (active / "secrets" / "strategy.dpapi.json").write_text('{"encrypted":true}', encoding="utf-8")
    monkeypatch.setenv("DVP_PORTABLE_MODE", "1")
    monkeypatch.setenv("DVP_PORTABLE_ROOT", str(root))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "C" / "Users" / "operator" / "AppData" / "Local"))
    assert storage_integrity._candidate_data_roots(active) == [active.resolve()]
    result = storage_integrity.preflight(active, active / "database" / "ai_drone_trimmer.db")
    assert result["state"] == "first_install"


def test_first_portable_prepare_archives_legacy_projects_and_restores_only_non_project_state(tmp_path, monkeypatch):
    root = tmp_path / "D" / "DroneVideoPlatform"
    home = root / ".dvp"
    data = home / "data"
    old_home = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local" / "DVP"
    old_data = old_home / "data"
    local = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local"
    anchor = local / "DroneVideoPlatform" / "storage-location.json"
    anchor.parent.mkdir(parents=True)
    anchor.write_text(json.dumps({"schema": 1, "home": str(old_home), "data": str(old_data)}), encoding="utf-8")

    _make_db(old_data / "database" / "ai_drone_trimmer.db", projects=True)
    _make_db(old_data / "database" / "uaip_control_plane.sqlite3")
    (old_data / "monitoring").mkdir(parents=True)
    (old_data / "monitoring" / "nodes.json").write_text('{"nodes":["node-a"]}', encoding="utf-8")
    (old_data / "multipc").mkdir(parents=True)
    (old_data / "multipc" / "identity.json").write_text('{"pc_id":"pc-a"}', encoding="utf-8")
    (old_data / "multipc" / "outbox").mkdir()
    (old_data / "multipc" / "outbox" / "stale.json").write_text('{"stale":true}', encoding="utf-8")
    (old_data / "secrets").mkdir()
    (old_data / "secrets" / "strategy.dpapi.json").write_text('{"encrypted":true}', encoding="utf-8")
    (old_home / "secrets").mkdir(parents=True)
    (old_home / "secrets" / "telegram.dpapi.json").write_text('{"dpapi":"ciphertext"}', encoding="utf-8")

    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(portable_workspace, "_check_old_runtime_stopped", lambda _home: None)
    result = portable_workspace.prepare(root, home, data)

    assert result["state"] == "prepared"
    assert not old_data.exists(), "old active data directory is retired only after archive verification"
    assert not old_home.exists(), "old AppData DVP home is retired after full verified archive"
    assert not anchor.parent.exists(), "legacy AppData anchor/control folder is retired after verified archive"
    assert not (data / "database" / "ai_drone_trimmer.db").exists(), "project database must not be reloaded"
    assert not (data / "database" / "uaip_control_plane.sqlite3").exists(), "old absolute-path provisioning ledger must be archive-only"
    assert (data / "monitoring" / "nodes.json").is_file()
    assert (data / "multipc" / "identity.json").is_file()
    assert not (data / "multipc" / "outbox" / "stale.json").exists(), "stale runtime queues are not restored"
    assert (data / "secrets" / "strategy.dpapi.json").is_file()
    assert (home / "secrets" / "telegram.dpapi.json").is_file()
    archive = Path(result["archive"])
    assert (archive / "legacy-home" / "data" / "database" / "ai_drone_trimmer.db").is_file()
    assert (archive / "legacy-home" / "data" / "database" / "uaip_control_plane.sqlite3").is_file()
    assert (archive / "legacy-control" / "storage-location.json").is_file()
    assert (home / "portable-workspace-v1.json").is_file()
    assert result["operational_database"].startswith("empty")
    assert any(item.get("kind") == "ledger-archived-reset" for item in result["preserved"])


def test_portable_scheduler_has_no_password_or_periodic_wake_task():
    scheduler = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    start = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    assert "<LogonType>InteractiveToken</LogonType>" in scheduler
    assert "<WakeToRun>false</WakeToRun>" in scheduler
    assert "<LogonTrigger>" in scheduler and "Power-Troubleshooter" in scheduler
    assert "Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force" in scheduler
    assert "-Password" not in scheduler and "Read-Host.*password" not in scheduler
    assert "Remove-KnownStaleTask $wakeTaskName" in scheduler
    assert "TimeTrigger" not in scheduler and "<TimeTrigger>" not in scheduler
    assert "ensure_admin" not in start and "RunAs" not in start
    assert "tanpa password Windows" in start


def test_frontend_repair_has_one_owner_and_portable_paths_are_consistent():
    launcher = (ROOT / "scripts/ops/launch_application.ps1").read_text(encoding="utf-8-sig")
    dashboard = (ROOT / "scripts/ops/run_managed.ps1").read_text(encoding="utf-8-sig")
    resolver = (ROOT / "scripts/ops/resolve_storage.ps1").read_text(encoding="utf-8-sig")
    startup = (ROOT / "scripts/ops/startup.py").read_text(encoding="utf-8")
    assert "Start-DvpFrontendRepairIfNeeded" not in launcher
    assert "Start-DvpFrontendRepairIfNeeded" not in dashboard
    assert "DVP_AUTO_FRONTEND_REPAIR = '0'" in dashboard
    assert "DVP_PORTABLE_MODE" in resolver and "DVP_PORTABLE_ROOT" in resolver
    assert "portable_workspace.py" in startup
    assert "legacy tidak diimpor ulang" in startup


def test_release_launcher_is_single_and_package_is_portable():
    launchers = sorted(path.name for path in ROOT.glob("DroneVideoPlatform_Rev*.bat"))
    assert launchers == ["DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat"]
    marker = json.loads((ROOT / "DVP_PORTABLE_MODE.json").read_text(encoding="utf-8"))
    assert marker["mode"] == "portable"
    assert marker["storage_root"] == ".dvp"
    assert BUILD in (ROOT / "start.bat").read_text(encoding="utf-8-sig")


def test_portable_reset_blocks_without_touching_old_home_when_old_backend_is_active(tmp_path, monkeypatch):
    root = tmp_path / "D" / "DroneVideoPlatform"
    home = root / ".dvp"
    data = home / "data"
    old_home = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local" / "DVP"
    old_data = old_home / "data"
    local = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local"
    anchor = local / "DroneVideoPlatform" / "storage-location.json"
    anchor.parent.mkdir(parents=True)
    anchor.write_text(json.dumps({"schema": 1, "home": str(old_home), "data": str(old_data)}), encoding="utf-8")
    _make_db(old_data / "database" / "ai_drone_trimmer.db", projects=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local))

    def active(_home):
        raise RuntimeError("old supervisor still active")

    monkeypatch.setattr(portable_workspace, "_check_old_runtime_stopped", active)
    import pytest
    with pytest.raises(RuntimeError, match="old supervisor still active"):
        portable_workspace.prepare(root, home, data)
    assert old_home.is_dir()
    assert (old_data / "database" / "ai_drone_trimmer.db").is_file()
    assert anchor.is_file()
    assert not (home / "portable-workspace-v1.json").exists()


def test_portable_reset_blocks_when_archive_space_is_insufficient(tmp_path, monkeypatch):
    root = tmp_path / "D" / "DroneVideoPlatform"
    home = root / ".dvp"
    data = home / "data"
    old_home = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local" / "DVP"
    old_data = old_home / "data"
    local = tmp_path / "C" / "Users" / "operator" / "AppData" / "Local"
    anchor = local / "DroneVideoPlatform" / "storage-location.json"
    anchor.parent.mkdir(parents=True)
    anchor.write_text(json.dumps({"schema": 1, "home": str(old_home), "data": str(old_data)}), encoding="utf-8")
    (old_home / "runtime").mkdir(parents=True)
    (old_home / "runtime" / "large-cache.bin").write_bytes(b"x" * 4096)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(portable_workspace, "_check_old_runtime_stopped", lambda _home: None)
    original_disk_usage = portable_workspace.shutil.disk_usage
    monkeypatch.setattr(portable_workspace.shutil, "disk_usage", lambda _path: type("Usage", (), {"free": 1})())
    import pytest
    with pytest.raises(RuntimeError, match="Ruang kosong D:"):
        portable_workspace.prepare(root, home, data)
    assert old_home.is_dir()
    assert (old_home / "runtime" / "large-cache.bin").is_file()
    assert anchor.is_file()
    assert not (home / "portable-workspace-v1.json").exists()
    monkeypatch.setattr(portable_workspace.shutil, "disk_usage", original_disk_usage)


def test_hf17_auto_provisioning_uses_standalone_worker_before_api_and_keeps_agpl_explicit():
    config = json.loads((ROOT / "config/uaip/provisioning.json").read_text(encoding="utf-8"))
    source = (ROOT / "backend/app/core/uaip/provisioning.py").read_text(encoding="utf-8")
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    worker = (ROOT / "scripts/ops/ai_provision_worker.py").read_text(encoding="utf-8")
    assert config["automatic_provisioning"] is True
    assert config["execution_mode"] == "standalone_worker"
    assert config["auto_start_profile"] == "all_safe"
    assert "launch_standalone_worker" in source
    assert "standalone_worker" in main
    assert "blocked_license" in worker
    assert "AGPL" not in config["auto_start_profile"]


def test_portable_lock_permission_error_reports_active_owner_without_touching_legacy(tmp_path, monkeypatch):
    old_home = tmp_path / "old" / ".dvp"
    logs = old_home / "logs"
    logs.mkdir(parents=True)
    lock = logs / "managed-owner.lock"
    lock.write_bytes(b"0")
    (logs / "managed-owner.json").write_text(json.dumps({"pid": 1234, "root": "D:/DroneVideoPlatform_Patch40"}), encoding="utf-8")
    original_open = Path.open
    def denied_open(self, *args, **kwargs):
        if self == lock:
            raise PermissionError("sharing violation")
        return original_open(self, *args, **kwargs)
    monkeypatch.setattr(Path, "open", denied_open)
    monkeypatch.setattr(portable_workspace, "_pid_is_running", lambda pid: True)
    import pytest
    with pytest.raises(RuntimeError, match=r"PID=1234.*Patch40"):
        portable_workspace._check_old_runtime_stopped(old_home)
    assert lock.is_file()
    assert (logs / "managed-owner.json").is_file()


def test_all_safe_profile_excludes_manual_only_coco_annotations():
    from app.core.uaip import provisioning
    specs = {
        "normal": {"item_id": "normal", "license": "Apache-2.0"},
        "coco_val2017_dataset": {"item_id": "coco_val2017_dataset", "license": "CC BY 4.0", "all_safe": False},
        "agpl": {"item_id": "agpl", "license": "AGPL-3.0"},
    }
    assert provisioning.operator_profile_item_ids("all_safe", specs) == {"normal"}
