"""Canonical event-hour identity for one-output-per-node/hour scheduling.

Event time is metadata from the recording, not the time an analysis worker happens
 to finish. Older records without a reliable date+hour keep the legacy short
 cooldown as a conservative compatibility fallback.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Iterable


def parse_event_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    # ISO date or timestamp first.
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass
    for pattern in ("%d-%m-%Y", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(text[:10], pattern).date().isoformat()
        except ValueError:
            continue
    match = re.search(r"(?<!\d)(20\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)", text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
        except ValueError:
            return None
    match = re.search(r"(?<!\d)(\d{1,2})[-_.](\d{1,2})[-_.](20\d{2})(?!\d)", text)
    if match:
        try:
            return date(int(match.group(3)), int(match.group(2)), int(match.group(1))).isoformat()
        except ValueError:
            return None
    return None


def parse_event_hour(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.hour)
    text = str(value).strip()
    if not text:
        return None
    # An ISO datetime may be supplied as event_time by older importers.
    if "T" in text or " " in text and re.search(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).hour
        except ValueError:
            pass
    match = re.fullmatch(r"\s*(\d{1,2})(?:[:.]\d{2})(?:[:.]\d{2}(?:\.\d+)?)?\s*(?:WIB|WITA|WIT)?\s*", text, re.I)
    if not match:
        return None
    hour = int(match.group(1))
    return hour if 0 <= hour <= 23 else None


def event_slot_key(node: Any, event_date: Any, event_time: Any) -> tuple[str, str, int] | None:
    node_key = str(node or "").strip()
    day = parse_event_date(event_date)
    hour = parse_event_hour(event_time)
    if not node_key or day is None or hour is None:
        return None
    return node_key, day, hour


def event_slot_keys(nodes: Iterable[Any], event_date: Any, event_time: Any) -> set[tuple[str, str, int]]:
    keys = set()
    for node in nodes:
        item = event_slot_key(node, event_date, event_time)
        if item:
            keys.add(item)
    return keys


def row_event_slot_keys(nodes: Iterable[Any], row: dict[str, Any]) -> set[tuple[str, str, int]]:
    return event_slot_keys(nodes, row.get("event_date"), row.get("event_time") or row.get("raw_event_time"))


def day_folder(value: Any) -> str:
    """Normalized requested folder date (DD-MM-YYYY); explicit unknown token otherwise."""
    day = parse_event_date(value)
    if not day:
        return "TanggalBelumTeridentifikasi"
    parsed = date.fromisoformat(day)
    return parsed.strftime("%d-%m-%Y")
