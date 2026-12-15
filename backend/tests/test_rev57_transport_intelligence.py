from __future__ import annotations

import json
import inspect
from pathlib import Path

import pytest

from app.services.transport.measurements import (
    summarize_image_space,
    summarize_image_space_queue,
)
from app.services.transport.road_reference import validate_road_reference


def test_yolox_dynamic_nchw_dimensions_resolve_by_axis():
    from app.services.ai_service import _resolve_yolox_input_shape

    assert _resolve_yolox_input_shape([1, "batch", "height", "width"]) == [1, 3, 416, 416]
    assert _resolve_yolox_input_shape([1, 3, "height", "width"]) == [1, 3, 416, 416]
    assert _resolve_yolox_input_shape([1, 3, 416, 416]) == [1, 3, 416, 416]


def test_yolox_shape_contract_rejects_bad_rank_or_channel():
    from app.services.ai_service import _resolve_yolox_input_shape

    with pytest.raises(ValueError, match="rank-4"):
        _resolve_yolox_input_shape([1, 416, 416])
    with pytest.raises(ValueError, match="Channel"):
        _resolve_yolox_input_shape([1, 1, "height", "width"])
    with pytest.raises(ValueError, match="tidak kompatibel"):
        _resolve_yolox_input_shape([1, 3, 640, 640])


def test_yolox_direct_loader_is_gated_without_explicit_opt_in(monkeypatch):
    from app.services import ai_service

    monkeypatch.delenv("DVP_ALLOW_UNVERIFIED_YOLOX", raising=False)
    monkeypatch.setattr(ai_service, "ensure_pretrained_yolox", lambda **_: (_ for _ in ()).throw(AssertionError("must not download")))
    detector = ai_service.load_pretrained_yolox_detector(use_cuda=False)
    assert detector.available is False


def test_rev1339_uses_rtdetrv4_s_with_yolox_s_fallback_and_public_licenses():
    from app.services import ai_service
    manifest = json.loads((Path(__file__).resolve().parents[2] / "config" / "ai_model_manifest.json").read_text(encoding="utf-8"))
    assert manifest["policy"]["default_detector"] == "libre_rtdetrv4_s_coco_onnx_with_yolox_s_fallback"
    assert manifest["policy"]["login_or_gated_model_required"] is False
    assert manifest["policy"]["no_pytorch_or_torchvision_bootstrap"] is False
    assert manifest["policy"]["pytorch_torchvision_optional_only"] is False
    assert manifest["policy"]["pretrained_runtime_auto_install_on_backend_start"] is True
    assert manifest["policy"]["pretrained_runtime_requires_login"] is False
    assert manifest["policy"]["pretrained_runtime_paid"] is False
    assert manifest["policy"]["onnxruntime_required_for_baseline"] is True
    rtdetr = next(row for row in manifest["components"] if row["id"] == "rtdetrv4_s_coco")
    assert rtdetr["checkpoint_license"] == "Apache-2.0"
    assert rtdetr["requires_login"] is False and rtdetr["requires_api_key"] is False
    entry = next(row for row in manifest["models"] if row["id"] == "nanodet_plus_coco_opencv_dnn")
    assert entry["code_license"] == "Apache-2.0"
    assert entry["checkpoint_license"] == "Apache-2.0 per OpenCV Zoo model manifest"
    assert entry["requires_login"] is False
    assert entry["requires_pytorch"] is False
    assert entry["requires_onnxruntime"] is False
    assert ai_service._allow_unverified_yolox() is False
    yolox = next(row for row in manifest["models"] if row["id"] == "opencv_zoo_yolox_s_coco_opencv_dnn")
    assert yolox["checkpoint_license"] == "Apache-2.0 per OpenCV Zoo object_detection_yolox directory LICENSE"
    assert yolox["requires_login"] is False and yolox["requires_api_key"] is False
    assert yolox["sha256"] == "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063"


def test_image_space_metrics_do_not_fallback_to_full_frame_detections_when_roi_count_is_zero():
    metrics = summarize_image_space(
        [{"active_vehicle_count": 0, "detections": 7, "detection_zone_vehicle_count": 0,
          "line_crossings": 0, "time_occupancy_sample": False}],
        {}, observed_duration_s=10, roi_area_pixels=10000,
        continuity_reliable=True, line_crossing_available=False,
    )
    assert metrics["active_vehicle_count_mean"] == 0
    assert metrics["directional_line_crossings"] is None
    assert metrics["flow_vehicles_per_minute"] is None
    assert metrics["time_occupancy_sampled_pct"] == 0
    assert metrics["physical_speed_kmh"] is None
    assert metrics["physical_queue_length_m"] is None


def test_time_occupancy_uses_detection_zone_not_all_road_roi_detections():
    frames = [
        {"active_vehicle_count": 4, "detection_zone_vehicle_count": 0, "line_crossings": 0},
        {"active_vehicle_count": 2, "detection_zone_vehicle_count": 1, "line_crossings": 0},
        {"active_vehicle_count": 3, "detection_zone_vehicle_count": 0, "line_crossings": 0},
        {"active_vehicle_count": 1, "detection_zone_vehicle_count": 1, "line_crossings": 0},
    ]
    metrics = summarize_image_space(frames, {}, observed_duration_s=3, roi_area_pixels=1000,
                                    continuity_reliable=False, line_crossing_available=False)
    assert metrics["time_occupancy_sampled_pct"] == 50.0
    assert metrics["time_occupancy_status"] == "estimated_from_sampled_detection_zone"


def test_image_space_queue_requires_known_lane_and_confirmed_stopped_tracks():
    rows = [
        {"track_id": 1, "in_road_roi": True, "stopped_status": "confirmed_stopped", "lane_id": 1, "anchor_reference_px": [10, 10]},
        {"track_id": 2, "in_road_roi": True, "stopped_status": "confirmed_stopped", "lane_id": 1, "anchor_reference_px": [20, 10]},
        {"track_id": 3, "in_road_roi": True, "stopped_status": "confirmed_stopped", "lane_id": 1, "anchor_reference_px": [30, 10]},
        {"track_id": 4, "in_road_roi": True, "stopped_status": "confirmed_stopped", "lane_id": None, "anchor_reference_px": [100, 10]},
        {"track_id": 5, "in_road_roi": True, "stopped_status": "moving", "lane_id": 1, "anchor_reference_px": [40, 10]},
    ]
    result = summarize_image_space_queue(rows, min_queue_vehicles=3)
    assert result["available"] is True
    assert result["lane_id"] == 1
    assert result["queued_vehicle_count"] == 3
    assert result["queue_extent_px"] == 20.0
    assert result["queue_length_m"] is None


def test_road_reference_validates_normalized_coordinates_and_scene_identity():
    data = validate_road_reference({
        "node_key": "cam_01", "scene_key": "scene_02",
        "road_polygon_image": [[0.1, 0.2], [0.9, 0.2], [0.9, 0.9], [0.1, 0.9]],
        "detection_zone_polygon": [[0.2, 0.3], [0.8, 0.3], [0.8, 0.8], [0.2, 0.8]],
        "lane_corridors": [{"lane_id": 1, "polygon": [[0.2, 0.3], [0.5, 0.3], [0.5, 0.8], [0.2, 0.8]]}],
        "virtual_counting_line": [[0.2, 0.6], [0.8, 0.6]],
    })
    assert data["node_key"] == "cam_01"
    assert data["scene_key"] == "scene_02"
    assert data["coordinate_space"] == "normalized_image_space_only"
    assert data["lane_corridors"][0]["lane_id"] == 1
    assert data["virtual_counting_line"] == [[0.2, 0.6], [0.8, 0.6]]


def test_road_reference_rejects_out_of_bounds_coordinates():
    with pytest.raises(ValueError, match="0–1"):
        validate_road_reference({"node_key": "cam", "scene_key": "scene1",
                                 "road_polygon_image": [[-0.1, 0], [1, 0], [1, 1]]})


def test_traffic_session_scene_key_is_migrated_and_persisted():
    from app.database import db
    from app.services import traffic_intelligence
    assert any(name == "scene_key" for name, _decl in db._ADDED_COLUMNS["traffic_sessions"])
    signature = inspect.signature(traffic_intelligence.submit_job)
    assert "scene_key" in signature.parameters


def test_batch_and_relevance_paths_do_not_implicitly_bypass_yolox_license_gate():
    root = Path(__file__).resolve().parents[1]
    batch_worker = (root / "app" / "workers" / "batch_worker.py").read_text(encoding="utf-8")
    video_relevance = (root / "app" / "services" / "video_relevance.py").read_text(encoding="utf-8")
    assert "load_pretrained_yolox_detector" not in batch_worker
    assert "load_pretrained_yolox_detector" not in video_relevance
    assert "load_ensemble_detector" in batch_worker
    assert "load_ensemble_detector" in video_relevance


def test_metric_calibration_four_points_are_draft_only_not_metric_approved():
    import cv2
    import numpy as np
    from app.services.transport.calibration import validate_metric_homography

    image = np.asarray([[0, 0], [100, 0], [100, 100], [0, 100]], dtype=np.float64)
    world = image * 0.1
    result = validate_metric_homography(cv2, image, world)
    assert result["valid"] is False
    assert result["homography"] is None
    assert result["validation_mode"] == "insufficient_points_for_independent_validation"


def test_metric_calibration_requires_five_points_and_passes_leave_one_out():
    import cv2
    import numpy as np
    from app.services.transport.calibration import validate_metric_homography

    image = np.asarray([[0, 0], [100, 0], [100, 100], [0, 100], [37, 62]], dtype=np.float64)
    transform = np.asarray([[0.12, 0.01, 3.0], [0.0, 0.15, 2.0], [0.0002, -0.0001, 1.0]], dtype=np.float64)
    world = cv2.perspectiveTransform(image.astype(np.float32).reshape(-1, 1, 2), transform).reshape(-1, 2)
    result = validate_metric_homography(cv2, image, world)
    assert result["valid"] is True
    assert result["validation_mode"] == "leave_one_out_cross_validation"
    assert result["leave_one_out_rmse_m"] <= 1.0
    assert result["homography"] is not None


def test_metric_calibration_rejects_bad_independent_reference_point():
    import cv2
    import numpy as np
    from app.services.transport.calibration import validate_metric_homography

    image = np.asarray([[0, 0], [100, 0], [100, 100], [0, 100], [37, 62]], dtype=np.float64)
    world = image * 0.1
    world[-1] += np.asarray([15.0, -12.0])
    result = validate_metric_homography(cv2, image, world)
    assert result["valid"] is False
    assert result["reason"]
