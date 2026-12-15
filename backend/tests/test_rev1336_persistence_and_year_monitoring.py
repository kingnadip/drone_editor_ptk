from datetime import datetime
import json

from app.services import monitoring_dashboard as md


def test_hourly_monitoring_year_selector_aggregates_clock_hours(monkeypatch, tmp_path):
    rows = [
        {"id": 1, "path": "C:/a.mp4", "location_name": "Pel. Merak", "event_date": "2025-01-02", "event_time": "08:15", "source_meta_json": json.dumps({"video_id": "aaaaaaaaaaa"}), "metadata_json": "{}", "exported": 1, "failed": 0, "export_failed": 0},
        {"id": 2, "path": "C:/b.mp4", "location_name": "Pel. Merak", "event_date": "2025-11-02", "event_time": "08:45", "source_meta_json": json.dumps({"video_id": "bbbbbbbbbbb"}), "metadata_json": "{}", "exported": 0, "failed": 0, "export_failed": 0},
        {"id": 3, "path": "C:/c.mp4", "location_name": "Pel. Merak", "event_date": "2026-01-02", "event_time": "08:30", "source_meta_json": json.dumps({"video_id": "ccccccccccc"}), "metadata_json": "{}", "exported": 0, "failed": 0, "export_failed": 0},
    ]
    monkeypatch.setattr(md, "config", lambda: {"nodes": ["Pel. Merak"], "priority": [], "critical": [], "aliases": {}, "timezone": "Asia/Jakarta", "stale_hours": 4, "grace_minutes": 60})
    monkeypatch.setattr(md.db, "query", lambda *a, **k: rows)
    from app.downloader import config as downloader_config
    class Settings:
        history_dir = tmp_path
    monkeypatch.setattr(downloader_config, "load_settings", lambda: Settings())
    from app.api import routes_sources
    accepted_video = {
        "video_id": "ddddddddddd",
        "monitoring_metadata": {"event_date": "2025-01-02", "event_time": "09:30", "timezone": "Asia/Jakarta"},
        "node_identity": {"status": "identified", "confidence": 0.96, "threshold": 0.85,
                          "ambiguous": False, "node_name": "Pelabuhan Merak"},
    }
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"sources": [], "videos": [accepted_video]}})

    result = md.dashboard(year=2025, now=datetime(2026, 11, 30, 10, 0))
    merak = next(row for row in result["rows"] if row["name"] == "Pel. Merak")
    assert result["period"] == "year" and result["year"] == 2025
    assert merak["hours"][8] == 2
    assert merak["exported_hours"][8] == 1
    assert merak["total"] == 2
    assert merak["discovered"] == 1
    assert md.dashboard(year=2026, now=datetime(2026, 11, 30, 10, 0))["rows"][0]["total"] == 1
    for calendar_year in (2000, 2030, 2050):
        assert md.dashboard(year=calendar_year, now=datetime(2026, 11, 30, 10, 0))["year"] == calendar_year
    # Month isolates January and November records, discovery and export counts.
    january = md.dashboard(year=2025, month=1)
    november = md.dashboard(year=2025, month=11)
    assert january['period'] == 'month' and january['month'] == 1
    assert january['rows'][0]['hours'][8] == 1
    assert january['rows'][0]['exported_hours'][8] == 1
    assert january['rows'][0]['discovered'] == 1
    assert november['rows'][0]['hours'][8] == 1
    assert november['rows'][0]['exported_hours'][8] == 0
    assert november['rows'][0]['discovered'] == 0
    assert md.dashboard(year=2025, month=2)['rows'][0]['total'] == 0
    from app.api.routes_uaip_operations import hourly_monitoring, hourly_monitoring_csv
    assert hourly_monitoring(year=2025, month=1)['rows'][0]['total'] == 1
    response = hourly_monitoring_csv(year=2025, month=1, mode='exported')
    assert 'monitoring-2025-01.csv' in response.headers['content-disposition']
    import csv, io
    records = list(csv.reader(io.StringIO(response.body.decode('utf-8-sig'))))
    assert records[1][1] == '1' and records[1][10] == '1'
    filtered = hourly_monitoring_csv(year=2025, month=1, priority_only=True)
    assert len(list(csv.reader(io.StringIO(filtered.body.decode('utf-8-sig'))))) == 1
    # Legacy individual day remains available to operational worker.
    assert md.dashboard('2025-01-02')['rows'][0]['total'] == 1


def test_hourly_monitoring_rejects_out_of_bounds_calendar_parameters(monkeypatch):
    import pytest
    monkeypatch.setattr(md.db, 'query', lambda *_args, **_kwargs: [])
    assert md.dashboard(year=2050)['year'] == 2050
    assert md.dashboard(day='2050-12-31')['date'] == '2050-12-31'
    for kwargs in ({'year':2026,'month':0},{'year':2026,'month':13},{'month':1},
                   {'day':'2026-01-01','year':2026,'month':1},
                   {'year':1999},{'year':2051},{'day':'2051-01-01'}):
        with pytest.raises(ValueError):
            md.dashboard(**kwargs)


def test_provision_manifest_revision_is_immutable_across_sync_and_retry(monkeypatch, tmp_path):
    import json
    from pathlib import Path
    from app.core.uaip import provisioning, store
    from app.core.config import paths
    old_data = paths.data
    monkeypatch.setenv('ADT_DATA_DIR', str(tmp_path / 'persist'))
    monkeypatch.setenv('DVP_UAIP_DB', str(tmp_path / 'persist' / 'control.sqlite3'))
    paths.refresh()
    manifest_file = tmp_path / 'manifest.json'
    manifest_file.write_text(json.dumps({'manifest_version': 1, 'items': [
        {'item_id': 'test_component', 'title': 'Test Component', 'kind': 'test'}
    ]}), encoding='utf8')
    monkeypatch.setattr(provisioning, 'MANIFEST_PATH', manifest_file)
    try:
        provisioning.sync_manifest()
        with store.connect() as con:
            con.execute("UPDATE uaip_provisioning_items SET attempt=3,state='deferred_resource' WHERE item_id='test_component'")
        first = provisioning.manifest_revision()
        provisioning.sync_manifest()
        with store.connect() as con:
            row = con.execute("SELECT attempt,state FROM uaip_provisioning_items WHERE item_id='test_component'").fetchone()
            count = con.execute("SELECT COUNT(*) FROM uaip_manifest_revisions").fetchone()[0]
        assert (row['attempt'], row['state']) == (3, 'deferred_resource')
        assert count == 1
        manifest_file.write_text(json.dumps({'manifest_version': 2, 'items': [
            {'item_id': 'test_component', 'title': 'Test Component v2', 'kind': 'test'}
        ]}), encoding='utf8')
        provisioning.sync_manifest()
        with store.connect() as con:
            revisions = con.execute("SELECT COUNT(*) FROM uaip_manifest_revisions").fetchone()[0]
            snapshots = con.execute("SELECT COUNT(*) FROM uaip_manifest_item_revisions WHERE item_id='test_component'").fetchone()[0]
            row = con.execute("SELECT attempt,state FROM uaip_provisioning_items WHERE item_id='test_component'").fetchone()
        assert revisions == 2 and snapshots == 2
        assert (row['attempt'], row['state']) == (3, 'deferred_resource')
        assert provisioning.manifest_revision() != first
    finally:
        from app.database import db
        db.close_thread_conn()
        monkeypatch.setenv('ADT_DATA_DIR', str(old_data))
        paths.refresh()
