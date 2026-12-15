"""Pustaka media terpadu untuk seluruh hasil Drone Video Downloader.

File tidak disalin: pustaka hanya mengindeks path lokal dan metadata laporan/YouTube.
Operasi bersifat idempotent sehingga riwayat lama dapat dipulihkan saat pertama dibuka.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ..database import db
from . import batch_service
from ..core.templates_config import all_templates

log = logging.getLogger(__name__)

_OK = {"success", "skipped"}
_AUTO_TRIMMER_LOCK = threading.RLock()
_INGESTION_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="media-ingestion-enrichment")
_INGESTION_PENDING: set[str] = set()
_INGESTION_PENDING_LOCK = threading.Lock()


def _path_key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(path))))


def _standard_display_filename(path: Path, info: dict, *, existing_source_id: int | None = None,
                               used_names: set[str] | None = None) -> str:
    fields = batch_service.info_from_download(info)
    # Do not manufacture date/time/location placeholders for files whose event
    # identity is not yet evidenced. Keep their original name until metadata lands.
    if not (fields.get("location_name") and fields.get("event_date") and fields.get("event_time")):
        return path.name
    if used_names is None:
        used_rows = db.query("SELECT filename FROM source_videos WHERE (? IS NULL OR id<>?)", (existing_source_id, existing_source_id))
        used = {str(row.get("filename") or "").casefold() for row in used_rows}
    else:
        used = used_names
    return batch_service._canonical_source_filename(
        {**info, **fields, "_skip_traffic_db_lookup": True}, path.suffix.lower() or ".mp4", used_names=used
    )


def _schedule_ingestion_enrichment(media_id: int, path: str, initial_metadata: dict) -> bool:
    """Enrich metadata in the background after immediate Trimmer dispatch."""
    try:
        from .process_control import is_paused, is_stopping
        if is_paused() or is_stopping():
            return False
    except Exception:
        pass
    key = _path_key(path)
    with _INGESTION_PENDING_LOCK:
        if key in _INGESTION_PENDING:
            return False
        _INGESTION_PENDING.add(key)

    def work() -> None:
        try:
            from .ingestion_intelligence import inspect_video
            enriched = inspect_video(key, existing_metadata=initial_metadata)
            current = db.query_one("SELECT metadata_json FROM media_library WHERE id=?", (media_id,)) or {}
            raw = current.get("metadata") if isinstance(current.get("metadata"), dict) else current.get("metadata_json")
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw or "{}")
                except (TypeError, ValueError):
                    raw = {}
            merged = {**(raw if isinstance(raw, dict) else {}), **enriched,
                      "ingestion_pipeline": {**(enriched.get("ingestion_pipeline") or {}),
                                             "status": "completed", "completed_at": db.now_iso()}}
            db.update("media_library", media_id, {"metadata_json": merged, "updated_at": db.now_iso()})
            source = db.query_one("SELECT id, metadata_json, source_meta_json FROM source_videos WHERE path=? ORDER BY id LIMIT 1", (key,))
            if source:
                def parsed(value):
                    if isinstance(value, dict): return value
                    try: return json.loads(value or "{}") if isinstance(value, str) else {}
                    except (TypeError, ValueError): return {}
                db.update("source_videos", int(source["id"]), {
                    "metadata_json": {**parsed(source.get("metadata_json")), **enriched},
                    "source_meta_json": {**parsed(source.get("source_meta_json")), **enriched},
                })
        except Exception as exc:  # noqa: BLE001
            try:
                current = db.query_one("SELECT metadata_json FROM media_library WHERE id=?", (media_id,)) or {}
                raw = current.get("metadata") if isinstance(current.get("metadata"), dict) else current.get("metadata_json")
                if isinstance(raw, str):
                    try: raw = json.loads(raw or "{}")
                    except (TypeError, ValueError): raw = {}
                merged = dict(raw) if isinstance(raw, dict) else {}
                merged["ingestion_pipeline"] = {"version": "rev115", "status": "warning",
                    "source_preserved": True, "warning": f"{type(exc).__name__}: {str(exc)[:220]}"}
                db.update("media_library", media_id, {"metadata_json": merged, "updated_at": db.now_iso()})
            except Exception:
                pass
        finally:
            # Optional local-LLM event extraction is a second independent job.
            # It enriches missing node/date/time fields without delaying Trimmer.
            try:
                from . import event_metadata_service
                event_metadata_service.schedule(media_id, key, initial_metadata)
            except Exception:
                pass
            with _INGESTION_PENDING_LOCK:
                _INGESTION_PENDING.discard(key)

    try:
        _INGESTION_EXECUTOR.submit(work)
        return True
    except Exception:
        with _INGESTION_PENDING_LOCK:
            _INGESTION_PENDING.discard(key)
        return False


def register_download(path: str | os.PathLike[str], metadata: dict[str, Any] | None = None,
                      *, batch_id: str | None = None, job_id: str | None = None,
                      report_date: str | None = None) -> dict | None:
    """Daftarkan file unduhan secara idempotent; aman dipanggil ulang dari worker."""
    raw_path = _path_key(path)
    p = Path(raw_path)
    if not p.is_file():
        return None
    info = dict(metadata or {})
    try:
        from .metadata_normalization import enrich_monitoring_metadata
        info = enrich_monitoring_metadata(info, lookup_database=True)
    except Exception:
        pass
    info.setdefault("report_date", report_date)
    # Do not block download registration or Trimmer dispatch on secondary
    # metadata/lighting sampling. The full ingestion enrichment is scheduled only
    # after the shared Media Library row and Trimmer batch are available.
    info.setdefault("ingestion_pipeline", {"version": "rev115", "status": "queued",
                    "metadata_enriched": False, "source_file_preserved": True})
    now = db.now_iso()
    size = p.stat().st_size
    existing_source = db.query_one("SELECT id FROM source_videos WHERE path=? ORDER BY id LIMIT 1", (raw_path,))
    display_filename = _standard_display_filename(p, info, existing_source_id=int(existing_source["id"]) if existing_source else None)
    info.update({"standard_filename": display_filename,
                 "standard_filename_schema": "rev13511_clipped_location_eventdate_eventtime_normalized_traffic",
                 "standard_filename_status": "display_standardized"})
    db.execute(
        """INSERT INTO media_library(path, filename, size_bytes, metadata_json,
                   downloader_batch_id, downloader_job_id, report_date, status, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(path) DO UPDATE SET filename=excluded.filename, size_bytes=excluded.size_bytes,
             metadata_json=excluded.metadata_json,
             downloader_batch_id=COALESCE(excluded.downloader_batch_id, media_library.downloader_batch_id),
             downloader_job_id=COALESCE(excluded.downloader_job_id, media_library.downloader_job_id),
             report_date=COALESCE(excluded.report_date, media_library.report_date),
             status='available', updated_at=excluded.updated_at""",
        (raw_path, display_filename, size, json.dumps(info, ensure_ascii=False, default=str),
         batch_id, job_id, report_date, "available", now, now),
    )
    row = db.query_one("SELECT * FROM media_library WHERE path=?", (raw_path,))
    # AI Studio reference videos are shared analysis inputs, not editing sources.
    # Keep their media_library row so AI Analysis and Transport Intelligence can
    # consume the same physical file, but never create Trimmer source_videos/batches.
    if info.get("trimmer_excluded") is True or info.get("source_purpose") == "training_reference_only":
        return row
    try:
        mirrored = mirror_to_trimmer_library(row)
        if isinstance(mirrored, dict):
            info["automatic_trimmer"] = mirrored.get("automatic_trimmer") or {}
            db.update("media_library", int(row["id"]), {"metadata_json": info, "updated_at": db.now_iso()})
            row = db.query_one("SELECT * FROM media_library WHERE path=?", (raw_path,))
    except Exception as exc:
        # Keep Downloader history, but persist the error so the dashboard can retry/diagnose.
        info["automatic_trimmer"] = {"status": "queued_retry", "error": f"{type(exc).__name__}: {str(exc)[:350]}"}
        try:
            db.update("media_library", int(row["id"]), {"metadata_json": info, "updated_at": db.now_iso()})
            row = db.query_one("SELECT * FROM media_library WHERE path=?", (raw_path,))
        except Exception:
            pass
    if row and row.get("id"):
        _schedule_ingestion_enrichment(int(row["id"]), raw_path, info)
    return row



_SYNC_DOWNLOAD_HISTORY_LOCK = threading.RLock()

def sync_download_history(manager) -> int:
    """Reconcile successful downloader jobs into the persistent media library.

    This is deliberately additive and idempotent: it never deletes downloader
    history, moves media, or treats a missing output file as a successful import.
    Existing media_library rows are left untouched; only completed files absent
    from the library are registered.
    """
    if manager is None:
        return 0
    with _SYNC_DOWNLOAD_HISTORY_LOCK:
        batches = manager.list()
        added = 0
        seen_paths: set[str] = set()
        for batch in batches or []:
            if hasattr(batch, "to_dict") and callable(batch.to_dict):
                try:
                    batch_data = batch.to_dict()
                except TypeError:
                    batch_data = batch.to_dict(include_jobs=True)
            elif isinstance(batch, dict):
                batch_data = batch
            else:
                continue
            if not isinstance(batch_data, dict):
                continue
            batch_id = str(batch_data.get("id") or "") or None
            report_date = str(batch_data.get("report_date") or "")[:10] or None
            jobs = batch_data.get("jobs") if isinstance(batch_data.get("jobs"), list) else []
            for job in jobs:
                if not isinstance(job, dict):
                    if hasattr(job, "to_dict") and callable(job.to_dict):
                        job = job.to_dict()
                    else:
                        continue
                status = str(job.get("status") or "").strip().casefold()
                if status not in _OK:
                    continue
                output = job.get("output_path") or job.get("final_path") or job.get("path")
                if not output:
                    continue
                try:
                    path = Path(str(output)).expanduser()
                    if not path.is_file() or path.stat().st_size <= 0:
                        continue
                    path_key = _path_key(path)
                except (OSError, ValueError, TypeError):
                    continue
                if path_key in seen_paths:
                    continue
                seen_paths.add(path_key)
                try:
                    existing = db.query_one("SELECT id FROM media_library WHERE path=?", (path_key,))
                except Exception:
                    # Test doubles and a first-time database bootstrap may not
                    # expose a queryable DB yet; register_download remains the
                    # authoritative persistence boundary and handles failures.
                    existing = None
                if existing:
                    continue
                metadata = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
                metadata = dict(metadata)
                if job.get("url") and not metadata.get("url_original"):
                    metadata["url_original"] = job.get("url")
                if job.get("final_filename") and not metadata.get("filename"):
                    metadata["filename"] = job.get("final_filename")
                row = register_download(
                    str(path), metadata, batch_id=batch_id,
                    job_id=str(job.get("id") or "") or None,
                    report_date=report_date,
                )
                if row:
                    added += 1
        return added


def _ensure_library_project() -> int:
    """Legacy neutral project retained for unclassified/shared non-transport media."""
    row = db.query_one("SELECT id FROM projects WHERE name=? ORDER BY id LIMIT 1", ("Media Library · Shared",))
    if row:
        return int(row["id"])
    templates = all_templates()
    if not templates:
        raise RuntimeError("Template dasar belum tersedia untuk pustaka media bersama.")
    code = templates[0]["code"]
    now = db.now_iso()
    return int(db.insert("projects", {"name": "Media Library · Shared",
        "description": "Proyek kompatibilitas untuk media yang simpul transportasinya belum teridentifikasi.",
        "template_code": code, "location_name": None, "created_at": now, "updated_at": now}))


def _ensure_node_project(location: str, *, template_code: str | None = None) -> int:
    """Return one stable Trimmer project per canonical physical transport node."""
    canonical = _location_candidate_from_text(location) or str(location or "").strip()
    if not canonical or canonical == "Simpul Belum Teridentifikasi":
        return _ensure_library_project()
    # Resolve aliases and compound-site members to the same node-project. Exact
    # string lookup created duplicate projects for labels such as Sta/Stasiun,
    # Cikatama/Cikatama I, and one member of a registered compound facility.
    row = db.query_one(
        "SELECT id FROM projects WHERE location_name=? ORDER BY "
        "CASE WHEN name=? THEN 0 ELSE 1 END, id LIMIT 1", (canonical, canonical))
    if not row:
        try:
            from .site_identity import key as site_key, compound_group
            def _project_identity(value):
                group = compound_group(value)
                if group:
                    return "compound:" + "|".join(sorted(site_key(point) for point in group))
                return site_key(value)
            target_identity = _project_identity(canonical)
            candidates = db.query("SELECT id, location_name, name FROM projects WHERE COALESCE(location_name,'')<>'' ORDER BY id")
            row = next((candidate for candidate in candidates
                        if _project_identity(candidate.get("location_name") or candidate.get("name")) == target_identity), None)
        except Exception:
            row = None
    if row:
        project_id = int(row["id"])
        current = db.get("projects", project_id) or {}
        if template_code and current.get("template_code") != template_code:
            # Project template remains operator-owned; only fill a missing/invalid value.
            if not current.get("template_code"):
                db.update("projects", project_id, {"template_code": template_code, "updated_at": db.now_iso()})
        return project_id
    templates = all_templates()
    inferred_code = batch_service.detect_template(canonical)
    default_code = (template_code if template_code and any(t.get("code") == template_code for t in templates)
                    else (inferred_code if inferred_code and any(t.get("code") == inferred_code for t in templates)
                          else (templates[0]["code"] if templates else None)))
    if not default_code:
        raise RuntimeError("Template dasar belum tersedia untuk proyek simpul transportasi.")
    now = db.now_iso()
    return int(db.insert("projects", {
        "name": canonical,
        "description": f"Proyek otomatis untuk seluruh batch dan video pada simpul {canonical}.",
        "template_code": default_code, "location_name": canonical,
        "created_at": now, "updated_at": now,
    }))


def _location_candidate_from_text(value: str) -> str | None:
    """Extract and standardize a physical transport node, never its publisher."""
    raw = str(value or "")
    if not raw.strip():
        return None
    try:
        from .node_naming import normalize_transport_node_name, is_organization_label
    except Exception:
        return None
    text = re.sub(r"[_]+", " ", raw)
    aliases = (
        (("pelabuhan ketapang", "pel ketapang"), "Pelabuhan Ketapang"),
        (("pelabuhan gilimanuk", "pel gilimanuk"), "Pelabuhan Gilimanuk"),
        (("pelabuhan merak", "pel merak"), "Pelabuhan Merak"),
        (("pelabuhan bakauheni", "pel bakauheni"), "Pelabuhan Bakauheni"),
        (("pelabuhan tanjung priok", "pel tanjung priok"), "Pelabuhan Tanjung Priok"),
        (("pelabuhan tanjung perak", "pel tanjung perak"), "Pelabuhan Tanjung Perak"),
    )
    folded = text.casefold()
    for needles, canonical in aliases:
        if any(re.search(r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])", folded)
               for needle in needles):
            return canonical

    # Facility markers may occur after an institutional publisher prefix or
    # date/time prefix in the original filename. RA is expanded only before a
    # kilometre/number token to avoid confusing names such as RA Kartini.
    marker_pattern = re.compile(
        r"(?:\b(?:pelabuhan|pelab\.?|pel\.?|sta\.?|stasiun|st\.?|jalan|jl\.?|ja|jt|"
        r"rest\s*area|restarea|bandara|terminal|tta|ttb|ttc|dermaga|simpang|jembatan|gerbang\s+tol|"
        r"ruas|tol|gt|km)\b|\bra\.?\s*(?=(?:km\s*)?\d))", re.I)
    match = marker_pattern.search(text)
    if match:
        candidate_text = text[match.start():]
        # A pipe explicitly separates the node from date/time/traffic metadata.
        candidate_text = re.split(r"[|]", candidate_text, maxsplit=1)[0]
        candidate_text = re.sub(r"[_]+", " ", candidate_text)
        candidate = normalize_transport_node_name(candidate_text)
        if candidate and not is_organization_label(candidate):
            return candidate

    # A complete canonical value is also accepted from structured text. A plain
    # institution, channel, province, or UPT-only label returns an empty value.
    candidate = normalize_transport_node_name(text)
    if candidate and not is_organization_label(candidate) and marker_pattern.search(text):
        return candidate
    return None


def _extract_location_from_video_content(path_value: str) -> str | None:
    """Best-effort OCR fallback, invoked only when filename and metadata lack a node."""
    path = Path(str(path_value or ""))
    if not path.is_file():
        return None
    cap = None
    text_parts = []
    try:
        import cv2
        import pytesseract
        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            return None
        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if frame_count <= 0:
            return None
        # Sparse samples only: this is a naming fallback, not a second video-analysis pass.
        positions = sorted({int(frame_count * ratio) for ratio in (0.08, 0.25, 0.50, 0.75, 0.92)})
        for position in positions:
            cap.set(cv2.CAP_PROP_POS_FRAMES, position)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            height, width = frame.shape[:2]
            if width > 1280:
                frame = cv2.resize(frame, (1280, max(1, round(height * 1280 / width))))
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            # OCR both contrast-enhanced and original grayscale to preserve signage.
            enhanced = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
            for image in (enhanced, gray):
                try:
                    text_parts.append(pytesseract.image_to_string(image, config="--oem 1 --psm 11")[:1200])
                except Exception:
                    continue
            candidate = _location_candidate_from_text(" ".join(text_parts))
            if candidate:
                return candidate
    except Exception as exc:
        log.debug("OCR identifikasi simpul tidak tersedia untuk %s: %s", path.name, str(exc)[:160])
    finally:
        if cap is not None:
            cap.release()
    return _location_candidate_from_text(" ".join(text_parts)) if text_parts else None

def _resolve_node_name(info: dict) -> str:
    """Priority: media filename/title -> structured metadata -> OCR/visual content text."""
    info = info if isinstance(info, dict) else {}
    # 1) Filename/title is the strongest contextual clue, but institution names are
    # deliberately ignored because they often identify the uploader, not the site.
    for key in ("source_filename", "filename", "original_filename", "title", "video_title"):
        candidate = _location_candidate_from_text(str(info.get(key) or ""))
        if candidate:
            return candidate
    # 2) Structured metadata from downloader/report forms.
    for key in ("location", "location_name", "node_name", "parsed_location",
                "report_location", "monitoring_location", "site_name"):
        candidate = _location_candidate_from_text(str(info.get(key) or ""))
        if candidate:
            return candidate
    # 3) Content-derived text is a fallback only (OCR/transcript/visual notes).
    content_parts = []
    for key in ("ocr_text", "visual_text", "content_text", "transcript",
                "description", "notes", "analysis_text", "detected_signage"):
        value = info.get(key)
        if isinstance(value, (list, tuple)):
            content_parts.extend(str(item) for item in value[:20])
        elif value:
            content_parts.append(str(value))
    candidate = _location_candidate_from_text(" ".join(content_parts))
    return candidate or ""


def _auto_node_day_key(info: dict) -> tuple[str, str, str]:
    """Stable identity for one event day at one canonical transport node."""
    info = info if isinstance(info, dict) else {}
    fields = batch_service.info_from_download(info)
    location = _resolve_node_name(info)
    if not location:
        fallback = str(fields.get("location_name") or info.get("location") or info.get("location_name")
                       or info.get("node_name") or "").strip()
        try:
            from .node_naming import normalize_transport_node_name
            fallback = normalize_transport_node_name(fallback)
        except Exception:
            fallback = ""
        location = fallback or "Simpul Belum Teridentifikasi"
    date_value = next((str(info.get(key) or fields.get(key) or "").strip()
                       for key in ("event_date", "date", "report_date", "recorded_date", "published_date")
                       if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(info.get(key) or fields.get(key) or "").strip())), "")
    if not date_value:
        date_value = "Tanggal Belum Teridentifikasi"
    slug = re.sub(r"[^a-z0-9]+", "-", location.casefold()).strip("-") or "simpul-belum-teridentifikasi"
    return location, date_value, f"{slug}|{date_value}"


def _auto_batch_name(event_date: str, sequence: int = 1) -> str:
    base = f"Auto · {event_date}"
    return base if sequence <= 1 else f"{base} · {sequence:02d}"


def _batch_item_count(batch_id: int) -> int:
    # source_videos is the authoritative inventory; legacy rows can temporarily
    # exist without batch_items while a previous interrupted import is recovered.
    return int(db.scalar("SELECT COUNT(*) FROM source_videos WHERE batch_id=?", (batch_id,)) or 0)


def _move_idle_legacy_auto_batches(project_id: int, location: str, event_date: str,
                                   *, template_code: str | None = None) -> int:
    """Consolidate idle legacy node/day batches into the node project without losing outputs.

    Running batches are intentionally left untouched: moving live work items while a
    worker owns them can cause duplicate dispatch. They are eligible for a later pass.
    """
    legacy_pattern = f"Auto · {location} · {event_date}%"
    legacy = db.query(
        "SELECT id, project_id, name, status FROM batch_jobs WHERE id NOT IN "
        "(SELECT id FROM batch_jobs WHERE project_id=? AND name LIKE ?) AND name LIKE ? ORDER BY id",
        (project_id, _auto_batch_name(event_date) + "%", legacy_pattern),
    )
    moved = 0
    for old in legacy:
        old_id = int(old["id"])
        active = int(db.scalar(
            "SELECT COUNT(*) FROM batch_items WHERE batch_id=? AND status IN "
            "('analyzing','processing','analyzed')", (old_id,)) or 0)
        try:
            from ..workers.batch_worker import active_items
            active_ids = set(active_items())
        except Exception:
            active_ids = set()
        owned = db.query("SELECT id FROM batch_items WHERE batch_id=?", (old_id,))
        has_live_worker = any(int(row["id"]) in active_ids for row in owned)
        if active or has_live_worker:
            continue
        items = db.query("SELECT id, video_id FROM batch_items WHERE batch_id=? ORDER BY id", (old_id,))
        first_target_id = None
        for item in items:
            target = _find_or_create_node_day_batch(
                project_id, {"location": location, "event_date": event_date},
                template_code=template_code, _skip_legacy_merge=True)
            target_id = int(target["id"])
            if first_target_id is None:
                first_target_id = target_id
            target_group = db.query_one("SELECT id FROM location_groups WHERE batch_id=? ORDER BY id LIMIT 1", (target_id,))
            video_id = int(item["video_id"])
            # Keep item status/progress/error/attempt history intact; only its owner changes.
            db.update("batch_items", int(item["id"]), {"batch_id": target_id})
            db.update("source_videos", video_id, {
                "project_id": project_id, "batch_id": target_id,
                "location_group_id": int(target_group["id"]) if target_group else None,
            })
            db.execute("UPDATE final_videos SET project_id=?, batch_id=? WHERE source_video_id=?",
                       (project_id, target_id, video_id))
            moved += 1
        # Recover source rows left behind by an interrupted legacy import that never
        # created its batch_items record. Do not let deleting the old batch cascade-delete them.
        orphan_rows = db.query(
            "SELECT sv.id FROM source_videos sv LEFT JOIN batch_items bi ON bi.video_id=sv.id "
            "WHERE sv.batch_id=? AND bi.id IS NULL ORDER BY sv.id", (old_id,))
        for orphan in orphan_rows:
            target = _find_or_create_node_day_batch(
                project_id, {"location": location, "event_date": event_date},
                template_code=template_code, _skip_legacy_merge=True)
            target_id = int(target["id"])
            if first_target_id is None:
                first_target_id = target_id
            target_group = db.query_one("SELECT id FROM location_groups WHERE batch_id=? ORDER BY id LIMIT 1", (target_id,))
            video_id = int(orphan["id"])
            db.update("source_videos", video_id, {
                "project_id": project_id, "batch_id": target_id,
                "location_group_id": int(target_group["id"]) if target_group else None,
            })
            db.insert("batch_items", {"batch_id": target_id, "video_id": video_id,
                                       "status": "waiting", "progress": 0,
                                       "queue_entered_at": time.time(), "defer_count": 0,
                                       "stage": "Pemulihan item dari batch otomatis lama"})
            db.execute("UPDATE final_videos SET project_id=?, batch_id=? WHERE source_video_id=?",
                       (project_id, target_id, video_id))
            moved += 1
        # Preserve custom group IDs (final_videos.group_ids_json may reference them).
        # Their video-level group links are moved to the destination batch's canonical group.
        if first_target_id is not None:
            db.execute("UPDATE location_groups SET project_id=?, batch_id=? WHERE batch_id=?",
                       (project_id, first_target_id, old_id))
        # Rehome any final outputs not linked through source_video_id but still owned by this batch.
        if first_target_id is not None:
            db.execute("UPDATE final_videos SET project_id=?, batch_id=? WHERE batch_id=?",
                       (project_id, first_target_id, old_id))
        remaining = int(db.scalar("SELECT COUNT(*) FROM batch_items WHERE batch_id=?", (old_id,)) or 0)
        if not remaining:
            db.execute("DELETE FROM batch_jobs WHERE id=?", (old_id,))
    return moved


def _find_or_create_node_day_batch(project_id: int, info: dict, *, template_code: str | None = None,
                                   _skip_legacy_merge: bool = False) -> dict:
    location, event_date, _group_key = _auto_node_day_key(info)
    settings = db.get_settings()
    final_duration = int(settings.get("default_final_duration", 15) or 15)
    if final_duration not in batch_service.FINAL_DURATIONS:
        final_duration = 15
    trip_mode = str(settings.get("default_trip_mode", "round_trip") or "round_trip")
    if trip_mode not in batch_service.TRIP_MODES:
        trip_mode = "round_trip"
    concurrency = int(settings.get("default_concurrency", 2) or 2)
    project = db.get("projects", project_id) or {}
    # A batch represents an event date. The node is represented by the project.
    base_name = _auto_batch_name(event_date)
    query = getattr(db, "query", None)
    rows = query("SELECT id, name FROM batch_jobs WHERE project_id=? AND name LIKE ? ORDER BY id",
                 (project_id, base_name + "%")) if callable(query) else []
    for row in rows:
        if _batch_item_count(int(row["id"])) < batch_service.MAX_BATCH_VIDEOS:
            selected = batch_service.get_batch(int(row["id"]))
            break
    else:
        selected = None
    if not _skip_legacy_merge and callable(query):
        _move_idle_legacy_auto_batches(project_id, location, event_date, template_code=template_code)
        # A legacy migration may have filled the first available daily batch.
        rows = query("SELECT id, name FROM batch_jobs WHERE project_id=? AND name LIKE ? ORDER BY id",
                     (project_id, base_name + "%"))
        selected = next((batch_service.get_batch(int(row["id"])) for row in rows
                         if _batch_item_count(int(row["id"])) < batch_service.MAX_BATCH_VIDEOS), None)
    if selected:
        return selected
    sequence = len(rows) + 1
    return batch_service.create_batch(
        project_id, _auto_batch_name(event_date, sequence), final_duration, trip_mode,
        concurrency=concurrency, template_code=template_code or project.get("template_code"),
    )



def _reconcile_auto_batch_node_name(batch_id: int, info: dict) -> bool:
    """Normalize legacy auto-batch identity to project=node, batch=event date."""
    batch = db.get("batch_jobs", int(batch_id)) or {}
    old_name = str(batch.get("name") or "")
    if not old_name.startswith("Auto · "):
        return False
    location, event_date, _ = _auto_node_day_key(info)
    if location == "Simpul Belum Teridentifikasi":
        return False
    if event_date == "Tanggal Belum Teridentifikasi":
        existing_date = re.search(r"(\d{4}-\d{2}-\d{2})", old_name)
        if existing_date:
            event_date = existing_date.group(1)
    members = db.query(
        "SELECT sv.id, sv.filename, sv.path, sv.source_meta_json, sv.metadata_json, "
        "sv.location_name, sv.event_date FROM source_videos sv "
        "JOIN batch_items bi ON bi.video_id=sv.id WHERE bi.batch_id=?",
        (int(batch_id),),
    )
    resolved = []
    for member in members:
        meta = member.get("source_meta") or member.get("source_meta_json") or member.get("metadata_json") or {}
        if isinstance(meta, str):
            try: meta = json.loads(meta or "{}")
            except (TypeError, ValueError): meta = {}
        candidate_info = {**(meta if isinstance(meta, dict) else {}),
                          "source_filename": member.get("filename") or member.get("path") or "",
                          "location": member.get("location_name") or (meta.get("location") if isinstance(meta, dict) else ""),
                          "event_date": member.get("event_date") or (meta.get("event_date") or meta.get("date") if isinstance(meta, dict) else "")}
        candidate = _resolve_node_name(candidate_info)
        if candidate:
            resolved.append(candidate)
    if resolved and any(value != location for value in resolved):
        return False
    suffix_match = re.search(r" · \d{4}-\d{2}-\d{2} · (\d{2})$", old_name)
    suffix = suffix_match.group(1) if suffix_match else None
    new_name = _auto_batch_name(event_date, int(suffix) if suffix else 1)
    project_id = _ensure_node_project(location, template_code=batch.get("template_code"))
    changed = new_name != old_name or int(batch.get("project_id") or 0) != project_id
    if not changed:
        return False
    db.update("batch_jobs", int(batch_id), {"name": new_name, "project_id": project_id})
    db.execute("UPDATE source_videos SET project_id=? WHERE batch_id=?", (project_id, int(batch_id)))
    db.execute("UPDATE final_videos SET project_id=? WHERE batch_id=?", (project_id, int(batch_id)))
    db.execute("UPDATE location_groups SET project_id=? WHERE batch_id=?", (project_id, int(batch_id)))
    for group in db.query("SELECT id, location_name FROM location_groups WHERE batch_id=?", (int(batch_id),)):
        if not group.get("location_name") or _location_candidate_from_text(str(group.get("location_name"))) is None:
            db.update("location_groups", int(group["id"]), {"location_name": location})
    return True


def _attach_existing_video_to_auto_batch(video_row: dict, info: dict) -> dict:
    """Attach a source to the canonical node-project/event-day batch idempotently."""
    video_id = int(video_row["id"])
    info = {**(info if isinstance(info, dict) else {}),
            "source_filename": str(video_row.get("filename") or video_row.get("path") or "")}
    # Existing Trimmer columns are valid normalization evidence when a Media Library
    # metadata refresh omits fields that were already established during import.
    for target, source in (("location", "location_name"), ("event_date", "event_date"),
                           ("time", "event_time"), ("traffic", "traffic_condition")):
        if not info.get(target) and video_row.get(source):
            info[target] = video_row[source]
    if not _resolve_node_name(info):
        content_location = _extract_location_from_video_content(str(video_row.get("path") or ""))
        if content_location:
            info["ocr_text"] = f"Identifikasi teks visual pada frame video: {content_location}"
    location, event_date, batch_key = _auto_node_day_key(info)
    template_code = str(video_row.get("template_code") or "") or None
    project_id = _ensure_node_project(location, template_code=template_code)
    target_batch = _find_or_create_node_day_batch(project_id, info, template_code=template_code)
    target_id = int(target_batch["id"])
    target_group = db.query_one("SELECT id FROM location_groups WHERE batch_id=? ORDER BY id LIMIT 1", (target_id,))
    existing_item = db.query_one("SELECT * FROM batch_items WHERE video_id=? ORDER BY id DESC LIMIT 1", (video_id,))
    old_batch_id = int(existing_item["batch_id"]) if existing_item else int(video_row.get("batch_id") or 0)
    old_batch = db.get("batch_jobs", old_batch_id) if old_batch_id else None
    old_is_auto = bool(old_batch and str(old_batch.get("name") or "").startswith("Auto · "))
    effective_project_id = project_id
    if existing_item and old_batch_id != target_id:
        if old_is_auto:
            # Rehome old automatic rows while retaining item status, progress and history.
            active = existing_item.get("status") in {"analyzing", "processing", "analyzed"}
            if not active and _batch_item_count(target_id) < batch_service.MAX_BATCH_VIDEOS:
                db.update("batch_items", int(existing_item["id"]), {"batch_id": target_id})
                db.update("source_videos", video_id, {
                    "project_id": effective_project_id, "batch_id": target_id,
                    "location_group_id": int(target_group["id"]) if target_group else None,
                })
                db.execute("UPDATE final_videos SET project_id=?, batch_id=? WHERE source_video_id=?",
                           (effective_project_id, target_id, video_id))
                existing_item = db.query_one("SELECT * FROM batch_items WHERE id=?", (int(existing_item["id"]),))
                old_batch_id = target_id
            else:
                # Never move an active task or silently take ownership of a manual batch.
                target_id = old_batch_id
                effective_project_id = int(old_batch.get("project_id") or project_id)
        else:
            # Operator-created batches retain their explicit project/batch assignment.
            target_id = old_batch_id
            effective_project_id = int(old_batch.get("project_id") or project_id)
    elif not existing_item:
        order_index = _batch_item_count(target_id)
        db.update("source_videos", video_id, {
            "project_id": effective_project_id, "batch_id": target_id,
            "location_group_id": int(target_group["id"]) if target_group else None,
            "order_index": order_index, "source_origin": video_row.get("source_origin") or "downloader",
        })
        item_id = db.insert("batch_items", {"batch_id": target_id, "video_id": video_id,
                                            "status": "waiting", "progress": 0,
                                            "queue_entered_at": time.time(), "defer_count": 0})
        existing_item = db.query_one("SELECT * FROM batch_items WHERE id=?", (item_id,))
    else:
        # Canonicalize project ownership even when the batch was already correct.
        db.update("source_videos", video_id, {"project_id": effective_project_id, "batch_id": target_id})
        db.execute("UPDATE final_videos SET project_id=?, batch_id=? WHERE source_video_id=?",
                   (effective_project_id, target_id, video_id))

    batch_id = int(existing_item["batch_id"]) if existing_item else target_id
    group = db.query_one("SELECT id FROM location_groups WHERE batch_id=? ORDER BY id LIMIT 1", (batch_id,))
    resolved_location = _resolve_node_name(info)
    group_values = {"location_name": resolved_location or location,
                    "event_date": event_date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", event_date) else None,
                    "event_time": video_row.get("event_time") or info.get("time"),
                    "traffic_condition": video_row.get("traffic_condition") or info.get("traffic")}
    if group:
        db.update("location_groups", int(group["id"]), {k: v for k, v in group_values.items() if v})
        db.update("source_videos", video_id, {"location_group_id": int(group["id"]),
                                               "project_id": effective_project_id, "batch_id": batch_id})
    batch = db.get("batch_jobs", batch_id) or {}
    if existing_item and batch.get("status") != "paused":
        if existing_item.get("status") in {"waiting", "failed", "cancelled"}:
            if existing_item.get("status") in {"failed", "cancelled"}:
                db.update("batch_items", int(existing_item["id"]), {
                    "status": "waiting", "progress": 0, "error": None,
                    "error_code": None, "error_stage": None, "error_recommendation": None,
                    "retry_after": None, "queue_entered_at": time.time(),
                    "defer_reason": None, "defer_kind": None, "defer_count": 0,
                    "stage": "Retry otomatis dari Media Library", "attempts": 0, "finished_at": None,
                })
            batch_service.start_batch(batch_id)
    return {"status": "started" if (existing_item and existing_item.get("status") not in {"review", "done"}) else "already_processed",
            "batch_id": batch_id, "batch_item_id": int(existing_item["id"]) if existing_item else None,
            "video_id": video_id, "batch_key": batch_key, "project_id": effective_project_id,
            "project_name": (db.get("projects", effective_project_id) or {}).get("name") or location, "copied": False, "review_available": True}



def mirror_to_trimmer_library(media_row: dict | None) -> dict | None:
    """Index-only mirror plus automatic Trimmer dispatch; never copies the source file."""
    if not media_row:
        return None
    try:
        from .process_control import is_paused, is_stopping
        if is_stopping():
            return {"id": None, "path": media_row.get("path"),
                    "automatic_trimmer": {"status": "stopping", "copied": False}}
        if is_paused():
            return {"id": None, "path": media_row.get("path"),
                    "automatic_trimmer": {"status": "paused", "copied": False}}
    except Exception:
        pass
    path = str(media_row.get("path") or "")
    if not path or not os.path.isfile(path):
        return None
    info = media_row.get("metadata") or media_row.get("metadata_json") or {}
    if isinstance(info, str):
        try: info = json.loads(info or "{}")
        except (TypeError, ValueError): info = {}
    info = info if isinstance(info, dict) else {}
    if info.get("trimmer_excluded") is True or info.get("source_purpose") == "training_reference_only":
        return {"id": None, "path": path, "filename": media_row.get("filename"),
                "automatic_trimmer": {"status": "excluded_training_reference", "copied": False,
                                      "review_available": False}}
    existing = db.query_one("SELECT * FROM source_videos WHERE path=? ORDER BY id LIMIT 1", (path,))
    with _AUTO_TRIMMER_LOCK:
        if existing:
            display_name = str(media_row.get("filename") or existing.get("filename") or Path(path).name)
            db.update("source_videos", int(existing["id"]), {
                "filename": display_name, "size_bytes": os.path.getsize(path), "metadata_json": info,
                "source_meta_json": info, "source_origin": "downloader",
            })
            current = db.get("source_videos", int(existing["id"]))
            try:
                from .monitoring_refresh import notify_monitoring_change
                event_node,event_day,_batch_key=_auto_node_day_key({**info,"source_filename":display_name})
                notify_monitoring_change(event_day,node=event_node,source='media_library_metadata_refresh')
            except Exception:
                pass
        else:
            location, _event_date, _batch_key = _auto_node_day_key({**info, "source_filename": media_row.get("filename") or Path(path).name})
            project_id = _ensure_node_project(location)
            project = db.get("projects", project_id) or {}
            batch = _find_or_create_node_day_batch(
                project_id, {**info, "source_filename": media_row.get("filename") or Path(path).name},
                template_code=str(project.get("template_code") or ""))
            registered = batch_service.add_local_paths(int(batch["id"]), [path], [info])[0]
            db.update("source_videos", int(registered["id"]), {"source_origin": "downloader", "metadata_json": info,
                "source_meta_json": {**info, "auto_ingested": True, "copied": False}})
            current = db.get("source_videos", int(registered["id"]))
            # add_local_paths starts automatically after registration. Ensure explicit start if startup worker is active.
            if (db.get("batch_jobs", int(batch["id"])) or {}).get("status") != "paused":
                batch_service.start_batch(int(batch["id"]))
        auto = {"status": "not_started", "copied": False, "review_available": True}
        if bool(info.get("auto_process", True)):
            auto = _attach_existing_video_to_auto_batch(current, info)
        else:
            auto["status"] = "disabled_by_item_policy"
        current["automatic_trimmer"] = auto
        return current


def _media_metadata(row: dict) -> dict:
    raw = row.get("metadata") if isinstance(row.get("metadata"), dict) else row.get("metadata_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except (TypeError, ValueError):
            raw = {}
    return dict(raw) if isinstance(raw, dict) else {}


def _mark_missing_media_row(row: dict) -> bool:
    """Mark an unavailable path without deleting its durable identity or history.

    A drive can be temporarily offline, a network mount can be delayed, or a
    path can be relinked later. Missing bytes are not proof that an operator
    requested deletion, so media_library/source_videos/source decisions remain.
    """
    try:
        meta = _media_metadata(row)
        if row.get("status") == "missing" and meta.get("local_file_state") == "missing":
            return False
        now = db.now_iso()
        meta.update({
            "local_file_state": "missing",
            "local_file_missing_at": meta.get("local_file_missing_at") or now,
            "local_file_missing_reason": "path_unavailable_or_volume_offline",
        })
        db.update("media_library", int(row["id"]), {
            "status": "missing", "metadata_json": meta, "updated_at": now,
        })
        return True
    except Exception:
        return False


def _mark_media_available(row: dict) -> bool:
    """Restore a previously missing index row when its original path reappears."""
    try:
        meta = _media_metadata(row)
        if row.get("status") != "missing" and meta.get("local_file_state") != "missing":
            return False
        now = db.now_iso()
        meta.update({
            "local_file_state": "available",
            "local_file_recovered_at": now,
        })
        meta.pop("local_file_missing_reason", None)
        db.update("media_library", int(row["id"]), {
            "status": "available", "metadata_json": meta, "updated_at": now,
        })
        return True
    except Exception:
        return False


def _purge_missing_media_row(row: dict) -> bool:
    """Backward-compatible name; now performs a non-destructive soft-missing mark."""
    return _mark_missing_media_row(row)


def mirror_all_downloads(*, after_id: int = 0, limit: int | None = None) -> dict:
    """Idempotently reconcile indexed downloads without purging missing history.

    ``limit``/``after_id`` allow the startup reconciler to work in small batches.
    The no-argument form remains compatible with existing callers.
    """
    params: list[Any] = [max(0, int(after_id))]
    sql = "SELECT * FROM media_library WHERE id>? AND status IN ('available','missing') ORDER BY id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
    rows = db.query(sql, tuple(params))
    mirrored = skipped = missing_marked = recovered = excluded_training = 0
    last_id = max((int(row.get("id") or 0) for row in rows), default=max(0, int(after_id)))
    for row in rows:
        info = _media_metadata(row)
        if info.get("trimmer_excluded") is True or info.get("source_purpose") == "training_reference_only":
            excluded_training += 1
            continue
        path = str(row.get("path") or "")
        if not path or not os.path.isfile(path):
            skipped += 1
            missing_marked += int(_mark_missing_media_row(row))
            continue
        recovered += int(_mark_media_available(row))
        mirror_result = mirror_to_trimmer_library(row)
        mirror_state = (mirror_result or {}).get("automatic_trimmer", {}).get("status")
        mirrored += int(bool(mirror_result) and mirror_state not in {"paused", "stopping"})
    return {
        "available": len(rows), "mirrored_or_existing": mirrored,
        "excluded_training_references": excluded_training,
        "missing_files": skipped, "missing_histories_purged": 0,
        "missing_histories_preserved": skipped, "missing_marked": missing_marked,
        "recovered": recovered, "last_id": last_id, "has_more": bool(limit is not None and len(rows) >= limit),
    }


_RECONCILIATION_LOCK = threading.RLock()
_RECONCILIATION_WAKE = threading.Event()
_RECONCILIATION_THREAD: threading.Thread | None = None
_RECONCILIATION_STATE: dict[str, Any] = {
    "state": "idle", "started_at": None, "finished_at": None,
    "processed": 0, "mirrored": 0, "missing_preserved": 0, "error": None,
}


def reconciliation_status() -> dict:
    with _RECONCILIATION_LOCK:
        return dict(_RECONCILIATION_STATE)


def wake_reconciliation_worker() -> bool:
    """Request an immediate durable-media rescan after global Resume."""
    _RECONCILIATION_WAKE.set()
    return bool(_RECONCILIATION_THREAD and _RECONCILIATION_THREAD.is_alive())


def start_reconciliation_worker(manager=None, *, batch_size: int = 50) -> dict:
    """Run downloader-history reconciliation off the API startup critical path."""
    global _RECONCILIATION_THREAD
    with _RECONCILIATION_LOCK:
        if _RECONCILIATION_THREAD and _RECONCILIATION_THREAD.is_alive():
            return dict(_RECONCILIATION_STATE)
        _RECONCILIATION_STATE.update({
            "state": "running", "started_at": db.now_iso(), "finished_at": None,
            "processed": 0, "mirrored": 0, "missing_preserved": 0, "error": None,
        })

        def run() -> None:
            global _RECONCILIATION_THREAD
            try:
                synced = sync_download_history(manager) if manager is not None else 0
                cursor = 0
                while True:
                    try:
                        from .process_control import is_stopping
                        if is_stopping():
                            with _RECONCILIATION_LOCK:
                                _RECONCILIATION_STATE["state"] = "stopped"
                                _RECONCILIATION_STATE["finished_at"] = db.now_iso()
                            return
                    except Exception:
                        pass
                    result = mirror_all_downloads(after_id=cursor, limit=max(1, min(int(batch_size), 200)))
                    processed = int(result.get("available") or 0)
                    with _RECONCILIATION_LOCK:
                        _RECONCILIATION_STATE["processed"] += processed
                        _RECONCILIATION_STATE["mirrored"] += int(result.get("mirrored_or_existing") or 0)
                        _RECONCILIATION_STATE["missing_preserved"] += int(result.get("missing_histories_preserved") or 0)
                        _RECONCILIATION_STATE["download_history_synced"] = int(synced)
                        _RECONCILIATION_STATE["last_id"] = int(result.get("last_id") or cursor)
                    if not result.get("has_more") or processed <= 0:
                        break
                    cursor = int(result.get("last_id") or cursor)
                    time.sleep(0.25)
                with _RECONCILIATION_LOCK:
                    _RECONCILIATION_STATE["state"] = "ready"
                    _RECONCILIATION_STATE["finished_at"] = db.now_iso()
                    _RECONCILIATION_STATE["next_missing_recovery_scan_seconds"] = 300
                # Recheck missing/recently ingested rows every five minutes or
                # immediately on Resume. No new Trimmer jobs are admitted while
                # the global Pause latch is active.
                missing_cursor = 0
                pending_cursor = 0
                while True:
                    _RECONCILIATION_WAKE.wait(300)
                    _RECONCILIATION_WAKE.clear()
                    try:
                        from .process_control import is_paused, is_stopping
                        if is_stopping():
                            return
                        if is_paused():
                            continue
                    except Exception:
                        pass

                    pending_rows = db.query(
                        """SELECT m.* FROM media_library m
                           WHERE m.status='available' AND m.id>?
                             AND NOT EXISTS (SELECT 1 FROM source_videos v WHERE v.path=m.path)
                           ORDER BY m.id LIMIT 200""",
                        (pending_cursor,),
                    )
                    if not pending_rows:
                        pending_cursor = 0
                        pending_rows = db.query(
                            """SELECT m.* FROM media_library m
                               WHERE m.status='available'
                                 AND NOT EXISTS (SELECT 1 FROM source_videos v WHERE v.path=m.path)
                               ORDER BY m.id LIMIT 200"""
                        )
                    mirrored_now = 0
                    for row in pending_rows:
                        pending_cursor = max(pending_cursor, int(row.get("id") or 0))
                        try:
                            result = mirror_to_trimmer_library(row)
                            if result and result.get("automatic_trimmer", {}).get("status") not in {"paused", "stopping"}:
                                mirrored_now += 1
                        except Exception:
                            log.debug("Pending media mirror deferred for row=%s", row.get("id"), exc_info=True)

                    missing_rows = db.query(
                        "SELECT * FROM media_library WHERE status='missing' AND id>? ORDER BY id LIMIT 200",
                        (missing_cursor,),
                    )
                    if not missing_rows:
                        missing_cursor = 0
                        missing_rows = db.query(
                            "SELECT * FROM media_library WHERE status='missing' ORDER BY id LIMIT 200"
                        )
                    recovered_now = 0
                    for row in missing_rows:
                        missing_cursor = max(missing_cursor, int(row.get("id") or 0))
                        path = str(row.get("path") or "")
                        try:
                            if path and os.path.isfile(path):
                                _mark_media_available(row)
                                result = mirror_to_trimmer_library(row)
                                recovered_now += int(bool(result))
                        except Exception:
                            log.debug("Missing-media recovery deferred for row=%s", row.get("id"), exc_info=True)
                    with _RECONCILIATION_LOCK:
                        _RECONCILIATION_STATE["last_missing_recovery_scan_at"] = db.now_iso()
                        _RECONCILIATION_STATE["last_missing_recovered"] = recovered_now
                        _RECONCILIATION_STATE["last_pending_mirrored"] = mirrored_now
                        _RECONCILIATION_STATE["next_missing_recovery_scan_seconds"] = 300
            except Exception as exc:
                with _RECONCILIATION_LOCK:
                    _RECONCILIATION_STATE["state"] = "degraded"
                    _RECONCILIATION_STATE["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
                    _RECONCILIATION_STATE["finished_at"] = db.now_iso()
            finally:
                with _RECONCILIATION_LOCK:
                    _RECONCILIATION_THREAD = None

        _RECONCILIATION_THREAD = threading.Thread(
            target=run, name="dvp-media-library-reconcile", daemon=True,
        )
        _RECONCILIATION_THREAD.start()
        return dict(_RECONCILIATION_STATE)

def list_media() -> list[dict]:
    """Return the Trimmer catalogue without doing network filesystem I/O per row.

    Availability is maintained by the background reconciliation worker. This
    endpoint intentionally avoids os.path.isfile/getsize on every request and
    avoids one source_videos query per media row, both of which can stall the UI
    when a removable or network volume is slow.
    """
    all_rows = db.query("SELECT * FROM media_library ORDER BY created_at DESC, id DESC")
    source_by_path: dict[str, dict] = {}
    used_names: set[str] = set()
    try:
        source_rows = db.query(
            """SELECT v.*, g.location_name AS group_location_name,
                      g.event_date AS group_event_date, g.event_time AS group_event_time,
                      g.traffic_condition AS group_traffic_condition
                 FROM source_videos v
                 LEFT JOIN location_groups g ON g.id=v.location_group_id
                WHERE v.path IN (SELECT path FROM media_library)
                ORDER BY v.id DESC"""
        )
        for source_row in source_rows:
            path_key = _path_key(str(source_row.get("path") or ""))
            if path_key and path_key not in source_by_path:
                source_by_path[path_key] = source_row
            name = str(source_row.get("filename") or "").strip()
            if name:
                used_names.add(name.casefold())
    except Exception:
        # Keep the standalone media catalogue usable before Trimmer migrations.
        source_by_path = {}

    out = []
    reconcile_state = reconciliation_status().get("state")
    file_verification = "background" if reconcile_state in {"running", "ready"} else "stored_status"
    for row in all_rows:
        info = row.get("metadata") or row.get("metadata_json") or {}
        if isinstance(info, str):
            try:
                info = json.loads(info or "{}")
            except (TypeError, ValueError):
                info = {}
        info = dict(info) if isinstance(info, dict) else {}
        if info.get("trimmer_excluded") is True or info.get("source_purpose") == "training_reference_only":
            continue

        path = str(row.get("path") or "")
        source_row = source_by_path.get(_path_key(path)) if path else None
        database_traffic = None
        if source_row:
            location = source_row.get("location_name") or source_row.get("group_location_name")
            event_date = source_row.get("event_date") or source_row.get("group_event_date")
            event_time = source_row.get("event_time") or source_row.get("group_event_time")
            database_traffic = source_row.get("traffic_condition") or source_row.get("group_traffic_condition")
            if location and not (info.get("location") or info.get("location_name")):
                info["location"] = location
            if event_date and not (info.get("event_date") or info.get("date")):
                info["event_date"] = event_date
            if event_time and not (info.get("event_time") or info.get("time")):
                info["event_time"] = event_time
            try:
                from .metadata_normalization import normalize_traffic_condition
                current_traffic = normalize_traffic_condition(
                    info.get("traffic_condition_raw") or info.get("traffic_condition") or info.get("traffic")
                )
                if current_traffic == "Tidak Teridentifikasi" and database_traffic:
                    info["traffic_condition_raw"] = database_traffic
                    info["traffic_condition"] = database_traffic
                    info["traffic"] = database_traffic
                    info["traffic_condition_source"] = "sqlite_event_metadata"
            except Exception:
                pass
        try:
            from .metadata_normalization import enrich_monitoring_metadata, normalize_traffic_condition
            info = enrich_monitoring_metadata(info, lookup_database=False)
            if database_traffic:
                normalized_database_traffic = normalize_traffic_condition(database_traffic)
                if normalized_database_traffic != "Tidak Teridentifikasi":
                    info["traffic_condition_raw"] = database_traffic
                    info["traffic_condition"] = normalized_database_traffic
                    info["traffic"] = normalized_database_traffic
                    info["traffic_condition_source"] = "sqlite_event_metadata"
        except Exception:
            pass

        exists = str(row.get("status") or "available").lower() != "missing" and info.get("local_file_state") != "missing"
        if exists and path:
            try:
                current_names = {
                    str(row.get("filename") or "").casefold(),
                    str((source_row or {}).get("filename") or "").casefold(),
                }
                used_names.difference_update(name for name in current_names if name)
                display_name = _standard_display_filename(
                    Path(path), info,
                    existing_source_id=int(source_row["id"]) if source_row and source_row.get("id") else None,
                    used_names=used_names,
                )
                row["filename"] = display_name
                used_names.add(display_name.casefold())
            except Exception:
                pass

        if not row.get("size_bytes"):
            row["size_bytes"] = info.get("size_bytes") or info.get("filesize") or 0
        fields = batch_service.info_from_download(info)
        row.update({
            "exists": exists,
            "info": info,
            "fields": fields,
            "source": "Drone Video Downloader",
            "info_source": "library",
            "file_verification": file_verification,
        })
        out.append(row)
    return out
