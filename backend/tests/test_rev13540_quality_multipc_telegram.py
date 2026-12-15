from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np


def test_full_visual_evidence_shares_one_lossless_preprocess(monkeypatch, tmp_path):
    from app.services.shared_ai import pipeline

    frame = np.random.default_rng(140).integers(0, 256, (72, 96, 3), dtype=np.uint8)
    calls = []
    original = pipeline._visual_primitives

    def counted(value):
        calls.append(value.shape)
        return original(value)

    monkeypatch.setattr(pipeline, "_visual_primitives", counted)

    class Detector:
        available = True
        runtime = "test-cpu"
        name = "test-detector"

        def detect_regions(self, _frame):
            return []

    result = pipeline.build_frame_evidence(
        frame, video_path=str(tmp_path / "unique-source-140.mp4"),
        timestamp_ms=1400, detector=Detector(), consumer="rev13540_test",
    )
    assert result["status"] == "completed"
    assert result["feature"]["width"] == 96
    assert result["quality"]["quality_version"] == "opencv_quality.v1"
    assert result["scene"]["scene_version"] == "hsv_scene.v1"
    assert len(calls) == 1


def test_adaptive_frame_broker_skips_persistent_png_io_on_compact_node(monkeypatch, tmp_path):
    from app.core.uaip import resources
    from app.services.shared_ai.frame_broker import SharedFrameBroker

    monkeypatch.setattr(resources, "resource_snapshot", lambda **_kwargs: {
        "summary": {"available_ram_gb": 4.6, "cpu_load_percent": 5.0},
        "recommendations": {"max_frame_cache_mb": 64},
    })
    broker = SharedFrameBroker(max_frames=4, db_path=tmp_path / "frames.sqlite3", adaptive=True)
    monkeypatch.setattr(broker, "_persistent_get", lambda _key: (_ for _ in ()).throw(AssertionError("persistent read must be skipped")))
    monkeypatch.setattr(broker, "_persistent_put", lambda *_args: (_ for _ in ()).throw(AssertionError("persistent write must be skipped")))
    frame = np.full((24, 32, 3), 127, dtype=np.uint8)
    result = broker.get_or_decode("source", 1000, lambda: frame.copy())
    assert np.array_equal(result, frame)
    stats = broker.stats()
    assert stats["persistent_cache_enabled"] is False
    assert stats["persistent_cache_policy"] == "compact_or_pressured_node_uses_memory_lru"
    assert stats["frames"] == 1


def test_operator_can_enable_persistent_frame_cache_on_adaptive_broker(monkeypatch, tmp_path):
    from app.services.shared_ai.frame_broker import SharedFrameBroker

    monkeypatch.setenv("DVP_SHARED_FRAME_CACHE_PERSIST", "1")
    broker = SharedFrameBroker(db_path=tmp_path / "frames.sqlite3", adaptive=True)
    assert broker._persistent_cache_enabled() is True
    assert broker._persistent_policy_reason == "operator_enabled"


def test_compiler_failover_candidates_rank_fresh_compatible_hardware(monkeypatch, tmp_path):
    from app.services import job_registry as registry, cluster_continuity as continuity

    origin, weak, strong, hot = "1" * 32, "2" * 32, "3" * 32, "4" * 32
    cfg = {"mode": "folder", "self": origin, "epoch": "rank-test",
           "folder": str(tmp_path), "manifest": {"members": {origin: "origin", weak: "weak", strong: "strong", hot: "hot"},
           "ring": [origin, weak, strong, hot]}}
    now = 1000.0
    rows = {
        weak: {"epoch": cfg["epoch"], "pc": weak, "at": now,
               "capabilities_at": now, "capabilities": {"ffmpeg_available": True, "ffmpeg_major": 6,
               "encoders": ["libx264"], "ram_available_gb": 5.0, "free_disk_gb": 30.0,
               "cpu_physical_cores": 4, "cpu_load_percent": 80.0, "project_schema": 1}},
        strong: {"epoch": cfg["epoch"], "pc": strong, "at": now,
                 "capabilities_at": now, "capabilities": {"ffmpeg_available": True, "ffmpeg_major": 6,
                 "encoders": ["libx264"], "ram_available_gb": 12.0, "free_disk_gb": 80.0,
                 "cpu_physical_cores": 8, "cpu_load_percent": 20.0, "project_schema": 1}},
        hot: {"epoch": cfg["epoch"], "pc": hot, "at": now,
              "capabilities_at": now, "capabilities": {"ffmpeg_available": True, "ffmpeg_major": 6,
              "encoders": ["libx264"], "ram_available_gb": 32.0, "free_disk_gb": 100.0,
              "cpu_physical_cores": 16, "cpu_load_percent": 96.0, "project_schema": 1}},
    }
    monkeypatch.setattr(continuity, "root", lambda _cfg: tmp_path)
    monkeypatch.setattr(continuity, "verified", lambda path, _cfg: rows.get(path.stem))
    requirements = {"task": "compiler_render", "required_encoders": ["libx264"],
                    "min_ffmpeg_major": 5, "min_available_ram_gb": 4.0,
                    "max_cpu_load_percent": 90.0, "project_schema": 1}
    candidates = registry.eligible_successors(cfg, origin, requirements, now=now)
    assert [row["pc"] for row in candidates] == [strong, weak]
    assert hot not in [row["pc"] for row in candidates]
    assert candidates[0]["score"] > candidates[1]["score"]


def test_cluster_heartbeat_queues_telegram_alert_without_blocking_send(monkeypatch, tmp_path):
    from app.services import cluster_continuity as continuity, multipc, coordinator_lease, job_registry, telegram_alerts

    a, b = "a" * 32, "b" * 32
    cfg = {"mode": "folder", "self": b, "epoch": "telegram-async-test", "folder": str(tmp_path / "share"),
           "manifest": {"members": {a: "PC A", b: "PC B"}, "ring": [a, b], "secret": "c" * 64}}
    now = 2000.0
    root = continuity.root(cfg)
    multipc._atomic(root / "heartbeat" / f"{a}.json", continuity.envelope({
        "epoch": cfg["epoch"], "pc": a, "at": now - 200, "process_started_at": 100.0,
    }, cfg))
    monkeypatch.setattr(job_registry, "peek_local_capabilities_snapshot", lambda: {
        "capabilities": {"ram_available_gb": 4.6, "cpu_load_percent": 5}, "observed_at": now})
    monkeypatch.setattr(coordinator_lease, "tick", lambda *_args, **_kwargs: {"state": "authority"})
    queued = []
    monkeypatch.setattr(telegram_alerts, "enqueue_message", lambda text, **kwargs: queued.append((text, kwargs)) or {
        "queued": True, "message_id": "message-1"})
    monkeypatch.setattr(telegram_alerts, "send", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("heartbeat must not perform HTTP send")))
    result = continuity.tick(cfg, now=now)
    assert result["members"]
    assert len(queued) == 1
    assert queued[0][1]["dedupe_key"].startswith("multipc:")
    assert queued[0][1]["delivery_keys"]
    # A still-stale peer must not enqueue the same notification on every heartbeat.
    continuity.tick(cfg, now=now + 30)
    assert len(queued) == 1


def test_registry_fast_path_is_separate_from_snapshot_tick():
    from app.services import job_registry
    assert callable(job_registry.process_pending)
    assert "short cadence" in job_registry.process_pending.__doc__


def test_registry_request_fast_path_processes_signed_request_without_snapshot_write(monkeypatch, tmp_path):
    from app.services import job_registry, multipc, cluster_continuity, coordinator_lease

    pc = "d" * 32
    cfg = {"mode": "folder", "self": pc, "epoch": "fast-registry-test",
           "folder": str(tmp_path), "manifest": {"secret": "e" * 64, "members": {pc: "PC D"}}}
    monkeypatch.setattr(cluster_continuity, "root", lambda _cfg: tmp_path / "exchange")
    monkeypatch.setattr(coordinator_lease, "is_authority", lambda _cfg: True)
    monkeypatch.setattr(coordinator_lease, "current", lambda _cfg: {"state": "active", "owner": pc, "fence": 3})
    job_registry._RESTORED_FENCE[cfg["epoch"]] = 3
    monkeypatch.setattr(job_registry, "process", lambda _cfg, request: {"id": request["job_id"], "state": "queued"})
    request_id = "f" * 32
    request = {"epoch": cfg["epoch"], "actor": pc, "request_id": request_id,
               "job_id": "job-fast", "at": __import__("time").time(), "coordinator_fence": 3}
    multipc._atomic(tmp_path / "exchange" / "registry" / "requests" / f"{request_id}.json",
                    cluster_continuity.envelope(request, cfg))
    processed = job_registry.process_pending(cfg, max_requests=8)
    response_path = tmp_path / "exchange" / "registry" / "responses" / f"{request_id}.json"
    response = cluster_continuity.verified(response_path, cfg)
    assert processed == 1
    assert response and response["ok"] is True
    assert response["job"]["state"] == "queued"
    assert not (tmp_path / "exchange" / "registry" / "status.json").exists()


def test_shared_visual_primitive_refactor_preserves_existing_metric_values():
    from app.services.shared_ai import pipeline
    frame = np.random.default_rng(401).integers(0, 256, (64, 88, 3), dtype=np.uint8)
    gray, hsv = pipeline._visual_primitives(frame)
    assert pipeline._feature(frame) == pipeline._feature_from_primitives(frame, gray, hsv)
    assert pipeline._quality(frame) == pipeline._quality_from_primitives(gray)
    assert pipeline._scene(frame) == pipeline._scene_from_primitives(hsv)
