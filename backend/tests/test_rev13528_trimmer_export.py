from pathlib import Path


def test_auto_status_reconciles_missing_editorial_handoff(monkeypatch):
    from app.services import editorial_pipeline as ep

    monkeypatch.setattr(ep, "list_plans", lambda: [])
    monkeypatch.setattr(ep, "_latest_trimmer_job", lambda _video_id: {"id": 77, "status": "done", "result": {}})
    monkeypatch.setattr(ep.db, "query_one", lambda *args, **kwargs: {"n": 3})
    scheduled = []
    monkeypatch.setattr(ep, "schedule_auto_plan", lambda video_id: scheduled.append(video_id) or True)
    with ep._AUTO_PLAN_PENDING_LOCK:
        ep._AUTO_PLAN_PENDING.discard(77)
        ep._AUTO_PLAN_ERRORS.pop(77, None)
    result = ep.get_auto_status(77)
    assert scheduled == [77]
    assert result["auto_render_status"] == "retrying"
    assert result["candidate_count"] == 3


def test_trimmer_export_output_tree_matches_downloader_node_day(monkeypatch, tmp_path):
    from app.services import export_service

    monkeypatch.setattr(export_service.db, "get_settings", lambda: {})
    monkeypatch.setattr(export_service.db, "get", lambda table, _id: (
        {"name": "Monitoring Harian"} if table == "projects" else
        {"event_date": "2026-12-02", "event_time": "17:30", "location_name": "Pelabuhan Merak"}
    ))
    monkeypatch.setattr(export_service.paths, "trimmer_results", tmp_path)
    target = export_service.output_dir_for({
        "id": 8, "project_id": 4, "source_video_id": 12,
        "event_date": "2026-12-02", "event_time": "17:30", "location_name": "Pelabuhan Merak",
    })
    assert target.is_dir()
    assert target.parts[-2:] == ("Pelabuhan Merak", "02-12-2026")


def test_explicit_trimmer_export_queues_standard_export_even_if_editorial_is_separate(monkeypatch, tmp_path):
    from app.services import trimmer_export as service

    video = {"id": 12, "project_id": 4, "batch_id": None, "filename": "drone.mp4",
             "event_date": "2026-12-02", "event_time": "17:30", "location_name": "Pelabuhan Merak",
             "traffic_condition": "Padat"}
    final = {"id": 8, "project_id": 4, "source_video_id": 12, "output_filename": "Clipped_02.12_17.30_PelabuhanMerak_Padat.mp4",
             "segments": [{"id": 1, "start": 1.0, "end": 5.0}],
             "duration_status": {"state": "ok"}, "approved_duration_mismatch": 0}
    monkeypatch.setattr(service.db, "get", lambda table, _id: video if table == "source_videos" else None)
    def fake_query_one(sql, params=()):
        if "analysis_jobs" in sql:
            return {"id": 99, "status": "done"}
        if "final_videos" in sql:
            return None
        return None
    monkeypatch.setattr(service.db, "query_one", fake_query_one)
    monkeypatch.setattr(service.timeline_service, "list_candidates", lambda *_a, **_k: [{"id": 1}])
    monkeypatch.setattr(service.timeline_service, "create_video_output", lambda *_a, **_k: final)
    monkeypatch.setattr(service, "_latest_job", lambda _fid: None)
    monkeypatch.setattr(service.export_service, "output_dir_for", lambda _final: tmp_path)
    monkeypatch.setattr(service.export_service, "start_export", lambda _fid, _kind: {"id": 501, "status": "queued", "progress": 0})
    result = service.request_export(12)
    assert result["status"] == "queued"
    assert result["export_id"] == 501
    assert result["final_video_id"] == 8


def test_explicit_trimmer_export_returns_actionable_state_without_candidates(monkeypatch):
    from app.services import trimmer_export as service

    monkeypatch.setattr(service.db, "get", lambda table, _id: {"id": 12, "filename": "drone.mp4"} if table == "source_videos" else None)
    monkeypatch.setattr(service.db, "query_one", lambda *args, **kwargs: {"id": 99, "status": "done"})
    monkeypatch.setattr(service.timeline_service, "list_candidates", lambda *_a, **_k: [])
    result = service.request_export(12)
    assert result["status"] == "no_candidates"
    assert "Tidak ada footage" in result["message"]


def test_export_job_submit_is_deduplicated_while_queued(monkeypatch):
    from app.services import export_service

    class FakeExecutor:
        def __init__(self):
            self.callbacks = []
        def submit(self, callback):
            self.callbacks.append(callback)

    fake = FakeExecutor()
    # The deduplication contract is about dispatcher submission, not SQLite schema
    # initialization. Supply the durable job row explicitly so this test remains
    # isolated and can verify the queued-future guard without relying on test order.
    monkeypatch.setattr(export_service.db, "get", lambda table, _id: (
        {"id": _id, "kind": "final", "final_video_id": 88, "dispatch_failures": 0}
        if table == "export_jobs" else None))
    monkeypatch.setattr(export_service, "_executor_for_final", lambda _final: fake)
    monkeypatch.setattr(export_service, "_run_job", lambda _eid: None)
    with export_service._ACTIVE_EXPORT_LOCK:
        export_service._ACTIVE_EXPORT_IDS.discard(7001)
    assert export_service._submit_export_job(7001, {"event_date": "2026-12-02"}) is True
    assert export_service._submit_export_job(7001, {"event_date": "2026-12-02"}) is False
    assert len(fake.callbacks) == 1
    fake.callbacks[0]()
    assert export_service._submit_export_job(7001, {"event_date": "2026-12-02"}) is True
    assert len(fake.callbacks) == 2
    # Release the second queued callback without running another job.
    fake.callbacks[1]()


def test_direct_export_fallback_never_bypasses_saved_quality_gates(monkeypatch):
    import pytest
    from app.services import trimmer_export as service

    final = {"id": 91, "segments": []}
    video = {"id": 12, "duration": 30.0}
    added = []
    monkeypatch.setattr(service.db, "get", lambda table, _id: video if table == "source_videos" else None)
    monkeypatch.setattr(service.timeline_service, "create_video_output", lambda *_a, **_k: final)
    monkeypatch.setattr(service.timeline_service, "add_segment", lambda _fid, **values: added.append(values))
    monkeypatch.setattr(service.timeline_service, "get_final", lambda _fid: {"id": 91, "segments": added})
    candidates = [
        {"id": 1, "start": 1.0, "end": 5.0, "point_code": "H", "direction": "outbound",
         "features": {"eligible": False, "quality_flags": ["BLUR"]}},
        {"id": 2, "start": 12.0, "end": 18.0, "point_code": "H", "direction": "outbound",
         "features": {"eligible": True, "quality_flags": []}},
    ]
    with pytest.raises(service.TrimmerExportError, match="Tidak ada kandidat yang lolos"):
        service._build_direct_review_timeline(12, final, candidates, 30)
    assert added == []


def test_direct_export_preserves_existing_operator_timeline(monkeypatch, tmp_path):
    from app.services import trimmer_export as service

    video = {"id": 12, "project_id": 4, "batch_id": None, "filename": "drone.mp4",
             "event_date": "2026-12-02", "event_time": "17:30", "location_name": "Pelabuhan Merak"}
    final = {"id": 8, "project_id": 4, "source_video_id": 12,
             "output_filename": "Clipped_02.12_17.30_PelabuhanMerak_Padat.mp4",
             "segments": [{"id": 77, "start": 10.0, "end": 20.0, "edited": True}],
             "duration_status": {"state": "ok"}, "updated_at": "2026-12-02T10:00:00+00:00"}
    def fake_query_one(sql, params=()):
        if "analysis_jobs" in sql: return {"id": 99, "status": "done"}
        if "final_videos" in sql: return {"id": 8}
        return None
    monkeypatch.setattr(service.db, "get", lambda table, _id: video if table == "source_videos" else None)
    monkeypatch.setattr(service.db, "query_one", fake_query_one)
    monkeypatch.setattr(service.timeline_service, "list_candidates", lambda *_a, **_k: [{"id": 1}])
    monkeypatch.setattr(service.timeline_service, "get_final", lambda _fid: final)
    monkeypatch.setattr(service.timeline_service, "create_video_output", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("operator timeline must not be overwritten")))
    monkeypatch.setattr(service, "_latest_job", lambda _fid: None)
    monkeypatch.setattr(service.export_service, "output_dir_for", lambda _final: tmp_path)
    monkeypatch.setattr(service.export_service, "start_export", lambda _fid, _kind: {"id": 502, "status": "queued", "progress": 0})
    result = service.request_export(12)
    assert result["status"] == "queued"
    assert result["final_video_id"] == 8
