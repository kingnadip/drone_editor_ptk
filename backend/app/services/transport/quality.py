"""Per-metric quality reporting; avoids a single misleading aggregate confidence."""
from __future__ import annotations


def build_measurement_quality(*, detection_confidence: float, tracking_continuity: bool,
                              camera_compensation: str, road_reference_valid: bool,
                              calibration_valid: bool, frame_drop_ratio: float = 0.0,
                              roi_confidence: float | None = None) -> dict:
    def pct(value):
        return round(max(0.0, min(1.0, float(value))) * 100.0, 1)
    return {
        "detection": {"confidence_pct": pct(detection_confidence),
                      "status": "valid" if detection_confidence >= 0.5 else "low_confidence"},
        "tracking": {"continuity": bool(tracking_continuity),
                     "status": "valid" if tracking_continuity else "unreliable"},
        "camera_compensation": {"status": camera_compensation},
        "road_roi": {"confidence_pct": pct(roi_confidence) if roi_confidence is not None else None,
                     "status": "valid" if road_reference_valid and (roi_confidence is None or roi_confidence >= 0.7)
                               else "estimated" if road_reference_valid else "unavailable"},
        "metric_calibration": {"status": "valid" if calibration_valid else "unavailable"},
        "frame_observation": {"frame_drop_ratio": round(max(0.0, min(1.0, frame_drop_ratio)), 4),
                              "status": "valid" if frame_drop_ratio <= 0.02 else "low_confidence" if frame_drop_ratio <= 0.1 else "unreliable"},
        "physical_metrics": {"status": "valid" if calibration_valid else "unavailable",
                             "units_allowed": ["km/h", "m", "vehicles/km/lane"] if calibration_valid else []},
    }
