import json
from pathlib import Path

import pytest

from app.core.storage_layout import resolve_storage_layout
from app.services.node_naming import normalize_transport_node_name


def test_first_backend_boot_pins_storage_and_ignores_stale_restart_environment(tmp_path, monkeypatch):
    local_app_data = tmp_path / "LocalAppData"
    first_home = tmp_path / "DVP" / "Users" / "operator"
    first_data = first_home / "data"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("DVP_HOME", str(first_home))
    monkeypatch.setenv("DVP_DATA_DIR", str(first_data))
    monkeypatch.delenv("DVP_STORAGE_OVERRIDE", raising=False)

    from app.core.config import Paths
    paths = Paths()
    paths.ensure()  # Production bootstrap calls this historical method.

    anchor = local_app_data / "DroneVideoPlatform" / "storage-location.json"
    assert anchor.is_file(), "Paths.ensure() must create the per-user storage anchor on first boot"
    saved = json.loads(anchor.read_text(encoding="utf-8"))
    assert Path(saved["home"]) == first_home
    assert Path(saved["data"]) == first_data
    assert (first_data / "database").is_dir()

    # A new launcher inherits stale environment values from another release.
    monkeypatch.setenv("DVP_HOME", str(tmp_path / "stale-empty-root"))
    monkeypatch.setenv("DVP_DATA_DIR", str(tmp_path / "stale-empty-root" / "data"))
    restarted = resolve_storage_layout()
    assert restarted.home == first_home
    assert restarted.data == first_data
    assert not (tmp_path / "stale-empty-root" / "data").exists()


def test_explicit_storage_override_is_opt_in_and_updates_anchor(tmp_path, monkeypatch):
    local_app_data = tmp_path / "LocalAppData"
    first = tmp_path / "first"
    second = tmp_path / "second"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("DVP_HOME", str(first))
    monkeypatch.setenv("DVP_DATA_DIR", str(first / "data"))
    monkeypatch.delenv("DVP_STORAGE_OVERRIDE", raising=False)
    from app.core.config import Paths
    Paths().ensure()

    monkeypatch.setenv("DVP_STORAGE_OVERRIDE", "1")
    monkeypatch.setenv("DVP_HOME", str(second))
    monkeypatch.setenv("DVP_DATA_DIR", str(second / "data"))
    Paths().ensure()
    payload = json.loads((local_app_data / "DroneVideoPlatform" / "storage-location.json").read_text(encoding="utf-8"))
    assert Path(payload["home"]) == second
    assert Path(payload["data"]) == second / "data"


def test_master_manifest_is_exactly_92_and_names_normalize_to_canonical_node():
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "config" / "monitoring_nodes.json").read_text(encoding="utf-8"))
    assert len(manifest["nodes"]) == 92
    assert manifest["nodes"][0] == "Pel. Bakauheni"
    assert manifest["nodes"][-1] == "UNIT PENYELENGGARA PELABUHAN KELAS II NABIRE"

    variants = [
        "Pelabuhan Gilimanuk I",
        "Pelabuhan Gilimanuk Tgl 24 Mar",
        "Pelabuhan Gilimanuk Rabu",
        "Pelabuhan Gilimanuk Normal Lancar",
        "Pelabuhan Gilimanuk Rabu Normal Lancar",
    ]
    assert {normalize_transport_node_name(value) for value in variants} == {"Pelabuhan Gilimanuk"}

    assert normalize_transport_node_name("Pelabuhan Bbj Bojonegara") == "Pelabuhan BBJ Bojonegara"
    assert normalize_transport_node_name("Pel. BBJ Muarapilu") == "Pelabuhan BBJ Muarapilu"
    assert normalize_transport_node_name("Pelabuhan Domestik Dan Internasional") == ""


def test_broken_youtube_inventory_is_never_replaced_by_empty_defaults(tmp_path, monkeypatch):
    from app.api import routes_sources

    monkeypatch.setattr(routes_sources.paths, "data", tmp_path)
    path = routes_sources._root() / "config.json"
    original = b'{ "youtube": [partial and invalid'
    path.write_bytes(original)
    with pytest.raises(RuntimeError, match="File asli dipertahankan"):
        routes_sources._read_json("config.json", {"youtube": {"sources": [], "videos": []}})
    assert path.read_bytes() == original


def test_youtube_summary_is_read_only_and_serves_last_good_snapshot_on_parse_error(tmp_path, monkeypatch):
    from app.api import routes_sources

    monkeypatch.setattr(routes_sources, "_root", lambda: tmp_path)
    routes_sources._YOUTUBE_SUMMARY_CACHE.clear()
    routes_sources._YOUTUBE_SUMMARY_CACHE.update({"mtime_ns": -1, "sources_count": 0, "video_count": 0, "updated_at": None})
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"youtube": {"sources": [{"id": "s1"}, {"id": "s2"}], "videos": [{"id": "v1"}]}}), encoding="utf-8")
    monkeypatch.setattr(routes_sources, "_config", lambda: (_ for _ in ()).throw(AssertionError("summary must not call mutating _config")))
    snapshot = routes_sources.youtube_inventory_summary()
    assert snapshot["available"] is True
    assert snapshot["sources_count"] == 2
    assert snapshot["video_count"] == 1

    cfg.write_text("{broken", encoding="utf-8")
    stale = routes_sources.youtube_inventory_summary()
    assert stale["available"] is True and stale["stale"] is True
    assert stale["sources_count"] == 2 and stale["video_count"] == 1
    assert "read_error" in stale
