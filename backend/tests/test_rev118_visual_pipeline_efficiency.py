from __future__ import annotations

from pathlib import Path

import pytest

from app.services import ai_analysis_queue, ai_service, traffic_intelligence


def _synthetic_video(tmp_path: Path) -> Path:
    import cv2
    import numpy as np

    path = tmp_path / "rev118_visual_pipeline.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (320, 240))
    assert writer.isOpened()
    for index in range(30):
        frame = np.full((240, 320, 3), 70 + index % 25, dtype=np.uint8)
        cv2.rectangle(frame, (20 + index, 70), (65 + index, 120), (220, 220, 220), -1)
        writer.write(frame)
    writer.release()
    return path


def test_ai_visual_analysis_does_not_run_a_second_transport_detector_pass(tmp_path, monkeypatch):
    path = _synthetic_video(tmp_path)
    monkeypatch.setattr(ai_analysis_queue, "_load_detector", lambda: ai_service.OpenCVVisualFallbackDetector())

    def forbidden_second_pass(*_args, **_kwargs):
        raise AssertionError("AI Analysis must reuse its primary-pass tracking evidence")

    monkeypatch.setattr(traffic_intelligence, "analyze_video", forbidden_second_pass)
    report = ai_analysis_queue._analyze({
        "key": ai_analysis_queue._key(path), "path": str(path),
        "filename": path.name, "sources": [],
    })
    assert report["sampled_frames"] > 0
    assert report["tracking_analysis"]["status"] == "unavailable"
    assert report["tracking_analysis"]["vehicle_count_unique"] is None


def test_ai_analysis_queue_reserves_distinct_jobs_for_parallel_workers(monkeypatch):
    state = {
        "items": {
            "a": {"status": "queued", "video_id": 1, "enqueued_at": "2026-01-01T00:00:00+00:00"},
            "b": {"status": "queued", "video_id": 2, "enqueued_at": "2026-01-01T00:00:01+00:00"},
        }
    }
    monkeypatch.setattr(ai_analysis_queue, "_state", lambda: state)
    ai_analysis_queue._ACTIVE_KEYS.clear()
    first = ai_analysis_queue._next_job()
    second = ai_analysis_queue._next_job()
    assert first != second
    assert {first, second} == {"a", "b"}
    ai_analysis_queue._ACTIVE_KEYS.clear()


def test_worker_count_is_bounded_and_configurable(monkeypatch):
    # Exercise the legacy environment override against a roomy host budget.
    # Real CPU-only profiles may intentionally lower this global ceiling to 1.
    from app.core.uaip import resources
    monkeypatch.setattr(resources, "resource_snapshot", lambda **kwargs: {
        "recommendations": {"max_ai_jobs": 4}
    })
    monkeypatch.setenv("DRONE_VIDEO_ANALYSIS_WORKERS", "99")
    assert ai_analysis_queue._worker_count() == 4
    monkeypatch.setenv("DRONE_VIDEO_ANALYSIS_WORKERS", "2")
    assert ai_analysis_queue._worker_count() == 2


def test_transport_intelligence_adapts_shared_ai_report_without_new_inference(tmp_path, monkeypatch):
    preview_dir = tmp_path / "previews"
    report_dir = tmp_path / "reports"
    preview_dir.mkdir()
    report_dir.mkdir()
    (preview_dir / "source_01.jpg").write_bytes(b"jpeg-placeholder")
    monkeypatch.setattr(ai_analysis_queue, "PREVIEW_DIR", preview_dir)
    monkeypatch.setattr(ai_analysis_queue, "get_preview", lambda name: preview_dir / name)
    monkeypatch.setattr(traffic_intelligence, "REPORT_DIR", report_dir)
    monkeypatch.setattr(traffic_intelligence, "BASE_DIR", tmp_path)
    monkeypatch.setattr(traffic_intelligence, "_ensure_dirs", lambda: report_dir.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(traffic_intelligence, "_save_job_state", lambda *_args, **_kwargs: None)
    shared = {
        "key": "shared-key", "filename": "sample.mp4", "duration_seconds": 30,
        "sampled_frames": 2, "total_detections": 4, "detector": "YOLOX-S",
        "detector_available": True, "detector_inference_performed": True,
        "mean_confidence": 0.8,
        "traffic_visual_assessment": {"label": "Ramai", "level": "medium", "detail": "Bukti visual"},
        "tracking_analysis": {"vehicle_count_unique": 2, "tracker": "ByteTrack"},
        "timeline": [{"time": 1.0, "detections": 2, "vehicle_detections": 2, "classes": ["car"], "objects": []}],
        "snapshots": [{"time": 1.0, "detections": 2, "filename": "source_01.jpg"}],
        "patterns": [], "updated_at": "2026-11-28T00:00:00+08:00",
    }
    job = traffic_intelligence._submit_shared_evidence_job(
        shared, tmp_path / "sample.mp4", video_id=7, node_key="node_1", scene_key="scene_1")
    assert job["status"] == "completed"
    assert job["reused_shared_evidence"] is True
    assert job["report"]["vehicle_count_unique"] == 2
    assert job["report"]["calibration"]["valid_for_meter_measurement"] is False
    assert (report_dir / job["report"]["snapshot_directory_id"] / "frame_01.jpg").is_file()


def test_transport_analysis_reuses_cached_detection_frames_without_detector_inference(tmp_path):
    path = _synthetic_video(tmp_path)

    class DetectorSpy:
        available = True
        name = "cached-detector"
        runtime = "test"
        class_names = {}

        def __init__(self):
            self.calls = 0

        def detect_regions(self, _frame):
            self.calls += 1
            return []

    detector = DetectorSpy()
    cached = [
        {"time": time_s, "objects": [{"class_id": 2, "label": "car", "confidence": 0.9,
                                        "box": [0.20, 0.25, 0.35, 0.55]}],
         "objects_truncated": False}
        for time_s in (0.0, 1.0, 2.0, 2.9)
    ]
    report = traffic_intelligence.analyze_video(
        path, detector, sample_fps=1.0, cached_detection_timeline=cached,
        cached_detector_available=True,
    )
    assert report["detection_cache_usage"]["cached_frames_used"] >= 3
    assert report["detection_cache_usage"]["detector_frames_inferred"] == 0
    assert detector.calls == 0
    assert report["detector_inference_performed"] is False


def test_legacy_waiting_queue_items_are_recovered_by_new_workers(monkeypatch):
    state = {"items": {
        "legacy-a": {"status": "waiting_duplicate_scan", "video_id": 10, "enqueued_at": "2026-01-01T00:00:00+00:00"},
        "legacy-b": {"status": "waiting_trimmer_evidence", "video_id": 11, "enqueued_at": "2026-01-01T00:00:01+00:00"},
    }}
    monkeypatch.setattr(ai_analysis_queue, "_state", lambda: state)
    ai_analysis_queue._ACTIVE_KEYS.clear()
    first = ai_analysis_queue._next_job()
    second = ai_analysis_queue._next_job()
    assert {first, second} == {"legacy-a", "legacy-b"}
    ai_analysis_queue._ACTIVE_KEYS.clear()


def test_duplicate_screening_grace_expires_and_cannot_hold_legacy_items_forever(monkeypatch):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(ai_analysis_queue.db, "get", lambda *_args, **_kwargs: {
        "source_meta": {"duplicate_detection": {}}
    })
    recent = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    old_naive = (datetime.now() - timedelta(minutes=5)).isoformat()
    assert ai_analysis_queue._duplicate_scan_pending({
        "enqueued_at": recent, "sources": [{"type": "source_videos", "id": 1}]
    }) is True
    assert ai_analysis_queue._duplicate_scan_pending({
        "enqueued_at": old_naive, "sources": [{"type": "source_videos", "id": 1}]
    }) is False
    assert ai_analysis_queue._duplicate_scan_pending({
        "sources": [{"type": "source_videos", "id": 1}]
    }) is False


def test_transport_cache_requires_versioned_evidence_and_current_source_signature(tmp_path, monkeypatch):
    path = _synthetic_video(tmp_path)
    stat = path.stat()
    item = {"status": "completed", "key": "cache-key"}
    report = {"evidence_contract": "dvp.visual-evidence.v1",
              "size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns,
              "timeline": []}
    monkeypatch.setattr(ai_analysis_queue, "get_item_for_path", lambda _path: item)
    monkeypatch.setattr(ai_analysis_queue, "get_report", lambda _key: report)
    assert traffic_intelligence._shared_ai_analysis_report(path) is report
    report["evidence_contract"] = "legacy-unversioned"
    assert traffic_intelligence._shared_ai_analysis_report(path) is None
