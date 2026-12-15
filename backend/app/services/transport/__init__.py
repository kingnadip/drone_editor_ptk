from .detector_registry import runtime_status, bootstrap_primary, bootstrap_yolox_evaluation, load_shared_detector
"""Shared visual-only transport intelligence building blocks.

These modules deliberately separate image-space measurements from metric
calibration. They never consume GPS, IMU, RTK, telemetry or external maps.
"""

from .road_reference import (
    validate_road_reference, save_road_reference, get_road_reference,
    list_road_references, delete_road_reference,
)
from .measurements import (
    point_in_polygon, signed_line_side, line_crossing, classify_quality,
    summarize_image_space,
)

__all__ = [
    "validate_road_reference", "save_road_reference", "get_road_reference",
    "list_road_references", "delete_road_reference", "point_in_polygon",
    "runtime_status", "bootstrap_primary", "bootstrap_yolox_evaluation", "load_shared_detector",
    "signed_line_side", "line_crossing", "classify_quality", "summarize_image_space",
]
