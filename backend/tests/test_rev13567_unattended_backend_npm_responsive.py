from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _startup_module():
    import sys
    ops = str(ROOT / "scripts" / "ops")
    if ops not in sys.path:
        sys.path.insert(0, ops)
    import startup
    return startup


def test_scheduler_splits_unattended_backend_from_interactive_dashboard():
    installer = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    backend = (ROOT / "scripts/ops/run_backend_managed.ps1").read_text(encoding="utf-8-sig")
    dashboard = (ROOT / "scripts/ops/dashboard_login.ps1").read_text(encoding="utf-8-sig")
    status = (ROOT / "scripts/ops/status_24_7.ps1").read_text(encoding="utf-8-sig")

    assert "DVP-UAIP-Backend-24x7" in installer
    assert "DVP-UAIP-Dashboard-AtLogOn" in installer
    assert "<LogonTrigger>" in installer and "<LogonType>InteractiveToken</LogonType>" in installer
    assert "<LogonTrigger>" in installer and "<LogonType>InteractiveToken</LogonType>" in installer
    assert '<Task version="1.4"' in installer
    assert "<Count>255</Count>" in installer and "<Interval>PT1M</Interval>" in installer
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in installer
    assert "<WakeToRun>false</WakeToRun>" in installer
    assert "Remove-KnownStaleTask $wakeTaskName" in installer
    assert "<Interval>PT5M</Interval>" not in installer
    assert "-RepetitionInterval" not in installer and "RTCWAKE 1" not in installer
    assert "DVP_AUTO_FRONTEND_REPAIR = '1'" in backend
    assert "DVP_AUTO_OPTIONAL_SETUP = '0'" in backend
    assert "DVP_DISABLE_BROWSER = '1'" in backend and "DVP_OPEN_BROWSER = '0'" in backend
    assert "$failureCount++" in backend and "exponential backoff" in backend
    assert "AtLogOn" in dashboard and "Start-ScheduledTask -TaskName 'DVP-UAIP-Backend-24x7'" in dashboard
    assert "-StartupTrigger -DashboardOnly" in installer
    assert "RefreshCredentials" in installer and "deprecated" in installer.lower()
    assert "/refresh-24-7-credentials" in (ROOT / "start.bat").read_text(encoding="utf-8")
    assert "dashboard-owner.lock" in (ROOT / "scripts/ops/run_managed.ps1").read_text(encoding="utf-8-sig")
    assert "LogonType" in status and "Triggers:" in status
    repair_launcher = (ROOT / "scripts/ops/frontend_repair_launcher.ps1").read_text(encoding="utf-8-sig")
    assert "$env:DVP_DISABLE_BROWSER =" not in repair_launcher
    assert "$env:DVP_OPEN_BROWSER =" not in repair_launcher
    assert "$env:DVP_NO_BROWSER =" not in repair_launcher
    assert "$sid" in installer and "Start-ScheduledTask -TaskName $dashboardTaskName" in installer


def test_backend_unattended_runner_does_not_start_npm_or_chrome():
    backend = (ROOT / "scripts/ops/run_backend_managed.ps1").read_text(encoding="utf-8-sig")
    host = (ROOT / "scripts/ops/managed_startup_host.ps1").read_text(encoding="utf-8-sig")
    startup = (ROOT / "scripts/ops/startup.py").read_text(encoding="utf-8")
    assert "DVP_AUTO_FRONTEND_REPAIR = '1'" in backend
    assert "DVP_AUTO_OPTIONAL_SETUP = '0'" in backend
    assert "DVP_NO_BROWSER = '1'" in backend
    assert "DVP_AUTO_FRONTEND_REPAIR = '1'" in backend
    assert "if (-not $env:DVP_AUTO_FRONTEND_REPAIR)" in host
    assert "start_frontend_repair_in_background(launcher)" in startup
    assert "deferred_until_user_logon" in startup
    assert "--frontend-repair-only" in startup


def test_spawn_sync_error_is_not_misclassified_as_lockfile_mismatch():
    startup = _startup_module()

    class FakeLauncher:
        last_command_output = (
            "npm error Error: spawnSync D:\\DroneVideoPlatform_Rev135.66.0\\frontend\\node_modules\\.bin\\vite\n"
            "npm error code UNKNOWN\nNode.js v26.13.1"
        )
        last_command_title = "Memasang dependency frontend (npm ci)"
        last_spawn_error = None

    reason, diagnostic = startup._frontend_failure_details(FakeLauncher(), "npm ci gagal")
    assert reason == "npm_process_spawn_failed"
    assert reason != "dependency_lock_mismatch"
    assert "spawn_path=" in diagnostic or "spawnSync" in diagnostic


def test_explicit_npm_lock_sync_error_is_classified_as_lock_mismatch():
    startup = _startup_module()

    class FakeLauncher:
        last_command_output = (
            "npm error code EUSAGE\n"
            "npm ci can only install packages when your package.json and package-lock.json are in sync"
        )
        last_command_title = "Memasang dependency frontend (npm ci)"
        last_spawn_error = None

    reason, _ = startup._frontend_failure_details(FakeLauncher(), "npm ci gagal")
    assert reason == "dependency_lock_mismatch"


def test_package_manifest_and_lock_root_are_currently_consistent():
    startup = _startup_module()
    assert startup.frontend_manifest_lock_errors() == []


def test_staging_npm_failure_preserves_active_node_modules(monkeypatch, tmp_path):
    startup = _startup_module()
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    package = {"name": "test-ui", "version": "1.0.0", "dependencies": {"react": "1.0.0"}}
    lock = {"name": "test-ui", "version": "1.0.0", "lockfileVersion": 3,
            "packages": {"": {"name": "test-ui", "version": "1.0.0", "dependencies": {"react": "1.0.0"}}}}
    (frontend / "package.json").write_text(json.dumps(package), encoding="utf-8")
    (frontend / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    active = frontend / "node_modules"
    active.mkdir()
    sentinel = active / "keep-me.txt"
    sentinel.write_text("old dependencies remain", encoding="utf-8")
    monkeypatch.setattr(startup, "FRONTEND", frontend)
    from types import SimpleNamespace
    monkeypatch.setattr(startup, "resolve_storage_layout", lambda *_a, **_k: SimpleNamespace(runtime=tmp_path / "runtime"))
    monkeypatch.setattr(startup.shutil, "disk_usage", lambda _path: shutil._ntuple_diskusage(10**12, 0, 10**12))
    monkeypatch.setattr(startup, "write_frontend_repair_state", lambda *_a, **_k: None)

    class FakeLauncher:
        env = {}
        log_path = tmp_path / "repair.log"
        last_command_title = "npm ci (staging)"
        last_command = "node npm-cli.js ci"
        last_exit_code = 1
        last_command_output = "Error: spawnSync D:\\DVP\\frontend\\node.exe"
        last_spawn_error = None

        def run(self, *_args, **_kwargs):
            return False

        def log(self, _message):
            pass

    ok, _diagnostic, stage = startup._install_frontend_dependencies_staged(FakeLauncher(), "node.exe", "npm-cli.js")
    assert ok is False
    assert sentinel.read_text(encoding="utf-8") == "old dependencies remain"
    assert stage is not None and not stage.exists()


def test_staging_npm_success_promotes_only_after_validation(monkeypatch, tmp_path):
    startup = _startup_module()
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    package = {"name": "test-ui", "version": "1.0.0", "dependencies": {"react": "1.0.0"}}
    lock = {"name": "test-ui", "version": "1.0.0", "lockfileVersion": 3,
            "packages": {"": {"name": "test-ui", "version": "1.0.0", "dependencies": {"react": "1.0.0"}}}}
    (frontend / "package.json").write_text(json.dumps(package), encoding="utf-8")
    (frontend / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    active = frontend / "node_modules"
    active.mkdir()
    (active / "old.txt").write_text("old tree", encoding="utf-8")
    monkeypatch.setattr(startup, "FRONTEND", frontend)
    from types import SimpleNamespace
    monkeypatch.setattr(startup, "resolve_storage_layout", lambda *_a, **_k: SimpleNamespace(runtime=tmp_path / "runtime"))
    monkeypatch.setattr(startup.shutil, "disk_usage", lambda _path: shutil._ntuple_diskusage(10**12, 0, 10**12))
    monkeypatch.setattr(startup, "write_frontend_repair_state", lambda *_a, **_k: None)
    monkeypatch.setattr(startup.subprocess, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "ok", ""))

    class FakeLauncher:
        env = {}
        log_path = tmp_path / "repair.log"
        last_command_title = ""
        last_command = ""
        last_exit_code = 0
        last_command_output = ""
        last_spawn_error = None

        def run(self, _title, _command, *, cwd, **_kwargs):
            modules = Path(cwd) / "node_modules"
            for relative in (
                "vite/bin/vite.js", "@vitejs/plugin-react/package.json", "@tailwindcss/vite/package.json",
                "react/package.json", "react-dom/package.json", "lucide-react/package.json", "typescript/package.json",
            ):
                path = modules / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}", encoding="utf-8")
            return True

        def log(self, _message):
            pass

    ok, _diagnostic, stage = startup._install_frontend_dependencies_staged(FakeLauncher(), "node.exe", "npm-cli.js")
    assert ok is True
    assert stage is not None
    assert startup.missing_frontend_packages() == []
    backups = list(frontend.glob("node_modules.previous-*"))
    assert len(backups) == 1
    assert (backups[0] / "old.txt").read_text(encoding="utf-8") == "old tree"
    assert (frontend / "node_modules").is_symlink()


def test_responsive_profile_uses_three_adaptive_slots_on_ordinary_cpu_host(monkeypatch):
    from app.core.uaip.resources import _classify_profile

    monkeypatch.setenv("DVP_PERFORMANCE_PROFILE", "responsive")
    cpu = {"logical": 8, "physical": 4, "percent": 12, "identity": {}}
    memory = {"total_bytes": 16 * 1024**3, "available_bytes": 10 * 1024**3}
    gpu = {"available": False, "free_memory_mb": None, "utilization_percent": None}
    _profile, _label, policy = _classify_profile(cpu, memory, gpu, "nt")
    recommendations = policy["recommendations"]
    assert recommendations["max_ai_jobs"] == 3
    assert recommendations["max_trimmer_concurrency"] == 3
    assert recommendations["resource_budgets"]["ffmpeg_export"] == 1
    assert recommendations["max_concurrent_downloads"] == 1
    assert recommendations["cpu_inference_threads"] <= 2
    assert policy["state"]["performance_profile"] == "responsive"


def test_responsive_profile_allows_two_slots_only_with_high_cpu_headroom(monkeypatch):
    from app.core.uaip.resources import _classify_profile

    monkeypatch.setenv("DVP_PERFORMANCE_PROFILE", "responsive")
    cpu = {"logical": 16, "physical": 10, "percent": 10, "identity": {}}
    memory = {"total_bytes": 64 * 1024**3, "available_bytes": 32 * 1024**3}
    gpu = {"available": False, "free_memory_mb": None, "utilization_percent": None}
    _profile, _label, policy = _classify_profile(cpu, memory, gpu, "nt")
    assert policy["recommendations"]["max_ai_jobs"] == 2


def test_responsive_admission_holds_new_work_before_cpu_or_ram_saturation(monkeypatch):
    from app.core.uaip import admission, resources

    monkeypatch.setenv("DVP_PERFORMANCE_PROFILE", "responsive")
    snapshot = {"performance_profile": "responsive",
        "summary": {"available_ram_gb": 2.4, "cpu_load_percent": 50},
        "storage": {"free_bytes": 50 * 1024**3},
        "recommendations": {"max_ai_jobs": 1, "performance_profile": "responsive"}}
    # A bounded single lane remains available above the 2.2 GB emergency floor;
    # additional lanes are still held until RAM/CPU headroom is higher.
    assert admission.capacity_diagnostics(snapshot)["max_jobs"] == 1
    snapshot["summary"]["available_ram_gb"] = 8.0
    snapshot["summary"]["cpu_load_percent"] = 83
    assert admission.capacity_diagnostics(snapshot)["max_jobs"] == 0


def test_release_identity_is_rev13567_and_application_version_is_unchanged():
    identity = (ROOT / "backend/app/core/release_identity.py").read_text(encoding="utf-8")
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    version = (ROOT / "VERSION.txt").read_text(encoding="utf-8")
    recovery = next(line.split(":", 1)[1].strip() for line in version.splitlines() if line.startswith("Recovery revision:"))
    assert f'RECOVERY_REVISION = "{recovery}"' in identity
    assert package["version"] == "2.93.38"
