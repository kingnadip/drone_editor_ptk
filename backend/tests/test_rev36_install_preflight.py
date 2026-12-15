from pathlib import Path


def test_pretrained_installer_runs_background_service_and_waits_for_status():
    root = Path(__file__).resolve().parents[2]
    script = (root / "scripts" / "ops" / "install_pretrained_vision.py").read_text(encoding="utf-8")
    assert "pretrained_visual_suite.start_auto_install()" in script
    assert "suite_status()" in script
    assert "torch-site" not in script  # site path is centralized in backend service/start.bat
    assert "failed_fallback_active" in script


def test_startup_checks_real_opencv_import_even_when_deps_marker_matches():
    root = Path(__file__).resolve().parents[2]
    start = (root / "start.bat").read_text(encoding="utf-8")
    launcher = (root / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    managed_host = (root / "scripts" / "ops" / "managed_startup_host.ps1").read_text(encoding="utf-8-sig")
    assert "scripts\\ops\\launch_application.ps1" in start
    assert "scripts\\ops\\startup.py" in managed_host
    assert "verify_visual_runtime.py" in launcher
    assert '"--repair"' in launcher
    assert "python_dependencies_healthy" in launcher


def test_visual_runtime_verifier_uses_fresh_python_probe_and_official_requirements():
    root = Path(__file__).resolve().parents[2]
    script = (root / "scripts" / "ops" / "verify_visual_runtime.py").read_text(encoding="utf-8")
    assert "subprocess.run" in script
    assert "cv2, numpy" in script
    assert "backend" in script and "requirements.txt" in script
    assert "--repair" in script


def test_typescript_downloader_has_adjacent_platform_shell_declaration():
    root = Path(__file__).resolve().parents[2] / "frontend" / "src" / "shared"
    app = (root.parent / "downloader" / "App.tsx").read_text(encoding="utf-8")
    declaration = (root / "PlatformShell.d.ts").read_text(encoding="utf-8")
    assert 'from "../shared/PlatformShell.jsx"' in app
    assert "PlatformShellProps" in declaration
    assert "ReactNode" in declaration
    assert "contentMode?: \"default\" | \"full\"" in declaration
    assert (root / "PlatformShell.jsx").is_file()
    assert not (root / "PlatformShell.tsx").exists()


def test_visual_probe_reports_missing_cv2_without_raising(monkeypatch):
    import importlib.util
    import subprocess

    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "ops" / "verify_visual_runtime.py"
    spec = importlib.util.spec_from_file_location("verify_visual_runtime_test", script_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args[0], 1, stdout="", stderr="ModuleNotFoundError: No module named 'cv2'"
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    ok, payload, detail = module._probe()
    assert ok is False
    assert payload == {}
    assert "No module named 'cv2'" in detail
