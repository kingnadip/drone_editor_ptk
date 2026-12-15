"""Automatic rolling multi-day compilation from persisted, QA-published hourly segments.

Selection reuses saved candidate scores only. Missing observation windows are
skipped (never assigned zero), and the output is capped by a hard duration budget.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from ..core.config import paths
from ..database import db
from ..compiler import media as compiler_media, render as compiler_render, store as compiler_store
from . import daily_monitoring as dm
from . import duration_scoring, hourly_production, multipc, monitoring_dashboard, timeline_service

log = logging.getLogger("dvp.rolling-compilation")
_STOP = threading.Event()
_THREAD = None
_LOCK = threading.RLock()
_ACTIVE = set()
_LAST_TICK = {}


def _root() -> Path:
    path = paths.data / "monitoring" / "rolling_compilation"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _node_key(node: str) -> str:
    import hashlib
    return hashlib.sha256(str(node or "").casefold().encode("utf-8")).hexdigest()[:16]


def policy() -> dict:
    default = {
        "schema": 1, "enabled": True, "days": 20, "max_duration_seconds": 1800,
        "minimum_observed_days": 10, "minimum_score": 0.45, "transition_seconds": 0.25,
        "check_interval_seconds": 3600, "max_active_jobs": 3, "max_new_jobs_per_tick": 3,
        "resolution": 1080, "fps": 30,
    }
    path = paths.data / "monitoring" / "rolling_compilation.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            default.update(saved)
    except (OSError, ValueError, TypeError):
        pass
    default["enabled"] = default.get("enabled") is True
    default["days"] = max(1, min(60, int(default.get("days") or 20)))
    default["max_duration_seconds"] = max(60, min(1800, int(default.get("max_duration_seconds") or 1800)))
    default["minimum_observed_days"] = max(1, min(default["days"], int(default.get("minimum_observed_days") or 10)))
    default["minimum_score"] = max(0.0, min(1.0, float(default.get("minimum_score") or 0.45)))
    default["transition_seconds"] = max(0.12, min(0.5, float(default.get("transition_seconds") or 0.25)))
    default["check_interval_seconds"] = max(300, min(3600, int(default.get("check_interval_seconds") or 3600)))
    default["max_active_jobs"] = max(1, min(3, int(default.get("max_active_jobs") or 3)))
    default["max_new_jobs_per_tick"] = max(1, min(3, int(default.get("max_new_jobs_per_tick") or 3)))
    default["resolution"] = 1080
    default["fps"] = max(24, min(60, int(default.get("fps") or 30)))
    return default


def configure(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Kebijakan kompilasi 20 hari tidak valid.")
    current = policy()
    updated = {**current, **value, "schema": 1}
    updated["enabled"] = updated.get("enabled") is True
    updated["days"] = max(1, min(60, int(updated.get("days") or 20)))
    updated["max_duration_seconds"] = max(60, min(1800, int(updated.get("max_duration_seconds") or 1800)))
    updated["minimum_observed_days"] = max(1, min(updated["days"], int(updated.get("minimum_observed_days") or 10)))
    updated["minimum_score"] = max(0.0, min(1.0, float(updated.get("minimum_score") or 0.45)))
    updated["transition_seconds"] = max(0.12, min(0.5, float(updated.get("transition_seconds") or 0.25)))
    updated["check_interval_seconds"] = max(300, min(3600, int(updated.get("check_interval_seconds") or 3600)))
    updated["max_active_jobs"] = max(1, min(3, int(updated.get("max_active_jobs") or 3)))
    updated["max_new_jobs_per_tick"] = max(1, min(3, int(updated.get("max_new_jobs_per_tick") or 3)))
    updated["resolution"] = 1080
    updated["fps"] = max(24, min(60, int(updated.get("fps") or 30)))
    path = paths.data / "monitoring" / "rolling_compilation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)
    return updated


def _load_state(node: str) -> dict:
    path = _root() / f"{_node_key(node)}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_state(node: str, payload: dict) -> None:
    path = _root() / f"{_node_key(node)}.json"
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(temporary, path)


def _score_video(video_id: int, cache: dict[int, dict]) -> dict:
    if int(video_id) in cache:
        return cache[int(video_id)]
    jobs = db.query(
        "SELECT id,status FROM analysis_jobs WHERE video_id=? ORDER BY COALESCE(finished_at,started_at) DESC,id DESC",
        (int(video_id),),
    )
    latest = next((row for row in jobs if str(row.get("status") or "").lower() == "done"), None)
    if not latest:
        result = {"score": None, "candidate_count": 0, "analysis_job_id": None}
    else:
        candidates = timeline_service.list_candidates(int(video_id), include_deleted=False)
        candidates = [row for row in candidates if int(row.get("analysis_job_id") or 0) == int(latest["id"])]
        score, count = duration_scoring._candidate_mean(candidates)
        result = {"score": score, "candidate_count": count, "analysis_job_id": int(latest["id"])}
    cache[int(video_id)] = result
    return result



def _prefetch_scores(video_ids, cache: dict[int, dict]) -> None:
    """Batch-load the latest completed analysis and candidate rows for many videos."""
    ids = sorted({int(value) for value in video_ids if int(value or 0) > 0})
    if not ids:
        return
    jobs_by_video: dict[int, list[dict]] = {}
    for offset in range(0, len(ids), 350):
        chunk = ids[offset:offset + 350]
        placeholders = ",".join("?" for _ in chunk)
        rows = db.query(
            f"""SELECT id,video_id,status,started_at,finished_at FROM analysis_jobs
                WHERE video_id IN ({placeholders})
                ORDER BY COALESCE(finished_at,started_at) DESC,id DESC""",
            tuple(chunk),
        )
        for row in rows:
            jobs_by_video.setdefault(int(row["video_id"]), []).append(row)
    latest_job_ids = {}
    for video_id, jobs in jobs_by_video.items():
        completed = next((job for job in jobs if str(job.get("status") or "").lower() == "done"), None)
        if completed:
            latest_job_ids[video_id] = int(completed["id"])
        else:
            cache[video_id] = {"score": None, "candidate_count": 0, "analysis_job_id": None}
    by_video: dict[int, list[dict]] = {}
    job_ids = sorted(set(latest_job_ids.values()))
    for offset in range(0, len(job_ids), 350):
        chunk = job_ids[offset:offset + 350]
        placeholders = ",".join("?" for _ in chunk)
        rows = db.query(
            f"""SELECT c.* FROM candidate_segments c
                JOIN analysis_jobs a ON a.id=c.analysis_job_id
                WHERE c.analysis_job_id IN ({placeholders}) AND COALESCE(c.deleted,0)=0
                  AND a.status='done'
                ORDER BY c.video_id,c.analysis_job_id,c.id""",
            tuple(chunk),
        )
        for row in rows:
            candidate = timeline_service._cand_public(row)
            by_video.setdefault(int(candidate.get("video_id") or 0), []).append(candidate)
    for video_id, job_id in latest_job_ids.items():
        score, count = duration_scoring._candidate_mean(by_video.get(video_id, []))
        cache[video_id] = {"score": score, "candidate_count": count, "analysis_job_id": job_id}
    for video_id in ids:
        cache.setdefault(video_id, {"score": None, "candidate_count": 0, "analysis_job_id": None})


def _published_rows(start_day: date, end_day: date) -> list[dict]:
    with closing(hourly_production._connect()) as con:
        rows = con.execute(
            """SELECT * FROM hourly_segments
               WHERE event_date>=? AND event_date<=? AND status='published'
                 AND segment_path IS NOT NULL AND segment_path!=''
               ORDER BY node,event_date,hour""",
            (start_day.isoformat(), end_day.isoformat()),
        ).fetchall()
    return [dict(row) for row in rows]


def _source_groups(start_day: date, end_day: date):
    cfg = dm.config()
    names, aliases = dm.lookup(cfg)
    start = start_day
    end = end_day
    groups, unmatched, unknown = dm._records(start, end, cfg, aliases)
    eligible = dm._eligible_groups(groups, {"qa_only": True})
    return cfg, names, groups, eligible, unmatched, unknown


def build_plan(node: str, *, end_date: str | date | None = None, days: int | None = None,
               max_duration_seconds: int | None = None, window_hours: int | None = None,
               minimum_score: float | None = None, _rows: list[dict] | None = None,
               _groups=None, _score_cache: dict[int, dict] | None = None) -> dict:
    cfg = policy()
    days = max(1, min(60, int(days or cfg["days"])))
    budget = max(60, min(1800, int(max_duration_seconds or cfg["max_duration_seconds"])))
    window_hours = (hourly_production.policy().get("duration_comparison_window_hours", 1)
                    if window_hours is None else window_hours)
    window_hours = int(window_hours) if int(window_hours) in (1, 2, 3) else 1
    minimum_score = cfg["minimum_score"] if minimum_score is None else max(0.0, min(1.0, float(minimum_score)))
    monitor_cfg = dm.config()
    zone = ZoneInfo(str(monitor_cfg.get("timezone") or "Asia/Jakarta"))
    if end_date is None:
        end_day = datetime.now(zone).date() - timedelta(days=1)
    elif isinstance(end_date, date):
        end_day = end_date
    else:
        end_day = date.fromisoformat(str(end_date)[:10])
    start_day = end_day - timedelta(days=days - 1)
    rows = _rows if _rows is not None else _published_rows(start_day, end_day)
    if _groups is None:
        _cfg, names, groups, eligible, unmatched, unknown = _source_groups(start_day, end_day)
    else:
        _cfg, names, groups, eligible, unmatched, unknown = _groups
    cache = _score_cache if _score_cache is not None else {}

    node_key = monitoring_dashboard.canonical_node_key(node, monitor_cfg)
    group_index = {
        (monitoring_dashboard.canonical_node_key(key[0], monitor_cfg), str(key[1]), int(key[2])): value
        for key, value in groups.items()
    }
    eligible_index = {
        (monitoring_dashboard.canonical_node_key(key[0], monitor_cfg), str(key[1]), int(key[2])): value
        for key, value in eligible.items()
    }
    selected_candidates = []
    for published in rows:
        if str(published.get("node") or "").casefold() != str(node).casefold():
            continue
        day = str(published.get("event_date") or "")
        hour = int(published.get("hour") or 0)
        if not (start_day.isoformat() <= day <= end_day.isoformat()):
            continue
        path = Path(str(published.get("segment_path") or ""))
        if not path.is_file():
            continue
        try:
            if published.get("sha256") and hourly_production._cached_sha(path) != published["sha256"]:
                continue
        except OSError:
            continue

        # Verify that the published hourly render still corresponds to exactly one
        # current QA-ready source. This prevents stale hourly segments being scored
        # against a different video that arrived later in the same hour.
        matched_group = group_index.get((node_key, day, hour))
        raw_items = list((matched_group or {}).values())
        qa_items = list(eligible_index.get((node_key, day, hour), {}).values())
        if not qa_items or hourly_production._has_multiple_unique_sources(raw_items):
            continue
        slot, ready_items = dm._slot({str(item.get("identity") or item.get("id")): item for item in qa_items}, hour)
        if len(ready_items) != 1:
            continue
        source_item = ready_items[0]
        signature = hourly_production._signature(ready_items, hourly_production.policy())
        if signature != published.get("signature"):
            continue
        video_id = int(source_item.get("id") or 0)
        if video_id <= 0:
            continue
        score_info = _score_video(video_id, cache)
        score = score_info.get("score")
        if score is None or float(score) < minimum_score:
            continue
        window_start = (hour // window_hours) * window_hours
        selected_candidates.append({
            "node": node, "event_date": day, "hour": hour,
            "window_start_hour": window_start, "window_end_hour": window_start + window_hours,
            "window_hours": window_hours, "video_id": video_id,
            "source_filename": source_item.get("filename"),
            "segment_path": str(path), "sha256": published.get("sha256"),
            "duration_seconds": float(published.get("duration") or hourly_production._duration(path)),
            "score": round(float(score), 4), "candidate_count": int(score_info.get("candidate_count") or 0),
            "analysis_job_id": score_info.get("analysis_job_id"),
            "source_identity": source_item.get("identity"),
        })

    # A wider reporting window may contain more than one hourly publication.
    # Keep the best-scoring published hour in that window, with a deterministic tie-break.
    best_by_window = {}
    for item in selected_candidates:
        key = (item["event_date"], item["window_start_hour"])
        previous = best_by_window.get(key)
        rank = (item["score"], item["candidate_count"], -item["hour"], -item["video_id"])
        if previous is None or rank > (
            previous["score"], previous["candidate_count"], -previous["hour"], -previous["video_id"]
        ):
            best_by_window[key] = item

    by_day: dict[str, list[dict]] = {}
    for item in best_by_window.values():
        by_day.setdefault(item["event_date"], []).append(item)
    for values in by_day.values():
        values.sort(key=lambda item: (-item["score"], item["window_start_hour"], item["hour"], item["video_id"]))

    transition = float(cfg["transition_seconds"])
    selected = []
    total_duration = 0.0
    max_rank = max((len(values) for values in by_day.values()), default=0)
    for rank in range(max_rank):
        for day in sorted(by_day):
            values = by_day[day]
            if rank >= len(values):
                continue
            item = dict(values[rank])
            source_duration = max(0.0, float(item["duration_seconds"]))
            if source_duration <= 0.5:
                continue
            overlap = transition if selected else 0.0
            remaining_source_budget = budget - total_duration + overlap
            if remaining_source_budget <= 0.5:
                continue
            take = min(source_duration, remaining_source_budget)
            if take < 3.0:
                continue
            item["selected_duration_seconds"] = round(take, 3)
            item["trimmed_to_budget"] = bool(take + 0.001 < source_duration)
            selected.append(item)
            total_duration += take - overlap
            if total_duration >= budget - 0.001:
                break
        if total_duration >= budget - 0.001:
            break

    observed_days = sorted({item["event_date"] for item in best_by_window.values()})
    missing_days = [ (start_day + timedelta(days=index)).isoformat()
                    for index in range(days)
                    if (start_day + timedelta(days=index)).isoformat() not in observed_days ]
    signature_payload = {
        "node": node, "start_date": start_day.isoformat(), "end_date": end_day.isoformat(),
        "window_hours": window_hours, "budget": budget, "minimum_score": minimum_score,
        "selected": [{"date": item["event_date"], "hour": item["hour"], "video_id": item["video_id"],
                      "sha256": item["sha256"], "score": item["score"],
                      "duration": item["selected_duration_seconds"]} for item in selected],
    }
    signature = hashlib.sha256(json.dumps(signature_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {
        "node": node, "start_date": start_day.isoformat(), "end_date": end_day.isoformat(),
        "days_requested": days, "observed_days": len(observed_days), "observed_day_dates": observed_days,
        "missing_days": missing_days, "window_hours": window_hours,
        "windows_per_day": 24 // window_hours, "max_duration_seconds": budget,
        "total_duration_seconds": round(total_duration, 3), "selected_count": len(selected),
        "available_window_count": len(best_by_window), "excluded_low_score_or_invalid_count": max(0, len(selected_candidates) - len(best_by_window)),
        "minimum_score": minimum_score, "transition_seconds_per_join": transition,
        "selected": selected, "signature": signature,
        "visual_reanalysis_performed": False, "score_source": "persisted_completed_analysis_only",
        "missing_windows_are_not_zero_scores": True,
        "message": (f"{len(selected)} segmen dipilih dari {len(observed_days)}/{days} hari; "
                    f"durasi akhir direncanakan {total_duration:.1f}/{budget}s. "
                    "Hari/jendela tanpa laporan dilewati, bukan diberi skor nol."),
    }


def _create_project(plan: dict) -> dict:
    selected = list(plan.get("selected") or [])
    if not selected:
        raise ValueError("Belum ada segmen QA dengan skor tersimpan yang memenuhi ambang untuk kompilasi 20 hari.")
    transition = float(plan.get("transition_seconds_per_join") or 0.25)
    rendered_duration = float(plan.get("total_duration_seconds") or 0)
    project = compiler_store.create_project(
        f"Rolling {plan['days_requested']}D · {plan['node']} · {plan['start_date']}–{plan['end_date']}",
        {"aspect": "original", "fps": 30, "length": rendered_duration,
         "location_name": plan["node"], "node_name": plan["node"],
         "event_date": plan["end_date"], "comparison": False},
    )
    project["settings"].update({"location_name": plan["node"], "node_name": plan["node"],
                                "event_date": plan["end_date"], "comparison": False})
    media_rows = []
    clips = []
    raw_cursor = 0.0
    for index, item in enumerate(selected):
        media = compiler_media.register_file(str(item["segment_path"]))
        media_rows.append(media)
        duration = float(item["selected_duration_seconds"])
        overlap_before = transition if index > 0 else 0.0
        overlap_after = transition if index < len(selected) - 1 else 0.0
        start = max(0.0, raw_cursor - index * transition)
        clips.append({
            "id": compiler_store.new_id("c"), "media_id": media["id"], "track": "V1",
            "start": start, "duration": duration, "in": 0.0,
            "scale": 1.0, "x": 0.5, "y": 0.5, "opacity": 1.0, "volume": 1.0,
            "transition": "crossfade" if overlap_before else "none",
            "transition_duration": transition if overlap_before else 0.0,
            "video_fade_in": overlap_before, "video_fade_out": overlap_after,
            "rolling_source_date": item["event_date"], "rolling_source_hour": item["hour"],
            "rolling_source_video_id": item["video_id"], "rolling_saved_score": item["score"],
        })
        raw_cursor += duration
    project["media"] = media_rows
    project["clips"] = clips
    project = compiler_store.save_project(project)
    export = {"resolution": "1080", "fps": 30, "codec": "h264", "quality": "very_high",
              "filename": f"Rolling_{plan['days_requested']}D_{_node_key(plan['node'])}_{plan['end_date']}"}
    job = compiler_render.start_render(project["id"], export, None)
    return {"project_id": project["id"], "render_job_id": job.get("id"),
            "render_status": job.get("status"), "render_job": job,
            "expected_duration_seconds": rendered_duration,
            "resolution_cap": "1080p", "transition_mode": "crossfade_overlap"}



def _active_render_count() -> int:
    active = 0
    for path in _root().glob("*.json"):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(state, dict):
            continue
        status_value = str(state.get("status") or "").lower()
        render_id = (state.get("render") or {}).get("render_job_id")
        if status_value == "preparing" and not render_id:
            try:
                age = time.time() - datetime.fromisoformat(
                    str(state.get("updated_at") or "").replace("Z", "+00:00")
                ).timestamp()
            except Exception:
                age = 0
            if age < 3600:
                active += 1
            continue
        if not render_id:
            continue
        try:
            job = compiler_render.get_job(render_id)
            if job.get("status") in {"queued", "running"}:
                active += 1
            elif job.get("status") in {"done", "failed", "cancelled", "interrupted"}:
                state["status"] = job.get("status")
                state["render_status"] = job.get("status")
                state["render"] = {**(state.get("render") or {}), "render_job": job}
                if state.get("node"):
                    _save_state(state["node"], state)
        except Exception:
            if status_value in {"queued", "running"}:
                active += 1
    return active


def run_once(*, node: str | None = None, end_date: str | None = None) -> dict:
    cfg = policy()
    if not cfg["enabled"]:
        return {"enabled": False, "queued": 0, "reason": "Kompilasi rolling dinonaktifkan."}
    monitor_cfg = dm.config()
    zone = ZoneInfo(str(monitor_cfg.get("timezone") or "Asia/Jakarta"))
    end_day = date.fromisoformat(end_date) if end_date else datetime.now(zone).date() - timedelta(days=1)
    start_day = end_day - timedelta(days=int(cfg["days"]) - 1)
    rows = _published_rows(start_day, end_day)
    if not rows:
        return {"enabled": True, "queued": 0, "reason": "Belum ada segmen per jam yang lolos QA pada periode ini."}
    active_before = _active_render_count()
    available_slots = max(0, int(cfg["max_active_jobs"]) - active_before)
    new_job_limit = min(available_slots, int(cfg["max_new_jobs_per_tick"]))
    if new_job_limit <= 0:
        return {"enabled": True, "queued": 0, "active_jobs": active_before,
                "reason": "Batas render rolling aktif tercapai; scheduler menunggu slot Compiler berikutnya."}
    _cfg, names, groups, eligible, unmatched, unknown = _source_groups(start_day, end_day)
    group_bundle = (_cfg, names, groups, eligible, unmatched, unknown)
    score_cache = {}
    all_video_ids = {
        int(item.get("id") or 0)
        for values in eligible.values() for item in values.values()
        if int(item.get("id") or 0) > 0
    }
    _prefetch_scores(all_video_ids, score_cache)
    nodes = sorted({str(row.get("node") or "") for row in rows if row.get("node")})
    if node:
        nodes = [value for value in nodes if value.casefold() == str(node).casefold()]
    queued = []
    skipped = []
    for name in nodes:
        if len(queued) >= new_job_limit:
            skipped.append({"node": name, "reason": "Batas render baru per siklus tercapai; akan dilanjutkan otomatis pada siklus berikutnya."})
            continue
        if not multipc.allows(name):
            skipped.append({"node": name, "reason": "Simpul dimiliki PC lain menurut Multi-PC."})
            continue
        with _LOCK:
            if name in _ACTIVE:
                skipped.append({"node": name, "reason": "Kompilasi simpul masih aktif."})
                continue
            _ACTIVE.add(name)
        try:
            plan = build_plan(name, end_date=end_day, days=cfg["days"],
                              max_duration_seconds=cfg["max_duration_seconds"],
                              _rows=rows, _groups=group_bundle, _score_cache=score_cache)
            if int(plan.get("observed_days") or 0) < int(cfg["minimum_observed_days"]):
                skipped.append({"node": name, "reason": "Hari pengamatan yang memiliki skor belum mencapai ambang minimum.",
                                "observed_days": plan.get("observed_days"),
                                "minimum_observed_days": cfg["minimum_observed_days"]})
                continue
            state = _load_state(name)
            if state.get("status") in {"queued", "running"}:
                render_id = (state.get("render") or {}).get("render_job_id")
                try:
                    current_job = compiler_render.get_job(render_id) if render_id else None
                    if current_job and current_job.get("status") == "done":
                        state.update({"status": "done", "render_status": "done",
                                      "render": {**(state.get("render") or {}), "render_job": current_job}})
                        _save_state(name, state)
                    elif current_job and current_job.get("status") in {"failed", "cancelled", "interrupted"}:
                        state.update({"status": current_job.get("status"), "render_status": current_job.get("status")})
                        _save_state(name, state)
                    else:
                        skipped.append({"node": name, "reason": "Render rolling compilation sebelumnya masih berjalan; antrean duplikat dicegah."})
                        continue
                except Exception:
                    skipped.append({"node": name, "reason": "Render sebelumnya belum dapat direkonsiliasi; duplikasi dicegah sementara."})
                    continue
            if state.get("status") == "preparing":
                try:
                    age = time.time() - float(datetime.fromisoformat(str(state.get("updated_at") or "").replace("Z","+00:00")).timestamp())
                except Exception:
                    age = 0
                if age < 3600:
                    skipped.append({"node": name, "reason": "Manifest kompilasi masih disiapkan; duplikasi dicegah."})
                    continue
            if state.get("signature") == plan.get("signature") and state.get("status") == "done":
                skipped.append({"node": name, "reason": "Manifest dan pilihan segmen belum berubah; render duplikat dicegah."})
                continue
            if not plan.get("selected"):
                skipped.append({"node": name, "reason": plan.get("message") or "Tidak ada segmen terpilih."})
                continue
            _save_state(name, {"node": name, "status": "preparing", "signature": plan["signature"],
                               "plan": plan, "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            rendered = _create_project(plan)
            result = {"node": name, "status": "queued", "signature": plan["signature"],
                      "plan": plan, "render": rendered,
                      "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            _save_state(name, result)
            queued.append({"node": name, "project_id": rendered["project_id"],
                           "render_job_id": rendered["render_job_id"],
                           "selected_count": plan["selected_count"],
                           "duration_seconds": plan["total_duration_seconds"]})
        except Exception as exc:
            log.exception("Rolling compilation gagal untuk %s", name)
            state = _load_state(name)
            state.update({"node": name, "status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:700]}",
                          "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            _save_state(name, state)
            skipped.append({"node": name, "reason": str(exc)[:300]})
        finally:
            with _LOCK:
                _ACTIVE.discard(name)
    return {"enabled": True, "period": {"start_date": start_day.isoformat(), "end_date": end_day.isoformat(),
            "days": cfg["days"]}, "window_hours": hourly_production.policy().get("duration_comparison_window_hours", 1),
            "queued": len(queued), "active_jobs_before": active_before,
            "active_job_limit": cfg["max_active_jobs"], "new_job_limit": new_job_limit,
            "jobs": queued, "skipped": skipped,
            "visual_reanalysis_performed": False}


def status() -> dict:
    cfg = policy()
    jobs = []
    for path in sorted(_root().glob("*.json"), key=lambda value: value.stat().st_mtime, reverse=True)[:100]:
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(item, dict):
                render = item.get("render") or {}
                render_id = render.get("render_job_id")
                if render_id:
                    try:
                        current = compiler_render.get_job(render_id)
                        item["render_status"] = current.get("status")
                        if current.get("status") == "done":
                            item["status"] = "done"
                        elif current.get("status") in {"failed", "cancelled", "interrupted"}:
                            item["status"] = current.get("status")
                        elif current.get("status") in {"queued", "running"}:
                            item["status"] = current.get("status")
                        item["render"] = {**render, "render_job": current}
                        if item.get("node"):
                            _save_state(item["node"], item)
                    except Exception:
                        pass
                jobs.append(item)
        except (OSError, ValueError, TypeError):
            continue
    return {"enabled": cfg["enabled"], "policy": cfg, "jobs": jobs,
            "scheduler_running": bool(_THREAD and _THREAD.is_alive()),
            "message": "Rolling compilation memilih skor tersimpan dari segmen QA, melewati slot kosong, dan membatasi output maksimal 30 menit."}


def start() -> bool:
    global _THREAD
    if os.environ.get("ADT_DISABLE_WORKER") == "1":
        return False
    if _THREAD and _THREAD.is_alive():
        return True
    _STOP.clear()
    def loop():
        while not _STOP.is_set():
            try:
                from .process_control import is_paused, is_stopping
                if not is_stopping() and not is_paused():
                    run_once()
            except Exception:
                log.exception("Rolling compilation scheduler gagal")
            _STOP.wait(policy()["check_interval_seconds"])
    _THREAD = threading.Thread(target=loop, name="dvp-rolling-compilation", daemon=True)
    _THREAD.start()
    return True


def stop() -> None:
    _STOP.set()
