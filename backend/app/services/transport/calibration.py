"""Conservative planar metric calibration validation.

Four correspondences can fit a homography exactly, so they are accepted as a
saved draft but never authorize physical traffic metrics. A metric calibration
requires independent leave-one-out checks and a bounded residual.
"""
from __future__ import annotations

from typing import Any

import numpy as np

MIN_REFERENCE_POINTS = 5
MAX_LOO_RMSE_M = 1.0
MIN_INLIER_RATIO = 0.80
RANSAC_REPROJECTION_THRESHOLD_M = 1.0


def validate_metric_homography(cv2_module: Any, image_points_px, world_points_m) -> dict:
    image_points = np.asarray(image_points_px, dtype=np.float64)
    world_points = np.asarray(world_points_m, dtype=np.float64)
    base = {
        "valid": False,
        "homography": None,
        "validation_mode": "invalid_input",
        "leave_one_out_rmse_m": None,
        "quality": 0.0,
        "inlier_ratio": 0.0,
        "min_reference_points": MIN_REFERENCE_POINTS,
        "max_loo_rmse_m": MAX_LOO_RMSE_M,
        "reason": None,
    }
    if image_points.ndim != 2 or image_points.shape[1:] != (2,) or world_points.shape != image_points.shape:
        return {**base, "reason": "image_points/world_points_m harus memiliki bentuk Nx2 yang sama."}
    if len(image_points) < 4 or not np.isfinite(image_points).all() or not np.isfinite(world_points).all():
        return {**base, "reason": "Minimal empat pasangan finite diperlukan untuk menyimpan kandidat kalibrasi."}
    if np.linalg.matrix_rank(image_points - image_points.mean(axis=0)) < 2:
        return {**base, "reason": "Titik gambar kolinear atau tidak menyebar pada bidang."}
    if np.linalg.matrix_rank(world_points - world_points.mean(axis=0)) < 2:
        return {**base, "reason": "Titik bidang lokal kolinear atau tidak menyebar."}

    candidate, inlier_mask = cv2_module.findHomography(
        image_points.astype(np.float32), world_points.astype(np.float32),
        cv2_module.RANSAC, RANSAC_REPROJECTION_THRESHOLD_M,
    )
    if candidate is None:
        return {**base, "validation_mode": "homography_fit_failed", "reason": "Homography RANSAC gagal."}
    inlier_ratio = (float(np.asarray(inlier_mask).reshape(-1).mean())
                    if inlier_mask is not None and len(inlier_mask) else 0.0)
    base["inlier_ratio"] = round(inlier_ratio, 5)
    if len(image_points) < MIN_REFERENCE_POINTS:
        return {**base, "validation_mode": "insufficient_points_for_independent_validation",
                "reason": "Empat titik hanya cukup untuk fit matematis; minimal lima titik diperlukan untuk leave-one-out validation."}

    errors = []
    for held_out in range(len(image_points)):
        keep = [idx for idx in range(len(image_points)) if idx != held_out]
        loo_h, _ = cv2_module.findHomography(
            image_points[keep].astype(np.float32), world_points[keep].astype(np.float32), 0,
        )
        if loo_h is None:
            errors = []
            break
        source = image_points[held_out:held_out + 1].astype(np.float32).reshape(-1, 1, 2)
        predicted = cv2_module.perspectiveTransform(source, loo_h).reshape(-1, 2)[0]
        errors.append(float(np.linalg.norm(predicted - world_points[held_out])))
    if len(errors) != len(image_points):
        return {**base, "validation_mode": "leave_one_out_failed",
                "reason": "Leave-one-out homography tidak dapat dihitung untuk semua titik."}

    rmse = float(np.sqrt(np.mean(np.square(errors))))
    quality = max(0.0, min(1.0, float(np.exp(-rmse / MAX_LOO_RMSE_M))))
    result = {**base, "validation_mode": "leave_one_out_cross_validation",
              "leave_one_out_rmse_m": round(rmse, 6), "quality": round(quality, 6)}
    if inlier_ratio < MIN_INLIER_RATIO:
        return {**result, "reason": f"Rasio inlier RANSAC {inlier_ratio:.3f} di bawah {MIN_INLIER_RATIO:.2f}."}
    if rmse > MAX_LOO_RMSE_M:
        return {**result, "reason": f"RMSE validasi {rmse:.3f} m melebihi batas {MAX_LOO_RMSE_M:.2f} m."}
    return {**result, "valid": True, "homography": candidate.astype(float), "reason": None}
