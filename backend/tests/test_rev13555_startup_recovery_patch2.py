from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "scripts" / "ops"


def test_task_scheduler_actions_are_read_from_exported_xml_not_com_arrays():
    helper = (OPS / "task_action_helpers.ps1").read_text(encoding="utf-8-sig")
    install = (OPS / "install_24_7.ps1").read_text(encoding="utf-8-sig")
    stop = (OPS / "stop_24_7.ps1").read_text(encoding="utf-8-sig")
    retire = (OPS / "retire_legacy_automation.ps1").read_text(encoding="utf-8-sig")
    wake = (OPS / "wake_recovery.ps1").read_text(encoding="utf-8-sig")

    assert "Export-ScheduledTask" in helper
    assert "SelectNodes(\"//*[local-name()='Exec']\")" in helper
    for source in (install, stop, retire, wake):
        assert "GetRunningTasks(" not in source
    # COM is used only to register the LocalSystem task with TASK_LOGON_SERVICE_ACCOUNT=5;
    # action inspection still comes from Export-ScheduledTask XML helpers.
    assert "Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force" in install
    assert "Remove-KnownStaleTask $wakeTaskName" in install
    assert "Get-TaskActionInfo" in install and "Get-DvpTaskActionSummary" in stop
    assert "managed-owner.lock" in install and "backend-instance.lock" in install


def test_direct_startup_requires_matching_live_identity_and_reports_runner_logs():
    direct = (OPS / "launch_application.ps1").read_text(encoding="utf-8-sig")
    host = (OPS / "managed_startup_host.ps1").read_text(encoding="utf-8-sig")
    assert "Get-DvpHealthyBackend" in direct
    assert "Invoke-RestMethod" in direct and "/api/live" in direct
    assert "exit 3" in direct
    assert "last-startup-runner-failure.json" in direct or "last-startup-runner-failure.json" in host
    assert "Write-RunnerFailure" in host


def test_operator_start_forces_dashboard_open_after_health_probe():
    direct = (OPS / "launch_application.ps1").read_text(encoding="utf-8-sig")
    browser = (OPS / "browser_launch.ps1").read_text(encoding="utf-8-sig")
    assert "-Origin 'operator_start_request' -Force" in direct
    assert "[switch]$Force" in browser
    assert "if (-not $Force -and (Test-Path -LiteralPath $record))" in browser
    assert "Get-DvpDashboardTab" in browser and "chrome_window_reused_tab" in browser


def test_recovery_revision_and_launcher_build_marker_are_incremented():
    identity = (ROOT / "backend/app/core/release_identity.py").read_text(encoding="utf-8")
    version = (ROOT / "VERSION.txt").read_text(encoding="utf-8")
    request = (OPS / "launch_application.ps1").read_text(encoding="utf-8-sig")
    assert 'RECOVERY_REVISION = "135.76.8"' in identity
    assert "Recovery revision: 135.76.8" in version
    assert "Rev135.76.8-patch45-hf25-startup-stop-recovery" in request

def test_hidden_runner_logs_and_canonical_launcher_inventory():
    root = Path(__file__).resolve().parents[2]
    direct = (root / "scripts/ops/launch_application.ps1").read_text(encoding="utf-8-sig")
    starter = (root / "scripts/ops/start_managed_hidden.ps1").read_text(encoding="utf-8-sig")
    assert "Show-DvpRecentProgress" in direct
    assert "managed-runner.stderr.log" in direct
    host = (root / "scripts/ops/managed_startup_host.ps1").read_text(encoding="utf-8-sig")
    assert "Get-PreferredPythonExe" in host and "Write-RunnerFailure" in host
    assert "last-startup-runner-failure.json" in host
    assert not any(p.read_bytes().startswith(b"\xef\xbb\xbf") for p in root.rglob("*.bat"))
    assert "managed-fallback-guard.lock" in starter
    assert "-RedirectStandardOutput $attemptOut -RedirectStandardError $attemptErr" in starter
    assert """-File "' + $runner + '""" in starter
    assert "-Resume" not in starter, "guardian must not clear an operator STOP marker during child startup/recovery"
    assert "Merge-DvpAttemptLog $attemptOut $aggregateOut" in starter
    assert "managed-fallback.json" in starter and "runner_pid = $ChildPid" in starter
    assert starter.index("Write-DvpFallbackRecord -ChildPid $runnerPid") < starter.index("$process.WaitForExit()")
    status = (root / "scripts/ops/status_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "guardian_pid" in status and "runner_pid" in status
    assert {p.name for p in root.glob("*.bat")} == {
        "start.bat", "stop.bat", "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat", "SETUP_AI_STACK.bat",
    }
    versioned_menu = (root / "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat").read_text(encoding="utf-8-sig")
    assert 'call "%~dp0start.bat" /menu' in versioned_menu
    assert not (root / "DroneVideoPlatform.bat").exists()
    assert not (root / "scripts/legacy_launchers").exists()
    ai_manager = (root / "scripts/ops/ai_setup_menu.ps1").read_text(encoding="utf-8-sig")
    assert "runtime_install_lock.ps1" not in ai_manager
    assert "DVP_PYTHON_ENV" not in ai_manager
    assert "Move-Item" not in ai_manager
    assert "Test-AIControlPython" in ai_manager


def test_cross_release_owner_lock_and_supported_python_window():
    root = Path(__file__).resolve().parents[2]
    direct = (root / "scripts/ops/launch_application.ps1").read_text(encoding="utf-8-sig")
    runner = (root / "scripts/ops/run_managed.ps1").read_text(encoding="utf-8-sig")
    host = (root / "scripts/ops/managed_startup_host.ps1").read_text(encoding="utf-8-sig")
    starter = (root / "scripts/ops/start_managed_hidden.ps1").read_text(encoding="utf-8-sig")
    assert "[BLOCKED][OLD_SUPERVISOR]" in direct and "managed-owner.json" in direct
    assert "ownerMetadataPath" in runner and "started_at" in runner
    assert "sys.version_info < (3,13)" in host
    assert "Python 3.13+ is intentionally not used" in host
    assert "Test-DvpOwnerLockHeld" in starter
    assert "while (-not (Test-Path -LiteralPath $stopMarker))" in starter
    assert "[GUARD][RECOVERY]" in starter and "Start-Sleep -Seconds $slice" in starter
    assert "managed-fallback-guard.lock" in starter


def test_incompatible_python_venv_is_preserved_and_stop_sees_old_root():
    root = Path(__file__).resolve().parents[2]
    startup = (root / "scripts/ops/startup.py").read_text(encoding="utf-8")
    stop = (root / "scripts/ops/stop_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "actual_abi != expected_abi" in startup
    assert "venv interpreter ABI mismatch" in startup
    assert "VENV.rename(preserved)" in startup
    assert "managed-owner.json" in stop and "startup-state.json" in stop


def test_ai_installer_uses_same_supported_python_window():
    root = Path(__file__).resolve().parents[2]
    ai = (root / "scripts/ops/ai_setup_menu.ps1").read_text(encoding="utf-8-sig")
    manifest = __import__("json").loads((root / "bootstrap/runtime_manifest.json").read_text(encoding="utf-8"))
    assert "-3.12-64" in ai and "sys.version_info < (3,13)" in ai
    assert "Test-AIControlPython" in ai and "Get-SystemPython" in ai
    assert "DVP_PYTHON_ENV" not in ai and "Move-Item" not in ai
    assert manifest["python"]["tested_compatible"] == ["3.11", "3.12"]


def test_start_bat_explains_cross_release_lock_handover():
    root = Path(__file__).resolve().parents[2]
    bat = (root / "start.bat").read_text(encoding="utf-8")
    stop = (root / "scripts/ops/stop_24_7.ps1").read_text(encoding="utf-8-sig")
    assert 'if "%START_RC%"=="42" goto :handover_blocked' in bat
    assert "stop.bat" in bat
    assert "managed-owner.json" in stop


def test_lock_race_uses_live_owner_and_old_fallback_root():
    root = Path(__file__).resolve().parents[2]
    direct = (root / "scripts/ops/launch_application.ps1").read_text(encoding="utf-8-sig")
    status = (root / "scripts/ops/status_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "function Get-DvpLockOwnerRoot" in direct
    assert "managed-fallback.json" in direct
    assert "[BLOCKED][OLD_SUPERVISOR] Lock saat START race" in direct
    assert "powercfg /requests dilewati" in status
    assert "'/waketimers'" in status
