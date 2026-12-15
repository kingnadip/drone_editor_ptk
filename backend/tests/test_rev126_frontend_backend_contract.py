"""Rev126: ensure the multi-entry frontend remains wired to real backend routes."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.core.config import APP_VERSION  # noqa: E402
from app.main import app  # noqa: E402
from app.core.frontend_release import frontend_source_fingerprint, iter_frontend_source_files  # noqa: E402


def _route_contracts() -> set[tuple[str, str]]:
    contracts: set[tuple[str, str]] = set()
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        if path:
            contracts.update((str(method).upper(), str(path)) for method in methods)
    return contracts


def test_frontend_backend_release_versions_are_identical():
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    assert package["version"] == APP_VERSION
    assert lock["version"] == APP_VERSION
    assert lock["packages"][""]["version"] == APP_VERSION


def test_frontend_manifest_and_backend_fingerprint_are_byte_for_byte_identical(tmp_path):
    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("Node.js is required to execute the frontend manifest writer")
    manifest_script = ROOT / "frontend/scripts_write_build_manifest.mjs"
    result = subprocess.run(
        [node, str(manifest_script), f"--dist={tmp_path}"],
        cwd=ROOT / "frontend", capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    manifest = json.loads((tmp_path / "frontend-build-manifest.json").read_text(encoding="utf-8"))
    assert manifest["source_file_count"] == len(iter_frontend_source_files(ROOT / "frontend"))
    assert manifest["source_fingerprint"] == frontend_source_fingerprint(ROOT / "frontend")


def test_dashboard_and_platform_shell_use_real_backend_routes():
    routes = _route_contracts()
    required = {
        ("GET", "/api/health"),
        ("GET", "/api/system/frontend-status"),
        ("GET", "/api/downloader/health"),
        ("GET", "/api/analysis/health"),
        ("GET", "/api/intelligence/health"),
        ("GET", "/api/sources/youtube/health"),
        ("GET", "/api/sources/youtube/sources"),
        ("GET", "/api/integration/downloads"),
    }
    assert required <= routes
    dashboard = (ROOT / "frontend/src/menu/HomeDashboard.jsx").read_text(encoding="utf-8")
    platform_shell = (ROOT / "frontend/src/shared/PlatformShell.jsx").read_text(encoding="utf-8")
    source_manager = (ROOT / "frontend/src/menu/main.js").read_text(encoding="utf-8")
    for _, path in required:
        if path == "/api/sources/youtube/sources":
            # Full source inventory belongs to the Sources manager; the dashboard
            # intentionally uses its lightweight summary endpoint instead.
            assert path in source_manager
        elif path.startswith("/api/") and path != "/api/system/frontend-status":
            assert path in dashboard or path in platform_shell


def test_downloader_websocket_contract_is_kept_for_live_batch_updates():
    ws_routes = {
        getattr(route, "path", None)
        for route in app.routes
        if route.__class__.__name__ == "APIWebSocketRoute"
    }
    assert "/api/downloader/batches/{batch_id}/ws" in ws_routes
    ws_client = (ROOT / "frontend/src/downloader/services/websocket.ts").read_text(encoding="utf-8")
    assert "/api/downloader/batches/${encodeURIComponent(batchId)}/ws" in ws_client
    assert 'ws.send("ping")' in ws_client
    assert 'ws.send("snapshot")' in ws_client


def test_downloader_analysis_trimmer_and_compiler_routes_are_registered():
    routes = _route_contracts()
    required = {
        # Downloader: input, health, queue, files, local folder selection.
        ("GET", "/api/downloader/health"),
        ("GET", "/api/downloader/batches"),
        ("POST", "/api/downloader/batches"),
        ("GET", "/api/downloader/files"),
        ("GET", "/api/downloader/local/roots"),
        ("GET", "/api/downloader/local/folders"),
        ("POST", "/api/downloader/local/folders"),
        ("POST", "/api/downloader/parse"),
        ("POST", "/api/downloader/naming/preview"),
        # Analysis: queue, scan, worker lifecycle and result report.
        ("GET", "/api/analysis/queue"),
        ("POST", "/api/analysis/scan"),
        ("POST", "/api/analysis/worker/start"),
        ("GET", "/api/analysis/reports/{key}"),
        # Trimmer: dashboard/project/batch workflow and system diagnostics.
        ("GET", "/api/dashboard"),
        ("GET", "/api/meta"),
        ("GET", "/api/projects"),
        ("GET", "/api/batches"),
        ("GET", "/api/system/diagnostics"),
        # Compiler: system, projects, media, render lifecycle.
        ("GET", "/api/compiler/system"),
        ("GET", "/api/compiler/projects"),
        ("POST", "/api/compiler/projects"),
        ("GET", "/api/compiler/media"),
        ("POST", "/api/compiler/media/register"),
        ("POST", "/api/compiler/projects/{pid}/render"),
        ("GET", "/api/compiler/renders/{jid}"),
    }
    assert required <= routes


def test_sources_is_a_deliberate_fastapi_static_entrypoint_not_a_missing_vite_page():
    routes = _route_contracts()
    assert ("GET", "/sources/") in routes
    html = (ROOT / "frontend/sources/index.html").read_text(encoding="utf-8")
    backend_main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    vite = (ROOT / "frontend/vite.config.ts").read_text(encoding="utf-8")
    assert "/sources-static/sources-dashboard.js" in html
    assert "FileResponse(str(page)" in backend_main
    assert "Sources disajikan langsung oleh FastAPI" in vite
    # Vite builds five entry pages. Ensure no Sources entry key is configured;
    # the filename mention in the explanatory comment is intentional.
    import re
    input_block = vite.split("input:", 1)[1].split("},", 1)[0]
    assert not re.search(r"\bsources\s*:", input_block)
    assert 'resolve(process.cwd(), "sources/index.html")' not in vite


def test_all_module_entrypoints_use_one_canonical_local_visual_framework_without_changing_api_clients():
    frontend = ROOT / "frontend"
    modules = {
        "Dashboard": "src/menu/main.jsx",
        "Downloader": "src/downloader/main.tsx",
        "AI Analysis": "src/analysis/main.jsx",
        "AI Trimmer": "src/trimmer/main.jsx",
        "Video Compiler": "src/compiler/main.jsx",
    }
    for name, rel in modules.items():
        source = (frontend / rel).read_text(encoding="utf-8")
        assert source.count("../shared/platform-framework.css") == 1, name
        for stale in ("platform-motion.css", "claymorphism.css", "enterprise-clay-contract.css", "claymorphism-unified.css", "platform-experience.css"):
            assert stale not in source, f"{name}: stale stylesheet {stale}"
    framework = (frontend / "src/shared/platform-framework.css").read_bytes()
    mirror = (frontend / "public/sources-static/platform-framework.css").read_bytes()
    assert framework == mirror

    downloader_api = (frontend / "src/downloader/services/api.ts").read_text(encoding="utf-8")
    analysis_app = (frontend / "src/analysis/App.jsx").read_text(encoding="utf-8")
    trimmer_api = (frontend / "src/trimmer/services/api.js").read_text(encoding="utf-8")
    compiler_api = (frontend / "src/compiler/lib/api.js").read_text(encoding="utf-8")
    sources_js = (frontend / "public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")
    assert '"/api/downloader"' in downloader_api or '"/api/downloader' in downloader_api or "'/api/downloader" in downloader_api
    assert 'const API = "/api/analysis"' in analysis_app
    assert 'const BASE = "/api"' in trimmer_api
    assert 'const BASE = "/api/compiler"' in compiler_api
    assert '"/api/sources' in sources_js or "'/api/sources" in sources_js


def test_canonical_framework_styles_real_module_components_and_keeps_business_api_live():
    frontend = ROOT / "frontend"
    framework = (frontend / "src/shared/platform-framework.css").read_text(encoding="utf-8")
    for selector in (
        ".home-hero", ".home-metric", ".analysis-stat", ".analysis-queue-row",
        ".dvp-trimmer-route > .page", ".pcard", ".src-shell .src-tabs", ".min-h-full > main",
    ):
        assert selector in framework
    assert "prefers-reduced-motion" in framework
    assert "--dvp-ui-shadow-raised" in framework
    assert "--dvp-ui-shadow-inset" in framework


def test_sources_static_stylesheet_and_motion_cache_are_release_versioned():
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    page = (ROOT / "frontend/sources/index.html").read_text(encoding="utf-8")
    assert f"/sources-static/sources-dashboard.css?v={package['version']}" in page
    assert f"/sources-static/platform-framework.css?v={package['version']}" in page
    assert f"/sources-static/sources-dashboard.js?v={package['version']}" in page
    assert f"/assets/motion/platform-motion.js?v={package['version']}" in page
    for stale in ("claymorphism.css", "enterprise-clay-contract.css", "platform-motion.css", "claymorphism-unified.css", "platform-experience.css"):
        assert f"/sources-static/{stale}" not in page


def test_rev126_1_specificity_closure_beats_legacy_shell_and_dashboard_rules():
    css = (ROOT / "frontend/src/shared/enterprise-clay-contract.css").read_text(encoding="utf-8")
    required = (
        ".dvp-platform-shell .dvp-platform-topbar",
        ".dvp-platform-shell .admin-nav-item.active",
        ".app-frame .button-primary",
        ".src-app-shell .src-btn.primary",
        "REV126.1 CASCADE SPECIFICITY CLOSURE",
    )
    for selector in required:
        assert selector in css
    # These source selectors used to preserve white/blue surfaces in old CSS.
    old_downloader = (ROOT / "frontend/src/downloader/style.css").read_text(encoding="utf-8").lower()
    assert "liquid glass" not in old_downloader and "#007aff" not in old_downloader
