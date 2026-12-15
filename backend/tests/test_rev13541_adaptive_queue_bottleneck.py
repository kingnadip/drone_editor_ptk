from __future__ import annotations

from collections import OrderedDict

import numpy as np


def test_detection_evidence_pruning_is_amortized_not_per_frame(tmp_path):
    from app.services.shared_ai.evidence_store import SharedDetectionEvidenceStore

    store = SharedDetectionEvidenceStore(
        db_path=tmp_path / "detection.sqlite3",
        maintenance_interval_seconds=3600,
        maintenance_write_interval=3,
    )
    status, token, _ = store.acquire_lease("frame-1", wait_seconds=0)
    assert status == "owner"
    store.put_and_release("frame-1", [{"label": "car"}], token)
    assert store.stats()["maintenance_runs"] == 1

    store.put("frame-2", [{"label": "bus"}])
    store.put("frame-3", [{"label": "truck"}])
    assert store.stats()["maintenance_runs"] == 1

    store.put("frame-4", [{"label": "motorcycle"}])
    assert store.stats()["maintenance_runs"] == 2
    assert store.stats()["records"] == 4


def test_detection_cache_row_counter_stays_correct_after_lru_eviction(monkeypatch):
    from app.services.shared_ai import detection

    monkeypatch.setattr(detection, "_CACHE", OrderedDict())
    monkeypatch.setattr(detection, "_INFLIGHT", {})
    monkeypatch.setattr(detection, "_CACHE_ROWS", 0)
    monkeypatch.setattr(detection, "_MAX_CACHE_ENTRIES", 3)
    monkeypatch.setattr(detection, "_MAX_CACHED_ROWS", 5)
    monkeypatch.setattr(detection, "_STATS", {
        "memory_hits": 0, "inflight_waits": 0, "persistent_hits": 0,
        "inference_calls": 0, "inference_seconds": 0.0,
        "persistent_write_seconds": 0.0, "errors": 0,
    })

    class Detector:
        available = True
        runtime = "cpu"
        name = "test"

        def detect_regions(self, _frame):
            return [{"label": "car"}, {"label": "bus"}]

    class Store:
        def acquire_lease(self, *_args, **_kwargs):
            return "owner", "token", None

        def put_and_release(self, *_args, **_kwargs):
            return None

        def release_lease(self, *_args, **_kwargs):
            return None

    class Scheduler:
        def run_once(self, _key, task, **_kwargs):
            return task()

    monkeypatch.setattr(detection, "get_shared_detection_store", lambda: Store())
    monkeypatch.setattr(detection, "get_shared_scheduler", lambda: Scheduler())
    detector = Detector()
    for index in range(4):
        frame = np.full((16, 16, 3), index, dtype=np.uint8)
        detection.detect_regions_shared(detector, frame, timestamp_ms=index * 1000)

    stats = detection.detection_cache_stats()
    assert stats["entries"] == 2
    assert stats["cached_detection_rows"] == 4
    assert stats["inference_calls"] == 4


def test_frame_broker_returns_mutable_copies_but_keeps_shared_cache_immutable(monkeypatch, tmp_path):
    from app.services.shared_ai.frame_broker import SharedFrameBroker

    broker = SharedFrameBroker(max_frames=4, db_path=tmp_path / "frames.sqlite3", adaptive=False)
    monkeypatch.setattr(broker, "_persistent_cache_enabled", lambda: False)
    original = np.full((24, 32, 3), 123, dtype=np.uint8)
    first = broker.get_or_decode("source", 1000, lambda: original.copy())
    first[0, 0] = 0
    second = broker.get_or_decode("source", 1000, lambda: (_ for _ in ()).throw(AssertionError("cache miss")))
    assert np.all(second == 123)
    assert not broker._frames[("source", 1000, "timestamp")].flags.writeable


def test_resource_snapshot_probes_gpu_once_per_refresh(monkeypatch):
    from app.core.uaip import resources

    monkeypatch.setattr(resources, "_SNAPSHOT_CACHE", None)
    monkeypatch.setattr(resources, "_SNAPSHOT_CACHE_AT", 0.0)
    calls = []
    monkeypatch.setattr(resources, "_gpu_snapshot", lambda: calls.append("gpu") or {"available": False})
    monkeypatch.setattr(resources, "_classify_profile", lambda *_args: (
        "cpu_only_test", "CPU test", {"state": {}, "recommendations": {"max_ai_jobs": 1}}
    ))
    resources.resource_snapshot(force=True)
    assert calls == ["gpu"]


def test_trimmer_thread_budget_respects_central_cpu_thread_recommendation(monkeypatch):
    from app.core.uaip import resources
    from app.workers import batch_worker
    import cv2

    observed = []
    monkeypatch.setattr(resources, "resource_snapshot", lambda **_kwargs: {
        "summary": {"cpu_physical_cores": 8},
        "recommendations": {"cpu_inference_threads": 2},
    })
    monkeypatch.setattr(cv2, "setNumThreads", lambda value: observed.append(value))
    with batch_worker._lock:
        batch_worker._active.clear()
    batch_worker._limit_threads(3)
    assert observed == [2]


def test_shared_dag_pruning_is_amortized_across_stage_completions(tmp_path):
    from app.services.shared_ai.orchestration import SharedDAGOrchestrator

    orchestrator = SharedDAGOrchestrator(db_path=tmp_path / "dag.sqlite3")
    orchestrator._maintenance_interval_seconds = 3600
    orchestrator._maintenance_write_interval = 2
    for index in range(3):
        key = f"task-{index}"
        orchestrator.register_stage(key, consumer="test", source_key="source", stage="feature")
        state, _ = orchestrator._claim(key, f"owner-{index}")
        assert state == "owner"
        orchestrator._finish(key, f"owner-{index}", "succeeded")
        if index < 2:
            assert orchestrator.status()["maintenance"]["maintenance_runs"] == 1
    assert orchestrator.status()["maintenance"]["maintenance_runs"] == 2


def test_visual_evidence_store_pruning_is_amortized(tmp_path):
    from app.services.shared_ai.visual_evidence_store import VisualEvidenceStore

    store = VisualEvidenceStore(
        db_path=tmp_path / "visual.sqlite3",
        maintenance_interval_seconds=3600,
        maintenance_write_interval=3,
    )
    store.put("one", "source", "feature", {"value": 1})
    assert store.stats()["maintenance_runs"] == 1
    store.put("two", "source", "quality", {"value": 2})
    store.put("three", "source", "scene", {"value": 3})
    assert store.stats()["maintenance_runs"] == 1
    store.put("four", "source", "detection", {"value": 4})
    assert store.stats()["maintenance_runs"] == 2


def test_managed_supervisor_avoids_minute_restart_trigger_and_refreshes_after_resume_or_backend_switch():
    root = __import__("pathlib").Path(__file__).resolve().parents[2]
    installer = (root / "scripts" / "ops" / "install_24_7.ps1").read_text(encoding="utf-8")
    runner = (root / "scripts" / "ops" / "run_managed.ps1").read_text(encoding="utf-8")
    browser = (root / "scripts" / "ops" / "browser_launch.ps1").read_text(encoding="utf-8")
    direct_guard = (root / "scripts" / "ops" / "start_managed_hidden.ps1").read_text(encoding="utf-8-sig")

    assert "-RepetitionInterval" not in installer
    assert "<LogonTrigger>" in installer and "<LogonType>InteractiveToken</LogonType>" in installer
    assert "<RestartOnFailure>" in installer
    assert "Remove-KnownStaleTask $wakeTaskName" in installer
    assert "<Interval>PT5M</Interval>" not in installer
    assert "refreshPending" in runner
    assert "backend_or_platform_switch" in runner
    assert "Win32_SessionChangeEvent WHERE EventType = 8" in runner
    assert "Get-DvpChromeCrashRecordAfter" in runner
    assert "function Get-DvpChromeCrashRecordAfter" in browser
    assert "session_unlock" in runner
    assert "Refresh-DvpDashboard" in runner
    assert "function Refresh-DvpDashboard" in browser
    assert "function Close-DvpDashboardTabs" in browser
    assert "managed-fallback-guard.lock" in direct_guard
    assert "while (-not (Test-Path -LiteralPath $stopMarker))" in direct_guard
    assert "[GUARD][RECOVERY]" in direct_guard
    assert "Start-Sleep -Seconds $slice" in direct_guard
    assert "Remove-KnownStaleTask $wakeTaskName" in installer
    assert "--new-tab" in browser
    assert "/json/close/" in browser
    assert "--remote-debugging-address=127.0.0.1" in browser


def test_scheduler_allows_next_event_hour_without_waiting_for_rolling_hour(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from app.services import monitoring_dashboard
    from app.services import multipc, batch_service
    from app.workers import batch_worker
    from app.core.uaip import admission
    from app.database import db
    from app.core.config import paths

    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "one-node-hour"))
    paths.refresh()
    db.init_db()
    now = db.now_iso()
    template = db.scalar("SELECT code FROM templates LIMIT 1")
    node = monitoring_dashboard.config()["nodes"][0]
    project_id = db.insert("projects", {"name": "Hourly node", "location_name": node,
        "template_code": template, "created_at": now, "updated_at": now})
    video_id = db.insert("source_videos", {"project_id": project_id, "filename": "hourly.mp4",
        "path": str(tmp_path / "hourly.mp4"), "uploaded_at": now, "location_name": node,
        "event_date": "2026-12-04", "event_time": "09:00"})
    batch_id = db.insert("batch_jobs", {"project_id": project_id, "name": "Hourly batch",
        "template_code": template, "final_duration": 30, "trip_mode": "single", "concurrency": 1,
        "metadata_mode": "shared", "status": "running", "created_at": now})
    item_id = db.insert("batch_items", {"batch_id": batch_id, "video_id": video_id, "status": "waiting"})
    job_id = db.insert("analysis_jobs", {"video_id": video_id, "status": "done",
        "started_at": now, "finished_at": now})

    class Executor:
        def __init__(self): self.submitted = []
        def submit(self, _fn, value): self.submitted.append(value)

    executor = Executor()
    monkeypatch.setattr(batch_worker, "_executor", executor)
    monkeypatch.setattr(admission, "capacity", lambda: 1)
    monkeypatch.setattr(admission, "admission_status", lambda include_capacity=False: {
        "active_slots": 0, "render_waiters": 0, "active_roles": {},
    })
    monkeypatch.setattr(multipc, "allows", lambda *_args: True)
    monkeypatch.setattr(multipc, "priority_rank", lambda *_args: 99)
    monkeypatch.setattr(batch_service, "refresh_batch_status", lambda *_args: (_ for _ in ()).throw(AssertionError("dispatcher must not rescan every idle batch")))
    monkeypatch.setattr(batch_worker, "_active", set())
    monkeypatch.setattr(batch_worker, "_active_nodes", {})
    monkeypatch.setattr(batch_worker, "_active_projects", {})
    monkeypatch.setattr(batch_worker, "_active_batches", {})
    monkeypatch.setattr(batch_worker, "_active_context", {})
    batch_worker._stop.clear()
    try:
        assert batch_worker._dispatch_once() == 0
        assert executor.submitted == []
        assert db.get("batch_items", item_id)["status"] == "waiting"

        # A second recording is a distinct source video and batch. The completed
        # 09:00 source must not block a different 10:00 source on the same node.
        second_video_id = db.insert("source_videos", {"project_id": project_id, "filename": "hourly-10.mp4",
            "path": str(tmp_path / "hourly-10.mp4"), "uploaded_at": now, "location_name": node,
            "event_date": "2026-12-04", "event_time": "10:00"})
        second_batch_id = db.insert("batch_jobs", {"project_id": project_id, "name": "Hourly batch 10",
            "template_code": template, "final_duration": 15, "trip_mode": "single", "concurrency": 1,
            "metadata_mode": "shared", "status": "running", "created_at": now})
        second_item_id = db.insert("batch_items", {"batch_id": second_batch_id, "video_id": second_video_id, "status": "waiting"})
        assert batch_worker._dispatch_once() == 1
        assert executor.submitted == [second_item_id]
    finally:
        batch_worker._active.clear(); batch_worker._active_nodes.clear()
        batch_worker._active_projects.clear(); batch_worker._active_batches.clear(); batch_worker._active_context.clear()
        db.close_thread_conn(); paths.data = old_data


def test_priority_node_precedes_nonpriority_even_when_nonpriority_video_is_newer(monkeypatch, tmp_path):
    from app.services import monitoring_dashboard, multipc
    from app.workers import batch_worker
    from app.core.uaip import admission
    from app.database import db
    from app.core.config import paths

    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "priority-first"))
    paths.refresh()
    db.init_db()
    now = db.now_iso()
    template = db.scalar("SELECT code FROM templates LIMIT 1")
    priority_node = "Priority Node Alpha"
    regular_node = "Regular Node Beta"
    cfg = {"timezone": "Asia/Jakarta", "nodes": [priority_node, regular_node],
           "priority": [priority_node], "critical": [], "aliases": {}}
    monkeypatch.setattr(monitoring_dashboard, "config", lambda: cfg)
    monkeypatch.setattr(multipc, "allows", lambda *_args: True)
    monkeypatch.setattr(multipc, "priority_rank", lambda *_args: 99)
    monkeypatch.setattr(admission, "capacity", lambda: 2)
    monkeypatch.setattr(admission, "admission_status", lambda include_capacity=False: {
        "active_slots": 0, "render_waiters": 0, "active_roles": {},
    })

    item_ids = {}
    for node, event_date in ((regular_node, "2026-12-04"), (priority_node, "2025-03-01")):
        project_id = db.insert("projects", {"name": node, "location_name": node,
            "template_code": template, "created_at": now, "updated_at": now})
        video_id = db.insert("source_videos", {"project_id": project_id, "filename": node + ".mp4",
            "path": str(tmp_path / (node + ".mp4")), "uploaded_at": now,
            "location_name": node, "event_date": event_date, "event_time": "10:00"})
        batch_id = db.insert("batch_jobs", {"project_id": project_id, "name": node,
            "template_code": template, "final_duration": 30, "trip_mode": "single", "concurrency": 1,
            "metadata_mode": "shared", "status": "running", "created_at": now})
        item_ids[node] = db.insert("batch_items", {"batch_id": batch_id, "video_id": video_id, "status": "waiting"})

    class Executor:
        def __init__(self): self.submitted = []
        def submit(self, _fn, value): self.submitted.append(value)

    executor = Executor()
    monkeypatch.setattr(batch_worker, "_executor", executor)
    monkeypatch.setattr(batch_worker, "_active", set())
    monkeypatch.setattr(batch_worker, "_active_nodes", {})
    monkeypatch.setattr(batch_worker, "_active_projects", {})
    monkeypatch.setattr(batch_worker, "_active_batches", {})
    monkeypatch.setattr(batch_worker, "_active_context", {})
    batch_worker._stop.clear()
    try:
        assert batch_worker._dispatch_once() == 2
        assert executor.submitted[0] == item_ids[priority_node]
    finally:
        batch_worker._active.clear(); batch_worker._active_nodes.clear()
        batch_worker._active_projects.clear(); batch_worker._active_batches.clear(); batch_worker._active_context.clear()
        db.close_thread_conn(); paths.data = old_data


def test_master_node_registry_persists_priority_alias_and_import_export(monkeypatch, tmp_path):
    from app.services import monitoring_dashboard
    from app.core.config import paths

    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "node-registry"))
    paths.refresh()
    try:
        result = monitoring_dashboard.add_node("Gerbang Tol Cibitung", True)
        row = next(n for n in result["nodes"] if n["name"] == "Gerbang Tol Cibitung")
        assert row["priority"] is True

        result = monitoring_dashboard.set_node_priority("Gerbang Tol Cibitung", False)
        row = next(n for n in result["nodes"] if n["name"] == "Gerbang Tol Cibitung")
        assert row["priority"] is False

        monitoring_dashboard.add_node_alias("Gerbang Tol Cibitung Akses Barat", "Gerbang Tol Cibitung")
        cfg = monitoring_dashboard.config()
        assert monitoring_dashboard.canonical_node_key("Gerbang Tol Cibitung Akses Barat", cfg) == monitoring_dashboard.canonical_node_key("Gerbang Tol Cibitung", cfg)
        from app.services import multipc
        assert multipc._ownership_key("Gerbang Tol Cibitung Akses Barat") == multipc._ownership_key("Gerbang Tol Cibitung")

        exported = monitoring_dashboard.node_registry()
        imported = monitoring_dashboard.import_node_registry(exported)
        imported_row = next(n for n in imported["nodes"] if n["name"] == "Gerbang Tol Cibitung")
        assert imported_row["priority"] is False
        assert "Gerbang Tol Cibitung Akses Barat" in imported_row["aliases"]
        assert (paths.data / "monitoring" / "nodes.json").is_file()
    finally:
        paths.data = old_data


def test_new_project_name_uses_canonical_node_when_title_is_only_status_or_date_variant(monkeypatch, tmp_path):
    from app.services import batch_service
    from app.core.config import paths
    from app.database import db

    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "canonical-project-name"))
    paths.refresh()
    db.init_db()
    template = db.scalar("SELECT code FROM templates LIMIT 1")
    try:
        project = batch_service.create_project(
            "Rest Area KM 130 Tol Cipali Normal Lancar 03", template,
            location_name="Rest Area KM 130 Tol Cipali",
        )
        assert project["name"] == "Rest Area KM 130 Tol Cipali"
        batch = batch_service.create_batch(project["id"], "Batch 1", 30, "outbound", concurrency=1)
        import re
        assert re.fullmatch(r"Manual · \d{4}-\d{2}-\d{2} · 01", batch["name"])
        custom = batch_service.create_project("Operasional Harian", template,
            location_name="Rest Area KM 130 Tol Cipali")
        assert custom["name"] == "Operasional Harian"
    finally:
        db.close_thread_conn(); paths.data = old_data
