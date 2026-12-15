from pathlib import Path


def test_ai_analysis_documents_are_in_persistent_sqlite_schema():
    schema = (Path(__file__).parents[1] / "app" / "database" / "schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS ai_analysis_documents" in schema
    assert "document_key TEXT PRIMARY KEY" in schema
    assert "payload_json TEXT NOT NULL" in schema


def test_ai_analysis_queue_uses_sqlite_and_json_mirror():
    source = (Path(__file__).parents[1] / "app" / "services" / "ai_analysis_queue.py").read_text(encoding="utf-8")
    assert "SELECT payload_json AS payload_text FROM ai_analysis_documents" in source
    assert "ON CONFLICT(document_key) DO UPDATE" in source
    assert "ai_analysis_queue.json" in source and "ai_analysis_reports.json" in source


def test_compiler_layout_api_has_editable_text_layers():
    source = (Path(__file__).parents[1] / "app" / "compiler" / "router.py").read_text(encoding="utf-8")
    assert '@router.get("/layouts")' in source
    assert '@router.post("/projects/{pid}/apply-layout")' in source
    assert '"transport_lower_third"' in source
    assert '"transport_title_card"' in source


def test_analysis_ui_guards_detection_objects_and_keeps_per_file_reports():
    source = (Path(__file__).parents[2] / "frontend" / "src" / "analysis" / "App.jsx").read_text(encoding="utf-8")
    assert "safeDisplay" in source
    assert "reportsByKey" in source
    assert "setReportsByKey" in source


def test_source_inventory_exposes_direct_jobs_and_download_status_counts():
    source = (Path(__file__).parents[1] / "app" / "api" / "routes_sources.py").read_text(encoding="utf-8")
    assert '"one_shot_jobs": one_shot_jobs[:100]' in source
    assert '"download_status_counts": inventory_counts' in source
    assert '@router.post("/youtube/report-video-jobs/{job_id}/authorize")' in source


def test_sqlite_roundtrip_and_compiler_layout_api_smoke(tmp_path):
    import os
    from app.core.config import paths
    from app.database import db
    from app.services import ai_analysis_queue as queue
    from app.compiler.router import NewProject, LayoutApplyBody, project_new, project_apply_layout

    old_adt, old_dvp = os.environ.get("ADT_DATA_DIR"), os.environ.get("DVP_DATA_DIR")
    old_queue, old_reports = queue.QUEUE_FILE, queue.REPORT_FILE
    try:
        os.environ["ADT_DATA_DIR"] = str(tmp_path)
        os.environ.pop("DVP_DATA_DIR", None)
        paths.refresh()
        db.init_db()
        queue.QUEUE_FILE = tmp_path / "intelligence" / "ai_analysis_queue.json"
        queue.REPORT_FILE = tmp_path / "intelligence" / "ai_analysis_reports.json"
        queue._write(queue.QUEUE_FILE, {"items": {"persist-probe": {"status": "queued"}}})
        row = db.query_one("SELECT payload_json AS payload_text FROM ai_analysis_documents WHERE document_key=?", ("ai_analysis_queue",))
        assert row and "persist-probe" in row["payload_text"]
        assert queue._read(queue.QUEUE_FILE, {}).get("items", {}).get("persist-probe", {}).get("status") == "queued"

        project = project_new(NewProject(name="Rev75 layout smoke"))
        result = project_apply_layout(project["id"], LayoutApplyBody(
            layout_id="transport_lower_third", start=2, duration=8,
            values={"location": "Pelabuhan Merak", "date": "26 November 2026", "time": "17.30", "timezone": "WIB", "traffic": "Padat"}))
        assert len(result["created_clips"]) == 3
        assert all(clip["track"] == "T1" for clip in result["created_clips"])
        assert result["created_clips"][0]["text"] == "Pelabuhan Merak"
        assert "Padat" in result["created_clips"][2]["text"]
    finally:
        queue.QUEUE_FILE, queue.REPORT_FILE = old_queue, old_reports
        if old_adt is None: os.environ.pop("ADT_DATA_DIR", None)
        else: os.environ["ADT_DATA_DIR"] = old_adt
        if old_dvp is None: os.environ.pop("DVP_DATA_DIR", None)
        else: os.environ["DVP_DATA_DIR"] = old_dvp
        db.close_thread_conn()
        paths.refresh()


def test_direct_url_jobs_have_dedicated_sqlite_persistence():
    schema = (Path(__file__).parents[1] / "app" / "database" / "schema.sql").read_text(encoding="utf-8")
    source = (Path(__file__).parents[1] / "app" / "api" / "routes_sources.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS source_video_jobs" in schema
    assert "SELECT job_id, payload_json AS payload_text FROM source_video_jobs" in source
    assert "ON CONFLICT(job_id) DO UPDATE" in source


def test_video_title_normalization_precedes_metadata_gate():
    source = (Path(__file__).parents[1] / "app" / "api" / "routes_sources.py").read_text(encoding="utf-8")
    intake = source[source.index('def _run_report_video_job'):source.index('def _schedule_report_video_job')]
    assert intake.index("_apply_canonical_youtube_identity(item, source)") < intake.index("_youtube_metadata_screening(item, source)")


def test_source_video_job_sqlite_roundtrip_survives_json_mirror_loss(tmp_path, monkeypatch):
    import os
    from app.core.config import paths
    from app.database import db
    from app.api import routes_sources

    previous = os.environ.get("ADT_DATA_DIR")
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "data"))
    paths.refresh()
    db.close_thread_conn()
    db.init_db()
    source_root = tmp_path / "data" / "source_manager"
    source_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(routes_sources, "_root", lambda: source_root)
    try:
        job = {"job_id": "persist-one-shot", "video_id": "abcdefghijk", "status": "queued_source_discovery",
               "created_at": "2026-11-27T00:00:00+07:00", "updated_at": "2026-11-27T00:00:00+07:00"}
        routes_sources._write_json("youtube_report_video_jobs.json", {job["job_id"]: job})
        assert routes_sources._persist_report_video_job(job["job_id"], job)
        mirror = source_root / "youtube_report_video_jobs.json"
        mirror.unlink()
        loaded = routes_sources._report_video_jobs()
        assert loaded[job["job_id"]]["status"] == "queued_source_discovery"
        routes_sources._update_report_video_job(job["job_id"], {"status": "downloaded", "downloaded_bytes": 123})
        row = db.query_one("SELECT status, payload_json AS payload_text FROM source_video_jobs WHERE job_id=?", (job["job_id"],))
        assert row["status"] == "downloaded"
        assert '"downloaded_bytes": 123' in row["payload_text"]
    finally:
        db.close_thread_conn()
        paths.refresh()
        if previous is None:
            os.environ.pop("ADT_DATA_DIR", None)
        else:
            os.environ["ADT_DATA_DIR"] = previous


def test_transport_ai_job_state_is_sqlite_backed_and_json_is_only_mirror(tmp_path, monkeypatch):
    import os
    from app.core.config import paths
    from app.database import db
    from app.services import traffic_intelligence as traffic

    previous = os.environ.get("ADT_DATA_DIR")
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "data"))
    paths.refresh()
    db.close_thread_conn()
    db.init_db()
    job_file = tmp_path / "data" / "intelligence" / "traffic_jobs.json"
    monkeypatch.setattr(traffic, "JOB_STATE_FILE", job_file)
    try:
        traffic._save_job_state("transport-persist", {"job_id": "transport-persist", "status": "completed",
            "created_at": "2026-11-27T00:00:00+07:00", "updated_at": "2026-11-27T00:01:00+07:00",
            "video_path": "C:/video.mp4"})
        assert db.scalar("SELECT COUNT(*) FROM transport_ai_jobs WHERE job_id=?", ("transport-persist",)) == 1
        job_file.unlink()
        assert traffic._read_job_state()["transport-persist"]["status"] == "completed"
    finally:
        db.close_thread_conn()
        paths.refresh()
        if previous is None:
            os.environ.pop("ADT_DATA_DIR", None)
        else:
            os.environ["ADT_DATA_DIR"] = previous
