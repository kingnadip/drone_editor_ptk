from __future__ import annotations

import json
from pathlib import Path

from fastapi.responses import FileResponse

from app.main import FRONTEND_RECOVERY, FRONTEND_ROOT, frontend_status, spa
from app.core.config import APP_VERSION
from app.core.frontend_release import frontend_source_fingerprint, frontend_bundle_validation_errors
from scripts.ops import startup


def _write_frontend_manifest(frontend_root: Path, dist: Path, version: str) -> None:
    manifest = {
        "schema_version": 1,
        "version": version,
        "source_fingerprint": frontend_source_fingerprint(frontend_root),
    }
    (dist / "frontend-build-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_spa_serves_dependency_free_recovery_page_when_dist_missing(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.FRONTEND_DIST", tmp_path / "missing-dist")
    response = spa("trimmer/")
    assert isinstance(response, FileResponse)
    assert Path(response.path) == FRONTEND_RECOVERY
    assert Path(response.path).is_file()


def test_recovery_page_contains_local_repair_routes():
    text = FRONTEND_RECOVERY.read_text(encoding="utf-8")
    assert "/sources/" in text
    assert "/docs" in text
    assert "/api/health" in text or 'href="/api/health"' in text
    assert "start.bat" in text
    assert "REPAIR_FRONTEND.bat" not in text
    assert "diagnostic" in text.lower()
    assert "build_failed" in text
    assert "npm ci" in text
    # GIS/Aerial viewer is retired from the recovery surface.
    import re
    assert '/gis-map/' not in text
    assert not re.search(r'<(?:script|img|iframe|link)\b[^>]*(?:src|href)=[\"\']https?://', text, re.I)
    assert 'openstreetmap.org' not in text.casefold()
    assert 'gis-map' not in text.casefold()


def test_frontend_bundle_validator_requires_all_modules_and_asset_files(monkeypatch, tmp_path):
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (assets / "main.js").write_text("console.log('ok')", encoding="utf-8")
    (dist / "index.html").write_text('<!doctype html><html><head><meta charset="utf-8"><title>Drone Platform</title></head><body><script type="module" src="/assets/main.js"></script></body></html>', encoding="utf-8")
    for page in ("downloader", "analysis", "trimmer", "compiler"):
        path = dist / page
        path.mkdir()
        (path / "index.html").write_text("<!doctype html><html><head><meta charset=\"utf-8\"><title>module</title></head><body><script type=\"module\" src=\"../assets/main.js\"></script></body></html>", encoding="utf-8")
    monkeypatch.setattr(startup, "FRONTEND", tmp_path)
    _write_frontend_manifest(tmp_path, dist, startup.expected_app_version())
    assert startup.valid_frontend_bundle()
    (dist / "trimmer" / "index.html").unlink()
    assert not startup.valid_frontend_bundle()



def test_frontend_validation_report_names_source_count_and_fingerprint_mismatch(tmp_path):
    frontend = tmp_path / "frontend"
    (frontend / "src").mkdir(parents=True)
    (frontend / "src" / "app.js").write_text("export const app = true;", encoding="utf-8")
    dist = frontend / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (assets / "main.js").write_text("console.log('bundle')", encoding="utf-8")
    for page in ("index.html", "downloader/index.html", "analysis/index.html", "trimmer/index.html", "compiler/index.html"):
        target = dist / page
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('<!doctype html><html><body><script type="module" src="/assets/main.js"></script>' + (' ' * 110) + '</body></html>', encoding="utf-8")
    _write_frontend_manifest(frontend, dist, "fixture-version")
    manifest_path = dist / "frontend-build-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["source_file_count"] = 999
    manifest["source_fingerprint"] = "stale-fingerprint"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    errors = frontend_bundle_validation_errors(frontend, dist, "fixture-version")
    assert any("Jumlah file fingerprint berbeda" in error for error in errors)
    assert any("SHA-256 source fingerprint berbeda" in error for error in errors)


def test_frontend_validation_rejects_json_null_manifest(tmp_path):
    frontend = tmp_path / "frontend"
    (frontend / "src").mkdir(parents=True)
    (frontend / "src" / "app.js").write_text("export const app = true;", encoding="utf-8")
    dist = frontend / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (assets / "main.js").write_text("console.log('bundle')", encoding="utf-8")
    for page in ("index.html", "downloader/index.html", "analysis/index.html", "trimmer/index.html", "compiler/index.html"):
        target = dist / page
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('<!doctype html><html><body><script type="module" src="/assets/main.js"></script>' + (' ' * 110) + '</body></html>', encoding="utf-8")
    (dist / "frontend-build-manifest.json").write_text("null", encoding="utf-8")
    errors = frontend_bundle_validation_errors(frontend, dist, "fixture-version")
    assert "Manifest harus berupa objek JSON" in errors


def test_frontend_bundle_rejects_stale_source_fingerprint_even_when_dist_is_newer(tmp_path):
    from app.core.frontend_release import frontend_bundle_is_current

    frontend = tmp_path / "frontend"
    (frontend / "src").mkdir(parents=True)
    (frontend / "src" / "app.js").write_text("export const view = 'new';", encoding="utf-8")
    dist = frontend / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (assets / "main.js").write_text("console.log('old build')", encoding="utf-8")
    for page in ("index.html", "downloader/index.html", "analysis/index.html", "trimmer/index.html", "compiler/index.html"):
        target = dist / page
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('<!doctype html><html><body><script type="module" src="/assets/main.js"></script>' + (' ' * 110) + '</body></html>', encoding="utf-8")
    _write_frontend_manifest(frontend, dist, "fixture-version")
    assert frontend_bundle_is_current(frontend, dist, "fixture-version")
    source = frontend / "src" / "app.js"
    source.write_text("export const view = 'new source';", encoding="utf-8")
    # A newer dist timestamp must never make an old bundle look current.
    assert frontend_bundle_is_current(frontend, dist, "fixture-version") is False


def test_dashboard_and_sources_mobile_navigation_are_real_not_dead_css():
    dashboard = (startup.FRONTEND / "index.html").read_text(encoding="utf-8")
    dashboard_shell = (startup.FRONTEND / "src" / "shared" / "PlatformShell.jsx").read_text(encoding="utf-8")
    sidebar = (startup.FRONTEND / "src" / "shared" / "PlatformSidebar.jsx").read_text(encoding="utf-8")
    sources_js = (startup.FRONTEND / "public" / "sources-static" / "sources-dashboard.js").read_text(encoding="utf-8")
    assert '/src/menu/main.jsx' in dashboard
    assert 'dvp-platform-mobile-menu' in dashboard_shell and 'dvp-platform-nav-scrim' in dashboard_shell
    assert 'aria-controls="platform-sidebar"' in dashboard_shell and 'aria-expanded={mobileNavOpen}' in dashboard_shell
    assert 'setMobileNavOpen((open) => !open)' in dashboard_shell
    assert 'id="platform-sidebar"' in sidebar
    assert 'document.body.style.overflow = "hidden"' in dashboard_shell
    assert 'event.key === "Escape"' in dashboard_shell
    assert 'id="src-mobile-menu"' in sources_js and 'id="src-mobile-scrim"' in sources_js
    assert 'shell.classList.toggle("src-mobile-open", open)' in sources_js
    assert 'event.key === "Escape"' in sources_js


def test_react_workspaces_have_shared_mobile_navigation_controls():
    shell = (startup.FRONTEND / "src" / "shared" / "PlatformShell.jsx").read_text(encoding="utf-8")
    sidebar = (startup.FRONTEND / "src" / "shared" / "PlatformSidebar.jsx").read_text(encoding="utf-8")
    contract = (startup.FRONTEND / "src" / "shared" / "enterprise-clay-contract.css").read_text(encoding="utf-8")
    assert "dvp-platform-mobile-menu" in shell and "setMobileNavOpen" in shell
    assert "onNavigate={onNavigate}" in sidebar and 'id="platform-sidebar"' in sidebar
    assert ".dvp-platform-shell.is-mobile-nav-open .sidebar.admin-sidebar" in contract


def test_mobile_navigation_has_focus_containment_and_desktop_visibility_rules():
    sources_js = (startup.FRONTEND / "public" / "sources-static" / "sources-dashboard.js").read_text(encoding="utf-8")
    shell = (startup.FRONTEND / "src" / "shared" / "PlatformShell.jsx").read_text(encoding="utf-8")
    contract = (startup.FRONTEND / "src" / "shared" / "enterprise-clay-contract.css").read_text(encoding="utf-8")
    assert 'event.key !== "Tab"' in shell and 'event.key === "Tab"' in sources_js
    assert 'focusable()[0]?.focus' in shell and 'last.focus()' in shell and 'first.focus()' in shell
    assert 'focus()' in sources_js
    assert '@media (max-width: 900px)' in contract
    # Verify the actual selector declarations independent of whitespace or selector grouping.
    for selector in (
        '.app-frame.dvp-platform-shell .mobile-menu',
        '.src-app-shell .src-icon-btn',
        '.dvp-platform-mobile-menu',
    ):
        position = contract.index(selector)
        opening = contract.index("{", position)
        closing = contract.index("}", opening)
        assert "display: none !important" in contract[opening:closing]
    assert '.dvp-platform-shell .dvp-platform-mobile-menu { display: inline-grid !important;' in contract


def test_frontend_npm_build_is_staged_and_does_not_run_tsc_as_blocker():
    package = json.loads((startup.FRONTEND / "package.json").read_text(encoding="utf-8"))
    assert package["scripts"]["build"] == "node scripts_build_frontend.mjs"
    build_script = (startup.FRONTEND / "scripts_build_frontend.mjs").read_text(encoding="utf-8")
    assert ".dist-staging" in build_script
    assert ".dist-previous" in build_script
    assert "tsc --noEmit" not in package["scripts"]["build"]
    assert package["scripts"]["typecheck"] == "tsc --noEmit"


def test_startup_and_backend_frontend_versions_match():
    from app.core.config import APP_VERSION
    package = json.loads((startup.FRONTEND / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((startup.FRONTEND / "package-lock.json").read_text(encoding="utf-8"))
    assert APP_VERSION == package["version"] == lock["version"] == lock["packages"][""]["version"]


def test_launcher_uses_recovery_startup_and_real_diagnostics():
    root_launcher = (startup.ROOT / "start.bat").read_text(encoding="utf-8")
    diagnose = (startup.ROOT / "scripts" / "ops" / "DIAGNOSE.bat").read_text(encoding="utf-8")
    launch = (startup.ROOT / "scripts" / "ops" / "launch_application.ps1").read_text(encoding="utf-8-sig")
    host = (startup.ROOT / "scripts" / "ops" / "managed_startup_host.ps1").read_text(encoding="utf-8-sig")
    assert "launch_application.ps1" in root_launcher
    assert "managed_startup_host.ps1" in root_launcher
    assert "scripts\\ops\\startup.py" in host
    assert "Get-DvpHealthyBackend" in launch
    assert "diagnose_platform.py" in diagnose
    assert "auto_pipeline.py" not in diagnose


def test_frontend_status_reports_incomplete_and_complete_bundle(monkeypatch, tmp_path):
    dist = tmp_path / "dist"
    monkeypatch.setattr("app.main.FRONTEND_DIST", dist)
    assert frontend_status()["ready"] is False
    for relative in ("index.html", "downloader/index.html", "analysis/index.html",
                     "trimmer/index.html", "compiler/index.html"):
        path = dist / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('<!doctype html><html><head><script type="module" src="/assets/index.js"></script></head><body>' + (" " * 120) + '</body></html>', encoding="utf-8")
    assets = dist / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "index.js").write_text("console.log('ready')", encoding="utf-8")
    _write_frontend_manifest(FRONTEND_ROOT, dist, APP_VERSION)
    assert frontend_status()["ready"] is True
    assert set(frontend_status()["modules"]) == {"dashboard", "downloader", "analysis", "trimmer", "compiler"}


def test_backend_starts_independently_while_frontend_repair_runs_in_background():
    source = (startup.ROOT / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    main = source[source.index("def main()") :]
    assert "start_frontend_repair_in_background(launcher)" in main
    supervisor_main = main[main.index("with supervisor_lock()") :]
    assert "repair_frontend(launcher, max_attempts=1)" not in supervisor_main
    assert supervisor_main.index("start_frontend_repair_in_background(launcher)") < supervisor_main.index("run_server(launcher, python, port, env)")
    server = source[source.index("def _run_server_once("):source.index("def main()")]
    assert server.index("wait_for_health(port") < server.index("start_optional_setup(launcher)")
    optional = source[source.index("def start_optional_setup("):source.index("def maintenance_watchdog_policy(")]
    assert "repair_frontend" not in optional
    assert "threading.Thread" in optional
    assert "REPAIR_FRONTEND.bat" not in source
    assert "max_attempts = 1" in source
    assert "Dependency tidak akan dipasang ulang otomatis" in source
    assert "force_dependency_repair" not in source
    assert "INSTALL_AI_PIPELINE_AUTO.bat" not in main
    assert "CHECK_AI_LOCAL.bat" not in main


def test_old_running_app_version_is_not_reused(monkeypatch):
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, _limit): return b'{"app":"Drone Video Platform","version":"2.36.0"}'
    monkeypatch.setattr(startup, "PORT_RANGE", range(8000, 8001))
    monkeypatch.setattr(startup.urllib.request, "urlopen", lambda *a, **k: Response())
    monkeypatch.setattr(startup, "expected_app_version", lambda: "2.46.0")
    assert startup.existing_dvp_port() is None


def test_spa_uses_recovery_page_when_dist_exists_but_is_partial(monkeypatch, tmp_path):
    dist = tmp_path / "partial-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>" + (" " * 150), encoding="utf-8")
    monkeypatch.setattr("app.main.FRONTEND_DIST", dist)
    response = spa("")
    assert isinstance(response, FileResponse)
    assert Path(response.path) == FRONTEND_RECOVERY
    assert frontend_status()["ready"] is False


def test_no_separate_frontend_repair_batch_files_exist():
    assert not (startup.ROOT / "REPAIR_FRONTEND.bat").exists()
    assert not (startup.ROOT / "scripts" / "ops" / "REPAIR_FRONTEND.bat").exists()
    launcher = (startup.ROOT / "scripts" / "ops" / "launch_application.ps1").read_text(encoding="utf-8-sig")
    assert "$env:DVP_AUTO_FRONTEND_REPAIR = '1'" in launcher
    startup_source = (startup.ROOT / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    assert 'env["DVP_FRONTEND_REPAIR_ATTEMPTS"] = "1"' in startup_source
    assert 'def repair_frontend(launcher: Launcher, *, max_attempts: int = 1)' in startup_source
    assert 'max_attempts = 1' in startup_source
    assert 'DVP_FRONTEND_REPAIR_ATTEMPTS", "3"' not in startup_source
    assert "sudah mencoba beberapa siklus" not in startup_source


def test_frontend_repair_state_is_written_atomically(tmp_path):
    state_file = tmp_path / "frontend-repair-status.json"
    env = {"DVP_FRONTEND_REPAIR_STATE": str(state_file)}
    startup.write_frontend_repair_state(env, "retrying", "Mencoba ulang", attempt=2, max_attempts=3)
    payload = json.loads(state_file.read_text(encoding="utf-8"))
    assert payload["state"] == "retrying"
    assert payload["attempt"] == 2
    assert payload["max_attempts"] == 3
    assert payload["message"] == "Mencoba ulang"
    assert payload["release_version"] == startup.expected_app_version()
    assert payload["installation_id"] == startup.expected_installation_id()
    assert payload["source_fingerprint"] == startup.expected_frontend_source_fingerprint()
    assert not state_file.with_suffix(".json.tmp").exists()


def test_vite_build_failure_does_not_reinstall_dependencies_or_loop(monkeypatch, tmp_path):
    class FakeLauncher:
        def __init__(self):
            self.env = {"DVP_FRONTEND_REPAIR_STATE": str(tmp_path / "frontend-repair-status.json")}
            self.calls = []
            self.last_command_output = "vite: Could not resolve entry module\nerror during build\nRollup failed"
            self.last_command = "npm run build"
            self.last_exit_code = 1
            self.log_path = tmp_path / "startup.log"
        def log(self, message): self.calls.append(("log", message))
        def run(self, title, command, **kwargs):
            self.calls.append((title, command))
            return False if title == "Membangun frontend React/Vite" else True

    fake = FakeLauncher()
    monkeypatch.setattr(startup, "frontend_fresh", lambda: False)
    monkeypatch.setattr(startup, "ensure_node_tools", lambda _launcher: ("node", "npm"))
    monkeypatch.setattr(startup, "_npm_command", lambda npm, node, args: [npm, *args])
    monkeypatch.setattr(startup.subprocess, "run", lambda *a, **k: __import__("subprocess").CompletedProcess(a[0], 0, "v22.0.0", ""))
    monkeypatch.setattr(startup, "valid_frontend_bundle", lambda: False)
    monkeypatch.setattr(startup, "missing_frontend_packages", lambda: [])

    assert startup.repair_frontend(fake, max_attempts=3) is False
    installs = [item for item in fake.calls if isinstance(item, tuple) and item[0] == "Memasang dependency frontend pada staging terisolasi (npm ci)"]
    builds = [item for item in fake.calls if isinstance(item, tuple) and item[0] == "Membangun frontend React/Vite"]
    assert len(installs) == 0
    assert len(builds) == 1
    state = json.loads((tmp_path / "frontend-repair-status.json").read_text(encoding="utf-8"))
    assert state["state"] == "build_failed"
    assert state["reason_code"] == "vite_build_failed"
    assert "Could not resolve" in state["diagnostic"]



def test_frontend_release_consistency_preflight_has_specific_reason_code():
    class FakeLauncher:
        last_command_title = "Membangun frontend React/Vite"
        last_command_output = (
            "[REV135.37-PREFLIGHT] FAILED (1)\n"
            "FAIL index.html local motion runtime version — expected v2.93.7; found v2.93.3\n"
            "[DVP-BUILD-ERROR] stage=preflight audit=release_version_consistency exit=1 "
            "first_failure=FAIL index.html local motion runtime version"
        )

    reason, diagnostic = startup._frontend_failure_details(FakeLauncher(), "build gagal")
    assert reason == "frontend_release_consistency_audit_failed"
    assert "index.html local motion runtime version" in diagnostic


def test_frontend_preflight_motion_failure_is_not_misreported_as_vite_failure():
    class FakeLauncher:
        last_command_title = "Membangun frontend React/Vite"
        last_command_output = (
            "[MOTION-TEST] 34 checks passed; 1 failed.\n"
            "  FAIL src/downloader/main.tsx imports unified Clay CSS after motion (motion=-1, clay=612)\n"
            "[DVP-BUILD-ERROR] stage=preflight audit=motion_navigation exit=1 "
            "first_failure=FAIL src/downloader/main.tsx imports unified Clay CSS after motion"
        )

    reason, diagnostic = startup._frontend_failure_details(FakeLauncher(), "build gagal")
    assert reason == "frontend_motion_audit_failed"
    assert "src/downloader/main.tsx" in diagnostic


def test_motion_preflight_failure_does_not_reinstall_healthy_dependencies(monkeypatch, tmp_path):
    class FakeLauncher:
        def __init__(self):
            self.env = {"DVP_FRONTEND_REPAIR_STATE": str(tmp_path / "frontend-repair-status.json")}
            self.calls = []
            self.last_command_output = (
                "[MOTION-TEST] 34 checks passed; 1 failed.\n"
                "  FAIL src/downloader/main.tsx imports unified Clay CSS after motion\n"
                "[DVP-BUILD-ERROR] stage=preflight audit=motion_navigation exit=1 "
                "first_failure=FAIL src/downloader/main.tsx imports unified Clay CSS after motion"
            )
            self.last_command = "npm run build"
            self.last_exit_code = 10
            self.last_command_title = "Membangun frontend React/Vite"
            self.log_path = tmp_path / "startup.log"
        def log(self, message): self.calls.append(("log", message))
        def run(self, title, command, **kwargs):
            self.calls.append((title, command))
            return False if title == "Membangun frontend React/Vite" else True

    fake = FakeLauncher()
    monkeypatch.setattr(startup, "frontend_fresh", lambda: False)
    monkeypatch.setattr(startup, "ensure_node_tools", lambda _launcher: ("node", "npm"))
    monkeypatch.setattr(startup, "_npm_command", lambda npm, node, args: [npm, *args])
    monkeypatch.setattr(startup.subprocess, "run", lambda *a, **k: __import__("subprocess").CompletedProcess(a[0], 0, "v22.0.0", ""))
    monkeypatch.setattr(startup, "missing_frontend_packages", lambda: [])

    assert startup.repair_frontend(fake, max_attempts=1) is False
    assert not any(call[0] == "Memasang dependency frontend dari package-lock.json (npm ci)" for call in fake.calls)
    state = json.loads((tmp_path / "frontend-repair-status.json").read_text(encoding="utf-8"))
    assert state["reason_code"] == "frontend_motion_audit_failed"
    assert "src/downloader/main.tsx" in state["diagnostic"]
    assert "Vite dijalankan" in state["message"]


def test_legacy_motion_audit_failure_log_is_classified_without_new_marker():
    class FakeLauncher:
        last_command_title = "Membangun frontend React/Vite"
        last_command_output = "[MOTION-TEST] 34 checks passed; 1 failed.\n  FAIL src/downloader/main.tsx import order"

    reason, diagnostic = startup._frontend_failure_details(FakeLauncher(), "build gagal")
    assert reason == "frontend_motion_audit_failed"
    assert "FAIL src/downloader/main.tsx" in diagnostic


def test_frontend_status_exposes_integrated_repair_progress(monkeypatch, tmp_path):
    status_path = tmp_path / "frontend-repair-status.json"
    status_path.write_text(json.dumps({
        "state": "build_failed", "message": "Build gagal", "attempt": 1, "max_attempts": 1,
        "release_version": startup.expected_app_version(),
        "installation_id": startup.expected_installation_id(),
        "source_fingerprint": startup.expected_frontend_source_fingerprint(),
    }), encoding="utf-8")
    monkeypatch.setenv("DVP_FRONTEND_REPAIR_STATE", str(status_path))
    monkeypatch.setattr("app.main.FRONTEND_DIST", tmp_path / "missing-dist")
    payload = frontend_status()
    assert payload["ready"] is False
    assert payload["repair"]["state"] == "build_failed"
    assert payload["repair"]["attempt"] == 1
    assert payload["repair"]["max_attempts"] == 1


def test_frontend_status_ignores_stale_retry_state_from_previous_release(monkeypatch, tmp_path):
    status_path = tmp_path / "frontend-repair-status.json"
    status_path.write_text(json.dumps({
        "state": "retrying", "message": "old release retry 2/3", "attempt": 2,
        "max_attempts": 3, "release_version": "2.81.1",
        "installation_id": startup.expected_installation_id(),
        "source_fingerprint": startup.expected_frontend_source_fingerprint(),
    }), encoding="utf-8")
    monkeypatch.setenv("DVP_FRONTEND_REPAIR_STATE", str(status_path))
    monkeypatch.setattr("app.main.FRONTEND_DIST", tmp_path / "missing-dist")
    payload = frontend_status()
    assert payload["ready"] is False
    assert payload["repair"]["state"] == "queued"
    assert payload["repair"]["attempt"] == 0
    assert payload["repair"]["max_attempts"] == 1


def test_frontend_status_ignores_same_version_state_from_another_installation(monkeypatch, tmp_path):
    from app.main import APP_VERSION, APP_FRONTEND_SOURCE_FINGERPRINT
    status_path = tmp_path / "frontend-repair-status.json"
    status_path.write_text(json.dumps({
        "state": "build_failed", "message": "from another folder", "attempt": 1,
        "max_attempts": 1, "release_version": APP_VERSION,
        "installation_id": "different-installation-id",
        "source_fingerprint": APP_FRONTEND_SOURCE_FINGERPRINT,
    }), encoding="utf-8")
    monkeypatch.setenv("DVP_FRONTEND_REPAIR_STATE", str(status_path))
    monkeypatch.setattr("app.main.FRONTEND_DIST", tmp_path / "missing-dist")
    payload = frontend_status()
    assert payload["repair"]["state"] == "queued"
    assert payload["repair"]["message"] != "from another folder"


def test_failed_npm_ci_stops_with_registry_diagnostic_without_retry(monkeypatch, tmp_path):
    class FakeLauncher:
        def __init__(self):
            self.env = {"DVP_FRONTEND_REPAIR_STATE": str(tmp_path / "frontend-repair-status.json")}
            self.calls = []
            self.last_command_output = "npm ERR! code EAI_AGAIN\nnpm ERR! network registry lookup failed"
            self.last_command = "npm ci --no-audit --no-fund"
            self.last_exit_code = 1
            self.log_path = tmp_path / "startup.log"
        def log(self, message): self.calls.append(("log", message))
        def run(self, title, command, **kwargs):
            self.calls.append((title, command))
            return False

    fake = FakeLauncher()
    monkeypatch.setattr(startup, "frontend_fresh", lambda: False)
    monkeypatch.setattr(startup, "ensure_node_tools", lambda _launcher: ("node", "npm"))
    monkeypatch.setattr(startup, "_npm_command", lambda npm, node, args: [npm, *args])
    def fake_subprocess_run(command, *args, **kwargs):
        if "ls" in command:
            return __import__("subprocess").CompletedProcess(command, 1, "missing dependency", "")
        return __import__("subprocess").CompletedProcess(command, 0, "v22.0.0", "")
    monkeypatch.setattr(startup.subprocess, "run", fake_subprocess_run)

    assert startup.repair_frontend(fake, max_attempts=3) is False
    installs = [item for item in fake.calls if isinstance(item, tuple) and item[0] == "Memasang dependency frontend pada staging terisolasi (npm ci)"]
    builds = [item for item in fake.calls if isinstance(item, tuple) and item[0] == "Membangun frontend React/Vite"]
    assert len(installs) == 1
    assert len(builds) == 0
    state = json.loads((tmp_path / "frontend-repair-status.json").read_text(encoding="utf-8"))
    assert state["state"] == "dependency_install_failed"
    assert state["reason_code"] == "npm_registry_unreachable"
