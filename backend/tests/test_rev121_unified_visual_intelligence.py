from __future__ import annotations

import pytest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import subprocess
import sys
import time

import numpy as np

from app.services.shared_ai.policy import (
    resolve_sampling_policy,
    focused_sample_fractions,
)
from app.services.shared_ai.detection import (
    detect_regions_shared,
    clear_detection_cache,
    model_fingerprint,
)
from app.services.shared_ai.frame_broker import SharedFrameBroker
from app.services.shared_ai.scheduler import DAGScheduler, JobSpec
from app.services.shared_ai.evidence_store import SharedDetectionEvidenceStore
from app.services.visual_evidence_contract import (
    VISUAL_EVIDENCE_CONTRACT, build_evidence_provenance, matches_current_file,
)
from app.services.ai_service import (
    _select_focused_candidates,
    _focused_detection_pass,
)


def test_sampling_policy_hard_caps_are_identical_for_cpu_and_gpu(monkeypatch):
    # Test the common policy ceiling separately from the CPU-only adaptive
    # profile, which intentionally applies lower throughput targets.
    monkeypatch.setenv("DVP_CPU_PROFILE", "balanced")
    cpu = resolve_sampling_policy(
        480, requested_feature_fps=5.0, requested_feature_width=640,
        requested_detector_fps=3.0, hardware_mode="cpu",
    )
    gpu = resolve_sampling_policy(
        480, requested_feature_fps=5.0, requested_feature_width=640,
        requested_detector_fps=3.0, hardware_mode="cuda",
    )
    for policy in (cpu, gpu):
        assert policy["feature_fps"] == 2.0
        assert policy["feature_width"] == 512
        assert policy["detector_fps"] == 1.0
        assert policy["focused_candidates_max"] == 10
        assert policy["focused_samples_per_candidate"] == 3
        assert policy["candidate_pool_max"] == 40
    assert cpu["focused_detection_base_samples"] == 30
    assert gpu["focused_detection_base_samples"] == 30


def test_focused_sample_positions_are_temporally_spread():
    assert focused_sample_fractions(3) == (0.15, 0.50, 0.85)


def test_focused_candidate_selection_preserves_point_direction_diversity():
    rows = []
    for point in range(1, 7):
        for direction in ("in", "out"):
            rows.append({
                "point_code": str(point), "direction": direction,
                "start": float(len(rows) * 10), "end": float(len(rows) * 10 + 5),
                "quality_score": 0.9, "stability_score": 0.9,
                "motion_smoothness_score": 0.9, "relevance_score": 0.9,
                "temporal_continuity_score": 0.9,
            })
    selected = _select_focused_candidates(rows, 10)
    assert len(selected) == 10
    assert len({(row[1]["point_code"], row[1]["direction"]) for row in selected}) == 10


def test_shared_detection_cache_reuses_compatible_frame_result(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DVP_SHARED_AI_EVIDENCE_DB", str(tmp_path / "shared-cache.sqlite3"))
    clear_detection_cache()

    class SpyDetector:
        available = True
        name = "test-yolox"
        runtime = "cpu"
        input_size = 640
        conf = 0.28
        nms = 0.50

        def __init__(self):
            self.calls = 0

        def detect_regions(self, frame):
            self.calls += 1
            time.sleep(0.02)
            return [{"class_id": 2, "label": "car", "confidence": 0.9,
                     "box": [0.1, 0.1, 0.2, 0.2]}]

    detector = SpyDetector()
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda _: detect_regions_shared(detector, frame, timestamp_ms=1000),
            range(4),
        ))
    assert detector.calls == 1
    assert all(result[0]["label"] == "car" for result in results)
    # Defensive copies prevent a consumer from mutating the cached evidence.
    results[0][0]["label"] = "corrupted"
    again = detect_regions_shared(detector, frame, timestamp_ms=1000)
    assert again[0]["label"] == "car"


def test_focused_detection_uses_10_by_3_base_and_only_refines_flagged_candidates(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DVP_SHARED_AI_EVIDENCE_DB", str(tmp_path / "focused-cache.sqlite3"))
    import cv2

    video = tmp_path / "focused_policy.mp4"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 10, (96, 64))
    assert writer.isOpened()
    for index in range(100):
        frame = np.full((64, 96, 3), 80 + index % 30, dtype=np.uint8)
        writer.write(frame)
    writer.release()

    class SpyDetector:
        available = True
        name = "test-focused"
        runtime = "cpu"
        input_size = 640
        conf = 0.28
        nms = 0.50

        def __init__(self):
            self.calls = 0

        def detect_regions(self, frame):
            self.calls += 1
            return [{"class_id": 2, "label": "car", "confidence": 0.9,
                     "box": [0.1, 0.1, 0.3, 0.3]}]

    detector = SpyDetector()
    candidates = [
        {"start": 0.0, "end": 4.0, "point_code": "A", "direction": "in",
         "quality_score": 0.9, "stability_score": 0.9,
         "motion_smoothness_score": 0.9, "relevance_score": 0.9,
         "temporal_continuity_score": 0.9},
        {"start": 5.0, "end": 9.0, "point_code": "B", "direction": "out",
         "quality_score": 0.8, "stability_score": 0.8,
         "motion_smoothness_score": 0.8, "relevance_score": 0.8,
         "temporal_continuity_score": 0.8,
         "focused_detection_uncertain": True},
    ]
    result = _focused_detection_pass(
        str(video), candidates, detector, None,
        max_candidates=10, samples_per_candidate=3,
    )
    assert result["candidate_ranges_reviewed"] == 2
    assert result["max_candidates"] == 10
    assert result["base_samples_per_candidate"] == 3
    assert result["max_base_samples"] == 30
    assert result["refinement_frames"] == 2
    assert result["frames_reviewed"] == 8
    assert detector.calls == 8



def test_frame_broker_coalesces_concurrent_timestamp_decodes(tmp_path: Path):
    broker = SharedFrameBroker(max_frames=4, db_path=tmp_path / "broker.sqlite3")
    calls = {"count": 0}
    frame = np.ones((32, 32, 3), dtype=np.uint8)

    def decode():
        calls["count"] += 1
        time.sleep(0.02)
        return frame

    with ThreadPoolExecutor(max_workers=4) as pool:
        outputs = list(pool.map(
            lambda _: broker.get_or_decode("video-signature", 1250, decode),
            range(4),
        ))
    assert calls["count"] == 1
    assert all(np.array_equal(output, frame) for output in outputs)
    assert len({id(output) for output in outputs}) == len(outputs)
    outputs[0][:] = 0
    cached_again = broker.get_or_decode("video-signature", 1250, decode)
    assert np.all(cached_again == 1)
    assert calls["count"] == 1
    assert broker.stats()["frames"] == 1


def test_dag_scheduler_resolves_dependencies_without_blocking_worker():
    scheduler = DAGScheduler(max_workers=1)
    try:
        first = scheduler.submit(JobSpec("source", lambda _deps: 21, priority=50))
        second = scheduler.submit(
            JobSpec("derived", lambda deps: deps["source"] * 2,
                    dependencies=("source",), priority=80),
            dependency_futures={"source": first},
        )
        assert second.result(timeout=2) == 42
    finally:
        scheduler.shutdown()



def test_evidence_v2_provenance_and_legacy_compatibility_are_explicit():
    provenance = build_evidence_provenance(
        video_id=7, model_id="yolox-s", model_hash="model-sha",
        preprocessing_version="prep-v2", class_map_version="taxonomy-v2",
        source_signature={"size_bytes": 123, "mtime_ns": 456},
    )
    report = {
        **provenance,
        "size_bytes": 123,
        "mtime_ns": 456,
    }
    assert VISUAL_EVIDENCE_CONTRACT == "dvp.visual-evidence.v2"
    assert matches_current_file(
        report, size_bytes=123, mtime_ns=456,
        model_hash="model-sha", preprocessing_version="prep-v2",
        class_map_version="taxonomy-v2",
    )
    assert not matches_current_file(
        report, size_bytes=123, mtime_ns=456, model_hash="different-model"
    )
    legacy = {
        "evidence_contract": "dvp.visual-evidence.v1",
        "size_bytes": 123, "mtime_ns": 456,
    }
    assert matches_current_file(legacy, size_bytes=123, mtime_ns=456)
    assert not matches_current_file(
        legacy, size_bytes=123, mtime_ns=456, model_hash="model-sha"
    )



def test_persistent_detection_evidence_store_round_trips_and_uses_leases(tmp_path: Path):
    store = SharedDetectionEvidenceStore(tmp_path / "shared-evidence.sqlite3")
    status, token, cached = store.acquire_lease("frame-key", wait_seconds=0)
    assert status == "owner"
    assert token
    assert cached is None
    rows = [{"class_id": 2, "label": "car", "confidence": 0.91,
             "box": [0.1, 0.2, 0.3, 0.4]}]
    store.put("frame-key", rows)
    store.release_lease("frame-key", token)
    assert store.get("frame-key") == rows


def test_detection_cache_reuses_persisted_evidence_after_memory_cache_clear(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DVP_SHARED_AI_EVIDENCE_DB", str(tmp_path / "shared.sqlite3"))
    clear_detection_cache()

    class SpyDetector:
        available = True
        name = "persistent-test"
        runtime = "cpu"
        input_size = 640
        conf = 0.28
        nms = 0.50

        def __init__(self):
            self.calls = 0

        def detect_regions(self, frame):
            self.calls += 1
            return [{"class_id": 2, "label": "car", "confidence": 0.9,
                     "box": [0.1, 0.1, 0.2, 0.2]}]

    detector = SpyDetector()
    frame = np.zeros((48, 48, 3), dtype=np.uint8)
    first = detect_regions_shared(detector, frame, timestamp_ms=3000)
    assert detector.calls == 1
    clear_detection_cache()
    second = detect_regions_shared(detector, frame, timestamp_ms=3000)
    assert detector.calls == 1
    assert second == first


def test_model_fingerprint_changes_when_class_mapping_changes():
    class DetectorConfig:
        name = "same-weights"
        runtime = "cpu"
        input_size = 640
        conf = 0.25
        nms = 0.5
        class_names = {0: "car", 1: "truck"}

    detector = DetectorConfig()
    first = model_fingerprint(detector)
    detector.class_names = {0: "person", 1: "bus"}
    assert model_fingerprint(detector) != first


def test_sampling_policy_does_not_raise_a_lower_requested_rate():
    policy = resolve_sampling_policy(
        120, requested_feature_fps=0.10, requested_detector_fps=0.08
    )
    assert policy["feature_fps"] == 0.10
    assert policy["detector_fps"] == 0.08


def test_scheduler_rejects_work_when_bounded_queue_is_full():
    scheduler = DAGScheduler(max_workers=1, max_queue=1)
    gate = __import__("threading").Event()
    started = __import__("threading").Event()
    try:
        first = scheduler.submit(JobSpec(
            "blocking", lambda _deps: (started.set(), gate.wait(2), "done")[-1]
        ))
        assert started.wait(1)
        second = scheduler.submit(JobSpec("queued", lambda _deps: "queued"))
        third = scheduler.submit(JobSpec("overflow", lambda _deps: "overflow"))
        try:
            third.result(timeout=1)
            assert False, "overflow task should be rejected"
        except RuntimeError as exc:
            assert "queue is full" in str(exc)
        gate.set()
        assert first.result(timeout=2) == "done"
        assert second.result(timeout=2) == "queued"
    finally:
        gate.set()
        scheduler.shutdown()


def test_scheduler_shutdown_does_not_hang_on_unresolved_dependency():
    scheduler = DAGScheduler(max_workers=1)
    from concurrent.futures import Future
    unresolved = Future()
    dependent = scheduler.submit(
        JobSpec("waiting", lambda deps: deps["source"], dependencies=("source",)),
        dependency_futures={"source": unresolved},
    )
    scheduler.shutdown(wait=True)
    assert dependent.cancelled() or dependent.done()


def test_ensemble_fingerprint_tracks_child_model_changes():
    class Child:
        available = True
        name = "child-model"
        runtime = "cpu"
        class_names = {0: "car"}

    class Ensemble:
        available = True
        name = "same-ensemble-name"
        runtime = "cpu"

        def __init__(self, child):
            self.detectors = [child]

    child = Child()
    ensemble = Ensemble(child)
    first = model_fingerprint(ensemble)
    child.class_names = {0: "bus"}
    assert model_fingerprint(ensemble) != first


def test_cross_process_frame_broker_reuses_sqlite_frame_cache(tmp_path: Path):
    db = tmp_path / "frames.sqlite3"
    first = SharedFrameBroker(max_frames=2, db_path=db)
    frame = np.full((40, 48, 3), 120, dtype=np.uint8)
    assert np.array_equal(first.get_or_decode("source-v1", 1200, lambda: frame), frame)

    # Use a fresh Python process to prove that the persisted frame is visible
    # outside the originating process, not merely across broker instances.
    project_root = Path(__file__).parents[2]
    code = (
        "from app.services.shared_ai.frame_broker import SharedFrameBroker; "
        f"b=SharedFrameBroker(max_frames=2, db_path={str(db)!r}); "
        "f=b.get_or_decode('source-v1',1200,lambda: (_ for _ in ()).throw(RuntimeError('unexpected decode'))); "
        "print(f'{f.shape[0]}x{f.shape[1]}x{f.shape[2]}:{int(f.mean())}')"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(project_root / "backend")
    result = subprocess.run([sys.executable, "-c", code], cwd=project_root,
                            env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "40x48x3:120"


def test_global_frame_evidence_dag_persists_feature_quality_scene_and_detection(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DVP_VISUAL_EVIDENCE_DB", str(tmp_path / "visual-evidence.sqlite3"))
    monkeypatch.setenv("DVP_SHARED_AI_EVIDENCE_DB", str(tmp_path / "detection-evidence.sqlite3"))
    monkeypatch.setenv("DVP_SHARED_DAG_DB", str(tmp_path / "global-dag.sqlite3"))
    from app.services.shared_ai.pipeline import build_frame_evidence

    class SpyDetector:
        available = True
        name = "global-dag-test"
        runtime = "cpu"
        input_size = 640
        conf = 0.25
        nms = 0.5
        class_names = {2: "car"}
        def __init__(self): self.calls = 0
        def detect_regions(self, frame):
            self.calls += 1
            return [{"class_id": 2, "label": "car", "confidence": .9,
                     "box": [.1, .1, .3, .3]}]

    video = tmp_path / "source.mp4"
    video.write_bytes(b"stable source signature")
    detector = SpyDetector()
    frame = np.full((64, 96, 3), 90, dtype=np.uint8)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(build_frame_evidence, frame, video_path=str(video),
                                   timestamp_ms=1500, detector=detector, consumer="ai_analysis")
        second_future = pool.submit(build_frame_evidence, frame, video_path=str(video),
                                    timestamp_ms=1500, detector=detector, consumer="ai_transport_intelligence")
        first = first_future.result(timeout=5)
        second = second_future.result(timeout=5)
    assert first["pipeline"] == "dvp.global-frame-evidence-dag.v2"
    assert first["feature"]["width"] == 96
    assert "laplacian_variance" in first["quality"]
    assert "histogram_sha256" in first["scene"]
    assert first["detection"]["detections"][0]["canonical_class"] == "car"
    assert second["detection"]["detections"] == first["detection"]["detections"]
    assert detector.calls == 1
    other = build_frame_evidence(np.full((32,48,3),180,dtype=np.uint8), video_path=str(video), timestamp_ms=1500, detector=detector)
    assert other['feature']['width']==48 and other['feature']['brightness']==180
    assert other['source_key']==first['source_key']
    assert detector.calls==2


def test_persistent_shared_dag_orchestrator_records_dependencies_and_reuses_evidence(tmp_path):
    from app.services.shared_ai.orchestration import SharedDAGOrchestrator

    class MemoryEvidenceStore:
        def __init__(self):
            self.rows = {}
        def get(self, key):
            return self.rows.get(key)
        def put(self, key, source, stage, payload):
            self.rows[key] = payload

    ledger = SharedDAGOrchestrator(tmp_path / "global-dag.sqlite3", wait_seconds=0.1)
    store = MemoryEvidenceStore()
    source = "source-signature"
    root = "frame-root"
    ledger.register_completed_root(root, consumer="ai_trimmer", source_key=source)
    calls = {"count": 0}
    def compute():
        calls["count"] += 1
        return {"quality": 0.91}

    first = ledger.execute_stage("quality-stage", consumer="ai_trimmer", source_key=source,
                                 stage="quality", dependencies=(root,), compute=compute, store=store)
    second = ledger.execute_stage("quality-stage", consumer="ai_analysis", source_key=source,
                                  stage="quality", dependencies=(root,), compute=compute, store=store)
    assert first == second == {"quality": 0.91}
    assert calls["count"] == 1
    status = ledger.status()
    assert status["tasks"] == 2
    assert status["edges"] == 1
    assert status["status_counts"]["succeeded"] == 2


def test_persistent_shared_dag_fails_closed_on_unfinished_dependency(tmp_path):
    from app.services.shared_ai.orchestration import SharedDAGOrchestrator

    class MemoryEvidenceStore:
        def get(self, key): return None
        def put(self, key, source, stage, payload): pass

    ledger = SharedDAGOrchestrator(tmp_path / "blocked-dag.sqlite3", wait_seconds=0.0)
    ledger.register_stage("parent", consumer="ai_analysis", source_key="s", stage="parent")
    with pytest.raises(RuntimeError, match="blocked"):
        ledger.execute_stage("child", consumer="ai_analysis", source_key="s", stage="child",
                             dependencies=("parent",), compute=lambda: {"ok": True},
                             store=MemoryEvidenceStore())


def test_persistent_shared_dag_single_flight_across_orchestrator_instances(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock
    from app.services.shared_ai.orchestration import SharedDAGOrchestrator

    class MemoryEvidenceStore:
        def __init__(self):
            self.rows = {}
            self.lock = Lock()
        def get(self, key):
            with self.lock:
                return self.rows.get(key)
        def put(self, key, source, stage, payload):
            with self.lock:
                self.rows[key] = payload

    db_path = tmp_path / "global-dag-concurrent.sqlite3"
    ledgers = [SharedDAGOrchestrator(db_path, wait_seconds=2.0) for _ in range(2)]
    store = MemoryEvidenceStore()
    for ledger in ledgers:
        ledger.register_completed_root("root", consumer="shared", source_key="source")
    calls = {"count": 0}
    lock = Lock()
    def compute():
        with lock:
            calls["count"] += 1
        time.sleep(0.15)
        return {"detections": []}
    def run(index):
        return ledgers[index].execute_stage("shared-stage", consumer="ai_analysis" if index else "ai_trimmer",
            source_key="source", stage="detection", dependencies=("root",), compute=compute, store=store)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, (0, 1)))
    assert results == [{"detections": []}, {"detections": []}]
    assert calls["count"] == 1
