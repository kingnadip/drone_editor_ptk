from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services import duplicate_scan_queue as queue
from app.services import pretrained_visual_suite as visual_suite
from app.services import video_fingerprint


def _isolate_queue(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(queue, "QUEUE_PATH", tmp_path / "queue.json")
    monkeypatch.setattr(queue, "REPORTS_PATH", tmp_path / "reports.json")
    monkeypatch.setattr(queue, "MAX_ATTEMPTS", 4)


def test_duplicate_scan_queue_discovers_and_completes_video(monkeypatch, tmp_path):
    _isolate_queue(monkeypatch, tmp_path)
    video = tmp_path / "sample.mp4"
    video.write_bytes(b"test video bytes")
    monkeypatch.setattr(queue.db, "query", lambda *_args, **_kwargs: [
        {"id": 125, "path": str(video), "filename": "sample.mp4"}
    ])
    summary = queue.enqueue_library(library_limit=10)
    assert summary == {"discovered": 1, "queued": 1, "skipped": 0, "unavailable": 0}
    assert queue.queue_status()["counts"]["queued"] == 1

    monkeypatch.setattr(queue, "_process_video", lambda _video_id: None)
    result = queue.process_one(125)
    assert result["status"] == "completed"
    assert queue.queue_status()["counts"]["completed"] == 1


def test_duplicate_scan_queue_retry_backoff_and_manual_retry(monkeypatch, tmp_path):
    _isolate_queue(monkeypatch, tmp_path)
    video = tmp_path / "retry.mp4"
    video.write_bytes(b"retry test")
    row = {"id": 126, "path": str(video), "filename": "retry.mp4"}
    monkeypatch.setattr(queue.db, "query", lambda *_args, **_kwargs: [row])
    monkeypatch.setattr(queue.db, "get", lambda *_args, **_kwargs: row)
    queue.enqueue_library(library_limit=10)

    def fail(_video_id):
        raise OSError("simulated locked file")

    monkeypatch.setattr(queue, "_process_video", fail)
    with pytest.raises(OSError):
        queue.process_one(126)
    failed_attempt = queue.get_video_status(126)
    assert failed_attempt["status"] == "retry_wait"
    assert failed_attempt["attempt_count"] == 1
    assert failed_attempt["last_error"].startswith("OSError:")

    retried = queue.retry_video(126)
    assert retried["status"] == "queued"
    assert retried["manual_retry"] is True
    assert retried["attempt_count"] == 0


def test_short_excerpt_matches_longer_fingerprint_without_auto_deletion():
    hashes = [f"{value:016x}" for value in range(1, 13)]
    long_video = {"hashes": hashes, "duration_s": 120}
    short_excerpt = {"hashes": hashes[4:9], "duration_s": 10}
    result = video_fingerprint.compare_fingerprints(short_excerpt, long_video)
    assert result["candidate"] is True
    assert result["match_ratio"] == 1.0
    assert result["auto_deduplicate"] is False


def test_healthy_cpu_runtime_is_not_reinstalled_and_cuda_channel_is_not_attempted(monkeypatch):
    calls = []
    healthy_cpu = {
        "ok": True,
        "cuda_available": False,
        "device": "cpu",
        "torch": "2.15.0+cpu",
        "torchvision": "0.29.2+cpu",
    }
    monkeypatch.setattr(visual_suite, "_runtime_diagnostics", lambda **_kwargs: dict(healthy_cpu))
    monkeypatch.setattr(visual_suite, "_cuda_channel_candidates", lambda: ["cu132"])

    def fake_install(index_name, **_kwargs):
        calls.append(index_name)
        raise RuntimeError("unexpected install")

    monkeypatch.setattr(visual_suite, "_install_runtime", fake_install)
    visual_suite._install_best_runtime()
    # A healthy runtime is reused; the Rev60 installer does not guess CUDA wheels.
    assert calls == []


def test_monitoring_recognition_queue_persists_per_video_without_guessing_timezone(monkeypatch, tmp_path):
    from app.services import monitoring_recognition_queue as recognition_queue

    monkeypatch.setattr(recognition_queue, "QUEUE_PATH", tmp_path / "recognition-queue.json")
    monkeypatch.setattr(recognition_queue, "BASE_DIR", tmp_path)
    row = {
        "id": 127,
        "filename": "rest-area-km-57.mp4",
        "location_name": "Rest Area KM 57",
        "event_date": None,
        "event_time": None,
        "traffic_condition": None,
        "source_meta": {
            "original_youtube_title": "REST AREA KM 57 | 08:45 | SELASA, 24 NOVEMBER 2026 | PADAT",
            "channel_title": "Kanal Pantauan",
            "description": "Pantauan arus kendaraan di rest area.",
        },
    }
    saved = {}
    monkeypatch.setattr(recognition_queue.db, "get", lambda *_args, **_kwargs: dict(row))
    monkeypatch.setattr(recognition_queue.db, "query", lambda *_args, **_kwargs: [{"id": 127}])
    monkeypatch.setattr(recognition_queue.db, "update", lambda _table, _id, fields: saved.update(fields))

    summary = recognition_queue.enqueue_library(library_limit=10)
    assert summary["queued"] == 1
    recognition_queue.process_one(127)
    persisted = saved["source_meta_json"]
    assert persisted["monitoring_recognition"]["canonical_title"]
    # Missing timezone does not invalidate an explicit weekday/date and clock.
    assert persisted["monitoring_recognition"]["recognition_status"] == "identified"
    assert persisted["monitoring_recognition"]["timezone"] is None
    assert recognition_queue.get_video_status(127)["status"] == "completed"


def test_monitoring_recognition_queue_retry_resets_failed_job(monkeypatch, tmp_path):
    from app.services import monitoring_recognition_queue as recognition_queue

    monkeypatch.setattr(recognition_queue, "QUEUE_PATH", tmp_path / "recognition-queue.json")
    row = {"id": 128, "filename": "retry.mp4", "source_meta": {"original_youtube_title": "Judul pantauan"}}
    monkeypatch.setattr(recognition_queue.db, "get", lambda *_args, **_kwargs: dict(row))
    monkeypatch.setattr(recognition_queue.db, "query", lambda *_args, **_kwargs: [{"id": 128}])
    recognition_queue.enqueue_library()

    def fail(_video_id, _signature):
        raise OSError("temporary metadata store failure")

    monkeypatch.setattr(recognition_queue, "_process_video", fail)
    with pytest.raises(OSError):
        recognition_queue.process_one(128)
    assert recognition_queue.get_video_status(128)["status"] == "retry_wait"
    retried = recognition_queue.retry_video(128)
    assert retried["status"] == "queued"
    assert retried["manual_retry"] is True


def test_downloader_manifest_keeps_original_youtube_metadata(tmp_path):
    from app.downloader.manifest import read_manifest, record_video

    video = tmp_path / "standardized_local_name.mp4"
    video.write_bytes(b"downloaded media")
    record_video(video, {
        "original_youtube_title": "REST AREA KM 57 | 08:45 WIB | PADAT",
        "channel_title": "Kanal Pantauan",
        "description": "Deskripsi video asli dari YouTube.",
        "source_url": "https://www.youtube.com/watch?v=abc123",
        "timezone": "WIB",
    })
    item = read_manifest(tmp_path)[video.name]
    assert item["original_youtube_title"].startswith("REST AREA KM 57")
    assert item["channel_title"] == "Kanal Pantauan"
    assert item["description"] == "Deskripsi video asli dari YouTube."
    assert item["source_url"].endswith("abc123")


def test_event_duplicate_requires_exact_node_clock_and_calendar_day():
    left = {"event_identity": {"complete": True, "node_normalized": "rest area km 57",
                               "event_date": "2026-11-24", "event_time": "08:45", "timezone": "WIB"}}
    same = {"event_identity": dict(left["event_identity"])}
    different_time = {"event_identity": {**left["event_identity"], "event_time": "08:46"}}
    different_day = {"event_identity": {**left["event_identity"], "event_date": "2026-11-25"}}
    different_node = {"event_identity": {**left["event_identity"], "node_normalized": "gerbang tol"}}
    assert queue._compare_event_identity(left, same)["match"] is True
    assert queue._compare_event_identity(left, same)["match_percent"] == 100
    timezone_difference = {"event_identity": {**left["event_identity"], "timezone": "WITA"}}
    assert queue._compare_event_identity(left, timezone_difference)["match"] is True
    assert queue._compare_event_identity(left, different_time)["match"] is False
    assert queue._compare_event_identity(left, different_day)["match"] is False
    assert queue._compare_event_identity(left, different_node)["match"] is False


def test_event_duplicate_requires_explicit_minutes():
    assert queue._normalise_clock("08:45 WIB") == "08:45"
    assert queue._normalise_clock("08.45") == "08:45"
    assert queue._normalise_clock("08 WIB") is None


def test_yolox_raw_head_output_is_decoded_once_with_grid_and_stride():
    import cv2
    import numpy as np
    from app.services.ai_service import YoloOnnxDetector

    class FakeNet:
        def setInput(self, _blob):
            pass
        def forward(self):
            output = np.zeros((1, 3549, 85), dtype=np.float32)
            output[0, 0, 4] = 0.9
            output[0, 0, 5 + 2] = 0.9  # COCO car class
            output[0, 0, 0:4] = [0.5, 0.5, 0.0, 0.0]
            return output

    detector = YoloOnnxDetector.__new__(YoloOnnxDetector)
    detector.cv2 = cv2
    detector.model_family = "yolox"
    detector.size = 416
    detector.conf = 0.1
    detector.ort_session = None
    detector.net = FakeNet()
    detector.slice_small_objects = False
    boxes, scores, classes = detector._predict_patch(np.zeros((416, 416, 3), dtype=np.uint8))
    assert len(boxes) == 1
    assert int(classes[0]) == 2
    assert float(scores[0]) == pytest.approx(0.81, abs=1e-4)
    assert boxes[0].tolist() == pytest.approx([0.0, 0.0, 8.0, 8.0], abs=1e-4)


def test_yolox_uses_official_bgr_0_255_preprocessing():
    import cv2
    import numpy as np
    from app.services.ai_service import YoloOnnxDetector

    class CaptureNet:
        def setInput(self, blob):
            self.blob = blob.copy()
        def forward(self):
            return np.zeros((1, 3549, 85), dtype=np.float32)

    detector = YoloOnnxDetector.__new__(YoloOnnxDetector)
    detector.cv2 = cv2
    detector.model_family = "yolox"
    detector.size = 416
    detector.conf = 0.12
    detector.ort_session = None
    detector.net = CaptureNet()
    detector.slice_small_objects = False
    frame = np.zeros((416, 416, 3), dtype=np.uint8)
    frame[:, :, 0] = 17  # B
    frame[:, :, 1] = 91  # G
    frame[:, :, 2] = 203 # R
    detector._predict_patch(frame)
    blob = detector.net.blob
    assert blob.shape == (1, 3, 416, 416)
    assert blob[0, :, 100, 100].tolist() == [17.0, 91.0, 203.0]
