from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_start_bat_is_utf8_without_bom_and_has_valid_control_flow():
    raw = (ROOT / "start.bat").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.startswith(b"@echo off\r\n")
    text = raw.decode("utf-8")
    assert not re.search(r"(?im)^\s*goto\s*$", text)
    labels = re.findall(r"(?im)^\s*:([A-Za-z0-9_]+)\s*$", text)
    lowered = [label.lower() for label in labels]
    assert len(lowered) == len(set(lowered)), "duplicate batch labels are forbidden"
    available = set(lowered)
    targets = re.findall(r"(?i)\bgoto\s+:?([A-Za-z0-9_]+)", text)
    assert targets and all(target.lower() in available for target in targets)
    assert 'if not exist "%~dp0scripts\\ops\\launch_application.ps1" goto :bad_scripts' in text
    assert 'if "%START_RC%"=="42" goto :handover_blocked' in text
    assert len(re.findall(r"(?im)^:bad_scripts\s*$", text)) == 1
    assert len(re.findall(r"(?im)^:handover_blocked\s*$", text)) == 1
    assert re.search(r"(?im)^:handover_blocked\s*$", text).start() > re.search(r"(?im)^:success\s*$", text).start()


def test_launcher_preflight_checks_required_scripts_before_task_registration():
    start = (ROOT / "start.bat").read_text(encoding="utf-8")
    required = [
        "launch_application.ps1", "install_24_7.ps1", "managed_startup_host.ps1",
        "process_control_cli.ps1", "run_managed.ps1", "run_backend_managed.ps1",
        "dashboard_login.ps1", "start_managed_hidden.ps1",
        "status_24_7.ps1", "stop_24_7.ps1",
    ]
    for name in required:
        assert name in start
    assert start.index("Memeriksa direktori aplikasi") < start.index("Memulai supervisor lokal")
    install = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "<LogonTrigger>" in install and "<LogonType>InteractiveToken</LogonType>" in install
    assert "<LogonTrigger>" in install and "<LogonType>InteractiveToken</LogonType>" in install
    assert "Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force" in install
    assert "Start-ScheduledTask -TaskName $backendTaskName" in install


def test_patch23_release_identity_is_consistent():
    identity = (ROOT / "backend/app/core/release_identity.py").read_text(encoding="utf-8")
    version = (ROOT / "VERSION.txt").read_text(encoding="utf-8")
    launcher = (ROOT / "scripts/ops/launch_application.ps1").read_text(encoding="utf-8-sig")
    assert 'RECOVERY_REVISION = "135.76.8"' in identity
    assert "Recovery revision: 135.76.8" in version
    assert "Rev135.76.8-patch45-hf25-startup-stop-recovery" in version
    assert "Rev135.76.8-patch45-hf25-startup-stop-recovery" in launcher
