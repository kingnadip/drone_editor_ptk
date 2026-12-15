from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta, timezone


def _strategy_row(updated_at):
    return {
        "id": uuid.UUID("00000000-0000-4000-8000-000000000001"),
        "tanggal": datetime(2026, 4, 7),
        "jam": time(6, 15),
        "waktu": datetime(2026, 4, 7, 5, 15, tzinfo=timezone(timedelta(hours=7))),
        "link_live": "https://youtube.com/live/testVid0001?feature=share",
        "video_id": "testVid0001",
        "nama_lokasi": "Pel. Gilimanuk",
        "lokasi": "Pel. Gilimanuk",
        "video_title": "PEL. GILIMANUK - BALI | 06.15 WITA",
        "id_lokasi_livestreaming": 6,
        "deleted_at": None,
        "updated_at": updated_at,
    }


def test_strategy_sync_switches_to_indexable_updated_at_delta_after_initial_scan(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db
    from app.services import strategy_postgres as strategy

    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "data"))
    paths.refresh()
    db.init_db()
    monkeypatch.setattr(strategy, "_crypt", lambda value, protect: bytes(byte ^ 0x42 for byte in value))
    strategy._STOP.clear()
    strategy.save({
        "host": "db.example.test", "port": 5432, "database": "testdb",
        "username": "readonly", "password": "test-secret", "sslmode": "require",
        "interval": 60, "days": 7, "date_from": "2026-04-01", "date_to": "2026-04-07",
        "enabled": False, "rights_confirmed": False,
    })

    class Result:
        def __init__(self, rows): self.rows = rows
        def fetchall(self): return self.rows
        def fetchone(self): return self.rows[0] if self.rows else None

    class FakePostgres:
        def __init__(self):
            self.calls = []
            self.read_only = False
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def execute(self, sql, args=()):
            self.calls.append((sql, args))
            if sql.startswith("SHOW"):
                return Result([{"transaction_read_only": "on"}])
            if 'ORDER BY s."tanggal" ASC, s."id" ASC' in sql:
                return Result([_strategy_row(datetime(2026, 4, 7, 10, 0, tzinfo=timezone.utc))])
            if 'ORDER BY s."updated_at" ASC' in sql:
                return Result([])
            return Result([])

    fake = FakePostgres()
    schema = {
        "columns": {"mst_live_streaming": ["id", "tanggal", "updated_at"],
                    "mst_lokasi_livestreaming": []},
        "column_types": {"mst_live_streaming": {"updated_at": "timestamp with time zone"},
                         "mst_lokasi_livestreaming": {}},
        "indexed_columns": {"updated_at", "id"},
        "mapping": {"id": "id", "tanggal": "tanggal", "updated_at": "updated_at"},
        "master_sql": None,
        "video_sql": "SELECT * FROM public.mst_live_streaming s WHERE s.tanggal >= %s AND s.tanggal < %s",
        "master_ready": False,
        "discovered": True,
    }
    monkeypatch.setattr(strategy, "_connect", lambda *_args: fake)
    monkeypatch.setattr(strategy, "_discover_schema", lambda _con: schema)
    try:
        first = strategy.sync_once()
        assert first["ok"] is True, first
        assert first["sync_mode"] == "full_scan"
        assert first["rows"] == 1

        before = len(fake.calls)
        second = strategy.sync_once()
        new_queries = [sql for sql, _args in fake.calls[before:]]
        assert second["ok"] is True
        assert second["sync_mode"] == "incremental"
        assert second["rows"] == 0
        delta_calls=[(sql,args) for sql,args in fake.calls[before:] if 's."updated_at" >= %s' in sql]
        assert delta_calls
        assert len(delta_calls[0][1])==3, 'two date-window parameters plus the incremental timestamp watermark must be bound'
        assert not any('ORDER BY s."tanggal" ASC, s."id" ASC' in sql for sql in new_queries)
    finally:
        db.close_thread_conn()
        paths.data = old_data
        paths.refresh()


def test_delta_keyset_cursor_handles_more_than_one_page_with_equal_timestamp(monkeypatch):
    from app.services import strategy_postgres as strategy

    monkeypatch.setattr(strategy, "PAGE_LIMIT", 2)
    monkeypatch.setattr(strategy, "MAX_PAGES_PER_SYNC", 2)
    stamp = datetime(2026, 4, 7, 10, 0, tzinfo=timezone.utc)
    rows = [
        {"id": str(index), "updated_at": stamp, "tanggal": datetime(2026, 4, 7)}
        for index in range(1, 6)
    ]

    class Result:
        def __init__(self, values): self.values = values
        def fetchall(self): return self.values

    class PagingConnection:
        def __init__(self): self.calls = []
        def execute(self, sql, args=()):
            self.calls.append((sql, args))
            if len(self.calls) == 1:
                return Result(rows[:2])
            if len(self.calls) == 2:
                return Result(rows[2:4])
            return Result([])

    connection = PagingConnection()
    schema = {
        "video_sql": "SELECT * FROM public.mst_live_streaming s WHERE s.tanggal >= %s AND s.tanggal < %s",
        "mapping": {"id": "id"},
    }
    old = {"delta_updated_at": stamp.isoformat(), "delta_cursor_updated_at": None, "delta_cursor_id": None}
    result_rows, pages, complete, cursor, max_timestamp = strategy._select_delta_pages(
        connection, schema, "updated_at", "updated_at", old
    )
    assert len(result_rows) == 4
    assert pages == 2 and complete is False
    assert cursor == (stamp.isoformat(), "4")
    assert max_timestamp == stamp.isoformat()
    assert 'ORDER BY s."updated_at" ASC, s."id" ASC' in connection.calls[0][0]
    assert 'AND (s."updated_at",s."id") > (%s,%s)' in connection.calls[1][0]


def test_batch_summary_list_uses_two_queries_for_many_batches(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db
    from app.services import batch_service

    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "data"))
    paths.refresh()
    db.init_db()
    try:
        now = db.now_iso()
        template = db.scalar("SELECT code FROM templates LIMIT 1")
        project_id = db.insert("projects", {
            "name": "Project batch summary", "template_code": template,
            "created_at": now, "updated_at": now,
        })
        for index in range(12):
            batch_id = db.insert("batch_jobs", {
                "project_id": project_id, "name": f"Batch {index}",
                "template_code": template, "final_duration": 15,
                "trip_mode": "round_trip", "concurrency": 1,
                "metadata_mode": "shared", "status": "queued", "created_at": now,
            })
            video_id = db.insert("source_videos", {
                "project_id": project_id, "batch_id": batch_id,
                "filename": f"video-{index}.mp4", "path": str(tmp_path / f"video-{index}.mp4"),
                "uploaded_at": now,
            })
            db.insert("batch_items", {
                "batch_id": batch_id, "video_id": video_id, "status": "waiting",
                "queue_entered_at": 1000.0 + index,
            })

        calls = []
        original_query = db.query
        def counted_query(sql, params=()):
            calls.append(sql)
            return original_query(sql, params)

        monkeypatch.setattr(batch_service.db, "query", counted_query)
        batches = batch_service.list_batches(include_groups=False)
        assert len(batches) == 12
        assert all(batch["stats"]["total"] == 1 and batch["stats"]["waiting"] == 1 for batch in batches)
        assert all(batch["groups"] == [] for batch in batches)
        assert len(calls) == 2
    finally:
        db.close_thread_conn()
        paths.data = old_data
        paths.refresh()


def test_queue_snapshot_reuses_dispatcher_history_cache(monkeypatch):
    from app.services import trimmer_operations as operations, monitoring_dashboard, editorial_pipeline
    from app.workers import batch_worker

    history_calls = []
    monkeypatch.setattr(batch_worker, "runtime_status", lambda: {
        "cluster_analysis_slots": {"mode": "independent", "enforced": False},
        "dispatcher": {},
    })
    monkeypatch.setattr(batch_worker, "active_items", lambda: set())
    monkeypatch.setattr(batch_worker, "_load_completed_slot_context",
                        lambda cfg, cutoff: history_calls.append((cfg, cutoff)) or (set(), set(), set()))
    monkeypatch.setattr(operations, "resource_snapshot", lambda: {
        "summary": {
            "available_ram_gb": 16, "cpu_load_percent": 10,
            "cpu_physical_cores": 8, "cpu_logical_cores": 16,
            "total_ram_gb": 32,
        },
        "recommendations": {"max_trimmer_concurrency": 1, "trimmer_concurrency_reason": "test"},
        "storage": {"free_bytes": 20 * 1024**3},
    })
    monkeypatch.setattr(operations.admission, "admission_status", lambda **_kwargs: {
        "active_slots": 0, "maintenance_active": False, "provisioning_waiters": 0,
        "render_waiters": 0, "active_roles": {},
    })
    monkeypatch.setattr(operations.admission, "capacity_diagnostics", lambda *_args: {"max_jobs": 1})
    monkeypatch.setattr(operations.db, "get_settings", lambda: {
        "global_trimmer_concurrency": 3, "adaptive_trimmer_concurrency": True,
        "trimmer_profile": "responsive",
    })
    query_calls = []
    monkeypatch.setattr(operations.db, "query", lambda sql, params=(): query_calls.append(sql) or [])
    monkeypatch.setattr(operations.db, "now_iso", lambda: "2026-12-09T00:00:00")
    monkeypatch.setattr(monitoring_dashboard, "config", lambda: {
        "nodes": ["Simpul A"], "aliases": {}, "priority": [], "critical": [],
    })
    monkeypatch.setattr(monitoring_dashboard, "lookup", lambda _cfg: (["Simpul A"], {}))
    monkeypatch.setattr(editorial_pipeline, "latest_auto_generated_plans", lambda: [])

    result = operations._build_queue_status()
    assert result["counts"]["queued"] == 0
    assert len(history_calls) == 1
    # Only the 60-minute throughput query is executed here. The 90-day history
    # is supplied by the dispatcher's shared cache instead of a duplicate scan.
    assert len(query_calls) == 2
    assert "finished_at>=?" in query_calls[1]
    assert "90" not in query_calls[1]



def test_strategy_delta_mode_requires_a_real_timestamp_index():
    from app.services import strategy_postgres as strategy

    schema = {
        "mapping": {"updated_at": "updated_at", "created_at": "created_at"},
        "column_types": {"mst_live_streaming": {
            "updated_at": "timestamp with time zone",
            "created_at": "timestamp without time zone",
        }},
        "indexed_columns": set(),
    }
    assert strategy._incremental_timestamp_column(schema) is None
    # created_at cannot be used as a substitute when updated_at exists:
    # edits to existing records would be invisible to the delta reader.
    schema["indexed_columns"] = {"created_at"}
    assert strategy._incremental_timestamp_column(schema) is None
    schema["mapping"].pop("updated_at")
    assert strategy._incremental_timestamp_column(schema) == (
        "created_at", "created_at", "timestamp without time zone"
    )


def test_queue_snapshot_is_persisted_and_loaded_from_existing_data_root(monkeypatch, tmp_path):
    from app.services import trimmer_operations as operations

    monkeypatch.setattr(operations.paths, "data", tmp_path)
    expected = {"counts": {"queued": 4, "active": 2}, "snapshot_status": "ready"}
    operations._persist_queue_status(expected)
    loaded = operations._load_persisted_queue_status()
    assert loaded is not None
    snapshot, age = loaded
    assert snapshot == expected
    assert age >= 0
    assert (tmp_path / "trimmer" / "queue-status-snapshot.json").is_file()


def test_strategy_delta_query_binds_base_date_window_and_typed_timestamp_cursor():
    from datetime import date, datetime, timezone
    import uuid
    from app.services import strategy_postgres as strategy

    class Result:
        def fetchall(self): return []
        def fetchone(self): return None

    class StrictConnection:
        def __init__(self): self.calls=[]
        def execute(self, sql, args=()):
            self.calls.append((sql,args))
            assert sql.count('%s') == len(args), (sql,args)
            return Result()

    schema={
        'video_sql':'SELECT * FROM public.mst_live_streaming s WHERE s.tanggal >= %s AND s.tanggal < %s',
        'mapping':{'id':'id'},
        'column_types':{'mst_live_streaming':{'id':'uuid','updated_at':'timestamp with time zone'}},
    }
    con=StrictConnection()
    window=(date(2026,4,1),date(2026,4,15))
    strategy._select_delta_pages(con,schema,'updated_at','updated_at',{},
        timestamp_type='timestamp with time zone',base_args=window)
    sql,args=con.calls[0]
    assert len(args)==3 and tuple(args[:2])==window
    assert isinstance(args[2],datetime) and args[2].tzinfo is not None

    con=StrictConnection()
    stamp=datetime(2026,4,7,10,15,tzinfo=timezone.utc)
    old={'delta_cursor_updated_at':stamp.isoformat(),'delta_cursor_id':str(uuid.UUID(int=7))}
    strategy._select_delta_pages(con,schema,'updated_at','updated_at',old,
        timestamp_type='timestamp with time zone',base_args=window)
    sql,args=con.calls[0]
    assert 'AND (s."updated_at",s."id") > (%s,%s)' in sql
    assert len(args)==4 and isinstance(args[2],datetime) and isinstance(args[3],uuid.UUID)


def test_strategy_keyset_cursor_preserves_timestamp_precision_and_typed_ids():
    import uuid
    from datetime import datetime
    from app.services import strategy_postgres as strategy
    stamp=datetime(2026,4,7,10,15,30,123456)
    encoded=strategy._keyset_date_value(stamp,'timestamp without time zone')
    assert encoded=='2026-04-07T10:15:30.123456'
    assert strategy._keyset_date_parameter(encoded,'timestamp without time zone')==stamp
    assert strategy._keyset_date_value(stamp,'date')=='2026-04-07'
    assert strategy._keyset_id_parameter('42','bigint')==42
    ident=uuid.UUID(int=42)
    assert strategy._keyset_id_parameter(str(ident),'uuid')==ident


def test_strategy_rolling_window_includes_future_scheduled_days(monkeypatch):
    from datetime import datetime
    from app.services import strategy_postgres as strategy
    class FixedDateTime(datetime):
        @classmethod
        def now(cls,tz=None):
            value=cls(2026,4,7,12,0)
            return value.replace(tzinfo=tz) if tz else value
    monkeypatch.setattr(strategy,'datetime',FixedDateTime)
    cfg=strategy._validate({'days':7,'future_days':7})
    start,end=strategy._window(cfg)
    assert start.date().isoformat()=='2026-04-01'
    assert (end.date()).isoformat()=='2026-04-15'  # exclusive; includes 7 future calendar days

