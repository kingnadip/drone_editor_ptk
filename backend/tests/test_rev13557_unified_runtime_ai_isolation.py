from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
BUILD = "Rev135.76.8-patch45-hf25-startup-stop-recovery"
APP_VERSION = "2.93.38"
RECOVERY = "135.76.8"


def test_frontend_backend_launcher_release_identity_is_synchronized():
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    backend = (ROOT / "backend/app/core/config.py").read_text(encoding="utf-8")
    identity = (ROOT / "backend/app/core/release_identity.py").read_text(encoding="utf-8")
    version = (ROOT / "VERSION.txt").read_text(encoding="utf-8")
    start = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    launcher = (ROOT / "scripts/ops/launch_application.ps1").read_text(encoding="utf-8-sig")
    manifest = json.loads((ROOT / "frontend/public/assets/asset-manifest.json").read_text(encoding="utf-8"))

    assert package["version"] == lock["version"] == lock["packages"][""]["version"] == APP_VERSION
    assert f'APP_VERSION = "{APP_VERSION}"' in backend
    assert f'RECOVERY_REVISION = "{RECOVERY}"' in identity
    assert f"Application version: {APP_VERSION}" in version
    assert f"Recovery revision: {RECOVERY}" in version
    assert f"Launcher patch: {BUILD}" in version
    assert f"BUILD: {BUILD}" in start
    assert f"$build = '{BUILD}'" in launcher
    assert manifest["app_version"] == APP_VERSION


def test_safe_stop_entrypoint_exists_and_delegates_to_canonical_lifecycle():
    stop = (ROOT / "stop.bat").read_text(encoding="utf-8-sig")
    start = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    menu = (ROOT / "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat").read_text(encoding="utf-8-sig")
    assert 'stop_24_7.ps1' in stop and 'STOP_RC' in stop
    assert 'if /i "%~1"=="/stop" goto :stop' in start
    assert 'call "%~dp0stop.bat"' in start
    assert 'start.bat" /menu' in menu


def test_ai_manager_cannot_touch_or_rebuild_backend_environment():
    ai = (ROOT / "scripts/ops/ai_setup_menu.ps1").read_text(encoding="utf-8-sig")
    assert "runtime_install_lock.ps1" not in ai
    assert "DVP_PYTHON_ENV" not in ai
    assert "Move-Item" not in ai
    assert "backend/requirements.txt" not in ai
    assert "Test-AIControlPython" in ai
    assert "Get-SystemPython" in ai
    probe = (ROOT / "scripts/ops/ai_control_probe.py").read_text(encoding="utf-8")
    assert "DVP_AI_CONTROL_PYTHON_OK" in probe
    assert "traceback.print_exc" in probe
    assert "SETUP_AI_STACK.bat" in ai


def test_ai_cli_runs_in_clean_python_without_fastapi_or_backend_venv(tmp_path):
    """The model provisioning entrypoint must not need app/server packages."""
    venv = tmp_path / "control-python"
    created = subprocess.run([sys.executable, "-m", "venv", str(venv)], capture_output=True, text=True, timeout=90)
    assert created.returncode == 0, created.stderr
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    cli = ROOT / "scripts/ops/ai_provision_cli.py"
    cli_source = cli.read_text(encoding="utf-8")
    assert "from app.database import db" not in cli_source
    assert "db.init_db()" not in cli_source
    assert "store.init_db()" in cli_source
    data = tmp_path / "persistent-data"
    home = tmp_path / "persistent-home"
    env = os.environ.copy()
    env.update({
        "DVP_HOME": str(home),
        "ADT_DATA_DIR": str(data),
        "DVP_DATA_DIR": str(data),
        "DVP_STORAGE_OVERRIDE": "1",
        "PYTHONPATH": str(ROOT / "backend"),
    })
    # Confirm this clean interpreter has no third-party web/CV packages.
    probe = subprocess.run([str(python), "-c", "import importlib.util; assert importlib.util.find_spec('fastapi') is None; assert importlib.util.find_spec('cv2') is None"],
                           capture_output=True, text=True, env=env, timeout=30)
    assert probe.returncode == 0, probe.stderr
    result = subprocess.run([str(python), str(cli), "--status-only"], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert "tanpa API server" in result.stdout
    assert not (data / "database" / "uaip_control_plane.sqlite3").exists(), "status-only must not create a new provisioning ledger"


def test_youtube_endpoints_are_checked_at_their_real_frontend_owner():
    dashboard = (ROOT / "frontend/src/menu/HomeDashboard.jsx").read_text(encoding="utf-8")
    manager = (ROOT / "frontend/public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")
    routes = (ROOT / "backend/app/api/routes_sources.py").read_text(encoding="utf-8")
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "/api/sources/youtube/summary" in dashboard
    assert "/api/sources/youtube/sources" not in dashboard
    assert "/api/sources/youtube/sources" in manager
    assert 'APIRouter(prefix="/api/sources"' in routes
    assert '@router.get("/youtube/sources")' in routes
    assert "app.include_router(routes_sources.router)" in main


def test_core_application_modules_are_installed_by_one_start_manifest():
    requirements = (ROOT / "backend/requirements.txt").read_text(encoding="utf-8").casefold()
    startup = (ROOT / "scripts/ops/startup.py").read_text(encoding="utf-8")
    bat = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    for package in ("fastapi", "uvicorn", "numpy", "opencv-python", "psutil", "yt-dlp", "supervision", "imageio-ffmpeg", "packaging", "cryptography"):
        assert package in requirements, package
    assert "pip\", \"install\"" in startup or '"pip", "install"' in startup
    assert "package-lock.json" in bat
    assert "SETUP_AI_STACK.bat" in bat


def test_missing_regex_import_for_hardware_capability_refresh_is_fixed(monkeypatch=None):
    sys.path.insert(0, str(ROOT / "backend"))
    from app.services import hardware_service

    assert "import re" in (ROOT / "backend/app/services/hardware_service.py").read_text(encoding="utf-8")
    original = hardware_service._run
    try:
        hardware_service._run = lambda *args, **kwargs: "Hardware acceleration methods:\nd3d11va\ndxva2\nqsv\n"
        assert hardware_service._ffmpeg_hwaccels("fake-ffmpeg") == ["d3d11va", "dxva2", "qsv"]
    finally:
        hardware_service._run = original


def test_architecture_doc_describes_single_launcher_and_dependency_isolation():
    architecture = (ROOT / "SYSTEM_ARCHITECTURE.md").read_text(encoding="utf-8")
    for token in ("start.bat", "stop.bat", "SETUP_AI_STACK.bat", "backend/requirements.txt",
                  "frontend/package-lock.json", "control-plane", "backend-venv", "storage-location.json"):
        assert token in architecture


def test_active_release_has_no_duplicate_legacy_installer_bats():
    bats = list(ROOT.rglob("*.bat"))
    names = {p.relative_to(ROOT).as_posix() for p in bats}
    assert len(bats) == 14
    assert {p.name for p in ROOT.glob("*.bat")} == {
        "start.bat", "stop.bat", "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat", "SETUP_AI_STACK.bat",
    }
    assert "scripts/ops/INSTALL_CV_OPTIONAL.bat" not in names
    assert "scripts/ops/INSTALL_YOUTUBE_RUNTIME.bat" not in names
    assert "automation/run_backend_silent.bat" not in names
    contents = [p.read_bytes() for p in bats]
    assert len(contents) == len(set(contents)), "duplicate BAT contents remain"
    assert all(not value.startswith(b"\xef\xbb\xbf") for value in contents)
