from __future__ import annotations

import json
from pathlib import Path

from scripts.ops import startup


def test_runtime_repair_backoff_is_persisted_and_exponential(tmp_path: Path):
    path = tmp_path / "runtime-repair-backoff.json"
    first = startup.record_runtime_repair_failure(path, "import probe failed", now=1000)
    assert first["attempts"] == 1
    assert first["retry_delay_seconds"] == 60
    assert startup.runtime_repair_backoff_delay(path, now=1000) == 60
    assert startup.runtime_repair_backoff_delay(path, now=1030) == 30
    assert startup.runtime_repair_backoff_delay(path, now=1060) == 0

    second = startup.record_runtime_repair_failure(path, "opencv probe failed", now=1100)
    assert second["attempts"] == 2
    assert second["retry_delay_seconds"] == 120
    assert json.loads(path.read_text(encoding="utf-8"))["policy"] == "persistent_exponential_backoff_60s_to_900s"


def test_runtime_repair_backoff_caps_at_fifteen_minutes_and_can_be_cleared(tmp_path: Path):
    path = tmp_path / "runtime-repair-backoff.json"
    for index in range(10):
        result = startup.record_runtime_repair_failure(path, "dependency unavailable", now=2000 + index)
    assert result["retry_delay_seconds"] == 900
    assert startup.runtime_repair_backoff_delay(path, now=2000 + 9) == 900
    startup.clear_runtime_repair_backoff(path)
    assert startup.runtime_repair_backoff_delay(path, now=2009) == 0
    assert not path.exists()
