"""Manajemen sumber video berbasis yt-dlp publik dan API instansi.

Discovery YouTube berjalan melalui yt-dlp tanpa YouTube Data API key, cookies,
atau autentikasi akun. Unduhan otomatis hanya diaktifkan setelah konfirmasi bahwa
pengguna memiliki konten atau izin yang diperlukan; tidak ada bypass DRM, paywall,
akses privat/member, atau mekanisme pembatasan akses.
"""
from __future__ import annotations

import ipaddress
import hashlib
import json
import os
import re
import socket
import tempfile
import urllib.parse
import urllib.request
import urllib.error
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Literal
import uuid
import threading
import time
import logging
from concurrent.futures import ThreadPoolExecutor

from ..services import youtube_source_service
from ..database import db
from ..downloader.jobs import BatchError

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File, Form, Response
from pydantic import BaseModel, Field, field_validator
from ..core.calendar_bounds import validate_calendar_date

from ..core.config import paths
from ..core.atomic_io import atomic_write_json

def _local_only(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
        raise HTTPException(403, "Dashboard sumber hanya dapat digunakan dari komputer lokal.")


router = APIRouter(prefix="/api/sources", tags=["Sumber Video"], dependencies=[Depends(_local_only)])
log = logging.getLogger("app.api.sources")
_DOWNLOAD_MANAGER = None
_REPORT_INTAKE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="youtube-report-metadata")
# Isolate per-video intake/downloads so slow channel/playlist metadata jobs cannot occupy their workers.
_REPORT_VIDEO_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="youtube-one-shot-video")
_REPORT_INTAKE_PENDING: set[str] = set()
_REPORT_INTAKE_PENDING_LOCK = threading.Lock()
_REPORT_VIDEO_PENDING: set[str] = set()
_REPORT_VIDEO_PENDING_LOCK = threading.Lock()
# Keep the executor's internal queue bounded. Every job is durable in SQLite;
# overflow remains queued_source_discovery and is refilled by the 30-second monitor.
_REPORT_VIDEO_MAX_INFLIGHT = 12
_REPORT_VIDEO_MIRROR_LAST_WRITE = 0.0
_REPORT_VIDEO_LEGACY_CHECK_AT = 0.0
_REPORT_VIDEO_CAPACITY_CACHE = 12
_REPORT_VIDEO_CAPACITY_AT = 0.0
_REPORT_VIDEO_CAPACITY_LOCK = threading.Lock()


def _canonical_transport_location_label(value: Any, *, allow_unmarked: bool = False) -> str:
    """Return a normalized physical node label; never substitute a channel/UPT name."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        from ..services.node_naming import (
            normalize_transport_node_name, is_organization_label, has_transport_facility_marker,
        )
        normalized = normalize_transport_node_name(raw)
        if not normalized or is_organization_label(normalized):
            return ""
        has_marker = has_transport_facility_marker(normalized)
        source_context = re.search(
            r"\b(?:channel|kanal|pantauan|pemantauan|monitoring|live|stream|streaming|uploader|youtube|official)\b",
            raw, re.I)
        if not has_marker and source_context:
            return ""
        if not allow_unmarked and not has_marker:
            return ""
        return normalized[:160]
    except Exception:
        return ""


def _canonical_node_alias_value(value: Any) -> str:
    """Normalize a node master/alias while excluding organization and source labels."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        from ..services.node_naming import (
            normalize_transport_node_name, is_organization_label, has_transport_facility_marker,
        )
        if is_organization_label(raw):
            return ""
        normalized = normalize_transport_node_name(raw)
        if not normalized or is_organization_label(normalized):
            return ""
        if not has_transport_facility_marker(normalized) and re.search(
                r"\b(?:channel|kanal|pantauan|pemantauan|monitoring|live|stream|streaming|uploader|youtube)\b",
                raw, re.I):
            return ""
        return normalized[:120]
    except Exception:
        return ""


def _source_discovery_alert_due(source: dict, *, now: datetime | None = None) -> bool:
    """Throttle repeated per-source connector alerts while retaining retry state."""
    raw = source.get("metadata_alert_last_sent_at")
    if not raw:
        return True
    try:
        last = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        # One notification per source per six hours; metadata retries continue independently.
        return (current - last).total_seconds() >= 1800
    except (TypeError, ValueError):
        return True


def set_downloader_manager(manager) -> None:
    """Bind the canonical Downloader history manager to the source worker."""
    global _DOWNLOAD_MANAGER
    _DOWNLOAD_MANAGER = manager


def _youtube_node_identity_inputs(item: dict | None = None, source: dict | None = None) -> tuple[list[str], dict, str | None]:
    """Collect normalized physical node aliases without treating channel/UPT labels as nodes."""
    item = item if isinstance(item, dict) else {}
    source = source if isinstance(source, dict) else {}
    report = item.get("report_metadata") if isinstance(item.get("report_metadata"), dict) else {}
    source_report = source.get("report_metadata") if isinstance(source.get("report_metadata"), dict) else {}
    aliases: list[str] = []
    for owner in (source, item, report, source_report):
        for key in ("node_keywords", "node_aliases", "node_names"):
            values = owner.get(key)
            if isinstance(values, (list, tuple, set)):
                raw_values = values
            elif isinstance(values, str) and values.strip():
                raw_values = re.split(r"[;,|]", values)
            else:
                raw_values = []
            aliases.extend(normalized for value in raw_values
                           if (normalized := _canonical_node_alias_value(value)))
        for key in ("node_alias_map", "node_aliases_map"):
            mapping = owner.get(key)
            if isinstance(mapping, dict):
                for alias, canonical_value in mapping.items():
                    alias_name = _canonical_node_alias_value(alias)
                    canonical_name = _canonical_node_alias_value(canonical_value)
                    if alias_name:
                        aliases.append(alias_name)
                    if canonical_name:
                        aliases.append(canonical_name)
    # Explicit structured locations are alias evidence only. A pure agency or
    # channel label is discarded; a facility suffix remains in canonical form.
    for owner in (item, report, source_report, source):
        for key in ("canonical_node_name", "node_master_name", "location", "location_name",
                    "report_location", "monitoring_location", "site_name", "node_name"):
            normalized = _canonical_node_alias_value(owner.get(key))
            if normalized:
                aliases.append(normalized)
        location_label = _canonical_transport_location_label(owner.get("location_label"), allow_unmarked=True)
        if location_label:
            aliases.append(location_label)
    alias_map: dict = {}
    for owner in (source, item, report, source_report):
        for key in ("node_alias_map", "node_aliases_map"):
            mapping = owner.get(key)
            if isinstance(mapping, dict):
                for alias, canonical_value in mapping.items():
                    alias_name = _canonical_node_alias_value(alias)
                    canonical_name = _canonical_node_alias_value(canonical_value)
                    if alias_name and canonical_name:
                        alias_map[alias_name] = canonical_name
    canonical = (source.get("canonical_node_name") or source.get("node_master_name")
                 or item.get("canonical_node_name") or report.get("canonical_node_name")
                 or source_report.get("canonical_node_name"))
    canonical = _canonical_node_alias_value(canonical) or None
    # A source with one short search token and one explicitly physical location
    # label resolves both forms to one canonical node (e.g. MERAK -> Pelabuhan Merak).
    source_keywords = source.get("node_keywords") or []
    if isinstance(source_keywords, str):
        source_keywords = [part.strip() for part in re.split(r"[;,|]", source_keywords) if part.strip()]
    source_location_label = _canonical_transport_location_label(source.get("location_label"), allow_unmarked=True)
    if isinstance(source_keywords, (list, tuple, set)) and len(source_keywords) == 1 and source_location_label:
        canonical_label = source_location_label
        short_alias = _canonical_node_alias_value(next(iter(source_keywords)))
        if short_alias:
            alias_map[short_alias] = canonical_label
            short_key = re.sub(r"[^a-z0-9]+", "", short_alias.casefold())
            aliases = [value for value in aliases
                       if re.sub(r"[^a-z0-9]+", "", _canonical_node_alias_value(value).casefold()) != short_key]
    aliases = list(dict.fromkeys(aliases))[:300]
    return aliases, alias_map, canonical


def _identify_youtube_node_from_title(title: str, item: dict | None = None, source: dict | None = None) -> dict:
    from ..services.node_naming import identify_node_in_title
    aliases, alias_map, canonical = _youtube_node_identity_inputs(item, source)
    return identify_node_in_title(title, node_keywords=aliases, node_alias_map=alias_map,
                                  canonical_node_name=canonical)


def _youtube_node_match_accepted(identity: dict, item: dict | None = None, source: dict | None = None) -> bool:
    """Accept a positively identified physical node from this video's own title.

    Channel/uploader/source location and a parent playlist's node master are
    provenance or optional discovery hints, not a membership gate. Streams and
    playlists may contain footage from multiple transport nodes; each video is
    independently identified from its own title.
    """
    if not isinstance(identity, dict) or not identity.get("identified"):
        return False
    try:
        confidence = float(identity.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    return confidence >= 0.85 and bool(identity.get("node_name"))


def _canonical_source_node_name(parsed_node: str | None, parsed_title: dict, item: dict, source: dict,
                               report: dict, source_report: dict) -> str | None:
    """Resolve a matched title alias to its canonical node, never to a publisher/UPT."""
    from ..services.monitoring_intelligence import _normalize_node
    from ..services.node_naming import IDENTITY_THRESHOLD, is_organization_label
    parsed = _normalize_node(str(parsed_node or ""))
    score = float(parsed_title.get("node_identity_confidence") or 0.0)
    if not parsed or is_organization_label(parsed) or score < IDENTITY_THRESHOLD:
        return None
    alias_maps = [source.get("node_alias_map"), source.get("node_aliases_map"),
                  item.get("node_alias_map"), report.get("node_alias_map"), source_report.get("node_alias_map")]
    compact = lambda value: re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())
    for mapping in alias_maps:
        if isinstance(mapping, dict):
            for alias, canonical in mapping.items():
                alias_name = _normalize_node(str(alias))
                canonical_name = _normalize_node(str(canonical))
                if alias_name and canonical_name and compact(alias_name) == compact(parsed):
                    return canonical_name
    # The per-video title is authoritative when it explicitly names a facility.
    # A source-level canonical node may describe the channel's usual coverage,
    # not the location in this particular clip; never overwrite it here.
    return parsed



def _source_download_priority(event_fields: dict, item: dict, source: dict, today_local: str) -> tuple[int, dict]:
    """Rank source downloads by date, all matched canonical nodes, and PC ownership.

    A compound title is passed as a whole to the registry resolver, which returns
    the best persisted priority among every registered node mentioned in it.
    Nonpriority nodes receive no artificial node-priority boost.
    """
    event_date = str((event_fields or {}).get("date") or "")[:10]
    if event_date == today_local:
        base = 90
    elif re.fullmatch(r"20\d{2}-\d{2}-\d{2}", event_date) and event_date > today_local:
        base = 70
    elif re.fullmatch(r"20\d{2}-\d{2}-\d{2}", event_date):
        base = 35
    else:
        base = 55
    values = [
        (event_fields or {}).get("location"),
        (item or {}).get("title"), (item or {}).get("source_title_raw"),
        (item or {}).get("filename"), (item or {}).get("description"),
        (source or {}).get("name"), (source or {}).get("title"),
        (source or {}).get("location"), (source or {}).get("label"),
    ]
    node_rank = 999
    try:
        from ..services.monitoring_dashboard import priority_rank_for_values
        node_rank = int(priority_rank_for_values(*values, cfg=priority_cfg))
    except Exception:
        pass
    node_boost = 0
    if node_rank < 999:
        node_boost = max(12, 45 - 3 * max(0, node_rank))
        base = min(100, base + node_boost)
    pc_rank = 99
    try:
        from ..services import multipc
        pc_rank = int(multipc.priority_rank(*values))
        if pc_rank < 3:
            base = min(100, base + (12 - 3 * pc_rank))
    except Exception:
        pass
    return max(0, min(100, base)), {
        "date_priority": event_date, "node_priority_rank": node_rank,
        "node_priority_boost": node_boost, "multipc_priority_rank": pc_rank,
        "matched_identity_fields": [str(value)[:180] for value in values if value],
    }

def _youtube_event_fields(item: dict, source: dict | None = None) -> dict:
    """Resolve event identity from title first, then explicit metadata fallback.

    YouTube publication/upload timestamps are provenance only and are never used
    as the event date or event time. Traffic condition remains a separate field.
    """
    from ..downloader.naming import clean_component
    src = source or {}
    report = item.get("report_metadata") if isinstance(item.get("report_metadata"), dict) else {}
    src_report = src.get("report_metadata") if isinstance(src.get("report_metadata"), dict) else {}
    from ..services.monitoring_intelligence import normalize_monitoring_title, _parse_traffic
    node_aliases, node_alias_map, canonical_node = _youtube_node_identity_inputs(item, src)
    parsed_title = normalize_monitoring_title(
        str(item.get("title") or item.get("source_title_raw") or ""),
        node_keywords=node_aliases, node_alias_map=node_alias_map, canonical_node_name=canonical_node,
        source_timezone=str(item.get("recorded_timezone") or item.get("timezone") or item.get("report_timezone")
                            or src.get("timezone") or src.get("report_timezone") or "") or None,
        description=str(item.get("description") or ""),
        channel_title=str(item.get("channel_title") or item.get("uploader") or ""))
    canonical_source_node = _canonical_source_node_name(
        parsed_title.get("node_name"), parsed_title, item, src, report, src_report)
    # The monitored node is parsed from the individual video title. Never
    # substitute the uploader/channel title or generic source metadata here.
    location = canonical_source_node or parsed_title.get("node_name") or "Simpul Belum Teridentifikasi"
    date_value = str(parsed_title.get("event_date") or item.get("event_date") or item.get("recorded_date")
                     or item.get("report_date") or report.get("date") or src_report.get("date")
                     or item.get("date") or "").strip()
    time_value = str(parsed_title.get("event_time") or item.get("event_time") or item.get("recorded_time")
                     or item.get("report_time") or report.get("time") or src_report.get("time")
                     or item.get("time") or "").strip()
    timezone_value = str(parsed_title.get("timezone") or item.get("recorded_timezone") or item.get("timezone") or item.get("report_timezone") or report.get("timezone") or src_report.get("timezone")
                         or src.get("timezone") or src.get("report_timezone") or "").upper()
    source_tag = "youtube_title" if (parsed_title.get("node_name") or parsed_title.get("event_date") or parsed_title.get("event_time")) else "metadata_fallback"
    if not parsed_title.get("event_date") and date_value:
        source_tag += "+metadata_date"
    if not parsed_title.get("event_time") and time_value:
        source_tag += "+metadata_time"
    if not parsed_title.get("node_name") and canonical_source_node:
        source_tag += "+configured_node_alias_from_title"

    # Preserve the clock, normalize separator/padding, and never invent a zone.
    normalized_time = None
    if time_value:
        match = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})(?:\s*(WIB|WITA|WIT))?\s*", time_value, re.I)
        if match and int(match.group(1)) < 24 and int(match.group(2)) < 60:
            normalized_time = f"{int(match.group(1)):02d}:{int(match.group(2)):02d}"
            if match.group(3):
                timezone_value = match.group(3).upper()
        else:
            normalized_time = None
    traffic_raw = (item.get("recorded_traffic") or parsed_title.get("traffic_condition")
                   or item.get("traffic") or item.get("report_traffic") or report.get("traffic")
                   or src_report.get("traffic") or "")
    from ..services.metadata_normalization import normalize_traffic_condition
    traffic = normalize_traffic_condition(traffic_raw)
    from ..services.monitoring_intelligence import format_canonical_title
    canonical_title = format_canonical_title(str(location), normalized_time, date_value, str(traffic), timezone_value)
    weekday_value = parsed_title.get("weekday")
    if date_value:
        try:
            from datetime import date as _date
            weekday_value = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")[_date.fromisoformat(date_value).weekday()]
        except ValueError:
            pass
    return {
        "location": clean_component(str(location)) or "TanpaLokasi",
        "date": date_value or None, "time": normalized_time,
        "traffic": str(traffic or "Tidak Teridentifikasi"), "timezone": timezone_value or None,
        "weekday": weekday_value, "canonical_title": canonical_title,
        # A valid numeric date outranks a mistyped weekday word. The weekday is
        # recalculated from that date and the original mismatch remains a warning.
        "canonical_title_complete": bool(date_value and normalized_time and parsed_title.get("node_identity_accepted")),
        "node_identity_confidence": float(parsed_title.get("node_identity_confidence") or 0.0),
        "node_identity_threshold": float(parsed_title.get("node_identity_threshold") or 0.85),
        "node_identity_accepted": bool(parsed_title.get("node_identity_accepted")),
        "node_identity_method": parsed_title.get("node_identity_method"),
        "node_identity_matched_alias": parsed_title.get("node_identity_matched_alias"),
        "monitoring_recognition": {**parsed_title, "canonical_title": canonical_title},
        "name_source": source_tag,
        "original_youtube_title": str(item.get("title") or item.get("source_title_raw") or ""),
        "recorded_timezone_original": str(item.get("recorded_timezone") or ""),
    }


def _youtube_monitoring_metadata(item: dict, source: dict | None = None) -> dict:
    """Return normalized monitoring fields independently of drone keyword screening."""
    from ..services.monitoring_intelligence import normalize_monitoring_title
    src = source or {}
    aliases, alias_map, canonical = _youtube_node_identity_inputs(item, src)
    return normalize_monitoring_title(
        str(item.get("title") or item.get("source_title_raw") or ""),
        node_keywords=aliases, node_alias_map=alias_map, canonical_node_name=canonical,
        source_timezone=str(item.get("recorded_timezone") or item.get("timezone") or item.get("report_timezone")
                            or src.get("timezone") or src.get("report_timezone") or "") or None,
        description=str(item.get("description") or ""),
        channel_title=str(item.get("channel_title") or item.get("uploader") or ""))



def _youtube_queue_order_key(item: dict, source: dict | None = None, priority_cfg: dict | None = None) -> tuple:
    """Order durable source downloads critical-first, then oldest-first per tier.

    Historical inventory is paged oldest-first and the download drain must not
    reverse that history on every cycle. A deterministic node rank puts critical
    and ordinary-priority transport nodes ahead of normal nodes; within each tier,
    event date/time are ascending so repeated 25-item cycles advance continuously.
    Publication time is only a fallback chronology key, never an event-date source.
    """
    row = item if isinstance(item, dict) else {}
    src = source if isinstance(source, dict) else {}
    monitoring = row.get("monitoring_metadata") if isinstance(row.get("monitoring_metadata"), dict) else {}
    identity = row.get("node_identity") if isinstance(row.get("node_identity"), dict) else {}
    report = row.get("report_metadata") if isinstance(row.get("report_metadata"), dict) else {}
    values = [
        monitoring.get("node_name"), identity.get("node_name"), row.get("node_name"),
        row.get("canonical_node_name"), row.get("location_label"), row.get("title"),
        row.get("source_title_raw"), row.get("standard_filename"), report.get("location"),
        src.get("canonical_node_name"), src.get("node_master_name"), src.get("location_label"),
    ]
    values.extend([x for x in (row.get("node_keywords") or []) if isinstance(x, str)])
    try:
        from ..services.monitoring_dashboard import priority_rank_for_values
        node_rank = int(priority_rank_for_values(*values, cfg=priority_cfg))
    except Exception:
        node_rank = 999
    published = str(row.get("published_at") or row.get("release_timestamp") or "")
    event_date = str(monitoring.get("event_date") or row.get("event_date") or row.get("recorded_date")
                     or row.get("report_date") or report.get("date") or "")[:10]
    if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", event_date):
        event_date = published[:10] if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", published[:10]) else "9999-12-31"
    event_time = str(monitoring.get("event_time") or row.get("event_time") or row.get("recorded_time")
                     or row.get("report_time") or report.get("time") or "")[:5]
    if not re.fullmatch(r"\d{2}:\d{2}", event_time):
        event_time = published[11:16] if re.fullmatch(r"\d{2}:\d{2}", published[11:16]) else "99:99"
    return (node_rank, event_date, event_time, published,
            str(row.get("queued_at") or ""), str(row.get("video_id") or ""))


def _apply_canonical_youtube_identity(item: dict, source: dict | None = None) -> dict:
    """Apply node identity and event metadata as independent, auditable states."""
    if not isinstance(item, dict):
        return item
    src = source or {}
    raw_title = str(item.get("source_title_raw") or item.get("title") or item.get("youtube_title_raw") or "")
    item.setdefault("source_title_raw", raw_title)
    parse_item = {**item, "title": raw_title}
    monitoring = _youtube_monitoring_metadata(parse_item, src)
    event = _youtube_event_fields(parse_item, src)
    identity = _identify_youtube_node_from_title(raw_title, parse_item, src)
    confidence = float(identity.get("confidence") or 0.0)
    accepted = bool(identity.get("identified") and confidence >= 0.85)
    source_match_accepted = _youtube_node_match_accepted(identity, parse_item, src)
    identity_record = {
        "status": "identified" if accepted else ("ambiguous" if identity.get("ambiguous") else "needs_review"),
        "node_name": identity.get("node_name") if accepted else None,
        "source_match_accepted": source_match_accepted,
        "download_eligible_by_node": source_match_accepted,
        "confidence": round(confidence, 3), "threshold": 0.85,
        "matched_alias": identity.get("matched_alias"), "method": identity.get("method"),
        "source_field": "video_title", "ambiguous": bool(identity.get("ambiguous")),
        "reason": identity.get("reason"),
        "confidence_type": "deterministic_name_similarity_not_AI_probability",
    }
    item["node_identity"] = identity_record
    item["node_identity_confidence"] = round(confidence, 3)
    item["node_identity_status"] = identity_record["status"]
    item["metadata_completeness_status"] = "complete" if event.get("canonical_title_complete") else "incomplete"
    item["monitoring_metadata"] = {**(item.get("monitoring_metadata") or {}), **monitoring,
                                   "canonical_title": event.get("canonical_title"),
                                   "canonical_title_complete": bool(event.get("canonical_title_complete")),
                                   "node_identity": identity_record}
    item["canonical_title"] = event.get("canonical_title")
    item["canonical_title_complete"] = bool(event.get("canonical_title_complete"))
    # A node can already be identified while event date/time or traffic condition
    # is still pending. Do not conflate these statuses in the UI or queue.
    item["canonical_title_status"] = "identified" if accepted else "provisional"
    item["display_title"] = item["canonical_title"] or raw_title or f"Video YouTube {item.get('video_id') or ''}".strip()
    item["standard_identity_key"] = _youtube_standard_identity_key(parse_item, src)
    item["standard_filename"] = _youtube_download_base_name(parse_item, src) + ".mp4"
    item["standard_filename_status"] = "node_identified" if accepted else "provisional"
    item["identity_applied_at"] = _now()
    item["identity_schema"] = "transport_canonical_v3"
    return item


def _youtube_download_base_name(item: dict, source: dict) -> str:
    """Downloader basename: DD.MM_HH.MM_Lokasi_Lalin.

    Event date/time are taken only from title or explicit source/report metadata;
    publication timestamps and the machine clock are never substituted.
    """
    from ..downloader.naming import build_base_name
    fields = _youtube_event_fields(item, source)
    return build_base_name(
        str(fields.get("date") or "").strip() or None,
        str(fields.get("time") or "").strip() or None,
        str(fields.get("location") or "").strip() or "SimpulBelumTeridentifikasi",
        str(fields.get("traffic") or "").strip() or "Tidak Teridentifikasi",
    )


def _register_youtube_download(path: str | Path, item: dict, source: dict, source_type: str) -> dict | None:
    """Register a downloaded source immediately in both Downloader and shared media DB."""
    file_path = Path(path).expanduser().resolve()
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        log.error("File YouTube tidak ditemukan/kosong saat registrasi pustaka media: %s", file_path)
        return None

    published = str(item.get("published_at") or item.get("live_start") or "")
    event = _youtube_event_fields(item, source)
    monitoring = _youtube_monitoring_metadata(item, source)
    event_fields = _youtube_event_fields(item, source)
    report_metadata = item.get("report_metadata") if isinstance(item.get("report_metadata"), dict) else (source.get("report_metadata") if isinstance(source.get("report_metadata"), dict) else {})
    official_statistics = (source.get("official_statistics") if isinstance(source.get("official_statistics"), dict) else
                           item.get("official_statistics") if isinstance(item.get("official_statistics"), dict) else
                           report_metadata.get("official_statistics") if isinstance(report_metadata.get("official_statistics"), dict) else {})
    strategy_source_record = source.get("strategy_source_record") if isinstance(source.get("strategy_source_record"), dict) else item.get("strategy_source_record") if isinstance(item.get("strategy_source_record"), dict) else {}
    strategy_location_record = source.get("strategy_location_record") if isinstance(source.get("strategy_location_record"), dict) else item.get("strategy_location_record") if isinstance(item.get("strategy_location_record"), dict) else {}
    passengers = official_statistics.get("passengers", item.get("passengers"))
    vehicles = official_statistics.get("vehicles", item.get("vehicles"))
    monitoring = {**monitoring, "canonical_title": event_fields.get("canonical_title"),
                  "canonical_title_complete": event_fields.get("canonical_title_complete", False),
                  "event_key": _youtube_standard_identity_key(item, source)}
    event_date_source = "youtube_title_or_metadata_fallback" if monitoring.get("event_date") else None
    is_one_shot = bool(source.get("ephemeral_one_shot"))
    meta = {
        "source_manager_type": str(source.get("source_manager_type") or ("whatsapp_report" if is_one_shot else "youtube")),
        "source_manager_id": str(source.get("source_manager_id") or ("" if is_one_shot else str(source.get("source_id") or ""))),
        "source_video_id": str(item.get("video_id") or ""),
        "video_id": str(item.get("video_id") or ""),
        "source_label": (("PostgreSQL Strategi · video satuan" if str(source.get("source_manager_type") or "") == "strategy_postgresql"
                          else "WhatsApp · video satuan") if is_one_shot
                        else str(source.get("label") or source.get("source_url") or "YouTube")),
        "source_scope": str(source.get("scope") or "auto"),
        "source_media_type": source_type,
        "location": event["location"], "date": event["date"], "published_at": published or None,
        "time": event["time"], "traffic": event["traffic"],
        "official_statistics": dict(official_statistics), "passengers": passengers, "vehicles": vehicles,
        "strategy_source_record": dict(strategy_source_record), "strategy_location_record": dict(strategy_location_record),
        "name_source": event["name_source"], "original_youtube_title": event["original_youtube_title"],
        "recorded_timezone_original": event["recorded_timezone_original"],
        "event_timezone": monitoring.get("timezone"), "event_date": monitoring.get("event_date"),
        "canonical_title": event_fields.get("canonical_title"),
        "canonical_title_complete": bool(event_fields.get("canonical_title_complete")),
        "recognition_status": monitoring.get("recognition_status", "not_identified"),
        "event_date_source": event_date_source, "monitoring_recognition": monitoring,
        "title": str(item.get("title") or file_path.stem),
        "channel_title": str(item.get("channel_title") or ""),
        "description": str(item.get("description") or ""),
        "url_original": "" if is_one_shot else str(item.get("watch_url") or ""),
        "report_date": event["date"] or published[:10] or None,
        "auto_process": bool(source.get("auto_process", True)),
        "metadata_screening_enabled": bool(source.get("metadata_screening_enabled", True)),
        "metadata_screening": item.get("metadata_screening") or _youtube_metadata_screening(item, source),
        "source_name_match": dict(item.get("source_name_match") or {}),
        "download_preflight_screening": dict(item.get("download_preflight_screening") or {}),
        "download_postflight_screening": dict(item.get("download_postflight_screening") or {}),
        "analysis_eligibility": dict(item.get("analysis_eligibility") or {}),
        "analysis_pipeline": {"queue": "ai_analysis_queue", "status": "queued_for_discovery",
                              "started": False, "detail": "File terdaftar pada pustaka media; AI Analysis akan menemukannya pada siklus ini."},
        "report_metadata": dict(report_metadata),
        "report_imported": bool(item.get("report_metadata") or source.get("report_metadata") or source.get("created_from_report")),
        "source_scope": str(source.get("scope") or ""),
        "event_date": event.get("date"), "event_time": event.get("time"),
        "source_origin": str(source.get("source_origin") or ("whatsapp_report" if source.get("created_from_report") else "youtube_source")),
        "source_one_shot": is_one_shot, "is_live_archive": bool(item.get("is_live_archive")),
    }
    if is_one_shot:
        # No submitted video, parent-channel, uploader, or playlist URLs reach either index.
        meta = _strip_persisted_source_urls(meta)
        meta["url_original"] = ""

    if _DOWNLOAD_MANAGER is not None:
        try:
            _DOWNLOAD_MANAGER.register_external_download(
                file_path, url=meta.get("url_original") or "", metadata=meta,
                quality=int(source.get("download_quality", 1080) if source.get("download_quality") is not None else 1080),
                note="Unduhan otomatis dari sumber YouTube; file fisik dipakai bersama oleh Downloader dan Trimmer.",
            )
        except (BatchError, OSError, ValueError) as exc:
            log.exception("Registrasi riwayat Downloader gagal untuk %s: %s", file_path, exc)
    else:
        log.warning("Riwayat Downloader belum terikat; file tetap dicoba masuk ke pustaka media: %s", file_path)

    # The former external-download path wrote only the Downloader JSON history.
    # That delayed the media_library/Trimmer mirror until restart, so the AI
    # queue could not find the just-downloaded file. Register immediately and
    # idempotently; this also makes the file visible to Transport Intelligence.
    registered = None
    try:
        from ..services.media_library_service import register_download
        registered = register_download(file_path, meta, report_date=meta.get("report_date"))
    except Exception as exc:
        log.exception("Registrasi pustaka media bersama gagal untuk %s: %s", file_path, exc)
    trimmer = None
    if isinstance(registered, dict):
        registered_meta = registered.get("metadata") if isinstance(registered.get("metadata"), dict) else registered.get("metadata_json")
        if isinstance(registered_meta, str):
            try: registered_meta = json.loads(registered_meta or "{}")
            except (TypeError, ValueError): registered_meta = {}
        if isinstance(registered_meta, dict):
            trimmer = registered_meta.get("automatic_trimmer")
    source_video = None
    try:
        from ..database import db
        source_video = db.query_one("SELECT id,path FROM source_videos WHERE lower(path)=lower(?) ORDER BY id LIMIT 1", (str(file_path),))
    except Exception:
        source_video = None
    return {
        "path": str(file_path), "filename": file_path.name,
        "size_bytes": int(file_path.stat().st_size),
        "media_library_id": int((registered or {}).get("id") or 0) or None,
        "source_video_id": int((source_video or {}).get("id") or 0) or None,
        "automatic_trimmer": dict(trimmer or {"status": "queued_retry", "reason": "Trimmer receipt belum tersedia; gunakan rekonsiliasi Media Library."}),
    }


VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")


def _root() -> Path:
    p = paths.data / "source_manager"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _read_json(name: str, default: Any) -> Any:
    p = _root() / name
    legacy_tmp = p.with_suffix(p.suffix + ".tmp")
    # Recover a complete legacy fixed-name temp left behind by the old writer
    # when Windows denied its final os.replace. Never adopt malformed/partial JSON.
    try:
        if legacy_tmp.is_file():
            target_mtime = p.stat().st_mtime_ns if p.exists() else -1
            temp_mtime = legacy_tmp.stat().st_mtime_ns
            if temp_mtime > target_mtime:
                recovered = json.loads(legacy_tmp.read_text(encoding="utf-8"))
                atomic_write_json(p, recovered)
                log.warning("Memulihkan %s dari temporary legacy yang tertinggal.", name)
            legacy_tmp.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError) as exc:
        log.warning("Temporary legacy %s belum dapat dipulihkan; config utama tetap dipakai: %s", name, exc)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # A corrupt/temporarily locked inventory must not be replaced by an
        # empty default on the next settings write. Keep the original bytes in
        # place and fail closed so the operator can restore/retry the file.
        log.exception("State sumber %s ada tetapi tidak dapat dibaca; file asli dipertahankan.", p)
        raise RuntimeError(f"File {p.name} ada tetapi tidak dapat dibaca ({type(exc).__name__}). File asli dipertahankan; tidak memakai inventaris kosong.") from exc


def _write_json(name: str, value: Any) -> None:
    """Persist source inventory safely when workers/API/processes write concurrently."""
    p = _root() / name
    try:
        atomic_write_json(p, value)
    except OSError as exc:
        log.exception("Gagal menyimpan state sumber %s", p)
        raise OSError(f"Tidak dapat menyimpan {p.name}: {exc}") from exc


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _config() -> dict:
    default = {
        "youtube": {"enabled": False, "poll_interval_minutes": 60, "channels": [], "videos": [], "sources": [],
                    "node_keywords": [], "max_downloads_per_hour": 0, "target_downloads_per_hour": 25},
        "institution": {"enabled": False, "name": "", "endpoint_url": "", "method": "GET",
                       "allow_private_network": False,
                       "auth_type": "none", "auth_header": "Authorization", "items_path": "items",
                       "poll_interval_minutes": 60,
                       "auto_download_direct_media": False, "trusted_media_hosts": [], "media_max_mb": 20480,
                       "field_mapping": {"date": "date", "time": "time", "location": "location",
                                         "traffic": "traffic", "video_url": "video_url", "description": "description"}},
        "folder": {"root": "", "pattern": "Pemantauan_{day}_{date}_{location}",
                   "subfolders": ["00 Exports", "01 Script Working Files", "02 RAW", "03 MUSIC",
                                  "04 Graphics", "06 SFX", "07 Templates"]}
    }
    config_path = _root() / "config.json"
    current = _read_json("config.json", default)
    changed = False
    if not isinstance(current, dict):
        if config_path.exists():
            raise RuntimeError("config.json inventaris sumber berisi struktur yang tidak dikenal; file asli dipertahankan dan tidak diganti dengan konfigurasi kosong.")
        current = {key: (value.copy() if isinstance(value, dict) else value) for key, value in default.items()}
        changed = True
    for key, value in default.items():
        if key not in current:
            current[key] = value.copy() if isinstance(value, dict) else value
            changed = True
    # Merge nested defaults without serializing the potentially large video inventory
    # on every API request merely to detect configuration migrations.
    for section, section_defaults in default.items():
        if not isinstance(current.get(section), dict):
            current[section] = section_defaults.copy()
            changed = True
        for key, value in section_defaults.items():
            if key not in current[section]:
                current[section][key] = value.copy() if isinstance(value, dict) else value
                changed = True
    # Rev135.9: hourly download count is a throughput target, not a hard cap.
    # Migrate legacy 10–100/hour caps to 0 (unlimited); resource admission,
    # upstream backoff, disk/RAM/CPU gates and rights checks remain authoritative.
    if current["youtube"].get("max_downloads_per_hour") != 0:
        current["youtube"]["max_downloads_per_hour"] = 0
        changed = True
    try:
        hourly_target = int(current["youtube"].get("target_downloads_per_hour") or 25)
    except (TypeError, ValueError):
        hourly_target = 25
    safe_hourly_target = max(25, min(100, hourly_target))
    if current["youtube"].get("target_downloads_per_hour") != safe_hourly_target:
        current["youtube"]["target_downloads_per_hour"] = safe_hourly_target
        changed = True
    if not current["youtube"].get("download_capacity_rev115"):
        current["youtube"]["download_capacity_rev115"] = True
        changed = True
    current["youtube"]["download_capacity_rev74"] = True

    # Rev74: WhatsApp source expansion is Streams/live only; manual playlists remain supported.
    # This migration is deliberately non-destructive: existing source rows,
    # download history and completed files are preserved.
    youtube_cfg = current["youtube"]
    if not youtube_cfg.get("rev68_whatsapp_source_containers_enabled"):
        youtube_cfg["rev68_whatsapp_source_containers_enabled"] = True
        youtube_cfg["source_intake_policy"] = "per_video_multi_evidence_queue"
        changed = True

    # Rev114: normalize the persisted node registry and location labels. The
    # publisher/channel label remains in `label`; it is never copied to location_label.
    youtube_cfg = current.get("youtube", {})
    for registry_key in ("node_keywords",):
        raw_registry = youtube_cfg.get(registry_key) or []
        if isinstance(raw_registry, str):
            raw_registry = [part.strip() for part in re.split(r"[;,|]", raw_registry) if part.strip()]
        normalized_registry = []
        for value in raw_registry if isinstance(raw_registry, (list, tuple, set)) else []:
            normalized = _canonical_node_alias_value(value)
            if normalized and normalized.casefold() not in {x.casefold() for x in normalized_registry}:
                normalized_registry.append(normalized)
        if normalized_registry != raw_registry:
            youtube_cfg[registry_key] = normalized_registry[:100]
            changed = True
    # Rev.20: migrate legacy monitoring preferences once, while preserving later opt-outs.
    for source in current.get("youtube", {}).get("sources", []):
        if not isinstance(source, dict):
            continue
        normalized_location_label = _canonical_transport_location_label(
            source.get("location_label"), allow_unmarked=True)
        if source.get("location_label") != normalized_location_label:
            source["location_label"] = normalized_location_label
            changed = True
        raw_keywords = source.get("node_keywords") or []
        if isinstance(raw_keywords, str):
            raw_keywords = [part.strip() for part in re.split(r"[;,|]", raw_keywords) if part.strip()]
        normalized_keywords = []
        for value in raw_keywords if isinstance(raw_keywords, (list, tuple, set)) else []:
            normalized = _canonical_node_alias_value(value)
            if normalized and normalized.casefold() not in {x.casefold() for x in normalized_keywords}:
                normalized_keywords.append(normalized)
        if normalized_keywords != raw_keywords:
            source["node_keywords"] = normalized_keywords[:100]
            changed = True
        for map_key in ("node_alias_map", "node_aliases_map"):
            alias_map = source.get(map_key)
            if isinstance(alias_map, dict):
                normalized_map = {}
                for alias, canonical_value in alias_map.items():
                    normalized_value = _canonical_node_alias_value(canonical_value)
                    if normalized_value:
                        normalized_map[str(alias).strip()[:120]] = normalized_value
                if normalized_map != alias_map:
                    source[map_key] = normalized_map
                    changed = True
        if source.get("canonical_node_name"):
            normalized_canonical = _canonical_node_alias_value(source.get("canonical_node_name"))
            if source.get("canonical_node_name") != normalized_canonical:
                source["canonical_node_name"] = normalized_canonical
                changed = True
        if source.get("created_from_report") and source.get("scope") == "streams":
            if source.get("discover_channel_playlists") is not False:
                source["discover_channel_playlists"] = False
                changed = True
            source["max_channel_playlists"] = 0
        if source.get("created_from_report") and source.get("scope") == "playlist":
            # Legacy WhatsApp-created playlist rows are disabled; manually added playlists remain supported.
            source["enabled"] = False
            source["auto_download_youtube"] = False
            source["whatsapp_playlist_retired"] = True
            source["metadata_status"] = "disabled"
            source["metadata_stage"] = "Dinonaktifkan: parser WhatsApp hanya memantau Streams/live"
            changed = True
        if not source.get("download_quality_policy_rev13561"):
            # New automatic downloads default to a 1080p ceiling. Keep any
            # previously saved explicit choice (including 0 = unrestricted).
            if source.get("download_quality") is None:
                source["download_quality"] = 1080
            source["download_quality_policy_rev1359"] = True
            source["download_quality_policy_rev13561"] = True
            changed = True
        if not source.get("download_preferences_rev20"):
            source["auto_download_youtube"] = True
            source["rights_confirmed"] = True
            source.setdefault("auto_process", True)
            source.setdefault("max_downloads_per_run", 25)
            source["download_preferences_rev20"] = True
            changed = True
        try:
            normalized_delay = max(5, min(60, int(source.get("download_delay_seconds", 8) or 8)))
        except (TypeError, ValueError):
            normalized_delay = 8
        if source.get("download_delay_seconds") != normalized_delay:
            source["download_delay_seconds"] = normalized_delay
            changed = True
        source["max_downloads_per_run"] = max(1, min(100, int(source.get("max_downloads_per_run", 25) or 25)))
        source["max_channel_playlists"] = max(1, min(5000, int(source.get("max_channel_playlists", 1000) or 1000)))
        # Revisions of a live/playlist upload are checked within the next 15 min.
        minimum_poll = 10 if source.get("scope") in {"streams", "playlist"} else 5
        try:
            poll = int(source.get("poll_interval_minutes", minimum_poll) or minimum_poll)
        except (TypeError, ValueError):
            poll = minimum_poll
        source["poll_interval_minutes"] = max(minimum_poll, min(1440, poll))
        # Rev43 uses bounded incremental discovery. A zero scan limit means
        # "unbounded" (up to 50,000) in the extractor and is never a safe default.
        if source.get("created_from_report") and source.get("metadata_full_backfill") and not source.get("metadata_full_backfill_explicit"):
            source["metadata_full_backfill"] = False
            source["max_scan"] = 100
            source["max_scan_full_history_explicit"] = False
            source["metadata_status"] = "queued"
            source["metadata_stage"] = "Discovery bertahap · 100 kandidat per siklus, histori berlanjut otomatis"
            source["last_attempt_at"] = None
            changed = True
        try:
            legacy_scan = int(source.get("max_scan") or 0)
        except (TypeError, ValueError):
            legacy_scan = 0
        if "max_scan" not in source or (legacy_scan == 0 and not source.get("max_scan_full_history_explicit")):
            source["max_scan"] = 100
            changed = True
        if "metadata_screening_enabled" not in source:
            source["metadata_screening_enabled"] = True
            changed = True
        # Remove the retired aerial-viewpoint gate from old source preferences.
        if "require_visual_drone_check" in source or "legacy_visual_preflight_retired" in source:
            source.pop("require_visual_drone_check", None)
            source.pop("legacy_visual_preflight_retired", None)
            changed = True
        # Rev58: manually maintained playlist/Streams URLs are operator-verified
        # source containers. Do not reject the whole source by channel keywords;
        # apply relevance only to each discovered video. Derived/report sources keep
        # their existing stricter provenance gates.
        if (source.get("scope") in {"streams", "playlist", "channel"} and source.get("source_url")
                and not source.get("discovered_from_source_id") and not source.get("created_from_report")
                and not source.get("report_imported")):
            if source.get("source_verified_by_user") is not True:
                source["source_verified_by_user"] = True
                changed = True
            if source.get("metadata_drone_only") is not False:
                source["metadata_drone_only"] = False
                changed = True
            if source.get("require_node_match") is not False:
                source["require_node_match"] = False
                changed = True
            if source.get("metadata_screening_enabled") is not True:
                source["metadata_screening_enabled"] = True
                changed = True
        if source.get("scope") == "auto" and source.get("source_url"):
            try:
                resolved_scope = youtube_source_service.classify_source(source["source_url"], "auto")[0]
                if source.get("scope") != resolved_scope:
                    source["scope"] = resolved_scope
                    changed = True
            except Exception:
                pass
        # Rev41 narrows durable channel monitoring to Streams/live and playlists.
        # Migrate old channel-tab sources; never continue inventorying the broad Videos tab.
        if source.get("scope") == "channel" and source.get("source_url"):
            try:
                _, streams_url = _youtube_channel_video_stream_urls(source.get("source_url"))
                source["scope"] = "streams"
                source["source_url"] = streams_url
                source["source_key"] = _canonical_source_key(streams_url, "streams", source.get("date_from"), source.get("date_to"))
                source["poll_interval_minutes"] = 10
                source["metadata_backfill_next_index"] = 1
                source["metadata_backfill_scanned_total"] = 0
                source["metadata_backfill_cycle"] = 0
                source["metadata_backfill_complete"] = False
                source["metadata_history_complete"] = False
                source["known_video_ids"] = []
                source["last_checked_at"] = None
                source["last_attempt_at"] = None
                source["metadata_status"] = "queued"
                source["metadata_stage"] = "Migrasi Rev41 ke tab Streams/live"
                source["label"] = (str(source.get("label") or "Channel") + " · Streams/live")[:160]
                source["rev41_channel_scope_migrated"] = True
                changed = True
            except Exception as exc:
                source["enabled"] = False
                source["rev41_migration_error"] = str(exc)[:240]
                changed = True
        # Rev43 removes broad search and the parent Videos tab from durable inventory.
        if source.get("scope") == "search":
            source["enabled"] = False
            source["auto_download_youtube"] = False
            source["legacy_scope_excluded_rev43"] = True
            source["legacy_scope_exclusion_reason"] = "Inventaris persisten dibatasi ke Streams/live dan playlist."
            changed = True
        # Old persistent one-video sources are disabled; one-video inspections are now ephemeral.
        if source.get("scope") == "video":
            playlist_id = _youtube_playlist_id(str(source.get("source_url") or ""))
            if playlist_id:
                playlist_url = f"https://www.youtube.com/playlist?list={playlist_id}"
                source["scope"] = "playlist"
                source["source_url"] = playlist_url
                source["source_key"] = _canonical_source_key(playlist_url, "playlist", source.get("date_from"), source.get("date_to"))
                source["known_video_ids"] = []
                source["last_checked_at"] = None
                source["last_attempt_at"] = None
                source["metadata_status"] = "queued"
                source["rev41_video_scope_migrated_to_playlist"] = True
            else:
                source["enabled"] = False
                source["auto_download_youtube"] = False
                source["auto_download_authorized_media"] = False
                source["legacy_single_video_not_monitored"] = True
            changed = True
    # Persistent Streams/playlist history uses resumable pages: 100 candidates
    # per worker cycle, with a durable cursor and no cumulative discovery ceiling.
    # The max_scan field is retained as a compatibility field, but is always 100.
    for source in current.get("youtube", {}).get("sources", []):
        if not isinstance(source, dict):
            continue
        scope = str(source.get("scope") or "").casefold()
        if scope not in {"streams", "playlist"}:
            continue
        if source.get("max_scan") != 100:
            source["max_scan"] = 100
            changed = True
        if source.get("max_scan_full_history_explicit") is not False:
            source["max_scan_full_history_explicit"] = False
            changed = True
        has_staged_cursor = any(key in source for key in (
            "metadata_backfill_next_index", "metadata_backfill_scanned_total", "metadata_backfill_cycle"
        ))
        if "metadata_backfill_complete" not in source:
            # A legacy "history complete" flag may merely mean the old first
            # 100-result request completed. It is not proof that all pages were
            # walked. Reset legacy records to position 1; duplicate videos are
            # deduplicated by video_id, while this avoids permanently skipping
            # every page after the first.
            source["metadata_backfill_complete"] = False
            source["metadata_history_complete"] = False
            source["metadata_backfill_next_index"] = 1
            source["metadata_backfill_scanned_total"] = 0
            source["metadata_backfill_cycle"] = 0
            source["metadata_backfill_legacy_reset"] = True
            changed = True
        elif not source.get("metadata_backfill_complete") and not has_staged_cursor:
            # Also repair configs already migrated by an intermediate build that
            # wrote the new boolean but did not persist a staged cursor.
            source["metadata_backfill_complete"] = False
            if source.get("metadata_history_complete"):
                source["metadata_history_complete"] = False
            changed = True
        if not has_staged_cursor and source.get("metadata_history_complete"):
            source["metadata_history_complete"] = False
            changed = True
        try:
            cursor = max(1, int(source.get("metadata_backfill_next_index") or 1))
        except (TypeError, ValueError):
            cursor = 1
        if source.get("metadata_backfill_next_index") != cursor:
            source["metadata_backfill_next_index"] = cursor
            changed = True
        try:
            cumulative = max(0, int(source.get("metadata_backfill_scanned_total") or 0))
        except (TypeError, ValueError):
            cumulative = 0
        if source.get("metadata_backfill_scanned_total") != cumulative:
            source["metadata_backfill_scanned_total"] = cumulative
            changed = True
        if "metadata_backfill_cycle" not in source:
            source["metadata_backfill_cycle"] = 0
            changed = True
        min_poll = 10
        try:
            poll = int(source.get("poll_interval_minutes") or min_poll)
        except (TypeError, ValueError):
            poll = min_poll
        safe_poll = max(min_poll, min(1440, poll))
        if source.get("poll_interval_minutes") != safe_poll:
            source["poll_interval_minutes"] = safe_poll
            changed = True
    # Rev68: preserve every historical row and do not reapply a title-only gate.
    # A video linked to an active Streams/playlist container must remain visible to
    # its per-video multi-evidence worker even while title, metadata, LLM or visual
    # identity is still pending. Unlinked historical rows remain archive-only.
    source_rows = current.get("youtube", {}).get("sources", [])
    persistent_source_ids = {str(row.get("source_id")) for row in source_rows
                             if isinstance(row, dict) and row.get("source_id")
                             and row.get("scope") in {"streams", "playlist"}}
    videos = current.get("youtube", {}).get("videos", [])
    if isinstance(videos, list):
        retained_videos = []
        for video in videos:
            if not isinstance(video, dict):
                continue
            linked_ids = {str(x) for x in (video.get("source_ids") or []) if x}
            if video.get("source_id"):
                linked_ids.add(str(video.get("source_id")))
            linked_to_active_source = bool(linked_ids.intersection(persistent_source_ids))
            if linked_to_active_source and video.pop("legacy_history_only", None) is not None:
                video.pop("legacy_history_reason", None)
                changed = True
            retained_videos.append(video)
        if retained_videos != videos:
            current["youtube"]["videos"] = retained_videos
            changed = True
    if changed:
        _write_json("config.json", current)
    return current


def reset_legacy_youtube_source_history_once() -> dict:
    """Rev95: clear prior-version source URL history once, preserving downloaded media.

    The operator explicitly requested a clean source-management start. This removes
    old source containers, per-video source jobs, URL queues and decision history,
    but does not delete downloaded video files or the shared Media Library.
    A marker prevents later startups from clearing newly added sources.
    """
    marker = _root() / "rev95_source_history_reset.json"
    if marker.is_file():
        try:
            return json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    cfg = _config()
    youtube = cfg.setdefault("youtube", {})
    removed = {
        "sources": len(youtube.get("sources") or []),
        "videos": len(youtube.get("videos") or []),
        "channels": len(youtube.get("channels") or []),
    }
    youtube["sources"] = []
    youtube["videos"] = []
    youtube["channels"] = []
    youtube["enabled"] = False
    youtube["source_history_reset_rev95"] = True
    _write_json("config.json", cfg)

    cleared_files = []
    for name, default in (
        ("youtube_report_video_jobs.json", {}),
        ("youtube_download_queue.json", []),
        ("youtube_media_pending.json", []),
        ("youtube_pending_downloads.json", []),
        ("youtube_video_decisions.json", []),
        ("suppressed_video_ids.json", {}),
        ("youtube_source_cleanup_log.json", []),
    ):
        _write_json(name, default)
        cleared_files.append(name)
    archive = _root() / "youtube_download_archive.txt"
    archive.write_text("", encoding="utf-8")
    cleared_files.append("youtube_download_archive.txt")
    try:
        db.execute("DELETE FROM source_video_jobs")
        removed["sqlite_source_video_jobs"] = int(db.scalar("SELECT changes()") or 0)
    except Exception as exc:
        log.warning("Pembersihan source_video_jobs SQLite ditunda: %s", exc)
        removed["sqlite_source_video_jobs"] = 0
    result = {"version": 95, "completed_at": _now(), "removed": removed,
              "cleared_files": cleared_files, "downloaded_media_preserved": True}
    atomic_write_json(marker, result)
    log.warning("Rev95 source history reset completed: %s", result)
    return result


def _credentials() -> dict:
    return _read_json("credentials.json", {"institution_token": ""})


def _save_credentials(data: dict) -> None:
    _write_json("credentials.json", data)
    try:
        os.chmod(_root() / "credentials.json", 0o600)
    except OSError:
        pass


def _safe_url(url: str, require_https: bool = True, allow_private: bool = False) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ({"https"} if require_https else {"http", "https"}) or not parsed.hostname:
        raise HTTPException(400, "URL harus menggunakan HTTPS (atau HTTP bila akses intranet diaktifkan) dan memiliki host yang valid.")
    if parsed.username or parsed.password:
        raise HTTPException(400, "Jangan menaruh username/password di dalam URL.")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified or (ip.is_private and not allow_private):
                raise HTTPException(400, "Alamat API lokal/private ditolak. Aktifkan izin intranet hanya bila endpoint memang milik instansi.")
    except socket.gaierror:
        # The later request reports DNS errors; do not silently accept IP literals.
        try:
            ip = ipaddress.ip_address(parsed.hostname)
            if not ip.is_global and (not allow_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified):
                raise HTTPException(400, "Alamat IP private/lokal tidak diizinkan tanpa opsi intranet.")
        except ValueError:
            pass
    return parsed


def _http_json(url: str, headers: dict | None = None, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "DroneVideoPlatform/3.1", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise HTTPException(413, "Respons API lebih besar dari batas 4 MB.")
            try:
                data = json.loads(raw.decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError):
                raise HTTPException(502, "Respons endpoint bukan JSON UTF-8 yang valid.")
            if not isinstance(data, dict):
                raise HTTPException(502, "Respons API harus berupa objek JSON.")
            return data
    except urllib.error.HTTPError as exc:
        body = exc.read(1000).decode("utf-8", "replace")
        raise HTTPException(502, f"API mengembalikan HTTP {exc.code}: {body}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise HTTPException(502, f"Tidak dapat menghubungi API: {exc}")


def _youtube_video_id(url: str) -> str:
    p = urllib.parse.urlparse(url.strip())
    host = (p.hostname or "").lower().removeprefix("www.")
    video_id = ""
    if host in {"youtu.be"}:
        video_id = p.path.strip("/").split("/")[0]
    elif host.endswith("youtube.com") or host == "youtube-nocookie.com":
        q = urllib.parse.parse_qs(p.query)
        if p.path == "/watch":
            video_id = (q.get("v") or [""])[0]
        elif p.path.startswith(("/shorts/", "/live/", "/embed/")):
            video_id = p.path.split("/")[2] if len(p.path.split("/")) > 2 else ""
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(400, "URL YouTube tidak dikenali. Gunakan URL watch, youtu.be, shorts, atau live.")
    return video_id


def _parse_channel(value: str) -> tuple[str, str]:
    raw = value.strip()
    if CHANNEL_ID_RE.fullmatch(raw):
        return "id", raw
    if raw.startswith("@"): return "forHandle", raw[1:]
    p = urllib.parse.urlparse(raw if "://" in raw else "https://" + raw)
    host = (p.hostname or "").lower().removeprefix("www.")
    if host and not (host.endswith("youtube.com") or host == "youtu.be"):
        raise HTTPException(400, "Masukkan URL channel YouTube atau handle @channel.")
    parts = [x for x in p.path.split("/") if x]
    if not parts:
        raise HTTPException(400, "URL channel belum lengkap.")
    if parts[0] == "channel" and len(parts) > 1 and CHANNEL_ID_RE.fullmatch(parts[1]):
        return "id", parts[1]
    if parts[0].startswith("@"):
        return "forHandle", parts[0][1:]
    if parts[0] == "user" and len(parts) > 1:
        return "forUsername", parts[1]
    raise HTTPException(400, "Gunakan URL /channel/UC..., URL /@handle, atau /user/username. URL /c/ kustom belum didukung.")


DEFAULT_DRONE_KEYWORDS = [
    "drone", "uav", "uas", "aerial", "aerial view", "drone view", "fpv",
    "quadcopter", "udara", "pemantauan udara", "pantauan udara", "pengambilan udara",
    "kamera udara", "rekaman udara", "video udara", "citra udara", "pantauan dari udara",
    "drone footage", "aerial footage", "aerial monitoring", "bird's eye view",
]


def _youtube_playlist_id(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in {"youtube.com", "m.youtube.com", "youtu.be"} and not host.endswith(".youtube.com"):
        return None
    value = (urllib.parse.parse_qs(parsed.query).get("list") or [None])[0]
    if value and re.fullmatch(r"[A-Za-z0-9_-]{10,80}", value):
        return value
    return None


def _youtube_source_kind(url: str, requested: str = "auto") -> tuple[str, str | None, str | None]:
    """Validate source URL using the same no-key yt-dlp discovery rules."""
    try:
        return youtube_source_service.classify_source(url, requested)
    except youtube_source_service.YouTubeSourceError as exc:
        raise HTTPException(400, str(exc)) from exc


def _youtube_channel_video_stream_urls(locator: str) -> tuple[str, str]:
    """Return canonical channel Videos and Streams URLs for a pasted channel/tab URL."""
    raw = str(locator or "").strip()
    if raw.startswith("@"):
        base = "https://www.youtube.com/" + raw
    elif CHANNEL_ID_RE.fullmatch(raw):
        base = f"https://www.youtube.com/channel/{raw}"
    else:
        parsed = urllib.parse.urlparse(raw if "://" in raw else "https://" + raw)
        parts = [part for part in parsed.path.split("/") if part]
        if parts and parts[-1].casefold() in {"videos", "streams", "live", "shorts", "playlists", "featured"}:
            parts.pop()
        base = urllib.parse.urlunparse(("https", "www.youtube.com", "/" + "/".join(parts), "", "", ""))
    return base.rstrip("/"), base.rstrip("/") + "/streams"


def _parse_api_date(value: str | None, end: bool = False) -> datetime | None:
    if not value:
        return None
    try:
        d = datetime.combine(validate_calendar_date(value, label='Tanggal sumber'), datetime.min.time())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if end:
        return d.replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
    return d.replace(tzinfo=timezone.utc)


def _video_date(item: dict) -> str:
    live = item.get("liveStreamingDetails") or {}
    return live.get("actualStartTime") or item.get("snippet", {}).get("publishedAt") or ""


def _date_allowed(item: dict, date_from: str | None, date_to: str | None) -> bool:
    raw = _video_date(item)
    if not raw:
        return False
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    lower, upper = _parse_api_date(date_from), _parse_api_date(date_to, end=True)
    if lower and stamp < lower:
        return False
    if upper and stamp > upper:
        return False
    return True


def _drone_keyword_hits(item: dict, keywords: list[str]) -> list[str]:
    sn = item.get("snippet", {})
    text = f"{sn.get('title', '')} {sn.get('description', '')}".casefold()
    return [word for word in keywords if word.casefold() in text]


def discover_youtube_source(settings: dict) -> dict:
    """Discover public videos with yt-dlp. No YouTube Data API key or cookies."""
    source_url = str(settings.get("source_url") or settings.get("input") or "").strip()
    cfg_nodes = _config().get("youtube", {}).get("node_keywords", [])
    node_keywords = list(dict.fromkeys([str(x).strip() for x in (settings.get("node_keywords") or []) + cfg_nodes if str(x).strip()]))[:100]
    try:
        result = youtube_source_service.discover(
            source_url=source_url,
            scope=str(settings.get("scope", "auto")),
            search_query=settings.get("search_query"),
            date_from=settings.get("date_from"),
            date_to=settings.get("date_to"),
            max_scan=int(settings.get("max_scan", 100)),
            start_index=max(1, int(settings.get("start_index", 1) or 1)),
            include_current_live=bool(settings.get("include_current_live", True)),
            metadata_drone_only=bool(settings.get("metadata_drone_only", False)),
            drone_keywords=settings.get("drone_keywords") or DEFAULT_DRONE_KEYWORDS,
            node_keywords=node_keywords,
            require_node_match=bool(settings.get("require_node_match", False)),
            node_keyword_offset=int(settings.get("node_keyword_offset", 0) or 0),
            known_video_ids=settings.get("known_video_ids") or [],
            incremental=bool(settings.get("incremental", False)),
            refresh_video_ids=settings.get("refresh_video_ids") or [],
        )
    except youtube_source_service.YouTubeSourceError as exc:
        raise HTTPException(502, str(exc)) from exc
    # Add common UI fields while preserving yt-dlp's live status and public metadata.
    for item in result.get("items", []):
        hits = item.get("drone_keywords_hit") or []
        item["drone_filter_state"] = "metadata_match" if hits else (
            "needs_metadata_review" if not settings.get("metadata_drone_only", False) else "excluded_by_metadata_filter")
        item["is_upcoming"] = bool(item.get("is_upcoming") or item.get("live_status") == "is_upcoming")
        item["is_live_archive"] = bool(item.get("is_live_archive"))
        item["media_status"] = "public_metadata_requires_rights_confirmation"
    return result




class YouTubeSourceBody(BaseModel):
    source_url: str = Field(default="", max_length=1200)
    search_query: str | None = Field(default=None, min_length=2, max_length=300)
    label: str = Field(default="", max_length=160)
    scope: Literal["auto", "video", "playlist", "channel", "streams", "search"] = "auto"
    date_from: str | None = None
    date_to: str | None = None

    @field_validator('date_from','date_to')
    @classmethod
    def validate_source_date_bounds(cls, value):
        if value is None or not str(value).strip():
            return value
        return validate_calendar_date(value, label='Tanggal sumber').isoformat()

    # Persistent streams/playlist sources are paged in 100-position cycles;
    # this is a per-request window, not a cumulative historical-video ceiling.
    max_scan: int = Field(default=100, ge=1, le=100)
    max_channel_playlists: int = Field(default=1000, ge=1, le=5000)
    metadata_drone_only: bool = False
    drone_keywords: list[str] = Field(default_factory=lambda: DEFAULT_DRONE_KEYWORDS.copy(), max_length=40)
    node_keywords: list[str] = Field(default_factory=list, max_length=100)
    require_node_match: bool = False
    include_current_live: bool = True
    enabled: bool = False
    poll_interval_minutes: int = Field(default=10, ge=1, le=1440)
    auto_download_authorized_media: bool = False
    auto_download_youtube: bool = True
    rights_confirmed: bool = True
    media_url_template: str = Field(default="", max_length=1500)
    trusted_media_hosts: list[str] = Field(default_factory=list, max_length=20)
    media_max_mb: int = Field(default=20480, ge=10, le=20480)
    download_quality: int = Field(default=1080, ge=0, le=4320)
    auto_process: bool = True
    metadata_screening_enabled: bool = True
    location_label: str = Field(default="", max_length=160)
    max_downloads_per_run: int = Field(default=25, ge=1, le=100)
    # Deprecated compatibility field: 0 means no fixed hourly ceiling.
    max_downloads_per_hour: int = Field(default=0, ge=0, le=100)
    target_downloads_per_hour: int = Field(default=25, ge=25, le=100)
    download_delay_seconds: int = Field(default=8, ge=5, le=60)


class YouTubeReportIntakeBody(BaseModel):
    # This is a per-request payload guard, not a daily YouTube/API quota.
    entries: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    rights_confirmed: bool = False
    max_channel_playlists: int = Field(default=1000, ge=1, le=5000)


class YouTubeNodeKeywordsBody(BaseModel):
    node_keywords: list[str] = Field(default_factory=list, max_length=100)


class ChannelNameBody(BaseModel):
    name: str = Field(min_length=2, max_length=200)


class YouTubeKeyBody(BaseModel):
    api_key: str = Field(min_length=10, max_length=300)


class YouTubeSettingsBody(BaseModel):
    enabled: bool = True
    poll_interval_minutes: int = Field(default=60, ge=60, le=1440)


class SourceEnabledBody(BaseModel):
    enabled: bool


class SourceRetryBody(BaseModel):
    full_history: bool = False
    retry_identification_visual: bool = True


class ChannelBody(BaseModel):
    channel: str = Field(min_length=3, max_length=500)
    label: str = Field(default="", max_length=160)
    usage_note: str = Field(default="", max_length=500)


class VideoBody(BaseModel):
    url: str = Field(min_length=10, max_length=1000)
    usage_note: str = Field(default="", max_length=500)


class InstitutionBody(BaseModel):
    enabled: bool = False
    name: str = Field(default="", max_length=160)
    endpoint_url: str = Field(default="", max_length=1500)
    allow_private_network: bool = False
    auth_type: str = Field(default="none", pattern="^(none|bearer|header)$")
    auth_header: str = Field(default="Authorization", max_length=100)
    token: str = Field(default="", max_length=2000)
    items_path: str = Field(default="items", max_length=200)
    poll_interval_minutes: int = Field(default=60, ge=60, le=1440)
    mapping: dict[str, str] = Field(default_factory=dict)
    auto_download_direct_media: bool = False
    trusted_media_hosts: list[str] = Field(default_factory=list, max_length=30)
    media_max_mb: int = Field(default=20480, ge=10, le=20480)
    max_items_per_poll: int = Field(default=5000, ge=1, le=10000)


class FolderBody(BaseModel):
    root: str = Field(default="", max_length=1500)
    pattern: str = Field(default="Pemantauan_{day}_{date}_{location}", max_length=300)
    subfolders: list[str] = Field(default_factory=list, min_length=7, max_length=7)


@router.get("")
def get_sources():
    cfg = _config()
    creds = _credentials()
    # Video metadata has its own paginated endpoint. Do not serialize the full
    # inventory into every dashboard bootstrap response.
    youtube_summary = {key: value for key, value in cfg["youtube"].items() if key != "videos"}
    youtube_summary["video_count"] = len(cfg["youtube"].get("videos", []))
    return {
        "youtube": youtube_summary,
        "youtube_api_key_configured": False,
        "youtube_api_key_required": False,
        "youtube_discovery_engine": "yt-dlp",
        "institution": {**cfg["institution"], "has_token": bool(creds.get("institution_token")), "token": ""},
        "folder": cfg["folder"],
    }


@router.put("/youtube/node-keywords")
def save_youtube_node_keywords(body: YouTubeNodeKeywordsBody):
    nodes = []
    seen = set()
    for value in body.node_keywords:
        name = _canonical_node_alias_value(value)
        key = name.casefold()
        if len(name) < 2 or key in seen:
            continue
        seen.add(key)
        nodes.append(name[:120])
    cfg = _config()
    youtube = cfg.setdefault("youtube", {})
    old_nodes = list(youtube.get("node_keywords") or [])
    new_nodes = nodes[:100]
    changed = [str(x).casefold() for x in old_nodes] != [str(x).casefold() for x in new_nodes]
    youtube["node_keywords"] = new_nodes

    # Sources created without an explicit per-source list inherit the dashboard
    # dictionary. Keep those rows synchronized when the operator edits nodes.
    # A changed dictionary also resets incremental discovery for keyword searches
    # and strict area-filtered sources so newly added nodes are not hidden behind
    # an old known_video_ids watermark.
    synchronized_sources = 0
    reset_sources = 0
    for source in youtube.get("sources", []):
        if not isinstance(source, dict):
            continue
        local_nodes = list(source.get("node_keywords") or [])
        inherited = (not local_nodes) or ([str(x).casefold() for x in local_nodes] ==
                                          [str(x).casefold() for x in old_nodes])
        if inherited:
            source["node_keywords"] = new_nodes.copy()
            source["node_keywords_origin"] = "dashboard"
            synchronized_sources += 1
        if changed and (source.get("scope") == "search" or source.get("require_node_match")):
            source["known_video_ids"] = []
            source["node_keyword_offset"] = 0
            source["last_checked_at"] = None
            source["last_attempt_at"] = None
            source["last_error"] = None
            source["last_result"] = None
            reset_sources += 1

    # Strict area filtering also applies to items waiting in the persistent
    # download queue. Do not let a queue entry from an old node list leak into a
    # newly selected monitoring area.
    purged_queue = 0
    queue_rows = _read_json("youtube_download_queue.json", [])
    if changed and isinstance(queue_rows, list):
        source_by_id = {x.get("source_id"): x for x in youtube.get("sources", []) if isinstance(x, dict)}
        kept = []
        for queued in queue_rows:
            if not isinstance(queued, dict):
                continue
            source = source_by_id.get(queued.get("source_id"))
            strict = bool(source and source.get("require_node_match"))
            terms = [str(x).casefold() for x in ((source or {}).get("node_keywords") or []) + new_nodes if str(x).strip()]
            text = f"{queued.get('title', '')} {queued.get('description', '')} {queued.get('source_label', '')}".casefold()
            matched = any(term in text for term in terms)
            if strict and not matched:
                purged_queue += 1
                video_id = str(queued.get("video_id") or "")
                for saved_video in youtube.get("videos", []):
                    if (saved_video.get("source_id") == queued.get("source_id") and
                            saved_video.get("video_id") == video_id and
                            saved_video.get("download_status") in {"queued_for_next_cycle", "queued_for_download", "queued_retry"}):
                        saved_video["download_status"] = "excluded_by_node_filter"
                        saved_video["download_message"] = "Dikeluarkan dari antrean karena judul/deskripsi tidak cocok dengan simpul aktif."
                continue
            kept.append(queued)
        if purged_queue:
            _write_json("youtube_download_queue.json", kept)

    _write_json("config.json", cfg)
    return {
        "saved": True,
        "changed": changed,
        "count": len(new_nodes),
        "node_keywords": new_nodes,
        "synchronized_sources": synchronized_sources,
        "reset_sources_for_rediscovery": reset_sources,
        "purged_queued_videos_outside_nodes": purged_queue,
    }


@router.post("/youtube/resolve-channel")
def resolve_youtube_channel(body: ChannelNameBody):
    try:
        result = youtube_source_service.resolve_channel_name(body.name, max_results=10)
    except youtube_source_service.YouTubeSourceError as exc:
        raise HTTPException(502, str(exc)) from exc
    return result


@router.post("/youtube/discover")
def discover_youtube(body: YouTubeSourceBody):
    return discover_youtube_source(body.model_dump())


def _validate_media_mirror(body: YouTubeSourceBody) -> tuple[str, list[str]]:
    template = body.media_url_template.strip()
    if not body.auto_download_authorized_media:
        return template, []
    if not body.rights_confirmed:
        raise HTTPException(400, "Aktifkan konfirmasi bahwa file mirror disediakan pemilik/instansi dan pengguna memiliki hak pemrosesan.")
    if not template or "{video_id}" not in template:
        raise HTTPException(400, "Template media harus berupa URL HTTPS dan memuat placeholder {video_id}.")
    test_url = template.replace("{video_id}", "abcdefghijk").replace("{published_date}", "2026-01-01")
    parsed = _safe_url(test_url, require_https=True, allow_private=False)
    if _is_youtube_url(test_url):
        raise HTTPException(400, "Template media tidak boleh menunjuk ke domain YouTube. Gunakan endpoint media resmi/berizin milik pemilik atau instansi.")
    host = _normalise_host(parsed.hostname or "")
    declared = sorted({_normalise_host(x) for x in body.trusted_media_hosts if _normalise_host(x)})
    if declared and host not in declared:
        raise HTTPException(400, f"Host template {host} belum termasuk daftar host tepercaya.")
    if not declared:
        declared = [host]
    return template, declared


def _canonical_source_key(url: str, scope: str, date_from: str | None, date_to: str | None) -> str:
    raw = (url or "").strip()
    parsed = urllib.parse.urlparse(raw if "://" in raw else "https://" + raw)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path = parsed.path.rstrip("/")
    query = urllib.parse.parse_qs(parsed.query)
    identity = (query.get("v") or query.get("list") or [""])[0]
    if not identity:
        identity = path
    return "|".join((scope, host, identity.casefold(), date_from or "", date_to or ""))


_SOURCE_LOCKS: dict[str, threading.Lock] = {}
_SOURCE_LOCKS_GUARD = threading.Lock()
_YOUTUBE_DOWNLOAD_LOCK = threading.Lock()
_YOUTUBE_QUEUE_STATE_LOCK = threading.RLock()


def _source_lock(source_id: str) -> threading.Lock:
    with _SOURCE_LOCKS_GUARD:
        return _SOURCE_LOCKS.setdefault(source_id, threading.Lock())


def _download_archive_path() -> Path:
    path = _root() / "youtube_download_archive.txt"
    path.touch(exist_ok=True)
    return path


def _same_node_hour_key(item: dict) -> tuple[str, str, str] | None:
    """Node + explicit event date + WIB-normalized hour; never upload time.

    An explicit event timezone is required before this key participates in
    automatic cross-channel duplicate exclusion.
    """
    event = _youtube_event_fields(item, {"location_label": item.get("location_label") or item.get("location") or ""})
    location = str(event.get("location") or "").strip()
    event_date = str(event.get("date") or "").strip()
    event_time = str(event.get("time") or "").strip()
    if (not location or location.casefold() in {"tanpalokasi", "tanpa lokasi", "lokasi"}
            or "youtube_publish" in str(event.get("name_source") or "")):
        return None
    if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", event_date):
        return None
    tm = re.match(r"^(\d{1,2})[:.](\d{2})$", event_time)
    if not tm:
        return None
    hour, minute = int(tm.group(1)), int(tm.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    normalized = re.sub(r"[^a-z0-9]+", " ", location.casefold()).strip()
    return normalized, event_date, f"{hour:02d}"


def _published_sort_key(item: dict) -> float:
    # YouTube's publication/upload timestamp is the tie-breaker, not event time.
    # When yt-dlp only exposes upload_date, use that date (not the synthetic
    # midnight ISO string produced for date filtering).
    if item.get("published_at_exact") is False:
        raw = str(item.get("upload_date") or item.get("published_at") or "")
    else:
        raw = str(item.get("published_at") or item.get("upload_date") or "")
    if not raw:
        return 0.0
    try:
        from datetime import datetime as _datetime, timezone as _timezone
        if re.fullmatch(r"20\d{6}", raw):
            dt = _datetime.strptime(raw, "%Y%m%d").replace(tzinfo=_timezone.utc)
        else:
            dt = _datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0.0


def _same_hour_duplicate_map(incoming: list[dict], known: list[dict]) -> dict[str, str]:
    """Event-time coincidence is not revision proof; always defer to fingerprint review."""
    return {}


def _report_source_name_match(item: dict, source: dict) -> dict:
    """Legacy compatibility matcher for explicit report metadata only.

    Channel/uploader names and inherited source location are deliberately not
    identity evidence. New YouTube intake identifies each video from its title,
    then independent per-video metadata; playlist names are optional hints only.
    """
    report = item.get("report_metadata") if isinstance(item.get("report_metadata"), dict) else {}
    source_report = source.get("report_metadata") if isinstance(source.get("report_metadata"), dict) else {}
    explicit_targets = []
    for value in (report.get("location"), source_report.get("location"), item.get("report_location")):
        normalized = _canonical_transport_location_label(value, allow_unmarked=True)
        if normalized:
            explicit_targets.append(normalized)
    # location_label is commonly inherited from channel/uploader metadata. Only
    # allow it to identify a node when it has an explicit transport-facility marker.
    for value in (item.get("location_label"), source.get("location_label")):
        normalized = _canonical_transport_location_label(value, allow_unmarked=False)
        if normalized:
            explicit_targets.append(normalized)
    # A WhatsApp physical location is authoritative. Configured aliases are used
    # only when no explicit physical location survives normalization.
    if not explicit_targets:
        aliases = source.get("node_keywords") or []
        if isinstance(aliases, str):
            aliases = [part.strip() for part in re.split(r"[;,|]", aliases) if part.strip()]
        from ..services.node_naming import normalize_transport_node_name, is_organization_label
        explicit_targets.extend(str(value).strip() for value in aliases
                                if str(value or "").strip() and not is_organization_label(value))
    targets = list(dict.fromkeys(re.sub(r"\s+", " ", str(x or "")).strip()
                                  for x in explicit_targets if str(x or "").strip()))[:120]
    inherited_label = str(source.get("location_label") or "").strip().casefold()
    item_label = str(item.get("location_label") or "").strip()
    candidates = [
        ("video_title", item.get("title")),
        ("parsed_location", item.get("parsed_location")), ("location", item.get("location")),
        ("description", item.get("description")),
    ]
    # location_label is commonly inherited from the source for naming; it is
    # not evidence that the discovered video itself belongs to that location.
    if item_label and item_label.casefold() != inherited_label:
        candidates.append(("independent_location_label", item_label))
    candidates = [(field, re.sub(r"\s+", " ", str(value or "")).strip())
                  for field, value in candidates if str(value or "").strip()]
    best = {"matched": False, "score": 0.0, "reference_name": None,
            "matched_name": None, "matched_field": None, "method": "fuzzy_name_similarity"}
    if not targets or not candidates:
        return best
    try:
        from ..services.monitoring_intelligence import _node_similarity
        for target in targets:
            for field, candidate in candidates:
                score = float(_node_similarity(target, candidate))
                if score > best["score"]:
                    best.update({"score": round(score, 3), "reference_name": target,
                                 "matched_name": candidate[:180], "matched_field": field})
    except Exception:
        pass
    # Require a meaningful match; don't let generic one-word transport labels
    # such as "Pelabuhan" match any other harbor. Exact or near-exact names pass.
    ref_tokens = [x for x in re.sub(r"[^a-z0-9]+", " ", str(best.get("reference_name") or "").casefold()).split()
                  if x not in {"live", "dari", "di", "area", "pantauan", "monitoring", "simpul"}]
    threshold = 0.68 if len(ref_tokens) >= 2 else 0.88
    best["matched"] = bool(best["score"] >= threshold)
    best["threshold"] = threshold
    best["reason"] = ("Metadata independen video cocok dengan referensi simpul." if best["matched"]
                      else "Metadata independen belum cukup; nama channel/uploader tidak digunakan sebagai bukti simpul.")
    return best


def _local_llm_source_identity_match(reference_names: list[str], candidate_context: str) -> dict:
    """Ask only a configured loopback Ollama model for a semantic name match.

    The LLM is an identity assistant, not an authority for inventing event data.
    Date/time/weekday/pipe fields are independently parsed from the actual title.
    """
    refs = [str(value or "").strip()[:140] for value in reference_names if str(value or "").strip()]
    context = re.sub(r"\s+", " ", str(candidate_context or "")).strip()[:1200]
    if not refs or not context:
        return {"matched": False, "available": False, "method": "local_llm_not_configured", "reason": "Nama referensi atau metadata kandidat kosong."}
    try:
        from ..services import ai_connectors
        cfg = ai_connectors.get_config()
        if not cfg.get("ollama_enabled") or not cfg.get("ollama_model"):
            return {"matched": False, "available": False, "method": "local_llm_not_enabled", "reason": "Model LLM lokal belum diaktifkan; pencocokan fuzzy tetap digunakan."}
        status = ai_connectors.ollama_status(cfg)
        if not status.get("available") or not status.get("selected_model_available"):
            return {"matched": False, "available": False, "method": "local_llm_unavailable", "reason": "Model Ollama lokal belum tersedia."}
        prompt = (
            "Tentukan apakah metadata kandidat berasal dari simpul/lokasi pemantauan yang sama dengan referensi. "
            "Cocokkan variasi ejaan, singkatan, alias, urutan kata, dan nama lokal. Nama yang cocok saja boleh cukup; "
            "tetapi jangan menyimpulkan kecocokan hanya dari kata generik seperti live, drone, jalan, pelabuhan, atau kota. "
            "Periksa struktur judul kanonik empat bagian yang dipisahkan karakter |: Simpul | Hari, Tanggal | Jam | Kondisi. "
            "Jam, hari, tanggal, separator, dan kondisi hanya boleh ditandai ada jika benar-benar tertulis di metadata. "
            "JANGAN mengarang atau melengkapi nilai yang hilang. Keluarkan JSON saja dengan skema: "
            "{\"matched\":boolean,\"confidence\":number,\"matched_reference\":string,\"matched_name\":string,"
            "\"separator_count\":integer,\"node_present\":boolean,\"time_present\":boolean,"
            "\"weekday_date_present\":boolean,\"reason\":string}.\n"
            f"REFERENSI: {json.dumps(refs, ensure_ascii=False)}\nKANDIDAT: {context}"
        )
        payload = {
            "model": status.get("selected_model") or cfg.get("ollama_model"),
            "messages": [
                {"role": "system", "content": "Anda adalah pemeriksa identitas metadata lokal. Jangan menebak. Keluaran wajib JSON."},
                {"role": "user", "content": prompt},
            ],
            "stream": False, "format": "json", "options": {"temperature": 0, "num_predict": 220},
        }
        response = ai_connectors._request_json(str(status.get("base_url")) + "/api/chat", payload, timeout=14)
        content = ((response.get("message") or {}).get("content") or "").strip()
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError("Respons LLM bukan objek JSON.")
        confidence = max(0.0, min(1.0, float(parsed.get("confidence") or 0)))
        matched = bool(parsed.get("matched")) and confidence >= 0.82
        return {
            "matched": matched, "available": True, "method": "local_ollama_llm",
            "score": round(confidence, 3), "threshold": 0.82,
            "reference_name": str(parsed.get("matched_reference") or "")[:140] or None,
            "matched_name": str(parsed.get("matched_name") or "")[:180] or None,
            "metadata_evidence": {
                "separator_count": int(parsed.get("separator_count") or 0),
                "node_present": bool(parsed.get("node_present")),
                "time_present": bool(parsed.get("time_present")),
                "weekday_date_present": bool(parsed.get("weekday_date_present")),
                "condition_present": bool(parsed.get("condition_present")),
            },
            "reason": str(parsed.get("reason") or "Pencocokan semantik oleh LLM lokal.")[:240],
        }
    except Exception as exc:
        return {"matched": False, "available": False, "method": "local_llm_error",
                "reason": f"LLM lokal tidak dapat memeriksa identitas: {type(exc).__name__}: {str(exc)[:160]}"}


def _source_identity_references(source: dict) -> list[str]:
    report = source.get("report_metadata") if isinstance(source.get("report_metadata"), dict) else {}
    values: list[str] = []
    for value in (source.get("location_label"), source.get("node_name")):
        normalized = _canonical_transport_location_label(value, allow_unmarked=False)
        if normalized:
            values.append(normalized)
    report_location = _canonical_transport_location_label(report.get("location"), allow_unmarked=True)
    if report_location:
        values.append(report_location)
    keywords = source.get("node_keywords") or []
    if isinstance(keywords, str):
        keywords = [part.strip() for part in re.split(r"[;,|]", keywords) if part.strip()]
    from ..services.node_naming import is_organization_label
    values.extend(str(value).strip() for value in keywords
                  if str(value or "").strip() and not is_organization_label(value))
    return list(dict.fromkeys(values))[:40]


def _playlist_relevance(playlist: dict, parent: dict) -> dict:
    """Admit a valid playlist as a container; identify its videos individually.

    Playlist/channel labels are not location evidence. Sampling a playlist or
    running LLM matching here serializes discovery and delays the actual videos.
    The per-video title -> independent metadata -> local LLM -> short visual
    evidence gate decides which entries are retained/downloaded.
    """
    title = str(playlist.get("title") or playlist.get("playlist_title") or "Playlist").strip()[:180]
    url = str(playlist.get("url") or "").strip()
    if not url:
        return {"relevant": False, "stage": "invalid_container", "sampled_items": 0,
                "reason": "URL playlist tidak tersedia."}
    return {"relevant": True, "stage": "container_registered", "sampled_items": 0,
            "reason": "Playlist didaftarkan sebagai kontainer; identitas dan relevansi diperiksa per video.",
            "playlist_title": title, "video_level_gate": ["video_title", "independent_metadata", "local_llm", "short_visual_preview"]}


def _visual_result_accepted(result: dict | None) -> bool:
    """Accept positive title, metadata or repeated visual transport evidence."""
    if not isinstance(result, dict):
        return False
    status = str(result.get("status") or "")
    if status in {"metadata_accepted", "metadata_match", "title_match", "relevant", "metadata_fallback"}:
        return True
    return bool(result.get("accepted_by_title") or result.get("accepted_by_metadata")
                or (status == "relevant" and (result.get("repeated_vehicle_evidence")
                                            or result.get("aerial_transport_identity_evidence"))))


def _channel_url_from_metadata(item: dict) -> str:
    """Build a canonical channel URL from uploader URL, handle, or UC channel ID."""
    value = str(item.get("channel_url") or item.get("uploader_url")
                or item.get("channel_webpage_url") or "").strip()
    if value:
        return value
    channel_id = str(item.get("channel_id") or item.get("uploader_id") or "").strip()
    if CHANNEL_ID_RE.fullmatch(channel_id):
        return f"https://www.youtube.com/channel/{channel_id}"
    if re.fullmatch(r"@[A-Za-z0-9._-]{3,80}", channel_id):
        return f"https://www.youtube.com/{channel_id}"
    return ""


def _resolve_channel_url_by_name(item: dict, source: dict) -> tuple[str, dict]:
    """Fallback-resolve a missing channel URL from its public channel name.

    One bounded, metadata-only search is used and accepted only when the returned
    uploader name itself closely matches the source name. No video result is ever
    persisted as a source.
    """
    existing = _channel_url_from_metadata(item)
    if existing:
        return existing, {"resolved": True, "method": "video_metadata"}
    channel_name = str(item.get("channel_title") or item.get("uploader") or "").strip()
    if len(channel_name) < 3:
        return "", {"resolved": False, "reason": "Nama channel tidak tersedia."}
    try:
        result = youtube_source_service.discover(
            source_url=f"ytsearchall:{channel_name}", scope="search", search_query=channel_name,
            max_scan=5, include_current_live=True, metadata_drone_only=False,
            node_keywords=list(source.get("node_keywords") or []),
        )
        from ..services.monitoring_intelligence import _node_similarity
        ranked = []
        for candidate in result.get("items") or []:
            if not isinstance(candidate, dict):
                continue
            returned_name = str(candidate.get("channel_title") or candidate.get("uploader") or "").strip()
            score = _node_similarity(channel_name, returned_name)
            candidate_url = _channel_url_from_metadata(candidate)
            if candidate_url and score >= 0.82:
                ranked.append((score, candidate_url, returned_name))
        if ranked:
            score, url, resolved_name = max(ranked, key=lambda row: row[0])
            return url, {"resolved": True, "method": "bounded_channel_name_search",
                         "score": round(score, 3), "resolved_name": resolved_name}
    except Exception as exc:
        return "", {"resolved": False, "reason": str(exc)[:220], "method": "bounded_channel_name_search"}
    return "", {"resolved": False, "reason": "Tidak ada uploader dengan nama yang cukup mirip.",
                 "method": "bounded_channel_name_search"}


def _youtube_verified_source_skip_metadata(item: dict | None = None) -> dict:
    """Compatibility marker only; user verification never bypasses per-video title checks."""
    return {
        "status": "per_video_multi_evidence_required",
        "method": "title_metadata_llm_or_visual_evidence",
        "pipeline_eligible": False,
        "checked_at": _now(),
        "video_content_analyzed": False,
        "visual_ai_required": True,
        "visual_ai_deferred_to_analysis": True,
        "reason": "Verifikasi kontainer tidak meloloskan semua video; setiap video diperiksa sendiri memakai judul, metadata, LLM lokal atau bukti visual.",
    }


def _title_gate_evidence(item: dict, source: dict) -> dict:
    """Score the transport-node name from a video title, independently of traffic AI.

    The 85% threshold is a deterministic title/alias match score, not an AI
    probability. Date, time, separators, and traffic condition are recorded as
    independent metadata; they do not delay a qualifying media download.
    """
    from ..services.monitoring_intelligence import _parse_date, _parse_time
    from ..services.node_naming import IDENTITY_THRESHOLD
    title = str(item.get("source_title_raw") or item.get("title") or "").strip()
    parts = [part.strip().strip("\"'` ") for part in title.split("|")] if "|" in title else []
    structure_ok = len(parts) in {3, 4} and title.count("|") >= 2 and bool(parts and parts[0])
    identity = _identify_youtube_node_from_title(title, item, source)
    node_segment = str(identity.get("node_name") or (parts[0] if parts else title) or "")
    node_match_score = float(identity.get("confidence") or 0.0)
    node_match = _youtube_node_match_accepted(identity, item, source)
    matched_target = str(identity.get("matched_alias") or identity.get("node_name") or "")

    date_value = weekday = date_warning = None
    time_value = timezone_name = None
    date_segment = time_segment = ""
    for part in parts[1:]:
        parsed_date, parsed_weekday, warning = _parse_date(part)
        if parsed_date and not date_value:
            date_value, weekday, date_warning, date_segment = parsed_date, parsed_weekday, warning, part
        elif warning and not date_warning:
            date_warning = warning
        parsed_time, parsed_zone = _parse_time(part)
        if parsed_time and not time_value:
            time_value, timezone_name, time_segment = parsed_time, parsed_zone, part
    weekday_written = bool(date_segment and re.search(
        r"\b(senin|selasa|rabu|kamis|jumat|jum['’]?at|sabtu|minggu)\b", date_segment, re.I))
    source_weekday = weekday
    if date_value:
        from datetime import date as _calendar_date
        actual_weekday = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")[_calendar_date.fromisoformat(date_value).weekday()]
    else:
        actual_weekday = weekday

    # Drone-title keywords remain an independent intake signal. They are not
    # confused with the node-name confidence score.
    drone_keywords = list(dict.fromkeys(
        [str(x).strip() for x in (DEFAULT_DRONE_KEYWORDS + list(source.get("drone_keywords") or [])) if str(x).strip()]
    ))
    title_folded = re.sub(r"[^a-z0-9]+", " ", title.casefold())
    drone_title_hits = [kw for kw in drone_keywords
                        if re.sub(r"[^a-z0-9]+", " ", kw.casefold()).strip()
                        and re.search(r"(?<![a-z0-9])" + re.escape(re.sub(r"[^a-z0-9]+", " ", kw.casefold()).strip()) + r"(?![a-z0-9])",
                                      title_folded)]
    title_drone_match = bool(drone_title_hits)
    valid = bool(structure_ok and node_match and date_value and time_value)
    corrected_weekday = bool(date_value and date_warning and "tidak sesuai tanggal" in date_warning.casefold())
    if node_match:
        reason = (f"Nama simpul teridentifikasi {node_match_score * 100:.1f}% dari judul video; unduhan dapat dimulai tanpa menunggu analisis lalu lintas."
                  + (" Hari pada judul dikoreksi mengikuti tanggal kalender." if corrected_weekday else ""))
    elif title_drone_match:
        reason = "Kata kunci drone ditemukan pada judul; kandidat dapat masuk unduhan tanpa menunggu analisis lalu lintas."
    else:
        reason = str(identity.get("reason") or "Nama simpul belum mencapai ambang identifikasi 85%.")
    return {
        "valid": valid, "title": title, "parts": parts, "separator_count": title.count("|"),
        "node_segment": node_segment, "node_match": node_match,
        "matched_node_keyword": matched_target or None, "node_match_score": round(node_match_score, 3),
        "node_identity_confidence": round(node_match_score, 3),
        "node_identity_threshold": IDENTITY_THRESHOLD, "node_identity_accepted": node_match,
        "node_identity_method": identity.get("method"),
        "node_identity_matched_alias": identity.get("matched_alias"),
        "node_identity_ambiguous": bool(identity.get("ambiguous")),
        "node_identity_reason": identity.get("reason"), "node_identity_candidates": identity.get("candidates", []),
        "title_drone_match": title_drone_match, "title_drone_keywords_hit": drone_title_hits[:12],
        "event_date": date_value, "weekday": actual_weekday, "source_weekday": source_weekday,
        "weekday_written": weekday_written, "weekday_corrected_from_source": corrected_weekday,
        "event_time": time_value, "timezone": timezone_name,
        "date_segment": date_segment or None, "time_segment": time_segment or None,
        "date_warning": date_warning, "reason": reason,
        "decision_order": ["node_name_identity_85_percent", "drone_title_keyword", "independent_metadata", "traffic_analysis_after_download"],
    }


def _reactivate_accepted_youtube_queue_item(queue_item: dict, item: dict) -> bool:
    """Move a previously identity-pending item back to the active queue after a match."""
    if not isinstance(queue_item, dict) or not isinstance(item, dict):
        return False
    pending_states = {"pending_identity_review", "pending_identity_evidence", "awaiting_rights_confirmation"}
    if str(queue_item.get("queue_status") or "") not in pending_states:
        return False
    eligibility = item.get("analysis_eligibility") if isinstance(item.get("analysis_eligibility"), dict) else {}
    confidence = float(eligibility.get("node_identity_confidence") or item.get("node_identity_confidence") or 0.0)
    node_accepted = bool(eligibility.get("accepted_by_node_identity") or
                         eligibility.get("node_identity_accepted"))
    if not node_accepted or confidence < 0.85:
        return False
    queue_item["queue_status"] = "queued"
    queue_item["next_attempt_at"] = _now()
    queue_item.pop("identity_review_deferred", None)
    queue_item.pop("last_error", None)
    queue_item["queue_reactivated_by_identity"] = {
        "confidence": round(confidence, 3), "threshold": 0.85, "at": _now(),
    }
    return True


def _youtube_fast_keyword_screening(item: dict, source: dict) -> dict:
    """Fast intake gate: node-title confidence >=85% OR explicit drone keyword.

    Node identity is checked only against the individual video title. Description
    and uploader data may contribute drone relevance, but can never name the node.
    No traffic-state, LLM, visual, or full traffic analysis is awaited here.
    """
    title = str(item.get("title") or item.get("source_title_raw") or "")
    description = str(item.get("description") or "")
    identity = _identify_youtube_node_from_title(title, item, source)
    title_text = re.sub(r"[^a-z0-9]+", " ", title.casefold()).strip()
    description_text = re.sub(r"[^a-z0-9]+", " ", description.casefold()).strip()
    configured = source.get("fast_download_keywords") or source.get("drone_keywords") or DEFAULT_DRONE_KEYWORDS
    keywords = list(dict.fromkeys(str(value).strip() for value in configured if str(value).strip()))
    drone_hits = []
    for keyword in keywords:
        needle = re.sub(r"[^a-z0-9]+", " ", keyword.casefold()).strip()
        if needle and (re.search(r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])", title_text)
                       or re.search(r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])", description_text)):
            drone_hits.append(keyword)
    node_accepted = _youtube_node_match_accepted(identity, item, source)
    drone_accepted = bool(drone_hits)
    eligible = node_accepted or drone_accepted
    if node_accepted:
        reason = (f"Nama simpul {identity.get('node_name')} teridentifikasi {float(identity.get('confidence') or 0.0) * 100:.1f}% "
                  "dari judul; langsung masuk antrean unduhan. Analisis lalu lintas berjalan terpisah setelah file tersedia.")
        status = "node_identity_85_match"
    elif drone_accepted:
        reason = "Kata kunci drone cocok pada judul/deskripsi; masuk antrean unduhan tanpa menunggu analisis lalu lintas."
        status = "drone_keyword_match"
    else:
        reason = str(identity.get("reason") or "Nama simpul belum mencapai ambang 85% dan kata kunci drone belum cocok.")
        status = "pending_identity_review"
    return {
        "status": status, "eligible": eligible, "matched_keywords": drone_hits[:20],
        "node_identity_accepted": node_accepted,
        "node_identity_confidence": round(float(identity.get("confidence") or 0.0), 3),
        "node_identity_threshold": 0.85, "node_name": identity.get("node_name"),
        "matched_node_alias": identity.get("matched_alias"), "node_identity_method": identity.get("method"),
        "node_identity_ambiguous": bool(identity.get("ambiguous")),
        "method": "normalized_node_title_85_or_drone_keyword_fast_gate",
        "source_field_for_node": "video_title", "traffic_analysis_required": False,
        "llm_performed": False, "visual_scan_performed": False, "checked_at": _now(),
        "reason": reason,
    }


def _prepare_youtube_intake_eligibility(item: dict, source: dict) -> dict:
    """Set admission eligibility before queue-state selection.

    This is deliberately a cheap text-only gate. A confirmed node-name match
    at >=85% (against this source's alias master when configured) is sufficient
    to queue the media transfer immediately; traffic analysis is not consulted.
    """
    fast = _youtube_fast_keyword_screening(item, source)
    # Rev116 hardens the admission contract: the canonical identity parser is
    # authoritative for an explicit transport-facility name in THIS video's
    # title. Do not let a legacy source/channel/playlist membership rule
    # downgrade a positively identified title back to pending.
    canonical_identity = item.get("node_identity") if isinstance(item.get("node_identity"), dict) else {}
    canonical_confidence = float(canonical_identity.get("confidence") or 0.0)
    canonical_node_ok = bool(canonical_identity.get("status") == "identified"
                              and canonical_identity.get("node_name")
                              and canonical_confidence >= 0.85)
    if canonical_node_ok and not fast.get("node_identity_accepted"):
        fast = {**fast, "eligible": True, "node_identity_accepted": True,
                "node_identity_confidence": canonical_confidence,
                "node_name": canonical_identity.get("node_name"),
                "matched_node_alias": canonical_identity.get("matched_alias"),
                "node_identity_method": canonical_identity.get("method"),
                "status": "node_identity_85_match",
                "reason": (f"Nama simpul {canonical_identity.get('node_name')} teridentifikasi "
                           f"{canonical_confidence * 100:.1f}% dari judul video; langsung masuk antrean unduhan.")}
    item["fast_keyword_screening"] = fast
    if fast.get("eligible"):
        node_accepted = bool(fast.get("node_identity_accepted"))
        details = {
            "eligible": True,
            "basis": "node_identity_85_percent" if node_accepted else "drone_keyword_match",
            "accepted_by_title": bool(node_accepted or fast.get("matched_keywords")),
            "accepted_by_node_identity": node_accepted,
            "accepted_by_metadata": False, "accepted_by_visual": False,
            "node_name": fast.get("node_name"),
            "node_identity_confidence": fast.get("node_identity_confidence"),
            "node_identity_threshold": fast.get("node_identity_threshold", 0.85),
            "traffic_analysis_required_before_download": False,
            "reason": fast.get("reason"),
            "matched_keywords": fast.get("matched_keywords", []),
        }
    else:
        accepted, pipeline_details = _youtube_pipeline_eligibility(item, source)
        details = {"eligible": bool(accepted), **pipeline_details}
    item["analysis_eligibility"] = details
    return details


def _youtube_initial_intake_decision(item: dict, source: dict) -> tuple[str, dict]:
    """Decide the initial download queue state using the same fast 85% gate.

    This function is called before a newly discovered item is placed in either
    the eligible or pending collection. Traffic analysis is never a prerequisite.
    """
    eligibility = _prepare_youtube_intake_eligibility(item, source)
    if bool(eligibility.get("eligible")):
        return "accepted_for_download_queue", eligibility
    visual = item.get("identification_visual_screening")
    if (isinstance(visual, dict) and visual.get("status") == "irrelevant"
            and visual.get("visual_scan_performed") is True
            and float(visual.get("confidence") or 0.0) >= 0.90):
        return "rejected_high_confidence_visual", eligibility
    return "pending_identity_review", eligibility


def _reactivate_pending_youtube_identity_queue(queue_by_key: dict, source_id: str, source: dict) -> int:
    """Recheck old identity-pending rows cheaply and reactivate >=85% matches.

    This covers existing queues even when incremental source discovery does not
    return the old video ID again. No traffic, visual, or LLM analysis is run.
    """
    reactivated = 0
    for key, queue_item in list(queue_by_key.items()):
        if not isinstance(queue_item, dict) or not isinstance(key, tuple) or len(key) < 2:
            continue
        if str(key[0]) != str(source_id) or str(queue_item.get("queue_status") or "") != "pending_identity_review":
            continue
        fast = _youtube_fast_keyword_screening(queue_item, source)
        if not fast.get("node_identity_accepted"):
            continue
        confidence = float(fast.get("node_identity_confidence") or 0.0)
        details = {
            "eligible": True, "basis": "node_identity_85_percent",
            "accepted_by_title": True, "accepted_by_node_identity": True,
            "accepted_by_metadata": False, "accepted_by_visual": False,
            "node_name": fast.get("node_name"),
            "node_identity_confidence": confidence, "node_identity_threshold": 0.85,
            "traffic_analysis_required_before_download": False,
            "reason": fast.get("reason"), "matched_keywords": fast.get("matched_keywords", []),
        }
        queue_item["fast_keyword_screening"] = fast
        queue_item["analysis_eligibility"] = details
        if _reactivate_accepted_youtube_queue_item(queue_item, queue_item):
            queue_item["download_status"] = "queued_for_download"
            queue_item["download_message"] = (
                f"Identitas simpul {fast.get('node_name')} mencapai {confidence * 100:.1f}% setelah pemeriksaan ulang; "
                "langsung dijadwalkan untuk unduh tanpa menunggu analisis lalu lintas."
            )
            reactivated += 1
    return reactivated


def _youtube_metadata_screening(item: dict, source: dict) -> dict:
    """Build separate title and metadata evidence; either can admit a video.

    Event date/time/condition values are only copied from explicit title/source
    metadata. Missing values remain provisional and are never fabricated.
    """
    title = str(item.get("title") or item.get("source_title_raw") or "")
    description = str(item.get("description") or "")
    channel = " ".join(str(item.get(k) or "") for k in ("channel_title", "uploader"))
    gate = _title_gate_evidence(item, source)
    title_name_match = bool((gate.get("node_identity_accepted") and
                             float(gate.get("node_identity_confidence") or 0) >= 0.85) or
                            (gate.get("valid") and float(gate.get("node_match_score") or 0) >= 0.85))
    if title_name_match:
        # Short-circuit: a normalized title/name match is sufficient, so do not
        # spend time on metadata matching or content preview for this video.
        name_match = {"matched": False, "skipped": True, "score": 0.0,
                      "reason": "Judul/nama simpul sudah cocok; tahap metadata dilewati."}
    else:
        independent_metadata = {**item, "title": "", "source_title_raw": ""}
        name_match = _report_source_name_match(independent_metadata, source)
    item["source_name_match"] = name_match
    from ..services.monitoring_intelligence import normalize_monitoring_title
    monitoring = _youtube_monitoring_metadata(item, source)
    report = item.get("report_metadata") if isinstance(item.get("report_metadata"), dict) else {}
    source_report = source.get("report_metadata") if isinstance(source.get("report_metadata"), dict) else {}
    event_date = gate.get("event_date") or item.get("event_date") or item.get("recorded_date") or item.get("report_date") or report.get("date") or source_report.get("date")
    event_time = gate.get("event_time") or item.get("event_time") or item.get("recorded_time") or item.get("report_time") or report.get("time") or source_report.get("time")
    node_name = gate.get("node_segment") if gate.get("node_identity_accepted") else monitoring.get("node_name")
    # A fuzzy match is accepted only when it compares independent video fields
    # (title/channel/description/location), not a location label copied from source.
    metadata_match = bool(name_match.get("matched") and float(name_match.get("score") or 0) >= float(name_match.get("threshold") or 0.8))
    # Metadata keyword matching is independent of the title gate. It covers
    # description, tags, categories, channel/uploader metadata and explicit
    # public metadata fields, but never turns a publisher name into a node name.
    metadata_parts = [
        description, channel,
        str(item.get("channel_description") or ""),
        str(item.get("uploader_description") or ""),
        " ".join(str(x) for x in (item.get("tags") or []) if x),
        " ".join(str(x) for x in (item.get("categories") or []) if x),
        " ".join(str(x) for x in (item.get("automatic_captions") or []) if x),
    ]
    metadata_text = re.sub(r"[^a-z0-9]+", " ", " ".join(metadata_parts).casefold())
    drone_keywords = list(dict.fromkeys(
        [str(x).strip() for x in (DEFAULT_DRONE_KEYWORDS + list(source.get("drone_keywords") or [])) if str(x).strip()]
    ))
    metadata_drone_hits = []
    for keyword in drone_keywords:
        needle = re.sub(r"[^a-z0-9]+", " ", keyword.casefold()).strip()
        if needle and re.search(r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])", metadata_text):
            metadata_drone_hits.append(keyword)
    metadata_drone_match = bool(metadata_drone_hits)
    title_drone_match = bool(gate.get("title_drone_match"))
    metadata_basis = ("source_node_name_match" if metadata_match else
                      "drone_related_public_metadata" if metadata_drone_match else None)
    evidence = {
        "title_gate_valid": bool(gate.get("valid")), "separator_pipe": title.count("|") >= 2,
        "title_node_match": bool(gate.get("node_match")),
        "node_identity_confidence": gate.get("node_identity_confidence"),
        "node_identity_threshold": gate.get("node_identity_threshold", 0.85),
        "node_identity_method": gate.get("node_identity_method"),
        "node_identity_accepted": bool(gate.get("node_identity_accepted")),
        "weekday_written": bool(gate.get("weekday_written")),
        "weekday_corrected_from_source": bool(gate.get("weekday_corrected_from_source")),
        "title_date": gate.get("event_date"), "title_time": gate.get("event_time"),
        "metadata_name_match": metadata_match, "metadata_match_score": name_match.get("score"),
        "title_drone_match": title_drone_match,
        "title_drone_keywords_hit": gate.get("title_drone_keywords_hit") or [],
        "metadata_drone_match": metadata_drone_match,
        "metadata_drone_keywords_hit": metadata_drone_hits[:12],
        "metadata_match_field": name_match.get("matched_field"),
        "metadata_reference_name": name_match.get("reference_name"),
        "metadata_matched_name": name_match.get("matched_name"),
        "explicit_metadata_date": event_date, "explicit_metadata_time": event_time,
        "node_name": node_name,
    }
    eligible = bool(title_name_match or title_drone_match or metadata_match or metadata_drone_match)
    basis = ("title_node_identity_85_percent" if title_name_match else
             "title_drone_keyword_match" if title_drone_match else
             metadata_basis if (metadata_match or metadata_drone_match) else "awaiting_identity_evidence")
    reason = ("Nama simpul pada judul cocok; video lolos tanpa menunggu metadata atau visual." if title_name_match and not gate.get("valid") else
              "Judul video cocok dengan format simpul pantauan." if gate.get("valid") else
              "Kata kunci drone ditemukan pada judul; metadata/visual tidak perlu ditunggu." if title_drone_match else
              "Metadata publik berkaitan dengan drone; visual tidak perlu ditunggu." if metadata_drone_match else
              "Metadata cocok dengan referensi nama simpul/sumber." if metadata_match else
              "Belum ada kecocokan teks; hanya kondisi ini yang boleh masuk pemeriksaan lanjutan.")
    return {
        "status": ("title_match" if (gate.get("valid") or title_name_match) else
                   "title_drone_match" if title_drone_match else
                   "metadata_drone_match" if metadata_drone_match else
                   "metadata_match" if metadata_match else "pending_identity_evidence"),
        "score": round(max(float(gate.get("node_match_score") or 0),
                           float(name_match.get("score") or 0),
                           1.0 if title_drone_match or metadata_drone_match else 0.0), 3),
        "pipeline_eligible": eligible, "pipeline_reason": reason, "evidence": evidence,
        "title_gate": gate, "name_match": name_match, "metadata_match": metadata_match,
        "title_drone_match": title_drone_match, "metadata_drone_match": metadata_drone_match,
        "metadata_drone_keywords_hit": metadata_drone_hits[:12],
        "metadata_match_basis": metadata_basis, "monitoring_recognition": monitoring,
        "canonical_title": monitoring.get("canonical_title"),
        "canonical_title_complete": monitoring.get("canonical_title_complete", False),
        "metadata_completeness_score": monitoring.get("completeness_score", 0),
        "metadata_match_score": name_match.get("score", 0),
        "method": "title_node_or_drone_keyword_or_metadata_drone_keyword_or_name_v2", "checked_at": _now(),
        "video_content_analyzed": False,
        "visual_ai_deferred_to_identity_queue": not eligible,
        "visual_required_for_identity": not eligible,
        "node_identity_confidence": gate.get("node_identity_confidence", 0.0),
        "node_identity_accepted": bool(gate.get("node_identity_accepted")),
        "download_without_traffic_analysis": bool(title_name_match),
        "description_or_channel_used_for_identity": bool(metadata_match), "reason": reason,
    }


def _youtube_pipeline_eligibility(item: dict, source: dict) -> tuple[bool, dict]:
    """OR gate: confident title/name match OR independent metadata match OR visual evidence."""
    screening = item.get("metadata_screening") if isinstance(item.get("metadata_screening"), dict) else _youtube_metadata_screening(item, source)
    gate = screening.get("title_gate") if isinstance(screening.get("title_gate"), dict) else _title_gate_evidence(item, source)
    visual = item.get("identification_visual_screening") if isinstance(item.get("identification_visual_screening"), dict) else {}
    name_match = screening.get("name_match") if isinstance(screening.get("name_match"), dict) else item.get("source_name_match", {})
    canonical_identity = item.get("node_identity") if isinstance(item.get("node_identity"), dict) else {}
    canonical_node_accepted = bool(canonical_identity.get("status") == "identified"
                                   and canonical_identity.get("node_name")
                                   and float(canonical_identity.get("confidence") or 0) >= 0.85)
    accepted_title = bool(canonical_node_accepted or
                          (gate.get("node_identity_accepted") and
                           float(gate.get("node_identity_confidence") or 0) >= 0.85) or
                          (gate.get("valid") and float(gate.get("node_match_score") or 0) >= 0.85) or
                          gate.get("title_drone_match") or screening.get("title_drone_match"))
    accepted_metadata = bool(screening.get("metadata_match") or screening.get("metadata_drone_match"))
    accepted_visual = bool(visual.get("status") == "relevant" and
                           (visual.get("repeated_vehicle_evidence") or visual.get("aerial_transport_identity_evidence")))
    llm = item.get("llm_identity_match") if isinstance(item.get("llm_identity_match"), dict) else {}
    accepted_llm = bool(llm.get("matched") and float(llm.get("score") or 0) >= 0.82)
    ok = accepted_title or accepted_metadata or accepted_visual or accepted_llm
    if accepted_title:
        basis = "title_node_name_match" if not gate.get("valid") else "title_node_weekday_date_time"
    elif accepted_metadata:
        basis = "metadata_node_or_source_match"
    elif accepted_llm:
        basis = "local_llm_semantic_metadata_match"
    elif accepted_visual:
        basis = "visual_transport_evidence"
    else:
        basis = "awaiting_identity_evidence"
    event = _youtube_event_fields(item, source)
    details = {
        "eligible": ok, "basis": basis, "accepted_by_title": accepted_title,
        "accepted_by_name_match": bool(accepted_title or accepted_metadata or accepted_llm),
        "accepted_by_metadata": accepted_metadata,
        "accepted_by_metadata_drone_keyword": bool(screening.get("metadata_drone_match")),
        "accepted_by_visual": accepted_visual,
        "accepted_by_llm": accepted_llm, "name_match": name_match,
        "event_date": event.get("date"), "event_time": event.get("time"),
        "location": event.get("location"), "canonical_title": event.get("canonical_title"),
        "canonical_title_complete": bool(event.get("canonical_title_complete")),
        "weekday_date_present": bool(gate.get("weekday_written") and not gate.get("date_warning")),
        "title_name_match_sufficient": bool(accepted_title),
        "separator_pipe": bool(gate.get("separator_count", 0) >= 2),
        "title_gate": gate, "metadata_screening": screening,
        "visual_screening": visual or None, "llm_identity_match": llm or None,
        "node_identity_confidence": float(gate.get("node_identity_confidence") or 0.0),
        "node_identity_threshold": float(gate.get("node_identity_threshold") or 0.85),
        "node_identity_accepted": bool(gate.get("node_identity_accepted")),
        "accepted_by_node_identity": bool(gate.get("node_identity_accepted")),
        "confidence": max(float(gate.get("node_match_score") or 0) if accepted_title else 0.0,
                          float(name_match.get("score") or 0) if accepted_metadata else 0.0,
                          1.0 if gate.get("title_drone_match") or screening.get("metadata_drone_match") else 0.0,
                          float(llm.get("score") or 0) if accepted_llm else 0.0,
                          float(visual.get("mean_vehicle_confidence") or 0) if accepted_visual else 0.0),
        "reason": screening.get("pipeline_reason") if ok else visual.get("reason") or "Bukti identitas belum cukup; tetap di antrean pemeriksaan.",
    }
    return ok, details


def _purge_superseded_download(path_value: str | Path | None, video_id: str = "", reason: str = "Sumber nonkanonis; file dipertahankan.") -> bool:
    """Legacy hook: retain original media and evidence; record the decision only."""
    if not path_value:
        return False
    try:
        target = Path(path_value).expanduser().resolve()
        root = (paths.data / "youtube_downloads").resolve()
        if root not in target.parents or not target.is_file():
            return False
        _append_youtube_decision(video_id, "retained_noncanonical", "File dipertahankan; " + reason,
                                 title=target.stem, path=str(target))
    except Exception as exc:
        log.warning("Tidak dapat mencatat retensi sumber %s: %s", path_value, exc)
    return False  # Never claim a file was deleted.


def _screen_downloaded_video(item: dict, source: dict, path_value: str | Path) -> dict:
    """Post-download integrity check: reuse the evidence that authorized download."""
    accepted, eligibility = _youtube_pipeline_eligibility(item, source)
    result = {
        "status": "metadata_accepted" if accepted else "pending",
        "accepted_by_title": bool(eligibility.get("accepted_by_title")),
        "accepted_by_metadata": bool(eligibility.get("accepted_by_metadata")),
        "accepted_by_visual": bool(eligibility.get("accepted_by_visual")),
        "visual_scan_performed": bool((item.get("identification_visual_screening") or {}).get("visual_scan_performed")),
        "process_id": "download_postflight_evidence_integrity",
        "process_label": "Validasi pascaunduh berdasarkan bukti penerimaan",
        "reason": eligibility.get("reason") or "Bukti penerimaan awal tetap berlaku.",
        "checked_at": _now(),
    }
    item["download_postflight_screening"] = result
    item["download_postflight_status"] = result["status"]
    item["download_postflight_at"] = result["checked_at"]
    return result


def _screen_youtube_preview(item: dict, source: dict, *, duration_seconds: int = 8, fast: bool = True) -> dict:
    """Run one bounded visual triage only when title/metadata evidence is absent."""
    accepted, eligibility = _youtube_pipeline_eligibility(item, source)
    if accepted:
        result = {
            "status": "metadata_accepted", "accepted_by_title": bool(eligibility.get("accepted_by_title")),
            "accepted_by_metadata": bool(eligibility.get("accepted_by_metadata")),
            "accepted_by_visual": bool(eligibility.get("accepted_by_visual")),
            "visual_scan_performed": bool((item.get("identification_visual_screening") or {}).get("visual_scan_performed")),
            "preflight_only": True, "process_id": "multi_evidence_preflight",
            "process_label": "Gerbang judul, metadata, LLM lokal atau visual",
            "reason": eligibility.get("reason"), "checked_at": _now(),
        }
    else:
        visual = item.get("identification_visual_screening") if isinstance(item.get("identification_visual_screening"), dict) else None
        if not visual or not visual.get("visual_scan_performed"):
            visual = _screen_report_identification_preview(item, source, duration_seconds=duration_seconds)
        accepted = bool(visual.get("status") == "relevant" and
                        (visual.get("repeated_vehicle_evidence") or visual.get("aerial_transport_identity_evidence")))
        result = {**visual, "status": "relevant" if accepted else "pending",
                  "accepted_by_visual": accepted, "preflight_only": True,
                  "process_id": "visual_identity_preflight",
                  "process_label": "Identifikasi visual cepat sebelum unduhan",
                  "reason": visual.get("reason") or "Visual belum cukup kuat; video tetap dalam antrean identifikasi."}
    item["download_preflight_screening"] = result
    item["download_preflight_status"] = result["status"]
    item["download_preflight_at"] = result["checked_at"] = _now()
    return result


def _screen_report_identification_preview(item: dict, source: dict, *, duration_seconds: int = 8) -> dict:
    """Inspect a short, temporary preview; never downloads the full media file."""
    saved = item.get("identification_visual_screening")
    if isinstance(saved, dict) and saved.get("visual_scan_performed"):
        return saved
    watch_url = str(item.get("watch_url") or item.get("url") or "").strip()
    if not watch_url and item.get("video_id"):
        watch_url = f"https://www.youtube.com/watch?v={item['video_id']}"
    candidate = {**item, "watch_url": watch_url}
    try:
        from ..services import source_identification_vision
        result = source_identification_vision.scan_source_identification_preview(
            candidate, duration_seconds=max(5, min(8, int(duration_seconds or 8))), samples=3, max_height=240)
        result = dict(result or {})
    except Exception as exc:
        result = {"status": "pending", "reason": f"Identifikasi visual menunggu retry: {type(exc).__name__}: {str(exc)[:220]}",
                  "sampled_frames": 0, "visual_scan_performed": False}
    result.setdefault("status", "pending")
    result["visual_scan_performed"] = bool(int(result.get("sampled_frames") or 0) > 0)
    result["object_detector_performed"] = bool(result.get("detector_ready") or result.get("detector"))
    result["semantic_vision_performed"] = bool((result.get("aerial_transport_vision") or {}).get("available"))
    result["process_id"] = "source_identification"
    result["process_label"] = "Identifikasi visual konten video (preview sementara)"
    result["checked_at"] = _now()
    result["attempts"] = int(item.get("identification_visual_attempts", 0) or 0) + 1
    item["identification_visual_attempts"] = result["attempts"]
    item["identification_visual_screening"] = result
    item["identification_visual_status"] = result.get("status")
    item["identification_visual_checked_at"] = result["checked_at"]
    return result


def _source_identification_worker(source_id: str, seed_items: list[dict] | None = None) -> dict:
    """Compatibility shim: identity is evaluated on each video by discovery queue."""
    cfg = _config()
    source = next((row for row in cfg.get("youtube", {}).get("sources", [])
                   if str(row.get("source_id") or "") == str(source_id)), None)
    if not source:
        return {"source_id": str(source_id), "status": "source_missing"}
    return {"source_id": str(source_id), "status": "handled_during_per_video_discovery",
            "queued_candidates": len(seed_items or []), "visual_scan_performed": False,
            "message": "Tidak ada proses identifikasi tingkat kontainer; pemeriksaan visual hanya dilakukan untuk kandidat video individual."}


def _schedule_source_identification_scan(
    source_id: str, seed_items: list[dict] | None = None, *, force: bool = False
) -> bool:
    """Per-video visual identity is run by the discovery queue; no container-level scan is scheduled."""
    return False


def _queue_source_initial_jobs(source: dict, seed_items: list[dict] | None = None, *, force_visual: bool = False) -> dict:
    """Queue metadata discovery; title, metadata, local LLM and visual evidence decide per-video inclusion."""
    source_id = str(source.get("source_id") or "")
    if not source_id or source.get("scope") not in {"streams", "playlist"}:
        return {"metadata_queued": False, "identification_visual_queued": False}
    metadata_status = str(source.get("metadata_status") or "")
    metadata_queued = False
    if metadata_status in {"", "queued", "error"} and not source.get("last_attempt_at"):
        source["metadata_status"] = "queued"
        source["metadata_queued_at"] = source.get("metadata_queued_at") or _now()
        source["metadata_stage"] = "Menunggu inventaris metadata YouTube"
        source["metadata_error"] = None
        source.setdefault("metadata_scanned", 0)
        source.setdefault("metadata_found", 0)
        source.setdefault("metadata_history_complete", False)
        _write_json("config.json", _config())
        try:
            metadata_queued = _schedule_report_intake_job(source_id)
        except RuntimeError as exc:
            log.warning("Inventaris metadata sumber %s akan dipulihkan saat refresh: %s", source_id, str(exc)[:180])
    return {"metadata_queued": metadata_queued, "identification_visual_queued": False}


def _enqueue_ai_analysis_for_download(path_value: str | Path, item_context: dict | None = None) -> dict:
    """Wake the independent full-video analysis queue after a file is registered."""
    eligibility = (item_context or {}).get("analysis_eligibility") if isinstance((item_context or {}).get("analysis_eligibility"), dict) else {}
    if eligibility and eligibility.get("eligible") is not True:
        return {"process_id": "full_video_analysis", "process_label": "Analisis visual penuh sepanjang timeline",
                "process_role": "independent_full_video_analysis", "status": "needs_metadata",
                "queue": "ai_analysis_queue",
                "detail": str(eligibility.get("reason") or "Analisis penuh menunggu metadata kejadian yang lengkap."),
                "started": False}
    try:
        from ..services import ai_analysis_queue
        discovery = ai_analysis_queue.discover_library(limit=1000)
        queue_item = ai_analysis_queue.get_item_for_path(path_value)
        if queue_item:
            status = str(queue_item.get("status") or "queued")
            details = {
                "queued": "Video masuk antrean AI Analysis penuh.",
                "processing": "AI Analysis sedang memeriksa timeline video.",
                "retry_wait": "Analisis penuh menunggu retry otomatis.",
                "completed": "Analisis penuh selesai; laporan tersedia pada modul AI Analysis.",
                "failed": "Analisis penuh gagal setelah percobaan yang tersedia.",
                "waiting_duplicate_scan": "Analisis penuh menunggu pemeriksaan duplikasi selesai.",
            }
            return {"process_id": "full_video_analysis", "process_label": "Analisis visual penuh sepanjang timeline",
                    "process_role": "independent_full_video_analysis", "status": status,
                    "queue": "ai_analysis_queue", "queue_key": queue_item.get("key"),
                    "detail": details.get(status, "Video terdaftar pada antrean AI Analysis terpisah."),
                    "started": status in {"processing", "completed"}, "discovery": discovery}
        return {"process_id": "full_video_analysis", "process_label": "Analisis visual penuh sepanjang timeline",
                "process_role": "independent_full_video_analysis", "status": "waiting_for_discovery",
                "queue": "ai_analysis_queue", "started": False,
                "detail": "File sudah terdaftar di Downloader/Trimmer; antrean AI Analysis akan menemukan file pada siklus rekonsiliasi berikutnya.",
                "discovery": discovery}
    except Exception as exc:
        return {"process_id": "full_video_analysis", "process_label": "Analisis visual penuh sepanjang timeline",
                "process_role": "independent_full_video_analysis", "status": "waiting_retry",
                "queue": "ai_analysis_queue", "started": False,
                "detail": f"Antrean analisis penuh belum dapat dibangunkan: {type(exc).__name__}: {str(exc)[:220]}"}


def _strip_persisted_source_urls(value):
    """Remove URL-bearing fields recursively before a one-shot job reaches disk."""
    url_fields = {"url", "url_original", "watch_url", "webpage_url", "original_url",
                  "channel_url", "uploader_url", "channel_webpage_url", "playlist_url",
                  "source_url", "source_uri", "video_url"}
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            normalized = str(key).strip().casefold()
            if normalized in url_fields or normalized.endswith("_url") or normalized.endswith("_uri"):
                continue
            clean[key] = _strip_persisted_source_urls(item)
        return clean
    if isinstance(value, list):
        return [_strip_persisted_source_urls(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_persisted_source_urls(item) for item in value]
    return value


def _report_video_jobs() -> dict:
    """Load durable one-shot jobs from SQLite, migrating the JSON mirror if needed."""
    try:
        stored = db.query("SELECT job_id, payload_json AS payload_text FROM source_video_jobs ORDER BY updated_at DESC")
        if stored:
            rows = {}
            for record in stored:
                try:
                    payload = json.loads(record.get("payload_text") or "{}")
                    if isinstance(payload, dict):
                        rows[str(record["job_id"])] = payload
                except (TypeError, ValueError):
                    continue
            # Merge legacy/mirror-only jobs without allowing stale JSON to overwrite
            # the newer SQLite state for an existing job ID.
            mirror = _read_json("youtube_report_video_jobs.json", {})
            if isinstance(mirror, dict):
                for legacy_id, legacy_row in mirror.items():
                    if str(legacy_id) not in rows and isinstance(legacy_row, dict):
                        rows[str(legacy_id)] = _strip_persisted_source_urls(legacy_row)
                        _persist_report_video_job(str(legacy_id), rows[str(legacy_id)])
            clean_rows = _strip_persisted_source_urls(rows)
            return clean_rows
    except Exception as exc:
        log.warning("SQLite source_video_jobs belum tersedia; membaca mirror JSON: %s", exc)
    rows = _read_json("youtube_report_video_jobs.json", {})
    if not isinstance(rows, dict):
        return {}
    clean_rows = _strip_persisted_source_urls(rows)
    if clean_rows != rows:
        _write_json("youtube_report_video_jobs.json", clean_rows)
    # One-time migration; JSON remains a recovery/export mirror.
    try:
        for job_id, row in clean_rows.items():
            if not isinstance(row, dict):
                continue
            db.execute("INSERT INTO source_video_jobs(job_id,video_id,status,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(job_id) DO NOTHING",
                       (str(job_id), str(row.get("video_id") or ""), str(row.get("status") or "queued_source_discovery"),
                        json.dumps(row, ensure_ascii=False, default=str), str(row.get("created_at") or _now()), str(row.get("updated_at") or _now())))
    except Exception as exc:
        log.warning("Migrasi antrean URL langsung ke SQLite tertunda: %s", exc)
    return clean_rows


def _persist_report_video_job(job_id: str, row: dict) -> bool:
    """Persist one-shot job state to SQLite; JSON remains the compatibility mirror."""
    try:
        db.execute("INSERT INTO source_video_jobs(job_id,video_id,status,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?) "
                   "ON CONFLICT(job_id) DO UPDATE SET video_id=excluded.video_id,status=excluded.status,payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                   (str(job_id), str(row.get("video_id") or ""), str(row.get("status") or "unknown"),
                    json.dumps(row, ensure_ascii=False, default=str), str(row.get("created_at") or _now()),
                    str(row.get("updated_at") or _now())))
        return True
    except Exception as exc:
        # Unit tests, first boot before migrations, and a locked/corrupt DB must
        # not prevent a recoverable job from being written to the JSON mirror.
        log.warning("SQLite source_video_jobs belum dapat ditulis; memakai mirror JSON: %s", exc)
        return False


def _load_report_video_job(job_id: str) -> dict | None:
    """Load one durable job without decoding the entire one-shot queue."""
    try:
        row=db.query_one("SELECT payload_json FROM source_video_jobs WHERE job_id=?",(str(job_id),))
        if row and row.get('payload_json'):
            value=json.loads(row['payload_json'])
            return value if isinstance(value,dict) else None
    except Exception:
        pass
    mirror=_read_json("youtube_report_video_jobs.json",{})
    value=mirror.get(str(job_id)) if isinstance(mirror,dict) else None
    return dict(value) if isinstance(value,dict) else None


def _update_report_video_job(job_id: str, values: dict) -> dict | None:
    global _REPORT_VIDEO_MIRROR_LAST_WRITE
    with _REPORT_VIDEO_PENDING_LOCK:
        row = _load_report_video_job(job_id)
        if not isinstance(row, dict):
            return None
        safe_values = _strip_persisted_source_urls(dict(values))
        safe_values.pop("url", None)
        row.update(safe_values)
        row = _strip_persisted_source_urls(row)
        row["updated_at"] = _now()
        persisted=_persist_report_video_job(job_id,row)
        if not persisted:
            # If SQLite is temporarily unavailable, retain the compatibility
            # JSON recovery path. The normal SQLite path avoids rewriting the
            # entire queue for every stage transition.
            rows = _report_video_jobs()
            rows[job_id] = row
            _write_json("youtube_report_video_jobs.json", rows)
        else:
            now=time.monotonic()
            if now-_REPORT_VIDEO_MIRROR_LAST_WRITE>=60:
                try:
                    rows=_report_video_jobs()
                    _write_json("youtube_report_video_jobs.json",rows)
                    _REPORT_VIDEO_MIRROR_LAST_WRITE=now
                except Exception as exc:
                    log.debug("Snapshot mirror job video ditunda: %s",exc)
        return dict(row)


def _register_report_video_related_sources(item: dict, source: dict, report: dict) -> dict:
    """Persist public Streams and playlist containers discovered from a WhatsApp video's uploader.

    The individual watch URL stays ephemeral. Channel Streams and public playlists
    are durable metadata containers; every contained video is screened separately.
    """
    cfg = _config()
    parent = {
        "created_from_report": True, "metadata_full_backfill": True,
        "source_origin": "whatsapp_report", "rights_confirmed": bool(source.get("rights_confirmed")),
        "auto_download_youtube": bool(source.get("rights_confirmed")), "auto_process": True,
        "download_quality": int(source.get("download_quality", 1080) if source.get("download_quality") is not None else 1080),
        "location_label": _canonical_transport_location_label(report.get("location"), allow_unmarked=True),
        "report_metadata": dict(report or {}), "report_date": report.get("date"),
        "report_time": report.get("time"), "report_timezone": report.get("timezone"),
        "node_keywords": list(source.get("node_keywords") or []),
        "discover_channel_playlists": False,
        "max_channel_playlists": 0,
    }
    source_ids: list[str] = []
    channel_url = _channel_url_from_metadata(item)
    if not channel_url:
        channel_url, resolution = _resolve_channel_url_by_name(item, source)
        item["channel_url_resolution"] = resolution
        if not channel_url and resolution.get("reason"):
            parent["channel_resolution_warning"] = str(resolution.get("reason"))[:240]
    if channel_url:
        try:
            channel_base, streams_url = _youtube_channel_video_stream_urls(channel_url)
            stream_row, _ = _make_source_record(
                cfg, scope="streams", source_url=streams_url, search_query=None,
                label=f"WhatsApp · Streams · {str(item.get('channel_title') or parent['location_label'])[:110]}",
                date_from=None, date_to=None, node_keywords=list(parent.get("node_keywords") or []), parent=parent)
            _apply_report_source_context(stream_row, parent)
            stream_row.update({
                "enabled": True, "source_origin": "whatsapp_report", "created_from_report": True,
                "metadata_full_backfill": False, "metadata_full_backfill_explicit": False,
            "max_scan": 100, "max_scan_full_history_explicit": False,
            "metadata_screening_enabled": True,
                "metadata_drone_only": False, "require_node_match": False,
                "source_verified_by_user": True, "source_discovery_policy": "whatsapp_container_per_video_multi_evidence",
                "discover_channel_playlists": False, "poll_interval_minutes": 10,
                "max_downloads_per_run": 25, "download_delay_seconds": 8,
                "rights_confirmed": bool(source.get("rights_confirmed")),
                "auto_download_youtube": bool(source.get("rights_confirmed")),
                "metadata_status": "queued", "metadata_stage": "Streams uploader diterima · inventaris video per item",
                "metadata_error": None, "last_attempt_at": None,
            })
            sid = str(stream_row.get("source_id") or "")
            if sid:
                source_ids.append(sid)
            # WhatsApp intake deliberately registers only the channel Streams/live tab.
            # Playlist tabs are not part of this workflow and are never expanded here.
        except Exception as exc:
            parent["channel_streams_warning"] = str(exc)[:240]

    # WhatsApp parser imports only the uploader's Streams/live source.
    # A playlist URL present in the video metadata is intentionally ignored.
    source_ids = list(dict.fromkeys(source_ids))[:5000]
    parent["related_source_ids"] = source_ids
    _write_json("config.json", cfg)
    scheduled = 0
    for source_id in source_ids[:10]:
        try:
            if _schedule_report_intake_job(source_id):
                scheduled += 1
        except RuntimeError as exc:
            latest = _config()
            row = next((value for value in latest.get("youtube", {}).get("sources", [])
                        if str(value.get("source_id") or "") == source_id), None)
            if row:
                row["metadata_status"] = "queued"
                row["metadata_error"] = str(exc)[:240]
                _write_json("config.json", latest)
    return {"source_ids": source_ids, "scheduled": scheduled,
            "warnings": [value for value in (parent.get("channel_streams_warning"),
                                                parent.get("channel_playlist_warnings"),
                                                parent.get("attached_playlist_warning")) if value]}


def _existing_media_path_for_video(video_id: str) -> str | None:
    """Find an already registered physical download by its source video ID."""
    wanted = str(video_id or "").strip()
    if not wanted:
        return None
    try:
        rows = db.query("SELECT path, metadata_json FROM media_library WHERE status='available' ORDER BY id DESC LIMIT 20000")
    except Exception as exc:
        log.debug("Pencarian file unduhan sebelumnya ditunda: %s", exc)
        return None
    for row in rows:
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        source_id = str(metadata.get("source_video_id") or metadata.get("video_id") or "").strip()
        candidate = str(row.get("path") or "").strip()
        if source_id == wanted and candidate and Path(candidate).is_file() and Path(candidate).stat().st_size > 0:
            return str(Path(candidate).resolve())
    return None


def _live_archive_retry_update(job: dict, *, now: datetime | None = None, max_age_days: int = 30) -> dict:
    """Keep scheduled/live streams retryable until their archive is available.

    A small fixed retry count incorrectly made next-day scheduled streams
    terminal before the broadcast had even finished. Use a durable 30-day
    observation window, with a 15-minute retry cadence, then request manual
    review rather than silently dropping the job.
    """
    current=now or datetime.now(timezone.utc)
    if current.tzinfo is None: current=current.replace(tzinfo=timezone.utc)
    attempts=int(job.get("live_archive_attempts",0) or 0)+1
    raw_expiry=job.get("live_archive_expires_at")
    try:
        expires=datetime.fromisoformat(str(raw_expiry).replace("Z","+00:00")) if raw_expiry else current+timedelta(days=max(1,int(max_age_days)))
        if expires.tzinfo is None: expires=expires.replace(tzinfo=timezone.utc)
    except (TypeError,ValueError):
        expires=current+timedelta(days=max(1,int(max_age_days)))
    if current>=expires:
        return {
            "status":"needs_review", "stage":"Arsip Live belum tersedia setelah masa pemantauan",
            "live_archive_attempts":attempts, "live_archive_expires_at":expires.isoformat(timespec="seconds"),
            "refresh_live_metadata":False, "next_attempt_at":None,
            "message":"Arsip Live belum tersedia dalam 30 hari. Job dipertahankan untuk pemeriksaan manual; tidak dihapus dan tidak dibuat sumber channel berulang.",
        }
    return {
        "status":"waiting_live_archive", "stage":"Menunggu arsip Live / jadwal siaran",
        "live_archive_attempts":attempts, "live_archive_expires_at":expires.isoformat(timespec="seconds"),
        "refresh_live_metadata":True,
        "next_attempt_at":(current+timedelta(minutes=15)).isoformat(timespec="seconds"),
        "message":"Siaran masih berlangsung atau belum tersedia sebagai arsip. Sistem akan memeriksa ulang setiap 15 menit hingga arsip tersedia (maksimal masa pemantauan 30 hari).",
    }


def _one_shot_cached_metadata(job: dict) -> dict | None:
    """Reuse stable metadata, but always rediscover a waiting Live stream.

    YouTube's `is_upcoming`/`is_live_now` fields change as the broadcast moves
    from scheduled to live to archived. Reusing the first snapshot would keep
    the job stuck in waiting_live_archive forever.
    """
    if job.get("refresh_live_metadata") or str(job.get("status") or "") == "waiting_live_archive":
        return None
    item=job.get("source_metadata_item")
    return dict(item) if isinstance(item,dict) else None


def _run_report_video_job(job_id: str) -> None:
    """Process one authorized one-shot video without loading the whole job archive."""
    job = _load_report_video_job(job_id)
    if not isinstance(job, dict):
        return
    _update_report_video_job(job_id, {
        "status": "title_metadata_check", "stage": "Memeriksa judul video dan metadata publik",
        "source_inventory_status": "one_shot_not_persisted", "source_discovery_started_at": _now(),
        "refresh_live_metadata": False,
    })
    report = dict(job.get("report_metadata") or {})
    job.pop("url", None)
    is_strategy_source = str(job.get("source") or "") == "strategy_postgresql"
    source = {
        "source_id": f"strategy-{job.get('strategy_source_id')}" if is_strategy_source else f"whatsapp-{job_id}",
        "scope": "video", "ephemeral_one_shot": True,
        "source_manager_type": "strategy_postgresql" if is_strategy_source else "whatsapp_report",
        "source_manager_id": str(job.get("strategy_source_id") or "") if is_strategy_source else "",
        "source_origin": "strategy_postgresql" if is_strategy_source else "whatsapp_report",
        "created_from_report": True, "rights_confirmed": bool(job.get("rights_confirmed")),
        "auto_download_youtube": bool(job.get("rights_confirmed")), "auto_process": True,
        "download_quality": int(job.get("download_quality", 1080) if job.get("download_quality") is not None else 1080),
        "download_delay_seconds": 8, "max_downloads_per_run": 1,
        "max_channel_playlists": max(1, min(5000, int(job.get("max_channel_playlists") or 1000))),
        "location_label": _canonical_transport_location_label(report.get("location"), allow_unmarked=True),
        "node_keywords": list(dict.fromkeys([
            *([str(report.get("location") or "")] if report.get("location") else []),
            *[str(value).strip() for value in (_config().get("youtube", {}).get("node_keywords") or []) if str(value).strip()],
        ])),
        "report_metadata": report, "report_date": job.get("report_date") or report.get("date"),
        "report_time": report.get("time"), "report_timezone": report.get("timezone"),
        "strategy_source_record": job.get("strategy_source_record") or {},
        "strategy_location_record": job.get("strategy_location_record") or {},
        "official_statistics": job.get("official_statistics") or report.get("official_statistics") or {},
        "enabled": True,
    }
    try:
        item = _one_shot_cached_metadata(job)
        if not item:
            result = youtube_source_service.discover(
                source_url=f"https://www.youtube.com/watch?v={str(job.get('video_id') or '')}", scope="video", max_scan=1,
                node_keywords=[], include_current_live=True,
            )
            items = [row for row in (result.get("items") or []) if isinstance(row, dict)]
            if not items:
                attempts = int(job.get("source_discovery_attempts", 0) or 0) + 1
                retry = attempts < 30
                delay_minutes = min(360, 5 * (2 ** min(attempts - 1, 6)))
                _update_report_video_job(job_id, {
                    "status": "queued_retry" if retry else "needs_review",
                    "stage": "Retry metadata video" if retry else "Perlu pemeriksaan konektor",
                    "source_discovery_attempts": attempts,
                    "next_attempt_at": (datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)).isoformat(timespec="seconds") if retry else None,
                    "source_inventory_status": "retrying" if retry else "needs_review",
                    "message": "Metadata belum tersedia dari konektor publik; pekerjaan tetap tersimpan dan dicoba ulang dengan jeda bertahap." if retry else "Metadata belum berhasil diperoleh setelah 30 percobaan. Job dipertahankan untuk pemeriksaan manual, bukan dihapus.",
                })
                return
            item = dict(items[0])
        item["watch_url"] = f"https://www.youtube.com/watch?v={str(job.get('video_id') or '')}"
        item["title"] = str(item.get("title") or job.get("title") or job.get("strategy_title") or "").strip()
        item["source_title_raw"] = item["title"]
        item["report_metadata"] = report
        item["report_date"] = source.get("report_date")
        item["report_time"] = source.get("report_time")
        item["report_timezone"] = source.get("report_timezone")
        item["location_label"] = source.get("location_label")
        item["strategy_source_record"] = source.get("strategy_source_record") or {}
        item["strategy_location_record"] = source.get("strategy_location_record") or {}
        item["official_statistics"] = source.get("official_statistics") or {}
        item["source_scope"] = "strategy_postgresql_one_shot" if is_strategy_source else "whatsapp_one_shot"
        # Normalize/parse the canonical output title and filename at queue entry,
        # before applying the OR identity gates. Raw title remains immutable evidence.
        _apply_canonical_youtube_identity(item, source)
        # A one-shot video is processed as a video, not as an uploader/channel
        # discovery task. This prevents channel resolution and playlist expansion
        # from delaying the current video's title gate and authorized download.
        # Explicit playlist URLs supplied separately are registered by report
        # intake as optional containers; their videos are screened independently.
        related_sources = {"source_ids": [], "scheduled": 0, "warnings": []}
        for field in ("channel_url", "uploader_url", "channel_webpage_url", "playlist_url", "playlist_id"):
            item.pop(field, None)

        screening = _youtube_metadata_screening(item, source)
        item["metadata_screening"] = screening
        ok, eligibility = _youtube_pipeline_eligibility(item, source)
        visual = {"status": "skipped", "reason": "Nama/judul atau metadata sudah cocok; pemeriksaan visual tidak diperlukan untuk gerbang unduhan."}
        if not ok:
            visual = _screen_report_identification_preview(item, source, duration_seconds=8)
            item["identification_visual_screening"] = visual
            ok, eligibility = _youtube_pipeline_eligibility(item, source)
        item["pipeline_eligibility"] = eligibility
        item["source_metadata_item"] = None
        if not ok:
            # Absence of evidence or an unavailable model is pending, not a
            # negative decision. Recheck automatically when metadata/model recovers.
            stored = dict(item)
            for field in ("url", "watch_url", "webpage_url", "original_url"):
                stored.pop(field, None)
            attempts = int(job.get("identification_visual_attempts", 0) or 0) + 1
            _update_report_video_job(job_id, {
                "status": "pending_identity_review", "stage": "Menunggu bukti identitas tambahan",
                "message": visual.get("reason") or screening.get("pipeline_reason") or "Belum cukup bukti; tidak diunduh dan tidak dihapus.",
                "title": item.get("title"), "metadata_screening": screening,
                "identification_visual_screening": visual, "identification_visual_attempts": attempts,
                "analysis_eligibility": {"eligible": False, **eligibility},
                "source_inventory_status": "pending_identity_review", "related_source_ids": related_sources.get("source_ids", []),
                "related_sources_scheduled": related_sources.get("scheduled", 0),
                "related_source_warnings": related_sources.get("warnings", []),
                "next_attempt_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds"),
                "url": None, "source_metadata_item": stored, "downloaded_path": None,
            })
            return

        event = _youtube_event_fields(item, source)
        item["monitoring_metadata"] = screening.get("monitoring_recognition") or _youtube_monitoring_metadata(item, source)
        item["canonical_title"] = event.get("canonical_title")
        item["display_title"] = event.get("canonical_title") or item.get("title")
        item["standard_filename"] = _youtube_download_base_name(item, source) + ".mp4"
        item["standard_identity_key"] = _youtube_standard_identity_key(item, source)
        item["analysis_eligibility"] = {
            "eligible": True, **eligibility,
            "event_date": event.get("date"), "event_time": event.get("time"),
            "location": event.get("location"), "canonical_title": event.get("canonical_title"),
            "canonical_title_complete": bool(event.get("canonical_title_complete")),
            "reason": eligibility.get("reason") or "Video lolos salah satu jalur bukti identitas.",
        }
        _apply_canonical_youtube_identity(item, source)

        if item.get("is_live_now") or item.get("is_upcoming"):
            retry_state=_live_archive_retry_update(job)
            _update_report_video_job(job_id,{**retry_state,"source_metadata_item":item if retry_state.get("status")=="waiting_live_archive" else None})
            return

        if not job.get("rights_confirmed"):
            stored_metadata_item = dict(item)
            for field in ("url", "watch_url", "webpage_url", "original_url", "channel_url", "uploader_url", "channel_webpage_url", "playlist_url"):
                stored_metadata_item.pop(field, None)
            _update_report_video_job(job_id, {
                "status": "awaiting_rights", "stage": "Menunggu konfirmasi hak/izin unduh",
                "source_inventory_status": "one_shot_not_persisted", "related_source_ids": [],
                "metadata_screening": screening, "analysis_eligibility": item["analysis_eligibility"],
                "source_metadata_item": stored_metadata_item,
                "message": "Video lolos identifikasi berbasis bukti. ID video disimpan sementara; konfirmasi hak diperlukan sebelum unduh.",
            })
            return

        _update_report_video_job(job_id, {
            "source_metadata_item": item, "source_inventory_status": "one_shot_not_persisted",
            "related_sources_added": len(related_sources.get("source_ids", [])),
            "related_source_ids": related_sources.get("source_ids", []),
            "related_sources_scheduled": related_sources.get("scheduled", 0),
            "related_source_warnings": related_sources.get("warnings", []),
            "source_name_match": item.get("source_name_match"), "metadata_screening": screening,
            "analysis_eligibility": item.get("analysis_eligibility"),
            "status": "downloading", "stage": "Identifikasi lolos · mengunduh satu video",
            "analysis_pipeline": {"process_id": "full_video_analysis", "status": "queued", "queue": "ai_analysis_queue"},
        })

        from ..services import multipc
        if not multipc.allows(event.get("location")):
            forwarded=not job.get("cluster_handoff") and multipc.offer(item.get("video_id") or job.get("video_id"),event,job.get("rights_confirmed") is True)
            _update_report_video_job(job_id,{"status":"assigned_elsewhere","assignment_epoch":multipc.configuration().get("epoch","independent"),"assignment_location":event.get("location"),"stage":"Multi-PC: diteruskan ke pemilik" if forwarded else "Multi-PC: dimiliki PC lain / identitas berbeda","next_attempt_at":None,"message":"Pekerjaan dipertahankan, tidak diunduh pada PC ini."})
            return
        # Reuse an existing registered copy before consulting the global yt-dlp
        # archive. This avoids reporting a false failure when the video was already
        # downloaded through another source/WhatsApp intake.
        existing_media_path = _existing_media_path_for_video(str(item.get("video_id") or ""))
        if existing_media_path:
            media = {"status": "downloaded", "path": existing_media_path,
                     "bytes": Path(existing_media_path).stat().st_size, "reused_existing": True}
        else:
            media = _download_youtube_authorized(item, source)
        if media.get("status") == "already_archived":
            _update_report_video_job(job_id, {
                "status": "already_archived", "stage": "ID sudah tercatat pada arsip unduhan",
                "message": "ID video sudah ada pada arsip yt-dlp, tetapi lokasi file belum ditemukan di Media Library. Sistem tidak mengunduh ulang otomatis; periksa folder unduhan dan lakukan rekonsiliasi file.",
                "next_attempt_at": None,
            })
            return
        if media.get("status") == "rate_limited":
            # A capacity limit is not a media failure. Keep the job pending without
            # a finite retry budget and schedule it near the next available slot.
            attempts = int(job.get("rate_limit_attempts", 0)) + 1
            retry_after = max(60, min(3600, int(media.get("retry_after_seconds") or 600)))
            _update_report_video_job(job_id, {
                "status": "queued_retry",
                "stage": "Menunggu slot unduh global",
                "rate_limit_attempts": attempts,
                "next_attempt_at": (datetime.now(timezone.utc) + timedelta(seconds=retry_after)).isoformat(timespec="seconds"),
                "message": media.get("message") or "Batas kapasitas global tercapai; pekerjaan tetap di antrean dan akan dicoba saat slot tersedia.",
            })
            return
        if media.get("status") in {"duplicate_filename", "already_archived"} and media.get("existing_path"):
            media = {**media, "status": "downloaded", "path": media["existing_path"],
                     "bytes": Path(media["existing_path"]).stat().st_size}
        if media.get("status") != "downloaded":
            attempts = int(job.get("download_attempts", 0)) + 1
            # Retry only explicitly transient failures, but do not convert a
            # repeated network/HTTP interruption into a permanent failed job.
            # Access/rights/private/DRM failures remain terminal when retryable=False.
            retry = bool(media.get("retryable"))
            next_retry = datetime.now(timezone.utc) + timedelta(minutes=min(120, 5 * (2 ** min(attempts - 1, 4))))
            _update_report_video_job(job_id, {
                "status": "queued_retry" if retry else "failed",
                "stage": "Retry unduhan" if retry else "Unduhan gagal",
                "download_attempts": attempts,
                "next_attempt_at": next_retry.isoformat(timespec="seconds") if retry else None,
                "message": media.get("message") or media.get("status"),
            })
            return

        item["downloaded_path"] = media["path"]
        item["downloaded_bytes"] = int(media.get("bytes") or Path(media["path"]).stat().st_size)
        item["media_status"] = "downloaded_authorized_youtube_report"
        # Strip all URL values before writing any persistent library/history row.
        item.pop("watch_url", None)
        item.pop("url", None)
        for field in ("channel_url", "uploader_url", "channel_webpage_url", "playlist_url"):
            item.pop(field, None)
        registration = _register_youtube_download(
            media["path"], item, source,
            str(source.get("source_origin") or source.get("source_manager_type") or "youtube"))
        analysis_pipeline = _enqueue_ai_analysis_for_download(media["path"], item)
        trimmer_receipt = (registration or {}).get("automatic_trimmer") or {"status": "queued_retry", "reason": "Pendaftaran Trimmer belum terkonfirmasi; rekonsiliasi Media Library akan mencoba ulang."}
        _update_report_video_job(job_id, {
            "status": "downloaded", "stage": "Sumber tersimpan · Trimmer otomatis dijadwalkan",
            "downloaded_path": str((registration or {}).get("path") or media["path"]),
            "downloaded_filename": str((registration or {}).get("filename") or Path(media["path"]).name),
            "downloaded_bytes": item["downloaded_bytes"],
            "media_library_id": (registration or {}).get("media_library_id"),
            "trimmer_pipeline": {**dict(trimmer_receipt), "source_video_id": (registration or {}).get("source_video_id"),
                                 "source_path": str((registration or {}).get("path") or media["path"])},
            "analysis_pipeline": analysis_pipeline,
            "related_sources_added": len(related_sources.get("source_ids", [])),
            "related_source_ids": related_sources.get("source_ids", []),
            "related_sources_scheduled": related_sources.get("scheduled", 0),
            "related_source_warnings": related_sources.get("warnings", []),
            "source_inventory_status": "one_shot_not_persisted",
            "source_metadata_item": None, "url": None, "completed_at": _now(),
            "message": "Video berhasil diunduh sebagai satu item. Tidak ada URL induk/channel/video yang ditambahkan ke Manajemen Sumber; file dan hasil analisis disimpan pada data persisten.",
        })
    except Exception as exc:
        attempts = int(job.get("attempts", 0)) + 1
        retryable = attempts < 30
        delay_minutes = min(360, 5 * (2 ** min(attempts - 1, 6)))
        next_retry = datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)
        _update_report_video_job(job_id, {
            "status": "queued_retry" if retryable else "failed",
            "stage": "Gangguan intake · retry bertahap" if retryable else "Perlu pemeriksaan manual setelah 30 percobaan",
            "attempts": attempts,
            "next_attempt_at": next_retry.isoformat(timespec="seconds") if retryable else None,
            "message": str(getattr(exc, "detail", exc))[:500],
        })
        log.exception("One-shot video WhatsApp %s gagal diproses", job_id)


def _report_video_inflight_limit() -> int:
    """Adapt the one-shot queue admission ceiling to current desktop headroom."""
    global _REPORT_VIDEO_CAPACITY_CACHE,_REPORT_VIDEO_CAPACITY_AT
    now=time.monotonic()
    if now-_REPORT_VIDEO_CAPACITY_AT<5:
        return _REPORT_VIDEO_CAPACITY_CACHE
    with _REPORT_VIDEO_CAPACITY_LOCK:
        now=time.monotonic()
        if now-_REPORT_VIDEO_CAPACITY_AT<5:
            return _REPORT_VIDEO_CAPACITY_CACHE
        capacity=_REPORT_VIDEO_MAX_INFLIGHT
        try:
            from ..core.uaip.resources import resource_snapshot
            snapshot=resource_snapshot() or {}
            summary=snapshot.get('summary') or {}
            available_ram=float(summary.get('available_ram_gb') or 0)
            cpu_load=float(summary.get('cpu_load_percent') or 0)
            free_disk=int((snapshot.get('storage') or {}).get('free_bytes') or 0)
            if free_disk and free_disk < 10*1024**3:
                capacity=2
            elif (available_ram and available_ram < 3.2) or cpu_load >= 82:
                capacity=4
            elif (available_ram and available_ram < 5.0) or cpu_load >= 70:
                capacity=8
        except Exception:
            capacity=6
        _REPORT_VIDEO_CAPACITY_CACHE=max(1,min(_REPORT_VIDEO_MAX_INFLIGHT,int(capacity)))
        _REPORT_VIDEO_CAPACITY_AT=now
        return _REPORT_VIDEO_CAPACITY_CACHE


def _schedule_report_video_job(job_id: str) -> bool:
    if not job_id:
        return False
    key = f"one-shot:{job_id}"
    with _REPORT_VIDEO_PENDING_LOCK:
        if key in _REPORT_VIDEO_PENDING:
            return False
        if len(_REPORT_VIDEO_PENDING) >= _REPORT_VIDEO_MAX_INFLIGHT:
            return False
    capacity=_report_video_inflight_limit()
    with _REPORT_VIDEO_PENDING_LOCK:
        if key in _REPORT_VIDEO_PENDING or len(_REPORT_VIDEO_PENDING) >= capacity:
            return False
        _REPORT_VIDEO_PENDING.add(key)
    try:
        future = _REPORT_VIDEO_EXECUTOR.submit(_run_report_video_job, job_id)
    except Exception:
        with _REPORT_VIDEO_PENDING_LOCK:
            _REPORT_VIDEO_PENDING.discard(key)
        raise
    def clear_pending(_future) -> None:
        with _REPORT_VIDEO_PENDING_LOCK:
            _REPORT_VIDEO_PENDING.discard(key)
        # Refill immediately when a worker frees a slot. Previously the queue
        # could remain partially idle until the next one-minute monitor tick.
        try:
            _retry_due_report_video_jobs()
        except Exception:
            log.exception("Refill antrean video satuan setelah worker selesai tertunda")
    future.add_done_callback(clear_pending)
    return True


def _report_video_retry_candidates(limit: int = 100) -> dict:
    """Fetch only non-terminal jobs eligible for automatic retry."""
    global _REPORT_VIDEO_LEGACY_CHECK_AT
    statuses=("queued_source_discovery","source_discovery","title_metadata_check",
              "queued_retry","waiting_live_archive","pending_identity_review","assigned_elsewhere")
    placeholders=','.join('?' for _ in statuses)
    try:
        try:
            from ..services.monitoring_dashboard import priority_sql_order_clause
            priority_order, priority_params = priority_sql_order_clause('payload_json')
        except Exception:
            priority_order, priority_params = '999', []
        rows=db.query(
            f"SELECT job_id,payload_json FROM source_video_jobs WHERE status IN ({placeholders}) "
            "AND (CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.next_attempt_at') END IS NULL "
            "OR datetime(CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.next_attempt_at') END)<=datetime('now')) "
            f"ORDER BY {priority_order}, created_at ASC,updated_at ASC,job_id ASC LIMIT ?",
            (*statuses,*priority_params,max(1,min(int(limit),500))))
        selected={}
        for row in rows:
            try:
                payload=json.loads(row.get('payload_json') or '{}')
                if isinstance(payload,dict): selected[str(row['job_id'])]=payload
            except (TypeError,ValueError): continue
        if selected:return selected
        # Empty eligible projection is authoritative when the SQLite queue
        # already contains jobs. Fall back to the JSON mirror only for an
        # empty/uninitialized DB or a query failure.
        if db.query_one("SELECT 1 AS present FROM source_video_jobs LIMIT 1"):
            # SQLite is authoritative once initialized. An empty due projection
            # means all persisted jobs are waiting for their retry time; do not
            # decode the full JSON mirror every minute for a large historical queue.
            return {}
    except Exception as exc:
        log.debug("Query antrean retry terbatas gagal; memakai fallback mirror: %s",exc)
    return _report_video_jobs()


def _retry_due_report_video_jobs() -> int:
    jobs = _report_video_retry_candidates(100)
    now = datetime.now(timezone.utc)
    with _REPORT_VIDEO_PENDING_LOCK:
        pending_job_ids={value.split(':',1)[1] for value in _REPORT_VIDEO_PENDING if value.startswith('one-shot:')}
    due: list[str] = []
    for job_id, job in jobs.items():
        if not isinstance(job, dict) or str(job_id) in pending_job_ids:
            continue
        status = str(job.get("status") or "")
        if status == "assigned_elsewhere":
            from ..services import multipc
            cfg=multipc.configuration()
            location=job.get("assignment_location") or (job.get("report_metadata") or {}).get("location")
            if not location or not multipc.allows(location) or job.get("assignment_epoch")==cfg.get("epoch", "independent"):
                continue
            _update_report_video_job(job_id,{"status":"queued_source_discovery","next_attempt_at":None,"stage":"Assignment berubah; periksa ulang"})
            status="queued_source_discovery"
            job={**job,"next_attempt_at":None}
        if status not in {"queued_source_discovery", "source_discovery", "title_metadata_check", "queued_retry", "waiting_live_archive", "pending_identity_review"}:
            continue
        # Transient discovery/download errors and capacity waits remain queued;
        # terminal access/rights failures are marked explicitly by the worker.
        # If the process exits while a worker is discovering sources, a fresh
        # backend process can recover it after ten minutes. In-process jobs are
        # protected by the pending lock and will not be duplicated.
        if status == "source_discovery":
            try:
                started = datetime.fromisoformat(str(job.get("source_discovery_started_at") or job.get("updated_at") or "").replace("Z", "+00:00"))
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                if now - started < timedelta(minutes=10):
                    continue
            except (TypeError, ValueError):
                pass
        raw = job.get("next_attempt_at")
        try:
            when = datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else now
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            when = now
        if when <= now:
            retry_update={"status": "queued_source_discovery" if status in {"queued_source_discovery", "source_discovery"} else "queued_retry",
                          "stage": "Retry otomatis metadata/sumber"}
            if status=="waiting_live_archive":
                retry_update["refresh_live_metadata"]=True
            _update_report_video_job(job_id,retry_update)
            due.append(job_id)
    scheduled = 0
    # Let the admission function enforce the live worker capacity. Scheduling
    # only the first ten here under-filled the pool after a historical burst.
    for job_id in due:
        try:
            scheduled += int(_schedule_report_video_job(job_id))
        except RuntimeError:
            pass
    return scheduled

def _youtube_standard_identity_key(item: dict, source: dict | None = None) -> str | None:
    """Strong cross-channel key only when the canonical event filename is explicit."""
    source = source or {}
    fields = _youtube_event_fields(item, source)
    location = re.sub(r"[^a-z0-9]+", "", str(fields.get("location") or "").casefold())
    event_is_explicit = bool(fields.get("date") and fields.get("time")
                             and "youtube_publish" not in str(fields.get("name_source") or "")
                             and location not in {"", "tanpalokasi", "lokasi"})
    if event_is_explicit:
        # Canonical identity excludes traffic condition: a revised report may
        # correct Padat -> Macet while describing the same node/date/time event.
        node_key = re.sub(r"[^a-z0-9]+", "", str(fields.get("location") or "").casefold())
        event_date = str(fields.get("date") or "")
        event_time = re.sub(r"[^0-9]", "", str(fields.get("time") or ""))[:4]
        zone = str(fields.get("timezone") or "").upper()
        if node_key and event_date and event_time:
            raw_key = "|".join((node_key, event_date, event_time, zone))
            return "canonical_event:" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
    return None


def _youtube_title_duration_review_key(item: dict) -> str | None:
    """Conservative fuzzy key used for operator review, never for auto-exclusion."""
    title = unicodedata.normalize("NFKC", str(item.get("title") or "")).casefold()
    title = re.sub(r"\b(live|livestream|streaming|official|resmi|4k|1080p|720p)\b", " ", title)
    title = re.sub(r"[^a-z0-9]+", " ", title).strip()
    try:
        duration = float(item.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if len(title) < 24 or duration < 10:
        return None
    return f"title_duration:{title[:180]}:{int(round(duration / 2.0))}"


def _youtube_event_review_key(item: dict, source: dict | None = None) -> str | None:
    """Event metadata similarity (ignores traffic label); review-only, not proof of identical footage."""
    fields = _youtube_event_fields(item, source or {})
    location = re.sub(r"[^a-z0-9]+", "", str(fields.get("location") or "").casefold())
    if (not fields.get("date") or not fields.get("time") or not location
            or location in {"tanpalokasi", "lokasi"}
            or fields.get("timezone") not in {"WIB", "WITA", "WIT"}
            or "youtube_publish" in str(fields.get("name_source") or "")):
        return None
    try:
        hh, mm = [int(x) for x in re.split(r"[:.]", str(fields["time"]))[:2]]
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
    except (TypeError, ValueError):
        return None
    return f"event:{fields['date']}:{hh:02d}{mm:02d}:{location}"

def _same_standard_identity_duplicate_map(incoming: list[dict], known: list[dict]) -> dict[str, str]:
    """Same canonical node/time/date identifies an event, not necessarily a revision."""
    return {}


def _youtube_possible_duplicate_map(incoming: list[dict], known: list[dict]) -> dict[str, list[dict]]:
    """Return review-only duplicate candidates from event or title/duration similarity."""
    by_id = {str(row["video_id"]): row for row in [*known, *incoming]
             if isinstance(row, dict) and row.get("video_id")}
    groups: dict[tuple[str, str], list[str]] = {}
    for vid, row in by_id.items():
        row_source = {"location_label": row.get("location_label") or row.get("location") or ""}
        event_key = _youtube_event_review_key(row, row_source)
        title_key = _youtube_title_duration_review_key(row)
        for kind, key in (("event_metadata_match", event_key), ("title_duration_match", title_key)):
            if key:
                groups.setdefault((kind, key), []).append(vid)
    result: dict[str, list[dict]] = {}
    for (kind, _), ids in groups.items():
        ids = list(dict.fromkeys(ids))
        if len(ids) < 2:
            continue
        for vid in ids:
            peers = [other for other in ids if other != vid]
            result.setdefault(vid, []).extend({"video_id": peer, "reason": kind} for peer in peers[:5])
    for vid, rows in result.items():
        seen = set(); unique = []
        for row in rows:
            if row["video_id"] not in seen:
                seen.add(row["video_id"]); unique.append(row)
        result[vid] = unique[:8]
    return result

def _unique_youtube_download_base_name(out_dir: Path, base_name: str) -> str:
    """Avoid collisions while preserving the canonical filename plus _NN suffix."""
    out_dir.mkdir(parents=True, exist_ok=True)
    candidate = base_name
    index = 1
    existing_names = {p.name.casefold() for p in out_dir.iterdir() if p.is_file()}
    while any(name == f"{candidate}.mp4".casefold()
               or name == f"{candidate}.mkv".casefold()
               or name.startswith(f"{candidate}.".casefold())
               or name.startswith(f"{candidate}.mp4.part".casefold())
               for name in existing_names):
        candidate = f"{base_name}_{index:02d}"
        index += 1
    return candidate


def _youtube_node_day_folder(item: dict, source: dict) -> Path:
    """Persistent per-node/per-event-day folder for all downloader sources."""
    from ..downloader.naming import clean_component
    event = _youtube_event_fields(item, source)
    location = clean_component(event.get("location") or "Simpul Belum Teridentifikasi")
    date_value = str(event.get("date") or "TanggalBelumTeridentifikasi")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_value):
        date_value = "TanggalBelumTeridentifikasi"
    # Folder names are the canonical node label plus event date; source/channel
    # IDs remain in DB provenance, not as a second fragmented directory tree.
    node_folder = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", " ", location)
    node_folder = re.sub(r"\s+", " ", node_folder).strip(" .")[:90] or "Simpul Belum Teridentifikasi"
    return paths.data / "youtube_downloads" / node_folder / date_value


def _update_youtube_queue_state(source_id: str, video_id: str, values: dict) -> None:
    """Atomically update one durable queue row without overwriting other workers' rows."""
    with _YOUTUBE_QUEUE_STATE_LOCK:
        rows = _read_json("youtube_download_queue.json", [])
        if not isinstance(rows, list):
            rows = []
        found = False
        for row in rows:
            if (isinstance(row, dict) and str(row.get("source_id") or "") == str(source_id)
                    and str(row.get("video_id") or "") == str(video_id)):
                row.update(values)
                row["updated_at"] = _now()
                found = True
                break
        if not found:
            rows.append({"source_id": str(source_id), "video_id": str(video_id),
                         "queued_at": _now(), "attempts": 0, **values, "updated_at": _now()})
        _write_json("youtube_download_queue.json", rows[-50000:])


def _append_youtube_decision(video_id: str, status: str, reason: str, *,
                             source_id: str = "", title: str = "", path: str = "") -> None:
    """Keep an auditable decision trail even when rejected items leave the active inventory."""
    if not video_id:
        return
    with _YOUTUBE_QUEUE_STATE_LOCK:
        rows = _read_json("youtube_video_decisions.json", [])
        if not isinstance(rows, list):
            rows = []
        event_key = f"{video_id}:{status}"
        previous = next((row for row in reversed(rows)
                         if isinstance(row, dict) and row.get("event_key") == event_key), None)
        event = {"event_key": event_key, "video_id": str(video_id), "source_id": str(source_id or ""),
                 "title": str(title or "")[:300], "status": str(status),
                 "reason": str(reason or "")[:600], "path": str(path or ""),
                 "at": _now()}
        if previous:
            previous.update(event)
        else:
            rows.append(event)
        _write_json("youtube_video_decisions.json", rows[-20000:])


def _download_youtube_authorized(item: dict, source: dict, progress_callback=None) -> dict:
    """Download accessible media with short critical sections and concurrent transfers.

    The old implementation held `_YOUTUBE_DOWNLOAD_LOCK` for the entire network
    transfer. That serialized every video, even when independent workers were
    available. This version reserves a global hourly slot and start-rate slot under
    the lock, releases it during yt-dlp/FFmpeg work, then commits or releases the
    reservation. Reservations prevent concurrent workers from exceeding the cap.
    """
    from ..downloader.ytdlp import YtDlpDownloader, DownloadFailedError
    import uuid as _uuid

    from ..services import multipc
    if multipc.configuration()["mode"]!="independent" and not multipc.allows(_youtube_event_fields(item,source).get("location")):
        return {"status":"assigned_elsewhere","retryable":True,"message":"Multi-PC: lokasi dimiliki PC lain"}
    out_dir = _youtube_node_day_folder(item, source)
    out_dir.mkdir(parents=True, exist_ok=True)
    requested_base = _youtube_download_base_name(item, source)
    downloader = YtDlpDownloader()
    video_id = str(item.get("video_id", "")).strip()
    watch_url = str(item.get("watch_url") or item.get("url") or item.get("webpage_url") or "").strip()
    if not watch_url and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        watch_url = f"https://www.youtube.com/watch?v={video_id}"
    if not watch_url:
        return {"status": "failed", "retryable": False, "message": "URL video tidak tersedia untuk downloader."}

    token = _uuid.uuid4().hex
    reservation_created = False
    archive = _download_archive_path()
    configured_gap = max(5, min(60, int(source.get("download_delay_seconds", 8))))
    reservation_state = None
    # Wait without holding the lock. Another worker can reserve/start a different
    # transfer during this interval; after waking, this worker rechecks all limits.
    for _attempt in range(12):
        wait_s = 0.0
        with _YOUTUBE_DOWNLOAD_LOCK:
            now = datetime.now(timezone.utc)
            rate = _read_json("youtube_download_rate.json", {"timestamps": [], "reservations": []})
            if not isinstance(rate, dict):
                rate = {"timestamps": [], "reservations": []}
            stamps = []
            for raw in rate.get("timestamps", []):
                try:
                    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if now - dt < timedelta(hours=1):
                        stamps.append(dt)
                except (TypeError, ValueError):
                    continue
            reservations = []
            for row in rate.get("reservations", []):
                if not isinstance(row, dict):
                    continue
                try:
                    dt = datetime.fromisoformat(str(row.get("started_at") or "").replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if now - dt < timedelta(hours=2):
                        reservations.append(row)
                except (TypeError, ValueError):
                    continue
            if video_id and any(str(row.get("video_id") or "") == video_id for row in reservations):
                return {"status": "rate_limited", "retryable": True, "retry_after_seconds": 60,
                        "message": "Video yang sama sudah memiliki slot unduhan aktif; antrean menunggu hasil worker tersebut."}
            current_cfg = _config()
            yt_policy = current_cfg.get("youtube", {})
            cap = max(0, min(100, int(yt_policy.get("max_downloads_per_hour", 0) or 0)))
            target = max(25, min(100, int(yt_policy.get("target_downloads_per_hour", 25) or 25)))
            # Retain support for an explicitly configured legacy ceiling only when
            # non-zero; the Rev135.9 migration and UI set it to zero by default.
            if cap > 0 and len(stamps) + len(reservations) >= cap:
                oldest_values = stamps + [datetime.fromisoformat(str(row["started_at"]).replace("Z", "+00:00"))
                                          for row in reservations]
                oldest = min(oldest_values) if oldest_values else now
                retry_after = max(60, min(3600, int(3600 - (now - oldest).total_seconds()) + 5))
                return {"status": "rate_limited", "retryable": True,
                        "retry_after_seconds": retry_after,
                        "message": f"Batas operator {cap} file/jam tercapai; video tetap di antrean."}
            # Adapt start spacing to the rolling-hour target. Catch-up mode uses
            # the safe minimum gap; after the target is reached, spacing expands.
            if len(stamps) < target:
                min_gap = min(configured_gap, 5)
            else:
                min_gap = min(60, max(configured_gap, int(round(configured_gap * 1.5))))
            last_start = rate.get("last_started_at")
            if last_start:
                try:
                    last_dt = datetime.fromisoformat(str(last_start).replace("Z", "+00:00"))
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    wait_s = min_gap - (now - last_dt).total_seconds()
                except (TypeError, ValueError):
                    wait_s = 0.0
            if wait_s <= 0:
                archived = {line.strip().split()[-1] for line in archive.read_text(
                    encoding="utf-8", errors="ignore").splitlines() if line.strip()}
                if video_id and video_id in archived:
                    return {"status": "already_archived", "message": "ID video sudah tercatat dalam arsip unduhan global."}
                # Avoid filename collisions between concurrently running transfers.
                used_bases = {str(row.get("base_name") or "").casefold() for row in reservations}
                base = _unique_youtube_download_base_name(out_dir, requested_base)
                candidate = base
                suffix = 2
                while candidate.casefold() in used_bases:
                    candidate = f"{base}_{suffix:02d}"
                    suffix += 1
                reservations.append({"token": token, "video_id": video_id, "base_name": candidate,
                                     "started_at": now.isoformat(timespec="seconds")})
                rate.update({"timestamps": [x.isoformat(timespec="seconds") for x in stamps],
                             "reservations": reservations,
                             "last_started_at": now.isoformat(timespec="seconds"),
                             "hourly_limit": cap or None, "hourly_target": target})
                _write_json("youtube_download_rate.json", rate)
                reservation_state = {"base": candidate, "cap": cap, "target": target}
                reservation_created = True
            else:
                wait_s = max(0.1, min(60.0, wait_s))
        if reservation_created:
            break
        time.sleep(wait_s)
    if not reservation_created:
        return {"status": "rate_limited", "retryable": True, "retry_after_seconds": 60,
                "message": "Slot unduhan belum tersedia setelah beberapa pemeriksaan; video tetap di antrean."}

    try:
        # The network transfer and media validation deliberately run outside the
        # hourly reservation lock. All entry points still share one global resource gate.
        from ..core.uaip.download_admission import slot as download_slot, DownloadAdmissionStopped
        event_fields_for_priority=_youtube_event_fields(item,source)
        today_local=datetime.now(ZoneInfo("Asia/Jakarta")).date().isoformat()
        download_priority, download_priority_trace = _source_download_priority(
            event_fields_for_priority, item, source, today_local)
        log.debug("Source download priority=%s trace=%s", download_priority, download_priority_trace)
        try:
            with download_slot(role="source_manager",priority=download_priority):
                result = downloader.download(watch_url, out_dir, reservation_state["base"],
                                              int(source.get("download_quality", 1080) if source.get("download_quality") is not None else 1080),
                                              progress_callback or (lambda progress: None), threading.Event(),
                                              archive_file=None)
        except DownloadAdmissionStopped as exc:
            raise DownloadFailedError(str(exc), retryable=True) from exc
        with _YOUTUBE_DOWNLOAD_LOCK:
            rate = _read_json("youtube_download_rate.json", {"timestamps": [], "reservations": []})
            if not isinstance(rate, dict):
                rate = {"timestamps": [], "reservations": []}
            reservations = [row for row in rate.get("reservations", [])
                            if isinstance(row, dict) and row.get("token") != token]
            stamps = list(rate.get("timestamps", []))
            if video_id:
                with archive.open("a", encoding="utf-8") as handle:
                    handle.write(f"youtube {video_id}\n")
            stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            stamps.append(stamp)
            rate.update({"timestamps": stamps, "reservations": reservations,
                         "last_success_at": stamp, "hourly_limit": reservation_state["cap"] or None,
                         "hourly_target": reservation_state["target"]})
            _write_json("youtube_download_rate.json", rate)
        return {"status": "downloaded", "path": str(result.path), "bytes": result.size,
                "height": result.height, "title": result.title}
    except DownloadFailedError as exc:
        with _YOUTUBE_DOWNLOAD_LOCK:
            rate = _read_json("youtube_download_rate.json", {"timestamps": [], "reservations": []})
            if isinstance(rate, dict):
                rate["reservations"] = [row for row in rate.get("reservations", [])
                                        if not isinstance(row, dict) or row.get("token") != token]
                _write_json("youtube_download_rate.json", rate)
        return {"status": "failed", "message": str(exc), "retryable": exc.retryable,
                "retry_after_seconds": getattr(exc, "retry_after_seconds", None)}
    except Exception as exc:
        with _YOUTUBE_DOWNLOAD_LOCK:
            rate = _read_json("youtube_download_rate.json", {"timestamps": [], "reservations": []})
            if isinstance(rate, dict):
                rate["reservations"] = [row for row in rate.get("reservations", [])
                                        if not isinstance(row, dict) or row.get("token") != token]
                _write_json("youtube_download_rate.json", rate)
        return {"status": "failed", "message": str(exc)[:400], "retryable": False}


def _youtube_row_source_ids(row: dict | None) -> list[str]:
    if not isinstance(row, dict):
        return []
    values = list(row.get("source_ids") or [])
    if row.get("source_id"):
        values.append(row.get("source_id"))
    for entry in row.get("source_history") or []:
        if isinstance(entry, dict) and entry.get("source_id"):
            values.append(entry.get("source_id"))
    return list(dict.fromkeys(str(value) for value in values if value))


def _maybe_remove_exhausted_source(cfg: dict, source_id: str) -> bool:
    """Remove a source container only after every discovered video is terminally rejected/deleted."""
    youtube = cfg.get("youtube", {}) if isinstance(cfg, dict) else {}
    source = next((row for row in youtube.get("sources", []) if isinstance(row, dict)
                   and str(row.get("source_id") or "") == str(source_id)), None)
    if not source:
        return False
    seen = list(dict.fromkeys(str(value) for value in (source.get("seen_video_ids") or []) if value))
    if not seen:
        return False
    terminal = {"rejected", "rejected_visual", "rejected_metadata", "rejected_by_user",
                "deleted", "deleted_by_user", "deleted_superseded", "superseded_file_deleted"}
    decisions = _read_json("youtube_video_decisions.json", [])
    latest = {}
    for row in decisions if isinstance(decisions, list) else []:
        if not isinstance(row, dict) or str(row.get("source_id") or "") != str(source_id):
            continue
        video_id = str(row.get("video_id") or "")
        if video_id:
            latest[video_id] = str(row.get("status") or "")
    suppressed = _read_json("suppressed_video_ids.json", {})
    if not isinstance(suppressed, dict): suppressed = {}
    if not all(latest.get(video_id) in terminal or video_id in suppressed for video_id in seen):
        return False
    queue = _read_json("youtube_download_queue.json", [])
    active = {"queued", "queued_for_download", "queued_for_next_cycle", "retry_wait",
              "download_preflight_retry", "download_postflight_retry", "visual_screen_retry",
              "pending_identity_review", "downloading", "pending_identity_review"}
    if any(isinstance(row, dict) and str(row.get("source_id") or "") == str(source_id)
           and str(row.get("queue_status") or "queued") in active for row in (queue if isinstance(queue, list) else [])):
        return False
    if any(isinstance(row, dict) and str(source_id) in _youtube_row_source_ids(row)
           for row in youtube.get("videos", [])):
        return False
    youtube["sources"] = [row for row in youtube.get("sources", [])
                          if not isinstance(row, dict) or str(row.get("source_id") or "") != str(source_id)]
    cleanup_log = _read_json("youtube_source_cleanup_log.json", [])
    if not isinstance(cleanup_log, list): cleanup_log = []
    cleanup_log.append({"source_id": str(source_id), "status": "removed_empty_after_all_videos_rejected_or_deleted",
                        "seen_video_count": len(seen), "removed_at": _now()})
    _write_json("youtube_source_cleanup_log.json", cleanup_log[-1000:])
    return True


def _suppress_youtube_video_id(video_id: str, reason: str) -> None:
    """Permanently suppress a deleted/rejected video ID and purge source-side history."""
    vid = str(video_id or "").strip()
    if not VIDEO_ID_RE.fullmatch(vid):
        return
    suppressed = _read_json("suppressed_video_ids.json", {})
    if not isinstance(suppressed, dict):
        suppressed = {}
    suppressed[vid] = {"reason": str(reason or "Dihapus/ditolak")[:240], "at": _now()}
    _write_json("suppressed_video_ids.json", suppressed)
    cfg = _config()
    youtube = cfg.get("youtube", {})
    youtube["videos"] = [row for row in youtube.get("videos", [])
                         if not isinstance(row, dict) or str(row.get("video_id") or "") != vid]
    # Source membership is updated below after queue rows have also been purged.
    for name in ("youtube_download_queue.json", "youtube_pending_downloads.json"):
        rows = _read_json(name, [])
        if isinstance(rows, list):
            _write_json(name, [row for row in rows if not isinstance(row, dict) or str(row.get("video_id") or "") != vid])
    # Source membership is updated only after queue and inventory purges.
    removed_source_ids = []
    for source in list(youtube.get("sources", [])):
        if not isinstance(source, dict):
            continue
        source["known_video_ids"] = [value for value in (source.get("known_video_ids") or []) if str(value) != vid]
        if _maybe_remove_exhausted_source(cfg, str(source.get("source_id") or "")):
            removed_source_ids.append(str(source.get("source_id") or ""))
    if removed_source_ids:
        log.info("Sumber YouTube dihapus karena seluruh video sudah ditolak/dihapus: %s", removed_source_ids)
    _write_json("config.json", cfg)
    # Also remove matching external-download jobs so Downloader history cannot
    # resurrect a missing/rejected item during the next startup reconciliation.
    manager = _DOWNLOAD_MANAGER
    if manager is not None and hasattr(manager, "batches"):
        for batch_id, batch in list(manager.batches.items()):
            kept_jobs = []
            removed_any = False
            for job in list(getattr(batch, "jobs", []) or []):
                meta = getattr(job, "metadata", {}) or {}
                job_video_id = str(meta.get("source_video_id") or meta.get("video_id") or "")
                if job_video_id == vid:
                    removed_any = True
                else:
                    kept_jobs.append(job)
            if removed_any:
                batch.jobs = kept_jobs
                if not kept_jobs:
                    manager.batches.pop(batch_id, None)
                    try:
                        (manager.history_dir / f"{batch_id}.json").unlink(missing_ok=True)
                    except OSError:
                        pass
                else:
                    try: manager.save(batch)
                    except Exception: log.warning("Riwayat Downloader %s belum dapat diperbarui.", batch_id)
    archive = _download_archive_path()
    try:
        kept = [line for line in archive.read_text(encoding="utf-8", errors="ignore").splitlines()
                if not line.strip().endswith(" " + vid) and line.strip() != vid]
        archive.write_text(("\n".join(kept) + "\n") if kept else "", encoding="utf-8")
    except OSError:
        log.warning("Arsip unduhan video %s belum dapat dibersihkan.", vid)


def _remove_rejected_youtube_video(
    existing: dict[str, dict],
    pending_by_id: dict[str, dict],
    queue_by_key: dict[tuple[str, str], dict],
    source_id: str,
    video_id: str,
    row: dict | None = None,
    reason: str = "Kandidat tidak cocok dan dikeluarkan dari antrean.",
) -> bool:
    """Purge a high-confidence rejected ID from every active source and queue.

    The suppression registry prevents future discovery cycles from reintroducing
    the ID. Original media and evidence remain on disk; only active source/queue links are removed.
    """
    vid = str(video_id or "").strip()
    if not vid or not str(source_id or "").strip():
        return False
    catalog_row = existing.get(vid) or (dict(row) if isinstance(row, dict) else {})
    pending = pending_by_id.get(vid) if isinstance(pending_by_id, dict) else None
    path_value = (catalog_row.get("downloaded_path") if isinstance(catalog_row, dict) else None)
    if not path_value and isinstance(pending, dict):
        path_value = pending.get("downloaded_path")
    _append_youtube_decision(vid, "rejected", reason, source_id=source_id,
                             title=str(catalog_row.get("title") or catalog_row.get("display_title") or ""),
                             path=str(path_value or ""))
    _suppress_youtube_video_id(vid, reason)
    if path_value:
        _purge_superseded_download(path_value, vid, reason)
    existing.pop(vid, None)
    if isinstance(pending_by_id, dict):
        pending_by_id.pop(vid, None)
    for key in [key for key in queue_by_key if len(key) > 1 and str(key[1]) == vid]:
        queue_by_key.pop(key, None)
    return True


def _shared_video_inventory(existing: dict[str, dict]) -> list[dict]:
    """Return the complete shared inventory across all monitored sources.

    A source refresh updates a shared catalog; it must never replace the catalog
    with only the current source's rows. Historical rows remain visible even when
    they are excluded from automatic processing.
    """
    rows = [row for row in existing.values() if isinstance(row, dict)]
    return sorted(rows, key=lambda row: str(row.get("published_at") or ""), reverse=True)


def _persist_youtube_metadata_snapshot(
    cfg: dict,
    yt: dict,
    source: dict,
    existing: dict[str, dict],
    pending_by_id: dict[str, dict],
    queue_by_key: dict[tuple[str, str], dict],
) -> dict:
    """Persist title-accepted metadata before any slow download work starts.

    This closes the visibility gap where accepted candidates existed only in
    worker memory until the download drain completed. Source Manager reads the
    shared catalog, so title-gated metadata is committed immediately.
    """
    inventory = _shared_video_inventory(existing)
    yt["videos"] = inventory
    pending_rows = list(pending_by_id.values())[-20000:]
    queue_rows = list(queue_by_key.values())[-50000:]
    _write_json("youtube_media_pending.json", pending_rows)
    _write_json("youtube_download_queue.json", queue_rows)
    _write_json("config.json", cfg)
    return {"videos": len(inventory), "pending": len(pending_rows), "queued": len(queue_rows)}


def _source_public(item: dict) -> dict:
    out = dict(item)
    out.pop("rights_confirmed", None)
    out["has_authorized_media_mirror"] = bool(out.get("auto_download_authorized_media") and out.get("media_url_template"))
    out["metadata_screening_enabled"] = bool(out.get("metadata_screening_enabled", True))
    out.pop("media_url_template", None)
    return out


def _source_needs_full_report_backfill(source: dict) -> bool:
    return bool(source.get("created_from_report") and source.get("metadata_full_backfill")
                and source.get("metadata_full_backfill_explicit")
                and not source.get("metadata_full_backfill_completed"))


def _source_uses_incremental_discovery(source: dict) -> bool:
    if source.get("scope") not in {"channel", "streams", "playlist"}:
        return False
    # Do not switch to newest-known-ID short-circuit while historical pages remain.
    # The legacy metadata_history_complete flag predates durable pagination and
    # may only mean that one bounded poll ended. Only the explicit cursor-complete
    # marker is allowed to switch a persistent source into latest-only mode.
    return bool(source.get("metadata_backfill_complete"))


def _register_related_channel_sources(cfg: dict, parent: dict, items: list[dict]) -> int:
    """Register related public Streams/live and explicit playlists, never channel Videos."""
    parent_scope = str(parent.get("scope") or "")
    if parent_scope not in {"search", "video", "playlist", "streams"}:
        return 0
    youtube = cfg.setdefault("youtube", {})
    sources = youtube.setdefault("sources", [])
    existing_keys = {x.get("source_key") for x in sources}
    added = 0
    for item in items:
        # A report-seeded source must be identifiable first. Fuzzy name equality
        # (location ↔ video/channel name) is sufficient; exact strings are not
        # required. Strong metadata evidence remains an alternate identification path.
        item.setdefault("source_title_raw", str(item.get("title") or ""))
        _apply_canonical_youtube_identity(item, parent)
        if parent.get("created_from_report"):
            # Report-derived source expansion is allowed only when the individual
            # video title itself satisfies the complete node/day/date/time rule.
            screening = item.get("metadata_screening") if isinstance(item.get("metadata_screening"), dict) else _youtube_metadata_screening(item, parent)
            eligible, _identity_details = _youtube_pipeline_eligibility({**item, "metadata_screening": screening}, parent)
            if not eligible:
                continue
        # A search query already contains location/drone intent. Prefer explicit drone
        # matches, while also retaining live archives found by that query.
        if not parent.get("source_inventory_seed"):
            screening = item.get("metadata_screening") if isinstance(item.get("metadata_screening"), dict) else _youtube_metadata_screening(item, parent)
            eligible, _ = _youtube_pipeline_eligibility({**item, "metadata_screening": screening}, parent)
            if not eligible:
                continue
        channel_url = _channel_url_from_metadata(item)
        channel_title = str(item.get("channel_title") or item.get("uploader") or "Channel YouTube")[:130]
        candidates: list[tuple[str, str, str]] = []
        # WhatsApp single-video URLs remain ephemeral. The uploader's Videos tab
        # is never stored; the public Streams/live tab is the canonical channel source.
        # This preserves live monitoring without polluting the inventory with /videos.
        if channel_url:
            _, streams_url = _youtube_channel_video_stream_urls(channel_url)
            candidates.append(("streams", streams_url, f"{channel_title} · Streams/live"))
        playlist_url = str(item.get("playlist_url") or "").strip()
        if playlist_url and not parent.get("created_from_report"):
            candidates.append(("playlist", playlist_url, f"{channel_title} · Playlist"))
        for scope, url, label in candidates:
            try:
                resolved_scope, source_token, source_locator = _youtube_source_kind(url, scope)
                if resolved_scope == "channel":
                    resolved_scope = "streams"
                    _channel_base, normalized_streams = _youtube_channel_video_stream_urls(source_locator or url)
                    url = normalized_streams
            except HTTPException:
                continue
            if resolved_scope not in {"streams", "playlist"}:
                continue
            # classify_source returns a video/playlist ID in the second slot but
            # returns the actual channel URL in the third slot. Never write an ID
            # or None into source_url: Source Manager discovery needs a real URL.
            if resolved_scope == "video" and source_token:
                normalized = f"https://www.youtube.com/watch?v={source_token}"
            elif resolved_scope == "playlist" and source_token:
                normalized = f"https://www.youtube.com/playlist?list={source_token}"
            elif resolved_scope in {"channel", "streams"}:
                normalized = source_locator or url
            else:
                normalized = source_locator or url
            key = _canonical_source_key(normalized, resolved_scope, parent.get("date_from"), parent.get("date_to"))
            existing = next((x for x in sources if x.get("source_key") == key), None)
            if existing:
                # Existing manually-created sources must inherit report provenance too;
                # otherwise a WhatsApp import would only update the parent video row.
                report_context = dict(parent.get("report_metadata") or {})
                if report_context:
                    existing["report_metadata"] = {**(existing.get("report_metadata") or {}), **report_context}
                    existing["report_imported"] = True
                    existing["created_from_report"] = bool(existing.get("created_from_report") or parent.get("created_from_report"))
                    history = list(existing.get("report_metadata_history") or [])
                    for context in (parent.get("report_metadata_history") or [report_context]):
                        if not isinstance(context, dict):
                            continue
                        fingerprint = json.dumps(context, ensure_ascii=False, sort_keys=True)
                        if not any(json.dumps(item, ensure_ascii=False, sort_keys=True) == fingerprint for item in history if isinstance(item, dict)):
                            history.append(context)
                    existing["report_metadata_history"] = history[-100:]
                    for field in ("report_date", "report_time", "report_timezone"):
                        if parent.get(field):
                            existing[field] = parent[field]
                    if "location_label" in parent:
                        existing["location_label"] = _canonical_transport_location_label(
                            parent.get("location_label"), allow_unmarked=False)
                # A matching source may have been added manually but never scanned.
                # Queue it now so the report-triggered metadata expansion does not
                # depend on the user opening the Source Manager page.
                if existing.get("metadata_status") not in {"ready", "processing", "queued"} or not existing.get("last_attempt_at"):
                    existing["metadata_status"] = "queued"
                    existing["metadata_queued_at"] = _now()
                    existing["metadata_stage"] = "Discovery metadata sumber terkait"
                    existing["metadata_error"] = None
                if parent.get("created_from_report"):
                    was_unbounded = bool(existing.get("created_from_report") and existing.get("metadata_full_backfill"))
                    if was_unbounded or int(existing.get("max_scan") or 0) == 0:
                        existing["metadata_status"] = "queued"
                        existing["metadata_queued_at"] = _now()
                        existing["metadata_stage"] = "Rev116 · discovery terbaru dibatasi 100 kandidat per siklus"
                        existing["metadata_error"] = None
                        existing["last_attempt_at"] = None
                    existing["created_from_report"] = True
                    existing["metadata_full_backfill"] = False
                    existing["metadata_full_backfill_explicit"] = False
                    existing["max_scan"] = 100
                    existing["max_scan_full_history_explicit"] = False
                    if resolved_scope == "streams":
                        existing["discover_channel_playlists"] = not bool(parent.get("created_from_report"))
                    existing["auto_download_youtube"] = bool(parent.get("auto_download_youtube") and parent.get("rights_confirmed"))
                    existing["rights_confirmed"] = bool(parent.get("rights_confirmed"))
                related_ids = list(parent.get("related_source_ids") or [])
                if existing.get("source_id") and existing["source_id"] not in related_ids:
                    related_ids.append(existing["source_id"])
                    parent["related_source_ids"] = related_ids[-5000:]
                continue
            row = {
                "source_id": uuid.uuid4().hex[:12], "source_key": key, "source_url": normalized,
                "search_query": None, "label": label, "scope": resolved_scope,
                "date_from": parent.get("date_from"), "date_to": parent.get("date_to"),
                "max_scan": 100, "max_scan_full_history_explicit": False,
                "metadata_drone_only": False, "drone_keywords": DEFAULT_DRONE_KEYWORDS.copy(),
                "node_keywords": list(parent.get("node_keywords") or [])[:100], "require_node_match": False,
                "include_current_live": True, "enabled": bool(parent.get("enabled", True)),
                "poll_interval_minutes": 10,
                "auto_download_youtube": bool(parent.get("auto_download_youtube") and parent.get("rights_confirmed")),
                "rights_confirmed": bool(parent.get("rights_confirmed")), "auto_download_authorized_media": False,
                "media_url_template": "", "trusted_media_hosts": [], "media_max_mb": 20480,
                "download_quality": int(parent.get("download_quality", 1080) if parent.get("download_quality") is not None else 1080),
                "auto_process": bool(parent.get("auto_process", True)),
                "metadata_screening_enabled": bool(parent.get("metadata_screening_enabled", True)),
                "metadata_drone_only": bool(parent.get("metadata_drone_only", False)),
                "require_node_match": bool(parent.get("require_node_match", False)),
                "source_discovery_policy": parent.get("source_discovery_policy") or ("whatsapp_title_only_one_shot" if parent.get("created_from_report") else "default"),
                "location_label": _canonical_transport_location_label(parent.get("location_label"), allow_unmarked=False),
                "max_downloads_per_run": 25, "download_delay_seconds": 8, "download_preferences_rev20": True,
                "created_at": _now(), "last_checked_at": None, "last_attempt_at": None,
                "last_success_at": None, "last_error": None, "last_result": None, "known_video_ids": [],
                "metadata_status": "queued", "metadata_queued_at": _now(), "metadata_scanned": 0,
                "metadata_found": 0, "metadata_history_complete": False, "metadata_stage": "Menunggu inventaris channel terkait",
                "metadata_backfill_next_index": 1, "metadata_backfill_scanned_total": 0,
                "metadata_backfill_cycle": 0, "metadata_backfill_complete": False,
                "created_from_report": bool(parent.get("created_from_report")),
                "report_imported": bool(parent.get("created_from_report")),
                "report_metadata": dict(parent.get("report_metadata") or {}),
                "report_metadata_history": list(parent.get("report_metadata_history") or [])[-100:],
                "report_date": parent.get("report_date"), "report_time": parent.get("report_time"),
                "report_timezone": parent.get("report_timezone"),
                "discovered_from_source_id": parent.get("source_id"),
                "source_origin": "whatsapp_report" if parent.get("created_from_report") else "metadata_discovery",
                "metadata_full_backfill": bool(parent.get("created_from_report")),
                "discover_channel_playlists": resolved_scope == "streams" and bool(parent.get("discover_channel_playlists", False)),
            }
            sources.append(row); existing_keys.add(key); added += 1
            related_ids = list(parent.get("related_source_ids") or [])
            related_ids.append(row["source_id"])
            parent["related_source_ids"] = list(dict.fromkeys(related_ids))[-5000:]
            if added >= 10:
                return added
    return added


_YOUTUBE_SUMMARY_CACHE_LOCK = threading.Lock()
_YOUTUBE_SUMMARY_CACHE = {"mtime_ns": -1, "sources_count": 0, "video_count": 0, "updated_at": None}


@router.get("/youtube/summary")
def youtube_inventory_summary():
    """Read-only O(1) after cache: no retry, recovery, normalization or file reconciliation."""
    path = _root() / "config.json"
    try:
        stat = path.stat()
        mtime_ns = stat.st_mtime_ns
    except OSError:
        return {"sources_count": 0, "video_count": 0, "available": False,
                "note": "File inventaris belum tersedia; endpoint ringkasan tidak membuat atau menghapus data."}
    cached = _YOUTUBE_SUMMARY_CACHE
    if cached.get("mtime_ns") == mtime_ns:
        return {**cached, "available": True, "cached": True}
    # Summary reads the raw JSON as persisted. It deliberately does not call
    # _config(), because _config() performs migrations/normalization and can
    # walk thousands of source rows; list_youtube_sources() also schedules work.
    with _YOUTUBE_SUMMARY_CACHE_LOCK:
        cached = _YOUTUBE_SUMMARY_CACHE
        if cached.get("mtime_ns") != mtime_ns:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                youtube = payload.get("youtube") if isinstance(payload, dict) else {}
                youtube = youtube if isinstance(youtube, dict) else {}
                sources = youtube.get("sources") if isinstance(youtube.get("sources"), list) else []
                videos = youtube.get("videos") if isinstance(youtube.get("videos"), list) else []
                cached = {"mtime_ns": mtime_ns, "sources_count": len(sources),
                          "video_count": len(videos), "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                _YOUTUBE_SUMMARY_CACHE.clear(); _YOUTUBE_SUMMARY_CACHE.update(cached)
            except (OSError, ValueError, TypeError) as exc:
                # Keep last-known counts on a temporary file lock/partial update,
                # but don't report a first-ever parse failure as a healthy summary.
                cached = dict(_YOUTUBE_SUMMARY_CACHE)
                cached["read_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        has_snapshot = int(cached.get("mtime_ns", -1)) >= 0
        is_current = cached.get("mtime_ns") == mtime_ns
        return {**cached, "available": bool(has_snapshot), "cached": bool(is_current),
                "stale": bool(has_snapshot and not is_current)}


@router.get("/youtube/health")
def youtube_connector_health():
    try:
        from yt_dlp.version import __version__ as ytdlp_version
    except Exception:
        ytdlp_version = None
    runtimes = youtube_source_service.available_js_runtimes()
    from ..downloader.ytdlp import youtube_auth_configuration
    download_auth = youtube_auth_configuration()
    bridge = Path(__file__).resolve().parents[2] / "youtube_bridge" / "index.mjs"
    bridge_package = bridge.parent / "node_modules" / "youtubei.js" / "package.json"
    bridge_ready = bridge.exists() and bridge_package.exists()
    return {
        "yt_dlp_version": ytdlp_version,
        "download_auth": download_auth,
        "javascript_runtimes": list(runtimes.keys()),
        "javascript_runtime_ready": bool(runtimes),
        "ejs_components_configured": youtube_source_service._remote_components(runtimes),
        "youtubei_bridge_ready": bridge_ready,
        "invidious_public_fallback": True,
        "piped_public_fallback": True,
        "rss_fallback": True,
        "community_fallbacks": ["Invidious", "Piped"],
        "discovery_order": ["yt-dlp", "youtubei.js/InnerTube", "Invidious", "Piped", "YouTube Atom/RSS"],
        "api_key_required": False,
        "note": "Invidious/Piped adalah instance komunitas tanpa API key; metadata saja, dapat rate-limit atau offline. Semua unduhan media tetap melalui yt-dlp lokal setelah konfirmasi hak/izin.",
    }


def _retry_due_source_identification_scans(cfg: dict | None = None) -> int:
    """No-op compatibility endpoint: visual identity scans are retired."""
    return 0


@router.get("/youtube/alerts")
def get_youtube_alerts(include_acknowledged: bool = False, limit: int = 50):
    from ..services import alert_service
    return {"alerts": alert_service.list_alerts(include_acknowledged=include_acknowledged, limit=limit)}


@router.post("/youtube/alerts/{alert_id}/ack")
def acknowledge_youtube_alert(alert_id: str):
    from ..services import alert_service
    if not alert_service.acknowledge_alert(alert_id):
        raise HTTPException(404, "Peringatan tidak ditemukan.")
    return {"acknowledged": True, "alert_id": alert_id}



def _reconcile_youtube_inventory_download_state(cfg: dict) -> dict:
    """Refresh visible download states from actual files and the shared media DB.

    The inventory is a projection, not the source of truth for whether a file
    exists. A successful Media Library registration is authoritative and the
    path must still exist before a row is labelled downloaded.
    """
    yt = cfg.setdefault("youtube", {})
    videos = [row for row in yt.get("videos", []) if isinstance(row, dict)]
    media_by_video: dict[str, dict] = {}
    try:
        media_rows = db.query("SELECT path, filename, metadata_json FROM media_library WHERE status='available' ORDER BY id DESC LIMIT 20000")
        for media in media_rows:
            meta = media.get("metadata") if isinstance(media.get("metadata"), dict) else {}
            vid = str(meta.get("source_video_id") or meta.get("video_id") or "").strip()
            if vid and vid not in media_by_video:
                media_by_video[vid] = media
    except Exception as exc:
        log.debug("Rekonsiliasi status sumber dari Media Library ditunda: %s", exc)
    counts = {key: 0 for key in ("downloaded", "archived", "queued", "downloading", "awaiting_rights", "pending_identity", "rejected", "deleted", "failed", "file_missing", "pending")}
    changed = False
    for row in videos:
        vid = str(row.get("video_id") or "").strip()
        path_value = str(row.get("downloaded_path") or "").strip()
        status = str(row.get("download_status") or "pending")
        media = media_by_video.get(vid)
        if path_value and Path(path_value).is_file():
            if status != "downloaded": row["download_status"] = "downloaded"; changed = True
            row["downloaded_bytes"] = Path(path_value).stat().st_size
            counts["downloaded"] += 1
            continue
        if media and media.get("path") and Path(str(media["path"])).is_file():
            path_value = str(Path(str(media["path"])).resolve())
            row.update({"downloaded_path": path_value, "downloaded_bytes": Path(path_value).stat().st_size,
                        "download_status": "downloaded", "media_status": "available_in_media_library"})
            counts["downloaded"] += 1; changed = True
            continue
        if status == "downloaded":
            row["download_status"] = "file_missing"
            row["download_message"] = "Riwayat menunjukkan pernah terunduh, tetapi file tidak ditemukan pada path tersimpan."
            row["downloaded_path"] = None
            counts["file_missing"] += 1; changed = True
        elif status in {"rejected", "rejected_visual", "rejected_by_visual_identity", "rejected_high_confidence_visual",
                        "rejected_metadata", "rejected_by_ai", "rejected_by_user", "rejected_by_target_gate",
                        "excluded_by_node_filter", "superseded_same_node_date_hour", "superseded_file_deleted"}:
            counts["rejected"] += 1
        elif status in {"deleted_by_user", "superseded_file_deleted"}:
            counts["deleted"] += 1
        elif status == "already_in_download_archive":
            counts["archived"] += 1
        elif status in {"queued_for_download", "queued_for_next_cycle", "queued_retry", "pending_download_preflight"}:
            counts["queued"] += 1
        elif status in {"downloading", "download_in_progress", "preparing_download"}:
            counts["downloading"] += 1
        elif status in {"failed", "download_failed", "blocked_permanent", "download_blocked"}:
            counts["failed"] += 1
        else:
            counts["pending"] += 1
    # The queue is the live source of truth while a transfer is in progress.
    # Overlay it on the inventory response so the UI changes immediately, not only
    # after the potentially long yt-dlp operation returns.
    queue_rows = _read_json("youtube_download_queue.json", [])
    if not isinstance(queue_rows, list):
        queue_rows = []
    queue_by_video = {str(row.get("video_id")): row for row in queue_rows
                      if isinstance(row, dict) and row.get("video_id")}
    # Reconcile legacy identity-pending rows against the canonical title parser
    # before projecting queue state into the UI. Older rows may have been parked
    # by the former channel/location membership gate even though their own title
    # already names a transport facility. A positive title identity wins; rights
    # authorization remains a separate, explicit transfer gate.
    source_by_id = {str(source.get("source_id") or ""): source
                    for source in yt.get("sources", []) if isinstance(source, dict)}
    queue_changed = False
    for row in videos:
        video_id = str(row.get("video_id") or "").strip()
        queued = queue_by_video.get(video_id)
        if not video_id or not isinstance(queued, dict) or str(queued.get("queue_status") or "") != "pending_identity_review":
            continue
        source_id = str(row.get("source_id") or queued.get("source_id") or "")
        source = source_by_id.get(source_id, {})
        title = str(row.get("source_title_raw") or row.get("title") or queued.get("title") or "")
        if not title:
            continue
        candidate = {**queued, **row, "title": title, "source_title_raw": title}
        try:
            _apply_canonical_youtube_identity(candidate, source)
            identity = candidate.get("node_identity") if isinstance(candidate.get("node_identity"), dict) else {}
            confidence = float(identity.get("confidence") or 0.0)
        except Exception as exc:
            log.debug("Rekonsiliasi identitas judul %s ditunda: %s", video_id, str(exc)[:160])
            continue
        if identity.get("status") != "identified" or confidence < 0.85 or not identity.get("node_name"):
            continue
        authorized = bool(source.get("rights_confirmed") and source.get("auto_download_youtube"))
        queued.update({
            "node_identity": identity,
            "node_identity_status": "identified",
            "node_identity_confidence": round(confidence, 3),
            "analysis_eligibility": {
                "eligible": True, "basis": "node_identity_85_percent",
                "accepted_by_title": True, "accepted_by_node_identity": True,
                "node_name": identity.get("node_name"),
                "node_identity_confidence": round(confidence, 3),
                "traffic_analysis_required_before_download": False,
                "reason": f"Nama simpul {identity.get('node_name')} teridentifikasi dari judul video; analisis lalu lintas berjalan terpisah.",
            },
            "queue_status": "queued" if authorized else "awaiting_rights_confirmation",
            "next_attempt_at": _now() if authorized else None,
            "identity_review_deferred": False,
            "last_error": None,
            "download_message": ("Identitas judul valid; langsung masuk antrean unduhan." if authorized
                                 else "Identitas judul valid; menunggu konfirmasi hak/izin unduh, bukan menunggu bukti identitas."),
            "identity_reconciled_at": _now(),
        })
        row.update({k: candidate[k] for k in ("node_identity", "node_identity_status", "node_identity_confidence",
                                              "canonical_title", "canonical_title_status", "display_title",
                                              "standard_filename", "standard_filename_status", "monitoring_metadata")
                    if k in candidate})
        row["download_status"] = "queued_for_download" if authorized else "awaiting_rights_confirmation"
        row["download_message"] = queued["download_message"]
        queue_changed = True
        changed = True
    if queue_changed:
        _write_json("youtube_download_queue.json", queue_rows)
    for row in videos:
        queued = queue_by_video.get(str(row.get("video_id") or ""))
        if not queued:
            continue
        qstatus = str(queued.get("queue_status") or "")
        status_map = {
            "queued": "queued_for_download", "queued_for_download": "queued_for_download",
            "queued_for_next_cycle": "queued_for_next_cycle", "retry_wait": "queued_retry",
            "pending_identity_review": "pending_identity_review",
            "awaiting_rights_confirmation": "awaiting_rights_confirmation",
            "downloading": "downloading", "preparing_download": "preparing_download",
        }
        if qstatus in status_map:
            row["download_status"] = status_map[qstatus]
            row["download_progress"] = queued.get("progress_percent")
            row["downloaded_bytes"] = queued.get("downloaded_bytes")
            row["total_bytes"] = queued.get("total_bytes")
            row["download_speed"] = queued.get("speed")
            row["download_eta"] = queued.get("eta")
            row["download_message"] = queued.get("download_message") or queued.get("last_error") or row.get("download_message")
    # Recompute live queue counters after overlay.
    counts["queued"] = sum(1 for row in videos if str(row.get("download_status") or "") in {
        "queued_for_download", "queued_for_next_cycle", "queued_retry", "pending_download_preflight"})
    counts["pending_identity"] = sum(1 for row in videos if row.get("download_status") == "pending_identity_review")
    counts["downloading"] = sum(1 for row in videos if row.get("download_status") in {"downloading", "preparing_download"})
    counts["awaiting_rights"] = sum(1 for row in videos if row.get("download_status") == "awaiting_rights_confirmation")
    decisions = _read_json("youtube_video_decisions.json", [])
    counts["rejected"] = len({str(row.get("video_id")) for row in decisions
                              if isinstance(row, dict) and row.get("status") == "rejected"})
    inventory_deleted_ids = {str(row.get("video_id")) for row in videos
                             if isinstance(row, dict) and row.get("download_status") in {"deleted_by_user", "superseded_file_deleted"}}
    ledger_deleted_ids = {str(row.get("video_id")) for row in decisions
                          if isinstance(row, dict) and str(row.get("status", "")).startswith("deleted")}
    counts["deleted"] = len(inventory_deleted_ids | ledger_deleted_ids)
    if changed:
        yt["videos"] = videos
        _write_json("config.json", cfg)
    return counts

@router.get("/youtube/decisions")
def list_youtube_video_decisions(limit: int = 100, offset: int = 0):
    rows = _read_json("youtube_video_decisions.json", [])
    if not isinstance(rows, list):
        rows = []
    rows = sorted((row for row in rows if isinstance(row, dict)),
                  key=lambda row: str(row.get("at") or ""), reverse=True)
    safe_limit = max(1, min(500, int(limit or 100)))
    safe_offset = max(0, int(offset or 0))
    return {"decisions": rows[safe_offset:safe_offset + safe_limit], "count": len(rows)}


@router.get("/youtube/sources")
def list_youtube_sources(limit: int = 50, offset: int = 0):
    """Return a small inventory page; avoid transferring 20k metadata rows on every refresh."""
    cfg = _config()
    _retry_due_report_metadata(cfg)
    _retry_due_report_video_jobs()
    _retry_due_source_identification_scans(cfg)
    # Recover queued/processing report-ingest jobs after an application restart.
    for source in cfg["youtube"].get("sources", []):
        if source.get("metadata_status") in {"queued", "processing"}:
            try:
                _schedule_report_intake_job(str(source.get("source_id") or ""))
            except RuntimeError as exc:
                log.warning("Tidak dapat memulihkan job metadata %s: %s", source.get("source_id"), exc)
    inventory_counts = _reconcile_youtube_inventory_download_state(cfg)
    all_videos = cfg["youtube"].get("videos", [])
    all_videos = sorted(all_videos, key=lambda row: str(row.get("published_at") or ""), reverse=True)
    one_shot_jobs = []
    one_shot_rows = _report_video_jobs()
    for job_id, job in one_shot_rows.items():
        if not isinstance(job, dict):
            continue
        path_value = str(job.get("downloaded_path") or "").strip()
        if path_value and Path(path_value).is_file():
            actual_size = Path(path_value).stat().st_size
            if job.get("status") != "downloaded" or int(job.get("downloaded_bytes") or 0) != actual_size:
                _update_report_video_job(job_id, {"status": "downloaded", "downloaded_bytes": actual_size,
                    "stage": "File terverifikasi pada penyimpanan", "message": "File ditemukan dan diverifikasi dari lokasi penyimpanan."})
                job = one_shot_rows[job_id]
        elif job.get("status") == "downloaded":
            _update_report_video_job(job_id, {"status": "file_missing", "stage": "File tidak ditemukan",
                "message": "Riwayat unduhan ada, tetapi file fisik tidak ditemukan. Job tidak diulang otomatis agar tidak mengunduh duplikat tanpa keputusan."})
            job = one_shot_rows[job_id]
        one_shot_jobs.append({k: job.get(k) for k in (
            "job_id", "video_id", "title", "status", "stage", "message", "downloaded_path",
            "downloaded_bytes", "created_at", "updated_at", "next_attempt_at", "analysis_pipeline") if job.get(k) is not None})
    one_shot_jobs.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    total = len(all_videos)
    page_limit = max(1, min(200, int(limit or 50)))
    page_offset = max(0, min(total, int(offset or 0)))
    # Re-normalize the visible inventory page with the current platform title
    # schema. The original YouTube title is retained as immutable provenance.
    source_map = {str(row.get("source_id") or ""): row
                  for row in cfg["youtube"].get("sources", []) if isinstance(row, dict)}
    page_videos = all_videos[page_offset:page_offset + page_limit]
    identity_changed = False
    for video in page_videos:
        if not isinstance(video, dict):
            continue
        before = (video.get("canonical_title"), video.get("display_title"),
                  video.get("standard_filename"), video.get("identity_schema"),
                  video.get("metadata_screening_status"), video.get("location_label"))
        source = source_map.get(str(video.get("source_id") or ""), {})
        video["location_label"] = _canonical_transport_location_label(
            video.get("location_label"), allow_unmarked=True)
        video["source_title_raw"] = str(video.get("source_title_raw") or video.get("title") or "")
        _apply_canonical_youtube_identity(video, source)
        screening = _youtube_metadata_screening(video, source)
        video["metadata_screening"] = screening
        video["metadata_screening_status"] = screening.get("status")
        video["monitoring_metadata"] = {
            **(video.get("monitoring_metadata") if isinstance(video.get("monitoring_metadata"), dict) else {}),
            **(screening.get("monitoring_recognition") if isinstance(screening.get("monitoring_recognition"), dict) else {}),
            "canonical_title": screening.get("canonical_title"),
            "canonical_title_complete": screening.get("canonical_title_complete"),
        }
        after = (video.get("canonical_title"), video.get("display_title"),
                 video.get("standard_filename"), video.get("identity_schema"),
                 video.get("metadata_screening_status"), video.get("location_label"))
        identity_changed = identity_changed or before != after
    if identity_changed:
        _write_json("config.json", cfg)
    return {
        "sources": [_source_public(x) for x in cfg["youtube"].get("sources", [])
                    if x.get("scope") in {"streams", "playlist"}],
        "videos": page_videos,
        "video_count": total, "video_limit": page_limit, "video_offset": page_offset,
        "download_status_counts": inventory_counts,
        "one_shot_jobs": one_shot_jobs[:100],
        "video_has_more": page_offset + page_limit < total,
        "metadata_jobs": [{"source_id": x.get("source_id"), "status": x.get("metadata_status"),
                           "scanned": x.get("metadata_scanned", 0), "found": x.get("metadata_found", 0),
                           "stage": x.get("metadata_stage"), "error": x.get("metadata_error")}
                          for x in cfg["youtube"].get("sources", []) if x.get("metadata_status") in {"queued", "processing", "error"}],
        "identification_visual_jobs": [],
         "title_identification_policy": "title_node_or_title_drone_keyword_or_metadata_drone_keyword_or_name_or_local_llm_or_positive_visual_fallback",
        "api_key_configured": False, "discovery_engine": "yt-dlp + youtubei.js + Invidious + Piped + YouTube RSS",
    }


def _make_source_record(cfg: dict, *, scope: str, source_url: str, search_query: str | None,
                        label: str, date_from: str | None, date_to: str | None,
                        node_keywords: list[str] | None = None, parent: dict | None = None) -> tuple[dict, bool]:
    # Mutate the caller's config so multiple report entries are not overwritten
    # by a stale copy when the route persists the final source list.
    yt = cfg.setdefault("youtube", {})
    source_identity = search_query or source_url
    source_key = _canonical_source_key(source_identity, scope, date_from, date_to)
    existing = next((x for x in yt.setdefault("sources", []) if x.get("source_key") == source_key), None)
    if existing:
        return existing, False
    parent = parent or {}
    row = {
        "source_id": uuid.uuid4().hex[:12], "source_key": source_key,
        "source_url": source_url, "search_query": search_query, "label": label[:160], "scope": scope,
        "date_from": date_from, "date_to": date_to,
        "max_scan": 100, "max_scan_full_history_explicit": False,
        "metadata_drone_only": False, "drone_keywords": DEFAULT_DRONE_KEYWORDS.copy(),
        "node_keywords": list(node_keywords or yt.get("node_keywords", []))[:100],
        "require_node_match": False, "include_current_live": True, "enabled": True,
        "poll_interval_minutes": 10, "auto_download_youtube": bool(parent.get("auto_download_youtube") and parent.get("rights_confirmed")),
        "rights_confirmed": bool(parent.get("rights_confirmed")),
        "auto_download_authorized_media": False, "media_url_template": "", "trusted_media_hosts": [],
        "download_preferences_rev20": True,
        "media_max_mb": 20480, "download_quality": int(parent.get("download_quality", 1080) if parent.get("download_quality") is not None else 1080),
        "auto_process": True, "metadata_screening_enabled": True,
        "location_label": _canonical_transport_location_label(parent.get("location_label"), allow_unmarked=False),
        "report_metadata": dict(parent.get("report_metadata") or {}),
        "report_date": parent.get("report_date"), "report_time": parent.get("report_time"),
        "report_timezone": parent.get("report_timezone"),
        "max_downloads_per_run": 25, "download_delay_seconds": 8,
        "created_at": _now(), "last_checked_at": None, "last_attempt_at": None,
        "last_success_at": None, "last_error": None, "last_result": None, "known_video_ids": [],
        "metadata_status": "queued", "metadata_queued_at": _now(), "metadata_scanned": 0, "metadata_found": 0,
        "metadata_engine": None, "metadata_warnings": [], "metadata_history_complete": False,
        "metadata_backfill_next_index": 1, "metadata_backfill_scanned_total": 0,
        "metadata_backfill_cycle": 0, "metadata_backfill_complete": False,
        "created_from_report": bool(parent.get("created_from_report")),
        "metadata_full_backfill": bool(parent.get("created_from_report") or parent.get("metadata_full_backfill")),
        "source_origin": str(parent.get("source_origin") or ("whatsapp_report" if parent.get("created_from_report") else "channel_playlist")),
        "discover_channel_playlists": scope == "streams" and bool(parent.get("discover_channel_playlists", False)),
        "max_channel_playlists": max(1, min(5000, int(parent.get("max_channel_playlists") or 1000))),
    }
    yt.setdefault("sources", []).append(row)
    yt["enabled"] = True
    return row, True


def _apply_report_source_context(row: dict, parent: dict) -> None:
    """Attach report provenance and force one complete public-history backfill."""
    was_full_report_backfill = bool(row.get("created_from_report") and row.get("metadata_full_backfill"))
    if parent.get("created_from_report") and not was_full_report_backfill:
        # Full-history discovery may be rescheduled, but an existing source's
        # known IDs are immutable inventory history and must never be discarded.
        row["metadata_full_backfill_completed"] = False
        row["metadata_status"] = "queued"
        row["metadata_queued_at"] = _now()
        row["metadata_stage"] = "Dijadwalkan ulang untuk rekonsiliasi riwayat penuh dari laporan WhatsApp"
        row["metadata_error"] = None
        row["last_attempt_at"] = None
    report = dict(parent.get("report_metadata") or {})
    if report:
        row["report_metadata"] = {**(row.get("report_metadata") or {}), **report}
        history = list(row.get("report_metadata_history") or [])
        fingerprint = json.dumps(report, ensure_ascii=False, sort_keys=True, default=str)
        if not any(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str) == fingerprint
                   for value in history if isinstance(value, dict)):
            history.append(report)
        row["report_metadata_history"] = history[-100:]
        row["report_imported"] = True
    for field in ("report_date", "report_time", "report_timezone"):
        if parent.get(field):
            row[field] = parent[field]
    if "location_label" in parent:
        row["location_label"] = _canonical_transport_location_label(parent.get("location_label"), allow_unmarked=False)
    row["created_from_report"] = bool(parent.get("created_from_report"))
    row["metadata_full_backfill"] = bool(parent.get("metadata_full_backfill_explicit"))
    row["metadata_full_backfill_explicit"] = bool(parent.get("metadata_full_backfill_explicit"))
    if row["created_from_report"] and not row["metadata_full_backfill_explicit"]:
        row["max_scan"] = 100
        row["max_scan_full_history_explicit"] = False
    row["enabled"] = True
    row["auto_download_youtube"] = bool(parent.get("auto_download_youtube") and parent.get("rights_confirmed"))
    row["rights_confirmed"] = bool(parent.get("rights_confirmed"))
    row["source_origin"] = str(parent.get("source_origin") or ("whatsapp_report" if row["created_from_report"] else "channel_playlist"))


def _register_report_seed_playlists(cfg: dict, parent: dict, item: dict,
                                    max_playlists: int = 1000) -> tuple[int, list[str], list[str]]:
    """Persist explicit/uploader playlist containers as metadata-only candidates.

    A WhatsApp watch URL itself remains ephemeral. Public playlists may be indexed
    without downloading media; each video discovered inside them still passes its
    own visual relevance check before full download/analysis.
    """
    candidates: list[tuple[str, str]] = []
    explicit_url = str(item.get("playlist_url") or "").strip()
    if explicit_url:
        candidates.append((explicit_url, str(item.get("playlist_title") or "Playlist terlampir")))

    channel_url = _channel_url_from_metadata(item)
    warnings: list[str] = []
    if not channel_url:
        channel_url, resolution = _resolve_channel_url_by_name(item, parent)
        item["channel_url_resolution"] = resolution
        if not channel_url and resolution.get("reason"):
            warnings.append(f"Resolusi URL channel: {resolution['reason']}")
    if channel_url:
        try:
            discovered = youtube_source_service.discover_channel_playlists(channel_url, max_scan=max_playlists)
            warnings.extend(str(value) for value in (discovered.get("warnings") or []))
            for row in (discovered.get("items") or [])[:max_playlists]:
                if isinstance(row, dict) and row.get("url"):
                    candidates.append((str(row["url"]), str(row.get("title") or "Playlist channel")))
        except Exception as exc:
            warnings.append(str(exc)[:240])
            log.info("Discovery playlist dari uploader ditunda: %s", str(exc)[:240])

    added = 0
    source_ids: list[str] = []
    for url, title in candidates[:max_playlists + 1]:
        try:
            scope, token, _locator = _youtube_source_kind(url, "playlist")
        except HTTPException:
            continue
        if scope != "playlist" or not token:
            continue
        normalized = f"https://www.youtube.com/playlist?list={token}"
        row, is_new = _make_source_record(
            cfg, scope="playlist", source_url=normalized, search_query=None,
            label=f"WhatsApp · Playlist · {title[:110]}", date_from=None, date_to=None,
            node_keywords=list(parent.get("node_keywords") or []), parent=parent,
        )
        _apply_report_source_context(row, parent)
        # A playlist is a public metadata container. Media auto-download is
        # separately gated by the user's rights confirmation.
        row["rights_confirmed"] = bool(parent.get("rights_confirmed"))
        row["auto_download_youtube"] = bool(parent.get("rights_confirmed"))
        row["metadata_full_backfill"] = False
        row["metadata_full_backfill_explicit"] = False
        row["max_scan"] = 100
        row["max_scan_full_history_explicit"] = False
        row["metadata_screening_enabled"] = True
        row["metadata_drone_only"] = False
        row["require_node_match"] = False
        row["source_discovery_policy"] = "whatsapp_container_per_video_multi_evidence"
        row["playlist_title"] = title[:150]
        if is_new or row.get("metadata_status") not in {"ready", "processing", "queued"} or not row.get("last_attempt_at"):
            row["metadata_status"] = "queued"
            row["metadata_queued_at"] = _now()
            row["metadata_stage"] = "Playlist publik dari parser WhatsApp · pemeriksaan video individual"
            row["metadata_error"] = None
        sid = str(row.get("source_id") or "")
        if sid and sid not in source_ids:
            source_ids.append(sid)
        if is_new:
            added += 1
    parent["related_playlist_source_ids"] = list(dict.fromkeys(
        list(parent.get("related_playlist_source_ids") or []) + source_ids
    ))[-5000:]
    return added, source_ids, warnings


def _register_report_channel_playlists(cfg: dict, parent: dict, channel_url: str,
                                       max_playlists: int = 1000) -> tuple[int, int, list[str], list[str]]:
    """Index public playlist containers; title screening is performed per video.

    The uploader's parent Videos tab is never stored. A channel is represented
    only by Streams/live and playlist containers; titles do not gate individual videos.
    """
    try:
        result = youtube_source_service.discover_channel_playlists(channel_url, max_scan=max_playlists)
    except Exception as exc:
        log.info("Penemuan tab Playlists channel ditunda: %s", str(exc)[:240])
        return 0, 0, [], [str(exc)[:240]]
    added = duplicates = 0
    source_ids: list[str] = []
    warnings = list(result.get("warnings") or [])
    audit: list[dict] = []
    for playlist in (result.get("items") or [])[:max_playlists]:
        if not isinstance(playlist, dict):
            continue
        url = str(playlist.get("url") or "").strip()
        if not url:
            continue
        title = str(playlist.get("title") or "Playlist channel")[:150]
        # Register playlist containers immediately; do not sample/pre-filter the
        # playlist itself. Each contained video enters the individual evidence queue.
        identity = {"relevant": True, "stage": "container_registered", "sampled_items": 0,
                    "reason": "Kontainer playlist diterima; setiap video akan dinilai sendiri."}
        audit.append({"title": title, "url": url, "relevant": True,
                      "stage": "container_registered", "reason": identity["reason"],
                      "metadata_hint": None, "sampled_items": 0, "structured": []})
        row, is_new = _make_source_record(
            cfg, scope="playlist", source_url=url, search_query=None,
            label=f"Playlist · {title}", date_from=None, date_to=None,
            node_keywords=list(parent.get("node_keywords") or []), parent=parent,
        )
        _apply_report_source_context(row, parent)
        row["metadata_screening_enabled"] = True
        row["metadata_drone_only"] = False
        row["require_node_match"] = False
        row["source_discovery_policy"] = "whatsapp_container_per_video_multi_evidence"
        row["playlist_title"] = title
        row["playlist_identification"] = {"stage": "container_registered",
            "reason": "Kontainer diterima langsung; video di dalam playlist dinilai satu per satu dari judul, metadata, LLM lokal dan visual preview.",
            "sampled_items": 0, "metadata_hint": None, "structured": []}
        if row.get("metadata_status") not in {"ready", "processing", "queued"} or not row.get("last_attempt_at"):
            row["metadata_status"] = "queued"
            row["metadata_queued_at"] = _now()
            row["metadata_stage"] = "Kontainer playlist terdaftar; menunggu inventaris dan pemeriksaan per-video"
            row["metadata_error"] = None
        if is_new:
            added += 1
        else:
            duplicates += 1
        sid = str(row.get("source_id") or "")
        if sid and sid not in source_ids:
            source_ids.append(sid)
        related = list(parent.get("related_source_ids") or [])
        if sid and sid not in related:
            related.append(sid)
        parent["related_source_ids"] = related[-5000:]
    parent["playlist_identification_history"] = (list(parent.get("playlist_identification_history") or []) + audit)[-100:]
    parent["playlist_discovery_summary"] = {
        "discovered": len(result.get("items") or []), "relevant": added + duplicates,
        "rejected": sum(1 for row in audit if not row.get("relevant")),
        "checked_at": _now(), "policy": "container_register_then_per_video_multi_evidence",
    }
    return added, duplicates, source_ids, warnings


def _expand_report_channel_playlists(cfg: dict, source: dict, max_playlists: int = 1000) -> dict:
    """Discover a Streams source's public playlist tab before Streams extraction.

    Channel parent Videos are never registered. Playlist identity runs independently
    from Streams extraction so either branch may recover/retry without the other.
    """
    requested_cap = max(1, min(5000, int(max_playlists or source.get("max_channel_playlists") or 1000)))
    previous_cap = max(0, int(source.get("channel_playlists_discovery_cap") or 0))
    needs_expansion = (not source.get("channel_playlists_discovered") or previous_cap < requested_cap)
    if not (source.get("scope") == "streams"
            and source.get("discover_channel_playlists", True)
            and needs_expansion):
        return {"added": 0, "duplicates": 0, "source_ids": [], "warnings": [], "attempted": False}

    try:
        channel_base, _streams_url = _youtube_channel_video_stream_urls(str(source.get("source_url") or ""))
        added, duplicates, source_ids, warnings = _register_report_channel_playlists(
            cfg, source, channel_base, max_playlists=max_playlists)
    except Exception as exc:
        added, duplicates, source_ids = 0, 0, []
        warnings = [str(exc)[:240]]
        log.info("Ekspansi playlist channel ditunda untuk %s: %s", source.get("source_id"), str(exc)[:240])

    completed = bool(source_ids) or not warnings
    source["channel_playlists_discovered"] = completed
    source["channel_playlists_discovery_status"] = "ready" if completed else "retry_pending"
    source["channel_playlists_discovered_at"] = _now() if completed else source.get("channel_playlists_discovered_at")
    source["channel_playlists_found"] = max(int(source.get("channel_playlists_found") or 0), added + duplicates)
    source["channel_playlists_discovery_cap"] = requested_cap
    source["channel_playlist_source_ids"] = list(dict.fromkeys(
        list(source.get("channel_playlist_source_ids") or []) + source_ids
    ))[-5000:]
    source["channel_playlist_warnings"] = warnings[:10]
    # Persist the attempt even when no playlist is found, and especially when a
    # transient failure must be visible and retried on the next monitor cycle.
    _write_json("config.json", cfg)

    scheduled = 0
    for playlist_source_id in source_ids[:10]:  # bounded worker fan-out; scheduler drains the rest in batches
        if playlist_source_id == source.get("source_id"):
            continue
        try:
            if _schedule_report_intake_job(playlist_source_id):
                scheduled += 1
            _schedule_source_identification_scan(playlist_source_id)
        except RuntimeError as exc:
            log.warning("Backfill playlist %s menunggu worker: %s", playlist_source_id, str(exc)[:180])
    return {"added": added, "duplicates": duplicates, "source_ids": source_ids,
            "warnings": warnings, "scheduled": scheduled, "attempted": True}


def _run_report_intake_job(source_id: str) -> None:
    try:
        # A newly registered Source Manager URL needs one immediate first pass:
        # discover -> per-video OR gate -> durable download queue -> downloader.
        # After this first pass, normal poll/backoff rules apply. WhatsApp-created
        # sources retain their conservative retry behavior.
        cfg = _config()
        source = next((row for row in cfg.get("youtube", {}).get("sources", [])
                       if str(row.get("source_id") or "") == str(source_id)), None)
        force_initial = bool(source and source.get("source_origin") == "source_manager"
                              and source.get("source_manager_initial_run"))
        if force_initial and source:
            source["source_manager_initial_run"] = False
            _write_json("config.json", cfg)
        if force_initial:
            _run_youtube_source(source_id, True, True)
        else:
            _run_youtube_source(source_id, False, True)
    except Exception as exc:
        log.exception("Inventaris metadata laporan WhatsApp gagal untuk sumber %s", source_id)
        try:
            latest = _config()
            source = next((x for x in latest["youtube"].get("sources", []) if x.get("source_id") == source_id), None)
            if source:
                failure_detail = str(getattr(exc, "detail", exc))[:600]
                # _run_youtube_source already persists the error/backoff before
                # re-raising. Do not count the same failure twice.
                already_recorded = (source.get("metadata_status") == "error"
                                    and source.get("metadata_error") == failure_detail
                                    and bool(source.get("metadata_next_retry_at")))
                if not already_recorded:
                    attempts = int(source.get("metadata_retry_count", 0) or 0) + 1
                    source["metadata_retry_count"] = attempts
                    source["metadata_status"] = "error"
                    source["metadata_stage"] = f"Discovery metadata gagal sementara · percobaan {attempts}; retry otomatis aktif"
                    source["metadata_error"] = failure_detail
                    source["last_error"] = source["metadata_error"]
                    delay = min(6 * 3600, 30 * (2 ** min(max(0, attempts - 1), 10)))
                    source["metadata_next_retry_at"] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec="seconds")
                    _write_json("config.json", latest)
        except Exception:
            log.exception("Gagal menyimpan status error metadata sumber %s", source_id)


def _retry_due_report_metadata(cfg: dict | None = None) -> int:
    """Recover due errors and orphaned ``processing`` states without duplicating live workers."""
    current = cfg if cfg is not None else _config()
    sources = current.get("youtube", {}).get("sources", [])
    now = datetime.now(timezone.utc)
    due: list[str] = []
    changed = False
    for source in sources:
        status = str(source.get("metadata_status") or "")
        source_id = str(source.get("source_id") or "")
        if not source_id:
            continue
        if status == "processing":
            # A process crash/reboot can leave a durable row marked processing.
            # Do not steal a worker that still owns the per-source lock or intake
            # pending token; only requeue an orphan older than the safety window.
            with _REPORT_INTAKE_PENDING_LOCK:
                pending = source_id in _REPORT_INTAKE_PENDING
            try:
                active_lock = _source_lock(source_id).locked()
            except Exception:
                active_lock = True
            if pending or active_lock:
                continue
            raw_started = source.get("metadata_started_at") or source.get("metadata_queued_at") or source.get("last_attempt_at")
            try:
                started = datetime.fromisoformat(str(raw_started).replace("Z", "+00:00")) if raw_started else now
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                started = now
            if now - started < timedelta(minutes=20):
                continue
            source["metadata_status"] = "queued"
            source["metadata_queued_at"] = _now()
            source["metadata_started_at"] = None
            source["metadata_stage"] = "Pemulihan metadata terhenti · dijadwalkan ulang otomatis"
            source["metadata_error"] = None
            source["metadata_next_retry_at"] = None
            due.append(source_id)
            changed = True
            continue
        if status != "error":
            continue
        attempts = int(source.get("metadata_retry_count", 0) or 0)
        raw_due = source.get("metadata_next_retry_at")
        try:
            due_at = datetime.fromisoformat(str(raw_due).replace("Z", "+00:00")) if raw_due else now
            if due_at.tzinfo is None:
                due_at = due_at.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            due_at = now
        if due_at > now:
            continue
        source["metadata_status"] = "queued"
        source["metadata_queued_at"] = _now()
        source["metadata_stage"] = f"Retry otomatis metadata · percobaan {attempts + 1}"
        source["metadata_error"] = None
        due.append(source_id)
        changed = True
    if changed:
        _write_json("config.json", current)
    scheduled = 0
    for source_id in due:
        if source_id:
            try:
                scheduled += int(_schedule_report_intake_job(source_id))
            except RuntimeError as exc:
                log.warning("Retry metadata belum dapat dijadwalkan untuk %s: %s", source_id, exc)
    return scheduled


def _schedule_report_intake_job(source_id: str) -> bool:
    if not source_id:
        return False
    with _REPORT_INTAKE_PENDING_LOCK:
        if source_id in _REPORT_INTAKE_PENDING:
            return False
        _REPORT_INTAKE_PENDING.add(source_id)
    try:
        future = _REPORT_INTAKE_EXECUTOR.submit(_run_report_intake_job, source_id)
    except Exception:
        with _REPORT_INTAKE_PENDING_LOCK:
            _REPORT_INTAKE_PENDING.discard(source_id)
        raise

    def clear_pending(_future) -> None:
        with _REPORT_INTAKE_PENDING_LOCK:
            _REPORT_INTAKE_PENDING.discard(source_id)

    future.add_done_callback(clear_pending)
    return True


@router.post("/youtube/report-intake")
def register_youtube_sources_from_report(body: YouTubeReportIntakeBody):
    """Parse WhatsApp reports into parent containers and per-video jobs.

    Channel/Streams and playlist URLs are registered immediately without an
    upfront relevance gate. Every discovered video then enters its own queue
    and is screened using title, metadata, local LLM and bounded visual evidence.
    """
    cfg = _config()
    added = duplicates = 0
    touched: list[dict] = []
    created: list[dict] = []
    scheduled: list[str] = []
    one_shot_schedule: list[str] = []
    one_shot_tracked: list[str] = []
    one_shot_queued: list[str] = []
    one_shot_waiting_rights = one_shot_duplicates = 0
    report_video_jobs = _report_video_jobs()
    monitoring_event_dates=set()

    def register_container(scope: str, url: str, label: str, metadata: dict, location_label: str) -> dict | None:
        nonlocal added, duplicates
        normalized_report_location = _canonical_transport_location_label(location_label, allow_unmarked=True)
        parent = {
            "created_from_report": True, "metadata_full_backfill": False, "metadata_full_backfill_explicit": False,
            "source_origin": "whatsapp_report", "rights_confirmed": bool(body.rights_confirmed),
            "auto_download_youtube": bool(body.rights_confirmed), "auto_process": True,
            "download_quality": 1080, "location_label": _canonical_transport_location_label(normalized_report_location),
            "report_metadata": metadata, "report_date": metadata.get("date"),
            "report_time": metadata.get("time"), "report_timezone": metadata.get("timezone"),
            "discover_channel_playlists": False,
            "max_channel_playlists": max(1, min(5000, int(body.max_channel_playlists or 1000))),
            "max_scan": 100, "max_scan_full_history_explicit": False,
        }
        row, is_new = _make_source_record(
            cfg, scope=scope, source_url=url, search_query=None, label=label,
            date_from=None, date_to=None, node_keywords=[normalized_report_location] if normalized_report_location else [], parent=parent)
        _apply_report_source_context(row, parent)
        row.update({
            "enabled": True, "source_origin": "whatsapp_report", "created_from_report": True,
            "metadata_full_backfill": False, "metadata_full_backfill_explicit": False,
            "max_scan": 100, "max_scan_full_history_explicit": False,
            "metadata_screening_enabled": True,
            "metadata_drone_only": False, "require_node_match": False,
            "source_verified_by_user": True, "source_discovery_policy": "whatsapp_container_per_video_multi_evidence",
            "rights_confirmed": bool(body.rights_confirmed),
            "auto_download_youtube": bool(body.rights_confirmed),
            "poll_interval_minutes": 10,
            "max_downloads_per_run": 25, "download_delay_seconds": 8,
            "metadata_status": "queued", "metadata_stage": "Kontainer diterima langsung · discovery video per item",
            "metadata_error": None, "last_attempt_at": None,
        })
        sid = str(row.get("source_id") or "")
        if sid:
            if sid not in scheduled:
                scheduled.append(sid)
            record = {"source_id": sid, "scope": scope, "label": row.get("label"), "source_url": url, "created": is_new}
            if is_new:
                added += 1; created.append(record)
            else:
                duplicates += 1; touched.append(record)
        return row

    for entry in body.entries:
        if not isinstance(entry, dict):
            continue
        location = re.sub(r"\s+", " ", str(entry.get("location") or "").strip())[:120]
        event_date = str(entry.get("date") or "")[:10] or None
        if event_date:
            try:
                _parse_api_date(event_date)
            except HTTPException:
                event_date = None
        if event_date:
            monitoring_event_dates.add(event_date)
        notes_value = entry.get("notes")
        if isinstance(notes_value, list):
            notes_value = " · ".join(str(value).strip() for value in notes_value if str(value).strip())
        report_metadata = {
            "location": location or None, "date": event_date,
            "time": str(entry.get("time") or "").strip() or None,
            "timezone": str(entry.get("timezone") or "").strip() or None,
            "weather": str(entry.get("weather") or "").strip() or None,
            "wave_height": str(entry.get("wave_height") or "").strip() or None,
            "wave_direction": str(entry.get("wave_direction") or "").strip() or None,
            "traffic": str(entry.get("traffic") or "").strip() or None,
            "traffic_engineering": str(entry.get("traffic_engineering") or "").strip() or None,
            "notes": str(notes_value or "").strip() or None,
        }
        raw_url = str(entry.get("url_original") or entry.get("url") or "").strip()
        if not raw_url:
            continue
        try:
            clean_url = youtube_source_service.normalize_youtube_url(raw_url)
            kind, token, locator = _youtube_source_kind(clean_url, "auto")
        except (HTTPException, youtube_source_service.YouTubeSourceError):
            log.info("Satu URL laporan WhatsApp dilewati karena bukan URL YouTube yang valid.")
            continue

        # A watch URL with list= contributes BOTH a transient video and a durable playlist container.
        playlist_id = _youtube_playlist_id(clean_url)
        if kind == "video" and token:
            fingerprint = "|".join((token, (location or "").casefold(), event_date or "",
                                     report_metadata.get("time") or "", report_metadata.get("timezone") or ""))
            job_id = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:16]
            job = report_video_jobs.get(job_id) if isinstance(report_video_jobs.get(job_id), dict) else {}
            status = str(job.get("status") or "")
            terminal = {"downloaded", "rejected_visual", "failed"}
            active = {"queued_source_discovery", "source_discovery", "title_metadata_check", "downloading",
                      "waiting_live_archive", "queued_retry", "pending_identity_review"}
            if status in terminal or status in active or (status == "awaiting_rights" and not body.rights_confirmed):
                one_shot_duplicates += 1; one_shot_tracked.append(job_id)
            else:
                job.update({"job_id": job_id, "video_id": token, "report_metadata": report_metadata,
                            "report_date": event_date, "rights_confirmed": bool(body.rights_confirmed),
                            "download_quality": 1080, "max_channel_playlists": max(1, min(5000, int(body.max_channel_playlists or 1000))),
                "source": "whatsapp_report", "updated_at": _now(),
                            "status": "queued_source_discovery", "stage": "Video masuk antrean identifikasi per item",
                            "source_inventory_status": "queued"})
                job.pop("url", None); report_video_jobs[job_id] = _strip_persisted_source_urls(job)
                one_shot_schedule.append(job_id); one_shot_tracked.append(job_id)
                if body.rights_confirmed: one_shot_queued.append(job_id)
                else: one_shot_waiting_rights += 1
            if playlist_id:
                register_container("playlist", f"https://www.youtube.com/playlist?list={playlist_id}",
                                   f"WhatsApp · Playlist · {location or playlist_id}", report_metadata, location)
            continue

        if kind == "playlist" and token:
            register_container("playlist", f"https://www.youtube.com/playlist?list={token}",
                               f"WhatsApp · Playlist · {location or token}", report_metadata, location)
            continue

        if kind in {"channel", "streams"}:
            base_url, streams_url = _youtube_channel_video_stream_urls(locator or clean_url)
            register_container("streams", streams_url, f"WhatsApp · Streams · {location or base_url.rsplit('/', 1)[-1]}",
                               report_metadata, location)
            continue

    _write_json("youtube_report_video_jobs.json", report_video_jobs)
    _write_json("config.json", cfg)
    try:
        from ..services.monitoring_refresh import notify_monitoring_change
        if monitoring_event_dates:
            notify_monitoring_change(sorted(monitoring_event_dates), source='whatsapp_report_intake')
    except Exception:
        log.debug("Invalidasi monitoring intake WhatsApp ditunda; antrean tetap tersimpan.", exc_info=True)

    for source_id in scheduled:
        try:
            _schedule_report_intake_job(source_id)
        except RuntimeError as exc:
            latest = _config()
            source = next((x for x in latest["youtube"]["sources"] if x.get("source_id") == source_id), None)
            if source:
                source["metadata_status"] = "queued"; source["metadata_queued_at"] = _now()
                source["metadata_error"] = str(exc)[:300]; _write_json("config.json", latest)
    for job_id in one_shot_schedule:
        try:
            _schedule_report_video_job(job_id)
        except RuntimeError as exc:
            _update_report_video_job(job_id, {"status": "queued_source_discovery",
                                               "stage": "Menunggu worker metadata", "message": str(exc)[:300]})

    return {
        "added": added, "duplicates": duplicates, "sources": touched, "created_sources": created,
        "metadata_jobs_queued": len(scheduled), "registered_source_ids": scheduled,
        "one_shot_queued": len(one_shot_queued), "one_shot_waiting_rights": one_shot_waiting_rights,
        "one_shot_duplicates": one_shot_duplicates, "source_discovery_queued": len(one_shot_schedule),
        "one_shot_job_ids": list(dict.fromkeys(one_shot_tracked)),
        "metadata_status": "queued" if scheduled or one_shot_schedule else "already_registered",
        "auto_download_enabled": bool(body.rights_confirmed),
        "message": (
            "Laporan diterima. URL video satuan langsung masuk antrean identifikasi video; nama channel/uploader tidak menjadi gerbang. URL Streams/live atau playlist yang diberikan secara eksplisit didaftarkan sebagai kontainer opsional dan setiap video dinilai sendiri. Video yang lolos bukti judul, metadata, LLM lokal atau visual dilanjutkan ke unduhan berizin."
            if body.rights_confirmed else
            "Sumber Streams/live dan playlist telah didaftarkan dan discovery metadata berjalan. Unduhan otomatis menunggu konfirmasi hak/izin."
        ),
    }


@router.get("/youtube/report-video-jobs")
def list_youtube_report_video_jobs(job_ids: str | None = None, limit: int = 50):
    """Expose WhatsApp one-shot progress separately from persistent source rows."""
    _retry_due_report_video_jobs()
    rows = _report_video_jobs()
    selected = {x.strip() for x in str(job_ids or "").split(",") if x.strip()}
    ordered = sorted(rows.values(), key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)
    if selected:
        ordered = [row for row in ordered if str(row.get("job_id") or "") in selected]
    ordered = ordered[:max(1, min(100, int(limit or 50)))]
    fields = ("job_id", "video_id", "status", "stage", "message", "title", "channel_title",
              "updated_at", "downloaded_path", "downloaded_bytes", "related_sources_added", "identification_visual_attempts", "live_archive_attempts",
              "metadata_screening", "identification_visual_screening", "analysis_eligibility", "analysis_pipeline", "standard_filename", "source_inventory_status",
              "related_source_ids", "related_sources_duplicates", "channel_playlists_discovered",
              "source_discovery_warnings", "source_name_match", "channel_identity_resolution")
    payload = []
    for row in ordered:
        item = {key: row.get(key) for key in fields if key in row}
        media_path = row.get("downloaded_path")
        if media_path:
            try:
                from ..services import ai_analysis_queue
                analysis_item = ai_analysis_queue.get_item_for_path(media_path)
                if analysis_item:
                    status = str(analysis_item.get("status") or "queued")
                    detail_map = {
                        "queued": "Video masuk antrean analisis penuh.",
                        "processing": "Analisis penuh sedang berjalan.",
                        "retry_wait": "Analisis penuh menunggu retry otomatis.",
                        "completed": "Analisis penuh selesai; laporan tersedia pada modul AI Analysis.",
                        "failed": str(analysis_item.get("last_error") or "Analisis penuh gagal."),
                        "waiting_duplicate_scan": "Menunggu pemeriksaan duplikasi sebelum analisis penuh.",
                        "skipped_irrelevant": str(analysis_item.get("skip_reason") or "Tidak memenuhi syarat analisis penuh."),
                        "waiting_identity_evidence": str(analysis_item.get("skip_reason") or "Menunggu bukti identitas sumber."),
                        "skipped_duplicate": str(analysis_item.get("skip_reason") or "Duplikat; gunakan video kanonis."),
                    }
                    analysis_pipeline = {"process_id": "full_video_analysis",
                        "process_label": "Analisis visual penuh sepanjang timeline",
                        "process_role": "independent_full_video_analysis",
                        "status": status, "queue": "ai_analysis_queue",
                        "queue_key": analysis_item.get("key"), "detail": detail_map.get(status, "Status antrean analisis penuh diperbarui."),
                        "started": status in {"processing", "completed"},
                        "sampled_frames": analysis_item.get("sampled_frames"),
                        "updated_at": analysis_item.get("updated_at")}
                    if status == "completed":
                        report = ai_analysis_queue.get_report(str(analysis_item.get("key") or "")) or {}
                        analysis_pipeline.update({
                            "traffic_visual_assessment": report.get("traffic_visual_assessment"),
                            "weather_visual_assessment": report.get("weather_visual_assessment"),
                            "vehicle_presence_ratio": report.get("vehicle_presence_ratio"),
                            "mean_vehicles_per_sample": report.get("mean_vehicles_per_sample"),
                            "traffic_congestion_index_visual": report.get("traffic_congestion_index_visual"),
                            "sampled_frames": report.get("sampled_frames"),
                            "duration_seconds": report.get("duration_seconds"),
                            "sampling_strategy": report.get("sampling_strategy"),
                            "analysis_process_id": report.get("process_id"),
                            "quality_note": report.get("quality_note"),
                        })
                    item["analysis_pipeline"] = analysis_pipeline
                elif isinstance(row.get("analysis_eligibility"), dict) and row["analysis_eligibility"].get("eligible") is not True:
                    item["analysis_pipeline"] = {"process_id": "full_video_analysis",
                        "process_label": "Analisis visual penuh sepanjang timeline",
                        "process_role": "independent_full_video_analysis",
                        "status": "needs_metadata", "queue": "ai_analysis_queue",
                        "started": False, "detail": row["analysis_eligibility"].get("reason") or "Metadata belum lengkap untuk analisis penuh."}
                else:
                    previous = dict(row.get("analysis_pipeline") or {})
                    if previous.get("status") in {None, "awaiting_queue_discovery", "waiting_for_discovery"}:
                        previous.update({"process_id": "full_video_analysis",
                                        "process_label": "Analisis visual penuh sepanjang timeline",
                                        "process_role": "independent_full_video_analysis",
                                        "status": "waiting_for_discovery", "queue": "ai_analysis_queue", "started": False,
                                        "detail": "Menunggu rekonsiliasi file pada antrean AI Analysis terpisah."})
                    item["analysis_pipeline"] = previous
            except Exception as exc:
                item["analysis_pipeline"] = {"process_id": "full_video_analysis",
                    "process_label": "Analisis visual penuh sepanjang timeline",
                    "process_role": "independent_full_video_analysis",
                    "status": "waiting_retry", "queue": "ai_analysis_queue", "started": False,
                    "detail": f"Status antrean AI Analysis belum dapat dibaca: {type(exc).__name__}: {str(exc)[:160]}"}
        payload.append(item)
    return {"jobs": payload}


@router.post("/youtube/sources")
def save_youtube_source(body: YouTubeSourceBody):
    settings = body.model_dump()
    date_start = _parse_api_date(settings.get("date_from"))
    date_end = _parse_api_date(settings.get("date_to"), end=True)
    if date_start and date_end and date_start > date_end:
        raise HTTPException(400, "Tanggal mulai tidak boleh melewati tanggal akhir.")
    if not settings.get("node_keywords"):
        settings["node_keywords"] = _config().get("youtube", {}).get("node_keywords", [])
    if settings["scope"] == "search":
        raise HTTPException(400, "Pencarian umum tidak disimpan sebagai sumber permanen. Tambahkan URL channel Streams/live atau playlist yang sesuai.")
    resolved_scope, source_token, source_locator = _youtube_source_kind(settings["source_url"], settings["scope"])
    # A single-video URL is not a recurring source container, but it must enter
    # the same durable per-video queue as WhatsApp intake. Persist only the video
    # ID and report context (never the submitted URL); the worker performs public
    # metadata, identity, rights, download, media validation and AI queue steps.
    if resolved_scope == "video":
        if settings.get("auto_download_youtube") and not settings.get("rights_confirmed"):
            raise HTTPException(400, "Konfirmasi hak/izin diperlukan sebelum video dapat diunduh otomatis.")
        video_id = str(source_token or "").strip()
        report = {
            "location": _canonical_transport_location_label(settings.get("location_label"), allow_unmarked=True),
            "date": settings.get("date_from") or None,
            "time": None, "timezone": None,
            "notes": "Ditambahkan langsung dari Manajemen Sumber YouTube.",
        }
        fingerprint = "|".join((video_id, str(report.get("location") or "").casefold(), str(report.get("date") or "")))
        job_id = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:16]
        jobs = _report_video_jobs()
        existing = jobs.get(job_id) if isinstance(jobs.get(job_id), dict) else {}
        prior_status = str(existing.get("status") or "")
        if prior_status in {"failed", "download_failed", "file_missing", "queued_retry"}:
            existing.update({"status": "queued_source_discovery", "retry_count": int(existing.get("retry_count") or 0) + 1,
                             "download_attempts": 0, "message": None, "next_attempt_at": None})
        if prior_status not in {"downloaded", "rejected_visual", "rejected_by_user", "deleted_by_user"}:
            existing.update({
                "job_id": job_id, "video_id": video_id, "report_metadata": report,
                "created_at": existing.get("created_at") or _now(),
                "report_date": report.get("date"), "rights_confirmed": bool(settings.get("rights_confirmed")),
                "download_quality": int(settings.get("download_quality", 1080) if settings.get("download_quality") is not None else 1080),
                "max_channel_playlists": max(1, min(5000, int(settings.get("max_channel_playlists") or 1000))),
                "source": "source_manager_one_shot", "updated_at": _now(),
                "status": "queued_source_discovery", "stage": "Video masuk antrean identifikasi per item",
                "source_inventory_status": "one_shot_not_persisted",
            })
            existing.pop("url", None)
            jobs[job_id] = _strip_persisted_source_urls(existing)
            _write_json("youtube_report_video_jobs.json", jobs)
            _persist_report_video_job(job_id, jobs[job_id])
            try:
                queued = _schedule_report_video_job(job_id)
            except RuntimeError as exc:
                _update_report_video_job(job_id, {"status": "queued_source_discovery",
                    "stage": "Menunggu worker metadata", "message": str(exc)[:300]})
                queued = False
        else:
            queued = False
        return {"one_shot_queued": True, "job_id": job_id, "queued": queued,
                "source_saved": False, "history_persisted": True,
                "message": "Video tunggal masuk antrean persisten untuk identifikasi, unduhan sesuai hak/izin, validasi media, dan analisis AI. Video tidak dibuat menjadi sumber pemantauan berulang."}
    if resolved_scope not in {"channel", "streams", "playlist"}:
        raise HTTPException(400, "Sumber persisten hanya mendukung channel Streams/live atau playlist.")
    # Global hourly download budget is a workspace-wide control, not a per-source quota.
    current_config = _config()
    youtube_config = current_config.setdefault("youtube", {})
    # Legacy UI clients may still submit max_downloads_per_hour; ignore it.
    # The 25/hour figure is a soft throughput objective, never a hard ceiling.
    settings.pop("max_downloads_per_hour", None)
    target = max(25, min(100, int(settings.pop("target_downloads_per_hour", 25) or 25)))
    youtube_config["max_downloads_per_hour"] = 0
    youtube_config["target_downloads_per_hour"] = target
    youtube_config["download_capacity_rev74"] = True
    _write_json("config.json", current_config)
    # Persistent channel monitoring is intentionally limited to Streams/live.
    if resolved_scope == "channel":
        resolved_scope = "streams"
    settings["scope"] = resolved_scope
    settings["enabled"] = True
    settings["auto_process"] = True
    # Source Manager now follows the same contract as WhatsApp intake:
    # once the operator confirms ownership/permission, eligible videos are
    # automatically queued and downloaded. Old browser preferences that left
    # auto_download_youtube=False can no longer silently disable this pathway.
    settings["source_origin"] = "source_manager"
    settings["auto_download_youtube"] = bool(settings.get("rights_confirmed"))
    settings["source_manager_initial_run"] = True
    settings["download_policy"] = "automatic_when_rights_confirmed"
    settings["max_downloads_per_run"] = max(1, min(100, int(settings.get("max_downloads_per_run", 25) or 25)))
    settings["download_delay_seconds"] = max(5, min(60, int(settings.get("download_delay_seconds", 8) or 8)))
    settings["max_channel_playlists"] = max(1, min(5000, int(settings.get("max_channel_playlists", 1000) or 1000)))
    settings["discover_channel_playlists"] = bool(resolved_scope == "streams" and settings.get("discover_channel_playlists", False))
    # Store the same canonical identity as WhatsApp intake. This prevents
    # /live, youtu.be, /@handle/videos and www/non-www variants from making
    # duplicate source rows when the same URL is added from either surface.
    if resolved_scope == "playlist" and source_token:
        settings["source_url"] = f"https://www.youtube.com/playlist?list={source_token}"
    elif resolved_scope == "streams":
        _channel_url, streams_url = _youtube_channel_video_stream_urls(source_locator or settings["source_url"])
        settings["source_url"] = streams_url
    # Rentang tanggal bersifat opsional: tanpa tanggal, seluruh riwayat yang
    # tersedia secara publik dapat ditelusuri.
    minimum_poll = 10 if resolved_scope in {"streams", "playlist", "channel"} else 5
    settings["poll_interval_minutes"] = max(minimum_poll, min(1440, int(settings.get("poll_interval_minutes", minimum_poll) or minimum_poll)))
    if settings.get("auto_download_youtube") and not settings.get("rights_confirmed"):
        raise HTTPException(400, "Aktifkan unduhan YouTube hanya jika Anda pemilik konten atau memiliki izin yang diperlukan.")
    # Adding a channel/streams/playlist URL registers only its source container.
    # No playlist-wide preflight is performed; candidate videos enter the
    # per-video evidence queue as metadata discovery finds them.
    preflight_rows: list[dict] = []
    settings["source_verified_by_user"] = True
    settings["source_discovery_policy"] = "per_video_multi_evidence_queue"
    settings["source_intake_policy"] = "title_node_or_title_drone_keyword_or_metadata_drone_keyword_or_name_or_local_llm_or_positive_visual"
    settings["metadata_drone_only"] = False  # broad inventory; per-video OR gate decides relevance
    settings["metadata_screening_enabled"] = True
    settings["require_node_match"] = False
    settings["source_preflight"] = {
        "status": "container_registered", "sampled_items": 0,
        "eligible_metadata_items": 0, "name_matched_items": 0,
        "visual_scan": "per_video_queue",
        "checked_at": _now(),
        "note": "Kontainer terdaftar langsung; setiap video diperiksa satu per satu melalui judul, metadata independen, LLM lokal, dan/atau bukti visual."}
    template, hosts = _validate_media_mirror(body)
    settings["media_url_template"] = template
    settings["trusted_media_hosts"] = hosts
    settings["source_id"] = uuid.uuid4().hex[:12]
    settings["created_at"] = _now()
    settings["last_checked_at"] = None
    settings["last_attempt_at"] = None
    settings["last_success_at"] = None
    settings["last_error"] = None
    settings["last_result"] = None
    settings["known_video_ids"] = []
    settings["download_preferences_rev20"] = True
    cfg = _config(); sources = cfg["youtube"].setdefault("sources", [])
    # Prevent duplicate source registrations by canonical URL/scope/date window.
    canonical_source = (settings.get("search_query") or " ".join(settings.get("node_keywords") or [])) if resolved_scope == "search" else settings.get("source_url", "")
    canonical = _canonical_source_key(canonical_source, resolved_scope, settings.get("date_from"), settings.get("date_to"))
    duplicate = next((x for x in sources if x.get("source_key") == canonical), None)
    if duplicate:
        duplicate.update({k: v for k, v in settings.items() if k not in {"source_id", "created_at", "known_video_ids"}})
        duplicate.update({"enabled": True, "source_origin": "source_manager",
                          "auto_download_youtube": bool(settings.get("rights_confirmed")),
                          "rights_confirmed": bool(settings.get("rights_confirmed")),
                          "source_manager_initial_run": True,
                          "download_policy": "automatic_when_rights_confirmed",
                          "metadata_status": "queued", "metadata_queued_at": _now(),
                          "metadata_stage": "Sumber diperbarui · discovery dan unduhan otomatis masuk antrean",
                          "metadata_error": None, "metadata_next_retry_at": None,
                          "last_attempt_at": None, "last_error": None})
        _write_json("config.json", cfg)
        startup_jobs = _queue_source_initial_jobs(duplicate, preflight_rows, force_visual=False)
        public = _source_public(duplicate)
        public["identification_visual_queued_now"] = startup_jobs["identification_visual_queued"]
        public["metadata_queued_now"] = startup_jobs["metadata_queued"]
        public["source_saved"] = True
        public["metadata_queue_status"] = "queued" if duplicate.get("metadata_status") in {"queued", "processing"} else duplicate.get("metadata_status")
        return public
    settings["poll_interval_minutes"] = max(10, min(1440, int(settings.get("poll_interval_minutes", 10) or 10)))
    # 100 is the fixed batch size, not a cap on the source's cumulative history.
    settings["max_scan"] = 100
    settings["max_scan_full_history_explicit"] = False
    settings["metadata_backfill_next_index"] = 1
    settings["metadata_backfill_scanned_total"] = 0
    settings["metadata_backfill_cycle"] = 0
    settings["metadata_backfill_complete"] = False
    settings["max_downloads_per_run"] = max(1, min(100, int(settings.get("max_downloads_per_run", 25) or 25)))
    settings["download_delay_seconds"] = max(5, min(60, int(settings.get("download_delay_seconds", 8) or 8)))
    settings["max_channel_playlists"] = max(1, min(5000, int(settings.get("max_channel_playlists", 1000) or 1000)))
    settings["source_key"] = canonical
    sources.append(settings)
    cfg["youtube"]["enabled"] = any(x.get("enabled") for x in sources)
    settings["metadata_status"] = "queued"
    settings["metadata_queued_at"] = _now()
    settings["metadata_stage"] = "Menunggu inventaris metadata sumber YouTube"
    settings["metadata_scanned"] = 0
    settings["metadata_found"] = 0
    settings["metadata_history_complete"] = False
    _write_json("config.json", cfg)
    startup_jobs = _queue_source_initial_jobs(settings, preflight_rows, force_visual=False)
    public = _source_public(settings)
    public["identification_visual_queued_now"] = startup_jobs["identification_visual_queued"]
    public["metadata_queued_now"] = startup_jobs["metadata_queued"]
    public["source_saved"] = True
    public["metadata_queue_status"] = "queued" if settings.get("metadata_status") in {"queued", "processing"} else settings.get("metadata_status")
    return public


@router.post("/youtube/sources/import-list")
async def import_youtube_source_list(
    file: UploadFile = File(...),
    date_from: str = Form(""), date_to: str = Form(""),
    scope: str = Form("auto"), poll_interval_minutes: int = Form(10),
    enabled: bool = Form(True), rights_confirmed: bool = Form(False),
    auto_download_youtube: bool = Form(False),
    resolve_channel_names: bool = Form(True),
):
    """Import a list of YouTube URLs/handles from TXT, DOCX, XLSX or CSV."""
    if scope not in {"auto", "channel", "streams", "playlist"}:
        raise HTTPException(400, "Daftar persisten hanya menerima channel Streams/live dan playlist; video satuan diproses lewat laporan WhatsApp one-shot.")
    filename = (file.filename or "").lower()
    date_from = date_from or None
    date_to = date_to or None
    if date_from:
        _parse_api_date(date_from)
    if date_to:
        _parse_api_date(date_to, end=True)
    if date_from and date_to and _parse_api_date(date_from) > _parse_api_date(date_to, end=True):
        raise HTTPException(400, "Tanggal mulai tidak boleh melewati tanggal akhir.")
    raw = await file.read()
    if len(raw) > 8 * 1024 * 1024:
        raise HTTPException(413, "File daftar maksimal 8 MB.")
    values: list[str] = []
    try:
        if filename.endswith(".txt") or filename.endswith(".csv"):
            values = raw.decode("utf-8-sig", "replace").splitlines()
        elif filename.endswith(".docx"):
            from docx import Document
            import io
            doc = Document(io.BytesIO(raw))
            values = [p.text for p in doc.paragraphs]
            for table in doc.tables:
                for row in table.rows:
                    values.extend(c.text for c in row.cells)
        elif filename.endswith(".xlsx"):
            from openpyxl import load_workbook
            import io
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    values.extend(str(c) for c in row if c is not None)
        else:
            raise HTTPException(400, "Format harus TXT, DOCX, XLSX, atau CSV.")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"File daftar tidak dapat dibaca: {exc}")
    if date_from and date_to and _parse_api_date(date_from) > _parse_api_date(date_to, end=True):
        raise HTTPException(400, "Tanggal mulai tidak boleh melewati tanggal akhir.")
    if auto_download_youtube and not rights_confirmed:
        raise HTTPException(400, "Konfirmasi hak/otorisasi wajib untuk unduhan otomatis.")
    found: dict[str, dict] = {}
    one_shot_video_ids: dict[str, str] = {}
    unresolved: list[str] = []
    ambiguous_channels: list[dict] = []
    duplicate_in_upload = 0
    url_re = re.compile(r"https?://(?:www\.)?(?:youtube\.com|youtu\.be)/[^\s,;]+", re.I)
    for line in values:
        text = str(line).strip().strip('"\'')
        if not text or text.startswith("#"):
            continue
        urls = url_re.findall(text)
        if urls:
            for url in urls:
                try:
                    kind, token, locator = _youtube_source_kind(url, scope)
                    if kind == "video":
                        # Source Manager URL-list import must use the same durable
                        # per-video intake as WhatsApp; do not silently discard /watch
                        # or /live URLs merely because they are not containers.
                        if token:
                            one_shot_video_ids[str(token)] = url
                        playlist_id = _youtube_playlist_id(url)
                        if playlist_id:
                            playlist_url = f"https://www.youtube.com/playlist?list={playlist_id}"
                            playlist_key = _canonical_source_key(playlist_url, "playlist", date_from, date_to)
                            if playlist_key not in found:
                                found[playlist_key] = {"url": playlist_url, "label": f"Playlist terkait video {token}", "scope": "playlist"}
                            else:
                                duplicate_in_upload += 1
                        continue
                    normalized_url = url
                    if kind == "channel":
                        _, normalized_url = _youtube_channel_video_stream_urls(locator or url)
                        kind = "streams"
                    elif kind == "streams" and locator:
                        _, normalized_url = _youtube_channel_video_stream_urls(locator)
                    key = _canonical_source_key(normalized_url, kind, date_from, date_to)
                    if key in found:
                        duplicate_in_upload += 1
                    else:
                        found[key] = {"url": normalized_url, "label": text[:150] if text != url else "", "scope": kind}
                except HTTPException:
                    continue
        elif text.startswith("@") or CHANNEL_ID_RE.fullmatch(text):
            try:
                kind, _, locator = _youtube_source_kind(text, "channel" if scope == "auto" else scope)
                if kind == "video":
                    continue
                normalized_url = text
                if kind == "channel":
                    _, normalized_url = _youtube_channel_video_stream_urls(locator or text)
                    kind = "streams"
                key = _canonical_source_key(normalized_url, kind, date_from, date_to)
                found.setdefault(key, {"url": normalized_url, "label": text, "scope": kind})
            except HTTPException:
                unresolved.append(text)
        elif len(text) >= 3 and not any(x in text.lower() for x in ("channel", "url", "nama akun", "nama channel")):
            unresolved.append(text)
    # Resolve plain channel names conservatively. Only exact title matches are
    # auto-registered; ambiguous names are returned with choices to prevent a
    # wrong channel from being monitored or downloaded.
    if resolve_channel_names and unresolved:
        remaining: list[str] = []
        for name in unresolved[:10]:
            try:
                search = youtube_source_service.resolve_channel_name(name, max_results=10)
                choices = search.get("choices", [])
                exact = [c for c in choices if re.sub(r"\s+", " ", c.get("title", "")).strip().casefold() == re.sub(r"\s+", " ", name).strip().casefold()]
                if len(exact) == 1:
                    row = exact[0]
                    _, normalized_url = _youtube_channel_video_stream_urls(row["channel_url"])
                    kind = "streams"
                    key = _canonical_source_key(normalized_url, kind, date_from, date_to)
                    if key in found:
                        duplicate_in_upload += 1
                    else:
                        found[key] = {"url": normalized_url, "label": row["title"] + " · Streams/live", "scope": kind}
                elif choices:
                    ambiguous_channels.append({"input": name, "choices": choices})
                    remaining.append(name)
                else:
                    remaining.append(name)
            except youtube_source_service.YouTubeSourceError:
                remaining.append(name)
        remaining.extend(unresolved[10:])
        unresolved = remaining
    cfg = _config(); sources = cfg["youtube"].setdefault("sources", [])
    existing_keys = {x.get("source_key") for x in sources}
    added = 0; duplicates = duplicate_in_upload
    identification_source_ids: list[str] = []
    metadata_source_ids: list[str] = []
    for key, row in found.items():
        if key in existing_keys:
            duplicates += 1
            existing = next((item for item in sources if item.get("source_key") == key), None)
            if existing and existing.get("scope") in {"streams", "playlist"}:
                sid = str(existing.get("source_id") or "")
                if sid:
                    metadata_source_ids.append(sid)
            continue
        sid = uuid.uuid4().hex[:12]
        source = {"source_id": sid, "source_key": key, "source_url": row["url"],
                  "label": row["label"] or row["url"], "scope": row["scope"],
                  "date_from": date_from, "date_to": date_to,
                  "max_scan": 100, "max_scan_full_history_explicit": False,
                  "metadata_drone_only": False, "drone_keywords": DEFAULT_DRONE_KEYWORDS.copy(),
                  "node_keywords": _config().get("youtube", {}).get("node_keywords", []), "require_node_match": False,
                  "source_verified_by_user": True, "source_discovery_policy": "per_video_multi_evidence_queue",
                  "include_current_live": True, "enabled": enabled,
                  "poll_interval_minutes": max(10 if row["scope"] in {"streams", "playlist"} else 5, min(1440, poll_interval_minutes)),
                  "auto_download_youtube": auto_download_youtube, "rights_confirmed": rights_confirmed,
                  "download_quality": 1080, "auto_download_authorized_media": False, "media_url_template": "", "trusted_media_hosts": [],
                  "auto_process": True, "metadata_screening_enabled": True, "location_label": "",
                  "max_downloads_per_run": 25, "download_delay_seconds": 8,
                  "created_at": _now(), "last_checked_at": None, "last_attempt_at": None, "last_success_at": None,
                  "last_error": None, "last_result": None, "known_video_ids": [],
                  "metadata_status": "queued", "metadata_queued_at": _now(),
                  "metadata_stage": "Menunggu inventaris metadata sumber YouTube",
                  "metadata_scanned": 0, "metadata_found": 0, "metadata_history_complete": False,
                  "metadata_backfill_next_index": 1, "metadata_backfill_scanned_total": 0,
                  "metadata_backfill_cycle": 0, "metadata_backfill_complete": False}
        sources.append(source); existing_keys.add(key); added += 1
        # User-provided URLs are registered as source containers. Video-level
        # identity and download eligibility are evaluated later by the worker.
        metadata_source_ids.append(sid)
    cfg["youtube"]["enabled"] = any(x.get("enabled") for x in sources)
    _write_json("config.json", cfg)
    # User-supplied URLs do not run a separate visual identity process.
    # Each candidate is admitted solely by its title's node/date/time structure.
    identification_queued = 0
    metadata_queued = 0
    for sid in dict.fromkeys(metadata_source_ids):
        row = next((item for item in sources if str(item.get("source_id") or "") == sid), None)
        if not row:
            continue
        if row.get("metadata_status") not in {"queued", "processing"} and row.get("last_attempt_at"):
            continue
        try:
            metadata_queued += int(_schedule_report_intake_job(sid))
        except RuntimeError as exc:
            log.warning("Inventaris sumber impor %s akan dipulihkan saat refresh: %s", sid, str(exc)[:180])

    # Persist and schedule direct video URLs through the exact same per-video
    # worker used by the WhatsApp parser and the Source Manager single-URL form.
    report_jobs = _report_video_jobs()
    one_shot_job_ids: list[str] = []
    one_shot_scheduled = 0
    one_shot_waiting_rights = 0
    for video_id in one_shot_video_ids:
        fingerprint = "|".join((video_id, "source_manager_import_list"))
        job_id = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:16]
        job = report_jobs.get(job_id) if isinstance(report_jobs.get(job_id), dict) else {}
        prior_status = str(job.get("status") or "")
        if prior_status == "downloaded" and job.get("downloaded_path") and Path(str(job.get("downloaded_path"))).is_file():
            one_shot_job_ids.append(job_id)
            continue
        if prior_status in {"source_discovery", "title_metadata_check", "downloading", "queued_retry",
                            "pending_identity_review", "waiting_live_archive"}:
            one_shot_job_ids.append(job_id)
            continue
        job.update({
            "job_id": job_id, "video_id": video_id,
            "report_metadata": {"location": None, "date": None, "time": None, "timezone": None,
                                 "notes": "URL video satuan diimpor dari Manajemen Sumber."},
            "created_at": job.get("created_at") or _now(),
            "rights_confirmed": bool(rights_confirmed),
            "download_quality": 1080, "max_channel_playlists": 1000,
            "source": "source_manager_import_list", "updated_at": _now(),
            "status": "queued_source_discovery", "stage": "URL video satuan masuk antrean identifikasi per-video",
            "source_inventory_status": "one_shot_not_persisted",
        })
        for sensitive in ("url", "watch_url", "original_url", "webpage_url"):
            job.pop(sensitive, None)
        report_jobs[job_id] = _strip_persisted_source_urls(job)
        _persist_report_video_job(job_id, report_jobs[job_id])
        one_shot_job_ids.append(job_id)
        if not rights_confirmed:
            one_shot_waiting_rights += 1
    _write_json("youtube_report_video_jobs.json", report_jobs)
    for job_id in one_shot_job_ids:
        job = report_jobs.get(job_id, {})
        if job.get("status") == "downloaded":
            continue
        try:
            one_shot_scheduled += int(_schedule_report_video_job(job_id))
        except RuntimeError as exc:
            _update_report_video_job(job_id, {"status": "queued_source_discovery",
                "stage": "Menunggu worker video satuan", "message": str(exc)[:300]})

    return {"added": added, "duplicates": duplicates, "unresolved_names": unresolved,
            "ambiguous_channels": ambiguous_channels,
            "identification_visual_queued": identification_queued,
            "metadata_queued": metadata_queued,
            "one_shot_video_urls": len(one_shot_video_ids),
            "one_shot_jobs_queued": one_shot_scheduled,
            "one_shot_waiting_rights": one_shot_waiting_rights,
            "one_shot_job_ids": one_shot_job_ids,
            "message": "URL/handle kontainer masuk discovery Streams/live atau playlist; URL video satuan langsung memakai antrean per-video yang sama dengan Parser WhatsApp. Identitas judul, metadata, LLM, dan visual diproses independen; transfer hanya berjalan setelah hak/izin dikonfirmasi."}


@router.post("/youtube/sources/{source_id}/identify")
def identify_youtube_source(source_id: str):
    """Queue metadata discovery; each returned video is evaluated independently."""
    cfg = _config()
    source = next((row for row in cfg.get("youtube", {}).get("sources", [])
                   if str(row.get("source_id") or "") == str(source_id)), None)
    if not source:
        raise HTTPException(404, "Sumber YouTube tidak ditemukan.")
    if source.get("scope") not in {"streams", "playlist"}:
        raise HTTPException(400, "Identifikasi kontainer hanya tersedia untuk Streams/live dan playlist.")
    try:
        queued = bool(_schedule_report_intake_job(source_id, force=True))
    except TypeError:
        queued = bool(_schedule_report_intake_job(source_id))
    except RuntimeError as exc:
        raise HTTPException(503, f"Discovery belum dapat dijadwalkan: {str(exc)[:180]}") from exc
    return {"source_id": source_id, "queued": queued,
            "status": "queued_per_video_multi_evidence", "process_id": "per_video_identity_queue",
            "visual_scan_performed": False,
            "message": "Kontainer dijadwalkan. Penilaian judul, metadata, LLM lokal, dan visual berlangsung per video; bukan pemeriksaan playlist secara keseluruhan."}


@router.post("/youtube/sources/{source_id}/authorize-download")
def authorize_youtube_source_download(source_id: str):
    """Explicitly confirm rights and release this source's durable download queue."""
    cfg = _config()
    source = next((row for row in cfg.get("youtube", {}).get("sources", [])
                   if str(row.get("source_id") or "") == str(source_id)), None)
    if not source:
        raise HTTPException(404, "Sumber YouTube tidak ditemukan.")
    source["rights_confirmed"] = True
    source["auto_download_youtube"] = True
    source["enabled"] = True
    queue_rows = _read_json("youtube_download_queue.json", [])
    if not isinstance(queue_rows, list):
        queue_rows = []
    by_key = {(str(row.get("source_id") or ""), str(row.get("video_id") or "")): row
              for row in queue_rows if isinstance(row, dict) and row.get("video_id")}
    queued_count = 0
    now_value = _now()
    terminal = {"downloaded", "already_in_download_archive", "deleted_by_user",
                "superseded_file_deleted", "rejected", "rejected_visual", "rejected_by_user",
                "rejected_by_visual_identity", "rejected_high_confidence_visual",
                "rejected_metadata", "rejected_by_ai", "rejected_by_target_gate",
                "excluded_by_node_filter", "blocked_permanent"}
    for video in cfg.get("youtube", {}).get("videos", []):
        if not isinstance(video, dict) or str(video.get("source_id") or "") != str(source_id):
            continue
        video_id = str(video.get("video_id") or "")
        if not video_id or str(video.get("download_status") or "") in terminal:
            continue
        key = (str(source_id), video_id)
        queue_item = by_key.get(key) or {**video, "source_id": str(source_id),
                                         "video_id": video_id, "queued_at": now_value, "attempts": 0}
        queue_item.update({"queue_status": "queued", "next_attempt_at": now_value,
                           "last_error": None, "download_message": "Hak/izin dikonfirmasi; masuk antrean unduhan."})
        by_key[key] = queue_item
        video["download_status"] = "queued_for_download"
        video["download_message"] = "Hak/izin dikonfirmasi; menunggu giliran worker unduhan."
        queued_count += 1
    _write_json("youtube_download_queue.json", list(by_key.values())[-50000:])
    _write_json("config.json", cfg)
    return {"authorized": True, "source_id": str(source_id), "queued": queued_count,
            "message": f"Hak/izin dikonfirmasi. {queued_count} video dimasukkan/dilanjutkan ke antrean unduhan."}


@router.put("/youtube/sources/{source_id}/enabled")
def set_youtube_source_enabled(source_id: str, body: SourceEnabledBody):
    """Pause/resume a durable source without deleting its inventory history."""
    cfg = _config()
    source = next((row for row in cfg.get("youtube", {}).get("sources", [])
                   if str(row.get("source_id") or "") == str(source_id)), None)
    if not source:
        raise HTTPException(404, "Sumber YouTube tidak ditemukan.")
    source["enabled"] = bool(body.enabled)
    source["enabled_changed_at"] = _now()
    source["enabled_state"] = "active" if body.enabled else "paused"
    cfg.setdefault("youtube", {})["enabled"] = any(
        bool(row.get("enabled")) for row in cfg["youtube"].get("sources", [])
    )
    _write_json("config.json", cfg)
    return {"source_id": source_id, "enabled": source["enabled"],
            "status": source["enabled_state"],
            "message": "Sumber diaktifkan kembali." if body.enabled else "Sumber dijeda; riwayat dan metadata yang sudah tersimpan tetap dipertahankan."}


@router.post("/youtube/sources/{source_id}/retry")
def retry_youtube_source(source_id: str, body: SourceRetryBody = SourceRetryBody()):
    """Retry metadata discovery; optionally reset the public-history watermark."""
    cfg = _config()
    source = next((row for row in cfg.get("youtube", {}).get("sources", [])
                   if str(row.get("source_id") or "") == str(source_id)), None)
    if not source:
        raise HTTPException(404, "Sumber YouTube tidak ditemukan.")
    if source.get("scope") not in {"streams", "playlist"}:
        raise HTTPException(400, "Retry hanya tersedia untuk sumber Streams/live dan playlist.")
    if body.full_history:
        source["known_video_ids"] = []
        source["metadata_history_complete"] = False
        source["metadata_full_backfill"] = False
        source["metadata_full_backfill_explicit"] = False
        source["metadata_full_backfill_completed"] = False
        source["metadata_scanned"] = 0
        source["metadata_backfill_next_index"] = 1
        source["metadata_backfill_scanned_total"] = 0
        source["metadata_backfill_cycle"] = 0
        source["metadata_backfill_complete"] = False
        source["max_scan"] = 100
        source["max_scan_full_history_explicit"] = False
        source["last_attempt_at"] = None
        source["last_checked_at"] = None
    source["metadata_status"] = "queued"
    source["metadata_queued_at"] = _now()
    source["metadata_stage"] = ("Backfill histori publik dijadwalkan ulang dari awal · batch 100 per siklus" if body.full_history
                                else "Retry inventaris metadata")
    source["metadata_error"] = None
    source["metadata_retry_count"] = 0
    source["metadata_next_retry_at"] = None
    source["last_error"] = None
    _write_json("config.json", cfg)
    try:
        metadata_queued = _schedule_report_intake_job(source_id)
    except RuntimeError as exc:
        raise HTTPException(503, f"Worker metadata belum tersedia: {str(exc)[:160]}") from exc
    # Identification is title-only. Ignore legacy retry_identification_visual flags.
    visual_queued = False
    return {"source_id": source_id, "metadata_queued": metadata_queued,
            "identification_visual_queued": False,
            "full_history": bool(body.full_history),
            "message": "Pemeriksaan judul dan metadata dijadwalkan; identifikasi visual tidak digunakan."}


@router.delete("/youtube/sources/{source_id}")
def delete_youtube_source(source_id: str):
    cfg = _config(); before = cfg["youtube"].get("sources", [])
    cfg["youtube"]["sources"] = [x for x in before if x.get("source_id") != source_id]
    cfg["youtube"]["enabled"] = any(x.get("enabled") for x in cfg["youtube"]["sources"])
    _write_json("config.json", cfg)
    return {"deleted": len(before) != len(cfg["youtube"]["sources"])}


def _schedule_related_metadata_sources(yt: dict, source_id: str, source: dict) -> int:
    """Queue linked channel/Streams metadata after the parent inventory is durable."""
    related_ids = {str(value) for value in (source.get("related_source_ids") or []) if value}
    pending = [
        row.get("source_id") for row in yt.get("sources", [])
        if str(row.get("source_id") or "") in related_ids
        and row.get("scope") in {"streams", "playlist"}
        and row.get("enabled", True)
        and not row.get("whatsapp_playlist_retired")
        and row.get("metadata_status") == "queued"
        and row.get("source_id")
    ]
    scheduled = 0
    for related_id in pending[:10]:
        if str(related_id) == str(source_id):
            continue
        try:
            if _schedule_report_intake_job(str(related_id)):
                scheduled += 1
        except RuntimeError as exc:
            log.warning("Metadata sumber turunan %s akan dipulihkan saat refresh: %s", related_id, exc)
    return scheduled


def _source_has_due_youtube_retry(source_id: str, now: datetime | None = None) -> bool:
    """Allow retry work to run on its backoff schedule, independent of discovery polling."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    rows = _read_json("youtube_download_queue.json", [])
    if not isinstance(rows, list):
        return False
    retry_states = {"retry_wait", "download_preflight_retry", "download_postflight_retry", "visual_screen_retry"}
    for row in rows:
        if not isinstance(row, dict) or str(row.get("source_id") or "") != str(source_id):
            continue
        if str(row.get("queue_status") or "") not in retry_states:
            continue
        raw_due = row.get("next_attempt_at")
        try:
            due = datetime.fromisoformat(str(raw_due).replace("Z", "+00:00"))
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            # A malformed retry timestamp must not strand a persisted queue row.
            due = current
        if due <= current:
            return True
    return False


def _source_has_due_download_queue(source_id: str, now: datetime | None = None) -> bool:
    """Return true when a source has work that can drain without another discovery request."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    rows = _read_json("youtube_download_queue.json", [])
    if not isinstance(rows, list):
        return False
    pending_states = {"queued", "queued_for_download", "queued_for_next_cycle", "retry_wait",
                      "download_preflight_retry", "download_postflight_retry", "visual_screen_retry",
                      "pending_identity_review", "downloading"}
    for row in rows:
        if not isinstance(row, dict) or str(row.get("source_id") or "") != str(source_id):
            continue
        queue_status = str(row.get("queue_status") or "queued")
        if queue_status not in pending_states:
            continue
        if queue_status == "downloading":
            try:
                updated = datetime.fromisoformat(str(row.get("updated_at") or row.get("started_at") or "").replace("Z", "+00:00"))
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if (current - updated).total_seconds() < 900:
                    continue
            except (TypeError, ValueError):
                pass
        raw_due = row.get("next_attempt_at")
        try:
            due = datetime.fromisoformat(str(raw_due).replace("Z", "+00:00")) if raw_due else current
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            due = current
        if due <= current:
            return True
    return False


def _fetch_public_channel_profile(source: dict, *, max_age_hours: int = 24) -> dict:
    """Fetch one lightweight public channel profile page; never enumerate video entries."""
    if str(source.get("scope") or "") not in {"streams", "channel"}:
        return {"status": "not_applicable"}
    raw_url = str(source.get("source_url") or "").strip()
    if not raw_url:
        return {"status": "missing_url"}
    try:
        root_url = youtube_source_service._channel_root_page(raw_url)
        parsed = urllib.parse.urlparse(root_url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() not in {"youtube.com", "www.youtube.com"}:
            return {"status": "invalid_host"}
        cached_at = source.get("channel_profile_checked_at")
        if cached_at:
            try:
                checked = datetime.fromisoformat(str(cached_at).replace("Z", "+00:00"))
                if checked.tzinfo is None:
                    checked = checked.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - checked < timedelta(hours=max_age_hours) and source.get("channel_profile_status") == "ready":
                    return {"status": "cached", "channel_title": source.get("channel_title"),
                            "channel_id": source.get("channel_id"), "channel_description": source.get("channel_description")}
            except (TypeError, ValueError):
                pass
        req = urllib.request.Request(root_url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
        })
        with urllib.request.urlopen(req, timeout=8) as response:
            html = response.read(1_500_000).decode("utf-8", errors="replace")
        def meta(*keys: str) -> str:
            for key in keys:
                match = re.search(
                    r'<meta[^>]+(?:property|name)="' + re.escape(key) +
                    r'"[^>]+content="([^"]*)"',
                    html, re.I)
                if not match:
                    match = re.search(
                        r'<meta[^>]+content="([^"]*)"[^>]+(?:property|name)="' +
                        re.escape(key) + r'"', html, re.I)
                if match:
                    return __import__("html").unescape(match.group(1)).strip()
            return ""
        title = meta("og:title", "title")
        description = meta("og:description", "description")
        channel_id = ""
        for pattern in (r'"externalId"\\s*:\\s*"(UC[A-Za-z0-9_-]{22})"',
                        r'"channelId"\\s*:\\s*"(UC[A-Za-z0-9_-]{22})"'):
            match = re.search(pattern, html)
            if match:
                channel_id = match.group(1); break
        canonical = meta("og:url")
        profile = {"channel_profile_status": "ready" if (title or channel_id) else "partial",
                   "channel_title": title[:200], "channel_description": description[:1200],
                   "channel_id": channel_id, "channel_url": canonical or root_url,
                   "channel_profile_checked_at": _now(), "channel_profile_source": "public_channel_page"}
        source.update(profile)
        return profile
    except Exception as exc:
        result = {"status": "unavailable", "reason": f"{type(exc).__name__}: {str(exc)[:180]}",
                  "channel_profile_checked_at": _now()}
        source.update({"channel_profile_status": "unavailable",
                       "channel_profile_error": result["reason"],
                       "channel_profile_checked_at": result["channel_profile_checked_at"]})
        return result


def _run_youtube_source(source_id: str, force: bool = False, from_report_intake: bool = False) -> dict:
    lock = _source_lock(source_id)
    if not lock.acquire(blocking=False):
        return {"source_id": source_id, "skipped_locked": True,
                "message": "Sumber sedang diperiksa worker lain; siklus ini dilewati."}
    try:
        cfg = _config(); yt = cfg["youtube"]
        source = next((x for x in yt.get("sources", []) if x.get("source_id") == source_id), None)
        if not source:
            raise HTTPException(404, "Sumber YouTube terjadwal tidak ditemukan.")
        if source.get("created_from_report"):
            # Disable only automatic channel-playlist expansion for report-derived
            # sources. An explicit playlist URL supplied by a report remains a valid
            # first-class source and must not be silently retired.
            source["discover_channel_playlists"] = False
            source["max_channel_playlists"] = 0
            source["channel_playlists_discovery_status"] = "not_applicable_report_source"
            source["channel_playlists_discovery_error"] = None
        if source.get("scope") not in {"streams", "playlist"}:
            raise HTTPException(400, "Discovery persisten hanya diizinkan untuk Streams/live dan playlist. Tab Videos induk, pencarian umum, dan satu video tidak dapat dijalankan sebagai sumber.")
        # Channel identity/profile is checked once (cached 24h) before video inventory.
        # This is a single public channel-page request, not a per-video LLM/visual pass.
        if source.get("scope") == "streams":
            _fetch_public_channel_profile(source)
            _write_json("config.json", cfg)
        current_source_url = str(source.get("source_url") or "")
        if source.get("metadata_status") == "needs_source_correction" and source.get("metadata_invalid_source_url") == current_source_url:
            return {"source_id": source_id, "needs_source_correction": True,
                    "message": source.get("metadata_error") or "URL playlist perlu diperbaiki."}
        if source.get("metadata_status") == "needs_source_correction" and source.get("metadata_invalid_source_url") != current_source_url:
            source.pop("metadata_invalid_source_url", None)
            source["metadata_error"] = None
            source["metadata_status"] = "queued"
            source["metadata_stage"] = "URL sumber diperbarui; discovery dijadwalkan ulang"
        if source.get("scope") == "playlist" and youtube_source_service.is_placeholder_playlist_url(current_source_url):
            source["metadata_status"] = "needs_source_correction"
            source["metadata_stage"] = "URL playlist perlu diperbaiki"
            source["metadata_error"] = "ID playlist tampak seperti placeholder (misalnya PLATTACHED123), bukan ID playlist YouTube yang dapat di-resolve. Edit URL sumber dengan tautan playlist publik yang sebenarnya."
            source["metadata_next_retry_at"] = None
            source["metadata_invalid_source_url"] = current_source_url
            source["last_error"] = source["metadata_error"]
            _write_json("config.json", cfg)
            return {"source_id": source_id, "needs_source_correction": True,
                    "message": source["metadata_error"]}
        # Persistent sources use capped exponential backoff after repeated public
        # extractor/relay failures. This prevents the same broken endpoint from
        # producing a network request and alert every 5 minutes indefinitely.
        if not force and source.get("metadata_next_retry_at"):
            try:
                retry_at = datetime.fromisoformat(str(source["metadata_next_retry_at"]).replace("Z", "+00:00"))
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                if retry_at > datetime.now(timezone.utc):
                    return {"source_id": source_id, "skipped_backoff": True,
                            "retry_at": retry_at.isoformat(timespec="seconds"),
                            "retry_count": int(source.get("metadata_retry_count") or 0),
                            "message": "Discovery gagal sementara; retry otomatis menunggu backoff agar tidak mengulang request dan alert terus-menerus."}
            except (TypeError, ValueError):
                pass
        if source.get("metadata_status") in {"queued", "processing"} and not from_report_intake:
            return {"source_id": source_id, "metadata_queued": True,
                    "message": "Inventaris metadata sumber sedang diproses di background."}
        if from_report_intake:
            source["metadata_status"] = "processing"
            source["metadata_started_at"] = _now()
            source["metadata_stage"] = "Memeriksa metadata setiap video; nama channel/lokasi bukan gerbang"
            source["metadata_error"] = None
            _write_json("config.json", cfg)
        now = datetime.now(timezone.utc)
        last_raw = source.get("last_attempt_at") or source.get("last_checked_at")
        skip_discovery = False
        if not force and last_raw:
            try:
                last = datetime.fromisoformat(str(last_raw).replace("Z", "+00:00"))
                minimum_poll = 10 if source.get("scope") in {"streams", "playlist"} else 5
                effective_poll = max(minimum_poll, int(source.get("poll_interval_minutes", minimum_poll)))
                if now - last < timedelta(minutes=effective_poll):
                    if (bool(source.get("auto_download_youtube") and source.get("rights_confirmed"))
                            and _source_has_due_download_queue(source_id, now)):
                        # A due media job must not wait for the next metadata poll.
                        # Parser WhatsApp and Source Manager both use the same per-video
                        # downloader; this branch drains already-discovered source jobs.
                        skip_discovery = True
                    else:
                        return {"source_id": source_id, "skipped_due": True,
                                "next_check_after_minutes": effective_poll,
                                "last_attempt_at": last_raw}
            except (ValueError, TypeError):
                pass
        if not skip_discovery:
            # Persist attempt before network calls. This closes the race between the
            # in-process monitor and Task Scheduler invoking run-due at the same time.
            source["last_attempt_at"] = _now()
            source["last_error"] = None
            _write_json("config.json", cfg)

            # WhatsApp-derived channel monitoring is Streams/live only. Other manually
            # configured channel sources may still use explicit playlist discovery.
            if not source.get("created_from_report") and source.get("discover_channel_playlists", True):
                _expand_report_channel_playlists(cfg, source, max_playlists=max(1, min(5000, int(source.get("max_channel_playlists") or 1000))))

            try:
                # Historical Streams/playlist inventory is resumed in 100-position
                # pages. After the public index is exhausted, run incremental latest
                # checks and refresh pending live/archive metadata.
                source_for_discovery = dict(source)
                history_scopes = source.get("scope") in {"streams", "playlist"}
                history_backfill_active = history_scopes and not bool(source.get("metadata_backfill_complete"))
                source_for_discovery["max_scan"] = 100 if history_scopes else int(source.get("max_scan", 100) or 100)
                source_for_discovery["start_index"] = max(1, int(source.get("metadata_backfill_next_index") or 1)) if history_backfill_active else 1
                source_for_discovery["incremental"] = (not history_backfill_active) and _source_uses_incremental_discovery(source)
                source_for_discovery["node_keyword_offset"] = int(source.get("node_keyword_offset", 0) or 0)
                current_videos = yt.get("videos", [])
                source_for_discovery["refresh_video_ids"] = [
                    v.get("video_id") for v in current_videos
                    if v.get("source_id") == source_id and v.get("download_status") in {
                        "live_in_progress_waiting_archive", "upcoming_waiting_start", "live_archive_processing"
                    } and v.get("video_id")
                ]
                result = discover_youtube_source(source_for_discovery)
            except Exception as exc:
                latest = _config()
                row = next((x for x in latest["youtube"].get("sources", []) if x.get("source_id") == source_id), None)
                if row:
                    row["last_checked_at"] = _now(); row["last_error"] = str(getattr(exc, "detail", exc))[:600]
                    # Alert at most once per source per 30 minutes. Failures are
                    # still persisted and retried, but a flapping upstream connector
                    # must not inflate the notification counter every worker cycle.
                    # One alert for a continuous outage; retry/backoff and diagnostics
                    # continue, but repeated polling does not inflate the alert counter.
                    if not row.get("metadata_alert_active") and _source_discovery_alert_due(row):
                        try:
                            from ..services import alert_service
                            alert_service.push_alert("youtube_source_discovery_failed", "Discovery sumber YouTube gagal",
                                f"{row.get('label') or row.get('source_url')}: {row['last_error']}",
                                dedupe_key=f"youtube-discovery:{_canonical_source_key(str(row.get('source_url') or ''), str(row.get('scope') or ''), row.get('date_from'), row.get('date_to'))}",
                                metadata={"source_id": source_id})
                            row["metadata_alert_last_sent_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                            row["metadata_alert_active"] = True
                        except Exception:
                            pass
                    else:
                        row["metadata_alert_suppressed_count"] = int(row.get("metadata_alert_suppressed_count", 0) or 0) + 1
                    if from_report_intake:
                        retry_count = int(row.get("metadata_retry_count", 0) or 0) + 1
                        delay_minutes = min(360, 5 * (2 ** min(retry_count - 1, 6)))
                    else:
                        retry_count = int(row.get("metadata_retry_count", 0) or 0) + 1
                        delay_minutes = min(360, 5 * (2 ** min(retry_count - 1, 6)))
                    row["metadata_retry_count"] = retry_count
                    row["metadata_status"] = "error"
                    row["metadata_stage"] = f"Menunggu retry metadata otomatis · percobaan {retry_count} · jeda {delay_minutes} menit"
                    row["metadata_error"] = row["last_error"]
                    row["metadata_next_retry_at"] = (
                        datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)
                    ).isoformat(timespec="seconds")
                    _write_json("config.json", latest)
                # Always propagate the original discovery error. If the source was
                # concurrently deleted, do not continue with an unbound `result`.
                raise

        else:
            result = {"items": [], "scanned": 0, "found": 0, "scanned_video_ids": [],
                      "discovery_engine": "persistent_source_download_queue", "warnings": [],
                      "history_complete": False, "all_results": False}

        cfg = _config(); yt = cfg["youtube"]
        source = next((x for x in yt.get("sources", []) if x.get("source_id") == source_id), source)
        if source.get("created_from_report"):
            source["discover_channel_playlists"] = False
            source["max_channel_playlists"] = 0
        source_node = (_canonical_transport_location_label(source.get("location_label"), allow_unmarked=False)
                       or _canonical_transport_location_label(source.get("node_name"), allow_unmarked=False))
        report_context = dict(source.get("report_metadata") or {})
        suppressed_ids = _read_json("suppressed_video_ids.json", {})
        suppressed_ids = set(suppressed_ids.keys()) if isinstance(suppressed_ids, dict) else set()
        if suppressed_ids:
            result["items"] = [row for row in result.get("items", [])
                                if not isinstance(row, dict) or str(row.get("video_id") or "") not in suppressed_ids]
            result["scanned_video_ids"] = [value for value in result.get("scanned_video_ids", [])
                                            if str(value) not in suppressed_ids]
        for discovered_item in result.get("items", []):
            if isinstance(discovered_item, dict):
                discovered_item.setdefault("location_label", source_node)
                discovered_item.setdefault("source_scope", source.get("scope"))
                if report_context:
                    discovered_item["report_metadata"] = report_context
                    discovered_item["report_metadata_history"] = list(source.get("report_metadata_history") or [report_context])[-100:]
                    discovered_item.setdefault("report_location", report_context.get("location"))
        eligible_items = []
        pending_identity_items = []
        rejected_items = []
        visual_scans_this_cycle = 0
        for candidate in result.get("items", []):
            if not isinstance(candidate, dict):
                continue
            candidate["source_id"] = source_id
            candidate["source_label"] = source.get("label") or source.get("source_url")
            candidate.setdefault("watch_url", candidate.get("url") or (
                f"https://www.youtube.com/watch?v={candidate.get('video_id')}" if candidate.get("video_id") else ""))
            # Canonicalize the display title and standard filename before any
            # name/metadata identity decision; preserve the raw upstream title.
            candidate["source_title_raw"] = str(candidate.get("source_title_raw") or candidate.get("title") or "")
            _apply_canonical_youtube_identity(candidate, source)
            candidate["metadata_screening"] = _youtube_metadata_screening(candidate, source)
            candidate["monitoring_metadata"] = candidate["metadata_screening"].get("monitoring_recognition") or _youtube_monitoring_metadata(candidate, source)
            intake_decision, eligibility = _youtube_initial_intake_decision(candidate, source)
            ok = intake_decision == "accepted_for_download_queue"
            # Rev116: process every candidate independently. A positive title or
            # metadata result is immediately admitted; only unresolved candidates
            # defer the slower local-LLM/short-visual fallback to a bounded review
            # worker. Channel/uploader identity is provenance, never a node gate.
            candidate["identity_review_deferred"] = not bool(eligibility.get("eligible"))
            candidate["identity_review_deferred_reason"] = (
                "Bukti judul/metadata belum cukup; LLM lokal dan preview visual singkat dijadwalkan per-video."
                if not eligibility.get("eligible") else ""
            )
            candidate["pipeline_eligibility"] = eligibility
            candidate_event = _youtube_event_fields(candidate, source)
            candidate["analysis_eligibility"] = {
                "eligible": bool(ok), "basis": eligibility.get("basis"),
                "source_verified_by_user": bool(source.get("source_verified_by_user")),
                "accepted_by_name_match": bool(eligibility.get("accepted_by_name_match")
                                                or eligibility.get("accepted_by_node_identity")),
                "accepted_by_node_identity": bool(eligibility.get("accepted_by_node_identity")
                                                   or eligibility.get("node_identity_accepted")),
                "node_identity_confidence": eligibility.get("node_identity_confidence"),
                "node_identity_threshold": eligibility.get("node_identity_threshold", 0.85),
                "accepted_by_metadata": bool(eligibility.get("accepted_by_metadata")),
                "accepted_by_title": bool(eligibility.get("accepted_by_title")),
                "accepted_by_visual": bool(eligibility.get("accepted_by_visual")),
                "accepted_by_llm": bool(eligibility.get("accepted_by_llm")),
                "video_visual_relevant": bool(eligibility.get("accepted_by_visual")),
                "confidence": eligibility.get("confidence"),
                "name_match": dict(eligibility.get("name_match") or {}),
                "event_date": candidate_event.get("date"), "event_time": candidate_event.get("time"),
                "location": candidate_event.get("location"),
                "canonical_title": candidate_event.get("canonical_title"),
                "canonical_title_complete": bool(candidate_event.get("canonical_title_complete")),
                "title_gate": eligibility.get("title_gate"),
                "reason": str(eligibility.get("reason") or "Kandidat masuk antrean bukti identitas."),
            }
            if intake_decision == "accepted_for_download_queue":
                candidate["intake_decision"] = intake_decision
                eligible_items.append(candidate)
            elif intake_decision == "rejected_high_confidence_visual":
                candidate["intake_decision"] = intake_decision
                candidate["download_status"] = "rejected_visual"
                rejected_items.append(candidate)
            else:
                candidate["intake_decision"] = "pending_identity_review"
                candidate["download_status"] = "pending_identity_review"
                candidate["download_message"] = "Menunggu bukti metadata/visual; belum diunduh dan tidak dihapus."
                pending_identity_items.append(candidate)
        # Keep every discovered video in the source inventory and persistent queue.
        result["items"] = eligible_items + pending_identity_items
        result["found_before_relevance_filter"] = int(result.get("found", len(result["items"])))
        result["excluded_by_relevance_filter"] = len(rejected_items)
        result["pending_identity_review"] = len(pending_identity_items)
        result["found"] = len(result["items"])
        related_sources_added = 0
        existing = {str(x.get("video_id")): x for x in yt.get("videos", [])
                    if isinstance(x, dict) and x.get("video_id")}
        pending = _read_json("youtube_media_pending.json", [])
        pending_by_id = {str(x.get("video_id")): x for x in pending if isinstance(x, dict) and x.get("video_id")}
        queue_rows = _read_json("youtube_download_queue.json", [])
        if not isinstance(queue_rows, list):
            queue_rows = []
        queue_by_key = {
            (str(row.get("source_id") or ""), str(row.get("video_id") or "")): row
            for row in queue_rows if isinstance(row, dict) and row.get("video_id")
        }

        # Keep historical and queued candidates unless a visual classifier made
        # an explicit high-confidence negative decision. Missing metadata/model
        # output is a pending state, never a reason to delete a candidate.
        rejected_ids = {str(row.get("video_id")): row for row in rejected_items if row.get("video_id")}
        rejected_current_source_ids = set(rejected_ids)
        for rejected_id, rejected_row in rejected_ids.items():
            _remove_rejected_youtube_video(existing, pending_by_id, queue_by_key, source_id,
                rejected_id, rejected_row, "Identifikasi visual menyatakan tidak relevan dengan confidence ≥90%.")

        # Build all downstream duplicate and download queues only from the
        # still-accepted inventory, after rejection cleanup has completed.
        active_existing = [x for x in existing.values() if isinstance(x, dict)]
        # Same node/date/time can be a revision OR a second camera angle/event;
        # it is review evidence, not grounds to delete anything.
        duplicate_map = {}
        possible_duplicate_map = _youtube_possible_duplicate_map(
            [x for x in result.get("items", []) if isinstance(x, dict)], active_existing,
        )
        for older_id, winner_id in duplicate_map.items():
            older_pending = pending_by_id.get(str(older_id))
            if older_pending:
                older_pending_path = older_pending.get("downloaded_path")
                if older_pending_path and Path(older_pending_path).is_file():
                    _purge_superseded_download(older_pending_path, str(older_id),
                        "File versi lama hanya dapat dihapus setelah fingerprint konten mengonfirmasi revisi dengan keyakinan tinggi.")
                older_pending["status"] = "superseded_same_node_date_hour"
                older_pending["download_status"] = "superseded_same_node_date_hour"
                older_pending["superseded_by_video_id"] = str(winner_id)
                older_pending["auto_process"] = False
                older_pending["note"] = "File versi lama dipertahankan; revisi terbaru dipilih untuk proses rutin."
        archive_ids = set()
        archive = _download_archive_path()
        try:
            for line in archive.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.strip().split()
                if len(parts) >= 2:
                    archive_ids.add(parts[-1])
        except OSError:
            pass
        downloaded = 0; failed_downloads = 0; waiting_live = 0; considered = 0
        max_downloads = max(1, min(100, int(source.get("max_downloads_per_run", 25))))
        delay = max(5, min(60, int(source.get("download_delay_seconds", 8))))
        download_enabled = bool(source.get("auto_download_youtube") and source.get("rights_confirmed"))

        # Persistent queue has already been loaded and pruned before duplicate
        # selection, so only accepted candidates can be scheduled.
        for previous in existing.values():
            if (not previous.get("legacy_history_only") and previous.get("source_id") == source_id and
                    previous.get("download_status") in {"queued_for_next_cycle", "queued_for_download", "queued_retry", "pending_download_preflight"} and
                    previous.get("video_id")):
                key = (source_id, str(previous["video_id"]))
                queue_by_key.setdefault(key, {**previous, "queued_at": previous.get("queued_at") or _now(),
                                               "attempts": int(previous.get("attempts", 0)),
                                               "next_attempt_at": previous.get("next_attempt_at") or _now(),
                                               "queue_status": "queued"})

        # Apply same-node/date/hour winner selection to the persistent queue too.
        # Older queued rows must not sneak into the drain merely because discovery
        # did not return them again on this cycle. Already-downloaded files remain.
        for older_id, winner_id in duplicate_map.items():
            for queued_key in [key for key in queue_by_key if key[1] == str(older_id)]:
                queue_by_key.pop(queued_key, None)
            older = existing.get(str(older_id))
            if older and older.get("source_id") == source_id and not older.get("legacy_history_only"):
                old_path = older.get("downloaded_path")
                if old_path and Path(old_path).is_file():
                    _purge_superseded_download(old_path, str(older_id),
                        "Video lama hanya dapat diganti setelah fingerprint konten mengonfirmasi revisi dengan keyakinan tinggi.")
                older["download_status"] = "superseded_same_node_date_hour"
                older["superseded_by_video_id"] = str(winner_id)
                older["download_message"] = f"Video lama dipertahankan; revisi terbaru {winner_id} dipakai untuk simpul, tanggal, dan jam yang sama."

        if download_enabled:
            for previous in existing.values():
                if previous.get("legacy_history_only") or previous.get("source_id") != source_id or not previous.get("video_id"):
                    continue
                if previous.get("download_status") in {"downloaded", "already_in_download_archive",
                                                         "live_in_progress_waiting_archive", "upcoming_waiting_start"}:
                    continue
                if previous.get("video_id") in archive_ids:
                    continue
                key = (source_id, str(previous["video_id"]))
                queue_by_key.setdefault(key, {**previous, "queued_at": previous.get("queued_at") or _now(),
                                               "attempts": int(previous.get("attempts", 0)),
                                               "next_attempt_at": previous.get("next_attempt_at") or _now(),
                                               "queue_status": "queued"})

        for item in result.get("items", []):
            vid = str(item.get("video_id") or "")
            if not vid:
                continue
            item["source_id"] = source_id
            item["source_label"] = source.get("label") or source.get("source_url")
            item["source_title_raw"] = str(item.get("source_title_raw") or item.get("title") or "")
            _apply_canonical_youtube_identity(item, source)
            item["metadata_screening"] = _youtube_metadata_screening(item, source)
            item["metadata_screening_status"] = item["metadata_screening"].get("status")
            # Crucial: compute title identity/fast eligibility before choosing
            # pending_identity_review vs queued. Previously this field could be
            # absent on fresh discovery rows, causing accepted titles to be
            # parked in the review queue and never reaching the downloader.
            _prepare_youtube_intake_eligibility(item, source)
            if item["metadata_screening"].get("monitoring_recognition"):
                item["monitoring_metadata"]["source_screening_recognition"] = item["metadata_screening"].get("monitoring_recognition")
            item["possible_duplicate_matches"] = possible_duplicate_map.get(vid, [])
            item["duplicate_review_status"] = "possible_duplicate_review" if item["possible_duplicate_matches"] else "no_candidate_match"
            old = existing.get(vid, {})
            prior_pending = pending_by_id.get(vid, {})
            prior_source_ids = [str(x) for x in (old.get("source_ids") or []) if x]
            if old.get("source_id"):
                prior_source_ids.append(str(old.get("source_id")))
            source_ids = list(dict.fromkeys(prior_source_ids + [source_id]))
            item["source_ids"] = source_ids[-50:]
            source_history = list(old.get("source_history") or [])
            if not any(str(x.get("source_id")) == source_id for x in source_history if isinstance(x, dict)):
                source_history.append({"source_id": source_id, "scope": source.get("scope"),
                                       "label": source.get("label"), "first_seen_at": _now()})
            item["source_history"] = source_history[-100:]
            old_report_history = list(old.get("report_metadata_history") or [])
            new_report_history = list(source.get("report_metadata_history") or [])
            merged_report_history = old_report_history + [x for x in new_report_history if isinstance(x, dict)]
            fingerprints = set()
            unique_report_history = []
            for history_item in merged_report_history:
                fingerprint = json.dumps(history_item, ensure_ascii=False, sort_keys=True, default=str)
                if fingerprint not in fingerprints:
                    fingerprints.add(fingerprint); unique_report_history.append(history_item)
            if unique_report_history:
                item["report_metadata_history"] = unique_report_history[-100:]
            for key in ("downloaded_path", "downloaded_bytes", "download_status", "download_message", "processed_at",
                        "report_metadata", "report_date", "report_time", "report_timezone"):
                if old.get(key):
                    item[key] = old[key]
            duplicate_winner = duplicate_map.get(vid)
            if duplicate_winner:
                item["superseded_by_video_id"] = duplicate_winner
                prior_file_exists = bool(item.get("downloaded_path") and Path(item["downloaded_path"]).is_file())
                if prior_file_exists:
                    _purge_superseded_download(item.get("downloaded_path"), vid,
                        "Video lama hanya dapat diganti setelah fingerprint konten mengonfirmasi revisi dengan keyakinan tinggi.")
                item["download_status"] = "superseded_same_node_date_hour"
                item["download_message"] = f"Video lama dipertahankan; video terbaru {duplicate_winner} menjadi versi aktif."
                queue_by_key.pop((source_id, vid), None)
                existing[vid] = item
                continue
            if (not item.get("downloaded_path") and prior_pending.get("downloaded_path")
                    and Path(str(prior_pending.get("downloaded_path"))).is_file()):
                item["downloaded_path"] = prior_pending.get("downloaded_path")
                item["downloaded_bytes"] = int(prior_pending.get("downloaded_bytes") or 0)
            if old.get("download_status") == "rejected_by_ai" or prior_pending.get("status") == "rejected_by_ai":
                item["download_status"] = "queued_for_download"
                item["download_message"] = "Status penolakan visual versi lama tidak digunakan; penapisan metadata ringan dijalankan, analisis visual dilakukan di Trimmer."
            elif item.get("is_live_now") or item.get("is_upcoming"):
                item["download_status"] = "live_in_progress_waiting_archive" if item.get("is_live_now") else "upcoming_waiting_start"
                item["download_message"] = (
                    "Live masih berlangsung; worker akan mencoba lagi setelah siaran selesai dan arsip publik tersedia."
                    if item.get("is_live_now") else
                    "Siaran terjadwal belum dimulai; worker menunggu siaran selesai dan arsip publik tersedia."
                )
                waiting_live += 1
                queue_by_key.pop((source_id, vid), None)
            elif old.get("download_status") == "deleted_by_user":
                item["download_status"] = "deleted_by_user"
                item["file_deleted"] = True
                item["downloaded_path"] = None
                item["download_message"] = "File dihapus permanen oleh pengguna; tidak akan diunduh ulang otomatis."
                queue_by_key.pop((source_id, vid), None)
            elif download_enabled:
                if not bool((item.get("analysis_eligibility") or {}).get("eligible")):
                    item["download_status"] = "pending_identity_review"
                    item["download_message"] = "Video tetap di antrean identifikasi. Unduhan hanya berjalan setelah judul, metadata, LLM lokal atau visual memberikan bukti positif."
                    key = (source_id, vid)
                    queue_item = queue_by_key.get(key) or {**item, "source_id": source_id, "queued_at": _now(), "attempts": 0}
                    queue_item.update(item)
                    queue_item["queue_status"] = "pending_identity_review"
                    queue_item["next_attempt_at"] = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
                    queue_by_key[key] = queue_item
                elif vid in archive_ids:
                    item["download_status"] = "already_in_download_archive"
                    queue_by_key.pop((source_id, vid), None)
                elif (old.get("download_status") == "pending_download_preflight"
                      and item.get("downloaded_path") and Path(item["downloaded_path"]).is_file()):
                    item["download_status"] = "pending_download_preflight"
                    key = (source_id, vid)
                    queue_by_key.setdefault(key, {**item, "queued_at": old.get("queued_at") or _now(),
                        "attempts": int(old.get("attempts", 0)),
                        "next_attempt_at": old.get("next_attempt_at") or _now(),
                        "queue_status": "title_metadata_retry"})
                elif item.get("downloaded_path") and Path(item["downloaded_path"]).is_file():
                    item["download_status"] = "downloaded"
                    queue_by_key.pop((source_id, vid), None)
                elif prior_pending.get("downloaded_path") and Path(prior_pending["downloaded_path"]).is_file():
                    item["download_status"] = "pending_download_preflight"
                    item["downloaded_path"] = prior_pending["downloaded_path"]
                    key = (source_id, vid)
                    queue_by_key.setdefault(key, {**item, "queued_at": _now(), "attempts": 0,
                        "next_attempt_at": _now(), "queue_status": "visual_screen_retry"})
                elif prior_pending.get("status") == "downloaded_ready_for_trimmer":
                    item["download_status"] = "downloaded"
                    item["downloaded_path"] = prior_pending.get("downloaded_path", item.get("downloaded_path", ""))
                    queue_by_key.pop((source_id, vid), None)
                else:
                    key = (source_id, vid)
                    queue_item = queue_by_key.get(key)
                    if not queue_item:
                        queue_item = {**item, "source_id": source_id, "queued_at": _now(),
                                      "attempts": 0, "next_attempt_at": _now(), "queue_status": "queued"}
                    else:
                        # Refresh title/date/URL while retaining retry bookkeeping.
                        queue_item.update({k: v for k, v in item.items() if v not in (None, "")})
                    # A once-pending item may now meet the 85% title identity
                    # threshold. Re-activate it immediately, not at the next poll.
                    _reactivate_accepted_youtube_queue_item(queue_item, item)
                    queue_by_key[key] = queue_item
                    item["download_status"] = "queued_for_download"
                    item["download_message"] = "Identitas simpul memenuhi ambang 85%; langsung masuk antrean unduhan. Analisis lalu lintas berjalan terpisah setelah file tersedia."
            elif source.get("auto_download_authorized_media") and source.get("rights_confirmed") and source.get("media_url_template"):
                # Approved institutional media mirror path uses the same title-only gate.
                existing_mirror_path = item.get("downloaded_path")
                already = bool(existing_mirror_path and Path(existing_mirror_path).is_file())
                if already:
                    media = {"status": "downloaded", "downloaded_path": existing_mirror_path,
                             "downloaded_bytes": Path(existing_mirror_path).stat().st_size,
                             "message": "Memvalidasi ulang file mirror yang ditahan; tidak mengunduh ulang."}
                else:
                    try:
                        media_url = source["media_url_template"].replace("{video_id}", vid).replace("{published_date}", (item.get("published_at") or "")[:10])
                        parsed = urllib.parse.urlparse(media_url)
                        inst = {"endpoint_url": f"https://{parsed.hostname}", "trusted_media_hosts": source.get("trusted_media_hosts", []),
                                "media_max_mb": source.get("media_max_mb", 20480), "allow_private_network": False, "auth_type": "none"}
                        mirror_event = _youtube_event_fields(item, source)
                        row = {"video_url": media_url, "date": mirror_event["date"] or (item.get("published_at") or "")[:10],
                               "location": mirror_event["location"], "time": mirror_event["time"],
                               "traffic": mirror_event["traffic"],
                               "filename_base": _youtube_download_base_name(item, source)}
                        media = _download_authorized_media(row, inst)
                    except HTTPException as exc:
                        media = {"status": "failed", "message": str(exc.detail)[:400]}
                item["download_status"] = media.get("status")
                item["download_message"] = media.get("message")
                if media.get("status") == "downloaded":
                    item["downloaded_path"] = media.get("downloaded_path")
                    item["downloaded_bytes"] = media.get("downloaded_bytes")
                    item["media_status"] = "downloaded_from_authorized_mirror"
                    visual = _screen_downloaded_video(item, source, media.get("downloaded_path"))
                    item["download_postflight_screening"] = visual
                    if _visual_result_accepted(visual):
                        item["download_status"] = "downloaded"
                        _register_youtube_download(media.get("downloaded_path"), item, source, "authorized_mirror")
                        event = _youtube_event_fields(item, source)
                        pending_by_id[vid] = {**item, "status": "downloaded_ready_for_trimmer",
                            "source": "youtube_authorized_mirror", "location": event["location"],
                            "date": event["date"], "time": event["time"], "traffic": event["traffic"],
                            "name_source": event["name_source"], "original_youtube_title": event["original_youtube_title"],
                            "auto_process": bool(source.get("auto_process", True)),
                            "metadata_screening": item.get("metadata_screening"),
                            "standard_filename": item.get("standard_filename"), "download_postflight_screening": visual,
                            "analysis_pipeline": {"status": "awaiting_ai_analysis_discovery", "queue": "ai_analysis_queue"},
                            "source_id": source_id, "received_at": _now()}
                        item["download_status"] = "downloaded"
                    elif (visual.get("status") == "irrelevant"
                          and visual.get("visual_scan_performed") is True
                          and float(visual.get("confidence") or visual.get("mean_vehicle_confidence") or 0) >= 0.90):
                        item["downloaded_path"] = None
                        item["downloaded_bytes"] = 0
                        item["download_status"] = "rejected_by_visual_identity"
                        item["download_message"] = visual.get("reason") or "Identifikasi visual menolak konten dengan confidence minimal 90%."
                        rejected_current_source_ids.add(str(vid))
                        _remove_rejected_youtube_video(existing, pending_by_id, queue_by_key, source_id, vid,
                            item, "Video mirror ditolak oleh identifikasi visual berkeyakinan tinggi.")
                        processed_queue_keys.add((source_id, str(vid)))
                        continue
                    else:
                        item["download_status"] = "pending_download_preflight"
                        item["download_message"] = "File mirror ditahan di area sementara; validasi AI akan dicoba kembali pada pemantauan berikutnya. Belum masuk histori/pustaka."
                        pending_by_id[vid] = {**item, "status": "pending_download_preflight",
                            "source": "youtube_authorized_mirror", "source_id": source_id,
                            "download_postflight_screening": visual, "received_at": _now()}
                else:
                    failed_downloads += 1
            elif bool(source.get("auto_download_youtube")) and not bool(source.get("rights_confirmed")):
                # Queue intent is durable and visible even before permission is confirmed.
                # Actual media transfer remains gated until the owner confirms rights.
                key = (source_id, vid)
                queue_item = queue_by_key.get(key) or {**item, "source_id": source_id,
                    "queued_at": _now(), "attempts": 0}
                queue_item.update({k: v for k, v in item.items() if v not in (None, "")})
                queue_item.update({"queue_status": "awaiting_rights_confirmation",
                                   "next_attempt_at": None,
                                   "last_error": None})
                queue_by_key[key] = queue_item
                item["download_status"] = "awaiting_rights_confirmation"
                item["download_message"] = "Kandidat tersimpan di antrean; konfirmasi hak/izin diperlukan sebelum transfer media."
            else:
                item["download_status"] = item.get("download_status") or "awaiting_rights_confirmation"
            existing[vid] = item

        # Persist a complete metadata inventory before the optional download queue is drained.
        # This is intentionally written before the queue drain, so the source manager can
        # browse channel / playlist / Streams history while download checks are running.
        if not skip_discovery:
            source["metadata_status"] = "ready" if result.get("items") else ("ready" if result.get("page_has_more") else "empty")
            source["metadata_retry_count"] = 0
            source["metadata_next_retry_at"] = None
            source["metadata_error"] = None
            source["metadata_scanned"] = int(result.get("scanned") or 0)
            source["metadata_found"] = int(result.get("found") or len(result.get("items", [])))
            source["metadata_engine"] = result.get("discovery_engine")
            source["metadata_warnings"] = list(result.get("warnings") or [])[:30]
            if source.get("scope") in {"streams", "playlist"} and not source.get("metadata_backfill_complete"):
                # Progress is counted in source-index positions, not only valid
                # video IDs: unavailable/deleted slots still advance the cursor.
                positions_this_cycle = max(0, int(result.get("page_entries_seen") or 0))
                scanned_this_cycle = max(0, int(result.get("scanned") or 0))
                if result.get("pagination_supported"):
                    source["metadata_backfill_blocked"] = False
                    next_index = max(1, int(result.get("next_start_index") or (
                        int(source.get("metadata_backfill_next_index") or 1) + int(result.get("page_entries_seen") or scanned_this_cycle))))
                    source["metadata_backfill_scanned_total"] = max(0, int(source.get("metadata_backfill_scanned_total") or 0)) + positions_this_cycle
                    source["metadata_backfill_cycle"] = max(0, int(source.get("metadata_backfill_cycle") or 0)) + 1
                    if result.get("page_has_more"):
                        source["metadata_backfill_next_index"] = next_index
                        source["metadata_backfill_complete"] = False
                        source["metadata_history_complete"] = False
                        source["metadata_stage"] = (
                            f"Backfill bertahap: {int(source['metadata_backfill_scanned_total']):,} entri diperiksa · "
                            f"batch 100 · halaman berikutnya mulai #{next_index:,} · siklus berikutnya ≥10 menit"
                        )
                    else:
                        source["metadata_backfill_next_index"] = next_index
                        source["metadata_backfill_complete"] = True
                        source["metadata_history_complete"] = True
                        source["metadata_stage"] = (
                            f"Indeks histori publik selesai ditelusuri · {int(source['metadata_backfill_scanned_total']):,} "
                            "entri diperiksa · pemantauan video terbaru berlanjut tiap ≥10 menit"
                        )
                else:
                    source["metadata_backfill_complete"] = False
                    source["metadata_history_complete"] = False
                    source["metadata_backfill_blocked"] = True
                    source["metadata_stage"] = (
                        "Konektor metadata belum mengonfirmasi dukungan halaman berikutnya; cursor dipertahankan "
                        "agar tidak melompati histori. Periksa yt-dlp / InnerTube / status sumber."
                    )
            else:
                source["metadata_history_complete"] = bool(result.get("history_complete", result.get("all_results")))
                source["metadata_stage"] = (
                    "Pemantauan terbaru inkremental · batch 100 setiap ≥10 menit; histori tersimpan dipertahankan"
                )
            source["metadata_full_backfill"] = False
            source["metadata_full_backfill_explicit"] = False
            source["metadata_updated_at"] = _now()
            source["last_checked_at"] = source["metadata_updated_at"]
            source["last_success_at"] = source["metadata_updated_at"]
            source["last_error"] = None
            source["last_result"] = {"scanned": source["metadata_scanned"], "found": source["metadata_found"],
                                      "discovery_engine": source["metadata_engine"], "warnings": source["metadata_warnings"],
                                      "metadata_only_snapshot": True}
        if not skip_discovery and source.get("scope") in {"channel", "streams", "playlist"}:
            existing_known = [str(value) for value in (source.get("known_video_ids") or []) if value]
            discovered_ids = [str(value) for value in (result.get("scanned_video_ids") or []) if value]
            # The capped recent-ID set is only an incremental front-page cache;
            # the complete historical inventory and durable page cursor are not capped.
            source["known_video_ids"] = list(dict.fromkeys(existing_known + discovered_ids))[-50000:]
        # Persist matched source metadata BEFORE any download can block, time out,
        # or fail. This is the durable point at which an accepted video becomes
        # visible in Manajemen Sumber and remains visible while later stages run.
        if not skip_discovery:
            source["metadata_inventory_persisted_at"] = _now()
            source["metadata_inventory_persisted_count"] = len(result.get("items", []))
            _persist_youtube_metadata_snapshot(cfg, yt, source, existing, pending_by_id, queue_by_key)
            if result.get("items"):
                try:
                    from ..services.monitoring_refresh import notify_monitoring_change
                    discovered_dates=[]
                    for discovered in result.get("items", []):
                        if not isinstance(discovered,dict):
                            continue
                        event_fields=_youtube_event_fields(discovered,source)
                        if event_fields.get("date"):
                            discovered_dates.append(event_fields["date"])
                    notify_monitoring_change(discovered_dates or None, source='youtube_discovery')
                except Exception:
                    log.debug("Invalidasi monitoring YouTube ditunda; inventaris tetap tersimpan.", exc_info=True)

        # Recheck old identity-pending rows on every cycle. This lets a newly
        # corrected alias/master rule reactivate candidates even when incremental
        # discovery does not return their IDs again. This step is text-only and
        # never waits for traffic/visual/LLM analysis.
        identity_queue_reactivated = _reactivate_pending_youtube_identity_queue(
            queue_by_key, source_id, source)
        # Drain the persistent queue on every due cycle, including cycles where
        # incremental discovery reports no new IDs. Retryable failures back off.
        # Candidates still pending after the cheap recheck remain outside the drain
        # and cannot consume a downloader slot ahead of eligible videos.
        from ..services import multipc
        assignment_epoch=multipc.configuration().get("epoch","independent")
        for key,queued in queue_by_key.items():
            if key[0]==source_id and queued.get("queue_status")=="assigned_elsewhere" and queued.get("assignment_epoch")!=assignment_epoch:
                event=_youtube_event_fields(existing.get(key[1],queued),source)
                if event.get("location") and multipc.allows(event["location"]):
                    queued.update(queue_status="queued",next_attempt_at=None,assignment_epoch=assignment_epoch)
        queue_candidates = [
            row for key, row in queue_by_key.items()
            if key[0] == source_id
            and str(row.get("queue_status") or "queued") not in {
                "pending_identity_review", "awaiting_rights_confirmation",
                "blocked_permanent", "downloaded", "assigned_elsewhere",
            }
        ]
        # Critical nodes first; within each tier, historical event time advances
        # oldest-to-newest. This avoids repeatedly draining the newest front-page
        # videos while older history remains queued behind them.
        try:
            from ..services.monitoring_dashboard import config as monitoring_config
            queue_priority_cfg = monitoring_config()
        except Exception:
            queue_priority_cfg = {'nodes': [], 'priority': [], 'critical': [], 'aliases': {}}
        queue_candidates.sort(key=lambda row: _youtube_queue_order_key(row, source, queue_priority_cfg))
        now_dt = datetime.now(timezone.utc)
        processed_queue_keys: set[tuple[str, str]] = set()
        if download_enabled:
            for queued in queue_candidates:
                key = (source_id, str(queued.get("video_id") or ""))
                if not key[1]:
                    processed_queue_keys.add(key); continue
                try:
                    due_at = datetime.fromisoformat(str(queued.get("next_attempt_at") or "").replace("Z", "+00:00"))
                    if due_at.tzinfo is None:
                        due_at = due_at.replace(tzinfo=timezone.utc)
                except (ValueError, TypeError):
                    due_at = now_dt
                row = existing.get(key[1], queued)
                if due_at > now_dt or considered >= max_downloads:
                    if queued.get("queue_status") == "pending_identity_review":
                        row["download_status"] = "pending_identity_review"
                        row["download_message"] = row.get("download_message") or "Menunggu pemeriksaan bukti identitas berikutnya."
                    else:
                        row["download_status"] = "queued_for_next_cycle"
                        row["download_message"] = f"Antrean unduhan tersimpan; maksimum {max_downloads} video per siklus."
                    existing[key[1]] = row
                    continue
                if key[1] in archive_ids:
                    row["download_status"] = "already_in_download_archive"
                    existing[key[1]] = row
                    processed_queue_keys.add(key)
                    continue
                if row.get("is_live_now") or row.get("is_upcoming"):
                    row["download_status"] = "live_in_progress_waiting_archive" if row.get("is_live_now") else "upcoming_waiting_start"
                    existing[key[1]] = row
                    processed_queue_keys.add(key)
                    continue
                row["source_title_raw"] = str(row.get("source_title_raw") or row.get("title") or "")
                # FAST PATH: scan raw title/description for configured keywords only.
                # Do not parse/normalize the full title or run fuzzy/LLM/visual checks here.
                fast_screening = _youtube_fast_keyword_screening(row, source)
                row["fast_keyword_screening"] = fast_screening
                if fast_screening.get("eligible"):
                    screening = {
                        "status": "title_drone_match", "pipeline_eligible": True,
                        "title_drone_match": True, "metadata_drone_match": False,
                        "metadata_drone_keywords_hit": [], "title_gate": {},
                        "name_match": {"matched": False, "skipped": True},
                        "monitoring_recognition": {}, "video_content_analyzed": False,
                        "fast_keyword_screening": fast_screening,
                        "pipeline_reason": fast_screening.get("reason"),
                    }
                    node_accepted = bool(fast_screening.get("node_identity_accepted"))
                    identity_detail = {
                        "eligible": True,
                        "basis": "node_identity_85_percent" if node_accepted else "drone_keyword_match",
                        "accepted_by_title": bool(node_accepted or fast_screening.get("matched_keywords")),
                        "accepted_by_node_identity": node_accepted,
                        "accepted_by_metadata": False, "accepted_by_visual": False,
                        "node_name": fast_screening.get("node_name"),
                        "node_identity_confidence": fast_screening.get("node_identity_confidence"),
                        "node_identity_threshold": fast_screening.get("node_identity_threshold", 0.85),
                        "reason": fast_screening.get("reason"),
                        "matched_keywords": fast_screening.get("matched_keywords", []),
                        "traffic_analysis_required_before_download": False,
                    }
                    eligible_now = True
                else:
                    screening = {"status": "pending_identity_evidence",
                                 "pipeline_eligible": False, "title_gate": {},
                                 "fast_keyword_screening": fast_screening,
                                 "pipeline_reason": fast_screening.get("reason")}
                    identity_detail = {"eligible": False, "basis": "awaiting_identity_evidence",
                                       "reason": fast_screening.get("reason")}
                    eligible_now = False
                row["metadata_screening"] = screening
                row["metadata_screening_status"] = screening.get("status")
                canonical_event = {}
                if not eligible_now:
                    # Do not launch a per-video visual/LLM check from the downloader
                    # drain. This candidate remains pending for the separate identity
                    # review path; the next eligible video can start immediately.
                    row["analysis_eligibility"] = {"eligible": False, **identity_detail}
                    row["download_status"] = "pending_identity_review"
                    row["download_message"] = (
                        "Menunggu pemeriksaan identitas terpisah; tidak menahan unduhan "
                        "video lain yang sudah memenuhi syarat."
                    )
                    queued["queue_status"] = "pending_identity_review"
                    queued["next_attempt_at"] = None
                    queued["identity_review_deferred"] = True
                    existing[key[1]] = row
                    queue_by_key[key] = queued
                    continue
                row["analysis_eligibility"] = {"eligible": True, **identity_detail}
                row["metadata_screening"] = screening
                from ..services import multipc
                if multipc.configuration()["mode"]!="independent" and not multipc.allows(_youtube_event_fields(row,source).get("location")):
                    forwarded=multipc.offer(row.get("video_id"),_youtube_event_fields(row,source),source.get("rights_confirmed") is True)
                    row["download_status"]="assigned_elsewhere"
                    row["download_message"]="Multi-PC: diteruskan ke pemilik; menunggu tanda terima." if forwarded else "Multi-PC: lokasi dimiliki PC lain; metadata dipertahankan."
                    queued["queue_status"]="assigned_elsewhere"
                    queued["assignment_epoch"]=multipc.configuration().get("epoch","independent")
                    queued["next_attempt_at"]=None
                    existing[key[1]]=row; queue_by_key[key]=queued
                    continue
                existing_media_path = row.get("downloaded_path") or queued.get("downloaded_path")
                existing_media_path = Path(existing_media_path) if existing_media_path else None
                reused_download = bool(existing_media_path and existing_media_path.is_file())
                if not reused_download:
                    # A positive title/name or independent metadata match is
                    # sufficient. Do not run a content scan for already accepted media.
                    row["download_preflight_screening"] = {
                        "status": "metadata_accepted", "accepted_by_title": bool(identity_detail.get("accepted_by_title")),
                        "accepted_by_metadata": bool(identity_detail.get("accepted_by_metadata")),
                        "accepted_by_visual": bool(identity_detail.get("accepted_by_visual")),
                        "preflight_only": True, "visual_scan_performed": False,
                        "process_id": "normalized_name_or_metadata_gate",
                        "process_label": "Identitas simpul/nama atau metadata diterima",
                        "node_name": identity_detail.get("node_name"),
                        "node_identity_confidence": identity_detail.get("node_identity_confidence"),
                        "node_identity_threshold": identity_detail.get("node_identity_threshold", 0.85),
                        "traffic_analysis_required_before_download": False,
                        "reason": identity_detail.get("reason") or "Identitas sumber cocok; unduhan dapat dilanjutkan.",
                        "checked_at": _now(),
                    }
                    row["download_preflight_status"] = "metadata_accepted"
                    row["download_preflight_at"] = _now()
                if reused_download:
                    media = {"status": "downloaded", "path": str(existing_media_path),
                             "bytes": existing_media_path.stat().st_size, "message": "Memvalidasi file yang sudah diunduh; tidak mengunduh ulang."}
                else:
                    row["download_status"] = "preparing_download"
                    row["download_message"] = "Menyiapkan URL media dan memeriksa stream YouTube; progres byte dimulai setelah transfer benar-benar berjalan."
                    # Compatibility contract: active queue rows expose "queue_status": "downloading";
                    # the detailed sub-stage below distinguishes stream preparation from byte transfer.
                    queued["queue_status"] = "downloading"
                    queued["download_message"] = row["download_message"]
                    queue_by_key[key] = queued
                    _update_youtube_queue_state(source_id, key[1], {
                        "queue_status": "preparing_download", "download_stage": "Resolving media metadata/stream",
                        "download_message": row["download_message"], "progress_percent": None,
                        "downloaded_bytes": 0, "total_bytes": None,
                    })
                    last_progress_write = [0.0]
                    def _on_download_progress(progress):
                        now_mono = time.monotonic()
                        if now_mono - last_progress_write[0] < 1.0 and progress.percent not in (0, 100):
                            return
                        last_progress_write[0] = now_mono
                        is_transfer = str(progress.stage or "") == "downloading" and int(progress.downloaded_bytes or 0) > 0
                        stage = str(progress.stage or "preparing_stream")
                        if stage == "preparing_stream" or not is_transfer:
                            queue_status = "preparing_download"
                            message = "Mengidentifikasi format dan menyiapkan koneksi stream; byte media belum diterima."
                        elif stage == "processing":
                            queue_status = "processing_download"
                            message = "Transfer selesai; sedang menggabungkan/memproses stream media."
                        else:
                            queue_status = "downloading"
                            message = "Byte media sudah diterima; transfer aktif."
                        _update_youtube_queue_state(source_id, key[1], {
                            "queue_status": queue_status, "download_stage": stage,
                            "download_message": message,
                            "progress_percent": float(progress.percent) if progress.percent is not None else None,
                            "downloaded_bytes": int(progress.downloaded_bytes or 0),
                            "total_bytes": int(progress.total_bytes) if progress.total_bytes else None,
                            "speed": float(progress.speed) if progress.speed else None,
                            "eta": float(progress.eta) if progress.eta else None,
                        })
                    media = _download_youtube_authorized(row, source, _on_download_progress)
                if media.get("status") == "rate_limited":
                    retry_after = max(60, min(3600, int(media.get("retry_after_seconds") or 600)))
                    retry_at = now_dt + timedelta(seconds=retry_after)
                    retry_at_iso = retry_at.isoformat(timespec="seconds")
                    retry_message = media.get("message", "Batas unduhan per jam tercapai.")
                    # The cap is global across all source rows. Defer every pending
                    # download in the shared queue to the next slot, not just the
                    # first row, so the 30-second monitor does not repeatedly call
                    # yt-dlp for each remaining item while the hourly cap is full.
                    pending_queue_states = {"queued", "queued_for_download", "queued_for_next_cycle", "retry_wait",
                                             "download_preflight_retry", "download_postflight_retry", "visual_screen_retry"}
                    for other_key, other_queue in queue_by_key.items():
                        if str(other_queue.get("queue_status") or "queued") not in pending_queue_states:
                            continue
                        old_due_raw = other_queue.get("next_attempt_at")
                        try:
                            old_due = datetime.fromisoformat(str(old_due_raw).replace("Z", "+00:00")) if old_due_raw else retry_at
                            if old_due.tzinfo is None:
                                old_due = old_due.replace(tzinfo=timezone.utc)
                        except (TypeError, ValueError):
                            old_due = retry_at
                        other_queue["queue_status"] = "retry_wait"
                        other_queue["next_attempt_at"] = max(old_due, retry_at).isoformat(timespec="seconds")
                        other_queue["last_error"] = retry_message
                    queued = queue_by_key.get(key, queued)
                    row["download_status"] = "queued_for_next_cycle"
                    row["download_message"] = retry_message
                    existing[key[1]] = row
                    break
                considered += 1
                row["download_status"] = media.get("status") or "failed"
                row["download_message"] = media.get("message", "")
                if media.get("status") == "already_archived":
                    row["download_status"] = "already_in_download_archive"
                    processed_queue_keys.add(key)
                elif media.get("status") == "downloaded":
                    row["downloaded_path"] = media["path"]
                    row["downloaded_bytes"] = int(media.get("bytes") or Path(media["path"]).stat().st_size)
                    row["media_status"] = "downloaded_authorized_youtube_source"
                    if not reused_download:
                        downloaded += 1
                    metadata_validation = (row.get("download_preflight_screening")
                                            if _visual_result_accepted(row.get("download_preflight_screening"))
                                            else ({
                                                "status": "metadata_accepted",
                                                "accepted_by_title": True,
                                                "accepted_by_metadata": False,
                                                "visual_scan_performed": False,
                                                "process_id": "fast_keyword_postflight",
                                                "process_label": "Validasi penerimaan kata kunci cepat",
                                                "reason": "Unduhan dipertahankan berdasarkan kecocokan kata kunci awal; analisis mendalam berjalan terpisah.",
                                                "checked_at": _now(),
                                            } if (row.get("fast_keyword_screening") or {}).get("eligible")
                                              else _screen_downloaded_video(row, source, media["path"])))
                    row["download_postflight_screening"] = {
                        **metadata_validation, "process_id": "download_postflight_metadata",
                        "visual_scan_performed": False,
                    }
                    if _visual_result_accepted(metadata_validation):
                        row["download_status"] = "downloaded"
                        _append_youtube_decision(key[1], "downloaded", "File selesai diunduh dan lolos validasi stream.",
                                                 source_id=source_id, title=str(row.get("title") or ""),
                                                 path=str(media.get("path") or ""))
                        # Retain the actual evidence basis (title / metadata / LLM / visual).
                        row["analysis_eligibility"] = {"eligible": True, **identity_detail}
                        event = _youtube_event_fields(row, source)
                        pending_by_id[key[1]] = {**row, "status": "downloaded_ready_for_trimmer",
                            "source": "youtube_authorized_ytdlp", "location": event["location"],
                            "date": event["date"], "time": event["time"], "traffic": event["traffic"],
                            "name_source": event["name_source"],
                            "original_youtube_title": event["original_youtube_title"],
                            "auto_process": bool(source.get("auto_process", True)),
                            "metadata_screening": row.get("metadata_screening") or _youtube_metadata_screening(row, source),
                            "download_preflight_screening": row.get("download_preflight_screening"),
                            "download_postflight_screening": row.get("download_postflight_screening"),
                            "analysis_pipeline": {"status": "awaiting_ai_analysis_discovery", "queue": "ai_analysis_queue"},
                            "received_at": _now()}
                        registered_origin = "authorized_mirror" if row.get("media_status") == "downloaded_from_authorized_mirror" else "yt_dlp"
                        _register_youtube_download(media["path"], row, source, registered_origin)
                        archive_ids.add(key[1])
                        processed_queue_keys.add(key)
                    else:
                        # A post-download metadata/model outage is not a negative
                        # identity decision. Preserve the downloaded asset and keep
                        # the queue pending; permanent deletion is reserved for an
                        # explicit visual rejection with >=0.90 confidence.
                        visual_result = row.get("identification_visual_screening") if isinstance(row.get("identification_visual_screening"), dict) else {}
                        visual_confidence = float(visual_result.get("confidence") or visual_result.get("mean_vehicle_confidence") or 0.0)
                        confidently_irrelevant = (visual_result.get("status") == "irrelevant"
                                                   and visual_confidence >= 0.90
                                                   and visual_result.get("visual_scan_performed") is True)
                        if confidently_irrelevant:
                            row["download_status"] = "rejected_by_visual_identity"
                            row["download_message"] = visual_result.get("reason") or "Bukti visual tidak relevan dengan confidence minimal 90%."
                            _purge_superseded_download(media["path"], key[1],
                                "File dikeluarkan karena identifikasi visual negatif berkeyakinan minimal 90%.")
                            rejected_current_source_ids.add(str(key[1]))
                            _remove_rejected_youtube_video(existing, pending_by_id, queue_by_key, source_id, key[1],
                                row, "Video ditolak setelah hasil visual negatif berkeyakinan tinggi.")
                            processed_queue_keys.add(key)
                        else:
                            row["download_status"] = "downloaded_pending_identity_review"
                            row["download_message"] = (metadata_validation.get("reason")
                                or "Postflight belum dapat mengulang pemeriksaan identitas; file dipertahankan dan menunggu retry.")
                            queued["queue_status"] = "pending_identity_review"
                            queued["attempts"] = int(queued.get("attempts", 0)) + 1
                            queued["next_attempt_at"] = (now_dt + timedelta(minutes=10)).isoformat(timespec="seconds")
                            queued["downloaded_path"] = str(media.get("path") or "")
                            queued["downloaded_bytes"] = int(media.get("bytes") or 0)
                            queue_by_key[key] = queued
                            row["identity_review_pending"] = True
                            row["identity_review_retry_at"] = queued["next_attempt_at"]
                            processed_queue_keys.discard(key)
                else:
                    failed_downloads += 1
                    attempts = int(queued.get("attempts", 0)) + 1
                    error_text = str(row.get("download_message") or media.get("message") or "Unduhan gagal.")
                    permanent_markers = ("private video", "members-only", "members only", "age-restricted", "age restricted",
                        "video unavailable", "video is unavailable", "copyright blocked", "login required",
                        "not available in your country", "izin unduh", "rights confirmation")
                    permanent = any(marker in error_text.casefold() for marker in permanent_markers) or media.get("permanent") is True
                    # Bot verification/HTTP 429 must cool down, not become permanently blocked
                    # and not be retried every monitor cycle. Honor an explicit cooldown from yt-dlp.
                    retry_after_seconds = int(media.get("retry_after_seconds") or 0)
                    bot_or_rate_limited = retry_after_seconds > 0 or any(marker in error_text.casefold() for marker in
                        ("anti-bot", "verifikasi anti-bot", "unusual traffic", "not a bot", "http 429", "terlalu banyak permintaan"))
                    if bot_or_rate_limited:
                        permanent = False
                    backoff_minutes = min(1440, max(5, (retry_after_seconds + 59) // 60,
                                                       5 * (2 ** min(attempts - 1, 8))))
                    if not permanent:
                        queued["attempts"] = attempts
                        queued["next_attempt_at"] = (now_dt + timedelta(minutes=backoff_minutes)).isoformat(timespec="seconds")
                        queued["queue_status"] = "retry_wait"
                        queued["last_error"] = error_text[:500]
                        _update_youtube_queue_state(source_id, key[1], {
                            "queue_status": "retry_wait", "last_error": error_text[:500],
                            "next_attempt_at": queued["next_attempt_at"], "progress_percent": None,
                        })
                        row["download_status"] = "queued_retry"
                        row["download_message"] = f"Percobaan {attempts} gagal; sistem mencoba lagi otomatis dalam {backoff_minutes} menit. {error_text}"
                    else:
                        queued["attempts"] = attempts
                        queued["queue_status"] = "blocked_permanent"
                        queued["last_error"] = error_text[:500]
                        _append_youtube_decision(key[1], "failed", error_text, source_id=source_id,
                                                 title=str(row.get("title") or ""))
                        _update_youtube_queue_state(source_id, key[1], {
                            "queue_status": "blocked_permanent", "last_error": error_text[:500],
                            "next_attempt_at": None, "progress_percent": None,
                        })
                        queued["next_attempt_at"] = None
                        row["download_status"] = "blocked_permanent"
                        row["download_message"] = f"Retry otomatis dihentikan karena sumber membatasi akses atau memerlukan login/izin: {error_text}"
                        processed_queue_keys.add(key)
                    try:
                        from ..services import alert_service
                        alert_service.push_alert("youtube_download_failed", "Unduhan YouTube gagal",
                            f"Sumber: {source.get('label') or source.get('source_url')} · Video: {row.get('title') or key[1]} · {error_text}",
                            dedupe_key=f"youtube-download:{source_id}:{key[1]}",
                            metadata={"source_id": source_id, "video_id": key[1], "attempts": attempts, "retry_in_minutes": None if permanent else backoff_minutes})
                    except Exception:
                        pass
                existing[key[1]] = row
        for key in processed_queue_keys:
            queue_by_key.pop(key, None)
        queue_rows = list(queue_by_key.values())

        # Accepted and pending-identity candidates remain in the active inventory.
        # Only explicit high-confidence negative visual decisions are rejected;
        # absent/temporarily unavailable evidence never deletes a candidate.
        # `existing` contains the complete shared inventory across every source.
        # Never replace it with only the source that happened to refresh now.
        # Rows shared by other still-matching sources remain available.
        metadata_inventory = _shared_video_inventory(existing)
        # Discovery containers are explicit operator inputs (Streams/live or
        # playlist). Do not fan out from a matching video's uploader/channel into
        # more sources: that adds a second, unrelated identity gate and can delay
        # the current queue. Explicit playlists are discovered by the container
        # branch and every contained video is independently screened.
        related_sources_added = 0
        yt["videos"] = metadata_inventory
        _write_json("youtube_media_pending.json", list(pending_by_id.values())[-20000:])
        _write_json("youtube_download_queue.json", queue_rows[-50000:])
        if not skip_discovery:
            source["last_checked_at"] = _now(); source["last_success_at"] = _now(); source["last_error"] = None
            source["metadata_alert_active"] = False
            source["metadata_alert_suppressed_count"] = 0
        else:
            source["last_download_drain_at"] = _now()
        if from_report_intake:
            source["metadata_status"] = "ready" if result.get("items") else "empty"
            source["metadata_stage"] = "Metadata tersimpan"
        queued_count = sum(1 for row in queue_rows if row.get("source_id") == source_id)
        # Initialized before last_result is built; actual scheduling happens only
        # after the current source config has been committed to avoid write races.
        related_sources_scheduled = 0
        rate_state = _read_json("youtube_download_rate.json", {"timestamps": []}) or {"timestamps": []}
        if skip_discovery:
            source["last_result"] = {**(source.get("last_result") or {}), "downloaded": downloaded,
                                  "download_failures": failed_downloads, "download_attempts": considered,
                                  "queued_for_next_cycle": queued_count, "queue_drain_only": True,
                                  "last_download_drain_at": source.get("last_download_drain_at")}
        else:
            source["last_result"] = {"scanned": result["scanned"], "found": result["found"], "downloaded": downloaded,
                                  "global_hourly_limit": None if not int(yt.get("max_downloads_per_hour", 0) or 0) else int(yt.get("max_downloads_per_hour")),
                                  "global_hourly_target": int(yt.get("target_downloads_per_hour", 25) or 25),
                                  "global_hourly_completed": len(rate_state.get("timestamps", [])),
                                      "related_sources_added": related_sources_added,
                                      "related_sources_scheduled": related_sources_scheduled,
                                      "download_failures": failed_downloads, "live_waiting_archive": waiting_live,
                                      "queued_for_next_cycle": queued_count, "download_attempts": considered, "found_before_relevance_filter": int(result.get("found_before_relevance_filter", result.get("found", 0))), "excluded_by_relevance_filter": int(result.get("excluded_by_relevance_filter", 0)),
                                      "discovery_engine": result.get("discovery_engine"),
                                      "warnings": result.get("warnings", [])}
        scanned_ids = result.get("scanned_video_ids") or [x["video_id"] for x in result.get("items", [])]
        if not skip_discovery:
            effective_nodes = list(dict.fromkeys([str(x).strip() for x in (source.get("node_keywords") or []) + yt.get("node_keywords", []) if str(x).strip()]))[:100]
            if source.get("scope") == "search" and effective_nodes:
                old_offset = int(source_for_discovery.get("node_keyword_offset", 0) or 0)
                source["node_keyword_offset"] = (old_offset + min(20, len(effective_nodes))) % len(effective_nodes)
            source["seen_video_ids"] = list(dict.fromkeys((source.get("seen_video_ids") or []) + scanned_ids))[-50000:]
            suppressed_ids = _read_json("suppressed_video_ids.json", {})
            suppressed_ids = suppressed_ids if isinstance(suppressed_ids, dict) else {}
            source["known_video_ids"] = list(dict.fromkeys(
                (source.get("known_video_ids") or []) + [video_id for video_id in scanned_ids if video_id not in suppressed_ids]
            ))[-50000:]
        _write_json("config.json", cfg)
        # Start linked source workers only after this config snapshot is committed.
        # They load and update the persisted config independently; launching them
        # earlier risks their state being overwritten by this worker's old snapshot.
        try:
            related_sources_scheduled = (0 if skip_discovery else int(_schedule_related_metadata_sources(yt, source_id, source) or 0))
        except Exception as exc:  # durable source remains and will retry on its next poll
            log.warning("Sumber turunan YouTube %s belum dapat dijadwalkan: %s", source_id, str(exc)[:300])
            result.setdefault("warnings", []).append(f"Penjadwalan sumber turunan menunggu retry: {str(exc)[:180]}")
        source.setdefault("last_result", {})["related_sources_scheduled"] = related_sources_scheduled
        _write_json("config.json", cfg)
        # Per-video identity uses normalized title, independent metadata,
        # optional local LLM evidence, and fast visual screening during discovery.
        # Container-level discovery remains separate from the per-video gate.
        result["items"] = [row for row in result.get("items", [])
                           if isinstance(row, dict)
                           and str(row.get("video_id") or "") in existing
                           and str(row.get("video_id") or "") not in rejected_current_source_ids]
        discovered_metadata_count = len(result.get("items", []))
        for row in result.get("items", []):
            if not isinstance(row, dict):
                continue
            row["pipeline_stage"] = (
                "downloaded" if row.get("download_status") == "downloaded" else
                "download_queued" if row.get("download_status") in {"queued_for_download", "queued_for_next_cycle", "queued_retry", "pending_download_preflight"} else
                "metadata_accepted"
            )
            row["visual_identification_status"] = (row.get("identification_visual_screening") or {}).get("status", "pending")
        result["found_after_evidence_gate"] = discovered_metadata_count
        result["visual_gate_disabled"] = False
        result["items"] = [row for row in result.get("items", []) if isinstance(row, dict)]
        result["found"] = len(result["items"])
        if _maybe_remove_exhausted_source(cfg, source_id):
            _write_json("config.json", cfg)
            result["source_auto_removed"] = True
            result["source_auto_removed_reason"] = "Seluruh video yang pernah ditemukan pada sumber ini sudah ditolak/dihapus; tidak ada antrean atau video aktif yang tersisa."
        return {**result, "downloaded": downloaded, "download_failures": failed_downloads,
                "download_attempts": considered, "found_before_relevance_filter": int(result.get("found_before_relevance_filter", result.get("found", 0))), "excluded_by_relevance_filter": int(result.get("excluded_by_relevance_filter", 0)), "queued_for_next_cycle": queued_count,
                "global_hourly_limit": None if not int(yt.get("max_downloads_per_hour", 0) or 0) else int(yt.get("max_downloads_per_hour")),
                                  "global_hourly_target": int(yt.get("target_downloads_per_hour", 25) or 25),
                "live_waiting_archive": waiting_live, "source": _source_public(source)}
    finally:
        lock.release()


@router.post("/youtube/report-video-jobs/{job_id}/authorize")
def authorize_one_shot_download(job_id: str):
    """Explicitly record rights confirmation for a direct one-video source job."""
    rows = _report_video_jobs()
    job = rows.get(job_id)
    if not isinstance(job, dict):
        raise HTTPException(404, "Pekerjaan URL video langsung tidak ditemukan.")
    if job.get("status") == "downloaded" and job.get("downloaded_path") and Path(str(job["downloaded_path"])).is_file():
        return {"status": "downloaded", "message": "File sudah tersedia; tidak perlu mengunduh ulang."}
    _update_report_video_job(job_id, {"rights_confirmed": True, "status": "queued_source_discovery",
        "stage": "Hak/izin dikonfirmasi · antrean dilanjutkan", "next_attempt_at": None,
        "message": "Konfirmasi hak/izin diterima. Sistem melanjutkan metadata, unduhan, validasi, dan AI Analysis."})
    scheduled = _schedule_report_video_job(job_id)
    return {"status": "queued_source_discovery", "scheduled": bool(scheduled),
            "message": "Konfirmasi hak/izin tersimpan; pekerjaan masuk antrean otomatis."}


@router.post("/youtube/sources/{source_id}/run")
def run_youtube_source(source_id: str):
    return _run_youtube_source(source_id, force=True)


@router.post("/youtube/sources/run-due")
def run_due_youtube_sources():
    cfg = _config()
    _retry_due_report_metadata(cfg)
    _retry_due_report_video_jobs()
    cfg = _config()
    source_rows = [x for x in cfg["youtube"].get("sources", [])
                   if x.get("enabled") and x.get("scope") in {"streams", "playlist"}]
    # Refill the metadata worker pool in small batches. This lets a channel expose
    # thousands of public playlists without submitting thousands of concurrent jobs.
    from ..services.monitoring_dashboard import config as monitoring_config, priority_rank_for_values
    try:
        cfg_priority=monitoring_config()
        def source_rank(row):
            values=[row.get(k) for k in ('canonical_node_name','node_master_name','location_label','node_name')]
            values.extend([x for x in (row.get('node_keywords') or []) if isinstance(x,str)])
            return priority_rank_for_values(*values,cfg=cfg_priority)
        source_rows.sort(key=lambda row:(source_rank(row),str(row.get('metadata_queued_at') or ''),str(row.get('source_id') or '')))
    except Exception: pass
    queued_rows = [x for x in source_rows if x.get("metadata_status") == "queued"]
    metadata_refill = 0
    for row in queued_rows[:10]:
        try:
            metadata_refill += int(_schedule_report_intake_job(str(row.get("source_id") or "")))
        except RuntimeError as exc:
            log.warning("Refill antrean metadata %s tertunda: %s", row.get("source_id"), str(exc)[:180])
    enabled = [x.get("source_id") for x in source_rows]
    results = []; errors = []; skipped = 0
    for source_id in enabled:
        try:
            result = _run_youtube_source(source_id, force=False)
            if result.get("skipped_due") or result.get("skipped_locked"):
                skipped += 1
            else:
                results.append(result)
        except Exception as exc:
            detail = str(getattr(exc, "detail", exc))[:600]
            errors.append({"source_id": source_id, "error": detail})
            latest = _config(); row = next((x for x in latest["youtube"].get("sources", []) if x.get("source_id") == source_id), None)
            if row:
                row["last_checked_at"] = _now(); row["last_error"] = detail
                _write_json("config.json", latest)
    return {"checked": len(results), "skipped": skipped, "errors": errors, "results": results,
            "metadata_refill_scheduled": metadata_refill,
            "discovery_engine": "yt-dlp + InnerTube + public relays", "api_key_required": False}


@router.put("/youtube/key")
def set_youtube_key(body: YouTubeKeyBody):
    return {"saved": False, "configured": False, "api_key_required": False,
            "message": "Rev. 11 menggunakan yt-dlp tanpa YouTube Data API key. Kolom API key tidak diperlukan."}


@router.post("/youtube/test-key")
def test_youtube_key():
    try:
        import yt_dlp  # noqa: F401
        return {"ok": True, "api_key_required": False, "message": "yt-dlp tersedia. Tidak diperlukan YouTube Data API key."}
    except ImportError:
        return {"ok": False, "api_key_required": False, "message": "yt-dlp belum terpasang. Instal backend/requirements.txt."}


@router.put("/youtube/settings")
def save_youtube_settings(body: YouTubeSettingsBody):
    cfg = _config()
    cfg["youtube"]["enabled"] = body.enabled
    cfg["youtube"]["poll_interval_minutes"] = body.poll_interval_minutes
    _write_json("config.json", cfg)
    return {"saved": True, "youtube": cfg["youtube"]}


@router.post("/youtube/channels")
def add_channel(body: ChannelBody):
    """Legacy endpoint now persists only the channel's Streams/live archive."""
    kind, _, locator = _youtube_source_kind(body.channel, "channel")
    if kind not in {"channel", "streams"}:
        raise HTTPException(400, "Sumber channel harus berupa tab Streams/live, bukan satu video atau tab Videos.")
    _, streams_url = _youtube_channel_video_stream_urls(locator or body.channel)
    cfg = _config(); sources = cfg["youtube"].setdefault("sources", [])
    key = _canonical_source_key(streams_url, "streams", None, None)
    if any(x.get("source_key") == key for x in sources):
        raise HTTPException(409, "Channel Streams/live ini sudah terdaftar sebagai sumber.")
    item = {"source_id": uuid.uuid4().hex[:12], "source_key": key, "source_url": streams_url,
            "label": (body.label or body.channel) + " · Streams/live", "scope": "streams", "date_from": None, "date_to": None,
            "max_scan": 100, "max_scan_full_history_explicit": False, "metadata_drone_only": False, "drone_keywords": DEFAULT_DRONE_KEYWORDS.copy(),
            "include_current_live": True, "enabled": True, "poll_interval_minutes": 10,
            "auto_download_youtube": False, "rights_confirmed": False, "download_preferences_rev20": True,
            "max_downloads_per_run": 25, "download_delay_seconds": 8, "auto_process": True, "metadata_screening_enabled": True,
            "location_label": "", "created_at": _now(), "last_checked_at": None, "last_attempt_at": None,
            "last_error": None, "known_video_ids": []}
    sources.append(item); cfg["youtube"]["enabled"] = True; _write_json("config.json", cfg)
    return item


@router.delete("/youtube/channels/{channel_id}")
def remove_channel(channel_id: str):
    cfg = _config(); before = cfg["youtube"].get("channels", [])
    cfg["youtube"]["channels"] = [c for c in before if c.get("channel_id") != channel_id]
    cfg["youtube"]["videos"] = [v for v in cfg["youtube"].get("videos", []) if v.get("channel_id") != channel_id]
    _write_json("config.json", cfg)
    return {"deleted": len(before) != len(cfg["youtube"]["channels"]),
            "remaining_videos": len(cfg["youtube"]["videos"])}


@router.get("/youtube/manager/export")
def export_youtube_source_manager():
    """Download a portable source-manager snapshot without credentials/secrets."""
    cfg = _config()
    youtube = cfg.get("youtube") if isinstance(cfg.get("youtube"), dict) else {}
    secret_terms = ("token", "secret", "password", "cookie", "authorization", "auth_header", "api_key", "apikey")

    def redact(value):
        if isinstance(value, dict):
            cleaned = {}
            for key, item in value.items():
                normalized = str(key).casefold()
                if any(term in normalized for term in secret_terms):
                    cleaned[key] = "[REDACTED]" if item not in (None, "", False) else item
                else:
                    cleaned[key] = redact(item)
            return cleaned
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    payload = {
        "format": "drone-video-source-manager-export-v1",
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "notice": "Snapshot konfigurasi dan metadata. Kredensial/token disamarkan; file video tidak disertakan.",
        "youtube": redact({
            "sources": youtube.get("sources", []), "channels": youtube.get("channels", []),
            "videos": youtube.get("videos", []), "node_keywords": youtube.get("node_keywords", []),
            "settings": {k: v for k, v in youtube.items() if k not in {"sources", "channels", "videos", "node_keywords"}},
        }),
        "download_decisions": redact(_read_json("youtube_video_decisions.json", [])),
        "download_queue": redact(_read_json("youtube_download_queue.json", [])),
        "pending_media": redact(_read_json("youtube_media_pending.json", [])),
    }
    content = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    filename = f"drone-source-manager-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    return Response(content=content, media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/youtube/videos/export")
def export_youtube_inventory():
    """Download the full local metadata inventory as UTF-8 CSV for spreadsheet use."""
    import csv
    import io
    cfg = _config()
    rows = sorted(cfg["youtube"].get("videos", []),
                  key=lambda row: str(row.get("published_at") or ""), reverse=True)
    buffer = io.StringIO(newline="")
    fields = ["video_id", "title", "channel_title", "channel_url", "published_at", "duration_seconds",
              "live_status", "source_scope", "drone_keyword_match", "drone_keywords_hit", "watch_url",
              "report_location", "report_date", "report_time", "report_timezone", "report_weather",
              "report_wave_height", "report_wave_direction", "report_traffic", "report_traffic_engineering",
              "metadata_screening_status", "canonical_title", "recognition_status", "metadata_completeness_score",
              "event_key", "standard_filename", "download_status", "downloaded_path"]
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for item in rows:
        report = item.get("report_metadata") if isinstance(item.get("report_metadata"), dict) else {}
        screening = item.get("metadata_screening") if isinstance(item.get("metadata_screening"), dict) else {}
        writer.writerow({
            "video_id": item.get("video_id"), "title": item.get("title"),
            "channel_title": item.get("channel_title"), "channel_url": item.get("channel_url"),
            "published_at": item.get("published_at"), "duration_seconds": item.get("duration"),
            "live_status": item.get("live_status"), "source_scope": item.get("source_scope"),
            "drone_keyword_match": item.get("drone_keyword_match"),
            "drone_keywords_hit": ", ".join(item.get("drone_keywords_hit") or []),
            "watch_url": item.get("watch_url"), "report_location": report.get("location") or item.get("report_location"),
            "report_date": report.get("date") or item.get("report_date"),
            "report_time": report.get("time") or item.get("report_time"),
            "report_timezone": report.get("timezone") or item.get("report_timezone"),
            "report_weather": report.get("weather"), "report_wave_height": report.get("wave_height"),
            "report_wave_direction": report.get("wave_direction"), "report_traffic": report.get("traffic"),
            "report_traffic_engineering": report.get("traffic_engineering"),
            "metadata_screening_status": screening.get("status") or item.get("metadata_screening_status"),
            "canonical_title": item.get("canonical_title") or screening.get("canonical_title")
                               or (screening.get("monitoring_recognition") or {}).get("canonical_title"),
            "recognition_status": item.get("canonical_title_status")
                                 or (screening.get("monitoring_recognition") or {}).get("recognition_status"),
            "metadata_completeness_score": (screening.get("monitoring_recognition") or {}).get("completeness_score"),
            "event_key": (screening.get("monitoring_recognition") or {}).get("event_key"),
            "standard_filename": item.get("standard_filename"),
            "download_status": item.get("download_status"), "downloaded_path": item.get("downloaded_path"),
        })
    content = "\ufeff" + buffer.getvalue()
    filename = f"drone-video-inventory-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
    return Response(content=content, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.delete("/youtube/videos")
def clear_youtube_metadata():
    cfg = _config()
    count = len(cfg["youtube"].get("videos", []))
    cfg["youtube"]["videos"] = []
    _write_json("config.json", cfg)
    return {"cleared": count}


@router.post("/youtube/inspect")
def inspect_video(body: VideoBody):
    vid = _youtube_video_id(body.url)
    try:
        result = youtube_source_service.discover(body.url, "video", max_scan=1, metadata_drone_only=False)
    except youtube_source_service.YouTubeSourceError as exc:
        raise HTTPException(502, str(exc)) from exc
    if not result.get("items"):
        raise HTTPException(404, "Video tidak ditemukan atau metadata publik tidak tersedia.")
    entry = result["items"][0]; entry["usage_note"] = body.usage_note
    entry["inventory_mode"] = "one_shot_not_saved"
    entry["history_persisted"] = False
    return entry


@router.post("/youtube/refresh")
def refresh_channels():
    """Legacy refresh alias; delegate only to the bounded Streams/Playlist pipeline."""
    cfg = _config()
    source_ids = [str(row.get("source_id")) for row in cfg.get("youtube", {}).get("sources", [])
                  if isinstance(row, dict) and row.get("enabled") and row.get("scope") in {"streams", "playlist"}]
    results: list[dict] = []
    errors: list[dict] = []
    for source_id in source_ids:
        try:
            results.append(_run_youtube_source(source_id, force=True))
        except Exception as exc:
            errors.append({"source_id": source_id, "error": str(getattr(exc, "detail", exc))[:500]})
    latest = _config()
    videos = latest.get("youtube", {}).get("videos", [])
    return {"checked_sources": len(source_ids),
            "discovered": sum(int(row.get("found") or 0) for row in results),
            "stored": len(videos), "errors": errors, "videos": [],
            "discovery_engine": "bounded Streams/live + selected playlists",
            "api_key_required": False,
            "note": "Refresh menjalankan sumber Streams/live dan playlist melalui filter judul: nama simpul, separator |, hari/tanggal yang cocok, dan jam. Tidak ada pemeriksaan visual untuk identifikasi; tidak pernah membaca tab Videos induk."}


VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mts", ".m2ts", ".ts"}
MIME_EXTENSIONS = {"video/mp4": ".mp4", "video/quicktime": ".mov", "video/x-matroska": ".mkv",
                   "video/x-msvideo": ".avi", "video/webm": ".webm", "video/mp2t": ".ts"}


def _normalise_host(value: str) -> str:
    value = (value or "").strip().lower()
    if "://" in value:
        value = urllib.parse.urlparse(value).hostname or ""
    return value.rstrip(".")


def _is_youtube_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower().removeprefix("www.")
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com") or host == "youtube-nocookie.com"


def _media_allowed_hosts(inst: dict) -> set[str]:
    endpoint_host = _normalise_host(urllib.parse.urlparse(inst.get("endpoint_url", "")).hostname or "")
    return {x for x in [endpoint_host, *(_normalise_host(h) for h in (inst.get("trusted_media_hosts") or []))] if x}


class _SafeMediaRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: set[str], allow_private: bool):
        super().__init__()
        self.allowed_hosts = allowed_hosts
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = _safe_url(newurl, require_https=not self.allow_private, allow_private=self.allow_private)
        host = _normalise_host(parsed.hostname or "")
        if host not in self.allowed_hosts:
            raise HTTPException(403, f"Redirect media menuju host yang belum diizinkan: {host}")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _normalise_host(urllib.parse.urlparse(req.full_url).hostname or "") != host:
            # Do not disclose institution credentials to a storage/CDN host.
            for header in ("Authorization", "X-API-Key"):
                redirected.remove_header(header)
        return redirected


def _download_authorized_media(row: dict, inst: dict) -> dict:
    """Download one direct media file from an explicitly trusted institution endpoint."""
    url = str(row.get("video_url") or "").strip()
    if not url:
        return {"status": "no_media_url", "message": "Field video_url kosong."}
    if _is_youtube_url(url):
        return {"status": "metadata_only", "message": "YouTube tetap metadata-only; tidak ada pengunduhan audiovisual."}
    allow_private = bool(inst.get("allow_private_network", False))
    parsed = _safe_url(url, require_https=not allow_private, allow_private=allow_private)
    host = _normalise_host(parsed.hostname or "")
    allowed_hosts = _media_allowed_hosts(inst)
    if host not in allowed_hosts:
        return {"status": "blocked_host", "message": "Host URL media belum ada dalam daftar host API/host tepercaya."}
    token = _credentials().get("institution_token", "")
    headers = {"Accept": "video/*,application/octet-stream;q=0.9,*/*;q=0.1",
               "User-Agent": "DroneVideoPlatform/3.1"}
    endpoint_host = _normalise_host(urllib.parse.urlparse(inst.get("endpoint_url", "")).hostname or "")
    if token and host == endpoint_host:
        if inst.get("auth_type") == "bearer": headers["Authorization"] = f"Bearer {token}"
        elif inst.get("auth_type") == "header": headers[inst.get("auth_header") or "X-API-Key"] = token
    req = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(_SafeMediaRedirect(allowed_hosts, allow_private))
    max_bytes = int(inst.get("media_max_mb", 20480)) * 1024 * 1024
    folder = _root() / "authorized_downloads" / datetime.now().strftime("%Y%m%d")
    folder.mkdir(parents=True, exist_ok=True)
    identity = "|".join([url, str(row.get("date") or ""), str(row.get("location") or "")])
    digest = __import__("hashlib").sha256(identity.encode("utf-8")).hexdigest()[:16]
    try:
        with opener.open(req, timeout=60) as response:
            final_url = response.geturl()
            final = _safe_url(final_url, require_https=not allow_private, allow_private=allow_private)
            if _normalise_host(final.hostname or "") not in allowed_hosts:
                raise HTTPException(403, "Host akhir redirect tidak diizinkan.")
            mime = (response.headers.get_content_type() or "").lower()
            path_ext = Path(urllib.parse.urlparse(final_url).path).suffix.lower()
            ext = path_ext if path_ext in VIDEO_EXTENSIONS else MIME_EXTENSIONS.get(mime, "")
            if not mime.startswith("video/") and mime != "application/octet-stream" and path_ext not in VIDEO_EXTENSIONS:
                return {"status": "not_direct_media", "message": f"Respons bukan file video langsung (Content-Type: {mime})."}
            if not ext:
                return {"status": "unsupported_media", "message": f"Format media tidak dikenali (Content-Type: {mime})."}
            length = response.headers.get("Content-Length")
            if length and int(length) > max_bytes:
                return {"status": "too_large", "message": f"Ukuran file melebihi batas {inst.get('media_max_mb', 20480)} MB."}
            requested_base = str(row.get("filename_base") or "").strip()
            if requested_base:
                safe_base = re.sub(r"[^A-Za-z0-9_.-]+", "_", requested_base).strip("._-")[:160] or digest
                candidate = safe_base
                index = 1
                while any(folder.glob(f"{candidate}.*")):
                    candidate = f"{safe_base}_{index:02d}"
                    index += 1
                target = folder / f"{candidate}{ext}"
            else:
                target = folder / f"{digest}{ext}"
            temp = target.with_suffix(target.suffix + ".part")
            total = 0
            with temp.open("wb") as out:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk: break
                    total += len(chunk)
                    if total > max_bytes:
                        out.close(); temp.unlink(missing_ok=True)
                        return {"status": "too_large", "message": f"Unduhan melampaui batas {inst.get('media_max_mb', 20480)} MB."}
                    out.write(chunk)
            if total == 0:
                temp.unlink(missing_ok=True)
                return {"status": "empty_media", "message": "Endpoint mengembalikan file kosong."}
            os.replace(temp, target)
            return {"status": "downloaded", "downloaded_path": str(target), "downloaded_bytes": total,
                    "message": f"File video tersimpan ({total / (1024*1024):.1f} MB)."}
    except HTTPException:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return {"status": "download_failed", "message": str(exc)[:400]}


@router.put("/institution")
def save_institution(body: InstitutionBody):
    cfg = _config()
    inst = body.model_dump(exclude={"token"})
    if inst["endpoint_url"]:
        _safe_url(inst["endpoint_url"], require_https=not inst.get("allow_private_network", False),
                  allow_private=inst.get("allow_private_network", False))
    cleaned_hosts = []
    for host in inst.get("trusted_media_hosts", []):
        host = _normalise_host(host)
        if not host or "/" in host or "@" in host:
            raise HTTPException(400, f"Host media tidak valid: {host}")
        cleaned_hosts.append(host)
    inst["trusted_media_hosts"] = sorted(set(cleaned_hosts))
    cfg["institution"] = inst
    creds = _credentials()
    if body.token:
        creds["institution_token"] = body.token; _save_credentials(creds)
    _write_json("config.json", cfg)
    return {"saved": True, "institution": {**inst, "token": "", "has_token": bool(creds.get("institution_token"))}}


def _institution_fetch() -> tuple[dict, list]:
    cfg = _config(); inst = cfg["institution"]
    if not inst.get("endpoint_url"):
        raise HTTPException(400, "URL endpoint API instansi belum diisi.")
    allow_private = bool(inst.get("allow_private_network", False))
    _safe_url(inst["endpoint_url"], require_https=not allow_private, allow_private=allow_private)
    headers = {}
    token = _credentials().get("institution_token", "")
    if inst.get("auth_type") == "bearer" and token:
        headers["Authorization"] = f"Bearer {token}"
    elif inst.get("auth_type") == "header" and token:
        headers[inst.get("auth_header") or "X-API-Key"] = token
    payload = _http_json(inst["endpoint_url"], headers=headers)
    path = [p for p in (inst.get("items_path") or "").split(".") if p]
    node: Any = payload
    for part in path:
        if isinstance(node, dict): node = node.get(part)
        else: node = None; break
    if node is None:
        node = [payload]
    if isinstance(node, dict): node = [node]
    if not isinstance(node, list):
        raise HTTPException(502, "items_path tidak menunjuk ke array/object yang dapat diproses.")
    mapping = inst.get("mapping") or {}
    rows = []
    max_items = max(1, min(10000, int(inst.get("max_items_per_poll") or 5000)))
    for obj in node[:max_items]:
        if not isinstance(obj, dict): continue
        rec = {}
        for key in ("date", "time", "location", "traffic", "video_url", "description"):
            source_key = mapping.get(key, key)
            rec[key] = obj.get(source_key) if source_key else None
        rec["source"] = "institution_api"
        rec["received_at"] = _now()
        rows.append(rec)
    return payload, rows


@router.post("/institution/test")
def test_institution():
    payload, rows = _institution_fetch()
    return {"ok": True, "count": len(rows), "sample": rows[:10], "top_level_keys": list(payload.keys())[:40]}


@router.post("/institution/poll")
def poll_institution():
    _, rows = _institution_fetch()
    pending = _read_json("institution_pending.json", [])
    known = {str(x.get("video_url") or "") + "|" + str(x.get("date") or "") + "|" + str(x.get("location") or "") for x in pending}
    added = 0
    inst = _config().get("institution", {})
    for row in rows:
        key = str(row.get("video_url") or "") + "|" + str(row.get("date") or "") + "|" + str(row.get("location") or "")
        if key not in known:
            row["status"] = "pending_review"
            if inst.get("auto_download_direct_media"):
                try:
                    media = _download_authorized_media(row, inst)
                    row.update(media)
                    if media.get("status") == "downloaded":
                        row["status"] = "downloaded_ready_for_trimmer"
                    elif media.get("status") not in {"metadata_only", "no_media_url"}:
                        row["status"] = media.get("status", "download_failed")
                except HTTPException as exc:
                    row["status"] = "download_blocked"
                    row["message"] = str(exc.detail)
            pending.insert(0, row); known.add(key); added += 1
    _write_json("institution_pending.json", pending[:10000])
    return {"received": len(rows), "added": added, "total_pending": len(pending),
            "max_items_per_poll": int(inst.get("max_items_per_poll") or 5000),
            "auto_download_enabled": bool(inst.get("auto_download_direct_media")),
            "downloaded": sum(1 for r in rows if r.get("status") == "downloaded_ready_for_trimmer"),
            "note": "Hanya direct media dari host API/allowlist; YouTube tetap metadata-only."}


@router.get("/institution/pending")
def institution_pending():
    return _read_json("institution_pending.json", [])[:10000]


@router.delete("/institution/pending")
def clear_institution_pending():
    _write_json("institution_pending.json", [])
    return {"cleared": True}


@router.get("/monitor/status")
def monitor_status():
    return _read_json("monitor_status.json", {"youtube": {}, "institution": {}})


@router.put("/folder")
def save_folder(body: FolderBody):
    cfg = _config(); folder = body.model_dump()
    # names are relative subfolder labels only; no parent traversal.
    cleaned = []
    for name in folder["subfolders"]:
        name = name.strip().replace("\\", "/").strip("/")
        if not name or ".." in name.split("/") or ":" in name:
            raise HTTPException(400, f"Nama subfolder tidak valid: {name}")
        cleaned.append(name)
    if len(cleaned) != 7 or len(set(cleaned)) != 7:
        raise HTTPException(400, "Harus ada tepat 7 subfolder unik sesuai urutan peran: Exports, Working Files, RAW, MUSIC, Graphics, SFX, Templates. Folder 05 VO tidak digunakan.")
    if any("05 VO".casefold() in x.casefold() for x in cleaned):
        raise HTTPException(400, "Subfolder 05 VO tidak digunakan dalam workflow ini.")
    folder["subfolders"] = cleaned
    cfg["folder"] = folder; _write_json("config.json", cfg)
    return folder



def recover_cloud_source_jobs() -> int:
    """Mark in-flight cloud jobs interrupted after restart; bearer links are never persisted."""
    rows = db.query("SELECT job_id,payload_json AS payload_text FROM cloud_source_jobs WHERE status IN ('queued','running')")
    recovered = 0
    for row in rows:
        try:
            payload = json.loads(row.get("payload_text") or "{}")
        except (TypeError, ValueError):
            payload = {}
        payload.update({"status": "interrupted", "stage": "Terhenti saat aplikasi dimulai ulang",
                        "error": "Link cloud tidak disimpan sebagai teks biasa demi keamanan. Tempel ulang tautan publik untuk menjalankan ulang impor." ,
                        "updated_at": _now()})
        db.execute("UPDATE cloud_source_jobs SET status='interrupted',payload_json=?,updated_at=? WHERE job_id=?",
                   (json.dumps(payload, ensure_ascii=False), _now(), row["job_id"]))
        recovered += 1
    return recovered

# ---------------------------------------------------------------- cloud public folders (Google Drive / SharePoint)
_CLOUD_IMPORT_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cloud-source-import")


class CloudSourceImportBody(BaseModel):
    url: str = Field(min_length=12, max_length=3000)
    rights_confirmed: bool = False
    max_files: int = Field(default=1000, ge=1, le=5000)
    max_total_gb: float = Field(default=200, ge=20, le=200)


def _cloud_job_update(job_id: str, values: dict) -> None:
    row = db.query_one("SELECT payload_json AS payload_text FROM cloud_source_jobs WHERE job_id=?", (job_id,))
    if not row:
        return
    try:
        payload = json.loads(row.get("payload_text") or "{}")
    except (TypeError, ValueError):
        payload = {}
    payload.update(values)
    payload["updated_at"] = _now()
    db.execute("UPDATE cloud_source_jobs SET status=?, payload_json=?, updated_at=? WHERE job_id=?",
               (str(payload.get("status") or "queued"), json.dumps(payload, ensure_ascii=False, default=str), _now(), job_id))


def _extract_cloud_document_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".csv", ".json"}:
        return path.read_text(encoding="utf-8-sig", errors="replace")[:5_000_000]
    if suffix == ".docx":
        from docx import Document
        doc = Document(str(path))
        chunks = [p.text for p in doc.paragraphs]
        for table in doc.tables:
            for row in table.rows:
                chunks.append(" | ".join(cell.text for cell in row.cells))
        return "\n".join(chunks)[:5_000_000]
    if suffix == ".xls":
        import xlrd
        workbook = xlrd.open_workbook(str(path), on_demand=True)
        chunks = []
        for sheet in workbook.sheets():
            for row_index in range(sheet.nrows):
                chunks.append(" | ".join(str(value) for value in sheet.row_values(row_index) if value not in (None, "")))
        workbook.release_resources()
        return "\n".join(chunks)[:5_000_000]
    if suffix == ".xlsx":
        from openpyxl import load_workbook
        workbook = load_workbook(path, read_only=True, data_only=True)
        chunks = []
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows(values_only=True):
                chunks.append(" | ".join(str(value) for value in row if value is not None))
        workbook.close()
        return "\n".join(chunks)[:5_000_000]
    if suffix == ".pptx":
        from pptx import Presentation
        presentation = Presentation(str(path))
        chunks = []
        for slide in presentation.slides:
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False):
                    chunks.append(shape.text)
                if getattr(shape, "has_table", False):
                    for row in shape.table.rows:
                        chunks.append(" | ".join(cell.text for cell in row.cells))
        return "\n".join(chunks)[:5_000_000]
    if suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        return "\n".join(page.extract_text() or "" for page in reader.pages[:200])[:5_000_000]
    return ""


def _cloud_standardize_video(path: Path, relative_path: str, provider: str, job_id: str) -> tuple[Path, dict]:
    from ..downloader.naming import build_base_name, clean_component
    from ..services.monitoring_intelligence import normalize_monitoring_title
    parts = Path(relative_path).parts
    folder_parts = [str(x) for x in parts[:-1] if str(x).casefold() not in {
        "shared documents", "documents", "shared", "media", "video", "videos", "files", "root"}]
    raw_title = path.stem
    context = " | ".join([*folder_parts, raw_title])
    parsed = normalize_monitoring_title(context)
    location = str(parsed.get("node_name") or "").strip()
    if not location:
        # Use a meaningful parent folder as a provisional label, never invent a place.
        location = next((p for p in reversed(folder_parts) if len(p.strip()) >= 3), "SimpulBelumTeridentifikasi")
    event_date = parsed.get("event_date")
    event_time = parsed.get("event_time")
    from ..services.metadata_normalization import normalize_traffic_condition
    traffic = normalize_traffic_condition(parsed.get("traffic_condition"))
    base = build_base_name(event_date, event_time, location, traffic)
    candidate = path.with_name(base + path.suffix.lower())
    counter = 1
    while candidate.exists() and candidate.resolve() != path.resolve():
        candidate = path.with_name(f"{base}_{counter:02d}{path.suffix.lower()}")
        counter += 1
    if candidate.resolve() != path.resolve():
        path.rename(candidate)
    metadata = {
        "source_origin": "cloud_share",
        "cloud_provider": provider,
        "cloud_job_id": job_id,
        "cloud_relative_path": str(relative_path).replace("\\", "/"),
        "cloud_folder_chain": folder_parts,
        "source_filename_raw": path.name if candidate == path else Path(relative_path).name,
        "source_title_raw": raw_title,
        "location": location,
        "location_name": location,
        "event_date": event_date,
        "event_time": event_time,
        "traffic_condition": traffic,
        "identity_parse": parsed,
        "standardized_filename": candidate.name,
        "standardized_filename_status": "metadata_based" if parsed.get("canonical_title_complete") else "fallback_with_unidentified_fields",
        "auto_process": True,
    }
    return candidate, metadata


def _run_cloud_source_import(job_id: str, url: str, provider: str, max_files: int, max_total_gb: float) -> None:
    from ..services.cloud_source_ingestion import download_cloud_folder, VIDEO_EXTENSIONS, DOCUMENT_EXTENSIONS
    destination = paths.data / "cloud_sources" / job_id
    try:
        _cloud_job_update(job_id, {"status": "running", "stage": "Memeriksa folder dan subfolder", "progress": 2})
        def progress(index: int, total: int, message: str):
            _cloud_job_update(job_id, {"stage": message, "progress": min(90, 5 + int(index / max(total, 1) * 80)),
                                       "downloaded_files": index, "listed_files": total})
        result = download_cloud_folder(url, destination, max_files=max_files,
                                       max_total_bytes=int(max_total_gb * 1024**3), progress=progress)
        files = result.get("files") or []
        videos = documents = images = registered = youtube_urls = 0
        errors: list[str] = []
        seen_urls: set[str] = set()
        _cloud_job_update(job_id, {"stage": "Mendaftarkan video dan membaca dokumen", "progress": 92,
                                   "listed_files": len(files), "total_bytes": result.get("total_bytes", 0)})
        for item in files:
            local_path = Path(item["path"])
            relative = str(item.get("relative_path") or local_path.name)
            suffix = local_path.suffix.lower()
            if suffix in VIDEO_EXTENSIONS:
                videos += 1
                try:
                    standard_path, meta = _cloud_standardize_video(local_path, relative, provider, job_id)
                    from ..services.media_library_service import register_download
                    row = register_download(standard_path, meta, job_id=job_id)
                    registered += int(bool(row))
                except Exception as exc:
                    errors.append(f"Video {relative}: {type(exc).__name__}: {str(exc)[:180]}")
            elif suffix in DOCUMENT_EXTENSIONS:
                documents += 1
                try:
                    text_value = _extract_cloud_document_text(local_path)
                    matches = re.findall(r"https?://(?:www\.)?(?:youtube\.com|youtu\.be)/[^\s<>\"'\])}]+", text_value, flags=re.I)
                    for source_url in matches:
                        source_url = source_url.rstrip(".,;:")
                        normalized = source_url.casefold()
                        if normalized in seen_urls:
                            continue
                        seen_urls.add(normalized)
                        try:
                            body = YouTubeSourceBody(source_url=source_url, label=f"Cloud · {Path(relative).name}",
                                scope="auto", enabled=False, auto_download_youtube=False,
                                rights_confirmed=False, auto_process=True)
                            save_youtube_source(body)
                            youtube_urls += 1
                        except Exception as exc:
                            errors.append(f"URL dalam {relative}: {str(exc)[:160]}")
                except Exception as exc:
                    errors.append(f"Dokumen {relative}: {type(exc).__name__}: {str(exc)[:180]}")
            elif suffix in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
                images += 1
        final = {"status": "completed_with_warnings" if errors else "completed", "stage": "Impor cloud selesai",
                 "progress": 100, "provider": provider, "file_count": len(files), "video_count": videos,
                 "registered_video_count": registered, "document_count": documents, "image_count": images,
                 "youtube_url_count": youtube_urls, "total_bytes": result.get("total_bytes", 0),
                 "errors": errors[:100], "data_directory": str(destination)}
        _cloud_job_update(job_id, final)
    except Exception as exc:
        _cloud_job_update(job_id, {"status": "failed", "stage": "Impor cloud gagal", "progress": 100,
                                   "error": f"{type(exc).__name__}: {str(exc)[:1200]}"})
        log.exception("Cloud source import %s failed", job_id)


@router.post("/cloud/import")
def start_cloud_source_import(body: CloudSourceImportBody):
    from ..services.cloud_source_ingestion import classify_cloud_url
    if not body.rights_confirmed:
        raise HTTPException(400, "Konfirmasi bahwa Anda memiliki akses dan izin untuk mengunduh serta memproses isi folder cloud diperlukan.")
    try:
        provider = classify_cloud_url(body.url)
    except Exception as exc:
        raise HTTPException(400, str(exc))
    link_digest = hashlib.sha256(body.url.encode()).hexdigest()
    prior_rows = db.query("SELECT job_id,status,payload_json AS payload_text FROM cloud_source_jobs ORDER BY created_at DESC LIMIT 200")
    for prior in prior_rows:
        try:
            prior_payload = json.loads(prior.get("payload_text") or "{}")
        except (TypeError, ValueError):
            prior_payload = {}
        if prior_payload.get("source_url_sha256") == link_digest:
            if prior.get("status") in {"queued", "running"}:
                return {"job_id": prior["job_id"], "status": prior["status"], "provider": provider,
                        "message": "Tautan yang sama sudah berada dalam antrean; tidak dibuat job duplikat."}
            if prior.get("status") in {"completed", "completed_with_warnings"}:
                return {"job_id": prior["job_id"], "status": prior["status"], "provider": provider,
                        "already_imported": True, "message": "Tautan yang sama sudah berhasil diimpor. Gunakan job sebelumnya untuk menghindari unduhan berulang."}
            if prior.get("status") in {"failed", "interrupted"}:
                # The public URL is intentionally not stored in SQLite. When the
                # operator supplies the same link again, reuse the old job folder
                # so validated .part transfers can resume instead of starting in
                # a fresh directory and orphaning the preserved partial data.
                retry_job_id = str(prior["job_id"])
                _cloud_job_update(retry_job_id, {
                    "status": "queued", "stage": "Melanjutkan transfer parsial yang tersimpan",
                    "progress": 0, "error": None, "max_files": body.max_files,
                    "max_total_gb": body.max_total_gb, "retry_requested_at": _now(),
                })
                _CLOUD_IMPORT_EXECUTOR.submit(_run_cloud_source_import, retry_job_id, body.url,
                                              provider, body.max_files, body.max_total_gb)
                return {"job_id": retry_job_id, "status": "queued", "provider": provider,
                        "resumed_existing_job": True,
                        "message": "Job sebelumnya dilanjutkan dengan folder transfer yang sama; file .part yang tervalidasi dapat di-resume."}
    job_id = uuid.uuid4().hex[:16]
    now = _now()
    host = urllib.parse.urlparse(body.url).hostname or ""
    payload = {"job_id": job_id, "status": "queued", "stage": "Menunggu worker cloud", "progress": 0,
               "provider": provider, "source_host": host, "source_url_sha256": link_digest,
               "created_at": now, "updated_at": now, "max_files": body.max_files, "max_total_gb": body.max_total_gb}
    db.execute("INSERT INTO cloud_source_jobs(job_id,provider,status,payload_json,created_at,updated_at) VALUES (?,?,?,?,?,?)",
               (job_id, provider, "queued", json.dumps(payload, ensure_ascii=False), now, now))
    _CLOUD_IMPORT_EXECUTOR.submit(_run_cloud_source_import, job_id, body.url, provider, body.max_files, body.max_total_gb)
    return {"job_id": job_id, "status": "queued", "provider": provider,
            "message": "Folder publik masuk antrean. Sistem akan menelusuri subfolder, mengunduh file yang didukung, menamai video, dan membaca URL YouTube di dokumen."}


@router.get("/cloud/jobs")
def list_cloud_source_jobs(limit: int = 30):
    rows = db.query("SELECT job_id,provider,status,payload_json AS payload_text,created_at,updated_at FROM cloud_source_jobs ORDER BY created_at DESC LIMIT ?",
                    (max(1, min(100, limit)),))
    result = []
    for row in rows:
        try:
            payload = json.loads(row.pop("payload_text") or "{}")
        except (TypeError, ValueError):
            payload = {}
        result.append({**payload, "job_id": row["job_id"], "provider": row["provider"], "status": row["status"]})
    return {"jobs": result}


@router.get("/cloud/jobs/{job_id}")
def get_cloud_source_job(job_id: str):
    row = db.query_one("SELECT job_id,provider,status,payload_json AS payload_text,created_at,updated_at FROM cloud_source_jobs WHERE job_id=?", (job_id,))
    if not row:
        raise HTTPException(404, "Pekerjaan cloud tidak ditemukan.")
    try:
        payload = json.loads(row.pop("payload_text") or "{}")
    except (TypeError, ValueError):
        payload = {}
    return {**payload, "job_id": row["job_id"], "provider": row["provider"], "status": row["status"]}
