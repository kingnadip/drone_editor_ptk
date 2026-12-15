from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.core.config import paths
from app.database import db
from app.core.templates_config import all_templates
from app.services import batch_service
from app.api import routes_system


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "data"))
    db.close_thread_conn()
    paths.refresh()
    db.init_db()
    yield
    db.close_thread_conn()
    monkeypatch.delenv("ADT_DATA_DIR", raising=False)
    paths.data = old_data
    paths.refresh()


def _project_and_batch():
    template = all_templates()[0]
    project = batch_service.create_project("Rev25 Test", template["code"], location_name="Test")
    batch = batch_service.create_batch(project["id"], "Batch Test", 30, "outbound", concurrency=1)
    return project, batch


def test_retry_failed_items_requeues_only_failed(isolated_db):
    project, batch = _project_and_batch()
    video_id = db.insert("source_videos", {
        "project_id": project["id"], "batch_id": batch["id"], "filename": "failed.mp4",
        "path": str(paths.uploads / "failed.mp4"), "uploaded_at": db.now_iso(),
    })
    item_id = db.insert("batch_items", {
        "batch_id": batch["id"], "video_id": video_id, "status": "failed", "progress": 0.4,
        "attempts": 3, "candidate_count": 0, "error": "simulated failure",
    })
    result = batch_service.retry_failed_items(batch["id"])
    item = db.get("batch_items", item_id)
    assert result["status"] == "running"
    assert item["status"] == "waiting"
    assert item["attempts"] == 0
    assert item["error"] is None


def test_diagnostics_and_jobs_endpoints_return_contract(isolated_db):
    diagnostic = routes_system.diagnostics()
    class RequestStub:
        class AppStub:
            class StateStub:
                downloader = None
            state = StateStub()
        app = AppStub()
    jobs = routes_system.jobs(RequestStub(), limit=10)
    assert diagnostic["status"] in {"ok", "warn", "error"}
    assert {"checks", "summary", "hardware", "data_dir"}.issubset(diagnostic)
    assert {"analysis_counts", "export_counts", "download_counts", "analysis_tasks", "export_tasks", "download_tasks", "failed_batches"}.issubset(jobs)
    assert diagnostic["summary"]["passed"] + diagnostic["summary"]["warnings"] + diagnostic["summary"]["errors"] == len(diagnostic["checks"])


def test_interrupted_export_is_requeued_when_retry_budget_remains(isolated_db):
    project, batch = _project_and_batch()
    final_id = db.insert("final_videos", {
        "project_id": project["id"], "batch_id": batch["id"], "group_ids_json": [],
        "cross_location": 0, "template_code": batch["template_code"], "target_duration": 30,
        "trip_mode": "outbound", "status": "exporting", "created_at": db.now_iso(),
        "updated_at": db.now_iso(),
    })
    partial = paths.temporary / "interrupted-export.mp4"
    partial.write_bytes(b"partial")
    export_id = db.insert("export_jobs", {
        "final_video_id": final_id, "kind": "final", "status": "running", "progress": 0.6,
        "attempts": 1, "output_path": str(partial), "created_at": db.now_iso(),
    })
    result = batch_service.recover_on_startup()
    export = db.get("export_jobs", export_id)
    assert result["exports_requeued"] == 1
    assert export["status"] == "queued"
    assert export["output_path"] is None
    assert partial.exists()
    assert db.get("final_videos", final_id)["status"] == "exporting"


def test_jobs_endpoint_includes_downloader_history(isolated_db):
    from types import SimpleNamespace

    class DownloadBatch:
        id = "dl-batch-1"

        def to_dict(self, include_jobs=True):
            return {
                "id": self.id,
                "status": "partial",
                "jobs": [{
                    "id": "dl-job-1", "index": 1, "status": "failed",
                    "download_progress": 0.42, "base_name": "video-uji",
                    "metadata": {"location": "Pelabuhan Uji"}, "error": "network down",
                    "attempts": 2, "updated_at": "2026-11-24T05:00:00+00:00",
                    "url": "https://www.youtube.com/watch?v=example", "output_path": None,
                }],
            }

    class Manager:
        def list(self):
            return [DownloadBatch()]

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        downloader=SimpleNamespace(jobs=Manager())
    )))
    result = routes_system.jobs(request, limit=10)
    assert result["download_counts"]["failed"] == 1
    assert result["download_tasks"][0]["batch_id"] == "dl-batch-1"
    assert result["download_tasks"][0]["location"] == "Pelabuhan Uji"
    assert result["download_tasks"][0]["attempts"] == 2


def test_interrupted_export_cleanup_does_not_remove_unrelated_neighbor(isolated_db):
    project, batch = _project_and_batch()
    final_id = db.insert("final_videos", {
        "project_id": project["id"], "batch_id": batch["id"], "group_ids_json": [],
        "cross_location": 0, "template_code": batch["template_code"], "target_duration": 30,
        "trip_mode": "outbound", "status": "exporting", "created_at": db.now_iso(),
        "updated_at": db.now_iso(),
    })
    export_dir = paths.exports / "rev25-safe-cleanup"
    export_dir.mkdir(parents=True, exist_ok=True)
    output = export_dir / "my-output.mp4"
    sidecar = output.with_suffix(".json")
    unrelated = export_dir / "keep-this-file.txt"
    output.write_bytes(b"partial video")
    sidecar.write_text("{}", encoding="utf-8")
    unrelated.write_text("do not delete", encoding="utf-8")
    export_id = db.insert("export_jobs", {
        "final_video_id": final_id, "kind": "final", "status": "running", "progress": 0.3,
        "attempts": 1, "output_path": str(output),
        "output_files_json": [str(output), str(sidecar), str(unrelated)],
        "created_at": db.now_iso(),
    })
    result = batch_service.recover_on_startup()
    assert result["exports_requeued"] == 1
    assert db.get("export_jobs", export_id)["status"] == "queued"
    assert output.exists()
    assert sidecar.exists()
    assert unrelated.exists()
    unrelated.unlink()
    output.unlink()
    sidecar.unlink()
    export_dir.rmdir()


def test_resume_pending_exports_submits_only_queued_jobs(isolated_db, monkeypatch):
    from app.services import export_service

    project, batch = _project_and_batch()
    final_id = db.insert("final_videos", {
        "project_id": project["id"], "batch_id": batch["id"], "group_ids_json": [],
        "cross_location": 0, "template_code": batch["template_code"], "target_duration": 30,
        "trip_mode": "outbound", "status": "exporting", "created_at": db.now_iso(),
        "updated_at": db.now_iso(),
    })
    queued_id = db.insert("export_jobs", {
        "final_video_id": final_id, "kind": "final", "status": "queued", "created_at": db.now_iso(),
    })
    db.insert("export_jobs", {
        "final_video_id": final_id, "kind": "final", "status": "failed", "created_at": db.now_iso(),
    })

    class CapturingExecutor:
        def __init__(self):
            self.submitted = []

        def submit(self, fn, job_id):
            self.submitted.append((fn, job_id))

    executor = CapturingExecutor()
    monkeypatch.setattr(export_service, "_executor", executor)
    assert export_service.resume_pending_exports() == 1
    assert [job_id for _, job_id in executor.submitted] == [queued_id]


def test_restart_resumes_active_batch_not_user_paused(isolated_db):
    project,batch=_project_and_batch()
    paused=batch_service.create_batch(project['id'],'Paused',30,'outbound',concurrency=1)
    db.update('batch_jobs',batch['id'],{'status':'running'})
    db.update('batch_jobs',paused['id'],{'status':'paused'})
    result=batch_service.recover_on_startup()
    assert result['batches_resumed']==1
    assert db.get('batch_jobs',batch['id'])['status']=='queued'
    assert db.get('batch_jobs',paused['id'])['status']=='paused'
