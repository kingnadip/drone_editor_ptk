"""Automatic, conservative model-quality regression checks against a held-out baseline."""
from __future__ import annotations

import math

METRIC_TOLERANCES = {
    "mAP_50": -0.015,
    "mAP_50_95": -0.020,
    "precision_iou50_mean": -0.020,
    "recall_iou50_mean": -0.020,
}


def _finite_metric(metrics: dict, name: str) -> float | None:
    try:
        value = float(metrics.get(name))
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def compare_quality(candidate: dict, baseline: dict | None, *,
                     tolerances: dict[str, float] | None = None) -> dict:
    """Return fail-closed regression status; missing baseline is never a pass."""
    if not isinstance(baseline, dict) or not baseline:
        return {"status": "baseline_missing", "passed": False,
                "message": "Belum ada baseline held-out yang ditetapkan operator.", "deltas": {}, "checks": {}}
    limits = {**METRIC_TOLERANCES, **(tolerances or {})}
    deltas, checks, missing = {}, {}, []
    for name, allowed_delta in limits.items():
        current = _finite_metric(candidate or {}, name)
        prior = _finite_metric(baseline or {}, name)
        if current is None or prior is None:
            missing.append(name)
            continue
        delta = current - prior
        deltas[name] = round(delta, 6)
        checks[name] = delta >= float(allowed_delta)
    if missing:
        return {"status": "insufficient_metrics", "passed": False,
                "message": "Metrik tidak lengkap untuk regression gate: " + ", ".join(missing),
                "deltas": deltas, "checks": checks, "missing_metrics": missing,
                "tolerances": limits}
    failed = [name for name, passed in checks.items() if not passed]
    return {
        "status": "passed" if not failed else "regressed",
        "passed": not failed,
        "message": "Tidak ditemukan penurunan di luar toleransi." if not failed else
                   "Model kandidat mengalami penurunan metrik melewati toleransi: " + ", ".join(failed),
        "deltas": deltas, "checks": checks, "failed_metrics": failed,
        "tolerances": limits,
    }
