"""Persistent local alerts for automatic source/download/AI worker retries."""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

from ..core.config import paths

_LOCK = threading.RLock()
_ALERT_FILE = paths.data / "intelligence" / "system_alerts.json"


def _read() -> list[dict]:
    try:
        rows = json.loads(_ALERT_FILE.read_text(encoding="utf-8"))
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    except (OSError, ValueError, TypeError):
        return []


def _write(rows: list[dict]) -> None:
    _ALERT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _ALERT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows[-500:], ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, _ALERT_FILE)


def push_alert(kind: str, title: str, message: str, *, dedupe_key: str | None = None,
               severity: str = "warning", metadata: dict | None = None) -> dict:
    """Create/update a visible alert; repeated failures are aggregated, not spammed."""
    now = time.time()
    with _LOCK:
        rows = _read()
        if dedupe_key:
            existing = next((row for row in reversed(rows)
                             if row.get("dedupe_key") == dedupe_key and not row.get("acknowledged")), None)
            if existing:
                existing.update({"title": str(title)[:180], "message": str(message)[:2000],
                                 "last_seen": now, "repeat_count": int(existing.get("repeat_count", 1)) + 1,
                                 "severity": severity, "metadata": metadata or existing.get("metadata") or {}})
                _write(rows)
                return dict(existing)
        item = {"id": uuid.uuid4().hex[:16], "kind": str(kind)[:80],
                "title": str(title)[:180], "message": str(message)[:2000],
                "severity": severity, "created_at": now, "last_seen": now,
                "repeat_count": 1, "acknowledged": False,
                "dedupe_key": dedupe_key, "metadata": metadata or {}}
        rows.append(item)
        _write(rows)
        return dict(item)


def list_alerts(*, include_acknowledged: bool = False, limit: int = 50) -> list[dict]:
    with _LOCK:
        rows = _read()
    if not include_acknowledged:
        rows = [row for row in rows if not row.get("acknowledged")]
    rows.sort(key=lambda row: float(row.get("last_seen") or row.get("created_at") or 0), reverse=True)
    return rows[:max(1, min(200, int(limit)))]


def acknowledge_alert(alert_id: str) -> bool:
    with _LOCK:
        rows = _read()
        found = False
        for row in rows:
            if str(row.get("id")) == str(alert_id):
                row["acknowledged"] = True
                row["acknowledged_at"] = time.time()
                found = True
        if found:
            _write(rows)
        return found
