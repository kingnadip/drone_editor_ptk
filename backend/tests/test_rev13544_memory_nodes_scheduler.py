from pathlib import Path
import json

from app.services import monitoring_dashboard as monitoring


def test_master_registry_has_exactly_92_operational_nodes_and_archives_legacy_extras():
    config = monitoring.config()
    assert len(config["nodes"]) == 92
    assert len(monitoring.node_registry()["nodes"]) == 92
    assert len(config.get("archived_nodes", [])) == 9
    assert not config.get("legacy_retained_nodes", [])
    assert len(config.get("priority", [])) == 0


def test_compound_video_title_maps_to_all_three_master_nodes():
    config = monitoring.config()
    _, aliases = monitoring.lookup(config)
    title = "29.03_16.20_Pelabuhan Bakauheni, Bbj Muara Pilu, Pelabuhan Sma&pelabuhan Wika_Ramai.mp4"
    matches = monitoring._event_nodes("Pelabuhan Bakauheni", [title], config, aliases)
    assert matches == ["Pel. Bakauheni", "Pel. BBJ Muarapilu", "Pel. Wika Beton & Pel. SMA"]


def test_video_source_link_prefers_real_source_url_then_local_stream():
    assert monitoring._video_source_link({"id": 7}, {"webpage_url": "https://www.youtube.com/watch?v=abcdefghijk"}) == "https://www.youtube.com/watch?v=abcdefghijk"
    assert monitoring._video_source_link({"id": 7}, {}) == "/api/videos/7/stream"


def test_hourly_dashboard_query_is_scoped_to_selected_date_and_uses_group_event_fallback(monkeypatch, tmp_path):
    captured = []

    def fake_query(sql, params=()):
        captured.append((sql, tuple(params)))
        return []

    monkeypatch.setattr(monitoring.db, "query", fake_query)
    from app.downloader import config as downloader_config
    class Settings:
        history_dir = tmp_path
    monkeypatch.setattr(downloader_config, "load_settings", lambda: Settings())
    from app.api import routes_sources
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"videos": [], "sources": []}})
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: {})

    result = monitoring.dashboard(day="2026-12-05")
    source_query, params = captured[0]
    assert "LEFT JOIN location_groups g ON g.id=v.location_group_id" in source_query
    assert "v.event_date>=? AND v.event_date<?" in source_query
    assert params == ("2026-12-05", "2026-12-06", "2026-12-05", "2026-12-06")
    assert any("SELECT DISTINCT substr(event_day,1,10)" in sql for sql, _ in captured[1:])
    assert len(result["rows"]) == 92


def test_hourly_dashboard_scoped_sql_runs_and_maps_group_event_date(monkeypatch, tmp_path):
    import sqlite3
    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript('''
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
        INSERT INTO projects(id,name,location_name) VALUES (1,'Pelabuhan Bakauheni','Pelabuhan Bakauheni');
        INSERT INTO source_videos(id,path,filename,location_name,event_date,event_time,source_meta_json,metadata_json,project_id,location_group_id,uploaded_at,source_origin)
        VALUES (7,'C:/media/29.03_16.20_Pelabuhan Bakauheni, Bbj Muara Pilu, Pelabuhan Sma&pelabuhan Wika_Ramai.mp4','29.03_16.20_Pelabuhan Bakauheni, Bbj Muara Pilu, Pelabuhan Sma&pelabuhan Wika_Ramai.mp4','Pelabuhan Bakauheni',NULL,NULL,'{}','{}',1,9,'2026-12-05T16:30:00','youtube');
    ''')
    captured = []
    def sqlite_query(sql, params=()):
        captured.append((sql, tuple(params)))
        return [dict(row) for row in connection.execute(sql, tuple(params)).fetchall()]

    monkeypatch.setattr(monitoring.db, 'query', sqlite_query)
    from app.downloader import config as downloader_config
    class Settings:
        history_dir = tmp_path
    monkeypatch.setattr(downloader_config, 'load_settings', lambda: Settings())
    from app.api import routes_sources
    monkeypatch.setattr(routes_sources, '_config', lambda: {'youtube': {'videos': [], 'sources': []}})
    monkeypatch.setattr(routes_sources, '_report_video_jobs', lambda: {})

    result = monitoring.dashboard(day='2026-12-05')
    bakauheni = next(row for row in result['rows'] if row['name'] == 'Pel. Bakauheni')
    assert bakauheni['reported_hours'][16] == 1
    assert bakauheni['links_by_hour'][16][0]['url'] == '/api/videos/7/stream'
    bbj = next(row for row in result['rows'] if row['name'] == 'Pel. BBJ Muarapilu')
    composite = next(row for row in result['rows'] if row['name'] == 'Pel. Wika Beton & Pel. SMA')
    assert bbj['reported_hours'][16] == composite['reported_hours'][16] == 1
    assert bbj['links_by_hour'][16][0]['url'] == composite['links_by_hour'][16][0]['url'] == '/api/videos/7/stream'
    assert 'LEFT JOIN location_groups g ON g.id=v.location_group_id' in captured[0][0]
    assert captured[0][1] == ('2026-12-05', '2026-12-06', '2026-12-05', '2026-12-06')
