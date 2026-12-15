"""Persistent road/lane references defined only in normalized video-frame space."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from ...core.config import paths


def _key(value: str, field: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "")).strip("_")[:90]
    if not token:
        raise ValueError(f"{field} wajib diisi dengan karakter yang valid.")
    return token


def _points(value: Any, name: str, min_count: int, max_count: int = 100) -> list[list[float]]:
    if not isinstance(value, (list, tuple)) or not min_count <= len(value) <= max_count:
        raise ValueError(f"{name} harus berisi {min_count} sampai {max_count} titik.")
    result: list[list[float]] = []
    for point in value:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError(f"Setiap titik {name} harus berupa pasangan [x,y].")
        try:
            x, y = float(point[0]), float(point[1])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Koordinat {name} harus numerik.") from exc
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError(f"Koordinat {name} harus ternormalisasi pada rentang 0–1.")
        result.append([round(x, 7), round(y, 7)])
    return result


def validate_road_reference(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Referensi jalan harus berupa objek JSON.")
    node_key = _key(payload.get("node_key"), "node_key")
    scene_key = _key(payload.get("scene_key", "scene_001"), "scene_key")
    road_polygon = _points(payload.get("road_polygon_image") or [], "road_polygon_image", 3)
    detection_zone = _points(payload.get("detection_zone_polygon") or road_polygon,
                             "detection_zone_polygon", 3)
    lanes = []
    raw_lanes = payload.get("lane_corridors") or []
    if not isinstance(raw_lanes, list) or len(raw_lanes) > 32:
        raise ValueError("lane_corridors harus berupa daftar maksimal 32 lajur.")
    seen = set()
    for index, lane in enumerate(raw_lanes, start=1):
        if not isinstance(lane, dict):
            raise ValueError("Setiap lane_corridors harus berupa objek.")
        lane_id = int(lane.get("lane_id", index))
        if lane_id < 1 or lane_id > 32 or lane_id in seen:
            raise ValueError("lane_id harus unik dan berada pada rentang 1–32.")
        seen.add(lane_id)
        polygon = _points(lane.get("polygon") or lane.get("polygon_image") or [],
                          f"lane_corridors[{lane_id}].polygon", 3)
        lanes.append({
            "lane_id": lane_id,
            "name": str(lane.get("name") or f"Lajur {lane_id}")[:80],
            "polygon": polygon,
            "direction_positive_label": str(lane.get("direction_positive_label") or "positif")[:80],
            "direction_negative_label": str(lane.get("direction_negative_label") or "negatif")[:80],
        })
    count_line = payload.get("virtual_counting_line") or payload.get("counting_line_image")
    if count_line is not None:
        count_line = _points(count_line, "virtual_counting_line", 2, 2)
    stop_line = payload.get("stop_line")
    if stop_line is not None:
        stop_line = _points(stop_line, "stop_line", 2, 2)
    queue_corridors = []
    for index, polygon in enumerate(payload.get("queue_corridors") or [], start=1):
        queue_corridors.append(_points(polygon, f"queue_corridors[{index}]", 3))
    frame_size = payload.get("frame_size") or {}
    width = int(frame_size.get("width") or payload.get("frame_width") or 0)
    height = int(frame_size.get("height") or payload.get("frame_height") or 0)
    if (width and width < 16) or (height and height < 16):
        raise ValueError("Ukuran frame referensi tidak valid.")
    result = {
        "schema_version": 1,
        "id": str(payload.get("id") or f"{node_key}:{scene_key}"),
        "node_key": node_key,
        "scene_key": scene_key,
        "name": str(payload.get("name") or f"{node_key} / {scene_key}")[:120],
        "source_video_id": int(payload["source_video_id"]) if payload.get("source_video_id") else None,
        "frame_size": {"width": width or None, "height": height or None},
        "road_polygon_image": road_polygon,
        "detection_zone_polygon": detection_zone,
        "lane_corridors": lanes,
        "virtual_counting_line": count_line,
        "stop_line": stop_line,
        "queue_corridors": queue_corridors,
        "settings": {
            "slow_motion_px_per_second": max(0.1, min(50.0, float((payload.get("settings") or {}).get("slow_motion_px_per_second", 4.0)))),
            "stopped_confirm_seconds": max(1.0, min(120.0, float((payload.get("settings") or {}).get("stopped_confirm_seconds", 3.0)))),
            "min_queue_vehicles": max(2, min(30, int((payload.get("settings") or {}).get("min_queue_vehicles", 3)))),
        },
        "coordinate_space": "normalized_image_space_only",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    return result


def _directory() -> Path:
    target = paths.data / "intelligence" / "road_references"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _path(node_key: str, scene_key: str) -> Path:
    return _directory() / f"{_key(node_key, 'node_key')}__{_key(scene_key, 'scene_key')}.json"


def save_road_reference(payload: dict) -> dict:
    data = validate_road_reference(payload)
    target = _path(data["node_key"], data["scene_key"])
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)
    # Keep the reference queryable in the platform's primary SQLite database too.
    try:
        from ...database import db
        db.init_db()
        import sqlite3
        db.execute("""INSERT INTO road_references(node_key, scene_key, source_video_id, coordinate_space,
                    reference_json, updated_at) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(node_key, scene_key) DO UPDATE SET source_video_id=excluded.source_video_id,
                    coordinate_space=excluded.coordinate_space, reference_json=excluded.reference_json,
                    updated_at=excluded.updated_at""",
                   (data["node_key"], data["scene_key"], data.get("source_video_id"),
                    data["coordinate_space"], json.dumps(data, ensure_ascii=False), data["updated_at"]))
    except Exception:
        # JSON file remains canonical recovery copy if SQLite is temporarily unavailable.
        pass
    return data


def get_road_reference(node_key: str, scene_key: str = "scene_001") -> dict | None:
    target = _path(node_key, scene_key)
    if not target.is_file():
        return None
    data = json.loads(target.read_text(encoding="utf-8"))
    return validate_road_reference(data)


def list_road_references(node_key: str | None = None) -> list[dict]:
    rows = []
    for target in sorted(_directory().glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if node_key and str(data.get("node_key", "")).casefold() != str(node_key).casefold():
                continue
            rows.append(data)
        except (OSError, ValueError, TypeError):
            continue
    return rows


def delete_road_reference(node_key: str, scene_key: str = "scene_001") -> bool:
    target = _path(node_key, scene_key)
    existed = target.is_file()
    target.unlink(missing_ok=True)
    try:
        from ...database import db
        db.init_db()
        db.execute("DELETE FROM road_references WHERE node_key = ? AND scene_key = ?",
                   (_key(node_key, "node_key"), _key(scene_key, "scene_key")))
    except Exception:
        pass
    return existed
