from __future__ import annotations

import inspect
import threading
import time

import pytest

from app.core.uaip import admission, resources


def _reset_admission():
    with admission._cv:
        admission._active = 0
        admission._waiting_high = 0
        admission._waiting_background = 0
        admission._waiting_render = 0
        admission._production_queue.clear()
        admission._render_queue.clear()
        admission._roles.clear()
        admission._wait_roles.clear()
        admission._recent.clear()
        admission._maintenance = False
        admission._provision_waiters = 0
        admission._preview_active = False
        admission._shutdown.clear()
        admission._cv.notify_all()


def test_due_export_gets_reserved_capacity_before_next_analysis(monkeypatch):
    _reset_admission()
    monkeypatch.setattr(admission, "capacity", lambda: 2)
    first_entered = threading.Event(); second_entered = threading.Event()
    release_first = threading.Event(); release_second = threading.Event()
    export_entered = threading.Event(); release_export = threading.Event()
    third_analysis_entered = threading.Event()

    def analysis(entered, release):
        with admission.slot(role="trimmer", wait_seconds=3):
            entered.set(); release.wait(3)

    def export_job():
        with admission.slot(role="export", wait_seconds=3):
            export_entered.set(); release_export.wait(3)

    def third_analysis():
        with admission.slot(role="trimmer", wait_seconds=3):
            third_analysis_entered.set()

    a1 = threading.Thread(target=analysis, args=(first_entered, release_first))
    a2 = threading.Thread(target=analysis, args=(second_entered, release_second))
    a1.start(); assert first_entered.wait(1)
    a2.start(); assert second_entered.wait(1)
    exp = threading.Thread(target=export_job); exp.start()
    deadline = time.time() + 1
    while admission.admission_status()["render_waiters"] == 0 and time.time() < deadline:
        time.sleep(0.01)
    assert admission.admission_status()["render_waiters"] == 1
    a3 = threading.Thread(target=third_analysis); a3.start()
    time.sleep(0.08)
    assert not third_analysis_entered.is_set()
    release_first.set()
    assert export_entered.wait(1)
    assert not third_analysis_entered.is_set()
    release_export.set()
    assert third_analysis_entered.wait(1)
    release_second.set()
    a1.join(1); a2.join(1); a3.join(1); exp.join(1)
    assert not a1.is_alive() and not a2.is_alive() and not a3.is_alive() and not exp.is_alive()


def test_resource_policy_recommends_two_and_three_workers_only_with_headroom():
    cpu = {"logical": 8, "physical": 4, "percent": 55, "identity": {"vendor": "unknown"}}
    profile, _, policy = resources._classify_profile(
        cpu, {"total_bytes": 16 * 1024**3, "available_bytes": int(6 * 1024**3)},
        {"available": False}, "nt")
    assert policy["recommendations"]["max_ai_jobs"] == 2

    cpu3 = {"logical": 16, "physical": 8, "percent": 50, "identity": {"vendor": "unknown"}}
    _, _, policy3 = resources._classify_profile(
        cpu3, {"total_bytes": 32 * 1024**3, "available_bytes": int(13 * 1024**3)},
        {"available": False}, "nt")
    assert policy3["recommendations"]["max_ai_jobs"] == 3


def test_analysis_completion_queues_direct_trimmer_export_before_editorial():
    from app.workers import batch_worker
    source = inspect.getsource(batch_worker._process_item_admitted)
    handoff = inspect.getsource(batch_worker._queue_direct_trimmer_export)
    assert "_queue_direct_trimmer_export" in source
    assert "trimmer_export.request_export" in handoff
    assert "allow_quality_fallback=False" in handoff
    assert source.index("_queue_direct_trimmer_export") < source.index("schedule_auto_plan")


def test_auto_export_handoff_respects_explicit_operator_disable(monkeypatch):
    from app.workers import batch_worker
    updates=[]
    monkeypatch.setattr(batch_worker.db, "get_settings", lambda: {"auto_export_enabled": False})
    monkeypatch.setattr(batch_worker.db, "update", lambda table, row_id, values: updates.append((table,row_id,values)))
    from app.services import trimmer_export
    monkeypatch.setattr(trimmer_export, "request_export", lambda *_a, **_k: pytest.fail("disabled auto export must not enqueue"))
    result=batch_worker._queue_direct_trimmer_export(12,99,{"candidates":2})
    assert result["trimmer_export"]["status"] == "disabled"
    assert updates[-1][0:2] == ("analysis_jobs",99)


def test_auto_export_handoff_queues_without_quality_fallback(monkeypatch):
    from app.workers import batch_worker
    from app.services import trimmer_export
    calls=[];updates=[]
    monkeypatch.setattr(batch_worker.db, "get_settings", lambda: {"auto_export_enabled": True})
    monkeypatch.setattr(batch_worker.db, "update", lambda table, row_id, values: updates.append((table,row_id,values)))
    monkeypatch.setattr(trimmer_export, "request_export", lambda video_id, **kwargs: calls.append((video_id,kwargs)) or {
        "status":"queued","export_id":501,"final_video_id":8,"message":"queued"})
    result=batch_worker._queue_direct_trimmer_export(12,99,{"candidates":2})
    assert calls == [(12,{"allow_quality_fallback":False,"approve_duration_mismatch":False})]
    assert result["trimmer_export"]["status"] == "queued"
    assert updates[-1][0:2] == ("analysis_jobs",99)


def test_direct_auto_export_does_not_bypass_editorial_candidate_quality(monkeypatch):
    from app.services import trimmer_export

    monkeypatch.setattr(trimmer_export.db, "get", lambda table, row_id: {
        "id": 17, "duration": 120, "batch_id": None, "filename": "sample.mp4",
        "path": "/tmp/sample.mp4", "location_name": "Simpul Uji", "event_date": "2026-12-02",
    } if table == "source_videos" else None)
    calls = {"query": 0}
    def query_one(sql, params=()):
        calls["query"] += 1
        if "FROM analysis_jobs" in sql:
            return {"id": 81, "status": "done"}
        return None
    monkeypatch.setattr(trimmer_export.db, "query_one", query_one)
    monkeypatch.setattr(trimmer_export.timeline_service, "list_candidates", lambda *_a, **_k: [{"id": 1, "start": 1.0, "end": 5.0}])
    monkeypatch.setattr(trimmer_export.timeline_service, "create_video_output", lambda *_a, **_k: {"id": 9, "segments": [], "target_duration": 30})
    monkeypatch.setattr(trimmer_export, "_build_direct_review_timeline", lambda *_a, **_k: pytest.fail("automatic export must not use operator fallback"))
    result = trimmer_export.request_export(17, allow_quality_fallback=False)
    assert result["status"] == "no_valid_segments"
    assert "tidak membuat fallback" in result["message"].lower()


def test_automatic_export_does_not_auto_approve_duration_mismatch(monkeypatch):
    from app.services import trimmer_export
    video={"id":17,"duration":120,"batch_id":None,"filename":"sample.mp4","path":"/tmp/sample.mp4"}
    final={"id":9,"segments":[{"id":1,"start":1.0,"end":8.0}],
           "duration_status":{"state":"over"},"approved_duration_mismatch":0}
    updates=[]
    monkeypatch.setattr(trimmer_export.db,"get",lambda table,_id: video if table=="source_videos" else None)
    def query_one(sql,params=()):
        if "analysis_jobs" in sql:return {"id":81,"status":"done"}
        return None
    monkeypatch.setattr(trimmer_export.db,"query_one",query_one)
    monkeypatch.setattr(trimmer_export.db,"update",lambda table,row_id,values:updates.append((table,row_id,values)))
    monkeypatch.setattr(trimmer_export.timeline_service,"list_candidates",lambda *_a,**_k:[{"id":1,"start":1.0,"end":8.0}])
    monkeypatch.setattr(trimmer_export.timeline_service,"create_video_output",lambda *_a,**_k:final)
    monkeypatch.setattr(trimmer_export.timeline_service,"get_final",lambda _fid:final)
    monkeypatch.setattr(trimmer_export.export_service,"start_export",lambda *_a,**_k:pytest.fail("duration mismatch must not be auto-approved"))
    result=trimmer_export.request_export(17,allow_quality_fallback=False,approve_duration_mismatch=False)
    assert result["status"]=="needs_duration_approval"
    assert not any(values.get("approved_duration_mismatch") for _table,_row_id,values in updates)


def test_batch_dispatch_never_fills_second_or_third_video_from_same_node(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db
    from app.services import multipc, monitoring_dashboard
    from app.workers import batch_worker

    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "same-node-dispatch"))
    paths.refresh()
    db.init_db()
    now = db.now_iso()
    template = db.scalar("SELECT code FROM templates LIMIT 1")
    node = monitoring_dashboard.config()["nodes"][0]
    project_id = db.insert("projects", {
        "name": node, "location_name": node, "template_code": template,
        "created_at": now, "updated_at": now,
    })
    video_ids = []
    for idx in range(3):
        video_ids.append(db.insert("source_videos", {
            "project_id": project_id, "filename": f"{node}_{idx}.mp4",
            "path": str(tmp_path / f"{idx}.mp4"), "uploaded_at": now,
            "location_name": node, "event_date": "2026-12-02", "event_time": f"08:0{idx}",
        }))
    batch_id = db.insert("batch_jobs", {
        "project_id": project_id, "name": "Same node parallel", "template_code": template,
        "final_duration": 30, "trip_mode": "round_trip", "concurrency": 3,
        "metadata_mode": "shared", "status": "running", "created_at": now,
    })
    item_ids = [db.insert("batch_items", {"batch_id": batch_id, "video_id": vid, "status": "waiting"}) for vid in video_ids]
    db.set_settings({"default_concurrency": 3, "adaptive_trimmer_concurrency": True})

    submitted = []
    class Executor:
        def submit(self, fn, item_id):
            submitted.append(item_id)
    monkeypatch.setattr(batch_worker, "_executor", Executor())
    monkeypatch.setattr(batch_worker.hardware_service, "detect", lambda: {"max_concurrency": 3})
    monkeypatch.setattr(admission, "capacity", lambda: 3)
    monkeypatch.setattr(admission, "admission_status", lambda include_capacity=False: {
        "active_slots": 0, "render_waiters": 0, "active_roles": {},
    })
    monkeypatch.setattr(multipc, "allows", lambda *_args: True)
    monkeypatch.setattr(multipc, "priority_rank", lambda *_args: 99)
    monkeypatch.setattr(batch_worker, "_active", set())
    monkeypatch.setattr(batch_worker, "_active_nodes", {})
    monkeypatch.setattr(batch_worker, "_active_projects", {})
    monkeypatch.setattr(batch_worker, "_active_batches", {})
    monkeypatch.setattr(batch_worker, "_active_context", {})
    batch_worker._stop.clear()
    try:
        assert batch_worker._dispatch_once() == 1
        assert len(submitted) == 1
        assert db.get("batch_items", submitted[0])["status"] == "analyzing"
        assert sum(len(ids) if isinstance(ids, set) else 1 for ids in batch_worker._active_nodes.values()) == 1
        assert sum(len(ids) for ids in batch_worker._active_projects.values()) == 1
        assert sum(len(ids) for ids in batch_worker._active_batches.values()) == 1
    finally:
        batch_worker._active.clear()
        batch_worker._active_nodes.clear()
        batch_worker._active_projects.clear()
        batch_worker._active_batches.clear()
        batch_worker._active_context.clear()
        db.close_thread_conn()
        paths.data = old_data


def test_production_export_executor_has_three_worker_capacity():
    from app.services import export_service
    assert export_service._executor._max_workers == 3


def test_batch_api_accepts_concurrency_three():
    from app.schemas.models import BatchCreate, BatchUpdate
    assert BatchCreate(project_id=1).concurrency == 1
    assert BatchCreate(project_id=1, concurrency=3).concurrency == 3
    assert BatchUpdate(concurrency=3).concurrency == 3


def test_analysis_and_export_admission_waits_are_bounded(monkeypatch):
    _reset_admission()
    monkeypatch.setattr(admission, "capacity", lambda: 0)
    with pytest.raises(admission.AdmissionDeferred, match="lebih dari 0 detik"):
        with admission.slot(role="export", wait_seconds=0):
            pytest.fail("No worker may start when the live resource guard is closed")
    state = admission.admission_status()
    assert state["render_waiters"] == 0
    assert state["active_slots"] == 0


def test_export_gets_next_single_slot_before_another_analysis(monkeypatch):
    _reset_admission()
    monkeypatch.setattr(admission, "capacity", lambda: 1)
    analysis_entered = threading.Event(); release_analysis = threading.Event()
    export_entered = threading.Event(); release_export = threading.Event()
    next_analysis_entered = threading.Event()

    def analysis(entered, release=None):
        with admission.slot(role="trimmer", wait_seconds=2):
            entered.set()
            if release is not None: release.wait(2)

    def export_job():
        with admission.slot(role="export", wait_seconds=2):
            export_entered.set(); release_export.wait(2)

    a1=threading.Thread(target=analysis,args=(analysis_entered,release_analysis));a1.start()
    assert analysis_entered.wait(1)
    exp=threading.Thread(target=export_job);exp.start()
    deadline=time.time()+1
    while admission.admission_status()["render_waiters"]==0 and time.time()<deadline:time.sleep(.01)
    a2=threading.Thread(target=analysis,args=(next_analysis_entered,));a2.start()
    time.sleep(.05)
    assert not next_analysis_entered.is_set()
    release_analysis.set()
    assert export_entered.wait(1)
    assert not next_analysis_entered.is_set()
    release_export.set()
    assert next_analysis_entered.wait(1)
    a1.join(1);exp.join(1);a2.join(1)
    assert not a1.is_alive() and not exp.is_alive() and not a2.is_alive()


def test_batch_ui_exposes_supported_parallelism_values():
    from pathlib import Path
    source = Path(__file__).resolve().parents[2] / "frontend/src/trimmer/pages/BatchDetail.jsx"
    text = source.read_text(encoding="utf-8")
    assert 'label="Proses per batch"' in text
    assert "1 video aktif" in text


def test_batch_detail_surfaces_automatic_export_hold_reason_without_job(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db
    from app.services import batch_service

    old_data=paths.data
    monkeypatch.setenv("ADT_DATA_DIR",str(tmp_path/"handoff-detail"));paths.refresh();db.init_db()
    now=db.now_iso();template=db.scalar("SELECT code FROM templates LIMIT 1")
    project_id=db.insert("projects",{"name":"Handoff","location_name":"Handoff","template_code":template,"created_at":now,"updated_at":now})
    batch_id=db.insert("batch_jobs",{"project_id":project_id,"name":"Handoff batch","template_code":template,"final_duration":30,"trip_mode":"round_trip","concurrency":2,"metadata_mode":"shared","status":"review","created_at":now})
    video_id=db.insert("source_videos",{"project_id":project_id,"batch_id":batch_id,"filename":"handoff.mp4","path":str(tmp_path/"handoff.mp4"),"uploaded_at":now,"location_name":"Handoff"})
    db.insert("batch_items",{"batch_id":batch_id,"video_id":video_id,"status":"review"})
    db.insert("analysis_jobs",{"video_id":video_id,"status":"done","started_at":now,"finished_at":now,
                                "result_json":{"trimmer_export":{"status":"needs_duration_approval","message":"Perlu persetujuan durasi."}}})
    try:
        row=batch_service.list_items(batch_id)[0]
        assert row["trimmer_export_status"]=="needs_duration_approval"
        assert row["trimmer_export_message"]=="Perlu persetujuan durasi."
    finally:
        db.close_thread_conn();paths.data=old_data
