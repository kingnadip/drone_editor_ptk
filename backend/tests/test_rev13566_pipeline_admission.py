from __future__ import annotations

import time


def test_one_shot_video_executor_has_a_hard_inflight_cap(monkeypatch):
    from app.api import routes_sources as routes

    with routes._REPORT_VIDEO_PENDING_LOCK:
        original=set(routes._REPORT_VIDEO_PENDING)
        routes._REPORT_VIDEO_PENDING.clear()
        routes._REPORT_VIDEO_PENDING.update({"one-shot:a","one-shot:b"})
    monkeypatch.setattr(routes,"_REPORT_VIDEO_MAX_INFLIGHT",2)
    try:
        assert routes._schedule_report_video_job("c") is False
        with routes._REPORT_VIDEO_PENDING_LOCK:
            assert routes._REPORT_VIDEO_PENDING=={"one-shot:a","one-shot:b"}
    finally:
        with routes._REPORT_VIDEO_PENDING_LOCK:
            routes._REPORT_VIDEO_PENDING.clear()
            routes._REPORT_VIDEO_PENDING.update(original)


def test_report_video_stage_update_reads_one_row_not_the_whole_queue(monkeypatch):
    from app.api import routes_sources as routes

    monkeypatch.setattr(routes,"_load_report_video_job",lambda _job_id:{"job_id":"job-1","status":"queued_source_discovery"})
    monkeypatch.setattr(routes,"_persist_report_video_job",lambda _job_id,_row:True)
    monkeypatch.setattr(routes,"_REPORT_VIDEO_MIRROR_LAST_WRITE",time.monotonic())
    monkeypatch.setattr(routes,"_report_video_jobs",lambda:(_ for _ in ()).throw(AssertionError("full queue scan is forbidden")))
    updated=routes._update_report_video_job("job-1",{"status":"downloading","stage":"test"})
    assert updated["status"]=="downloading"
    assert updated["stage"]=="test"


def test_retry_candidates_use_a_bounded_sql_projection(monkeypatch):
    from app.api import routes_sources as routes
    captured={}
    def query(sql,params):
        captured["sql"]=sql
        captured["params"]=params
        return [{"job_id":"job-1","payload_json":'{"status":"queued_source_discovery"}'}]
    monkeypatch.setattr(routes.db,"query",query)
    result=routes._report_video_retry_candidates(25)
    assert list(result)==["job-1"]
    assert "WHERE status IN" in captured["sql"]
    assert captured["params"][-1]==25



def test_retry_projection_does_not_fall_back_to_full_scan_when_db_has_only_terminal_jobs(monkeypatch):
    from app.api import routes_sources as routes

    monkeypatch.setattr(routes.db,"query",lambda *_args:[])
    monkeypatch.setattr(routes.db,"query_one",lambda *_args:{"present":1})
    monkeypatch.setattr(routes,"_REPORT_VIDEO_LEGACY_CHECK_AT",time.monotonic())
    monkeypatch.setattr(routes,"_report_video_jobs",lambda:(_ for _ in ()).throw(AssertionError("terminal-only queue must not be scanned")))
    assert routes._report_video_retry_candidates(100)=={}


def test_resource_pressure_reduces_one_shot_admission(monkeypatch):
    from app.api import routes_sources as routes
    import app.core.uaip.resources as resources

    monkeypatch.setattr(resources,"resource_snapshot",lambda:{"summary":{"available_ram_gb":2.4,"cpu_load_percent":88},"storage":{"free_bytes":50*1024**3}})
    monkeypatch.setattr(routes,"_REPORT_VIDEO_CAPACITY_AT",0.0)
    assert routes._report_video_inflight_limit()==4
