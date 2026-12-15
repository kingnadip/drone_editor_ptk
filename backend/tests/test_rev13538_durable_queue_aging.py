from __future__ import annotations

import time

import pytest


def _reset_admission(gate):
    with gate._cv:
        gate._active = 0
        gate._roles.clear()
        gate._wait_roles.clear()
        gate._waiting_high = 0
        gate._waiting_background = 0
        gate._waiting_render = 0
        gate._render_queue.clear()
        gate._production_queue.clear()
        gate._background_since = None
        gate._maintenance = False
        gate._provision_waiters = 0
        gate._shutdown.clear()


def test_background_aging_helper_exists_and_clamps(monkeypatch):
    from app.core.uaip import admission
    monkeypatch.setenv("DVP_ADMISSION_AGING_SECONDS", "900")
    assert admission._background_aging_seconds() == 900
    monkeypatch.setenv("DVP_ADMISSION_AGING_SECONDS", "2")
    assert admission._background_aging_seconds() == 60
    monkeypatch.setenv("DVP_ADMISSION_AGING_SECONDS", "99999")
    assert admission._background_aging_seconds() == 3600
    monkeypatch.setenv("DVP_ADMISSION_AGING_SECONDS", "invalid")
    assert admission._background_aging_seconds() == 900


def test_durable_background_age_survives_retry_context(monkeypatch):
    from app.core.uaip import admission
    _reset_admission(admission)
    monkeypatch.setattr(admission, "capacity", lambda: 1)
    monkeypatch.setattr(admission, "production_pending", lambda exclude_item_id=None: True)
    monkeypatch.setenv("DVP_ADMISSION_AGING_SECONDS", "60")
    queued_at = time.time() - 61
    with admission.slot(priority="background", role="trimmer", defer_if_production=True,
                        ignore_item_id=42, wait_seconds=0.1, background_queued_at=queued_at):
        assert admission.admission_status()["active_roles"]["trimmer"] == 1
    assert admission.admission_status()["active_slots"] == 0


def test_fresh_background_job_defers_without_becoming_analysis_error(monkeypatch):
    from app.core.uaip import admission
    _reset_admission(admission)
    monkeypatch.setattr(admission, "capacity", lambda: 1)
    monkeypatch.setattr(admission, "production_pending", lambda exclude_item_id=None: True)
    with pytest.raises(admission.AdmissionDeferred, match="event hari ini"):
        with admission.slot(priority="background", role="trimmer", defer_if_production=True,
                            ignore_item_id=43, wait_seconds=0.1, background_queued_at=time.time()):
            pass


def test_batch_worker_passes_durable_queue_timestamp_to_admission(monkeypatch):
    from app.workers import batch_worker
    from app.core.uaip import admission
    from app.services import multipc
    seen = {}
    updates = []
    item = {"id": 7, "batch_id": 2, "video_id": 9, "queue_entered_at": 123456.0, "status": "analyzing",
            "error": "name '_background_aging_seconds' is not defined",
            "error_code": "WORKER_PRE_ADMISSION_ERROR"}
    monkeypatch.setattr(batch_worker.db, "get", lambda table, _id: item if table == "batch_items" else {"status": "running"})
    monkeypatch.setattr(batch_worker.db, "query_one", lambda *_a, **_k: {"event_date": "2026-03-26"})
    monkeypatch.setattr(batch_worker.db, "update", lambda table, _id, values: updates.append((table, dict(values))))
    monkeypatch.setattr(batch_worker.db, "close_thread_conn", lambda: None)
    monkeypatch.setattr(multipc, "video_allowed", lambda *_a: True)
    monkeypatch.setattr(admission, "event_priority", lambda _date: "background")
    original_slot = admission.slot
    from contextlib import contextmanager
    @contextmanager
    def fake_slot(**kwargs):
        seen.update(kwargs)
        raise admission.AdmissionDeferred("Background job ditunda agar pekerjaan event hari ini mendapat slot lebih dahulu.")
        yield
    monkeypatch.setattr(admission, "slot", fake_slot)
    monkeypatch.setattr(batch_worker, "_stop", __import__("threading").Event())
    batch_worker._stop.clear()
    batch_worker.process_item(7)
    assert seen["background_queued_at"] == 123456.0
    deferred = [values for table, values in updates if table == "batch_items" and values.get("defer_reason")]
    assert deferred and deferred[-1]["defer_kind"] == "priority"
    assert deferred[-1]["status"] == "waiting"
    assert deferred[-1]["error"] is None
    assert deferred[-1]["error_code"] is None
    monkeypatch.setattr(admission, "slot", original_slot)


def test_sqlite_migration_adds_durable_queue_columns_without_dropping_rows(monkeypatch, tmp_path):
    import sqlite3
    from app.core.config import paths
    from app.database import db
    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "rev13538-migration"))
    paths.refresh()
    try:
        paths.ensure()
        # Simulate an existing pre-Rev135.38 table before the additive migration.
        with sqlite3.connect(paths.database) as legacy:
            legacy.execute("""CREATE TABLE batch_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER NOT NULL,
                video_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'waiting',
                progress REAL NOT NULL DEFAULT 0, stage TEXT, error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0, retry_after REAL, error_code TEXT,
                error_stage TEXT, error_recommendation TEXT,
                candidate_count INTEGER NOT NULL DEFAULT 0, started_at TEXT, finished_at TEXT)""")
            legacy.execute("""INSERT INTO batch_items(batch_id,video_id,status,progress,stage,error,retry_after)
                VALUES(1,1,'waiting',0,'Retry setelah kegagalan worker',?,?)""",
                ("name '_background_aging_seconds' is not defined", time.time()+60))
            legacy.execute("""INSERT INTO batch_items(batch_id,video_id,status,progress,stage,error,retry_after)
                VALUES(1,2,'failed',0,'Retry setelah kegagalan worker',?,?)""",
                ("name '_background_aging_seconds' is not defined", time.time()+60))
            legacy.execute("""INSERT INTO batch_items(batch_id,video_id,status,progress,stage,error,retry_after)
                VALUES(1,3,'analyzing',0,'Menunggu resource',?,?)""",
                ("name '_background_aging_seconds' is not defined", time.time()+60))
        db.init_db()
        columns = {row[1] for row in db.get_conn().execute("PRAGMA table_info(batch_items)").fetchall()}
        assert {"queue_entered_at", "defer_reason", "defer_kind", "defer_count"} <= columns
        assert db.scalar("SELECT version FROM schema_version") == 17
        index_names = {row[1] for row in db.get_conn().execute("PRAGMA index_list(batch_items)").fetchall()}
        assert "ix_batch_items_due_queue" in index_names
        repaired_rows = db.query("SELECT status,error,retry_after,queue_entered_at,stage FROM batch_items ORDER BY id")
        assert len(repaired_rows) == 3
        for repaired in repaired_rows:
            assert repaired["status"] == "waiting"
            assert repaired["error"] is None and repaired["retry_after"] is None
            assert repaired["queue_entered_at"] is not None
            assert "Rev135.39" in repaired["stage"]
    finally:
        db.close_thread_conn()
        paths.data = old_data
        paths.refresh()


def test_batch_status_distinguishes_priority_defer_from_real_retry(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db
    from app.services import batch_service
    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "rev13538-status"))
    paths.refresh()
    try:
        db.init_db()
        now = db.now_iso()
        template = db.scalar("SELECT code FROM templates ORDER BY code LIMIT 1")
        project_id = db.insert("projects", {"name": "Status Test", "template_code": template,
                                             "created_at": now, "updated_at": now})
        batch_id = db.insert("batch_jobs", {"project_id": project_id, "name": "Auto · 2026-03-26",
                                             "template_code": template, "final_duration": 30,
                                             "trip_mode": "round_trip", "concurrency": 1,
                                             "metadata_mode": "shared", "status": "running", "created_at": now})
        video_id = db.insert("source_videos", {"project_id": project_id, "batch_id": batch_id,
                                                "filename": "sample.mp4", "path": str(tmp_path / "sample.mp4"),
                                                "uploaded_at": now, "duration": 30})
        item_id = db.insert("batch_items", {"batch_id": batch_id, "video_id": video_id, "status": "waiting",
                                             "queue_entered_at": time.time(), "retry_after": time.time() + 30,
                                             "defer_reason": "Background job ditunda agar pekerjaan event hari ini mendapat slot lebih dahulu.",
                                             "defer_kind": "priority", "defer_count": 1})
        assert batch_service.get_batch(batch_id)["status_label"] == "Menunggu giliran produksi"
        db.update("batch_items", item_id, {"defer_kind": "resource", "defer_reason": "RAM atau slot sedang dipakai."})
        assert batch_service.get_batch(batch_id)["status_label"] == "Menunggu slot resource"
        db.update("batch_items", item_id, {"defer_kind": None, "defer_reason": None, "error": "read timeout"})
        assert batch_service.get_batch(batch_id)["status_label"] == "Menunggu retry otomatis"
    finally:
        db.close_thread_conn()
        paths.data = old_data
        paths.refresh()
