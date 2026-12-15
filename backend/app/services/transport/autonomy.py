"""Automatic video-only scene profile for drone/YouTube footage.

This module deliberately does not infer GPS, metric scale, lane geometry, or camera
calibration. It creates conservative visual metadata and safe defaults when no
operator reference is supplied.
"""
from __future__ import annotations

import re
from typing import Any

SCENE_KEYWORDS = {
    "pelabuhan": ("pelabuhan", "port", "harbor", "dermaga", "ferry", "kapal"),
    "terminal": ("terminal", "bus station", "terminal bus"),
    "stasiun": ("stasiun", "station", "kereta", "railway"),
    "gerbang_tol": ("gerbang tol", "toll gate", "toll plaza"),
    "jalan_tol": ("jalan tol", "highway", "motorway", "tol"),
    "jalan_arteri": ("jalan arteri", "arterial", "urban road", "traffic"),
    "rest_area": ("rest area", "service area", "lay-by"),
}

def infer_scene_hint(title: str = "", description: str = "", template_code: str = "") -> dict:
    """Metadata is a weak hint only; visual evidence remains authoritative."""
    text = " ".join((str(title or ""), str(description or ""), str(template_code or ""))).lower()
    matches = []
    for scene, words in SCENE_KEYWORDS.items():
        if any(re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", text) for word in words):
            matches.append(scene)
    return {
        "scene_candidates": matches,
        "scene_hint": matches[0] if len(matches) == 1 else None,
        "scene_hint_source": "youtube_metadata_unverified" if matches else "unknown",
        "scene_hint_is_ground_truth": False,
    }

def build_video_only_profile(*, width: int, height: int, fps: float, duration_s: float,
                             title: str = "", description: str = "",
                             calibration_present: bool = False,
                             road_reference_present: bool = False) -> dict[str, Any]:
    """Describe what can be computed without flight telemetry or operator calibration."""
    w, h = max(0, int(width)), max(0, int(height))
    fps_value = max(0.0, float(fps or 0))
    duration = max(0.0, float(duration_s or 0))
    profile = infer_scene_hint(title, description)
    return {
        "mode": "autonomous_video_only",
        "input": "video_frames_and_media_timestamps",
        "gps_required": False,
        "flight_telemetry_required": False,
        "operator_calibration_required": False,
        "operator_roi_required": False,
        "frame": {"width": w, "height": h, "fps": round(fps_value, 3),
                  "duration_s": round(duration, 3)},
        **profile,
        "geometry": {
            "road_roi_mode": "operator_reference" if road_reference_present else "whole_frame_fallback",
            "metric_calibration_mode": "validated_operator_calibration" if calibration_present else "unavailable",
            "image_space_metrics_available": True,
            "metric_speed_available": bool(calibration_present),
            "metric_queue_length_available": bool(calibration_present),
            "gps_coordinates_available": False,
            "lane_assignment": "reference_dependent" if road_reference_present else "unavailable",
        },
        "automatic_outputs": [
            "object_detection", "temporal_tracking", "visible_object_count",
            "image_space_occupancy", "relative_motion", "relative_queue_candidate",
            "frame_quality", "scene_change_candidates",
        ],
        "not_claimed_without_reference": [
            "gps_location", "meters", "km_per_hour", "absolute_lane_identity",
            "full_queue_length_outside_visible_frame",
        ],
        "safety": "Automatic processing does not imply guaranteed correctness; uncertain visual evidence must remain flagged.",
    }
