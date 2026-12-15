"""Persistent, paced per-video perceptual duplicate scan queue.

Every local Trimmer source video is fingerprinted once. A single background
worker processes videos sequentially, with a configurable pause between items.
Transient failures receive automatic retry with backoff; a positive environment
limit can bound attempts, while zero means retry until the source becomes available.
Only exceptionally strong revisions/duplicates (exact SHA-256, or strict bidirectional
visual + exact event + matching source metadata at >=90%) may remove older files,
and only when the file lives in the platform-owned YouTube download directory.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from ..core.config import paths
from ..database import db
from ..core.logging_setup import get_logger
from . import video_fingerprint

log = get_logger("duplicate_scan_queue")

BASE_DIR = paths.data / "intelligence"
QUEUE_PATH = BASE_DIR / "duplicate_scan_queue.json"
REPORTS_PATH = BASE_DIR / "duplicate_scan_reports.json"
MAX_ATTEMPTS = max(0, int(os.environ.get("DRONE_DUPLICATE_SCAN_MAX_ATTEMPTS", "0")))
DEFAULT_DELAY_SECONDS = 1.0  # yield briefly between background fingerprints
DEFAULT_DISCOVERY_SECONDS = 300.0
LIBRARY_LIMIT = 500

_LOCK = threading.RLock()
_WAKE = threading.Event()
_STOP = threading.Event()
_THREAD: threading.Thread | None = None


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _read_json(path: Path, default: Any) -> Any:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value
    except (OSError, ValueError, TypeError):
        return default


def _atomic_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _queue_state() -> dict:
    state = _read_json(QUEUE_PATH, {})
    if not isinstance(state, dict):
        state = {}
    items = state.get("items")
    if not isinstance(items, dict):
        state["items"] = {}
    state.setdefault("version", 1)
    return state


def _reports_state() -> dict:
    data = _read_json(REPORTS_PATH, {})
    return data if isinstance(data, dict) else {}


def _save_queue(state: dict) -> None:
    state["updated_at"] = _now()
    _atomic_write(QUEUE_PATH, state)


def _save_reports(reports: dict) -> None:
    _atomic_write(REPORTS_PATH, reports)


def _delay_seconds() -> float:
    try:
        return max(0.0, min(120.0, float(os.environ.get("DRONE_DUPLICATE_SCAN_DELAY_SECONDS", DEFAULT_DELAY_SECONDS))))
    except (TypeError, ValueError):
        return DEFAULT_DELAY_SECONDS


def _discovery_seconds() -> float:
    try:
        return max(60.0, min(1800.0, float(os.environ.get("DRONE_DUPLICATE_SCAN_DISCOVERY_SECONDS", DEFAULT_DISCOVERY_SECONDS))))
    except (TypeError, ValueError):
        return DEFAULT_DISCOVERY_SECONDS


def _stat_signature(path_value: str) -> tuple[int, int] | None:
    try:
        stat = Path(path_value).expanduser().resolve().stat()
        return stat.st_size, stat.st_mtime_ns
    except OSError:
        return None


def enqueue_video(video_id: int, filename: str, path: str, *, force: bool = False) -> dict:
    """Queue one video unless an unchanged successful report already exists."""
    video_id = int(video_id)
    signature = _stat_signature(path)
    if signature is None:
        return {"video_id": video_id, "status": "unavailable", "error": "File video tidak ditemukan."}
    size_bytes, mtime_ns = signature
    with _LOCK:
        state = _queue_state()
        items = state["items"]
        reports = _reports_state()
        key = str(video_id)
        report = reports.get(key) if isinstance(reports.get(key), dict) else None
        item = items.get(key) if isinstance(items.get(key), dict) else {}
        unchanged_report = bool(report and report.get("size_bytes") == size_bytes and report.get("mtime_ns") == mtime_ns)
        if not force and unchanged_report:
            if item.get("status") not in {"queued", "processing", "retry_wait"}:
                items[key] = {
                    **item, "video_id": video_id, "filename": filename,
                    "status": "completed", "size_bytes": size_bytes, "mtime_ns": mtime_ns,
                    "completed_at": item.get("completed_at") or report.get("updated_at"),
                    "updated_at": _now(), "last_error": None,
                }
                _save_queue(state)
            return dict(items[key])
        if not force and item.get("status") in {"queued", "processing", "retry_wait"} and item.get("size_bytes") == size_bytes and item.get("mtime_ns") == mtime_ns:
            return dict(item)
        items[key] = {
            "video_id": video_id,
            "filename": filename or f"Video {video_id}",
            "status": "queued",
            "attempt_count": 0 if force or item.get("size_bytes") != size_bytes or item.get("mtime_ns") != mtime_ns else int(item.get("attempt_count") or 0),
            "max_attempts": MAX_ATTEMPTS,
            "size_bytes": size_bytes,
            "mtime_ns": mtime_ns,
            "enqueued_at": _now(),
            "updated_at": _now(),
            "next_retry_at": None,
            "last_error": None,
            "manual_retry": bool(force),
        }
        if force:
            reports.pop(key, None)
            # Remove stale symmetric matches left by the old fingerprint.
            for report_item in reports.values():
                if isinstance(report_item, dict):
                    report_item["candidates"] = [c for c in (report_item.get("candidates") or []) if int(c.get("video_id") or -1) != video_id]
            _save_reports(reports)
        _save_queue(state)
    _WAKE.set()
    return dict(items[key])


def enqueue_library(*, library_limit: int = LIBRARY_LIMIT, video_ids: list[int] | None = None, force: bool = False) -> dict:
    """Discover eligible local videos and queue missing or changed fingerprints."""
    if video_ids:
        placeholders = ",".join("?" for _ in video_ids)
        rows = db.query(
            f"SELECT id, path, filename FROM source_videos WHERE id IN ({placeholders}) ORDER BY id DESC",
            tuple(int(x) for x in video_ids),
        )
    else:
        limit = max(1, min(LIBRARY_LIMIT, int(library_limit)))
        rows = db.query("SELECT id, path, filename FROM source_videos ORDER BY id DESC LIMIT ?", (limit,))
    queued = 0
    skipped = 0
    unavailable = 0
    # Retire stale queue records whose source_videos row was deleted. These are
    # not transient failures and must never consume retry cycles forever.
    if not video_ids:
        live_ids = {str(int(row["id"])) for row in rows}
        with _LOCK:
            state = _queue_state()
            changed_state = False
            for key, item in state["items"].items():
                if isinstance(item, dict) and item.get("status") in {"queued", "processing", "retry_wait", "failed"} and key not in live_ids:
                    item.update({"status": "unavailable", "last_error": "Sumber video sudah dihapus dari pustaka; pekerjaan dihentikan tanpa retry.", "next_retry_at": None, "updated_at": _now()})
                    changed_state = True
            if changed_state:
                _save_queue(state)
    for row in rows:
        result = enqueue_video(int(row["id"]), str(row.get("filename") or f"Video {row['id']}"), str(row.get("path") or ""), force=force)
        status = result.get("status")
        if status == "queued":
            queued += 1
        elif status == "unavailable":
            unavailable += 1
        else:
            skipped += 1
    return {"discovered": len(rows), "queued": queued, "skipped": skipped, "unavailable": unavailable}


def _normalise_text(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def _parse_timestamp(value: Any) -> float:
    if value in (None, ""):
        return 0.0
    try:
        if isinstance(value, (int, float)):
            number = float(value)
            if number > 10_000_000_000:  # milliseconds
                number /= 1000.0
            return number if number > 0 else 0.0
        raw = str(value).strip()
        if re.fullmatch(r"\d{8}", raw):
            parsed = datetime.strptime(raw, "%Y%m%d").replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _normalise_clock(value: Any) -> str | None:
    """Normalize an explicitly supplied event clock to HH:MM (minutes matter)."""
    raw = str(value or "").strip()
    # Exact event matching requires explicit minutes. An hour-only value such
    # as "08" is incomplete and must never be silently treated as "08:00".
    match = re.search(r"(?<!\d)([01]?\d|2[0-3])[:.]([0-5]\d)(?!\d)", raw)
    if not match:
        return None
    return f"{int(match.group(1)):02d}:{int(match.group(2)):02d}"


def _event_identity(row: dict, source_meta: dict, merged: dict, title: str) -> dict:
    """Build the user's strict duplicate identity: node + exact clock + calendar day.

    Weekday is derived from the calendar date, not upload/publish date. Missing
    fields never become a confirmed event duplicate; they remain review-only.
    """
    recognition = source_meta.get("monitoring_recognition")
    if not isinstance(recognition, dict):
        recognition = {}
    from .node_naming import normalize_transport_node_name
    node_candidates = [row.get("location_name"), row.get("node_name"), recognition.get("node_name"),
                       recognition.get("location_name"), merged.get("location_name"),
                       merged.get("location"), merged.get("location_label"), merged.get("node_name")]
    node = next((normalized for value in node_candidates
                 if (normalized := normalize_transport_node_name(value))), None)
    event_date = (row.get("event_date") or recognition.get("event_date") or merged.get("event_date"))
    event_time = (row.get("event_time") or recognition.get("event_time") or merged.get("event_time"))
    timezone_name = (recognition.get("timezone") or merged.get("timezone") or merged.get("event_timezone")
                     or merged.get("source_timezone"))
    if not (node and event_date and event_time):
        try:
            from .monitoring_intelligence import normalize_monitoring_title
            keywords = merged.get("node_keywords") or []
            if isinstance(keywords, str):
                keywords = [part.strip() for part in re.split(r"[,;]", keywords) if part.strip()]
            parsed = normalize_monitoring_title(
                str(title or ""), node_keywords=list(keywords) if isinstance(keywords, list) else [],
                source_timezone=str(timezone_name) if timezone_name in {"WIB", "WITA", "WIT"} else None,
                description=str(merged.get("description") or merged.get("youtube_description") or ""),
                channel_title=str(merged.get("channel_title") or merged.get("channel_name") or ""),
            )
            node = node or parsed.get("node_name")
            event_date = event_date or parsed.get("event_date")
            event_time = event_time or parsed.get("event_time")
            timezone_name = timezone_name or parsed.get("timezone")
        except Exception:
            pass
    canonical_node = normalize_transport_node_name(node) if node else ""
    node_norm = _normalise_text(canonical_node)
    date_norm = str(event_date or "").strip()[:10]
    # Validate ISO calendar date to avoid matching malformed date strings.
    try:
        parsed_date = datetime.strptime(date_norm, "%Y-%m-%d").date()
        weekday = parsed_date.strftime("%A").casefold()
    except ValueError:
        date_norm, weekday = "", ""
    clock_norm = _normalise_clock(event_time)
    zone = str(timezone_name or "").strip().upper()
    complete = bool(node_norm and date_norm and clock_norm)
    key = "|".join((node_norm, date_norm, clock_norm, zone)) if complete else None
    return {
        "node_name": canonical_node or None,
        "node_normalized": node_norm or None,
        "event_date": date_norm or None,
        "event_time": clock_norm,
        "weekday": weekday or None,
        "timezone": zone or None,
        "complete": complete,
        "key": key,
    }


def _compare_event_identity(left: dict, right: dict) -> dict:
    a, b = left.get("event_identity") or {}, right.get("event_identity") or {}
    if not a.get("complete") or not b.get("complete"):
        return {"match": False, "complete": False, "match_percent": None,
                "reason": "Identitas simpul/jam/tanggal belum lengkap; perlu review."}
    same_core = all(a.get(key) == b.get(key) for key in ("node_normalized", "event_date", "event_time"))
    # The user's exact identity rule consists of these three fields only.
    # Timezone is retained as diagnostic context but is not an extra gate.
    zones_compatible = not (a.get("timezone") and b.get("timezone") and a.get("timezone") != b.get("timezone"))
    match = bool(same_core)
    return {
        "match": match, "complete": True, "match_percent": 100 if match else 0,
        "same_node": a.get("node_normalized") == b.get("node_normalized"),
        "same_event_date": a.get("event_date") == b.get("event_date"),
        "same_event_time": a.get("event_time") == b.get("event_time"),
        "same_timezone": zones_compatible,
        "reason": ("Nama simpul, jam kejadian (HH:MM), dan tanggal/hari sama persis."
                   if match else "Nama simpul, jam kejadian, dan tanggal/hari tidak seluruhnya sama persis."),
    }


def _metadata_profile(row: dict) -> dict:
    source_meta = row.get("source_meta") or row.get("source_meta_json")
    media_meta = row.get("metadata") or row.get("metadata_json")
    if isinstance(source_meta, str):
        try: source_meta = json.loads(source_meta or "{}")
        except (TypeError, ValueError): source_meta = {}
    if isinstance(media_meta, str):
        try: media_meta = json.loads(media_meta or "{}")
        except (TypeError, ValueError): media_meta = {}
    if not isinstance(source_meta, dict): source_meta = {}
    if not isinstance(media_meta, dict): media_meta = {}
    merged = {**media_meta, **source_meta}
    title = next((merged.get(key) for key in (
        "original_youtube_title", "youtube_title", "title", "url_title", "video_title", "name"
    ) if merged.get(key)), "")
    channel = next((merged.get(key) for key in (
        "channel_title", "channel_name", "uploader", "channel"
    ) if merged.get(key)), "")
    channel_id = next((merged.get(key) for key in ("channel_id", "uploader_id", "channelId") if merged.get(key)), "")
    video_id = next((merged.get(key) for key in ("video_id", "youtube_video_id", "youtube_id") if merged.get(key)), "")
    urls = [merged.get(key) for key in ("webpage_url", "original_url", "source_url", "watch_url", "url") if merged.get(key)]
    if not video_id:
        for url in urls:
            match = re.search(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/)([A-Za-z0-9_-]{11})", str(url))
            if match:
                video_id = match.group(1); break
    generic_id = merged.get("id")
    if not video_id and isinstance(generic_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", generic_id.strip()):
        video_id = generic_id.strip()
    published = next((merged.get(key) for key in (
        "published_at", "publish_timestamp", "timestamp", "release_timestamp", "publish_date", "upload_date"
    ) if merged.get(key) not in (None, "")), None)
    published_epoch = _parse_timestamp(published)
    local_uploaded = row.get("uploaded_at") or merged.get("downloaded_at") or merged.get("created_at")
    local_epoch = _parse_timestamp(local_uploaded)
    # Platform upload/publish timestamp is primary; local import time is fallback.
    sort_epoch = published_epoch or local_epoch
    event_identity = _event_identity(row, source_meta, merged, str(title or ""))
    return {
        "title": str(title or row.get("filename") or "").strip(),
        "title_normalized": _normalise_text(title or row.get("filename") or ""),
        "channel": str(channel or "").strip(),
        "channel_normalized": _normalise_text(channel),
        "channel_id": str(channel_id or "").strip(),
        "video_id": str(video_id or "").strip(),
        "published_at": str(published or "") or None,
        "uploaded_at": str(row.get("uploaded_at") or "") or None,
        "upload_time": str(published or row.get("uploaded_at") or "") or None,
        "published_epoch": published_epoch,
        "local_upload_epoch": local_epoch,
        "sort_epoch": sort_epoch,
        "event_identity": event_identity,
    }


def _compare_metadata(left: dict, right: dict) -> dict:
    left_id, right_id = left.get("video_id"), right.get("video_id")
    same_video_id = bool(left_id and right_id and left_id == right_id)
    left_channel_id, right_channel_id = left.get("channel_id"), right.get("channel_id")
    same_channel_id = bool(left_channel_id and right_channel_id and left_channel_id == right_channel_id)
    same_channel_name = bool(left.get("channel_normalized") and right.get("channel_normalized")
                             and left["channel_normalized"] == right["channel_normalized"])
    same_channel = same_channel_id or same_channel_name
    left_title, right_title = left.get("title_normalized") or "", right.get("title_normalized") or ""
    title_similarity = SequenceMatcher(None, left_title, right_title).ratio() if left_title and right_title else 0.0
    same_title = bool(left_title and right_title and left_title == right_title)
    likely = same_video_id or (same_title and same_channel) or (title_similarity >= 0.94 and same_channel)
    return {
        "same_video_id": same_video_id,
        "same_channel": same_channel,
        "same_channel_id": same_channel_id,
        "same_channel_name": same_channel_name,
        "same_title": same_title,
        "title_similarity": round(title_similarity, 3),
        "metadata_match": bool(likely),
        "metadata_reason": (
            "ID video sumber sama" if same_video_id else
            "Judul dan channel sama" if same_title and same_channel else
            "Judul sangat mirip dan channel sama" if title_similarity >= 0.94 and same_channel else
            "Belum ada kecocokan metadata kuat"
        ),
    }


def _upload_sort_key(profile: dict, video_id: int) -> tuple[float, float, int]:
    return (float(profile.get("sort_epoch") or 0),
            float(profile.get("local_upload_epoch") or 0), int(video_id))


def _candidate_for(other_id: int, other: dict, profile: dict, metadata_comparison: dict, comparison: dict) -> dict:
    classification = str(comparison.get("classification") or "possible_duplicate_review")
    return {
        "video_id": int(other_id),
        "filename": other.get("filename") or f"Video {other_id}",
        "title": profile.get("title"),
        "channel": profile.get("channel"),
        "video_id_source": profile.get("video_id") or None,
        "upload_time": profile.get("upload_time"),
        "classification": classification,
        "needs_review": classification != "confirmed_duplicate",
        "exact_content_match": bool(comparison.get("exact_match")),
        "match_ratio": comparison.get("match_ratio", 0),
        "match_percent": comparison.get("match_percent", round(float(comparison.get("match_ratio") or 0) * 100, 1)),
        "duplicate_percent": comparison.get("duplicate_percent", round(float(comparison.get("match_ratio") or 0) * 100, 1)),
        "match_basis": comparison.get("match_basis", "visual_content_similarity"),
        "event_identity": comparison.get("event_identity"),
        "content_match_percent": comparison.get("content_match_percent"),
        "content_conflict": bool(comparison.get("content_conflict")),
        "mean_hamming_distance": comparison.get("mean_hamming_distance"),
        "duration_similarity": comparison.get("duration_similarity"),
        "level": comparison.get("level"),
        "metadata": metadata_comparison,
        "reason": comparison.get("reason"),
        "auto_delete": False,
    }


def _is_platform_owned_youtube_file(path_value: str) -> bool:
    try:
        target = Path(path_value).expanduser().resolve()
        root = (paths.data / "youtube_downloads").resolve()
        return root in target.parents and target.is_file()
    except (OSError, RuntimeError):
        return False


def _auto_delete_old_managed_file(video_id: int, row: dict, canonical_id: int,
                                  confidence: float, basis: str) -> bool:
    """Compatibility hook: confirmed duplicates are retained for audit.

    Canonical selection and use_for_processing are written by the caller.
    Never remove the original file, manifest, evidence or previous analyses.
    """
    return False


def _write_duplicate_metadata(video_id: int, canonical_id: int, group_ids: list[int], classification: str,
                              *, revision_confidence: float | None = None,
                              auto_deleted: bool = False, delete_basis: str | None = None) -> None:
    try:
        row = db.get("source_videos", int(video_id))
        if not row:
            return
        meta = row.get("source_meta")
        if not isinstance(meta, dict):
            meta = {}
        meta["duplicate_detection"] = {
            "status": "confirmed_duplicate_group" if len(group_ids) > 1 else "no_confirmed_duplicate",
            "classification": classification,
            "canonical_video_id": int(canonical_id),
            "is_canonical": int(video_id) == int(canonical_id),
            "use_for_processing": int(video_id) == int(canonical_id),
            "duplicate_group_video_ids": sorted(set(int(x) for x in group_ids)),
            "checked_at": _now(),
            "policy": "Pemilihan sumber kanonis berdasarkan event identity dan fingerprint; semua file asli dipertahankan.",
            "identity_rule": "Simpul + jam + tanggal harus sama persis; kesamaan metadata tanpa bukti konten tidak menghapus file.",
            "revision_confidence": revision_confidence,
            "auto_delete": bool(auto_deleted),
            "file_deleted": bool(auto_deleted),
            "delete_basis": delete_basis,
            "delete_policy": "Tidak ada penghapusan otomatis; sumber nonkanonis tidak dipilih untuk analisis rutin.",
        }
        db.update("source_videos", int(video_id), {"source_meta_json": meta})
    except Exception as exc:
        log.warning("Tidak dapat menyimpan keputusan duplikasi untuk video %s: %s", video_id, exc)


def _remove_old_references(reports: dict, video_id: int) -> None:
    for report in reports.values():
        if isinstance(report, dict):
            report["candidates"] = [
                item for item in (report.get("candidates") or [])
                if int(item.get("video_id") or -1) != video_id
            ]


def _process_video(video_id: int) -> None:
    row = db.get("source_videos", int(video_id))
    if not row:
        raise FileNotFoundError(f"Video ID {video_id} tidak ada di pustaka Trimmer.")
    path = str(row.get("path") or "")
    signature = _stat_signature(path)
    if signature is None:
        raise FileNotFoundError(f"File video ID {video_id} tidak tersedia pada path terdaftar.")
    size_bytes, mtime_ns = signature

    rows = db.query(
        "SELECT id, path, filename, uploaded_at, source_meta_json, metadata_json, location_name, event_date, event_time "
        "FROM source_videos ORDER BY id DESC LIMIT ?", (LIBRARY_LIMIT,),
    )
    by_id = {int(item["id"]): item for item in rows}
    by_id[int(video_id)] = {**row, "id": int(video_id), "path": path, "filename": row.get("filename")}
    profiles = {key: _metadata_profile(item) for key, item in by_id.items()}
    current_profile = profiles[int(video_id)]

    # Tahap 1: metadata sumber/identitas event. Tahap 2: judul dan channel.
    metadata_matches, metadata_comparisons = [], {}
    event_matches: dict[int, dict] = {}
    for other_id, other in by_id.items():
        if other_id == int(video_id):
            continue
        profile = profiles[other_id]
        compared_meta = _compare_metadata(current_profile, profile)
        metadata_comparisons[other_id] = compared_meta
        event_comparison = _compare_event_identity(current_profile, profile)
        if event_comparison.get("match"):
            event_matches[other_id] = event_comparison
        if compared_meta.get("metadata_match") or event_comparison.get("complete"):
            metadata_matches.append({
                "video_id": other_id,
                "filename": other.get("filename") or f"Video {other_id}",
                "title": profile.get("title"), "channel": profile.get("channel"),
                "upload_time": profile.get("upload_time"),
                "metadata": compared_meta, "event_identity": profile.get("event_identity"),
                "event_identity_comparison": event_comparison,
                "status": "metadata_match_waiting_content_check", "needs_review": True,
            })

    # Tahap 3: fingerprint target. SHA-256 seluruh file = bukti 100% identik;
    # multi-frame pHash menghasilkan persentase kemiripan, bukan klaim identik.
    target_fp = video_fingerprint.fingerprint_video(int(video_id), path)
    cached = video_fingerprint._cache_read()
    reports = _reports_state()
    _remove_old_references(reports, int(video_id))
    compared_candidates: list[dict] = []
    content_checked_ids: set[int] = set()
    confirmed_ids = {int(video_id)}

    for other_id, other in by_id.items():
        if other_id == int(video_id):
            continue
        other_path = str(other.get("path") or "")
        other_signature = _stat_signature(other_path)
        if not other_signature:
            continue
        other_fp = cached.get(str(other_id))
        # On-demand fingerprint for exact event/metadata hits. Other videos use
        # their cached fingerprint as they pass through the persistent scan queue.
        if (not other_fp or other_fp.get("size_bytes") != other_signature[0]
                or other_fp.get("mtime_ns") != other_signature[1]):
            if other_id in event_matches or metadata_comparisons.get(other_id, {}).get("metadata_match"):
                try:
                    other_fp = video_fingerprint.fingerprint_video(int(other_id), other_path)
                except Exception as exc:
                    other_fp = None
                    log.warning("Fingerprint kandidat video %s gagal: %s", other_id, exc)
            else:
                other_fp = None
        if not other_fp:
            continue
        content_checked_ids.add(int(other_id))
        compared = video_fingerprint.compare_fingerprints(target_fp, other_fp)
        meta_comparison = metadata_comparisons.get(other_id) or _compare_metadata(current_profile, profiles[other_id])
        event_comparison = event_matches.get(other_id) or _compare_event_identity(current_profile, profiles[other_id])
        event_match = bool(event_comparison.get("match"))

        if event_match and compared.get("exact_match"):
            # A matching event label alone is NOT proof of a duplicate: distinct
            # cameras can record the same node/time. SHA-256 equality is exact
            # content proof and may safely suppress the older duplicate record.
            compared.update({
                "candidate": True, "classification": "confirmed_duplicate",
                "match_percent": 100, "duplicate_percent": 100,
                "revision_confidence": 1.0,
                "match_basis": "sha256_exact_content_and_event_identity",
                "event_identity": event_comparison,
                "content_match_percent": 100,
                "content_conflict": False,
                "needs_review": False,
                "reason": "SHA-256 seluruh file identik (100%) dan metadata simpul/tanggal/jam juga cocok.",
            })
            confirmed_ids.add(int(other_id))
        elif event_match and compared.get("candidate"):
            percentage = round(float(compared.get("match_ratio") or 0) * 100, 1)
            coverage_ab = float(compared.get("coverage_left_to_right") or 0.0)
            coverage_ba = float(compared.get("coverage_right_to_left") or 0.0)
            duration_similarity = float(compared.get("duration_similarity") or 0.0)
            mean_distance = float(compared.get("mean_hamming_distance") or 999.0)
            metadata_match = bool(meta_comparison.get("metadata_match"))
            strong_revision = bool(
                metadata_match and percentage >= 90.0 and duration_similarity >= 0.90
                and coverage_ab >= 0.90 and coverage_ba >= 0.90 and mean_distance <= 4.0
            )
            if strong_revision:
                compared.update({
                    "classification": "confirmed_duplicate", "match_percent": percentage,
                    "duplicate_percent": percentage,
                    "revision_confidence": round(min(percentage / 100.0, duration_similarity, coverage_ab, coverage_ba), 4),
                    "match_basis": "exact_event_metadata_and_bidirectional_phash_ge_90",
                    "event_identity": event_comparison, "content_match_percent": percentage,
                    "needs_review": False,
                    "reason": "Revisi terkonfirmasi: simpul/jam/tanggal, judul/channel, durasi, dan fingerprint dua arah cocok minimal 90%.",
                })
                confirmed_ids.add(int(other_id))
            else:
                compared.update({
                    "classification": "possible_revision_review", "match_percent": percentage,
                    "duplicate_percent": percentage, "revision_confidence": None,
                    "match_basis": "event_identity_plus_nonidentical_content_review",
                    "event_identity": event_comparison, "content_match_percent": percentage,
                    "needs_review": True,
                    "reason": "Simpul/tanggal/jam sama, tetapi fingerprint/kesesuaian metadata belum memenuhi ambang otomatis 90%; file lama dipertahankan untuk review.",
                })
        elif event_match:
            percentage = round(float(compared.get("match_ratio") or 0) * 100, 1)
            compared.update({
                "classification": "possible_revision_review", "match_percent": percentage,
                "duplicate_percent": percentage, "revision_confidence": None,
                "match_basis": "event_identity_plus_nonidentical_content_review",
                "event_identity": event_comparison,
                "content_match_percent": percentage,
                "needs_review": True,
                "reason": "Simpul/tanggal/jam cocok, tetapi konten tidak cukup tervalidasi sebagai revisi; file lama dipertahankan.",
            })
        elif compared.get("exact_match"):
            # Byte-identical files are compelling evidence, but the user's
            # operational duplicate definition is an identical node + event
            # clock + calendar day. If that identity is missing/different,
            # retain the file as a 100% content-match review candidate rather
            # than silently merging two separate monitoring events.
            compared.update({
                "classification": "possible_duplicate_review", "match_percent": 100,
                "duplicate_percent": 100, "match_basis": "sha256_exact_file_content_review",
                "event_identity": event_comparison, "content_match_percent": 100,
                "needs_review": True,
                "reason": "SHA-256 seluruh file identik (100%), tetapi nama simpul, jam kejadian, dan tanggal/hari belum terbukti sama persis. Perlu review operator; tidak digabung otomatis.",
            })
        elif compared.get("candidate"):
            percentage = round(float(compared.get("match_ratio") or 0) * 100, 1)
            compared.update({
                "classification": "possible_duplicate_review", "match_percent": percentage,
                "duplicate_percent": percentage, "match_basis": "bidirectional_multi_frame_phash",
                "event_identity": event_comparison, "content_match_percent": percentage,
                "needs_review": True,
                "reason": (compared.get("reason") or "Kemiripan visual terdeteksi.")
                          + " Hanya kemungkinan duplikat; perlu pemeriksaan operator dan tidak dikecualikan otomatis.",
            })
        else:
            continue

        candidate = _candidate_for(other_id, other, profiles[other_id], meta_comparison, compared)
        compared_candidates.append(candidate)
        other_report = reports.get(str(other_id))
        if isinstance(other_report, dict):
            reciprocal = _candidate_for(int(video_id), row, current_profile, meta_comparison, compared)
            existing = [c for c in (other_report.get("candidates") or []) if int(c.get("video_id") or -1) != int(video_id)]
            existing.append(reciprocal)
            other_report["candidates"] = sorted(existing, key=lambda c: (
                c.get("classification") != "confirmed_duplicate", -float(c.get("duplicate_percent") or 0)
            ))[:30]
            other_report["updated_at"] = _now()

    candidate_ids = {int(item["video_id"]) for item in compared_candidates}
    for item in metadata_matches:
        matched_id = int(item["video_id"])
        if matched_id in candidate_ids:
            candidate = next((x for x in compared_candidates if int(x["video_id"]) == matched_id), {})
            item["status"] = "confirmed_exact_event_identity" if candidate.get("classification") == "confirmed_duplicate" else "possible_duplicate_review"
            item["duplicate_percent"] = candidate.get("duplicate_percent")
            item["note"] = candidate.get("reason")
        elif matched_id in content_checked_ids:
            item["status"] = "metadata_match_content_not_confirmed"
            item["note"] = "Metadata/judul/channel terindikasi mirip, tetapi fingerprint isi video tidak cukup cocok; bukan duplikat terkonfirmasi."
        else:
            item["status"] = "metadata_match_waiting_content_fingerprint"
            item["note"] = "Fingerprint isi video belum dapat diperiksa; belum ada keputusan duplikasi."

    if len(confirmed_ids) > 1:
        canonical_id = max(confirmed_ids, key=lambda item_id: _upload_sort_key(profiles.get(item_id, {}), item_id))
        confidence_by_id: dict[int, float] = {int(video_id): 1.0}
        basis_by_id: dict[int, str] = {int(video_id): "sha256_exact_content_and_exact_event_identity"}
        for candidate in compared_candidates:
            if candidate.get("classification") != "confirmed_duplicate":
                continue
            member_id = int(candidate["video_id"])
            confidence_by_id[member_id] = float(candidate.get("revision_confidence") or 1.0)
            basis_by_id[member_id] = str(candidate.get("match_basis") or "sha256_exact_content_and_exact_event_identity")
        for member_id in sorted(confirmed_ids):
            deleted = False
            if member_id != canonical_id:
                member_row = by_id.get(member_id) or db.get("source_videos", member_id) or {}
                deleted = _auto_delete_old_managed_file(
                    member_id, member_row, canonical_id, confidence_by_id.get(member_id, 1.0),
                    basis_by_id.get(member_id, "sha256_exact_content_and_exact_event_identity"))
            _write_duplicate_metadata(member_id, canonical_id, sorted(confirmed_ids), "confirmed_duplicate",
                revision_confidence=confidence_by_id.get(member_id, 1.0), auto_deleted=deleted,
                delete_basis=basis_by_id.get(member_id))
    else:
        canonical_id = int(video_id)
        _write_duplicate_metadata(int(video_id), canonical_id, [int(video_id)], "no_confirmed_duplicate")

    compared_candidates.sort(key=lambda item: (
        item.get("classification") != "confirmed_duplicate", -float(item.get("duplicate_percent") or 0)
    ))
    metadata_matches.sort(key=lambda item: (
        not item.get("event_identity_comparison", {}).get("match"),
        not item.get("metadata", {}).get("same_video_id"),
        -float(item.get("metadata", {}).get("title_similarity") or 0),
    ))
    report = {
        "video_id": int(video_id), "filename": row.get("filename") or f"Video {video_id}",
        "title": current_profile.get("title"), "channel": current_profile.get("channel"),
        "upload_time": current_profile.get("upload_time"),
        "event_identity": current_profile.get("event_identity"),
        "status": "completed", "sample_count": target_fp.get("sample_count"),
        "duration_s": target_fp.get("duration_s"), "width": target_fp.get("width"),
        "height": target_fp.get("height"), "size_bytes": size_bytes, "mtime_ns": mtime_ns,
        "canonical_video_id": int(canonical_id), "is_canonical": int(video_id) == int(canonical_id),
        "confirmed_duplicate_count": sum(1 for item in compared_candidates if item.get("classification") == "confirmed_duplicate"),
        "exact_event_duplicate_count": sum(1 for item in compared_candidates if item.get("match_basis") == "exact_node_time_day_identity"),
        "possible_duplicate_count": sum(1 for item in compared_candidates if item.get("classification") == "possible_duplicate_review"),
        "metadata_match_count": len(metadata_matches), "metadata_matches": metadata_matches[:30],
        "candidates": compared_candidates[:40], "candidate_count": len(compared_candidates),
        "processing_stages": ["source_metadata", "title_channel_comparison", "exact_node_hhmm_calendar_day_identity", "full_file_sha256", "bidirectional_multi_frame_phash_similarity"],
        "method": "strict_node_clock_calendar_day_identity_plus_sha256_review_and_review_only_phash",
        "duplicate_policy": "Hanya identitas nama simpul + jam HH:MM + tanggal/hari yang sama persis yang dikonfirmasi 100% sebagai duplikat kejadian. SHA-256 identik tanpa identitas kejadian yang cocok dan pHash mirip menjadi kandidat review dengan persentase konten.",
        "auto_delete": bool(any(
            bool((((db.get("source_videos", member_id) or {}).get("source_meta") or {})
                  .get("duplicate_detection") or {}).get("auto_delete"))
            for member_id in confirmed_ids if member_id != canonical_id
        )),
        "review_note": "Versi lama hanya dihapus bila event identity sama persis dan fingerprint SHA-256/visual dua arah memenuhi ambang 90-100%; file di luar direktori unduhan yang dikelola platform tetap dipertahankan. Kemiripan yang belum cukup hanya menjadi rekomendasi review.",
        "updated_at": _now(),
    }
    reports[str(video_id)] = report
    _save_reports(reports)


def _mark_processing(video_id: int) -> dict | None:
    with _LOCK:
        state = _queue_state()
        item = state["items"].get(str(video_id))
        if not isinstance(item, dict):
            return None
        item["status"] = "processing"
        item["attempt_count"] = int(item.get("attempt_count") or 0) + 1
        item["started_at"] = _now()
        item["updated_at"] = _now()
        item["last_error"] = None
        _save_queue(state)
        return dict(item)


def _mark_completed(video_id: int) -> None:
    with _LOCK:
        state = _queue_state()
        item = state["items"].get(str(video_id))
        if isinstance(item, dict):
            item.update({"status": "completed", "completed_at": _now(), "updated_at": _now(), "next_retry_at": None, "last_error": None})
            _save_queue(state)


def _mark_failed(video_id: int, error: Exception, attempt_count: int) -> None:
    retry_delays = (15, 60, 180)
    with _LOCK:
        state = _queue_state()
        item = state["items"].get(str(video_id))
        if not isinstance(item, dict):
            return
        item["last_error"] = f"{type(error).__name__}: {str(error)}"[:700]
        item["updated_at"] = _now()
        permanent = isinstance(error, FileNotFoundError) or any(token in str(error).casefold() for token in (
            "tidak ada di pustaka", "file video id", "file video tidak ditemukan", "tidak tersedia pada path"))
        if permanent:
            item["status"] = "unavailable"
            item["next_retry_at"] = None
        elif MAX_ATTEMPTS == 0 or attempt_count < MAX_ATTEMPTS:
            delay = retry_delays[min(max(0, attempt_count - 1), len(retry_delays) - 1)]
            item["status"] = "retry_wait"
            item["next_retry_at"] = time.time() + delay
            item["retry_in_seconds"] = delay
        else:
            item["status"] = "failed"
            item["next_retry_at"] = None
        _save_queue(state)


def _next_job() -> tuple[int, dict] | None:
    now = time.time()
    with _LOCK:
        state = _queue_state()
        candidates = []
        for key, item in state["items"].items():
            if not isinstance(item, dict):
                continue
            status = item.get("status")
            if status == "queued" or (status == "retry_wait" and float(item.get("next_retry_at") or 0) <= now):
                candidates.append((str(item.get("enqueued_at") or ""), int(item.get("video_id") or key)))
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][1], state


def process_one(video_id: int) -> dict:
    """Synchronous single-job runner for tests and controlled maintenance."""
    item = _mark_processing(int(video_id))
    if not item:
        raise KeyError(f"Video ID {video_id} tidak ada di antrean.")
    try:
        _process_video(int(video_id))
        _mark_completed(int(video_id))
        return get_video_status(int(video_id)) or {"video_id": int(video_id), "status": "completed"}
    except Exception as exc:
        _mark_failed(int(video_id), exc, int(item.get("attempt_count") or 1))
        raise



def _background_resource_headroom() -> bool:
    """Allow auxiliary scans only when desktop and production headroom are healthy."""
    try:
        from ..core.uaip.resources import resource_snapshot
        snapshot = resource_snapshot()
        summary = snapshot.get("summary") or {}
        cpu = float(summary.get("cpu_load_percent") if summary.get("cpu_load_percent") is not None else 100.0)
        ram = float(summary.get("available_ram_gb") or 0.0)
        return cpu < 50.0 and ram >= 4.5
    except Exception:
        return False

def _worker_loop() -> None:
    last_discovery = 0.0
    while not _STOP.is_set():
        try:
            from .process_control import is_paused
            if is_paused():
                _WAKE.wait(timeout=5.0)
                _WAKE.clear()
                continue
        except Exception:
            pass
        now = time.time()
        if now - last_discovery >= _discovery_seconds():
            try:
                enqueue_library()
            except Exception as exc:  # the background worker must not terminate the API
                log.warning("Pemindaian pustaka untuk antrean duplikasi gagal: %s", exc)
            last_discovery = now
        next_job = _next_job()
        if next_job:
            video_id, _ = next_job
            if not _background_resource_headroom():
                _STOP.wait(30.0)
                continue
            try:
                from ..core.uaip.admission import maintenance_slot
                with maintenance_slot(wait_seconds=0.5) as allowed:
                    if not allowed:
                        _STOP.wait(15.0)
                        continue
                    process_one(video_id)
                log.info("Fingerprint video ID %s selesai.", video_id)
            except Exception as exc:
                log.warning("Fingerprint video ID %s gagal: %s", video_id, exc)
            _STOP.wait(_delay_seconds())
            continue
        _WAKE.wait(timeout=min(30.0, _discovery_seconds()))
        _WAKE.clear()


def start_worker() -> dict:
    """Start one persistent daemon thread and enqueue the current library."""
    global _THREAD
    with _LOCK:
        if _THREAD and _THREAD.is_alive():
            return {"started": False, "state": "running"}
        _STOP.clear()
        with _LOCK:
            state = _queue_state()
            for item in state["items"].values():
                if isinstance(item, dict) and item.get("status") == "processing":
                    item["status"] = "queued"
                    item["updated_at"] = _now()
            _save_queue(state)
        _THREAD = threading.Thread(target=_worker_loop, name="duplicate-scan-queue", daemon=True)
        _THREAD.start()
    try:
        summary = enqueue_library()
    except Exception as exc:
        log.warning("Inisialisasi antrean fingerprint dilewati: %s", exc)
        summary = {"error": str(exc)}
    _WAKE.set()
    return {"started": True, "state": "running", **summary}


def stop_worker(wait: bool = False) -> None:
    _STOP.set()
    _WAKE.set()
    if wait and _THREAD and _THREAD.is_alive():
        _THREAD.join(timeout=3.0)


def get_video_status(video_id: int) -> dict | None:
    with _LOCK:
        item = _queue_state()["items"].get(str(int(video_id)))
        return dict(item) if isinstance(item, dict) else None


def retry_video(video_id: int) -> dict:
    row = db.get("source_videos", int(video_id))
    if not row:
        raise FileNotFoundError(f"Video ID {video_id} tidak ditemukan.")
    item = enqueue_video(int(video_id), str(row.get("filename") or f"Video {video_id}"), str(row.get("path") or ""), force=True)
    if item.get("status") == "unavailable":
        raise FileNotFoundError(item.get("error") or "File video tidak tersedia.")
    _WAKE.set()
    return item


def retry_failed() -> dict:
    with _LOCK:
        state = _queue_state()
        failed_ids = [int(item.get("video_id") or key) for key, item in state["items"].items()
                      if isinstance(item, dict) and item.get("status") == "failed"]
    retried = 0
    for video_id in failed_ids:
        try:
            retry_video(video_id)
            retried += 1
        except (FileNotFoundError, OSError):
            continue
    return {"retried": retried, "failed_found": len(failed_ids)}


def queue_status(limit: int = 200) -> dict:
    with _LOCK:
        state = _queue_state()
        items = [dict(item) for item in state["items"].values() if isinstance(item, dict)]
    items.sort(key=lambda item: (item.get("updated_at") or item.get("enqueued_at") or ""), reverse=True)
    counts = {key: 0 for key in ("queued", "processing", "retry_wait", "completed", "failed", "unavailable")}
    for item in items:
        status = item.get("status")
        if status in counts:
            counts[status] += 1
    return {
        "items": items[:max(1, min(500, int(limit)))],
        "counts": counts,
        "total": len(items),
        "worker_running": bool(_THREAD and _THREAD.is_alive()),
        "delay_seconds": _delay_seconds(),
        "discovery_interval_seconds": _discovery_seconds(),
        "max_attempts": MAX_ATTEMPTS,
        "updated_at": state.get("updated_at"),
    }


def list_reports(limit: int = 200) -> dict:
    reports = _reports_state()
    items = [dict(item) for item in reports.values() if isinstance(item, dict)]
    items.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
    return {"items": items[:max(1, min(500, int(limit)))], "total": len(items)}


def get_report(video_id: int) -> dict | None:
    report = _reports_state().get(str(int(video_id)))
    return dict(report) if isinstance(report, dict) else None
