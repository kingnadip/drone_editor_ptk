"""Batch processing: pembuatan batch, video, kelompok lokasi, kontrol antrean, laporan."""
from __future__ import annotations

import os
import json
import re
import shutil
import time
from datetime import datetime, date
from pathlib import Path
from typing import Any, BinaryIO

from ..core.config import (BATCH_STATUS_LABELS, CONCURRENCY_OPTIONS, DEFAULT_TRAFFIC, FINAL_DURATIONS,
                           ITEM_STATUS_LABELS, MAX_BATCH_VIDEOS, TRAFFIC_CONDITIONS, TRIP_MODES,
                           VIDEO_EXTENSIONS, paths)
from ..core.logging_setup import get_logger
from ..core.templates_config import detect_template, get_template, point_map, resolve_route
from ..database import db
from . import video_service
from .timeline_service import NotFound, ValidationError

log = get_logger("batch")


# ====================================================================== proyek
def create_project(name: str, template_code: str, description: str | None = None,
                   location_name: str | None = None) -> dict:
    if not name or not name.strip():
        raise ValidationError("Nama proyek wajib diisi.")
    if not get_template(template_code):
        raise ValidationError(f"Template '{template_code}' tidak dikenal.")
    canonical_location = _canonical_transport_location(location_name)
    project_name = _canonical_project_name(name, canonical_location)
    pid = db.insert("projects", {"name": project_name, "template_code": template_code,
                                 "description": description, "location_name": canonical_location,
                                 "created_at": db.now_iso(), "updated_at": db.now_iso()})
    (paths.projects / f"project_{pid:03d}").mkdir(parents=True, exist_ok=True)
    return get_project(pid)


def get_project(pid: int) -> dict:
    p = db.get("projects", pid)
    if not p:
        raise NotFound("Proyek tidak ditemukan")
    p["location_name"] = _canonical_transport_location(p.get("location_name"))
    p["batch_count"] = db.scalar("SELECT COUNT(*) FROM batch_jobs WHERE project_id=?", (pid,))
    p["video_count"] = db.scalar("SELECT COUNT(*) FROM source_videos WHERE project_id=?", (pid,))
    p["final_count"] = db.scalar("SELECT COUNT(*) FROM final_videos WHERE project_id=?", (pid,))
    p["export_count"] = db.scalar("""SELECT COUNT(*) FROM export_jobs e JOIN final_videos f ON f.id=e.final_video_id
                                     WHERE f.project_id=? AND e.kind='final' AND e.status='done'""", (pid,))
    t = get_template(p["template_code"])
    p["template_name"] = t["name"] if t else p["template_code"]
    return p


def list_projects() -> list[dict]:
    """Project list with grouped counters in one pass instead of four queries per project."""
    rows = db.query("""
        SELECT p.*, t.name AS template_name,
               COALESCE(bc.batch_count,0) AS batch_count,
               COALESCE(vc.video_count,0) AS video_count,
               COALESCE(fc.final_count,0) AS final_count,
               COALESCE(ec.export_count,0) AS export_count
        FROM projects p
        LEFT JOIN templates t ON t.code=p.template_code
        LEFT JOIN (SELECT project_id,COUNT(*) AS batch_count FROM batch_jobs GROUP BY project_id) bc
               ON bc.project_id=p.id
        LEFT JOIN (SELECT project_id,COUNT(*) AS video_count FROM source_videos GROUP BY project_id) vc
               ON vc.project_id=p.id
        LEFT JOIN (SELECT project_id,COUNT(*) AS final_count FROM final_videos GROUP BY project_id) fc
               ON fc.project_id=p.id
        LEFT JOIN (
            SELECT f.project_id,COUNT(*) AS export_count
            FROM export_jobs e JOIN final_videos f ON f.id=e.final_video_id
            WHERE e.kind='final' AND e.status='done'
            GROUP BY f.project_id
        ) ec ON ec.project_id=p.id
        ORDER BY p.id DESC
    """)
    for project in rows:
        project["location_name"] = _canonical_transport_location(project.get("location_name"))
        project["template_name"] = project.get("template_name") or project.get("template_code")
    return rows


def update_project(pid: int, changes: dict) -> dict:
    get_project(pid)
    upd = {k: changes[k] for k in ("name", "description") if k in changes}
    current_location = _canonical_transport_location(changes.get("location_name") if "location_name" in changes else get_project(pid).get("location_name"))
    if "name" in changes:
        upd["name"] = _canonical_project_name(changes.get("name"), current_location)
    if "location_name" in changes:
        upd["location_name"] = current_location
    if "template_code" in changes:
        if not get_template(changes["template_code"]):
            raise ValidationError("Template tidak dikenal.")
        upd["template_code"] = changes["template_code"]
    if upd:
        upd["updated_at"] = db.now_iso()
        db.update("projects", pid, upd)
    return get_project(pid)


# ====================================================================== batch
def create_batch(project_id: int, name: str | None, final_duration: int, trip_mode: str,
                 concurrency: int | None = None, metadata_mode: str = "shared",
                 template_code: str | None = None, route: dict | None = None) -> dict:
    project = get_project(project_id)
    if final_duration not in FINAL_DURATIONS:
        raise ValidationError("Durasi tiap video hasil harus kelipatan 5 detik, antara 15 dan 60 detik.")
    if trip_mode not in TRIP_MODES:
        raise ValidationError("Mode perjalanan harus 'outbound' (pergi saja) atau 'round_trip' (pergi dan kembali).")
    if metadata_mode not in ("shared", "per_final"):
        raise ValidationError("Mode metadata harus 'shared' atau 'per_final'.")
    tcode = template_code or project["template_code"]
    tmpl = get_template(tcode)
    if not tmpl:
        raise ValidationError("Template tidak dikenal.")
    if route:
        resolve_route(tmpl, route)  # validasi
    conc = concurrency or 1
    if conc not in CONCURRENCY_OPTIONS:
        raise ValidationError("Concurrency harus 1, 2, atau 3 (nilai 4 hanya diterima untuk kompatibilitas batch lama).")
    # A batch is a single project and is deliberately serial. The global
    # scheduler parallelizes across distinct projects AND distinct transport
    # nodes, never by launching multiple videos from this batch.
    conc = 1
    n = db.scalar("SELECT COUNT(*) FROM batch_jobs WHERE project_id=?", (project_id,)) + 1
    batch_name = _standard_batch_name(name, n)
    bid = db.insert("batch_jobs", {
        "project_id": project_id, "name": batch_name, "template_code": tcode,
        "final_duration": final_duration, "trip_mode": trip_mode, "concurrency": conc,
        "metadata_mode": metadata_mode, "route_json": route, "status": "draft",
        "created_at": db.now_iso()})
    create_group(bid, "Lokasi 1", project.get("location_name"))
    return get_batch(bid)



def _wake_batch_dispatcher() -> None:
    try:
        from ..workers import batch_worker
        batch_worker.request_dispatch()
    except Exception:
        # Queue rows remain durable; the worker's bounded discovery pass recovers them.
        pass

def _batch(bid: int) -> dict:
    b = db.get("batch_jobs", bid)
    if not b:
        raise NotFound("Batch tidak ditemukan")
    return b


def batch_stats(bid: int) -> dict:
    items = db.query("SELECT status, progress, started_at, finished_at, stage, retry_after, queue_entered_at, defer_reason, defer_kind, defer_count, error_code, error FROM batch_items WHERE batch_id=?", (bid,))
    counts = {k: 0 for k in ITEM_STATUS_LABELS}
    for it in items:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    total = len(items)
    terminal = {"review", "done", "failed", "cancelled"}
    prog = sum(1.0 if it["status"] in terminal else float(it["progress"] or 0) for it in items)
    durs = []
    for it in items:
        if it["status"] in ("review", "done") and it["started_at"] and it["finished_at"]:
            durs.append((datetime.fromisoformat(it["finished_at"]) - datetime.fromisoformat(it["started_at"])).total_seconds())
    b = db.get("batch_jobs", bid)
    remaining = counts["waiting"] + sum(1 - float(it["progress"] or 0) for it in items
                                        if it["status"] in ("analyzing", "processing", "analyzed"))
    eta = None
    if durs and remaining > 0:
        # A batch has one active analysis lane; global concurrency is across
        # other projects/nodes and must not shorten this batch's ETA estimate.
        eta = round(sum(durs) / len(durs) * remaining)
    active = [it for it in items if it["status"] in ("analyzing", "processing", "analyzed")]
    import time
    admission_wait = sum(str(it.get("stage") or "").startswith("Menunggu slot") for it in active)
    now_epoch = time.time()
    waiting_items = [it for it in items if it.get("status") == "waiting"]
    deferred_items = [it for it in waiting_items if it.get("defer_reason")]
    retry_wait = sum((it.get("retry_after") or 0) > now_epoch and not it.get("defer_reason") for it in waiting_items)
    deferred_wait = len(deferred_items)
    queue_ages = [max(0.0, now_epoch - float(it.get("queue_entered_at") or now_epoch)) for it in waiting_items]
    retry_times = [max(0.0, float(it.get("retry_after") or 0) - now_epoch) for it in waiting_items
                   if it.get("retry_after") and float(it.get("retry_after") or 0) > now_epoch]
    defer_kinds = sorted({str(it.get("defer_kind")) for it in deferred_items if it.get("defer_kind")})
    wait_reason = next((str(it.get("defer_reason")) for it in deferred_items if it.get("defer_reason")), None)
    if not wait_reason:
        wait_reason = next((str(it.get("error")) for it in waiting_items if it.get("error")), None)
    return {
        "active_stage": next((it.get("stage") for it in active if it.get("stage")), None),
        "admission_wait": admission_wait, "retry_wait": retry_wait,
        "deferred_wait": deferred_wait, "defer_count": sum(int(it.get("defer_count") or 0) for it in items),
        "defer_kinds": defer_kinds, "wait_reason": wait_reason, "oldest_wait_seconds": round(max(queue_ages), 1) if queue_ages else 0.0,
        "next_retry_in_seconds": round(min(retry_times), 1) if retry_times else None,
        "total": total,
        "completed": counts["review"] + counts["done"],
        "processing": counts["analyzing"] + counts["processing"] + counts["analyzed"],
        "waiting": counts["waiting"],
        "failed": counts["failed"],
        "cancelled": counts["cancelled"],
        "by_status": counts,
        "progress": round(prog / total, 4) if total else 0.0,
        "eta_seconds": eta,
    }


def get_batch(bid: int) -> dict:
    b = _batch(bid)
    # Old databases may contain concurrency=2/3. Keep the column for schema
    # compatibility but expose the effective per-batch policy as one video.
    b["legacy_requested_concurrency"] = int(b.get("concurrency") or 1)
    b["concurrency"] = 1
    b["parallel_policy"] = {
        "per_batch": 1, "per_project": 1, "per_transport_node": 1,
        "global_target_max": 3, "mode": "unique_node_project_batch",
    }
    p = db.get("projects", b["project_id"])
    t = get_template(b["template_code"])
    b["project_name"] = p["name"] if p else None
    b["template_name"] = t["name"] if t else b["template_code"]
    b["status_label"] = BATCH_STATUS_LABELS.get(b["status"], b["status"])
    b["route_resolved"] = resolve_route(t, b.get("route"))
    b["stats"] = batch_stats(bid)
    st = b["stats"]
    if b["status"] in ("running", "queued"):
        if st["processing"] > st["admission_wait"]: b["status_label"] = "Analisis aktif"
        elif st["admission_wait"]: b["status_label"] = "Menunggu resource"
        elif st["waiting"]:
            if st["deferred_wait"] == st["waiting"] and st["deferred_wait"] > 0:
                kinds = set(st.get("defer_kinds") or [])
                if "duplicate_review" in kinds:
                    b["status_label"] = "Menunggu review duplikasi"
                elif "duplicate_gate_error" in kinds:
                    b["status_label"] = "Menunggu pemeriksaan duplikasi"
                else:
                    b["status_label"] = "Menunggu giliran produksi" if kinds == {"priority"} else "Menunggu slot resource"
            elif st["retry_wait"] == st["waiting"] and st["retry_wait"] > 0:
                b["status_label"] = "Menunggu retry otomatis"
            else:
                b["status_label"] = "Dalam antrean"
    b["groups"] = list_groups(bid)
    b["group_count"] = len(b["groups"])
    b["max_videos"] = MAX_BATCH_VIDEOS
    return b


def _batch_stats_many(batch_ids: list[int]) -> dict[int, dict]:
    """Aggregate all batch item counters in one indexed SQLite pass.

    The previous list endpoint called ``batch_stats`` once per batch and loaded
    every item row into Python. On long-running installations that created an
    N+1 query pattern and repeatedly materialized the same history.
    """
    if not batch_ids:
        return {}
    ids = [int(value) for value in batch_ids]
    placeholders = ",".join("?" for _ in ids)
    statuses = tuple(ITEM_STATUS_LABELS)
    status_expr = ", ".join(
        f"SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS c_{name}"
        for name in statuses
    )
    now_epoch = time.time()
    query = f"""
        SELECT batch_id, COUNT(*) AS total,
               {status_expr},
               SUM(CASE WHEN status IN ('review','done') THEN 1.0
                        ELSE COALESCE(progress,0) END) AS progress_sum,
               SUM(CASE WHEN status='waiting' THEN 1.0
                        WHEN status IN ('analyzing','processing','analyzed')
                        THEN 1.0-COALESCE(progress,0) ELSE 0.0 END) AS remaining,
               AVG(CASE WHEN status IN ('review','done')
                         AND started_at IS NOT NULL AND finished_at IS NOT NULL
                        THEN MAX(0.0,(julianday(finished_at)-julianday(started_at))*86400.0)
                        ELSE NULL END) AS avg_duration,
               SUM(CASE WHEN status IN ('analyzing','processing','analyzed')
                          AND COALESCE(stage,'') LIKE 'Menunggu slot%' THEN 1 ELSE 0 END) AS admission_wait,
               SUM(CASE WHEN status='waiting' AND COALESCE(retry_after,0)>?
                          AND COALESCE(defer_reason,'')='' THEN 1 ELSE 0 END) AS retry_wait,
               SUM(CASE WHEN status='waiting' AND COALESCE(defer_reason,'')<>'' THEN 1 ELSE 0 END) AS deferred_wait,
               SUM(COALESCE(defer_count,0)) AS defer_count,
               MIN(CASE WHEN status='waiting' THEN queue_entered_at END) AS oldest_wait_at,
               MIN(CASE WHEN status='waiting' AND COALESCE(retry_after,0)>?
                        THEN retry_after END) AS next_retry_at,
               GROUP_CONCAT(DISTINCT CASE WHEN status='waiting'
                          AND COALESCE(defer_kind,'')<>'' THEN defer_kind END) AS defer_kinds,
               COALESCE(
                   MAX(CASE WHEN status='waiting' AND COALESCE(defer_reason,'')<>'' THEN defer_reason END),
                   MAX(CASE WHEN status='waiting' AND COALESCE(error,'')<>'' THEN error END)
               ) AS wait_reason,
               MAX(CASE WHEN status IN ('analyzing','processing','analyzed')
                        AND COALESCE(stage,'')<>'' THEN stage END) AS active_stage
        FROM batch_items
        WHERE batch_id IN ({placeholders})
        GROUP BY batch_id
    """
    rows = db.query(query, (*statuses, now_epoch, now_epoch, *ids))
    output: dict[int, dict] = {}
    for row in rows:
        bid = int(row["batch_id"])
        by_status = {name: int(row.get(f"c_{name}") or 0) for name in statuses}
        total = int(row.get("total") or 0)
        completed = by_status.get("review", 0) + by_status.get("done", 0)
        processing = sum(by_status.get(name, 0) for name in ("analyzing", "processing", "analyzed"))
        waiting = by_status.get("waiting", 0)
        remaining = float(row.get("remaining") or 0.0)
        average_duration = row.get("avg_duration")
        eta = round(float(average_duration) * remaining) if average_duration is not None and remaining > 0 else None
        oldest = row.get("oldest_wait_at")
        try:
            oldest_wait = max(0.0, now_epoch - float(oldest)) if oldest is not None else 0.0
        except (TypeError, ValueError):
            oldest_wait = 0.0
        retry_at = row.get("next_retry_at")
        try:
            next_retry = max(0.0, float(retry_at) - now_epoch) if retry_at is not None else None
        except (TypeError, ValueError):
            next_retry = None
        output[bid] = {
            "active_stage": row.get("active_stage"),
            "admission_wait": int(row.get("admission_wait") or 0),
            "retry_wait": int(row.get("retry_wait") or 0),
            "deferred_wait": int(row.get("deferred_wait") or 0),
            "defer_count": int(row.get("defer_count") or 0),
            "defer_kinds": sorted({value for value in str(row.get("defer_kinds") or "").split(",") if value}),
            "wait_reason": row.get("wait_reason"),
            "oldest_wait_seconds": round(oldest_wait, 1),
            "next_retry_in_seconds": round(next_retry, 1) if next_retry is not None else None,
            "total": total,
            "completed": completed,
            "processing": processing,
            "waiting": waiting,
            "failed": by_status.get("failed", 0),
            "cancelled": by_status.get("cancelled", 0),
            "by_status": by_status,
            "progress": round(float(row.get("progress_sum") or 0.0) / total, 4) if total else 0.0,
            "eta_seconds": eta,
        }
    return output


def list_batches(project_id: int | None = None, *, include_groups: bool = True,
                 limit: int | None = None) -> list[dict]:
    """List batches with bounded query count rather than per-batch N+1 lookups.

    ``include_groups=False`` is intended for summary tables and dashboard cards;
    it avoids loading each group's videos and project-wide final-video lists.
    """
    where = " WHERE b.project_id=?" if project_id is not None else ""
    params: list[Any] = [int(project_id)] if project_id is not None else []
    limit_sql = ""
    if limit is not None:
        bounded = max(1, min(int(limit), 500))
        limit_sql = " LIMIT ?"
        params.append(bounded)
    rows = db.query(
        "SELECT b.*, p.name AS project_name, t.name AS template_name, "
        "COALESCE(gc.group_count,0) AS group_count "
        "FROM batch_jobs b LEFT JOIN projects p ON p.id=b.project_id "
        "LEFT JOIN templates t ON t.code=b.template_code "
        "LEFT JOIN (SELECT batch_id,COUNT(*) AS group_count FROM location_groups GROUP BY batch_id) gc "
        "ON gc.batch_id=b.id" + where + " ORDER BY b.id DESC" + limit_sql,
        params,
    )
    if not rows:
        return []
    batch_ids = [int(row["id"]) for row in rows]
    stats_by_id = _batch_stats_many(batch_ids)
    groups_by_batch: dict[int, list[dict]] = {}
    if include_groups:
        group_rows = db.query(
            "SELECT * FROM location_groups WHERE batch_id IN (" +
            ",".join("?" for _ in batch_ids) + ") ORDER BY batch_id,id",
            batch_ids,
        )
        group_ids = [int(group["id"]) for group in group_rows]
        videos_by_group: dict[int, list[dict]] = {}
        if group_ids:
            video_rows = db.query(
                "SELECT id,location_group_id,filename,duration,order_index FROM source_videos "
                "WHERE location_group_id IN (" + ",".join("?" for _ in group_ids) +
                ") ORDER BY location_group_id,order_index,id",
                group_ids,
            )
            for video in video_rows:
                videos_by_group.setdefault(int(video["location_group_id"]), []).append({
                    "id": video["id"], "filename": video["filename"],
                    "duration": video["duration"], "order_index": video["order_index"],
                })
        project_ids = sorted({int(row["project_id"]) for row in rows if row.get("project_id") is not None})
        finals_by_project: dict[int, list[dict]] = {}
        if project_ids:
            finals = db.query(
                "SELECT id,project_id,status,target_duration,group_ids_json,cross_location "
                "FROM final_videos WHERE project_id IN (" +
                ",".join("?" for _ in project_ids) + ") ORDER BY project_id,id",
                project_ids,
            )
            for final in finals:
                finals_by_project.setdefault(int(final["project_id"]), []).append(final)
        for group in group_rows:
            gid = int(group["id"])
            group["location_name"] = _canonical_transport_location(group.get("location_name"))
            group["videos"] = videos_by_group.get(gid, [])
            group["video_count"] = len(group["videos"])
            group["final_videos"] = [
                final for final in finals_by_project.get(int(group["project_id"]), [])
                if gid in (final.get("group_ids") or [])
            ]
            groups_by_batch.setdefault(int(group["batch_id"]), []).append(group)

    result = []
    for batch in rows:
        bid = int(batch["id"])
        batch["legacy_requested_concurrency"] = int(batch.get("concurrency") or 1)
        batch["concurrency"] = 1
        batch["parallel_policy"] = {
            "per_batch": 1, "per_project": 1, "per_transport_node": 1,
            "global_target_max": 3, "mode": "unique_node_project_batch",
        }
        batch["status_label"] = BATCH_STATUS_LABELS.get(batch["status"], batch["status"])
        template = get_template(batch["template_code"])
        batch["template_name"] = template["name"] if template else batch.get("template_name") or batch["template_code"]
        batch["route_resolved"] = resolve_route(template, batch.get("route"))
        stats = stats_by_id.get(bid) or {
            "active_stage": None, "admission_wait": 0, "retry_wait": 0, "deferred_wait": 0,
            "defer_count": 0, "defer_kinds": [], "wait_reason": None,
            "oldest_wait_seconds": 0.0, "next_retry_in_seconds": None, "total": 0,
            "completed": 0, "processing": 0, "waiting": 0, "failed": 0, "cancelled": 0,
            "by_status": {name: 0 for name in ITEM_STATUS_LABELS},
            "progress": 0.0, "eta_seconds": None,
        }
        batch["stats"] = stats
        if batch["status"] in ("running", "queued"):
            if stats["processing"] > stats["admission_wait"]:
                batch["status_label"] = "Analisis aktif"
            elif stats["admission_wait"]:
                batch["status_label"] = "Menunggu resource"
            elif stats["waiting"]:
                if stats["deferred_wait"] == stats["waiting"] and stats["deferred_wait"] > 0:
                    kinds = set(stats.get("defer_kinds") or [])
                    if "duplicate_review" in kinds:
                        batch["status_label"] = "Menunggu review duplikasi"
                    elif "duplicate_gate_error" in kinds:
                        batch["status_label"] = "Menunggu pemeriksaan duplikasi"
                    else:
                        batch["status_label"] = "Menunggu giliran produksi" if kinds == {"priority"} else "Menunggu slot resource"
                elif stats["retry_wait"] == stats["waiting"] and stats["retry_wait"] > 0:
                    batch["status_label"] = "Menunggu retry otomatis"
                else:
                    batch["status_label"] = "Dalam antrean"
        batch["groups"] = groups_by_batch.get(bid, []) if include_groups else []
        batch["group_count"] = int(batch.get("group_count") or 0)
        batch["max_videos"] = MAX_BATCH_VIDEOS
        result.append(batch)
    return result


def update_batch(bid: int, changes: dict) -> dict:
    b = _batch(bid)
    upd = {}
    if "name" in changes and changes["name"]:
        upd["name"] = changes["name"]
    if "final_duration" in changes:
        if int(changes["final_duration"]) not in FINAL_DURATIONS:
            raise ValidationError("Durasi tiap video hasil harus kelipatan 5 detik, antara 15 dan 60 detik.")
        upd["final_duration"] = int(changes["final_duration"])
    if "trip_mode" in changes:
        if changes["trip_mode"] not in TRIP_MODES:
            raise ValidationError("Mode perjalanan tidak valid.")
        if b["status"] in ("running", "queued"):
            raise ValidationError("Mode perjalanan tidak dapat diubah saat batch berjalan.")
        upd["trip_mode"] = changes["trip_mode"]
    if "concurrency" in changes:
        c = int(changes["concurrency"])
        if c not in CONCURRENCY_OPTIONS:
            raise ValidationError("Concurrency harus 1, 2, atau 3 (nilai 4 hanya diterima untuk kompatibilitas batch lama).")
        upd["concurrency"] = 1
    if "metadata_mode" in changes:
        if changes["metadata_mode"] not in ("shared", "per_final"):
            raise ValidationError("Mode metadata tidak valid.")
        upd["metadata_mode"] = changes["metadata_mode"]
    if "route" in changes:
        if changes["route"]:
            resolve_route(get_template(b["template_code"]), changes["route"])
        upd["route_json"] = changes["route"] or None
    if upd:
        db.update("batch_jobs", bid, upd)
    return get_batch(bid)


# ====================================================================== video
def _video_count(bid: int) -> int:
    return db.scalar("SELECT COUNT(*) FROM source_videos WHERE batch_id=?", (bid,))


def _check_capacity(bid: int, adding: int) -> None:
    b = _batch(bid)
    # Auto-managed daily batches are appendable while running: the dispatcher
    # polls waiting rows from SQLite and will pick up new videos without restart.
    # User-created/manual batches retain the original lock while processing.
    auto_managed = str(b.get("name") or "").startswith("Auto · ")
    if b["status"] in ("running", "queued") and not auto_managed:
        raise ValidationError("Video tidak dapat ditambahkan saat batch berjalan. Jeda atau tunggu selesai.")
    current = _video_count(bid)
    if current + adding > MAX_BATCH_VIDEOS:
        raise ValidationError(f"Maksimal {MAX_BATCH_VIDEOS} video per batch. Saat ini {current} video, "
                              f"menambah {adding} akan menjadi {current + adding}. Pemrosesan tidak dimulai.")


def _canonical_transport_location(value: Any) -> str | None:
    """Normalize a display label without replacing it with a compound owner alias."""
    try:
        from .node_naming import normalize_transport_node_name
        return normalize_transport_node_name(value) or None
    except Exception:
        return None


def _standard_batch_name(name: Any, sequence: int) -> str:
    raw = re.sub(r"\s+", " ", str(name or "").strip())
    if not raw or re.fullmatch(r"(?i)batch(?:\s*[-#]?\s*\d+)?", raw):
        # Generic UI labels are replaced with a stable event-day batch identity
        # using the operational monitoring timezone, not the Windows host timezone.
        try:
            from zoneinfo import ZoneInfo
            from .monitoring_dashboard import config as monitoring_config
            zone = ZoneInfo(monitoring_config().get("timezone") or "Asia/Jakarta")
            batch_day = datetime.now(zone).date().isoformat()
        except Exception:
            batch_day = datetime.now().date().isoformat()
        return f"Manual · {batch_day} · {int(sequence):02d}"
    return raw


def _canonical_project_name(name: Any, location_name: str | None) -> str:
    """Keep the project label to one primary node; retain every matched node in monitoring."""
    raw = str(name or '').strip()
    if not raw:
        raise ValidationError('Nama proyek wajib diisi.')
    # A compound source title can legitimately represent several monitored sites.
    # The project title is intentionally the first/primary site only; the full
    # compound title remains in video/source metadata and the monitoring matrix.
    try:
        from .monitoring_dashboard import registered_nodes_in_text, registered_nodes_for_values
        matched = registered_nodes_in_text(raw)
        if matched:
            primary = None
            if location_name:
                location_hits = registered_nodes_for_values(location_name)
                matched_keys = {node.casefold() for node in matched}
                primary = next((node for node in location_hits if node.casefold() in matched_keys), None)
            structured_source_title = bool(re.search(
                r"(?<!\d)\d{1,2}[._-]\d{1,2}.*?(?<!\d)(?:[01]?\d|2[0-3])[._:]\d{2}(?!\d)", raw))
            if len(matched) > 1 or structured_source_title:
                return primary or matched[0]
    except Exception:
        pass
    normalized_name = _canonical_transport_location(raw)
    if normalized_name:
        try:
            from .node_naming import has_transport_facility_marker
            from .site_identity import key as site_key, compound_group
            def identity(value):
                group = compound_group(value)
                if group:
                    return "compound:" + "|".join(sorted(site_key(point) for point in group))
                return site_key(value)
            # A registered/transport location label is canonicalized even when
            # legacy projects have no location_name column. Previously that
            # missing field caused the raw noisy project title to be retained.
            if location_name and identity(normalized_name) == identity(location_name):
                return _canonical_transport_location(location_name) or normalized_name
            if has_transport_facility_marker(raw):
                return normalized_name
        except Exception:
            if location_name and normalized_name.casefold() == location_name.casefold():
                return normalized_name
    return raw


def _safe_name(name: str) -> str:
    name = os.path.basename(name or "video.mp4")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "video.mp4"
    return name[:150]


# ---------------------------------------------------------------- informasi video
INFO_FIELDS = ("location_name", "traffic_condition", "event_date", "event_time")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]?\d|2[0-3])[:.]([0-5]\d)$")


def info_from_download(info: dict[str, Any] | None) -> dict[str, Any]:
    """Petakan hasil parsing Drone Video Downloader ke kolom informasi video Trimmer."""
    info = info or {}
    out: dict[str, Any] = {}
    loc = _canonical_transport_location(info.get("location"))
    if loc:
        out["location_name"] = loc
    try:
        from .metadata_normalization import enrich_monitoring_metadata
        info = enrich_monitoring_metadata(info, lookup_database=True)
    except Exception:
        pass
    traffic_raw = (info.get("traffic_condition_raw") or
                   (info.get("traffic_condition") if info.get("traffic_condition_source") != "unidentified" else "") or
                   "").strip()
    d = (info.get("date") or "").strip()
    if _DATE_RE.match(d):
        out["event_date"] = d
    t = _TIME_RE.match((info.get("time") or "").strip())
    if t:
        out["event_time"] = f"{int(t.group(1)):02d}:{t.group(2)}"
    # Keep a neutral value only when the row has an identifiable monitoring event.
    # A publisher/UPT-only record with no event metadata remains an empty mapping.
    if traffic_raw or out.get("location_name") or out.get("event_date") or out.get("event_time"):
        try:
            from .metadata_normalization import normalize_traffic_condition
            out["traffic_condition"] = normalize_traffic_condition(traffic_raw)
        except Exception:
            out["traffic_condition"] = traffic_raw or "Tidak Teridentifikasi"
    return out


def _auto_info(path: str, filename: str) -> tuple[dict, dict | None, str | None]:
    """Cari informasi video: manifest downloader di folder file, lalu pola nama file standar."""
    from ..downloader.manifest import guess_from_filename, read_manifest
    try:
        man = read_manifest(Path(path).parent)
    except Exception:  # noqa: BLE001
        man = {}
    raw = man.get(Path(path).name) or man.get(filename)
    if raw:
        return info_from_download(raw), raw, "downloader"
    guess = guess_from_filename(filename)
    if guess:
        return info_from_download(guess), guess, "filename"
    return {}, None, None


def _canonical_source_filename(metadata: dict, suffix: str, *, location_fallback: str | None = None,
                                used_names: set[str] | None = None) -> str:
    from ..downloader.naming import standard_base_from_metadata, with_extension
    base = standard_base_from_metadata(metadata, location_fallback=location_fallback)
    suffix = suffix if suffix.startswith(".") else f".{suffix}"
    candidate = with_extension(base, suffix)
    used = used_names or set()
    counter = 2
    while candidate.casefold() in used:
        candidate = with_extension(f"{base}_{counter:02d}", suffix)
        counter += 1
    return candidate




def _canonical_inventory_display_filename(row: dict, *, used_names: set[str] | None = None) -> str:
    """Return a canonical Trimmer display name when event identity is evidenced."""
    current = str(row.get("filename") or Path(str(row.get("path") or "video.mp4")).name)
    raw = row.get("source_meta") or row.get("source_meta_json") or row.get("metadata_json") or {}
    if isinstance(raw, str):
        try: raw = json.loads(raw or "{}")
        except (TypeError, ValueError): raw = {}
    metadata = dict(raw) if isinstance(raw, dict) else {}
    if metadata.get("filename_manual") is True:
        return current
    location = row.get("location_name") or metadata.get("location_name") or metadata.get("location")
    event_date = row.get("event_date") or metadata.get("event_date") or metadata.get("date")
    event_time = row.get("event_time") or metadata.get("event_time") or metadata.get("time")
    if not (location and event_date and event_time):
        return current
    traffic = row.get("traffic_condition") or metadata.get("traffic_condition") or metadata.get("traffic")
    try:
        from .metadata_normalization import normalize_location_name, normalize_traffic_condition
        location = normalize_location_name(location)
        traffic = normalize_traffic_condition(traffic)
    except Exception:
        traffic = str(traffic or "Tidak Teridentifikasi")
    metadata.update({
        "_skip_traffic_db_lookup": True,
        "location": location, "location_name": location,
        "event_date": event_date, "date": event_date,
        "event_time": event_time, "time": event_time,
        "traffic": traffic, "traffic_condition": traffic,
        "traffic_condition_source": "sqlite_event_metadata" if row.get("traffic_condition") else metadata.get("traffic_condition_source", "unidentified"),
    })
    suffix = Path(str(row.get("path") or current)).suffix.lower() or ".mp4"
    return _canonical_source_filename(metadata, suffix, location_fallback=location, used_names=used_names)

def normalize_existing_project_names() -> dict:
    """Normalize project labels without changing project identity or media relations.

    Multi-node source titles are reduced to their primary display node. The raw
    compound evidence remains in source/video metadata and the monitoring matrix.
    """
    rows = db.query("SELECT id,name,location_name FROM projects ORDER BY id")
    scanned = updated = 0
    for row in rows:
        scanned += 1
        canonical_location = _canonical_transport_location(row.get("location_name"))
        canonical_name = _canonical_project_name(row.get("name"), canonical_location)
        current_name = str(row.get("name") or "")
        current_location = str(row.get("location_name") or "")
        location_changed = bool(canonical_location and canonical_location != current_location)
        if canonical_name and (canonical_name != current_name or location_changed):
            changes = {"name": canonical_name, "updated_at": db.now_iso()}
            if canonical_location:
                changes["location_name"] = canonical_location
            db.update("projects", int(row["id"]), changes)
            updated += 1
    return {"scanned": scanned, "renamed": updated, "preserved_project_ids": True,
            "compound_title_policy": "primary_node_name; all matched monitoring nodes retained"}


def normalize_existing_video_names() -> dict:
    """One-time-safe migration: standardize legacy inventory display names and managed uploads."""
    rows = db.query("SELECT id, project_id, filename, path, is_uploaded, location_name, traffic_condition, "
                    "event_date, event_time, source_meta_json FROM source_videos ORDER BY id")
    used: set[str] = set()
    renamed = 0
    updated = 0
    for row in rows:
        try:
            raw = row.get("source_meta") or row.get("source_meta_json")
            meta = raw if isinstance(raw, dict) else json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        fields = {k: row.get(k) for k in INFO_FIELDS if row.get(k)}
        project = db.get("projects", int(row.get("project_id") or 0)) or {}
        target_name = _canonical_source_filename({**meta, **fields}, Path(str(row.get("path") or row.get("filename") or "video.mp4")).suffix.lower() or ".mp4",
                                                  location_fallback=project.get("location_name"), used_names=used)
        used.add(target_name.casefold())
        current_name = str(row.get("filename") or "")
        current_path = Path(str(row.get("path") or ""))
        new_path = current_path
        is_owned = False
        try:
            is_owned = bool(row.get("is_uploaded") and current_path.exists()
                            and current_path.resolve().is_relative_to(paths.uploads.resolve()))
        except OSError:
            is_owned = False
        if is_owned and current_path.name != target_name:
            destination = current_path.with_name(target_name)
            if destination.exists() and destination.resolve() != current_path.resolve():
                base, ext = Path(target_name).stem, Path(target_name).suffix
                serial = 2
                while (current_path.with_name(f"{base}_{serial:02d}{ext}")).exists():
                    serial += 1
                destination = current_path.with_name(f"{base}_{serial:02d}{ext}")
                target_name = destination.name
            try:
                os.replace(current_path, destination)
                new_path = destination
                renamed += 1
            except OSError as exc:
                log.warning("Migrasi nama file video %s tertunda: %s", row.get("id"), exc)
        meta.update({"standard_filename": target_name, "standard_filename_status": "applied" if new_path.name == target_name else "display_standardized",
                     "standard_filename_schema": "rev13511_clipped_location_eventdate_eventtime_normalized_traffic"})
        if current_name != target_name or str(new_path) != str(current_path) or not row.get("source_meta_json"):
            db.update("source_videos", int(row["id"]), {"filename": target_name, "path": str(new_path), "source_meta_json": meta})
            updated += 1
    return {"scanned": len(rows), "updated": updated, "renamed_managed_files": renamed}


def _reapply_standard_video_name(video_id: int) -> dict | None:
    """Refresh the canonical display/physical filename when metadata improves."""
    row = db.get("source_videos", int(video_id))
    if not row:
        return None
    try:
        raw = row.get("source_meta") or row.get("source_meta_json")
        meta = raw if isinstance(raw, dict) else json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    project = db.get("projects", int(row.get("project_id") or 0)) or {}
    fields = {key: row.get(key) for key in INFO_FIELDS if row.get(key)}
    from ..downloader.naming import standard_base_from_metadata, with_extension
    current_path = Path(str(row.get("path") or ""))
    suffix = current_path.suffix.lower() or Path(str(row.get("filename") or "video.mp4")).suffix.lower() or ".mp4"
    base = standard_base_from_metadata({**meta, **fields}, location_fallback=project.get("location_name"))
    target_name = with_extension(base, suffix)
    occupied = {str(item.get("filename") or "").casefold() for item in
                db.query("SELECT filename FROM source_videos WHERE id<>?", (int(video_id),))}
    serial = 2
    while target_name.casefold() in occupied:
        target_name = with_extension(f"{base}_{serial:02d}", suffix)
        serial += 1

    stored_path = current_path
    owned = False
    try:
        owned = bool(row.get("is_uploaded") and current_path.exists()
                     and current_path.resolve().is_relative_to(paths.uploads.resolve()))
    except OSError:
        owned = False
    physical = False
    if owned and current_path.name != target_name:
        destination = current_path.with_name(target_name)
        serial = 2
        while destination.exists() and destination.resolve() != current_path.resolve():
            destination = current_path.with_name(with_extension(f"{base}_{serial:02d}", suffix))
            serial += 1
        try:
            os.replace(current_path, destination)
            stored_path = destination
            physical = True
        except OSError as exc:
            log.warning("Nama fisik video %s belum dapat diperbarui; nama inventaris tetap kanonik: %s", video_id, exc)
            physical = False
    elif owned:
        physical = True

    status = "applied" if physical else "display_standardized"
    meta.update({"standard_filename": target_name, "standard_filename_status": status,
                 "standard_filename_schema": "rev13511_clipped_location_eventdate_eventtime_normalized_traffic"})
    db.update("source_videos", int(video_id), {"filename": target_name, "path": str(stored_path), "source_meta_json": meta})
    return {"filename": target_name, "path": str(stored_path), "status": status}


def _register_video(bid: int, filename: str, path: str, uploaded: bool, info: dict | None = None,
                    origin: str | None = None) -> dict:
    """Daftarkan video. ``info`` = hasil parsing downloader (bila ada); bila kosong dicari otomatis."""
    b = _batch(bid)
    group = db.query_one("SELECT id FROM location_groups WHERE batch_id=? ORDER BY id LIMIT 1", (bid,))
    order = _video_count(bid)
    meta, err = {}, None
    try:
        meta = video_service.probe(path)
    except Exception as e:  # noqa: BLE001 - file rusak tetap didaftarkan, akan gagal saat analisis
        err = str(e)
    if info:
        fields, raw = info_from_download(info), info
        src = "filename" if info.get("guessed") else (origin or "downloader")
    else:
        fields, raw, src = _auto_info(path, filename)

    # Standarkan identitas dan nama saat pertama kali masuk inventaris/antrean.
    # Event date/time harus berasal dari metadata eksplisit, bukan waktu impor.
    from ..downloader.naming import standard_base_from_metadata, with_extension
    project = db.get("projects", b["project_id"]) or {}
    location_fallback = fields.get("location_name") or project.get("location_name")
    naming_meta = {**(raw if isinstance(raw, dict) else {}), **fields}
    standard_base = standard_base_from_metadata(naming_meta, location_fallback=location_fallback)
    suffix = Path(path).suffix.lower() or Path(filename).suffix.lower() or ".mp4"
    existing_names = {str(r.get("filename") or "").casefold() for r in db.query("SELECT filename FROM source_videos")}
    standard_filename = with_extension(standard_base, suffix)
    serial = 2
    while standard_filename.casefold() in existing_names:
        standard_filename = with_extension(f"{standard_base}_{serial:02d}", suffix)
        serial += 1
    stored_path = Path(path)

    # File upload berada di ruang milik aplikasi: nama fisik ikut distandarkan.
    # File lokal eksternal tidak pernah diubah; hanya nama library/display-nya.
    try:
        is_managed_upload = uploaded and stored_path.exists() and stored_path.resolve().is_relative_to(paths.uploads.resolve())
    except OSError:
        is_managed_upload = False
    physical_name_applied = False
    if is_managed_upload:
        target = stored_path.with_name(standard_filename)
        counter = 2
        while target.exists() and target.resolve() != stored_path.resolve():
            target = stored_path.with_name(f"{standard_base}_{counter:02d}{suffix}")
            counter += 1
        standard_filename = target.name
        if target.resolve() == stored_path.resolve():
            physical_name_applied = True
        else:
            try:
                os.replace(stored_path, target)
                stored_path = target
                physical_name_applied = True
            except OSError as rename_exc:
                log.warning("Nama fisik upload belum dapat distandarkan (%s); nama inventaris tetap kanonik: %s", stored_path, rename_exc)

    fields["template_code"] = detect_template(fields.get("location_name") or location_fallback) or b["template_code"]
    source_meta = {**(raw if isinstance(raw, dict) else {}), **fields, "_source": src,
                   "standard_filename": standard_filename,
                   "standard_filename_status": "applied" if physical_name_applied else "display_standardized",
                   "standard_filename_schema": "rev13511_clipped_location_eventdate_eventtime_normalized_traffic"}
    vid = db.insert("source_videos", {
        "project_id": b["project_id"], "batch_id": bid, "location_group_id": group["id"] if group else None,
        "filename": standard_filename, "path": str(stored_path), "is_uploaded": int(uploaded),
        **fields, "source_meta_json": source_meta,
        "source_origin": "downloader" if src == "downloader" else ("upload" if uploaded else "path"),
        "size_bytes": meta.get("size_bytes") or (os.path.getsize(stored_path) if stored_path.exists() else None),
        "duration": meta.get("duration"), "width": meta.get("width"), "height": meta.get("height"),
        "fps": meta.get("fps"), "codec": meta.get("codec"), "audio_codec": meta.get("audio_codec"),
        "creation_time": meta.get("creation_time"), "metadata_json": meta or None, "probe_error": err,
        "order_index": order, "uploaded_at": db.now_iso()})
    db.insert("batch_items", {"batch_id": bid, "video_id": vid, "status": "waiting", "progress": 0,
                               "queue_entered_at": time.time(), "defer_count": 0})
    try:
        from ..workers import batch_worker
        batch_worker.request_dispatch()
    except Exception:
        pass
    try:
        from .monitoring_refresh import notify_monitoring_change
        notify_monitoring_change(fields.get('event_date'), node=fields.get('location_name'), source='local_video_registered')
    except Exception:
        pass
    return get_video(vid)


def add_uploaded_videos(bid: int, files: list[tuple[str, BinaryIO]]) -> list[dict]:
    if not files:
        raise ValidationError("Tidak ada file yang dipilih.")
    _check_capacity(bid, len(files))
    bad = [f for f, _ in files if Path(f).suffix.lower() not in VIDEO_EXTENSIONS]
    if bad:
        raise ValidationError(f"Format file tidak didukung: {', '.join(bad)}")
    dest_dir = paths.uploads / f"batch_{bid:04d}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for fname, fobj in files:
        safe = _safe_name(fname)
        dst = dest_dir / safe
        i = 1
        while dst.exists():
            dst = dest_dir / f"{Path(safe).stem}_{i:02d}{Path(safe).suffix}"
            i += 1
        with open(dst, "wb") as fh:
            shutil.copyfileobj(fobj, fh, length=8 * 1024 * 1024)
        out.append(_register_video(bid, fname, str(dst), uploaded=True))
    # Ingest is automatic: adding media to a batch immediately starts analysis.
    current = _batch(bid)
    if current.get("status") != "paused":
        start_batch(bid)
    return out


def add_local_paths(bid: int, local_paths: list[str], infos: list[dict | None] | None = None) -> list[dict]:
    """Daftarkan video dari path lokal tanpa menyalin (file sumber hanya dibaca).

    ``infos`` (opsional, sejajar dengan ``local_paths``) berisi hasil parsing downloader
    sehingga lokasi, tanggal, waktu, dan kondisi lalin terisi otomatis.
    """
    if not local_paths:
        raise ValidationError("Daftar path kosong.")
    _check_capacity(bid, len(local_paths))
    missing = [p for p in local_paths if not os.path.isfile(p)]
    if missing:
        raise ValidationError(f"File tidak ditemukan: {', '.join(missing)}")
    bad = [p for p in local_paths if Path(p).suffix.lower() not in VIDEO_EXTENSIONS]
    if bad:
        raise ValidationError(f"Format file tidak didukung: {', '.join(bad)}")
    infos = infos or [None] * len(local_paths)
    if len(infos) != len(local_paths):
        raise ValidationError("Jumlah metadata harus sama dengan jumlah path video.")
    out = [_register_video(bid, os.path.basename(p), os.path.abspath(p), uploaded=False, info=i)
           for p, i in zip(local_paths, infos)]
    # Reference-only media enters the same automatic pipeline; source paths are untouched.
    current = _batch(bid)
    if current.get("status") != "paused":
        start_batch(bid)
    return out


def get_video(vid: int) -> dict:
    v = db.get("source_videos", vid)
    if not v:
        raise NotFound("Video tidak ditemukan")
    group = db.get("location_groups", int(v.get("location_group_id") or 0)) if v.get("location_group_id") else None
    if group:
        v["location_name"] = v.get("location_name") or group.get("location_name")
        v["event_date"] = v.get("event_date") or group.get("event_date")
        v["event_time"] = v.get("event_time") or group.get("event_time")
        v["traffic_condition"] = v.get("traffic_condition") or group.get("traffic_condition")
    try:
        from .metadata_normalization import normalize_traffic_condition
        v["traffic_condition"] = normalize_traffic_condition(v.get("traffic_condition"))
    except Exception:
        v["traffic_condition"] = v.get("traffic_condition") or "Tidak Teridentifikasi"
    item = db.query_one("SELECT * FROM batch_items WHERE video_id=? ORDER BY id DESC LIMIT 1", (vid,))
    v["location_name"] = _canonical_transport_location(v.get("location_name"))
    used_rows = db.query("SELECT filename FROM source_videos WHERE id<>?", (vid,))
    used_names = {str(row.get("filename") or "").casefold() for row in used_rows}
    v["filename"] = _canonical_inventory_display_filename(v, used_names=used_names)
    v["item"] = item
    if item:
        item["status_label"] = ITEM_STATUS_LABELS.get(item["status"], item["status"])
    v["analysis"] = db.query_one("SELECT id, status, device, detector, is_heuristic, result_json, error, "
                                 "started_at, finished_at FROM analysis_jobs WHERE video_id=? ORDER BY id DESC LIMIT 1",
                                 (vid,))
    v["candidate_count"] = db.scalar("SELECT COUNT(*) FROM candidate_segments WHERE video_id=? AND deleted=0", (vid,))
    v["has_proxy"] = bool(v.get("proxy_path") and os.path.exists(v["proxy_path"]))
    return v


def list_items(bid: int) -> list[dict]:
    _batch(bid)
    rows = db.query("""SELECT i.*, v.filename, v.size_bytes, v.duration, v.width, v.height, v.fps, v.codec,
                              v.order_index, v.location_group_id, v.point_mapping_json, v.direction_override,
                              v.probe_error, v.creation_time, v.is_uploaded, v.path,
                              COALESCE(NULLIF(v.location_name,''),g.location_name) AS location_name,
                              COALESCE(NULLIF(v.traffic_condition,''),g.traffic_condition) AS traffic_condition,
                              COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date,
                              COALESCE(NULLIF(v.event_time,''),g.event_time) AS event_time,
                              v.source_origin, v.source_meta_json, v.template_code,
                              (SELECT f.id FROM final_videos f WHERE f.source_video_id = v.id
                               ORDER BY f.id DESC LIMIT 1) AS final_video_id,
                              (SELECT e.id FROM export_jobs e WHERE e.final_video_id=(SELECT f.id FROM final_videos f WHERE f.source_video_id=v.id ORDER BY f.id DESC LIMIT 1) AND e.kind='final' ORDER BY e.id DESC LIMIT 1) AS trimmer_export_id,
                              (SELECT e.status FROM export_jobs e WHERE e.final_video_id=(SELECT f.id FROM final_videos f WHERE f.source_video_id=v.id ORDER BY f.id DESC LIMIT 1) AND e.kind='final' ORDER BY e.id DESC LIMIT 1) AS trimmer_export_status,
                              (SELECT e.progress FROM export_jobs e WHERE e.final_video_id=(SELECT f.id FROM final_videos f WHERE f.source_video_id=v.id ORDER BY f.id DESC LIMIT 1) AND e.kind='final' ORDER BY e.id DESC LIMIT 1) AS trimmer_export_progress,
                              (SELECT e.stage FROM export_jobs e WHERE e.final_video_id=(SELECT f.id FROM final_videos f WHERE f.source_video_id=v.id ORDER BY f.id DESC LIMIT 1) AND e.kind='final' ORDER BY e.id DESC LIMIT 1) AS trimmer_export_stage,
                              (SELECT e.wait_reason FROM export_jobs e WHERE e.final_video_id=(SELECT f.id FROM final_videos f WHERE f.source_video_id=v.id ORDER BY f.id DESC LIMIT 1) AND e.kind='final' ORDER BY e.id DESC LIMIT 1) AS trimmer_export_wait_reason,
                              (SELECT e.error FROM export_jobs e WHERE e.final_video_id=(SELECT f.id FROM final_videos f WHERE f.source_video_id=v.id ORDER BY f.id DESC LIMIT 1) AND e.kind='final' ORDER BY e.id DESC LIMIT 1) AS trimmer_export_error
                       FROM batch_items i JOIN source_videos v ON v.id = i.video_id
                       LEFT JOIN location_groups g ON g.id=v.location_group_id
                       WHERE i.batch_id=? ORDER BY v.order_index, v.id""", (bid,))
    used_rows = db.query("SELECT filename FROM source_videos WHERE batch_id<>?", (bid,))
    used_names = {str(row.get("filename") or "").casefold() for row in used_rows}
    # Only fetch analysis result JSON for completed videos that have no export
    # job. This keeps the normal Batch Detail payload small while surfacing
    # actionable states such as disabled, no_candidates, or duration approval.
    missing_export_ids = [int(r["video_id"]) for r in rows
                          if not r.get("trimmer_export_id") and r.get("status") in {"review", "done"}]
    handoff_by_video = {}
    for offset in range(0, len(missing_export_ids), 400):
        chunk = missing_export_ids[offset:offset + 400]
        if not chunk:
            continue
        placeholders = ",".join("?" for _ in chunk)
        handoff_rows = db.query(f"""SELECT a.video_id,a.result_json FROM analysis_jobs a
            JOIN (SELECT video_id,MAX(id) AS latest_id FROM analysis_jobs
                  WHERE video_id IN ({placeholders}) GROUP BY video_id) latest
              ON latest.latest_id=a.id""", chunk)
        for handoff_row in handoff_rows:
            payload = handoff_row.get("result") or {}
            if isinstance(payload, str):
                try: payload = json.loads(payload)
                except (TypeError, ValueError): payload = {}
            if isinstance(payload, dict) and isinstance(payload.get("trimmer_export"), dict):
                handoff_by_video[int(handoff_row["video_id"])] = payload["trimmer_export"]
    for r in rows:
        handoff = handoff_by_video.get(int(r.get("video_id") or r.get("id") or 0), {})
        if not r.get("trimmer_export_status") and handoff:
            r["trimmer_export_status"] = handoff.get("status")
        r["trimmer_export_message"] = (
            r.get("trimmer_export_wait_reason") or r.get("trimmer_export_error") or
            handoff.get("message") or r.get("trimmer_export_stage")
        )
        r["location_name"] = _canonical_transport_location(r.get("location_name"))
        try:
            from .metadata_normalization import normalize_traffic_condition
            r["traffic_condition"] = normalize_traffic_condition(r.get("traffic_condition"))
        except Exception:
            r["traffic_condition"] = r.get("traffic_condition") or "Tidak Teridentifikasi"
        r["filename"] = _canonical_inventory_display_filename(r, used_names=used_names)
        used_names.add(str(r["filename"]).casefold())
        r["status_label"] = ITEM_STATUS_LABELS.get(r["status"], r["status"])
        if r.get("status") == "waiting" and r.get("defer_reason"):
            r["status_label"] = "Menunggu giliran produksi" if r.get("defer_kind") == "priority" else "Menunggu slot resource"
    return rows


def remove_video(bid: int, vid: int) -> None:
    b = _batch(bid)
    v = db.get("source_videos", vid)
    if not v or v["batch_id"] != bid:
        raise NotFound("Video tidak ada di batch ini")
    item = db.query_one("SELECT status FROM batch_items WHERE video_id=?", (vid,))
    if item and item["status"] in ("analyzing", "processing"):
        raise ValidationError("Video sedang diproses dan tidak dapat dihapus.")
    if b["status"] in ("running", "queued"):
        raise ValidationError("Jeda batch terlebih dahulu sebelum menghapus video.")
    db.execute("DELETE FROM source_videos WHERE id=?", (vid,))
    # Hanya salinan unggahan milik aplikasi yang dihapus. File sumber asli (path lokal) tidak disentuh.
    if v["is_uploaded"] and str(Path(v["path"]).resolve()).startswith(str(paths.uploads.resolve())):
        try:
            os.remove(v["path"])
        except OSError:
            pass
    rows = db.query("SELECT id FROM source_videos WHERE batch_id=? ORDER BY order_index, id", (bid,))
    for i, r in enumerate(rows):
        db.update("source_videos", r["id"], {"order_index": i})


def update_video(vid: int, changes: dict) -> dict:
    v = db.get("source_videos", vid)
    if not v:
        raise NotFound("Video tidak ditemukan")
    upd = {}
    if "location_group_id" in changes:
        g = db.get("location_groups", changes["location_group_id"])
        if not g or g["batch_id"] != v["batch_id"]:
            raise ValidationError("Kelompok lokasi tidak valid untuk batch ini.")
        upd["location_group_id"] = g["id"]
    if "point_mapping" in changes:
        pm = changes["point_mapping"]
        if pm:
            b = _batch(v["batch_id"])
            valid = point_map(get_template(v.get("template_code") or b["template_code"]))
            bad = [p for p in pm if str(p) not in valid]
            if bad:
                raise ValidationError(f"Titik tidak dikenal: {bad}")
            pm = [str(p) for p in pm]
        upd["point_mapping_json"] = pm or None
    if "direction_override" in changes:
        d = changes["direction_override"]
        if d not in (None, "", "outbound", "return"):
            raise ValidationError("Arah harus outbound/return atau kosong.")
        upd["direction_override"] = d or None
    if "creation_time" in changes:
        upd["creation_time"] = changes["creation_time"] or None
    info = {k: (changes[k] or None) for k in INFO_FIELDS if k in changes}
    if info.get("event_date"):
        try:
            if not _DATE_RE.fullmatch(info["event_date"]): raise ValueError()
            date.fromisoformat(info["event_date"])
        except ValueError as e: raise ValidationError("Tanggal kalender harus valid (YYYY-MM-DD).") from e
    if info.get("event_time"):
        m = _TIME_RE.match(info["event_time"])
        if not m:
            raise ValidationError("Format waktu harus HH:MM (24 jam).")
        info["event_time"] = f"{int(m.group(1)):02d}:{m.group(2)}"
    upd.update(info)
    template_changed = False
    if changes.get("template_code") and changes["template_code"] != v.get("template_code"):
        if not get_template(changes["template_code"]):
            raise ValidationError("Jenis lokasi (template) tidak dikenal.")
        item = db.query_one("SELECT status FROM batch_items WHERE video_id=?", (vid,))
        if item and item["status"] in ("analyzing", "processing", "analyzed"):
            raise ValidationError("Jenis lokasi tidak dapat diubah saat video sedang dianalisis.")
        upd["template_code"] = changes["template_code"]
        upd["point_mapping_json"] = None  # nomor titik berbeda antar template
        template_changed = True
    if upd:
        db.update("source_videos", vid, upd)
    if any(key in changes for key in INFO_FIELDS):
        _reapply_standard_video_name(vid)
    if template_changed:
        # kandidat AI lama memakai titik template lama -> video perlu dianalisis ulang
        db.execute("DELETE FROM candidate_segments WHERE video_id=? AND origin='ai'", (vid,))
        db.execute("DELETE FROM candidate_segments WHERE video_id=? AND origin='operator'", (vid,))
        db.execute("UPDATE batch_items SET status='waiting', progress=0, stage='Jenis lokasi diubah - perlu analisis ulang', "
                   "candidate_count=0, error=NULL WHERE video_id=? AND status NOT IN ('analyzing','processing')", (vid,))
        for f in db.query("SELECT id FROM final_videos WHERE source_video_id=?", (vid,)):
            db.execute("DELETE FROM final_video_segments WHERE final_video_id=?", (f["id"],))
            tm = get_template(upd["template_code"])
            db.update("final_videos", f["id"], {"template_code": upd["template_code"],
                                                "location_type": tm["location_type"], "updated_at": db.now_iso()})
    if info:
        # informasi video ikut memperbarui video hasil (1 video sumber = 1 video hasil)
        from . import timeline_service
        for f in db.query("SELECT id FROM final_videos WHERE source_video_id=?", (vid,)):
            timeline_service.update_final(f["id"], info)
    return get_video(vid)


def reorder_videos(bid: int, ordered_ids: list[int]) -> list[dict]:
    current = sorted(r["id"] for r in db.query("SELECT id FROM source_videos WHERE batch_id=?", (bid,)))
    if current != sorted(ordered_ids):
        raise ValidationError("Urutan harus memuat seluruh video batch tepat satu kali.")
    for i, vid in enumerate(ordered_ids):
        db.update("source_videos", vid, {"order_index": i})
    return list_items(bid)


# ====================================================================== kelompok lokasi
def create_group(bid: int, name: str, location_name: str | None = None, traffic: str | None = None,
                 event_date: str | None = None, event_time: str | None = None) -> dict:
    b = _batch(bid)
    t = get_template(b["template_code"])
    gid = db.insert("location_groups", {
        "batch_id": bid, "project_id": b["project_id"], "name": name or "Lokasi",
        "location_name": _canonical_transport_location(location_name), "location_type": t["location_type"],
        "traffic_condition": traffic or DEFAULT_TRAFFIC, "event_date": event_date,
        "event_time": event_time, "created_at": db.now_iso()})
    return get_group(gid)


def get_group(gid: int) -> dict:
    g = db.get("location_groups", gid)
    if not g:
        raise NotFound("Kelompok lokasi tidak ditemukan")
    g["location_name"] = _canonical_transport_location(g.get("location_name"))
    g["videos"] = db.query("SELECT id, filename, duration, order_index FROM source_videos "
                           "WHERE location_group_id=? ORDER BY order_index, id", (gid,))
    g["video_count"] = len(g["videos"])
    finals = db.query("SELECT id, status, target_duration, group_ids_json, cross_location FROM final_videos "
                      "WHERE project_id=?", (g["project_id"],))
    g["final_videos"] = [f for f in finals if gid in (f.get("group_ids") or [])]
    return g


def list_groups(bid: int) -> list[dict]:
    return [get_group(r["id"]) for r in db.query("SELECT id FROM location_groups WHERE batch_id=? ORDER BY id", (bid,))]


def update_group(gid: int, changes: dict) -> dict:
    get_group(gid)
    upd = {k: changes[k] for k in ("name", "traffic_condition", "event_date", "event_time")
           if k in changes}
    if "location_name" in changes:
        upd["location_name"] = _canonical_transport_location(changes.get("location_name"))
    if upd.get("event_date"):
        try:
            if not _DATE_RE.fullmatch(upd["event_date"]): raise ValueError()
            date.fromisoformat(upd["event_date"])
        except ValueError as e: raise ValidationError("Tanggal kalender harus valid (YYYY-MM-DD).") from e
    if upd.get("event_time"):
        m=_TIME_RE.fullmatch(upd["event_time"])
        if not m: raise ValidationError("Format waktu harus HH:MM (24 jam).")
        upd["event_time"]=f"{int(m.group(1)):02d}:{m.group(2)}"
    if upd.get("traffic_condition") and upd["traffic_condition"] not in TRAFFIC_CONDITIONS:
        raise ValidationError("Kondisi lalu lintas tidak dikenal.")
    if upd:
        db.update("location_groups", gid, upd)
    return get_group(gid)


def delete_group(gid: int) -> None:
    g = get_group(gid)
    others = db.query("SELECT id FROM location_groups WHERE batch_id=? AND id<>? ORDER BY id", (g["batch_id"], gid))
    if not others:
        raise ValidationError("Batch harus memiliki minimal satu kelompok lokasi.")
    db.execute("UPDATE source_videos SET location_group_id=? WHERE location_group_id=?", (others[0]["id"], gid))
    db.execute("DELETE FROM location_groups WHERE id=?", (gid,))


# ====================================================================== kontrol antrean
def start_batch(bid: int) -> dict:
    b = _batch(bid)
    n = _video_count(bid)
    if n == 0:
        raise ValidationError("Batch belum memiliki video.")
    if n > MAX_BATCH_VIDEOS:
        raise ValidationError(f"Batch berisi {n} video; maksimal {MAX_BATCH_VIDEOS}. Pemrosesan tidak dimulai.")
    if b["status"] in ("running", "queued"):
        return get_batch(bid)
    # video yang gagal/dibatalkan diantrekan ulang saat batch dimulai lagi
    db.execute("UPDATE batch_items SET status='waiting', progress=0, error=NULL, stage=NULL, attempts=0, "
               "retry_after=NULL, error_code=NULL, error_stage=NULL, error_recommendation=NULL, "
               "queue_entered_at=?, defer_reason=NULL, defer_kind=NULL, defer_count=0, "
               "candidate_count=0 WHERE batch_id=? AND status IN ('failed','cancelled')", (time.time(), bid))
    db.update("batch_jobs", bid, {"status": "running", "started_at": b["started_at"] or db.now_iso(),
                                  "finished_at": None, "error": None, "recovered": 0})
    log.info("Batch %s dimulai", bid)
    _wake_batch_dispatcher()
    return get_batch(bid)


def retry_failed_items(bid: int) -> dict:
    """Antrekan ulang item analisis yang gagal secara eksplisit dari Pusat Operasi."""
    b = _batch(bid)
    if b["status"] in ("running", "queued"):
        # Dispatcher yang sedang aktif akan mengambil item waiting berikutnya.
        pass
    failed = db.query("SELECT id FROM batch_items WHERE batch_id=? AND status='failed' ORDER BY id", (bid,))
    if not failed:
        raise ValidationError("Tidak ada video gagal pada batch ini untuk dicoba ulang.")
    ts = db.now_iso()
    for row in failed:
        db.update("batch_items", row["id"], {
            "status": "waiting", "progress": 0.0, "stage": "Retry manual dari Pusat Operasi",
            "error": None, "error_code": None, "error_stage": None, "error_recommendation": None,
            "retry_after": None, "attempts": 0, "candidate_count": 0, "started_at": None, "finished_at": None,
            "queue_entered_at": time.time(), "defer_reason": None, "defer_kind": None, "defer_count": 0,
        })
    db.update("batch_jobs", bid, {
        "status": "running", "started_at": b.get("started_at") or ts,
        "finished_at": None, "error": None, "recovered": 0,
    })
    log.info("Retry manual batch %s: %d item", bid, len(failed))
    _wake_batch_dispatcher()
    return get_batch(bid)


def pause_batch(bid: int) -> dict:
    b = _batch(bid)
    if b["status"] not in ("running", "queued"):
        raise ValidationError("Hanya batch yang berjalan yang dapat dijeda.")
    db.update("batch_jobs", bid, {"status": "paused"})
    return get_batch(bid)


def resume_batch(bid: int) -> dict:
    b = _batch(bid)
    if b["status"] != "paused":
        raise ValidationError("Batch tidak sedang dijeda.")
    db.update("batch_jobs", bid, {"status": "running", "recovered": 0})
    _wake_batch_dispatcher()
    return get_batch(bid)


def cancel_batch(bid: int) -> dict:
    from ..workers import batch_worker
    _batch(bid)
    db.update("batch_jobs", bid, {"status": "cancelled", "finished_at": db.now_iso()})
    db.execute("UPDATE batch_items SET status='cancelled', finished_at=? WHERE batch_id=? AND status='waiting'",
               (db.now_iso(), bid))
    for it in db.query("SELECT id FROM batch_items WHERE batch_id=? AND status IN ('analyzing','processing','analyzed')",
                       (bid,)):
        batch_worker.request_cancel(it["id"])
    return get_batch(bid)


def refresh_batch_status(bid: int) -> None:
    b = db.get("batch_jobs", bid)
    if not b or b["status"] in ("paused", "cancelled", "draft"):
        return
    st = batch_stats(bid)
    if st["waiting"] or st["processing"]:
        return
    by = st["by_status"]
    if st["total"] and by["review"] == 0 and by["done"] > 0:
        status = "completed"  # semua video selesai (sisanya gagal/dibatalkan)
    elif by["review"] or by["done"]:
        status = "review"
    elif by["failed"] == st["total"]:
        status = "failed"
    else:
        status = "review"
    if status != b["status"]:
        db.update("batch_jobs", bid, {"status": status, "finished_at": db.now_iso()})
        if status == "failed":
            try:
                from .reporting_service import enqueue_event
                enqueue_event('trimmer_batch_failed','Batch Trimmer gagal',f"Batch {bid} seluruh item gagal. Periksa riwayat batch dan alasan kegagalan tiap video.",f"trimmer-batch:{bid}:failed")
            except Exception:
                pass


def mark_reviewed(bid: int) -> dict:
    """Tandai seluruh video berstatus 'Menunggu review' sebagai 'Selesai'."""
    db.execute("UPDATE batch_items SET status='done', finished_at=? WHERE batch_id=? AND status='review'",
               (db.now_iso(), bid))
    refresh_batch_status(bid)
    return get_batch(bid)


# ====================================================================== pemulihan
def recover_on_startup() -> dict:
    """Pulihkan status setelah aplikasi ditutup/crash."""
    # Keep user-paused/cancelled batches untouched; interrupted active batches resume.
    with db.transaction() as conn:
        stuck = conn.execute("""SELECT i.id,i.video_id,b.status AS batch_status,v.path FROM batch_items i
            JOIN batch_jobs b ON b.id=i.batch_id JOIN source_videos v ON v.id=i.video_id WHERE i.status IN ('analyzing','analyzed','processing')""").fetchall()
        for it in stuck:
            # Reuse an already committed analysis if the original file signature still matches.
            last = conn.execute("SELECT id,status,result_json FROM analysis_jobs WHERE batch_item_id=? ORDER BY id DESC LIMIT 1", (it["id"],)).fetchone()
            if last and last["status"] == "done" and it["batch_status"] != "cancelled":
                try:
                    result = json.loads(last["result_json"] or "{}")
                    sig = result.get("source_signature") or {}
                    st = Path(it["path"]).stat()
                    count = conn.execute("SELECT COUNT(*) FROM candidate_segments WHERE analysis_job_id=?", (last["id"],)).fetchone()[0]
                    if sig == {"size_bytes": st.st_size, "mtime_ns": st.st_mtime_ns} and result.get("candidate_storage", {}).get("saved") == count:
                        result.setdefault("warnings", []).append("AI Cinematic Editor: verifikasi jadwal setelah pemulihan commit.")
                        conn.execute("UPDATE analysis_jobs SET result_json=? WHERE id=?", (json.dumps(result, ensure_ascii=False), last["id"]))
                        conn.execute("UPDATE batch_items SET status='review',progress=1,candidate_count=?,stage='Analisis tersimpan; editorial dipulihkan',finished_at=? WHERE id=?", (count, db.now_iso(), it["id"]))
                        continue
                except (OSError, ValueError, TypeError, AttributeError):
                    pass
            # Never delete candidates or committed reports during restart. A new analysis
            # replaces AI candidates only in its successful commit transaction.
            conn.execute("UPDATE analysis_jobs SET status='interrupted',finished_at=? WHERE batch_item_id=? AND status='running'",
                         (db.now_iso(), it["id"]))
            state = "cancelled" if it["batch_status"] == "cancelled" else "waiting"
            conn.execute("UPDATE batch_items SET status=?,progress=0,stage=?,finished_at=NULL WHERE id=?",
                         (state, "Pemulihan: pekerjaan belum selesai", it["id"]))
        batches = conn.execute("SELECT id FROM batch_jobs WHERE status IN ('running','queued')").fetchall()
        for b in batches:
            conn.execute("UPDATE batch_jobs SET status='queued',recovered=1 WHERE id=?", (b["id"],))
    settings = db.get_settings()
    max_export_retries = max(0, min(3, int(settings.get("export_retry_attempts", 2) or 0)))
    max_export_attempts = max_export_retries + 1
    exports = db.query("SELECT id, final_video_id, kind, status, attempts, output_path, output_files_json "
                       "FROM export_jobs WHERE status IN ('queued','running') ORDER BY id")
    exports_requeued = exports_failed = 0
    for e in exports:
        attempts = int(e.get("attempts") or 0)
        # A queued job may not have started yet. A running job is retried only while
        # it still has retry budget. The partial output belongs to this job's unique path.
        can_retry = e["status"] == "queued" or attempts < max_export_attempts
        if can_retry:
            # An interrupted render may already contain a valid final file. Preserve it
            # (and sidecars/partials) rather than guessing which output is disposable.
            if e.get("output_path"):
                log.warning("Recovery export %s: previous output preserved at %s", e["id"], e["output_path"])
            db.update("export_jobs", e["id"], {
                "status": "queued", "progress": 0.0, "output_path": None,
                "error": "Ekspor terputus; retry otomatis. Output lama dipertahankan: " + str(e.get("output_path") or "belum ada"),
                "finished_at": None,
            })
            if e["kind"] == "final":
                db.execute("UPDATE final_videos SET status='exporting' WHERE id=?", (e["final_video_id"],))
            exports_requeued += 1
        else:
            db.update("export_jobs", e["id"], {
                "status": "failed", "error": "Ekspor terputus dan batas retry otomatis telah habis.",
                "finished_at": db.now_iso(),
            })
            if e["kind"] == "final":
                db.execute("UPDATE final_videos SET status='failed' WHERE id=? AND status='exporting'",
                           (e["final_video_id"],))
            exports_failed += 1
    if stuck or batches or exports:
        log.info("Pemulihan: %d item, %d batch, %d ekspor dijadwalkan ulang, %d ekspor gagal permanen",
                 len(stuck), len(batches), exports_requeued, exports_failed)
    return {"items_requeued": len(stuck), "batches_paused": 0, "batches_resumed": len(batches),
            "exports_requeued": exports_requeued, "exports_failed": exports_failed}


# ====================================================================== laporan
def batch_report(bid: int) -> dict:
    b = get_batch(bid)
    items = list_items(bid)
    finals = db.query("SELECT * FROM final_videos WHERE batch_id=? ORDER BY id", (bid,))
    exports_ok, exports_failed = [], []
    for f in finals:
        for e in db.query("SELECT * FROM export_jobs WHERE final_video_id=? AND kind IN ('final','individual')", (f["id"],)):
            rec = {"export_id": e["id"], "final_video_id": f["id"], "kind": e["kind"],
                   "file": e["output_path"], "error": e["error"], "duration": e["duration"]}
            (exports_ok if e["status"] == "done" else exports_failed if e["status"] == "failed" else []).append(rec)
    return {
        "batch": {k: b[k] for k in ("id", "name", "project_name", "template_name", "final_duration", "trip_mode",
                                     "concurrency", "status", "status_label", "created_at", "started_at", "finished_at")},
        "stats": b["stats"],
        "groups": [{"id": g["id"], "name": g["name"], "location_name": g["location_name"],
                    "video_count": g["video_count"]} for g in b["groups"]],
        "videos": [{"no": i + 1, "filename": it["filename"], "duration": it["duration"], "status": it["status_label"],
                    "candidates": it["candidate_count"], "error": it["error"] or it["probe_error"]}
                   for i, it in enumerate(items)],
        "final_videos": [{"id": f["id"], "status": f["status"], "location_name": f["location_name"],
                          "traffic_condition": f["traffic_condition"], "target_duration": f["target_duration"]}
                         for f in finals],
        "exports_succeeded": exports_ok,
        "exports_failed": exports_failed,
        "generated_at": db.now_iso(),
    }


def delete_batch_if_empty(bid: int) -> None:
    """Hapus batch draf tanpa video (dipakai bila impor gagal saat membuat batch)."""
    b = db.get("batch_jobs", bid)
    if b and b["status"] == "draft" and not _video_count(bid):
        db.execute("DELETE FROM batch_jobs WHERE id=?", (bid,))
