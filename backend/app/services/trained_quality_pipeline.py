"""Shared inference adapter for the locally trained temporal shot-quality model.

The model is advisory in AI Analysis and Transport Intelligence. Only Trimmer's
own validated candidate policy may use it for candidate decisions. No model is
allowed to rewrite or synthesize source frames.
"""
from __future__ import annotations

from pathlib import Path


def score_video_windows(video_path: str | Path, duration_seconds: float, *,
                        max_windows: int = 6, window_seconds: float = 8.0) -> dict:
    """Score evenly distributed windows when a trained temporal model exists."""
    try:
        from .shot_quality_model import score_clip_quality, status as model_status
        model = model_status()
    except Exception as exc:
        return {"state": "runtime_unavailable", "available": False,
                "reason": f"{type(exc).__name__}: {str(exc)[:240]}",
                "used_by": ["AI Analysis", "Transport Intelligence"]}

    if not model.get("available"):
        return {"state": "runtime_unavailable" if model.get("trained") else "not_trained", "available": False,
                "message": model.get("message") or "Belum ada model temporal terlatih.",
                "model": model, "used_by": ["AI Analysis", "Transport Intelligence"]}

    duration = max(0.0, float(duration_seconds or 0.0))
    if duration <= 0.05:
        return {"state": "invalid_duration", "available": False, "model": model}

    count = max(1, min(8, int(max_windows)))
    span = min(duration, max(4.0, float(window_seconds)))
    if duration <= span:
        starts = [0.0]
    else:
        latest = max(0.0, duration - span)
        starts = sorted({round(latest * i / max(1, count - 1), 3) for i in range(count)})

    windows = []
    errors = []
    for start in starts:
        end = min(duration, start + span)
        try:
            scored = score_clip_quality(str(video_path), start, end)
        except Exception as exc:
            scored = {"available": False, "status": "runtime_error",
                      "message": f"{type(exc).__name__}: {str(exc)[:180]}"}
        if scored.get("available"):
            windows.append({"start_seconds": start, "end_seconds": round(end, 3),
                            **scored})
        else:
            errors.append(str(scored.get("message") or scored.get("status") or "score unavailable")[:180])

    probabilities = [float(row["good_probability"]) for row in windows
                     if row.get("good_probability") is not None]
    rejected = sum(1 for row in windows if row.get("status") == "rejected")
    accepted = sum(1 for row in windows if row.get("status") == "accepted")
    state = "scored" if windows else "inference_unavailable"
    return {
        "state": state, "available": bool(windows),
        "model_type": model.get("model_type"), "architecture": model.get("architecture"),
        "auto_cut_ready": bool(model.get("auto_cut_ready")),
        "policy": "advisory_only_no_effect_on_vehicle_counts_or_source_frames",
        "windows_scored": len(windows), "windows_requested": len(starts),
        "mean_good_probability": round(sum(probabilities) / len(probabilities), 4) if probabilities else None,
        "accepted_windows": accepted, "rejected_windows": rejected,
        "needs_review_windows": sum(1 for row in windows if row.get("status") == "needs_review"),
        "windows": windows, "errors": errors[:4],
        "used_by": ["AI Analysis", "Transport Intelligence"],
        "message": ("Model kualitas temporal aktif; hasil ini hanya bukti kualitas tambahan dan tidak mengubah hitungan kendaraan."
                    if model.get("auto_cut_ready") else
                    "Model temporal tersedia tetapi belum lolos gerbang validasi auto-cut; hasil hanya untuk review."),
    }
