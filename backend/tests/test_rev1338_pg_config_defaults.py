from pathlib import Path

from app.services import strategy_postgres


def test_strategy_connection_defaults_are_embedded_but_disabled_until_operator_consent():
    config = strategy_postgres.DEFAULT_CONFIG
    assert config["host"] == "192.168.59.128"
    assert config["port"] == 5432
    assert config["database"] == "strategidb"
    assert config["username"] == "nusantarahub"
    assert config["enabled"] is False
    assert config["rights_confirmed"] is False
    assert "password" not in config


def test_gis_and_aerial_pages_are_not_registered_in_the_application_source():
    root = Path(__file__).resolve().parents[2]
    app = (root / "frontend/src/trimmer/App.jsx").read_text(encoding="utf-8")
    sidebar = (root / "frontend/src/shared/PlatformSidebar.jsx").read_text(encoding="utf-8")
    operations = (root / "backend/app/api/routes_uaip_operations.py").read_text(encoding="utf-8")
    assert 'case "gis"' not in app
    assert 'case "aerial"' not in app
    assert 'key: "gis"' not in sidebar
    assert 'key: "aerial"' not in sidebar
    assert "'/gis/" not in operations
    assert '"/aerial/' not in operations


def test_retired_gis_and_aerial_routes_are_not_registered():
    from app.api import routes_uaip_operations, routes_ai_connectors
    operations = {route.path for route in routes_uaip_operations.router.routes}
    connectors = {route.path for route in routes_ai_connectors.router.routes}
    assert not any("/gis" in path or "/aerial" in path for path in operations)
    assert not any("aerial-suite" in path or "classify-source" in path for path in connectors)


def test_gis_aerial_cache_cleanup_preserves_core_trimmer_model_and_operator_datasets(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[2]
    data = tmp_path / "data"
    local = tmp_path / "local"
    retired = data / "models" / "dataset" / "hagdavs_aerial_dataset"
    retired.mkdir(parents=True)
    (retired / "operator-data.bin").write_bytes(b"operator training data")
    osm_data = data / "osm" / "indonesia.osm.pbf"
    osm_data.parent.mkdir(parents=True)
    osm_data.write_bytes(b"retired osm")
    photogrammetry = local / "DVP-AI" / "environments" / "photogrammetry"
    photogrammetry.mkdir(parents=True)
    (photogrammetry / "runtime.bin").write_bytes(b"retired runtime")
    general_dataset = data / "models" / "dataset" / "cityscapes"
    general_dataset.mkdir(parents=True)
    (general_dataset / "operator-data.bin").write_bytes(b"preserve unrelated dataset")
    retired_model = local / "DVP-AI" / "cache" / "torch" / "hub" / "checkpoints" / "dinov2_vits14_pretrain.pth"
    retired_model.parent.mkdir(parents=True)
    retired_model.write_bytes(b"retired")
    core = data / "models" / "object_detection_yolox_2022nov.onnx"
    core.parent.mkdir(parents=True, exist_ok=True)
    core.write_bytes(b"core")
    monkeypatch.setenv("DVP_DATA_DIR", str(data))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    script = root / "scripts" / "ops" / "remove_gis_aerial_assets.py"
    result = subprocess.run([sys.executable, str(script), "--apply", "--once"],
                            cwd=root, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    # All directories under models/dataset are operator-owned training data;
    # the cleanup script intentionally protects them even if a folder name
    # resembles a retired aerial/GIS asset.
    assert (retired / "operator-data.bin").is_file()
    assert not osm_data.exists()
    assert not photogrammetry.exists()
    assert not retired_model.exists()
    assert core.is_file()
    assert (general_dataset / "operator-data.bin").is_file()
    assert (data / ".rev13310_geo_aerial_cleanup.done").is_file()


def test_strategy_status_repairs_blank_legacy_connection_fields(monkeypatch):
    import sqlite3
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    monkeypatch.setattr(strategy_postgres.db, "get_conn", lambda: connection)
    monkeypatch.setattr(strategy_postgres, "_read", lambda: {
        "host": "", "database": "", "username": "", "enabled": False
    })
    status = strategy_postgres.status()
    assert status["config"]["host"] == "192.168.59.128"
    assert status["config"]["port"] == 5432
    assert status["config"]["database"] == "strategidb"
    assert status["config"]["username"] == "nusantarahub"
    assert status["config"]["enabled"] is False
    connection.close()
