"""Shared visual-only transport pipeline contract and runtime inventory."""
from __future__ import annotations

PIPELINE_VERSION = "visual_transport_v1.1_auto_video_only"

STAGES = [
    "ingest", "timestamp_normalization", "scene_detection", "frame_quality",
    "camera_motion_compensation", "road_roi", "vehicle_detection",
    "adaptive_small_object_inference", "multi_object_tracking", "lane_assignment",
    "counting", "flow", "speed", "density", "occupancy", "queue",
    "congestion", "events", "forecast", "quality_validation", "reporting",
]


def architecture_status(detector: dict | None = None) -> dict:
    """Return implementation state, not merely a list of intended pipeline stages."""
    stages = [
        ("ingest", "implemented", "Local file metadata and video decode"),
        ("timestamp_normalization", "implemented", "Media timestamps/FPS; no GPS/flight telemetry"),
        ("scene_detection", "partial", "Candidate/temporal windows exist; dedicated PySceneDetect integration is not enabled"),
        ("frame_quality", "implemented", "OpenCV sharpness, exposure, blur, freeze and temporal checks"),
        ("camera_motion_compensation", "implemented", "Feature-motion transform with conservative tracker reset"),
        ("autonomous_video_profile", "implemented", "Video-only profile from media metadata; no GPS, telemetry, or operator calibration required"),
        ("road_roi", "fallback", "Optional saved operator reference; otherwise analyze the full frame without inventing a road polygon"),
        ("vehicle_detection", "conditional", "Shared RT-DETRv4-S primary with YOLOX-S fallback when runtime self-test passes"),
        ("adaptive_small_object_inference", "partial", "YOLOX tiled inference; not a separate drone-trained small-object model"),
        ("multi_object_tracking", "implemented", "ByteTrack when available, otherwise IoU association"),
        ("lane_assignment", "conditional", "Optional operator lane corridors or validated homography; unavailable in video-only mode"),
        ("counting", "implemented", "Stable track IDs; totals withheld across uncertain identity resets"),
        ("flow", "conditional", "Optional virtual line; autonomous video-only mode reports temporal motion/count proxies without claiming lane-specific flow"),
        ("speed", "conditional", "Metric km/h requires validated scale/geometry; video-only mode exposes relative pixel motion only"),
        ("density", "implemented", "Image-space proxy; physical units require calibration"),
        ("occupancy", "implemented", "Image-space bbox/ROI occupancy"),
        ("queue", "partial", "Automatic visible queue candidate from tracks; reports image-space extent only; no meters or unseen queue extrapolation"),
        ("congestion", "partial", "Visual estimate; not a calibrated official traffic state"),
        ("events", "partial", "Derived from observed crossings/stops; no independent event-trained model"),
        ("forecast", "conditional", "Linear trend only when >=5 observations span >=60 seconds; no LightGBM model"),
        ("quality_validation", "implemented", "Detection/tracking/calibration and trained shot-quality advisory"),
        ("reporting", "implemented", "Persistent reports, snapshots and session metrics"),
    ]
    return {
        "pipeline_version": PIPELINE_VERSION,
        "principle": "visual_frames_and_media_timestamps_only",
        "forbidden_inputs": ["GPS", "RTK", "IMU", "flight_telemetry", "latitude_longitude", "external_traffic_maps"],
        "stages": [{"name": name, "implementation_state": state, "evidence": evidence} for name, state, evidence in stages],
        "detector": detector or {},
        "autonomy": {"default_mode": "autonomous_video_only", "gps_required": False,
                     "flight_telemetry_required": False, "operator_calibration_required": False,
                     "operator_roi_required": False, "automatic_scene_hint": "metadata_only_unverified"},
        "road_reference": {"coordinate_space": "normalized_image_space_only", "scope": "node_key+scene_key",
                            "operator_defined": "optional_legacy", "automatic_road_segmentation": "not_required_for_whole_frame_fallback",
                            "no_reference_behavior": "analyze_full_frame_without_claiming_road_only_metrics"},
        "tracking": {"baseline": "ByteTrack when Supervision API is available", "fallback": "IoU association",
                     "identity_epoch_reset_on_uncertain_camera_transform": True},
        "sampling": {"mode": "fixed_temporal_sampling_with_existing_resource_caps", "maximum_fps": 15,
                     "full_frame_rate_inference": False, "uncertainty_adaptive_rescheduler": False},
        "streaming": {"youtube_live_rolling_buffer": "not_implemented"},
        "forecast": {"baseline": "linear_trend", "lightgbm_model": "not_trained_or_enabled"},
        "metric_policy": {"image_space": "available_without_physical_calibration",
                          "metric_units": "only_after_validated_scene_calibration",
                          "video_only_queue": "visible_relative_extent_px_only",
                          "forecast": "not_observed_and_requires_sufficient_history"},
    }
