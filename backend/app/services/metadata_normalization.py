"""Canonical transport-monitoring metadata shared by Downloader, Trimmer and Compiler.

This module performs deterministic string/SQLite reconciliation only. It never
uses AI to invent an official traffic state and never substitutes download time
for the source event date/time.
"""
from __future__ import annotations

import re
import time
import threading
from datetime import date
from typing import Any

_TRAFFIC_CACHE = {}
_TRAFFIC_CACHE_LOCK = threading.RLock()
_TRAFFIC_CACHE_TTL = 60.0

def invalidate_traffic_cache(event_date: str | None = None):
    with _TRAFFIC_CACHE_LOCK:
        if event_date is None:_TRAFFIC_CACHE.clear()
        else:
            for cache_key in list(_TRAFFIC_CACHE):
                if cache_key[0] == event_date: _TRAFFIC_CACHE.pop(cache_key,None)


_UNKNOWN = {"", "-", "—", "n/a", "na", "none", "null", "unknown",
            "menunggu analisis ai", "menunggu ai", "belum diketahui",
            "belum teridentifikasi", "tidak teridentifikasi"}


def normalize_event_date(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return None
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


def normalize_event_time(value: Any) -> str | None:
    raw = str(value or "").strip()
    match = re.fullmatch(r"(\d{1,2})[:.](\d{2})(?::\d{2}(?:\.\d+)?)?(?:\s*(?:WIB|WITA|WIT))?", raw, re.I)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def normalize_location_name(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    # These suffixes are source-label noise, not part of a physical transport node.
    raw = re.sub(r"\s+(?:tgl\.?|tanggal|junat)\s*$", "", raw, flags=re.I)
    try:
        from .node_naming import normalize_transport_node_name
        return normalize_transport_node_name(raw)
    except Exception:
        return re.sub(r"\s+", " ", raw).strip()


def normalize_traffic_condition(value: Any) -> str:
    """Map directional prose and legacy variants to a small stable display vocabulary."""
    raw = str(value or "").strip()
    folded = re.sub(r"[^a-z0-9]+", " ", raw.casefold()).strip()
    if folded in _UNKNOWN:
        return "Tidak Teridentifikasi"
    # Match the most specific condition first. Prefixes such as "dari arah rest area"
    # are intentionally ignored; the state at the end of the phrase is authoritative.
    rules = (
        ("Padat Merayap", r"\bpadat\s+merayap\b|\bmerayap\b|\bstop\s+and\s+go\b"),
        ("Ramai Lancar", r"\bramai\s+lancar\b"),
        ("Normal Lancar", r"\bnormal\s+lancar\b|\blancar\s+normal\b|\bnormal\s+flow\b|\bfree\s+flow\b|\blancar\b|\bmengalir\b|\bflowing\b"),
        ("Normal", r"\bnormal\b"),
        ("Macet", r"\bmacet\b|\bgridlock\b|\bstuck\b|\bjammed\b"),
        ("Padat", r"\bpadat\b|\bcongested\b|\bheavy\s+traffic\b"),
        ("Ramai", r"\bramai\b|\bbusy\b|\bmoderate\s+traffic\b"),
    )
    for label, pattern in rules:
        if re.search(pattern, folded):
            return label
    return "Tidak Teridentifikasi"


def normalize_weather_condition(value: Any) -> str:
    """Extract a controlled weather label while retaining detailed source text separately."""
    raw = str(value or "").strip()
    folded = re.sub(r"[^a-z0-9]+", " ", raw.casefold()).strip()
    if not folded or folded in _UNKNOWN:
        return "Tidak Teridentifikasi"
    rules = (
        ("Hujan Lebat", r"\bhujan\s+lebat\b|\bheavy\s+rain\b"),
        ("Hujan", r"\bhujan\b|\brain\b"),
        ("Berawan", r"\bberawan\b|\bcloudy\b|\bovercast\b"),
        ("Cerah Berawan", r"\bcerah\s+berawan\b|\bpartly\s+cloudy\b"),
        ("Cerah", r"\bcerah\b|\bclear\b|\bsunny\b"),
        ("Kabut", r"\bkabut\b|\bfog\b|\bmist\b"),
    )
    for label, pattern in rules:
        if re.search(pattern, folded):
            return label
    return "Tidak Teridentifikasi"


def normalize_traffic_management(value: Any) -> str:
    """Normalize traffic-engineering descriptions without inventing a management action."""
    raw = str(value or "").strip()
    folded = re.sub(r"[^a-z0-9]+", " ", raw.casefold()).strip()
    if not folded or folded in _UNKNOWN:
        return "Tidak Ada Informasi"
    if re.search(r"\bone\s+way\b|\bsatu\s+arah\b", folded):
        return "Satu Arah"
    if re.search(r"\bcontraflow\b|\blawan\s+arah\b", folded):
        return "Contraflow"
    if re.search(r"\bdiversion\b|\bpengalihan\b|\bdialihkan\b", folded):
        return "Pengalihan Arus"
    if re.search(r"\bganjil\s+genap\b", folded):
        return "Ganjil Genap"
    if re.search(r"\bnormal\b|\btidak\s+ada\s+rekayasa\b", folded):
        return "Normal"
    return "Lainnya"


def _location_key(value: Any) -> str:
    try:
        from .site_identity import key
        return key(normalize_location_name(value))
    except Exception:
        return re.sub(r"[^a-z0-9]+", "", normalize_location_name(value).casefold())


def _traffic_rows_for_date(event_date: str) -> tuple[list[dict], list[dict]]:
    now=time.monotonic()
    from ..database import db
    query_callable=db.query
    query_identity=getattr(query_callable,'__func__',query_callable)
    cache_key=(event_date,query_identity)
    with _TRAFFIC_CACHE_LOCK:
        cached=_TRAFFIC_CACHE.get(cache_key)
        if cached and now-cached[0]<_TRAFFIC_CACHE_TTL:
            return [dict(x) for x in cached[1]],[dict(x) for x in cached[2]]
    rows = db.query(
        """SELECT COALESCE(NULLIF(v.traffic_condition,''), NULLIF(g.traffic_condition,'')) AS traffic,
                  COALESCE(NULLIF(v.location_name,''), NULLIF(g.location_name,'')) AS location,
                  COALESCE(NULLIF(v.event_date,''), NULLIF(g.event_date,'')) AS event_date,
                  COALESCE(NULLIF(v.event_time,''), NULLIF(g.event_time,'')) AS event_time
             FROM source_videos v LEFT JOIN location_groups g ON g.id=v.location_group_id
            WHERE COALESCE(NULLIF(v.event_date,''), NULLIF(g.event_date,''))=?
              AND COALESCE(NULLIF(v.traffic_condition,''), NULLIF(g.traffic_condition,'')) IS NOT NULL
            ORDER BY v.id DESC LIMIT 500""", (event_date,),
    )
    groups = db.query(
        """SELECT location_name, event_date, event_time, traffic_condition AS traffic
             FROM location_groups WHERE event_date=? AND COALESCE(traffic_condition,'')<>''
            ORDER BY id DESC LIMIT 250""", (event_date,),
    )
    # Strategi PostgreSQL is the authoritative external source for traffic state.
    # Its read-only importer persists a local SQLite cache so the UI/Trimmer/Compiler
    # never need to open a PostgreSQL connection per video or page request.
    try:
        strategy_rows = db.query(
            """SELECT location, event_date, event_time, traffic_normalized AS traffic,
                      'postgresql_strategi' AS source
                 FROM uaip_strategy_traffic_conditions
                WHERE event_date=? AND deleted=0 AND COALESCE(traffic_normalized,'')<>''
                ORDER BY updated DESC LIMIT 1000""", (event_date,),
        )
    except Exception:
        strategy_rows = []
    combined=[*groups,*strategy_rows]
    with _TRAFFIC_CACHE_LOCK:
        _TRAFFIC_CACHE[cache_key]=(now,[dict(x) for x in rows],[dict(x) for x in combined])
        if len(_TRAFFIC_CACHE)>90:
            for stale in list(_TRAFFIC_CACHE)[:30]:_TRAFFIC_CACHE.pop(stale,None)
    return rows, combined


def _strategy_rows_for_date(event_date: str) -> list[dict]:
    try:
        _,groups=_traffic_rows_for_date(event_date)
        return [row for row in groups if row.get('source')=='postgresql_strategi']
    except Exception:
        return []


def resolve_traffic_from_database(location: str, event_date: str, event_time: str | None) -> str | None:
    """Resolve only an exact canonical node/date/time condition from SQLite."""
    target_time = normalize_event_time(event_time)
    if not (location and event_date and target_time):
        return None
    try:
        rows, groups = _traffic_rows_for_date(event_date)
        target_key = _location_key(location)
        strategy_conditions: set[str] = set();local_conditions: set[str] = set()
        for row in [*rows, *groups]:
            row_location = row.get("location") or row.get("location_name")
            if _location_key(row_location) != target_key:
                continue
            if normalize_event_time(row.get("event_time")) != target_time:
                continue
            condition = normalize_traffic_condition(row.get("traffic"))
            if condition == "Tidak Teridentifikasi":continue
            (strategy_conditions if row.get('source')=='postgresql_strategi' else local_conditions).add(condition)
        # Strategi PostgreSQL is authoritative when an exact event-time row exists.
        if strategy_conditions:return next(iter(strategy_conditions)) if len(strategy_conditions)==1 else None
        return next(iter(local_conditions)) if len(local_conditions)==1 else None
    except Exception:
        return None


def resolve_daily_traffic_from_database(location: str, event_date: str) -> str | None:
    """Resolve a daily state only when the canonical node/date has one distinct value."""
    if not (location and event_date):
        return None
    try:
        rows, groups = _traffic_rows_for_date(event_date)
        target_key = _location_key(location)
        strategy_conditions: set[str] = set();local_conditions: set[str] = set()
        for row in [*rows, *groups]:
            row_location = row.get("location") or row.get("location_name")
            if _location_key(row_location) != target_key:continue
            condition = normalize_traffic_condition(row.get("traffic"))
            if condition == "Tidak Teridentifikasi":continue
            (strategy_conditions if row.get('source')=='postgresql_strategi' else local_conditions).add(condition)
        if strategy_conditions:return next(iter(strategy_conditions)) if len(strategy_conditions)==1 else None
        return next(iter(local_conditions)) if len(local_conditions)==1 else None
    except Exception:
        return None


def enrich_monitoring_metadata(metadata: dict | None, *, lookup_database: bool = True) -> dict:
    """Return normalized fields while retaining original source values for audit."""
    result = dict(metadata or {})
    location_raw = (result.get("location_name") or result.get("location") or result.get("node_name")
                    or result.get("parsed_location") or "")
    location = normalize_location_name(location_raw)
    event_date = normalize_event_date(result.get("event_date") or result.get("recorded_date") or result.get("date"))
    event_time = normalize_event_time(result.get("event_time") or result.get("recorded_time") or result.get("time"))
    existing_traffic_source = str(result.get("traffic_condition_source") or "")
    existing_normalized = normalize_traffic_condition(result.get("traffic_condition"))
    if existing_traffic_source in {"source_metadata", "sqlite_event_metadata", "sqlite_exact_event_match", "sqlite_unambiguous_day_match", "sqlite_strategy_postgresql_exact_event_match", "sqlite_strategy_postgresql_unambiguous_day_match"} and existing_normalized != "Tidak Teridentifikasi":
        traffic_raw = result.get("traffic_condition_raw") or result.get("traffic_condition")
        traffic = existing_normalized
        traffic_source = existing_traffic_source
    else:
        traffic_raw = (result.get("traffic_condition_raw") or result.get("traffic_condition")
                       or result.get("recorded_traffic") or result.get("traffic") or "")
        traffic = normalize_traffic_condition(traffic_raw)
        traffic_source = "source_metadata" if traffic != "Tidak Teridentifikasi" else "unidentified"
    result.setdefault("traffic_condition_raw", str(traffic_raw or "").strip() or None)
    if traffic == "Tidak Teridentifikasi" and lookup_database and location and event_date:
        resolved = resolve_traffic_from_database(location, event_date, event_time) if event_time else None
        if resolved:
            traffic = resolved
            traffic_source = "sqlite_strategy_postgresql_exact_event_match" if any(
                _location_key(row.get("location") or row.get("location_name")) == _location_key(location)
                and normalize_event_time(row.get("event_time")) == event_time
                for row in _strategy_rows_for_date(event_date)) else "sqlite_exact_event_match"
        else:
            daily_resolved = resolve_daily_traffic_from_database(location, event_date)
            if daily_resolved:
                traffic = daily_resolved
                traffic_source = "sqlite_strategy_postgresql_unambiguous_day_match" if any(
                    _location_key(row.get("location") or row.get("location_name")) == _location_key(location)
                    for row in _strategy_rows_for_date(event_date)) else "sqlite_unambiguous_day_match"
    if location:
        result["location"] = location
        result["location_name"] = location
    if event_date:
        result["event_date"] = event_date
        result["date"] = event_date
    if event_time:
        result["event_time"] = event_time
        result["time"] = event_time
    result["traffic"] = traffic
    result["traffic_condition"] = traffic
    result["traffic_condition_source"] = traffic_source
    weather_raw = result.get("weather_raw") or result.get("weather_condition_raw") or result.get("weather_condition") or result.get("weather") or result.get("kondisi_cuaca") or ""
    management_raw = result.get("traffic_management_raw") or result.get("traffic_engineering") or result.get("rekayasa_lalu_lintas") or ""
    result.setdefault("weather_raw", str(weather_raw or "").strip() or None)
    result["weather_condition"] = normalize_weather_condition(weather_raw)
    result.setdefault("traffic_management_raw", str(management_raw or "").strip() or None)
    result["traffic_management"] = normalize_traffic_management(management_raw)
    result["metadata_normalization_version"] = "rev13511-v2"
    return result
