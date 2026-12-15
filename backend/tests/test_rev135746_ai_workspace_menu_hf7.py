from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "scripts" / "ops"


def test_ai_manager_has_isolated_workspace_when_main_storage_is_missing():
    manager = (OPS / "ai_setup_menu.ps1").read_text(encoding="utf-8-sig")
    assert "Set-DvpStorageEnvironment -ReadOnly" in manager
    assert "AI-Standalone" in manager
    assert "GUNAKAN-LOKASI-TERPISAH" in manager
    assert "Initialize-DvpAiProvisioningWorkspace" in manager
    assert "backend-venv tidak pernah disentuh" in manager


def test_ai_probe_and_cli_never_call_paths_ensure_or_repin_main_storage():
    probe = (OPS / "ai_control_probe.py").read_text(encoding="utf-8")
    cli = (OPS / "ai_provision_cli.py").read_text(encoding="utf-8")
    assert "paths.ensure()" not in probe
    assert "paths.ensure()" not in cli
    assert "main_storage_anchor_modified" in probe
    assert "required_dirs" in cli
    assert "store.init_db()" in cli


def test_ai_status_is_read_only_when_no_provisioning_ledger_exists():
    cli = (OPS / "ai_provision_cli.py").read_text(encoding="utf-8")
    assert "ledger belum tersedia" in cli
    assert "status-only" in cli


def test_scheduler_repair_uses_release_local_portable_storage_without_password():
    installer = (OPS / "install_24_7.ps1").read_text(encoding="utf-8-sig")
    resolver = (OPS / "resolve_storage.ps1").read_text(encoding="utf-8-sig")
    assert "DVP_PORTABLE_MODE" in resolver and "DVP_PORTABLE_ROOT" in resolver
    assert "InteractiveToken" in installer and "-Password" not in installer
    assert "Remove-KnownStaleTask $wakeTaskName" in installer
    assert "WorkingDirectory>$rootXml</WorkingDirectory>" in installer


def test_storage_discovery_has_both_directory_and_time_budget():
    resolver = (OPS / "resolve_storage.ps1").read_text(encoding="utf-8-sig")
    assert "$maxDirectories = 2500" in resolver
    assert "$maxDepth = 6" in resolver
    assert "$scanClock.Elapsed.TotalSeconds -lt 12" in resolver


def test_hf8_ai_workspace_does_not_assign_powershell_home_or_force_standalone():
    import re

    manager = (OPS / "ai_setup_menu.ps1").read_text(encoding="utf-8-sig")
    assert "$resolvedHome = [string]$env:DVP_HOME" in manager
    assert "$resolvedData = [string]$env:DVP_DATA_DIR" in manager
    assert re.search(r"\$home\s*=", manager, re.IGNORECASE) is None
    assert "Set-DvpStorageEnvironment -ReadOnly" in manager
    assert "DVP_AI_CONTROL_PYTHON_OK" in manager


def test_hf8_ai_probe_reads_exit_code_after_refresh_and_requires_success_marker():
    manager = (OPS / "ai_setup_menu.ps1").read_text(encoding="utf-8-sig")
    assert "$process.WaitForExit()" in manager
    assert "$process.Refresh()" in manager
    assert "$exitCode = [int]$process.ExitCode" in manager
    assert "$stdoutText -match 'DVP_AI_CONTROL_PYTHON_OK'" in manager
    assert "Control-plane Python exit code:" in manager


def test_hf8_frontend_repair_launcher_is_decommissioned_to_prevent_duplicate_workers():
    repair = (OPS / "frontend_repair_launcher.ps1").read_text(encoding="utf-8-sig")
    startup = (OPS / "startup.py").read_text(encoding="utf-8")
    assert "DEPRECATED" in repair
    assert "tidak membuat proses npm/Vite kedua" in repair
    assert "start_frontend_repair_in_background" in startup


def test_hf8_release_manifest_matches_active_build_and_package_name():
    import re

    root = Path(__file__).resolve().parents[2]
    version = (root / "VERSION.txt").read_text(encoding="utf-8")
    manifest = (root / "RELEASE_MANIFEST.md").read_text(encoding="utf-8")
    build = next(line.split(":", 1)[1].strip() for line in version.splitlines() if line.startswith("Build identity:"))
    recovery = next(line.split(":", 1)[1].strip() for line in version.splitlines() if line.startswith("Recovery revision:"))
    assert build in manifest
    assert f"| Recovery revision | {recovery} |" in manifest
    assert "DroneVideoPlatform_Rev135.76.8_Patch45_HF25.zip" in manifest
    assert len(re.findall(r"^- Application version:", manifest, re.MULTILINE)) == 1
