from __future__ import annotations

import json
from pathlib import Path

from app.core.config import APP_VERSION
from app.core.release_identity import RECOVERY_REVISION
from scripts.ops import startup

ROOT = Path(__file__).resolve().parents[2]


def test_frontend_backend_and_lockfile_versions_are_identical():
    frontend = ROOT / "frontend"
    package = json.loads((frontend / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((frontend / "package-lock.json").read_text(encoding="utf-8"))
    assert APP_VERSION == package["version"] == lock["version"] == lock["packages"][""]["version"]


def test_launcher_health_contract_accepts_current_backend_version():
    payload = {
        "status": "ok",
        "app": "Drone Video Platform",
        "version": APP_VERSION,
        "installation_id": startup.expected_installation_id(),
        "frontend_source_fingerprint": startup.expected_frontend_source_fingerprint(),
        "recovery_revision": RECOVERY_REVISION,
        "admission_runtime": {"helper_available": True,
                              "module_file": str((startup.BACKEND / "app" / "core" / "uaip" / "admission.py").resolve()),
                              "aging_seconds": 900},
    }
    assert startup.health_contract_error(
        payload, APP_VERSION, startup.expected_installation_id(),
        startup.expected_frontend_source_fingerprint(),
    ) is None


def test_launcher_health_contract_rejects_a_stale_backend_version():
    payload = {"status": "ok", "app": "Drone Video Platform", "version": "2.91.6"}
    error = startup.health_contract_error(payload, APP_VERSION)
    assert error and "versi backend tidak cocok" in error
    assert APP_VERSION in error and "2.91.6" in error


def test_direct_launcher_has_explicit_health_window_and_diagnostics():
    source = (ROOT / "scripts" / "ops" / "launch_application.ps1").read_text(encoding="utf-8-sig")
    assert "AddSeconds($WaitSeconds)" in source
    assert "startup-state historis dari root lain" in source
    assert "Show-DvpLogTail" in source
    assert "Get-DvpHealthyBackend" in source and "/api/live" in source
    assert "start_managed_hidden.ps1" in source


def test_fastapi_liveness_payload_reports_the_current_release_identity():
    import asyncio
    from app.main import liveness

    payload = asyncio.run(liveness())
    assert payload["app"] == "Drone Video Platform"
    assert payload["status"] == "ok"
    assert payload["version"] == APP_VERSION
    assert payload["installation_id"] == startup.expected_installation_id()
    assert payload["recovery_revision"] == RECOVERY_REVISION
    assert payload["admission_runtime"]["helper_available"] is True
    assert Path(payload["admission_runtime"]["module_file"]).resolve() == (startup.BACKEND / "app" / "core" / "uaip" / "admission.py").resolve()


def test_startup_state_persists_release_version_and_frontend_fingerprint(tmp_path, monkeypatch):
    monkeypatch.setattr(startup, "user_log_root", lambda: tmp_path / "logs")
    launcher = startup.Launcher({
        "DVP_APP_VERSION": APP_VERSION,
        "DVP_FRONTEND_SOURCE_FINGERPRINT": startup.expected_frontend_source_fingerprint(),
    }, tmp_path / "logs" / "startup.log")
    startup.set_state(launcher, "ready", port=8000)
    state = json.loads((tmp_path / "logs" / "startup-state.json").read_text(encoding="utf-8"))
    assert state["app_version"] == APP_VERSION
    assert state["frontend_source_fingerprint"] == startup.expected_frontend_source_fingerprint()


def test_windows_launchers_require_version_and_frontend_fingerprint():
    scripts = ROOT / "scripts" / "ops"
    expected_version_contracts = {
        "launch_application.ps1": "$live.version -ne $script:expectedVersion",
        "run_managed.ps1": "$h.version -eq $s.app_version",
        "status_24_7.ps1": "$health.version -eq $state.app_version",
    }
    for name, version_contract in expected_version_contracts.items():
        source = (scripts / name).read_text(encoding="utf-8-sig")
        assert version_contract in source
        assert "frontend_source_fingerprint" in source



def test_health_route_contains_the_same_admission_identity_required_by_launcher():
    from app.api.routes_core import health

    payload = health()
    assert payload["status"] == "ok"
    assert payload["admission_runtime"]["helper_available"] is True
    assert Path(payload["admission_runtime"]["module_file"]).resolve() == (
        startup.BACKEND / "app" / "core" / "uaip" / "admission.py"
    ).resolve()
    assert startup.health_contract_error(
        payload, APP_VERSION, startup.expected_installation_id(),
        startup.expected_frontend_source_fingerprint(),
    ) is None



def test_installer_lock_serializes_concurrent_repair_attempts(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(startup, "stop_requested", lambda: False)
    lock_path = tmp_path / "shared-installer.lock"
    second_entered = []

    def second_attempt():
        with startup.installation_lock(lock_path) as acquired:
            second_entered.append(acquired)

    with startup.installation_lock(lock_path) as acquired:
        assert acquired is True
        worker = threading.Thread(target=second_attempt)
        worker.start()
        time.sleep(0.15)
        assert second_entered == []

    worker.join(timeout=5)
    assert second_entered == [True]



def test_24_7_auto_start_is_an_optional_command_of_the_single_controller():
    start = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    install = (ROOT / "scripts" / "ops" / "install_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "install-24-7" in start
    assert "install_24_7.ps1" in start
    assert "<LogonTrigger>" in install and "<LogonType>InteractiveToken</LogonType>" in install
    assert "<LogonTrigger>" in install and "<LogonType>InteractiveToken</LogonType>" in install
    assert {p.name for p in ROOT.glob("*.bat")} == {"start.bat", "stop.bat", "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat", "SETUP_AI_STACK.bat"}
    assert [p.name for p in ROOT.glob("DroneVideoPlatform_Rev*.bat")] == ["DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat"]
    assert not (ROOT / "START_24_7.bat").exists()
