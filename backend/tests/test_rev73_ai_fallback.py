from __future__ import annotations

import cv2
import numpy as np

from app.services import ai_service, ai_analysis_queue, traffic_intelligence


def _synthetic_video(tmp_path):
    path = tmp_path / "rev73_visual_fallback.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (320, 240))
    assert writer.isOpened(), "OpenCV test writer is unavailable"
    for index in range(30):
        frame = np.full((240, 320, 3), 65 + index % 35, dtype=np.uint8)
        cv2.rectangle(frame, (12 + index * 2, 80), (58 + index * 2, 125), (230, 230, 230), -1)
        writer.write(frame)
    writer.release()
    return path


def test_opencv_fallback_is_explicit_and_never_fabricates_detections():
    detector = ai_service.OpenCVVisualFallbackDetector()
    assert detector.available is False
    assert detector.fallback_mode == "motion_quality_only"
    assert detector.detect_regions(np.zeros((100, 100, 3), dtype=np.uint8)) == []


def test_ai_analysis_runs_without_nanodet_and_marks_fallback(tmp_path, monkeypatch):
    path = _synthetic_video(tmp_path)
    detector = ai_service.OpenCVVisualFallbackDetector()
    monkeypatch.setattr(ai_analysis_queue, "_load_detector", lambda: detector)
    report = ai_analysis_queue._analyze({
        "key": ai_analysis_queue._key(path), "path": str(path),
        "filename": path.name, "sources": [],
    })
    assert report["analysis_mode"] == "motion_quality_only"
    assert report["detector_available"] is False
    assert report["detector_inference_performed"] is False
    assert report["sampled_frames"] > 0
    assert report["tracking_analysis"]["vehicle_count_unique"] is None
    assert "MODE FALLBACK" in report["quality_note"]


def test_transport_analysis_runs_without_nanodet_and_withholds_vehicle_metrics(tmp_path):
    path = _synthetic_video(tmp_path)
    report = traffic_intelligence.analyze_video(
        path, ai_service.OpenCVVisualFallbackDetector(), sample_fps=1.0
    )
    assert report["status"] == "completed"
    assert report["analysis_mode"] == "motion_quality_only"
    assert report["detector_available"] is False
    assert report["detector_inference_performed"] is False
    assert report["sampled_frames"] > 0
    assert report["vehicle_count_unique"] is None
    assert any("Detektor neural belum tersedia" in warning for warning in report["warnings"])


def test_traffic_detector_loader_returns_fallback_without_waiting(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_service, "load_primary_detector", lambda **kwargs: ai_service.Detector())
    monkeypatch.setattr(ai_service, "start_detector_bootstrap", lambda **kwargs: {"state": "downloading"})
    detector = ai_service.load_traffic_detector(video_path=None, wait_timeout=999)
    assert isinstance(detector, ai_service.OpenCVVisualFallbackDetector)
    assert detector.fallback_mode == "motion_quality_only"


def test_ai_and_transport_health_routes_are_registered():
    from app.main import app
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/api/analysis/health" in paths
    assert "/api/analysis/worker/start" in paths
    assert "/api/analysis/queue" in paths
    assert "/api/intelligence/health" in paths
    assert "/api/intelligence/traffic/analyze" in paths


def test_frontend_does_not_block_transport_analysis_on_detector_readiness():
    source = (
        __import__("pathlib").Path(__file__).resolve().parents[2]
        / "frontend" / "src" / "trimmer" / "pages" / "Intelligence.jsx"
    ).read_text(encoding="utf-8")
    assert "if (!detectorRuntime?.ready) throw new Error" not in source
    assert 'disabled={analysisBusy || !Number(videoId) || !nodeKey.trim()}' in source
    assert "motion/quality-only" in source
