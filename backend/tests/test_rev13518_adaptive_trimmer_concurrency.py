from __future__ import annotations

import threading
import time

from app.core.uaip import resources
from app.services import hardware_service
from app.services.shared_ai.scheduler import DAGScheduler, _AdaptiveResourceGate
from app.workers import batch_worker


GB = 1024 ** 3


def _policy(total_gb, available_gb, physical, logical, cpu):
    return resources._classify_profile(
        cpu={"physical": physical, "logical": logical, "percent": cpu, "identity": {}},
        memory={"total_bytes": int(total_gb * GB), "available_bytes": int(available_gb * GB)},
        gpu={"available": False, "provider": None, "devices": [], "cuda": False},
        os_name="nt",
    )[2]


def test_midrange_cpu_only_pc_can_run_two_videos_without_quality_reduction():
    policy = _policy(16, 8, 4, 8, 42)
    rec = policy["recommendations"]
    assert rec["max_ai_jobs"] == 2
    assert rec["max_trimmer_concurrency"] == 2
    assert rec["frame_sampling_fps"] == 2.0
    assert rec["detector_sampling_fps"] == 1.0
    assert rec["max_tiles_per_frame"] == 24


def test_high_headroom_pc_can_run_three_videos():
    policy = _policy(32, 18, 8, 16, 35)
    rec = policy["recommendations"]
    assert rec["max_ai_jobs"] == 3
    assert rec["max_trimmer_concurrency"] == 3
    # The UAIP provisioning CPU pool remains conservative; Trimmer's dedicated
    # video and shared-inference gates own the new 1–3 worker ceiling.
    assert rec["max_cpu_workers"] == 1


def test_resource_guard_stops_new_admission_without_changing_analysis_sampling():
    policy = _policy(16, 2.2, 4, 8, 92)
    rec = policy["recommendations"]
    assert rec["max_ai_jobs"] == 0
    assert rec["frame_sampling_fps"] == 2.0
    assert rec["detector_sampling_fps"] == 1.0
    assert rec["max_tiles_per_frame"] == 24


def test_hardware_recommendation_distinguishes_two_and_three_worker_tiers():
    two = {
        "mode": "cpu", "ram_total_gb": 16, "ram_available_gb": 8,
        "cpu_cores": 8, "cpu_physical_cores": 4, "cpu_load_percent": 40, "gpus": [],
    }
    three = {
        "mode": "cpu", "ram_total_gb": 32, "ram_available_gb": 18,
        "cpu_cores": 16, "cpu_physical_cores": 8, "cpu_load_percent": 35, "gpus": [],
    }
    assert hardware_service.recommended_concurrency(two) == (2, 3)
    assert hardware_service.recommended_concurrency(three) == (3, 3)
    low_cpu_three_lane = {
        "mode": "cpu", "ram_total_gb": 16, "ram_available_gb": 5.9,
        "cpu_cores": 8, "cpu_physical_cores": 4, "cpu_load_percent": 2, "gpus": [],
    }
    assert hardware_service.recommended_concurrency(low_cpu_three_lane) == (3, 3)
    low_cpu_policy = _policy(16, 5.9, 4, 8, 2)["recommendations"]
    assert low_cpu_policy["max_ai_jobs"] == 3
    assert low_cpu_policy["cpu_inference_threads"] == 1


def test_runtime_worker_and_batch_limits_are_bounded_and_adaptive():
    assert batch_worker._effective_worker_limit(3, 3) == 3
    assert batch_worker._effective_worker_limit(2, 3) == 2
    assert batch_worker._effective_worker_limit(0, 3) == 0
    assert batch_worker._effective_worker_limit(4, 4) == 3
    assert batch_worker._effective_batch_concurrency(
        1, {"adaptive_trimmer_concurrency": True, "default_concurrency": 2}
    ) == 1
    assert batch_worker._effective_batch_concurrency(
        1, {"adaptive_trimmer_concurrency": False, "default_concurrency": 3}
    ) == 1
    assert batch_worker._effective_batch_concurrency(
        4, {"adaptive_trimmer_concurrency": True, "default_concurrency": 3}
    ) == 1
    assert batch_worker._effective_batch_concurrency(
        3, {"adaptive_trimmer_concurrency": False, "default_concurrency": 2}
    ) == 1


def test_shared_ai_gate_expands_when_resource_headroom_returns(monkeypatch):
    snapshot = {"recommendations": {"max_ai_jobs": 2}}
    monkeypatch.setattr(resources, "resource_snapshot", lambda **_kwargs: snapshot)
    gate = _AdaptiveResourceGate("cpu", 3)
    assert gate.capacity() == 2
    assert gate.acquire(lambda: False)
    assert gate.acquire(lambda: False)

    acquired = threading.Event()
    result = []

    def third_worker():
        result.append(gate.acquire(lambda: False))
        acquired.set()

    thread = threading.Thread(target=third_worker, daemon=True)
    thread.start()
    time.sleep(0.12)
    assert not acquired.is_set()

    snapshot["recommendations"]["max_ai_jobs"] = 3
    gate.wake()
    assert acquired.wait(1.5)
    assert result == [True]

    gate.release()
    gate.release()
    gate.release()
    thread.join(1)


def test_shared_scheduler_has_three_thread_upper_bound_and_shuts_down_cleanly():
    scheduler = DAGScheduler(max_workers=9, max_queue=8)
    assert scheduler.max_workers == 3
    assert scheduler.status()["workers"] == 3
    scheduler.shutdown(wait=True)


def test_worker_detector_sessions_are_isolated_per_analysis_thread(monkeypatch):
    from app.services import ai_service

    base = object()
    monkeypatch.setattr(batch_worker, "_get_detector", lambda: base)
    monkeypatch.setattr(ai_service, "clone_detector_for_worker", lambda _base: object())
    results = []
    lock = threading.Lock()

    def get_detector():
        detector = batch_worker._get_worker_detector()
        with lock:
            results.append(detector)

    threads = [threading.Thread(target=get_detector) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2)

    assert len(results) == 2
    assert results[0] is not results[1]


def test_batch_creation_persists_one_video_lane_per_batch(monkeypatch):
    from types import SimpleNamespace
    from app.services import batch_service

    inserted = {}
    fake_db = SimpleNamespace(
        scalar=lambda *_args, **_kwargs: 0,
        insert=lambda _table, values: inserted.update(values) or 77,
        now_iso=lambda: "2026-12-02T00:00:00",
    )
    monkeypatch.setattr(batch_service, "db", fake_db)
    monkeypatch.setattr(batch_service, "get_project", lambda _pid: {
        "template_code": "pelabuhan", "location_name": "Pelabuhan Uji",
    })
    monkeypatch.setattr(batch_service, "get_template", lambda _code: {"code": "pelabuhan"})
    monkeypatch.setattr(batch_service, "create_group", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(batch_service, "get_batch", lambda _bid: {"concurrency": inserted["concurrency"]})

    result = batch_service.create_batch(
        1, "Adaptive test", 30, "round_trip", concurrency=3,
        metadata_mode="shared", template_code="pelabuhan",
    )
    assert inserted["concurrency"] == 1
    assert result["concurrency"] == 1


def test_dispatcher_starts_three_distinct_nodes_and_projects_when_pc_has_headroom(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db
    from app.core.uaip import admission
    from app.services import monitoring_dashboard, multipc
    from app.workers import batch_worker

    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "adaptive-dispatch"))
    paths.refresh()
    db.init_db()
    now = db.now_iso()
    template = db.scalar("SELECT code FROM templates LIMIT 1")
    nodes = monitoring_dashboard.config()["nodes"][:3]
    item_ids = []
    for idx, node in enumerate(nodes):
        project_id = db.insert("projects", {
            "name": f"Project {idx + 1} - {node}", "location_name": node, "template_code": template,
            "created_at": now, "updated_at": now,
        })
        video_id = db.insert("source_videos", {
            "project_id": project_id, "filename": f"{node}.mp4",
            "path": str(tmp_path / f"{project_id}.mp4"), "uploaded_at": now,
            "location_name": node, "event_date": "2026-12-02", "event_time": "08:00",
        })
        batch_id = db.insert("batch_jobs", {
            "project_id": project_id, "name": f"Batch {idx + 1}",
            "template_code": template, "final_duration": 30, "trip_mode": "round_trip",
            "concurrency": 1, "metadata_mode": "shared", "status": "running",
            "created_at": now,
        })
        item_ids.append(db.insert("batch_items", {"batch_id": batch_id, "video_id": video_id, "status": "waiting"}))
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
        assert batch_worker._dispatch_once() == 3
        assert set(submitted) == set(item_ids)
        assert all(db.get("batch_items", item_id)["status"] == "analyzing" for item_id in item_ids)
        assert len(batch_worker._active_nodes) == 3
        assert len(batch_worker._active_projects) == 3
        assert len(batch_worker._active_batches) == 3
    finally:
        batch_worker._active.clear()
        batch_worker._active_nodes.clear()
        batch_worker._active_projects.clear()
        batch_worker._active_batches.clear()
        batch_worker._active_context.clear()
        db.close_thread_conn()
        paths.data = old_data
