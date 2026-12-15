from pathlib import Path
import json

ROOT = Path(__file__).resolve().parents[3]


def test_final_exports_are_not_split_by_event_date():
    source = (ROOT / "backend/app/services/export_service.py").read_text(encoding="utf-8")
    assert "return _executor" in source
    assert "_history_executor = _executor" in source
    assert 'priority = "production"' in source


def test_resource_budgets_are_role_specific():
    source = (ROOT / "backend/app/core/uaip/resources.py").read_text(encoding="utf-8")
    for role in ("trimmer_analysis", "ai_inference", "ffmpeg_export",
                 "preview_proxy", "background_io", "maintenance_provisioning"):
        assert f'"{role}"' in source


def test_gis_cleanup_does_not_target_drone_datasets():
    source = (ROOT / "scripts/ops/remove_gis_aerial_assets.py").read_text(encoding="utf-8").lower()
    assert "targets.extend(data / \"models\" / \"dataset\"" not in source
    assert '"visdrone*"' not in source
    assert '"datasets--visdrone*"' not in source


def test_ollama_does_not_auto_pull():
    manifest = json.loads((ROOT / "bootstrap/runtime_manifest.json").read_text(encoding="utf-8"))
    assert manifest["ollama"]["automatic_pull"] is False


def test_release_versions_are_aligned():
    version = (ROOT / "VERSION.txt").read_text(encoding="utf-8")
    config = (ROOT / "backend/app/core/config.py").read_text(encoding="utf-8")
    frontend = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    package_version = frontend["version"]
    assert f"Application version: {package_version}" in version
    assert f'APP_VERSION = "{package_version}"' in config
    assert package_version == lock["version"] == lock["packages"][""]["version"]
    for page in ("index.html", "sources/index.html", "analysis/index.html", "downloader/index.html", "trimmer/index.html", "compiler/index.html"):
        html = (ROOT / "frontend" / page).read_text(encoding="utf-8")
        assert f"/assets/motion/platform-motion.js?v={frontend['version']}" in html
    asset_manifest = json.loads((ROOT / "frontend/public/assets/asset-manifest.json").read_text(encoding="utf-8"))
    assert asset_manifest["app_version"] == frontend["version"]
