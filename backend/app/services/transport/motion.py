"""Camera-motion helpers for visual-only footage; no external telemetry is read."""
from __future__ import annotations

import numpy as np


def stationary_identity_if_supported(cv2, previous_gray, current_gray,
                                     *, max_median_difference: float = 0.75,
                                     max_median_flow_px: float = 0.65):
    """Return identity CMC only when image evidence supports a static frame pair.

    This avoids resetting ByteTrack on a fixed camera with low-texture frames.
    A visually ambiguous pair remains rejected rather than being assumed static.
    """
    if previous_gray is None or current_gray is None or previous_gray.shape != current_gray.shape:
        return None
    try:
        prev = previous_gray.astype(np.float32)
        curr = current_gray.astype(np.float32)
        median_diff = float(np.median(np.abs(curr - prev)))
        points = cv2.goodFeaturesToTrack(previous_gray, maxCorners=100, qualityLevel=0.01,
                                         minDistance=8, blockSize=7)
        median_flow = None
        if points is not None and len(points) >= 8:
            next_points, status, _ = cv2.calcOpticalFlowPyrLK(previous_gray, current_gray, points, None)
            if next_points is not None and status is not None:
                valid = status.reshape(-1) == 1
                if int(valid.sum()) >= 6:
                    flow = np.linalg.norm(next_points.reshape(-1, 2)[valid] - points.reshape(-1, 2)[valid], axis=1)
                    median_flow = float(np.median(flow)) if len(flow) else None
        if median_diff <= max_median_difference and (median_flow is None or median_flow <= max_median_flow_px):
            return np.eye(3, dtype=np.float64), {
                "status": "static_identity", "inliers": int(len(points)) if points is not None else 0,
                "inlier_ratio": 1.0, "median_frame_difference": round(median_diff, 4),
                "median_flow_px": round(median_flow, 4) if median_flow is not None else None,
                "confidence": "moderate_low_texture_static_evidence",
            }
    except Exception:
        return None
    return None
