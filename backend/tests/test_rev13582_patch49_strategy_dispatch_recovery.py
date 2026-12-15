from datetime import datetime, timezone, timedelta
import json
import sqlite3

import pytest


@pytest.fixture
def strategy_local(monkeypatch, tmp_path):
    old = paths.data
    def select(name):
        db.close_thread_conn()
        monkeypatch.setenv('ADT_DATA_DIR', str(tmp_path / name))
        monkeypatch.setenv('DVP_UAIP_DB', str(tmp_path / name / 'control.sqlite3'))
        paths.refresh(); db.init_db()
    select('A')
    monkeypatch.setattr(strategy, '_crypt', lambda value, protect: bytes(x ^ 0x42 for x in value))
    strategy._STOP.clear()
    yield select
    db.close_thread_conn()
    monkeypatch.setenv('ADT_DATA_DIR', str(old))
    paths.refresh()

from app.core.config import paths
from app.database import db
from app.services import monitoring_dashboard, strategy_postgres as strategy


def test_video_id_column_survives_non_youtube_internal_link():
    assert strategy._video_id({
        'video_id': 'testVid0001',
        'link_live': 'https://dvp.local/live/stream/42',
    }) == 'testVid0001'
    assert strategy._video_id({
        'video_id': 'testVid0001',
        'link_live': 'https://youtube.com/watch?v=otherVid001',
    }) is None
    assert strategy._video_id({
        'video_id': None,
        'link_live': 'https://youtu.be/testVid0001',
    }) == 'testVid0001'


def test_updated_at_present_but_unindexed_never_falls_back_to_created_at():
    schema = {
        'mapping': {'updated_at': 'updated_at', 'created_at': 'created_at'},
        'column_types': {'mst_live_streaming': {
            'updated_at': 'timestamp without time zone',
            'created_at': 'timestamp without time zone',
        }},
        'indexed_columns': {'created_at'},
    }
    assert strategy._incremental_timestamp_column(schema) is None
    schema['indexed_columns'] = {'updated_at'}
    assert strategy._incremental_timestamp_column(schema) == (
        'updated_at', 'updated_at', 'timestamp without time zone'
    )


def test_schema_joins_location_name_without_coordinate_columns():
    class FakePg:
        __module__ = 'psycopg'

        def execute(self, sql):
            if sql == strategy.SCHEMA_SQL:
                return type('Result', (), {'fetchall': lambda self: [
                    {'table_name': 'mst_live_streaming', 'column_name': 'id', 'data_type': 'integer'},
                    {'table_name': 'mst_live_streaming', 'column_name': 'tanggal', 'data_type': 'date'},
                    {'table_name': 'mst_live_streaming', 'column_name': 'jam', 'data_type': 'time without time zone'},
                    {'table_name': 'mst_live_streaming', 'column_name': 'video_id', 'data_type': 'character varying'},
                    {'table_name': 'mst_live_streaming', 'column_name': 'link_live', 'data_type': 'text'},
                    {'table_name': 'mst_live_streaming', 'column_name': 'id_lokasi_livestreaming', 'data_type': 'integer'},
                    {'table_name': 'mst_live_streaming', 'column_name': 'video_title', 'data_type': 'text'},
                    {'table_name': 'mst_lokasi_livestreaming', 'column_name': 'id', 'data_type': 'integer'},
                    {'table_name': 'mst_lokasi_livestreaming', 'column_name': 'nama_lokasi', 'data_type': 'text'},
                ]})()
            return type('Result', (), {'fetchall': lambda self: []})()

    schema = strategy._discover_schema(FakePg())
    assert schema['master_ready'] is False
    assert schema['location_join_ready'] is True
    assert 'LEFT JOIN public."mst_lokasi_livestreaming"' in schema['video_sql']
    assert 'l."nama_lokasi" AS nama_lokasi' in schema['video_sql']


def test_priority_sql_orders_critical_before_regular_and_priority(monkeypatch):
    cfg = {
        'nodes': ['Pel. Gilimanuk', 'Pel. Merak', 'Gerbang Tol Bawen'],
        'priority': ['Pel. Merak'],
        'critical': ['Pel. Gilimanuk'],
        'aliases': {},
    }
    monkeypatch.setattr(monitoring_dashboard, 'config', lambda: cfg)
    order, params = monitoring_dashboard.priority_sql_order_clause('payload_json')
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE jobs (job_id TEXT, payload_json TEXT, created_at TEXT)')
    rows = [
        ('normal', json.dumps({'report_metadata': {'location': 'Gerbang Tol Bawen'}}), '2026-01-01'),
        ('priority', json.dumps({'report_metadata': {'location': 'Pelabuhan Merak'}}), '2026-01-01'),
        ('critical', json.dumps({'report_metadata': {'location': 'Pelabuhan Gilimanuk'}}), '2026-01-01'),
    ]
    conn.executemany('INSERT INTO jobs VALUES(?,?,?)', rows)
    result = conn.execute(f'SELECT job_id FROM jobs ORDER BY {order}, created_at', params).fetchall()
    assert [x[0] for x in result] == ['critical', 'priority', 'normal']


def test_strategy_priority_details_carries_critical_tier(monkeypatch):
    cfg = {
        'nodes': ['Pel. Gilimanuk'], 'priority': [],
        'critical': ['Pel. Gilimanuk'], 'aliases': {},
    }
    monkeypatch.setattr(monitoring_dashboard, 'config', lambda: cfg)
    result = strategy._strategy_priority_details({
        'event': {'location': 'Pelabuhan Gilimanuk'},
        'source_location': 'Pel. Gilimanuk',
        'title': 'Live Pelabuhan Gilimanuk',
        'naming': {},
    })
    assert result['priority_tier'] == 'critical'
    assert result['priority_rank'] == 0
    assert result['priority_nodes']


def test_orphaned_metadata_processing_is_requeued_but_active_worker_is_not(monkeypatch):
    from app.api import routes_sources

    now = datetime.now(timezone.utc)
    stale = (now - timedelta(minutes=45)).isoformat()
    source = {
        'source_id': 'orphaned-source', 'metadata_status': 'processing',
        'metadata_started_at': stale, 'metadata_queued_at': stale,
    }
    current = {'youtube': {'sources': [source]}}
    writes = []
    scheduled = []
    monkeypatch.setattr(routes_sources, '_config', lambda: current)
    monkeypatch.setattr(routes_sources, '_write_json', lambda name, value: writes.append((name, value.copy())))
    monkeypatch.setattr(routes_sources, '_schedule_report_intake_job', lambda source_id: scheduled.append(source_id) or True)
    monkeypatch.setattr(routes_sources, '_source_lock', lambda source_id: type('Lock', (), {'locked': lambda self: False})())
    with routes_sources._REPORT_INTAKE_PENDING_LOCK:
        routes_sources._REPORT_INTAKE_PENDING.discard('orphaned-source')

    assert routes_sources._retry_due_report_metadata(current) == 1
    assert source['metadata_status'] == 'queued'
    assert source['metadata_started_at'] is None
    assert scheduled == ['orphaned-source']
    assert writes

    source['metadata_status'] = 'processing'
    source['metadata_started_at'] = stale
    monkeypatch.setattr(routes_sources, '_source_lock', lambda source_id: type('Lock', (), {'locked': lambda self: True})())
    scheduled.clear(); writes.clear()
    assert routes_sources._retry_due_report_metadata(current) == 0
    assert source['metadata_status'] == 'processing'
    assert scheduled == [] and writes == []


def test_strategy_pipeline_progress_counts_jobs_by_source_id_not_video_only(monkeypatch, tmp_path):
    old = paths.data
    monkeypatch.setattr(paths, 'data', tmp_path)
    monkeypatch.setenv('ADT_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('DVP_UAIP_DB', str(tmp_path / 'control.sqlite3'))
    paths.refresh(); db.close_thread_conn(); db.init_db()
    try:
        strategy._schema(db.get_conn())
        conn = db.get_conn()
        conn.execute("INSERT INTO uaip_strategy_inbox(source,source_id,video_id,payload,state,updated,payload_hash) VALUES(?,?,?,?,?,?,?)",
                     ('strategy_postgresql', 'source-A', 'sameVideo001', '{}', 'queued', 1.0, 'a'))
        conn.execute("INSERT INTO uaip_strategy_inbox(source,source_id,video_id,payload,state,updated,payload_hash) VALUES(?,?,?,?,?,?,?)",
                     ('strategy_postgresql', 'source-B', 'sameVideo001', '{}', 'queued', 2.0, 'b'))
        for source_id, status in [('source-A', 'downloaded'), ('source-B', 'failed')]:
            payload = json.dumps({'source': 'strategy_postgresql', 'strategy_source_id': source_id})
            conn.execute("INSERT INTO source_video_jobs(job_id,video_id,status,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                         ('job-' + source_id, 'sameVideo001', status, payload, '2026-01-01', '2026-01-01'))
        result = strategy.pipeline_progress(conn, 'strategy_postgresql')
        assert result['registered'] == 2
        assert result['downloaded'] == 1
        assert result['failed'] == 1
    finally:
        db.close_thread_conn()
        monkeypatch.setattr(paths, 'data', old)
        paths.refresh()


def test_strategy_schedule_pending_jobs_prioritizes_critical_node(monkeypatch, tmp_path):
    from app.services import strategy_postgres as strategy
    cfg = {
        'nodes': ['Pel. Gilimanuk', 'Pel. Merak'],
        'priority': ['Pel. Merak'], 'critical': ['Pel. Gilimanuk'], 'aliases': {},
    }
    monkeypatch.setattr(monitoring_dashboard, 'config', lambda: cfg)
    old = paths.data
    monkeypatch.setattr(paths, 'data', tmp_path)
    monkeypatch.setenv('ADT_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('DVP_UAIP_DB', str(tmp_path / 'control.sqlite3'))
    paths.refresh(); db.close_thread_conn(); db.init_db()
    scheduled = []
    try:
        conn = db.get_conn(); strategy._schema(conn)
        jobs = [
            ('normal', 'Gerbang Tol Bawen'),
            ('priority', 'Pelabuhan Merak'),
            ('critical', 'Pelabuhan Gilimanuk'),
        ]
        for job_id, location in jobs:
            payload = json.dumps({
                'source': 'strategy_postgresql', 'strategy_source_id': job_id,
                'report_metadata': {'location': location},
            })
            conn.execute("INSERT INTO source_video_jobs(job_id,video_id,status,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                         (job_id, job_id + 'Video001', 'queued_source_discovery', payload, '2026-01-01', '2026-01-01'))
        from app.api import routes_sources
        monkeypatch.setattr(routes_sources, '_schedule_report_video_job', lambda job_id: scheduled.append(job_id) or True)
        result = strategy.schedule_pending_jobs(limit=10)
        assert result['scheduled'] == 3
        assert scheduled == ['critical', 'priority', 'normal']
    finally:
        db.close_thread_conn()
        monkeypatch.setattr(paths, 'data', old)
        paths.refresh()


def test_sync_retries_local_inbox_even_when_postgres_returns_rows(strategy_local, monkeypatch):
    from test_rev13341_strategy import config as strategy_config, row as strategy_row, Fake
    from app.api import routes_sources
    monkeypatch.setattr(routes_sources, '_schedule_report_video_job', lambda job_id: True)
    fake = Fake([strategy_row()])
    monkeypatch.setattr(strategy, '_connect', lambda *args: fake)
    strategy.save(strategy_config(rights_confirmed=True))
    calls = []
    monkeypatch.setattr(strategy, '_dispatch_pending_local_inbox',
                        lambda *args, **kwargs: calls.append(True) or {'existing_job': 1})
    result = strategy.sync_once()
    assert result['ok'] is True
    assert result['rows'] == 1
    assert calls == [True]
    assert result['states']['existing_job'] >= 1


def test_youtube_historical_queue_is_critical_first_then_oldest_first(monkeypatch):
    from app.api import routes_sources
    cfg = {
        'nodes': ['Pel. Gilimanuk', 'Pel. Merak', 'Gerbang Tol Bawen'],
        'priority': ['Pel. Merak'], 'critical': ['Pel. Gilimanuk'], 'aliases': {},
    }
    monkeypatch.setattr(monitoring_dashboard, 'config', lambda: cfg)
    source = {}
    rows = [
        {'video_id': 'normalVideo01', 'monitoring_metadata': {'node_name': 'Gerbang Tol Bawen', 'event_date': '2026-01-01'}},
        {'video_id': 'criticalNew01', 'monitoring_metadata': {'node_name': 'Pelabuhan Gilimanuk', 'event_date': '2026-01-10'}},
        {'video_id': 'priorityOld01', 'monitoring_metadata': {'node_name': 'Pelabuhan Merak', 'event_date': '2026-01-01'}},
        {'video_id': 'criticalOld01', 'monitoring_metadata': {'node_name': 'Pelabuhan Gilimanuk', 'event_date': '2026-01-02'}},
    ]
    ordered = sorted(rows, key=lambda row: routes_sources._youtube_queue_order_key(row, source))
    assert [row['video_id'] for row in ordered] == [
        'criticalOld01', 'criticalNew01', 'priorityOld01', 'normalVideo01'
    ]
