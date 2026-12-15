"""Deterministic image-space measurement helpers with explicit quality labels."""
from __future__ import annotations

import math
from typing import Any


def point_in_polygon(point: list[float] | tuple[float, float], polygon: list[list[float]]) -> bool:
    if len(polygon) < 3:
        return False
    x, y = float(point[0]), float(point[1])
    inside = False
    j = len(polygon) - 1
    for i, vertex in enumerate(polygon):
        xi, yi = float(vertex[0]), float(vertex[1])
        xj, yj = float(polygon[j][0]), float(polygon[j][1])
        intersects = ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi)
        if intersects:
            inside = not inside
        j = i
    return inside


def signed_line_side(point: list[float] | tuple[float, float], line: list[list[float]]) -> float:
    if len(line) != 2:
        raise ValueError("Garis harus berisi dua titik.")
    (x1, y1), (x2, y2) = line
    x, y = point
    return (float(x2) - float(x1)) * (float(y) - float(y1)) - (float(y2) - float(y1)) * (float(x) - float(x1))


def line_crossing(previous: list[float], current: list[float], line: list[list[float]], epsilon: float = 1e-6) -> int:
    """Return +1/-1 for a true side crossing, else 0. Uses segment side change."""
    before = signed_line_side(previous, line)
    after = signed_line_side(current, line)
    if before < -epsilon and after >= -epsilon:
        return 1
    if before > epsilon and after <= epsilon:
        return -1
    return 0


def classify_quality(*, detected: bool, tracked: bool, camera_stable: bool,
                     calibrated: bool, roi_valid: bool, observations: int = 0) -> dict[str, str]:
    detection = "valid" if detected else "unavailable"
    tracking = "valid" if tracked and observations >= 2 else ("low_confidence" if tracked else "unavailable")
    camera = "valid" if camera_stable else "unreliable"
    roi = "valid" if roi_valid else "estimated"
    physical = "valid" if calibrated and camera_stable else "unavailable"
    return {
        "detection": detection,
        "tracking": tracking,
        "camera_compensation": camera,
        "road_roi": roi,
        "pixel_displacement": "valid" if tracked and observations >= 2 and camera_stable else "low_confidence",
        "metric_speed": physical,
        "metric_density": physical,
        "metric_queue_length": physical,
    }


def summarize_image_space(frame_summaries: list[dict[str, Any]], tracks: dict[int, list[dict]],
                          *, observed_duration_s: float, roi_area_pixels: float | None,
                          continuity_reliable: bool, line_crossing_available: bool = True) -> dict:
    counts = [int(row.get("active_vehicle_count") if row.get("active_vehicle_count") is not None
                    else (row.get("detections") or 0)) for row in frame_summaries]
    coverage = [float(row["visual_road_coverage_pct"]) for row in frame_summaries
                if row.get("visual_road_coverage_pct") is not None]
    time_occ = [1 if bool(row.get("time_occupancy_sample",
                                  int(row.get("detection_zone_vehicle_count") or 0) > 0)) else 0
                for row in frame_summaries]
    unique = len([track for track, history in tracks.items() if len(history) >= 2]) if continuity_reliable else None
    total_crossings = sum(int(row.get("line_crossings") or 0) for row in frame_summaries)
    duration = max(float(observed_duration_s), 1e-6)
    pixel_speeds = [float(obs["speed_px_s"]) for history in tracks.values() for obs in history
                    if obs.get("speed_px_s") is not None and math.isfinite(float(obs["speed_px_s"]))]
    stopped_counts = [int(row.get("confirmed_stopped_vehicles") or 0) for row in frame_summaries]
    active_mean = sum(counts) / max(1, len(counts))
    occupancy_mean = sum(time_occ) / max(1, len(time_occ)) * 100.0
    bbox_coverage_mean = sum(coverage) / max(1, len(coverage)) if coverage else None
    density = (active_mean / (float(roi_area_pixels) / 1000.0)
               if roi_area_pixels and roi_area_pixels > 0 else None)
    stopped_ratio = (sum(stopped_counts) / max(1, sum(counts))) if sum(counts) else 0.0
    if not counts:
        condition, condition_status = "Tidak Teridentifikasi", "unavailable"
    elif active_mean >= 10 and (occupancy_mean >= 70 or stopped_ratio >= 0.45):
        condition, condition_status = "Macet berat", "estimated"
    elif active_mean >= 7 and (occupancy_mean >= 50 or stopped_ratio >= 0.30):
        condition, condition_status = "Macet", "estimated"
    elif active_mean >= 4 or occupancy_mean >= 25:
        condition, condition_status = "Padat", "estimated"
    elif active_mean >= 1:
        condition, condition_status = "Ramai", "estimated"
    else:
        condition, condition_status = "Lancar", "low_confidence"
    return {
        "measurement_mode": "image_space_visual_only",
        "active_vehicle_count_mean": round(active_mean, 2),
        "active_vehicle_count_max": max(counts) if counts else 0,
        "unique_track_count": unique,
        "unique_track_count_status": "valid" if unique is not None else "unreliable",
        "directional_line_crossings": total_crossings if line_crossing_available else None,
        "flow_vehicles_per_minute": round(total_crossings / duration * 60.0, 3) if line_crossing_available else None,
        "flow_vehicles_per_hour_estimate": round(total_crossings / duration * 3600.0, 2) if line_crossing_available else None,
        "flow_status": "estimated_from_observed_virtual_line_crossings" if line_crossing_available else "unavailable_no_virtual_counting_line",
        "flow_basis": "observed_crossings_extrapolated_by_observation_duration; hourly figure is a rate projection, not a full-hour observed count",
        "median_relative_speed_px_s": round(sorted(pixel_speeds)[len(pixel_speeds)//2], 3) if pixel_speeds else None,
        "relative_speed_unit": "px/s; not km/h",
        "relative_density_vehicles_per_1000_pixels": round(density, 5) if density is not None else None,
        "time_occupancy_sampled_pct": round(occupancy_mean, 2),
        "time_occupancy_status": "estimated_from_sampled_detection_zone",
        "time_occupancy_definition": "persentase sampel media yang detection zone terisi setidaknya satu kendaraan; bukan time occupancy kontinu beresolusi frame",
        "visual_road_coverage_mean_pct": round(bbox_coverage_mean, 2) if bbox_coverage_mean is not None else None,
        "visual_road_coverage_definition": "rasio luas bounding-box kendaraan terhadap road ROI; bukan pixel mask occupancy",
        "mean_confirmed_stopped_vehicle_count": round(sum(stopped_counts) / max(1, len(stopped_counts)), 2),
        "congestion_visual_estimate": {"value": condition, "quality_status": condition_status,
                                        "method": "transparent_image_space_heuristic",
                                        "basis": "jumlah aktif, okupansi sampel, dan rasio kendaraan berhenti; bukan klasifikasi terkalibrasi"},
        "physical_speed_kmh": None,
        "physical_density_vehicles_per_km_lane": None,
        "physical_queue_length_m": None,
        "physical_metric_status": "unavailable_without_valid_scene_calibration",
    }


def summarize_image_space_queue(rows: list[dict[str, Any]], *, min_queue_vehicles: int = 3) -> dict:
    """Estimate only visible queue span in stabilized image pixels, grouped by known lane.

    A lane polygon is required. Unknown-lane stopped vehicles are intentionally not
    grouped together because doing so can merge independent lanes into one false queue.
    """
    stopped = [row for row in rows if row.get("in_road_roi")
               and row.get("stopped_status") == "confirmed_stopped"
               and row.get("anchor_reference_px") is not None
               and row.get("lane_id") is not None]
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in stopped:
        try:
            grouped.setdefault(int(row["lane_id"]), []).append(row)
        except (TypeError, ValueError):
            continue
    lanes = []
    for lane_id, vehicles in sorted(grouped.items()):
        if len(vehicles) < max(2, int(min_queue_vehicles)):
            continue
        import numpy as np
        points = np.asarray([row["anchor_reference_px"] for row in vehicles], dtype=np.float64)
        if points.ndim != 2 or points.shape[1] != 2 or not np.isfinite(points).all():
            continue
        centered = points - points.mean(axis=0)
        try:
            _, _, vt = np.linalg.svd(centered, full_matrices=False)
            axis = vt[0]
        except Exception:
            continue
        projection = centered @ axis
        extent = float(projection.max() - projection.min()) if len(projection) else 0.0
        lanes.append({"lane_id": lane_id, "queued_vehicle_count": len(vehicles),
                      "queue_extent_px": round(max(0.0, extent), 2),
                      "track_ids": sorted(int(row.get("track_id") or 0) for row in vehicles)})
    if not lanes:
        return {"available": False, "measurement_mode": "image_space_only", "queue_length_m": None,
                "queue_extent_px": None, "queued_vehicle_count": len(stopped), "lane_results": [],
                "quality_status": "unavailable", "reason": "Belum cukup kendaraan berhenti terkonfirmasi pada lajur yang terdefinisi."}
    best = max(lanes, key=lambda lane: (lane["queue_extent_px"], lane["queued_vehicle_count"]))
    return {"available": True, "measurement_mode": "image_space_only", "queue_length_m": None,
            "queue_extent_px": best["queue_extent_px"], "queued_vehicle_count": best["queued_vehicle_count"],
            "lane_id": best["lane_id"], "lane_results": lanes,
            "quality_status": "estimated", "unit": "pixels_in_camera_compensated_reference_frame",
            "note": "Hanya rentang kendaraan berhenti yang terlihat; bukan meter dan bukan panjang antrean di luar frame."}
