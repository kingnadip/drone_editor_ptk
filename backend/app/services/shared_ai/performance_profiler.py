"""Low-overhead wall-clock profiler for the eight Trimmer analysis passes."""
from __future__ import annotations

import re
import time
from collections import defaultdict

_PASS_RE = re.compile(r"\bPASS\s*(\d+)\s*/\s*8\b", re.IGNORECASE)


class TrimmerStageProfiler:
    def __init__(self):
        self.started_at = time.perf_counter()
        self._last_at = self.started_at
        self._active_pass: int | None = None
        self._active_label: str | None = None
        self._pass_seconds = defaultdict(float)
        self._stage_seconds = defaultdict(float)
        self._finished = False

    def mark(self, label: str) -> None:
        if self._finished:
            return
        now = time.perf_counter()
        elapsed = max(0.0, now - self._last_at)
        if self._active_pass is not None:
            self._pass_seconds[self._active_pass] += elapsed
        if self._active_label:
            self._stage_seconds[self._active_label] += elapsed
        match = _PASS_RE.search(str(label or ""))
        next_pass = int(match.group(1)) if match else None
        self._active_pass = next_pass
        self._active_label = str(label or "Unlabelled")[:180]
        self._last_at = now

    def finish(self) -> dict:
        if not self._finished:
            now = time.perf_counter()
            elapsed = max(0.0, now - self._last_at)
            if self._active_pass is not None:
                self._pass_seconds[self._active_pass] += elapsed
            if self._active_label:
                self._stage_seconds[self._active_label] += elapsed
            self._last_at = now
            self._finished = True
        total = max(0.0, self._last_at - self.started_at)
        pass_rows = [
            {"pass": index, "seconds": round(self._pass_seconds.get(index, 0.0), 4)}
            for index in range(1, 9)
        ]
        stage_rows = [
            {"stage": label, "seconds": round(seconds, 4)}
            for label, seconds in sorted(self._stage_seconds.items(), key=lambda item: item[1], reverse=True)
        ]
        return {
            "schema": "dvp.trimmer.performance.v1",
            "total_seconds": round(total, 4),
            "passes": pass_rows,
            "slowest_pass": max(pass_rows, key=lambda row: row["seconds"]) if pass_rows else None,
            "stages": stage_rows[:30],
            "measurement": "wall_clock_between_progress_stage_boundaries; pass totals are approximate and include synchronous work",
        }
