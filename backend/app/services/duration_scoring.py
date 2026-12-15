"""Score-only duration comparison using persisted candidate evidence.

No decoder, detector, scene model or visual analysis is invoked here. Each
15/20/.../60-second alternative is evaluated by the deterministic allocator
against evidence written by the earlier analysis. A day-level reference compares
this node's available event-hours; it is refreshed whenever a final is selected.
The encoder renders only the chosen duration, never all alternatives.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

from . import selection_service

DURATION_OPTIONS = tuple(range(15, 61, 5))


def _candidate_mean(rows: list[dict]) -> tuple[float | None, int]:
    scores = []
    for candidate in rows:
        try:
            score = float(selection_service.candidate_score(candidate))
        except (TypeError, ValueError, OverflowError):
            continue
        if score >= 0:
            scores.append(max(0.0, min(1.0, score)))
    scores.sort(reverse=True)
    top = scores[:5]
    return (sum(top) / len(top), len(scores)) if top else (None, 0)


def _metadata_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _event_stamp(event_date: Any, event_time: Any, metadata: dict, default_timezone: str):
    """Parse source event time using its declared timezone, then caller's local zone."""
    from .monitoring_dashboard import event_dt

    report = metadata.get("report_metadata") if isinstance(metadata.get("report_metadata"), dict) else {}
    source_tz = metadata.get("timezone") or report.get("timezone") or default_timezone
    parsed = event_dt(event_date, event_time, source_tz, default_timezone)
    if parsed is not None:
        return parsed
    # Legacy intake sometimes stores DD-MM-YYYY and a textual WIB/WITA/WIT suffix.
    # The monitoring event_dt parser intentionally rejects malformed timestamps;
    # this bounded fallback accepts the established legacy slot format.
    from .hourly_slot import parse_event_date, parse_event_hour
    normalized_date = parse_event_date(event_date)
    normalized_hour = parse_event_hour(event_time)
    if normalized_date is None or normalized_hour is None:
        return None
    zone_name = {"WIB": "Asia/Jakarta", "WITA": "Asia/Makassar", "WIT": "Asia/Jayapura"}.get(
        str(source_tz).upper(), str(source_tz or default_timezone))
    try:
        return datetime.fromisoformat(f"{normalized_date}T{int(normalized_hour):02d}:00").replace(
            tzinfo=ZoneInfo(zone_name))
    except (TypeError, ValueError, KeyError):
        return None


def _coverage_confidence(scored_hours: int, expected_peer_hours: int) -> tuple[str, float]:
    ratio = (scored_hours / expected_peer_hours) if expected_peer_hours else 0.0
    if scored_hours >= 8 and ratio >= 0.60:
        return "high", ratio
    if scored_hours >= 3 and ratio >= 0.35:
        return "medium", ratio
    if scored_hours:
        return "low", ratio
    return "insufficient", ratio



def _unique_source_groups(entries: list[dict]) -> dict[str, list[dict]]:
    """Deduplicate copied rows for one source while preserving independent videos."""
    grouped: dict[str, list[dict]] = {}
    for entry in entries or []:
        identity = str(entry.get("source_identity") or f"source:{entry.get('video_id')}")
        grouped.setdefault(identity, []).append(entry)
    return grouped

def _normalize_window_hours(value: Any) -> int:
    try:
        hours = int(value)
    except (TypeError, ValueError, OverflowError):
        hours = 1
    return hours if hours in (1, 2, 3) else 1


def _configured_window_hours() -> int:
    """Read the durable operator policy; legacy installations remain hourly."""
    try:
        from .hourly_production import policy as production_policy
        return _normalize_window_hours(
            (production_policy() or {}).get("duration_comparison_window_hours", 1)
        )
    except Exception:
        return 1


def daily_hour_reference(video_id: int, window_hours: int | None = None) -> dict:
    """Compare persisted candidate scores in adaptive local-time observation windows.

    Windows are 1, 2, or 3 hours wide. Missing reports are represented as missing
    windows, never as zero scores. Multiple independent source videos inside a
    wider window are aggregated by their median saved score. This function never
    decodes frames or invokes an AI model.
    """
    from ..database import db
    from .site_identity import key as site_key

    source = db.get("source_videos", int(video_id)) or {}
    if not source:
        return {"available": False, "reason": "Metadata sumber tidak ditemukan.", "hours": [],
                "windows": [], "visual_reanalysis_performed": False}
    project = db.get("projects", int(source.get("project_id") or 0)) or {}
    group = (db.get("location_groups", int(source.get("location_group_id") or 0))
             if source.get("location_group_id") else {}) or {}

    configured_hours = _configured_window_hours() if window_hours is None else _normalize_window_hours(window_hours)
    try:
        from .monitoring_dashboard import (
            canonical_node_key, config as node_config, registered_nodes_for_values,
        )
        cfg = node_config()
        timezone_name = str(cfg.get("timezone") or "Asia/Jakarta")
        zone = ZoneInfo(timezone_name)
        registered_nodes_for_values = registered_nodes_for_values
        canonical_node_key = canonical_node_key
        current_names = registered_nodes_for_values(
            source.get("location_name"), project.get("location_name"), project.get("name"),
            source.get("filename"), source.get("source_meta_json"), source.get("metadata_json"), cfg=cfg)
        current_keys = {canonical_node_key(name, cfg) for name in current_names}
        current_keys.discard("")
    except Exception:
        cfg = {"timezone": "Asia/Jakarta"}
        timezone_name = "Asia/Jakarta"
        zone = ZoneInfo(timezone_name)
        registered_nodes_for_values = None
        canonical_node_key = None
        current_keys = set()

    current_meta = {
        **_metadata_dict(source.get("source_meta_json")),
        **_metadata_dict(source.get("metadata_json")),
    }
    current_event_date = source.get("event_date") or group.get("event_date")
    current_event_time = source.get("event_time") or group.get("event_time")
    current_stamp = _event_stamp(current_event_date, current_event_time, current_meta, timezone_name)
    if current_stamp is None:
        return {"available": False,
                "reason": "Tanggal/jam rekaman belum lengkap atau tidak valid; perbandingan lintas waktu belum dapat dipastikan.",
                "hours": [], "windows": [], "visual_reanalysis_performed": False}
    current_stamp = current_stamp.astimezone(zone)
    day_date = current_stamp.date()
    day = day_date.isoformat()
    current_hour = int(current_stamp.hour)
    current_window_index = current_hour // configured_hours
    current_window_start = current_window_index * configured_hours
    window_count = 24 // configured_hours

    if not current_keys:
        fallback = source.get("location_name") or project.get("location_name") or project.get("name")
        fallback_key = site_key(fallback)
        if fallback_key:
            current_keys = {fallback_key}
        else:
            return {"available": False, "reason": "Identitas simpul belum dapat dinormalisasi.",
                    "hours": [], "windows": [], "visual_reanalysis_performed": False}
    if len(current_keys) != 1:
        return {"available": False,
                "reason": "Identitas video cocok ke lebih dari satu simpul; perbandingan lintas waktu ditahan agar skor tidak tercampur.",
                "hours": [], "windows": [], "visual_reanalysis_performed": False}

    lower = (day_date - timedelta(days=1)).isoformat()
    upper = (day_date + timedelta(days=2)).isoformat()
    legacy_dates = []
    for offset in (-1, 0, 1):
        legacy_day = day_date + timedelta(days=offset)
        legacy_dates.extend((legacy_day.isoformat(), legacy_day.strftime("%d-%m-%Y"),
                             legacy_day.strftime("%d.%m.%Y")))
    legacy_placeholders = ",".join("?" for _ in legacy_dates)
    sibling_rows = db.query(f"""SELECT v.id,v.path,v.location_name,v.filename,v.source_meta_json,v.metadata_json,
            v.event_date,v.event_time,g.event_date AS group_event_date,g.event_time AS group_event_time,
            p.name AS project_name,p.location_name AS project_location
        FROM source_videos v
        LEFT JOIN location_groups g ON g.id=v.location_group_id
        JOIN projects p ON p.id=v.project_id
        WHERE (COALESCE(NULLIF(v.event_date,''),g.event_date)>=?
               AND COALESCE(NULLIF(v.event_date,''),g.event_date)<?)
           OR COALESCE(NULLIF(v.event_date,''),g.event_date) IN ({legacy_placeholders})
        ORDER BY v.id""", (lower, upper, *legacy_dates))

    rows_by_window: dict[int, list[dict]] = {}
    matching_video_ids: set[int] = set()
    for row in sibling_rows:
        metadata = {
            **_metadata_dict(row.get("source_meta_json")),
            **_metadata_dict(row.get("metadata_json")),
        }
        row_date = row.get("event_date") or row.get("group_event_date")
        row_time = row.get("event_time") or row.get("group_event_time")
        stamp = _event_stamp(row_date, row_time, metadata, timezone_name)
        if stamp is None:
            continue
        stamp = stamp.astimezone(zone)
        if stamp.date().isoformat() != day:
            continue

        try:
            if registered_nodes_for_values and canonical_node_key:
                names = registered_nodes_for_values(
                    row.get("location_name"), row.get("project_location"), row.get("project_name"),
                    row.get("filename"), row.get("source_meta_json"), row.get("metadata_json"), cfg=cfg)
                keys = {canonical_node_key(name, cfg) for name in names}
                keys.discard("")
            else:
                keys = set()
        except Exception:
            keys = set()
        if not keys:
            fallback = row.get("location_name") or row.get("project_location") or row.get("project_name")
            keys = {site_key(fallback)} if site_key(fallback) else set()
        if len(keys) != 1 or len(current_keys & keys) != 1:
            continue
        ident = int(row["id"])
        matching_video_ids.add(ident)
        source_identity = (metadata.get("youtube_video_id") or metadata.get("video_id")
                           or metadata.get("source_id"))
        if source_identity:
            source_identity = str(source_identity).strip().casefold()
        elif row.get("path"):
            source_identity = os.path.normcase(os.path.abspath(str(row["path"])))
        else:
            source_identity = f"source:{ident}"
        window_index = int(stamp.hour) // configured_hours
        rows_by_window.setdefault(window_index, []).append({
            "video_id": ident, "event_time": stamp.isoformat(),
            "source_path": row.get("path"), "source_identity": source_identity,
            "metadata": metadata, "hour": int(stamp.hour),
        })

    if int(video_id) not in matching_video_ids:
        current_identity = (current_meta.get("youtube_video_id") or current_meta.get("video_id")
                           or current_meta.get("source_id"))
        if current_identity:
            current_identity = str(current_identity).strip().casefold()
        elif source.get("path"):
            current_identity = os.path.normcase(os.path.abspath(str(source["path"])))
        else:
            current_identity = f"source:{video_id}"
        rows_by_window.setdefault(current_window_index, []).append({
            "video_id": int(video_id), "event_time": current_stamp.isoformat(),
            "source_path": source.get("path"), "source_identity": current_identity,
            "metadata": current_meta, "hour": current_hour,
        })
        matching_video_ids.add(int(video_id))

    ids = sorted(matching_video_ids)
    placeholders = ",".join("?" for _ in ids)
    job_rows = db.query(
        f"""SELECT id,video_id,status,started_at,finished_at FROM analysis_jobs
            WHERE video_id IN ({placeholders})
            ORDER BY COALESCE(finished_at,started_at) DESC,id DESC""",
        tuple(ids),
    ) if ids else []
    jobs_by_video: dict[int, list[dict]] = {}
    for row in job_rows:
        jobs_by_video.setdefault(int(row["video_id"]), []).append({
            "id": int(row["id"]), "status": str(row.get("status") or "").lower(),
        })

    candidate_rows = db.query(
        f"""SELECT c.* FROM candidate_segments c
            JOIN analysis_jobs a ON a.id=c.analysis_job_id
            WHERE c.video_id IN ({placeholders}) AND c.deleted=0 AND a.status='done'
            ORDER BY c.video_id,c.analysis_job_id,c.id""",
        tuple(ids),
    ) if ids else []
    candidates_by_video_job: dict[tuple[int, int], list[dict]] = {}
    for candidate in candidate_rows:
        key = (int(candidate.get("video_id") or 0), int(candidate.get("analysis_job_id") or 0))
        candidates_by_video_job.setdefault(key, []).append(candidate)

    now_local = datetime.now(zone)
    if day_date < now_local.date():
        expected_completed_windows = window_count
    elif day_date == now_local.date():
        expected_completed_windows = min(window_count, now_local.hour // configured_hours)
    else:
        expected_completed_windows = 0

    slots = []
    scored_by_window: dict[int, dict] = {}
    for window_index in range(window_count):
        window_start_hour = window_index * configured_hours
        window_end_hour = window_start_hour + configured_hours
        source_entries = rows_by_window.get(window_index, [])
        unique_entries = _unique_source_groups(source_entries)
        scored_sources = []
        analysis_states = []
        for identity, identity_entries in unique_entries.items():
            identity_scores = []
            for entry in identity_entries:
                ident = int(entry["video_id"])
                jobs = jobs_by_video.get(ident, [])
                latest = jobs[0] if jobs else None
                latest_state = str((latest or {}).get("status") or "not_started")
                analysis_states.append(latest_state)
                if latest_state in {"queued", "running", "pending", "processing", "retry", "waiting"}:
                    continue
                completed = next((job for job in jobs if job.get("status") == "done"), None)
                if not completed:
                    continue
                score, count = _candidate_mean(
                    candidates_by_video_job.get((ident, int(completed["id"])), [])
                )
                if score is not None:
                    identity_scores.append({
                        "window_index": window_index,
                        "window_start_hour": window_start_hour,
                        "window_end_hour": window_end_hour,
                        "hour": window_start_hour,
                        "reference_score": round(score, 4),
                        "qualified_candidate_count": count,
                        "video_id": ident,
                        "source_identity": identity,
                        "used_prior_completed_analysis": bool(latest and int(latest["id"]) != int(completed["id"])),
                    })
            if identity_scores:
                scored_sources.append(max(identity_scores, key=lambda item: (
                    item["reference_score"], item["qualified_candidate_count"], -item["video_id"]
                )))

        if scored_sources:
            # Median makes a 2–3 hour window robust to one unusually strong/weak report.
            aggregate_score = float(median([float(item["reference_score"]) for item in scored_sources]))
            best_source = max(scored_sources, key=lambda item: (
                item["reference_score"], item["qualified_candidate_count"], -item["video_id"]
            ))
            state = "scored"
            scored_by_window[window_index] = {
                "window_index": window_index, "window_start_hour": window_start_hour,
                "window_end_hour": window_end_hour, "hour": window_start_hour,
                "window_label": f"{window_start_hour:02d}:00–{window_end_hour:02d}:00",
                "reference_score": round(aggregate_score, 4),
                "qualified_candidate_count": sum(int(item["qualified_candidate_count"]) for item in scored_sources),
                "source_count": len(unique_entries), "scored_source_count": len(scored_sources),
                "video_id": best_source["video_id"],
                "source_video_ids": [int(item["video_id"]) for item in scored_sources],
                "used_prior_completed_analysis": any(item["used_prior_completed_analysis"] for item in scored_sources),
            }
        elif not source_entries:
            state = "missing_source" if window_index < expected_completed_windows else "future"
        elif any(value in {"queued", "running", "pending", "processing", "retry", "waiting"} for value in analysis_states):
            state = "analysis_pending"
        elif any(value in {"not_started", ""} for value in analysis_states):
            state = "analysis_not_started"
        elif any(value in {"failed", "error", "cancelled"} for value in analysis_states):
            state = "analysis_failed"
        elif any(value == "done" for value in analysis_states):
            state = "analysed_no_qualified_candidates"
        else:
            state = "analysis_not_started"

        aggregate = scored_by_window.get(window_index, {})
        slots.append({
            "window_index": window_index, "window_start_hour": window_start_hour,
            "window_end_hour": window_end_hour, "window_hours": configured_hours,
            "window_label": f"{window_start_hour:02d}:00–{window_end_hour:02d}:00",
            "hour": window_start_hour, "state": state,
            "source_count": len(unique_entries), "raw_source_rows": len(source_entries),
            "duplicate_source_rows": max(0, len(source_entries) - len(unique_entries)),
            "scored_source_count": int(aggregate.get("scored_source_count") or 0),
            "scored": bool(aggregate), "best_reference_score": aggregate.get("reference_score"),
            "video_id": aggregate.get("video_id") or (source_entries[0]["video_id"] if source_entries else None),
            "source_video_ids": aggregate.get("source_video_ids", []),
            "used_prior_completed_analysis": bool(aggregate.get("used_prior_completed_analysis")),
            "latest_analysis_states": sorted(set(analysis_states)),
            "multiple_sources": len(unique_entries) > 1,
        })

    peer_windows = [item for index, item in scored_by_window.items()
                    if index != current_window_index and index < expected_completed_windows]
    peer_windows.sort(key=lambda item: (-item["reference_score"], item["window_start_hour"]))
    expected_peer_windows = max(
        0, expected_completed_windows -
        (1 if current_window_index < expected_completed_windows else 0)
    )
    confidence, peer_coverage_ratio = _coverage_confidence(len(peer_windows), expected_peer_windows)
    reference_scores = [float(item["reference_score"]) for item in peer_windows]
    past_slots = [slot for slot in slots if int(slot["window_index"]) < expected_completed_windows]
    missing_windows = [int(slot["window_start_hour"]) for slot in past_slots if slot["state"] == "missing_source"]
    pending_windows = [int(slot["window_start_hour"]) for slot in past_slots
                       if slot["state"] in {"analysis_pending", "analysis_not_started"}]
    unscored_windows = [int(slot["window_start_hour"]) for slot in past_slots if slot["state"] in {
        "analysed_no_qualified_candidates", "analysis_failed"}]
    source_windows = sum(1 for slot in past_slots if slot["source_count"] > 0)
    scored_windows = sum(1 for slot in past_slots if slot["scored"])
    coverage = {
        "policy": "adaptive_local_observation_windows",
        "timezone": timezone_name,
        "window_hours": configured_hours,
        "window_count_per_day": window_count,
        "expected_completed_windows": expected_completed_windows,
        "expected_peer_windows": expected_peer_windows,
        "source_windows": source_windows,
        "scored_windows": scored_windows,
        "missing_windows": missing_windows,
        "pending_windows": pending_windows,
        "unscored_windows": unscored_windows,
        "coverage_ratio": round((scored_windows / expected_completed_windows), 4)
                          if expected_completed_windows else None,
        "peer_coverage_ratio": round(peer_coverage_ratio, 4),
        "confidence": confidence,
        "slots": slots,
        "missing_windows_are_not_zero_scores": True,
        # Backwards-compatible aliases for existing dashboards and old clients.
        "expected_completed_hours": expected_completed_windows,
        "expected_peer_hours": expected_peer_windows,
        "source_hours": source_windows,
        "scored_hours": scored_windows,
        "missing_hours": missing_windows,
        "pending_hours": pending_windows,
        "unscored_hours": unscored_windows,
        "missing_hours_are_not_zero_scores": True,
    }
    return {
        "available": bool(reference_scores),
        "event_date": day,
        "current_hour": current_hour,
        "current_window_index": current_window_index,
        "current_window_start_hour": current_window_start,
        "window_hours": configured_hours,
        "observed_other_windows": len(peer_windows),
        "observed_other_hours": len(peer_windows),
        "reference_median_score": round(median(reference_scores), 4) if reference_scores else None,
        "reference_mean_score": round(sum(reference_scores) / len(reference_scores), 4) if reference_scores else None,
        "windows": peer_windows,
        "hours": peer_windows,  # compatibility alias; each row now represents a window
        "hourly_coverage": coverage,
        "window_coverage": coverage,
        "method": "persisted_candidate_scores_only",
        "visual_reanalysis_performed": False,
        "reason": (
            f"Dibandingkan dengan {len(peer_windows)} jendela lain ({configured_hours} jam/jendela) "
            f"yang memiliki skor tersimpan; coverage {scored_windows}/{expected_completed_windows}, "
            f"missing {len(missing_windows)}, pending {len(pending_windows)}, "
            f"tanpa kandidat lolos/gagal {len(unscored_windows)}. Jendela kosong tidak diberi skor nol."
            if reference_scores else
            f"Belum ada jendela lain ({configured_hours} jam/jendela) dengan skor kandidat tersimpan. "
            "Jendela kosong/pending tidak diperlakukan sebagai skor nol."
        ),
    }

def evaluate_duration_options(candidates: list[dict], template: dict, route: dict,
                              trip_mode: str, settings: dict,
                              daily_reference: dict | None = None) -> dict:
    options: list[dict] = []
    reference = daily_reference or {}
    reference_median = reference.get("reference_median_score")
    peer_count = int(reference.get("observed_other_hours") or 0)
    hourly_coverage = reference.get("hourly_coverage") if isinstance(reference.get("hourly_coverage"), dict) else {}
    confidence = str(hourly_coverage.get("confidence") or "medium")
    compare_day = bool(reference.get("available") and peer_count >= 3
                       and reference_median is not None and confidence in {"medium", "high"})
    current_window_index = reference.get("current_window_index")
    current_hour = reference.get("current_hour")
    current_slot = next((slot for slot in hourly_coverage.get("slots", [])
                         if ((current_window_index is not None
                              and int(slot.get("window_index", -1)) == int(current_window_index))
                             or (current_window_index is None and current_hour is not None
                                 and int(slot.get("hour", -1)) == int(current_hour)))), None)
    # Multiple source videos are valid evidence inside a wider observation window;
    # only the legacy explicit conflict state keeps automatic rendering on hold.
    current_slot_conflict = bool(current_slot and current_slot.get("state") == "multiple_sources")

    for target in DURATION_OPTIONS:
        result = selection_service.select_segments(
            candidates, template, route, trip_mode, target, settings, available_only=True
        )
        report = result.get("report") or {}
        segments = result.get("segments") or []
        by_id = {str(item.get("id")): item for item in candidates if item.get("id") is not None}
        weighted_quality = 0.0
        weighted_seconds = 0.0
        covered_slots: set[tuple[str, str]] = set()
        for segment in segments:
            candidate = by_id.get(str(segment.get("candidate_id")))
            if not candidate:
                continue
            try:
                seconds = max(0.0, float(segment.get("allocated") or
                                         (float(segment.get("end") or 0) - float(segment.get("start") or 0))))
                score = selection_service.candidate_score(candidate)
            except (TypeError, ValueError, OverflowError):
                continue
            if seconds <= 0 or score < 0:
                continue
            weighted_quality += max(0.0, min(1.0, float(score))) * seconds
            weighted_seconds += seconds
            covered_slots.add((str(segment.get("direction") or ""), str(segment.get("point_code") or "")))
        quality = weighted_quality / weighted_seconds if weighted_seconds else 0.0
        selected_seconds = float(report.get("total") or 0.0)
        clip_coverage = min(1.0, selected_seconds / float(target)) if target else 0.0
        slots = report.get("slots") or []
        available_slots = max(1, len(slots))
        point_coverage = min(1.0, len(covered_slots) / available_slots)
        # The persisted candidate quality remains dominant. When at least three
        # peer hours exist, the day reference gently favours longer cuts only if
        # this hour's saved evidence is stronger than its same-node/day median.
        duration_cost = 0.015 * ((target - 15) / 45.0)
        daily_delta = (quality - float(reference_median)) if compare_day else 0.0
        daily_adjustment = max(-0.03, min(0.03, daily_delta * 0.08)) * ((target - 15) / 45.0)
        score = (0.72 * quality) + (0.18 * clip_coverage) + (0.10 * point_coverage) - duration_cost + daily_adjustment
        valid = bool(segments) and weighted_seconds > 0
        options.append({
            "duration_seconds": target,
            "score": round(max(0.0, min(1.0, score)), 4),
            "mean_candidate_score": round(quality, 4),
            "coverage_ratio": round(clip_coverage, 4),
            "template_point_coverage": round(point_coverage, 4),
            "daily_reference_delta": round(daily_delta, 4) if compare_day else None,
            "daily_adjustment": round(daily_adjustment, 4),
            "selected_segment_count": len(segments),
            "selected_seconds": round(selected_seconds, 3),
            "qualified": valid,
            "warnings": list(report.get("warnings") or [])[:5],
        })
    qualified = [item for item in options if item["qualified"]]
    # Stable tie-break: prefer the shorter duration when evidence is equivalent.
    best = max(qualified, key=lambda item: (item["score"], -item["duration_seconds"])) if qualified else None
    recommended = int(best["duration_seconds"]) if best else 15
    return {
        "policy": "saved_candidate_scores_only",
        "visual_reanalysis_performed": False,
        "options": options,
        "daily_comparison": reference,
        "daily_comparison_confidence": confidence if compare_day else ("insufficient" if not peer_count else confidence),
        "daily_coverage": hourly_coverage,
        "eligible_for_automatic_duration": bool(best) and not current_slot_conflict,
        "requires_operator_review": not bool(best) or current_slot_conflict,
        "current_hour_multiple_sources": current_slot_conflict,
        "recommended_duration_seconds": recommended,
        "reason": ("Opsi durasi dinilai dari skor kandidat tersimpan, coverage template, dan quality gate. "
                   + (f"Skor juga dibandingkan dengan jendela {int(reference.get('window_hours') or 1)} jam lain pada simpul/tanggal yang sama (≥3 jendela pembanding). "
                      if compare_day else "Referensi lintas jendela belum cukup; pembobotan memakai skor jendela ini saja. ")
                   + ("Jendela ini memiliki konflik sumber yang belum terselesaikan; auto-render ditahan untuk review operator. "
                      if current_slot_conflict else "")
                   + "Tidak ada analisis visual ulang."
                   if best else "Belum ada kandidat yang lolos untuk penilaian durasi; gunakan default 15 detik sebagai tampilan saja dan review operator."),
    }
