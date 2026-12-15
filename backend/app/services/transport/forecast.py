"""Offline trend baseline. Does not call an LLM and never disguises forecasts as observations."""
from __future__ import annotations

import math
from typing import Iterable


def trend_forecast(observations: Iterable[dict], horizons_minutes=(1, 3, 5, 10)) -> dict:
    rows = [row for row in observations if row.get("time_s") is not None and row.get("value") is not None]
    rows = sorted(rows, key=lambda row: float(row["time_s"]))
    if len(rows) < 5 or (float(rows[-1]["time_s"]) - float(rows[0]["time_s"])) < 60:
        return {"status": "insufficient_historical_data", "method": "baseline_trend_unavailable",
                "predictions": [], "observations": len(rows),
                "note": "Dibutuhkan sedikitnya lima observasi yang mencakup minimal 60 detik."}
    xs = [float(row["time_s"]) / 60.0 for row in rows]
    ys = [float(row["value"]) for row in rows]
    xmean = sum(xs) / len(xs)
    ymean = sum(ys) / len(ys)
    denom = sum((x - xmean) ** 2 for x in xs)
    slope = sum((x - xmean) * (y - ymean) for x, y in zip(xs, ys)) / denom if denom else 0.0
    slope = max(-max(1.0, ymean), min(max(1.0, ymean), slope))
    predictions = []
    for horizon in horizons_minutes:
        value = max(0.0, ymean + slope * float(horizon))
        predictions.append({"horizon_minutes": int(horizon), "value": round(value, 3),
                            "status": "estimated", "not_observed": True})
    return {"status": "estimated", "method": "linear_trend_baseline",
            "observations": len(rows), "slope_per_minute": round(slope, 5),
            "predictions": predictions,
            "note": "Baseline tren sederhana; bukan LightGBM dan tidak menggantikan pengamatan aktual."}
