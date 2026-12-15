"""Lighting-aware frame assessment and conservative detection preprocessing.

This is deterministic OpenCV preprocessing, not a neural low-light restoration model.
It never overwrites source frames or source video. Detection boxes remain in the
original frame coordinate system.
"""
from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np


def assess_frame(frame_bgr: np.ndarray) -> dict[str, Any]:
    if frame_bgr is None or not getattr(frame_bgr, "size", 0):
        return {"condition": "unreadable", "usable_for_detection": False,
                "mean_luma": None, "p10_luma": None, "p90_luma": None,
                "contrast": None, "clipped_dark_fraction": None,
                "clipped_high_fraction": None}
    h, w = frame_bgr.shape[:2]
    scale = min(1.0, 640.0 / max(h, w, 1))
    sample = cv2.resize(frame_bgr, (max(1, int(w * scale)), max(1, int(h * scale))),
                        interpolation=cv2.INTER_AREA) if scale < 1 else frame_bgr
    gray = cv2.cvtColor(sample, cv2.COLOR_BGR2GRAY)
    mean = float(np.mean(gray))
    p10, p90 = (float(x) for x in np.percentile(gray, [10, 90]))
    contrast = float(np.std(gray))
    dark = float(np.mean(gray <= 8))
    high = float(np.mean(gray >= 247))
    if mean < 24 or p10 < 5:
        condition = "night_very_dark"
    elif mean < 52:
        condition = "night_dark"
    elif mean < 82:
        condition = "dusk_or_low_light"
    elif high > 0.16 and mean > 175:
        condition = "overexposed_or_glare"
    elif contrast < 22 and mean > 65:
        condition = "low_contrast_or_haze"
    elif mean < 112:
        condition = "overcast_or_shaded"
    else:
        condition = "daylight"
    p99 = float(np.percentile(gray,99))
    sparse_detail = bool(p99-p10 >= 22 and np.mean(gray >= 18) >= .005)
    usable = not (mean < 10 or (p90 - p10) < 5) or sparse_detail
    return {
        "condition": condition,
        "sparse_low_light_detail": sparse_detail,
        "usable_for_detection": bool(usable),
        "mean_luma": round(mean, 2),
        "p10_luma": round(p10, 2),
        "p90_luma": round(p90, 2),
        "contrast": round(contrast, 2),
        "clipped_dark_fraction": round(dark, 4),
        "clipped_high_fraction": round(high, 4),
    }


def enhance_for_detection(frame_bgr: np.ndarray) -> tuple[np.ndarray, dict[str, Any]]:
    """Apply restrained gamma/CLAHE only to the detector's working copy."""
    assessment = assess_frame(frame_bgr)
    if frame_bgr is None or not getattr(frame_bgr, "size", 0):
        return frame_bgr, {**assessment, "preprocess": "none"}
    mean = float(assessment.get("mean_luma") or 0.0)
    condition = assessment.get("condition")
    if condition in {"night_very_dark", "night_dark", "dusk_or_low_light", "overcast_or_shaded"}:
        # A gamma LUT lifts shadow detail without changing source media. CLAHE is
        # applied to luminance only to limit color shifts and avoid over-amplifying noise.
        normalized = max(0.015, min(1.0, mean / 255.0))
        target = 0.34 if condition == "night_very_dark" else 0.40
        gamma = max(0.55, min(0.92, math.log(target) / math.log(normalized)))
        lut = np.clip((np.arange(256, dtype=np.float32) / 255.0) ** gamma * 255.0, 0, 255).astype(np.uint8)
        lifted = cv2.LUT(frame_bgr, lut)
        lab = cv2.cvtColor(lifted, cv2.COLOR_BGR2LAB)
        l_channel, a_channel, b_channel = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=2.0 if mean < 52 else 1.6, tileGridSize=(8, 8))
        l_channel = clahe.apply(l_channel)
        enhanced = cv2.cvtColor(cv2.merge((l_channel, a_channel, b_channel)), cv2.COLOR_LAB2BGR)
        return enhanced, {**assessment, "preprocess": "gamma_lut+lab_clahe", "gamma": round(gamma, 3),
                          "source_frame_preserved": True,
                          "caution": "Peningkatan tidak dapat memulihkan detail yang tidak terekam sensor."}
    if condition == "low_contrast_or_haze":
        lab = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2LAB)
        l_channel, a_channel, b_channel = cv2.split(lab)
        l_channel = cv2.createCLAHE(clipLimit=1.35, tileGridSize=(8, 8)).apply(l_channel)
        enhanced = cv2.cvtColor(cv2.merge((l_channel, a_channel, b_channel)), cv2.COLOR_LAB2BGR)
        return enhanced, {**assessment, "preprocess": "mild_lab_clahe", "source_frame_preserved": True,
                          "caution": "Kabut/curah hujan tidak dapat dipastikan dari peningkatan kontras saja."}
    return frame_bgr, {**assessment, "preprocess": "none", "source_frame_preserved": True}


def assess_video_frames(frames: list[np.ndarray]) -> dict[str, Any]:
    results = [assess_frame(frame) for frame in frames if frame is not None and getattr(frame, "size", 0)]
    if not results:
        return {"condition": "unknown", "samples": 0, "usable_for_detection": False}
    labels: dict[str, int] = {}
    for row in results:
        label = str(row.get("condition") or "unknown")
        labels[label] = labels.get(label, 0) + 1
    dominant = max(labels, key=labels.get)
    return {
        "condition": dominant,
        "condition_distribution": labels,
        "samples": len(results),
        "mean_luma": round(float(np.mean([r["mean_luma"] for r in results if r.get("mean_luma") is not None])), 2),
        "mean_contrast": round(float(np.mean([r["contrast"] for r in results if r.get("contrast") is not None])), 2),
        "usable_for_detection": sum(bool(r.get("usable_for_detection")) for r in results) / len(results) >= 0.6,
        "method": "opencv_luma_percentile_contrast_heuristics",
        "weather_classification": "not_inferred_without_weather_model_or_sensor_metadata",
    }
