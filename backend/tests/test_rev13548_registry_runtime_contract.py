from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services import monitoring_dashboard as monitoring


TITLE = (
    "29.03_16.20_Pelabuhan Bakauheni, Bbj Muara Pilu, "
    "Pelabuhan Sma&pelabuhan Wika_Ramai.mp4"
)
EXPECTED = ["Pel. Bakauheni", "Pel. BBJ Muarapilu", "Pel. Wika Beton & Pel. SMA"]


def _reset_config_cache():
    monitoring._CONFIG_CACHE = None
    monitoring._CONFIG_CACHE_KEY = None


def test_master_is_exactly_92_unique_and_compound_title_uses_one_primary_project():
    cfg = monitoring.config()
    nodes = cfg["nodes"]
    assert len(nodes) == 92
    assert len({monitoring.key(name) for name in nodes}) == 92
    assert monitoring.registered_nodes_in_text(TITLE, cfg) == EXPECTED

    from app.services.batch_service import _canonical_project_name
    assert _canonical_project_name(TITLE, None) == "Pel. Bakauheni"
    assert _canonical_project_name(TITLE, "Pelabuhan Bakauheni") == "Pel. Bakauheni"


def test_runtime_override_cannot_expand_master_or_duplicate_rows(monkeypatch, tmp_path):
    master = monitoring._master_nodes_from_disk()
    override = tmp_path / "monitoring" / "nodes.json"
    override.parent.mkdir(parents=True)
    override.write_text(json.dumps({
        "schema": 1,
        "nodes": master + ["PEL. BAKAUHENI", "Pelabuhan Bakauheni", "Simpul Baru Tak Resmi"],
        "priority": ["Pelabuhan Bakauheni", "Simpul Baru Tak Resmi"],
        "critical": ["Simpul Baru Tak Resmi"],
        "aliases": {"Alias operator Bakauheni": "Pel. Bakauheni"},
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(monitoring.paths, "data", tmp_path)
    _reset_config_cache()
    try:
        cfg = monitoring.config()
        registry = monitoring.node_registry()
        assert len(cfg["nodes"]) == registry["registered_nodes"] == 92
        assert len({monitoring.key(x) for x in registry["nodes"]}) == 92
        assert cfg["priority"] == ["Pel. Bakauheni"]
        assert cfg["critical"] == []
        assert "Simpul Baru Tak Resmi" in cfg["archived_nodes"]

        saved = json.loads(override.read_text(encoding="utf-8"))
        assert len(saved["nodes"]) == 92
        assert len({monitoring.key(x) for x in saved["nodes"]}) == 92
        assert "Simpul Baru Tak Resmi" in saved["archived_nodes"]
        assert cfg["aliases"]["Alias operator Bakauheni"] == "Pel. Bakauheni"
    finally:
        _reset_config_cache()


def test_registry_write_paths_keep_92_base_and_persist_explicit_custom_nodes(monkeypatch, tmp_path):
    monkeypatch.setattr(monitoring.paths, "data", tmp_path)
    _reset_config_cache()
    try:
        created = monitoring.add_node("Pelabuhan Uji Rev13549", True)
        assert created["persisted"] is True
        assert created["master_node_count"] == 92
        assert created["custom_node_count"] == 1
        assert created["created_node"]["priority"] is True
        reread = monitoring.node_registry()
        assert reread["master_node_count"] == 92
        assert reread["custom_node_count"] == 1
        assert any(row["name"] == "Pelabuhan Uji Rev13549" and row["priority"] for row in reread["nodes"])
        with pytest.raises(ValueError, match="jenis fasilitas transportasi"):
            monitoring.add_node("Lokasi Bukan Fasilitas", False)
        with pytest.raises(ValueError, match="alias"):
            monitoring.add_node("Pelabuhan Bakauheni", True)
        payload = monitoring.export_cluster_node_registry()
        assert len(payload["master_nodes"]) == 92
        assert payload["custom_nodes"] == ["Pelabuhan Uji Rev13549"]
    finally:
        _reset_config_cache()


def test_every_matching_compound_node_has_the_same_source_url_in_hourly_projection(monkeypatch, tmp_path):
    import sqlite3

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE source_videos (
            id INTEGER PRIMARY KEY, path TEXT, filename TEXT, location_name TEXT,
            event_date TEXT, event_time TEXT, source_meta_json TEXT, metadata_json TEXT,
            project_id INTEGER, location_group_id INTEGER, uploaded_at TEXT, source_origin TEXT
        );
        CREATE TABLE location_groups (id INTEGER PRIMARY KEY, event_date TEXT, event_time TEXT);
        CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, location_name TEXT);
        CREATE TABLE final_videos (id INTEGER PRIMARY KEY, source_video_id INTEGER, project_id INTEGER);
        CREATE TABLE export_jobs (id INTEGER PRIMARY KEY, final_video_id INTEGER, kind TEXT, status TEXT);
        CREATE TABLE batch_items (id INTEGER PRIMARY KEY, video_id INTEGER, status TEXT);
        INSERT INTO location_groups(id,event_date,event_time) VALUES (9,'2026-12-05','16:20');
        INSERT INTO projects(id,name,location_name) VALUES (1,'Pel. Bakauheni','Pel. Bakauheni');
    """)
    connection.execute(
        """INSERT INTO source_videos(id,path,filename,location_name,event_date,event_time,
           source_meta_json,metadata_json,project_id,location_group_id,uploaded_at,source_origin)
           VALUES (7,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "C:/media/" + TITLE, TITLE, "Pel. Bakauheni", None, None, "{}",
            json.dumps({"webpage_url": "https://www.youtube.com/watch?v=abcdefghijk"}),
            1, 9, "2026-12-05T16:30:00", "youtube",
        ),
    )
    connection.commit()

    monkeypatch.setattr(monitoring.db, "query", lambda sql, params=(): [
        dict(row) for row in connection.execute(sql, tuple(params)).fetchall()
    ])
    from app.downloader import config as downloader_config
    class Settings:
        history_dir = tmp_path
    monkeypatch.setattr(downloader_config, "load_settings", lambda: Settings())
    from app.api import routes_sources
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"videos": [], "sources": []}})
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: {})

    result = monitoring.dashboard(day="2026-12-05")
    assert len(result["rows"]) == 92
    for name in EXPECTED:
        row = next(r for r in result["rows"] if r["name"] == name)
        assert row["reported_hours"][16] == 1
        assert row["links_by_hour"][16][0]["url"] == "https://www.youtube.com/watch?v=abcdefghijk"
