from __future__ import annotations

import json
from pathlib import Path


def _snapshot(*, ram=4.6, cpu=5.0, free_gb=5.0, max_jobs=1):
    free = None if free_gb is None else int(free_gb * 1024**3)
    return {
        "summary": {"available_ram_gb": ram, "cpu_load_percent": cpu},
        "storage": {"free_bytes": free},
        "recommendations": {"max_ai_jobs": max_jobs, "trimmer_concurrency_reason": "conservative_single_worker"},
    }


def test_trimmer_capacity_does_not_require_ten_gib_free_disk(monkeypatch):
    from app.core.uaip import admission
    monkeypatch.setattr(admission, "resource_snapshot", lambda: _snapshot(free_gb=5.0))
    info = admission.capacity_diagnostics()
    assert info["allowed"] is True
    assert info["max_jobs"] == 1
    assert info["minimum_free_disk_gb"] == 2.0


def test_trimmer_capacity_reports_a_specific_disk_guard(monkeypatch):
    from app.core.uaip import admission
    monkeypatch.setattr(admission, "resource_snapshot", lambda: _snapshot(free_gb=1.4))
    info = admission.capacity_diagnostics()
    assert info["max_jobs"] == 0
    assert "Ruang disk tersisa 1.4 GB" in info["reason"]


def test_trimmer_capacity_fails_closed_when_disk_telemetry_is_missing(monkeypatch):
    from app.core.uaip import admission
    monkeypatch.setattr(admission, "resource_snapshot", lambda: _snapshot(free_gb=None))
    info = admission.capacity_diagnostics()
    assert info["max_jobs"] == 0
    assert "tidak dapat dibaca" in info["reason"]


def test_admission_runtime_diagnostic_identifies_loaded_source():
    from app.core.uaip import admission
    from app.workers import batch_worker
    info = batch_worker._verify_admission_runtime()
    assert info["helper_available"] is True
    assert info["aging_seconds"] >= 60
    assert Path(info["module_file"]).resolve() == Path(admission.__file__).resolve()


def test_downloader_history_registers_each_success_without_waiting_for_siblings(monkeypatch, tmp_path):
    from app.services import media_library_service

    complete = tmp_path / "complete.mp4"
    complete.write_bytes(b"video")
    calls = []

    class Batch:
        def to_dict(self):
            return {
                "id": "dl-1", "report_date": "2026-03-26", "status": "downloading",
                "jobs": [
                    {"id": "job-done", "status": "success", "output_path": str(complete), "metadata": {"location": "Rest Area KM 20 B"}},
                    {"id": "job-pending", "status": "downloading", "output_path": None, "metadata": {}},
                ],
            }

    class Manager:
        def list(self):
            return [Batch()]

    monkeypatch.setattr(media_library_service, "register_download",
                        lambda path, metadata, **kwargs: calls.append((path, kwargs)) or {"id": 1})
    added = media_library_service.sync_download_history(Manager())
    assert added == 1
    assert len(calls) == 1
    assert calls[0][0] == str(complete)
    assert calls[0][1]["job_id"] == "job-done"
    modal = Path(__file__).resolve().parents[2] / "frontend" / "src" / "trimmer" / "components" / "ImportDownloadsModal.jsx"
    assert "tidak perlu menunggu seluruh batch Downloader selesai" in modal.read_text(encoding="utf-8")


def test_frontend_repair_runs_in_background_and_does_not_block_backend_start():
    root = Path(__file__).resolve().parents[2]
    source = (root / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    main = source[source.index("def main()") :]
    assert "start_frontend_repair_in_background(launcher)" in main
    assert "repair_frontend(launcher, max_attempts=1)" in source
    assert "frontend_blocked = True" not in main
    assert main.index("conflicting_dvp_port(env)") < main.index("prepare_data(launcher, python, env)")
    assert main.index("prepare_data(launcher, python, env)") < main.index("run_server(launcher, python, port, env)")
    recovery = (root / "frontend/offline/index.html").read_text(encoding="utf-8")
    assert "/api/system/frontend-status" in recovery and "location.reload()" in recovery
    backend_main = (root / "backend/app/main.py").read_text(encoding="utf-8")
    assert "FRONTEND_RECOVERY = FRONTEND_ROOT / \"offline\" / \"index.html\"" in backend_main
    optional = source[source.index("def start_optional_setup(") : source.index("def maintenance_watchdog_policy(")]
    assert "ensure_youtube_bridge" in optional
    assert "verify_admission_source_runtime" in main


def test_same_folder_upgrade_requests_cooperative_supervisor_stop():
    root = Path(__file__).resolve().parents[2]
    source = (root / "scripts" / "ops" / "install_24_7.ps1").read_text(encoding="utf-8")
    assert "UPGRADE_HANDOVER" in source
    assert "safe handover ditolak" in source
    assert "recovery_revision" in source
    assert "Test-DvpLockReleased" in source
    assert "Test-DvpRuntimeIdle" in source
    assert "active_slots" in source and "exports.running" in source
    assert "taskkill.exe" not in source.casefold() and "stop-process" not in source.casefold()


def test_known_legacy_nameerror_reopens_only_its_failed_parent_batch(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db
    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "rev13539-parent-recovery"))
    paths.refresh()
    try:
        db.init_db()
        now = db.now_iso()
        template = db.scalar("SELECT code FROM templates ORDER BY code LIMIT 1")
        project_id = db.insert("projects", {"name": "Legacy retry", "template_code": template,
                                             "created_at": now, "updated_at": now})
        batch_id = db.insert("batch_jobs", {"project_id": project_id, "name": "Auto · 2026-03-26",
                                             "template_code": template, "final_duration": 30,
                                             "trip_mode": "round_trip", "concurrency": 1,
                                             "metadata_mode": "shared", "status": "failed",
                                             "error": "worker failed", "created_at": now,
                                             "finished_at": now})
        video_id = db.insert("source_videos", {"project_id": project_id, "filename": "retry.mp4",
                                                "path": str(tmp_path / "retry.mp4"), "uploaded_at": now})
        db.insert("batch_items", {"batch_id": batch_id, "video_id": video_id, "status": "failed",
                                   "error": "name '_background_aging_seconds' is not defined"})
        paused_batch_id = db.insert("batch_jobs", {"project_id": project_id, "name": "Paused historical batch",
                                                    "template_code": template, "final_duration": 30,
                                                    "trip_mode": "round_trip", "concurrency": 1,
                                                    "metadata_mode": "shared", "status": "paused",
                                                    "error": "operator paused", "created_at": now,
                                                    "finished_at": None})
        paused_video_id = db.insert("source_videos", {"project_id": project_id, "filename": "paused.mp4",
                                                       "path": str(tmp_path / "paused.mp4"), "uploaded_at": now})
        db.insert("batch_items", {"batch_id": paused_batch_id, "video_id": paused_video_id, "status": "waiting",
                                   "error": "name '_background_aging_seconds' is not defined"})
        db._migrate(db.get_conn())
        batch = db.get("batch_jobs", batch_id)
        item = db.query_one("SELECT status,error,stage FROM batch_items WHERE batch_id=?", (batch_id,))
        paused_batch = db.get("batch_jobs", paused_batch_id)
        paused_item = db.query_one("SELECT status,error FROM batch_items WHERE batch_id=?", (paused_batch_id,))
        assert batch["status"] == "queued"
        assert batch["error"] is None and batch["finished_at"] is None
        assert item["status"] == "waiting" and item["error"] is None
        assert paused_batch["status"] == "paused" and paused_batch["error"] == "operator paused"
        assert paused_item["status"] == "waiting" and "_background_aging_seconds" in paused_item["error"]
    finally:
        db.close_thread_conn()
        paths.data = old_data
        paths.refresh()


def test_trimmer_queue_ui_exposes_role_capacity_and_wait_reason():
    root = Path(__file__).resolve().parents[2]
    source = (root / "frontend" / "src" / "trimmer" / "pages" / "Batches.jsx").read_text(encoding="utf-8")
    assert "q.admission.capacity?.reason" in source
    assert "minimum_free_disk_gb" in source
    assert "headroom RAM, CPU, dan disk" in source


def test_capacity_wait_annotation_is_diagnostic_not_a_worker_failure(monkeypatch):
    from app.workers import batch_worker
    updates = []
    sql_seen = []
    monkeypatch.setattr(batch_worker.db, "query", lambda sql, *_a, **_k: sql_seen.append(sql) or [{"id": 9, "defer_reason": None}])
    from contextlib import contextmanager
    from types import SimpleNamespace
    @contextmanager
    def transaction():
        yield SimpleNamespace(executemany=lambda sql, rows: updates.append((sql,list(rows))))
    monkeypatch.setattr(batch_worker.db, "transaction", transaction)
    monkeypatch.setattr(batch_worker, "_CAPACITY_ANNOTATION_LAST_AT", 0.0)
    batch_worker._annotate_capacity_wait("RAM tersedia 2.1 GB; minimal 2.8 GB.")
    assert len(updates)==1 and updates[0][1][0][-1]==9
    sql,values=updates[0]
    assert "defer_kind='resource'" in sql and "status='waiting'" in sql
    assert "RAM tersedia 2.1 GB" in values[0][0]
    assert "retry_after" not in sql and "SET error" not in sql
    assert "COALESCE(i.error,'')=''" in sql_seen[0]
