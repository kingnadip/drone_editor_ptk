"""Prepare and recover the stable per-user data root before app startup.

The migration is non-destructive. It checks the current project and sibling
DroneVideoPlatform installations, merges JSON inventories without dropping
history, and archives conflicts. Existing user data is never deleted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _nonempty(value: Any) -> bool:
    return value is not None and value != "" and value != [] and value != {}


def _row_identity(row: Any) -> str | None:
    if not isinstance(row, dict):
        return None
    for key in ("video_id", "batch_id", "job_id", "source_id", "id", "source_key", "key"):
        value = row.get(key)
        if value not in (None, ""):
            return f"{key}:{value}"
    return None


def _merge_json_values(primary: Any, legacy: Any) -> Any:
    """Merge old JSON data into the active value; active scalar settings win.

    Lists are unioned by stable IDs (or deterministic JSON fingerprints), and
    dictionaries are recursively filled with missing/empty legacy values. This
    is important for a newly-created empty config.json beside an older populated
    source-manager config.
    """
    if isinstance(primary, dict) and isinstance(legacy, dict):
        merged = dict(primary)
        for key, old_value in legacy.items():
            if key not in merged or not _nonempty(merged.get(key)):
                merged[key] = old_value
            else:
                merged[key] = _merge_json_values(merged[key], old_value)
        return merged
    if isinstance(primary, list) and isinstance(legacy, list):
        merged = list(primary)
        positions: dict[str, int] = {}
        for index, row in enumerate(merged):
            identity = _row_identity(row)
            if identity:
                positions[identity] = index
        fingerprints = set()
        for row in merged:
            try:
                fingerprints.add(json.dumps(row, ensure_ascii=False, sort_keys=True, default=str))
            except (TypeError, ValueError):
                pass
        for old_row in legacy:
            identity = _row_identity(old_row)
            if identity and identity in positions and isinstance(merged[positions[identity]], dict) and isinstance(old_row, dict):
                index = positions[identity]
                merged[index] = _merge_json_values(merged[index], old_row)
                continue
            try:
                fingerprint = json.dumps(old_row, ensure_ascii=False, sort_keys=True, default=str)
            except (TypeError, ValueError):
                fingerprint = None
            if fingerprint is not None and fingerprint in fingerprints:
                continue
            if identity:
                positions[identity] = len(merged)
            merged.append(old_row)
            if fingerprint is not None:
                fingerprints.add(fingerprint)
        return merged
    # Keep the active (current) scalar whenever it is meaningful. Fall back to
    # the legacy value only when the active value is empty.
    return primary if _nonempty(primary) else legacy


def _read_json(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _json_freshness(value: Any) -> str:
    """Best-effort freshness marker for downloader batch history JSON."""
    stamps: list[str] = []
    if isinstance(value, dict):
        for key in ("updated_at", "finished_at", "created_at"):
            if value.get(key):
                stamps.append(str(value[key]))
        for job in value.get("jobs", []) if isinstance(value.get("jobs"), list) else []:
            if isinstance(job, dict):
                for key in ("updated_at", "finished_at", "started_at"):
                    if job.get(key):
                        stamps.append(str(job[key]))
    return max(stamps, default="")


def _sqlite_user_rows(path: Path) -> int | None:
    """Count user-created records (not templates/settings) in a DVP SQLite DB."""
    if not path.is_file() or path.stat().st_size == 0:
        return None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                return None
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            score = 0
            for table in ("projects", "batch_jobs", "location_groups", "source_videos", "batch_items",
                          "analysis_jobs", "candidate_segments", "final_videos", "final_video_segments",
                          "export_jobs", "media_library", "operator_feedback"):
                if table in tables:
                    score += int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            return score
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return None


def _database_file(path: Path) -> bool:
    return path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}


def _database_sidecar(path: Path) -> bool:
    return path.name.lower().endswith((".db-wal", ".db-shm", ".db-journal", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal", ".sqlite3-wal", ".sqlite3-shm", ".sqlite3-journal"))


def _copy_snapshot(source: Path, destination: Path) -> None:
    if not _database_file(source):
        shutil.copy2(source, destination)
        return
    # SQLite backup API captures committed WAL transactions consistently.
    # Never move a live WAL file independently or replace a database with sidecars.
    if any(Path(str(destination) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise OSError(f"Destination database has sidecars: {destination}")
    fd, name = tempfile.mkstemp(prefix=".dvp-db-", suffix=".tmp", dir=destination.parent)
    os.close(fd)
    temp = Path(name)
    deadline = time.monotonic() + 120
    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise OSError("SQLite backup deadline exceeded")
    try:
        with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=2) as src:
            with sqlite3.connect(temp, timeout=2) as dst:
                src.backup(dst, pages=256, progress=progress, sleep=0.1)
                if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise OSError("SQLite snapshot integrity check failed")
            dst.close()
        src.close()
        os.replace(temp, destination)
    except sqlite3.Error as exc:
        raise OSError(f"SQLite snapshot failed: {exc}") from exc
    finally:
        temp.unlink(missing_ok=True)


def _can_restore_database(destination: Path, source: Path) -> bool:
    # Row count is not a recency indicator. Never replace populated/unknown DB.
    active_rows, legacy_rows = _sqlite_user_rows(destination), _sqlite_user_rows(source)
    return (active_rows == 0 and legacy_rows is not None and legacy_rows > 0
            and not any(Path(str(destination) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")))


def _has_platform_data(path: Path) -> bool:
    """Reject similarly-named folders unless they contain recognizable app data."""
    if not path.is_dir():
        return False
    markers = (
        path / "source_manager" / "config.json",
        path / "database" / "ai_drone_trimmer.db",
        path / "downloader" / "history",
        path / "youtube_downloads",
    )
    if any(marker.exists() for marker in markers):
        return True
    return any(path.glob("*.db")) or any(path.glob("*.sqlite"))


def _discover_legacy_roots(root: Path, target: Path) -> list[Path]:
    candidates: list[Path] = []
    # The former launcher stored the operational library on the system volume.
    # Prefer those established user-data roots over the package-local data folder.
    for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA")):
        if not base:
            continue
        candidate = Path(base).expanduser() / "DroneVideoPlatform" / "data"
        if candidate.resolve() != target.resolve() and _has_platform_data(candidate) and candidate not in candidates:
            candidates.append(candidate)

    # Previous ZIP revisions were commonly extracted side-by-side in Downloads.
    # Search only sibling folders bearing this application's exact name prefix;
    # never scan arbitrary user directories or the entire drive.
    try:
        siblings = sorted(root.parent.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        siblings = []
    for sibling in siblings:
        if not sibling.is_dir() or sibling.resolve() == root.resolve():
            continue
        if not sibling.name.casefold().startswith("dronevideoplatform"):
            continue
        candidate = sibling / "data"
        if candidate.resolve() == target.resolve() or not _has_platform_data(candidate):
            continue
        if candidate not in candidates:
            candidates.append(candidate)
    # The ZIP's own data folder is only a fallback when no existing user library
    # was found. This prevents packaged defaults from being merged over an
    # established LocalAppData or side-by-side installation on first D: launch.
    current_data = root / "data"
    if not candidates and current_data.is_dir() and current_data.resolve() != target.resolve():
        candidates.append(current_data)
    return candidates


def _archive_conflict(target: Path, source: Path, relative: Path, candidate_label: str,
                      stamp: str) -> None:
    archive = target / "_migration_conflicts" / f"{candidate_label}_{stamp}" / relative
    archive.parent.mkdir(parents=True, exist_ok=True)
    if not archive.exists():
        _copy_snapshot(source, archive)


def _merge_conflicting_json(destination: Path, source: Path) -> bool:
    active = _read_json(destination)
    legacy = _read_json(source)
    if active is None or legacy is None:
        return False
    merged = _merge_json_values(active, legacy)
    # A fresh install's default youtube.enabled=false must not disable older
    # source schedules that are restored into an otherwise empty config.
    if (destination.name == "config.json" and destination.parent.name == "source_manager"
            and isinstance(active, dict) and isinstance(legacy, dict)
            and isinstance(merged, dict)):
        active_youtube = active.get("youtube") if isinstance(active.get("youtube"), dict) else {}
        legacy_youtube = legacy.get("youtube") if isinstance(legacy.get("youtube"), dict) else {}
        active_inventory = any(active_youtube.get(key) for key in ("sources", "videos", "channels"))
        legacy_inventory = any(legacy_youtube.get(key) for key in ("sources", "videos", "channels"))
        if not active_inventory and legacy_inventory:
            merged_youtube = merged.setdefault("youtube", {})
            if "enabled" in legacy_youtube:
                merged_youtube["enabled"] = bool(legacy_youtube.get("enabled"))
            elif isinstance(legacy_youtube.get("sources"), list):
                merged_youtube["enabled"] = any(bool(row.get("enabled")) for row in legacy_youtube["sources"]
                                                 if isinstance(row, dict))
    if merged == active:
        return False
    tmp = destination.with_suffix(destination.suffix + ".merge.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, destination)
    return True


def _merge_or_copy_file(target: Path, source: Path, relative: Path, candidate_label: str,
                        stamp: str) -> str:
    if source.is_symlink() or _database_sidecar(source):
        return "same"  # source sidecars remain with original DB
    destination = target / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        _copy_snapshot(source, destination)
        return "copied"
    try:
        same = destination.stat().st_size == source.stat().st_size and sha256(destination) == sha256(source)
    except OSError:
        same = False
    if same and not _database_file(source):
        return "same"

    # Manager JSON stores long-lived source/video/queue histories. Merge arrays
    # by stable IDs instead of letting an empty/new config hide a populated old one.
    mergeable_manager_json = {
        "config.json", "youtube_media_pending.json", "youtube_download_queue.json",
        "youtube_report_video_jobs.json", "institution_pending.json", "monitor_status.json",
        "youtube_download_rate.json",
    }
    if (relative.parts and relative.parts[0] == "source_manager"
            and relative.name in mergeable_manager_json and source.suffix.lower() == ".json"):
        if _merge_conflicting_json(destination, source):
            _archive_conflict(target, source, relative, candidate_label, stamp)
            return "merged"

    # Downloader batch JSON files are normally uniquely named. If a collision
    # occurs, retain the newest state and archive the other version.
    if relative.parts[:2] == ("downloader", "history") and source.suffix.lower() == ".json":
        active_json, legacy_json = _read_json(destination), _read_json(source)
        if isinstance(active_json, dict) and isinstance(legacy_json, dict):
            if _json_freshness(legacy_json) > _json_freshness(active_json):
                _archive_conflict(target, destination, relative, "active", stamp)
                shutil.copy2(source, destination)
                return "updated"

    # If a new install initialized an empty database before a legacy database was
    # discovered, restore the DB that contains actual user records. Preserve the
    # displaced DB under the conflict archive first.
    if relative.as_posix() == "database/ai_drone_trimmer.db":
        if _can_restore_database(destination, source):
            _archive_conflict(target, destination, relative, "active_database", stamp)
            _copy_snapshot(source, destination)
            return "database-restored"

    _archive_conflict(target, source, relative, candidate_label, stamp)
    return "conflict-archived"


def _restore_previous_conflicts(target: Path) -> dict[str, int]:
    """Recover history that an earlier copy-only migration had archived.

    Older launchers put non-identical legacy files under data/_migration_conflicts.
    Some of those copies can contain source/video history that the new app later
    filtered out. Merge archived source-manager JSON and restore missing history
    files without deleting or overwriting newer active records.
    """
    conflict_root = target / "_migration_conflicts"
    counts = {"copied": 0, "merged": 0, "updated": 0, "database_restored": 0}
    if not conflict_root.is_dir():
        return counts
    mergeable_manager_json = {
        "config.json", "youtube_media_pending.json", "youtube_download_queue.json",
        "youtube_report_video_jobs.json", "institution_pending.json", "monitor_status.json",
        "youtube_download_rate.json",
    }
    for archive_root in sorted((p for p in conflict_root.iterdir() if p.is_dir()), key=lambda p: p.name):
        for source in archive_root.rglob("*"):
            if not source.is_file() or source.is_symlink() or _database_sidecar(source):
                continue
            relative = source.relative_to(archive_root)
            if relative.parts and relative.parts[0] == "_migration_conflicts":
                continue
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists():
                try:
                    _copy_snapshot(source, destination)
                    counts["copied"] += 1
                except OSError:
                    pass
                continue
            if relative.parts and relative.parts[0] == "source_manager" and relative.name in mergeable_manager_json:
                try:
                    if _merge_conflicting_json(destination, source):
                        counts["merged"] += 1
                except OSError:
                    pass
                continue
            if relative.parts[:2] == ("downloader", "history") and source.suffix.lower() == ".json":
                active_json, archived_json = _read_json(destination), _read_json(source)
                if (isinstance(active_json, dict) and isinstance(archived_json, dict)
                        and _json_freshness(archived_json) > _json_freshness(active_json)):
                    try:
                        shutil.copy2(source, destination)
                        counts["updated"] += 1
                    except OSError:
                        pass
                continue
            if relative.as_posix() == "database/ai_drone_trimmer.db":
                if _can_restore_database(destination, source):
                    try:
                        _archive_conflict(target, destination, relative, "active_database", datetime.now().strftime("%Y%m%d-%H%M%S"))
                        _copy_snapshot(source, destination)
                        counts["database_restored"] += 1
                    except OSError:
                        pass
    return counts


def _sanitize_known_demo_source_records(target: Path) -> dict[str, int]:
    """Remove only the exact synthetic source fixtures shipped by old revisions.

    Real user-created YouTube sources, report-derived entries, queues and history
    remain untouched. WhatsApp report text itself is not stored by the frontend.
    """
    removed = {"sources": 0, "videos": 0, "jobs": 0, "alerts": 0, "decisions": 0,
               "sqlite_jobs": 0, "training_placeholder_jobs": 0, "training_placeholder_items": 0,
               "sqlite_transport_fixture_jobs": 0}
    manager = target / "source_manager"
    config_path = manager / "config.json"
    config = _read_json(config_path) if config_path.is_file() else None
    if isinstance(config, dict):
        youtube = config.get("youtube") if isinstance(config.get("youtube"), dict) else {}
        sources = youtube.get("sources") if isinstance(youtube.get("sources"), list) else []
        kept_sources = []
        for row in sources:
            is_fixture = (isinstance(row, dict)
                and str(row.get("source_url") or "").rstrip("/") == "https://www.youtube.com/@pantauan-merak/streams"
                and str(row.get("source_origin") or "") == "whatsapp_report"
                and (str(row.get("source_id") or "") in {"e68b1eda019c", "08d56f763dac"}
                     or str(row.get("label") or "") == "WhatsApp · Streams · Kanal Pantauan"))
            if is_fixture: removed["sources"] += 1
            else: kept_sources.append(row)
        videos = youtube.get("videos") if isinstance(youtube.get("videos"), list) else []
        kept_videos = []
        for row in videos:
            is_fixture = (isinstance(row, dict) and
                (str(row.get("video_id") or "") == "abcdefghijk"
                 or "PLATTACHED123" in str(row.get("playlist_url") or "")))
            if is_fixture: removed["videos"] += 1
            else: kept_videos.append(row)
        youtube["sources"], youtube["videos"] = kept_sources, kept_videos
        config["youtube"] = youtube
        if removed["sources"] or removed["videos"]:
            config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

    jobs_path = manager / "youtube_report_video_jobs.json"
    jobs = _read_json(jobs_path) if jobs_path.is_file() else None
    if isinstance(jobs, dict):
        clean = {}
        for key, row in jobs.items():
            fixture = (isinstance(row, dict) and
                (str(row.get("video_id") or "") == "abcdefghijk"
                 or "PLATTACHED123" in json.dumps(row, ensure_ascii=False)))
            if fixture: removed["jobs"] += 1
            else: clean[key] = row
        if removed["jobs"]:
            jobs_path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    elif isinstance(jobs, list):
        clean = [row for row in jobs if not (isinstance(row, dict) and
                 (str(row.get("video_id") or "") == "abcdefghijk" or "PLATTACHED123" in json.dumps(row, ensure_ascii=False)))]
        removed["jobs"] = len(jobs) - len(clean)
        if removed["jobs"]:
            jobs_path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")

    decisions_path = manager / "youtube_video_decisions.json"
    decisions = _read_json(decisions_path) if decisions_path.is_file() else None
    if isinstance(decisions, list):
        clean = [row for row in decisions if not (isinstance(row, dict)
                 and str(row.get("video_id") or "") == "mismatch12345"
                 and str(row.get("source_id") or "") == "source-a")]
        removed["decisions"] = len(decisions) - len(clean)
        if removed["decisions"]:
            decisions_path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")

    # Previous revision packages also carried test WhatsApp jobs inside the
    # SQLite source_video_jobs table. Remove only the exact placeholder video ID
    # and placeholder playlist marker; preserve all real source jobs.
    database_path = target / "database" / "ai_drone_trimmer.db"
    if database_path.is_file():
        try:
            connection = sqlite3.connect(str(database_path), timeout=5)
            try:
                has_jobs = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_video_jobs'"
                ).fetchone()
                if has_jobs:
                    cursor = connection.execute(
                        "DELETE FROM source_video_jobs WHERE video_id=? OR payload_json LIKE ?",
                        ("abcdefghijk", "%PLATTACHED123%"),
                    )
                    removed["sqlite_jobs"] = max(0, int(cursor.rowcount or 0))
                has_training = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='training_reference_jobs'"
                ).fetchone()
                has_transport = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transport_ai_jobs'"
                ).fetchone()
                if has_transport:
                    cursor = connection.execute(
                        "DELETE FROM transport_ai_jobs WHERE job_id=? AND payload_json LIKE ?",
                        ("job-restart", "%D:/media/merak.mp4%"),
                    )
                    removed["sqlite_transport_fixture_jobs"] = max(0, int(cursor.rowcount or 0))
                if has_training:
                    ids = [row[0] for row in connection.execute(
                        "SELECT job_id FROM training_reference_jobs WHERE payload_json LIKE ?", ("%PL1234567890%",)
                    ).fetchall()]
                    if ids:
                        has_items = connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='training_reference_items'"
                        ).fetchone()
                        if has_items:
                            for job_id in ids:
                                cursor = connection.execute("DELETE FROM training_reference_items WHERE job_id=?", (job_id,))
                                removed["training_placeholder_items"] += max(0, int(cursor.rowcount or 0))
                        for job_id in ids:
                            cursor = connection.execute("DELETE FROM training_reference_jobs WHERE job_id=?", (job_id,))
                            removed["training_placeholder_jobs"] += max(0, int(cursor.rowcount or 0))
                connection.commit()
            finally:
                connection.close()
        except sqlite3.Error:
            # A locked/corrupt database is reported by normal startup recovery;
            # never block launch or modify unrelated tables here.
            pass

    alerts_path = target / "intelligence" / "system_alerts.json"
    alerts = _read_json(alerts_path) if alerts_path.is_file() else None
    if isinstance(alerts, list):
        clean = [row for row in alerts if not (isinstance(row, dict) and
                 ("report-streams-failure-case" in str(row.get("dedupe_key") or "")
                  or str(row.get("message") or "").startswith("WhatsApp · Demo: Streams endpoint temporarily unavailable")))]
        removed["alerts"] = len(alerts) - len(clean)
        if removed["alerts"]:
            alerts_path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return removed


def _data_summary(target: Path) -> dict[str, int]:
    source_config = _read_json(target / "source_manager" / "config.json")
    youtube = source_config.get("youtube", {}) if isinstance(source_config, dict) else {}
    source_count = len(youtube.get("sources", [])) if isinstance(youtube, dict) and isinstance(youtube.get("sources"), list) else 0
    video_count = len(youtube.get("videos", [])) if isinstance(youtube, dict) and isinstance(youtube.get("videos"), list) else 0
    history_dir = target / "downloader" / "history"
    download_history_count = sum(1 for _ in history_dir.glob("*.json")) if history_dir.is_dir() else 0
    return {"sources": source_count, "source_video_history": video_count,
            "download_batches": download_history_count}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--target", type=Path, default=None)
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    legacy_local = root / "data"
    target_value = args.target or Path(os.environ.get("ADT_DATA_DIR") or os.environ.get("DVP_DATA_DIR") or legacy_local)
    target = target_value.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)

    candidates = _discover_legacy_roots(root, target)
    required_bytes = 0
    for candidate in candidates:
        for source in candidate.rglob("*"):
            try:
                if source.is_file() and not source.is_symlink():
                    required_bytes += source.stat().st_size
            except OSError:
                continue
    reserve_gib = max(1.0, float(os.environ.get("DVP_MIGRATION_RESERVE_GIB", "10")))
    reserve_bytes = int(reserve_gib * 1024 ** 3)
    try:
        free_bytes = shutil.disk_usage(target).free
    except OSError:
        free_bytes = 0
    if candidates and required_bytes > max(0, free_bytes - reserve_bytes):
        print(f"[BLOCKED] Migrasi dihentikan tanpa mengubah sumber: estimasi salinan {required_bytes} byte; ruang bebas {free_bytes} byte; headroom wajib {reserve_bytes} byte.")
        print("Atur DVP_HOME/DVP_DATA_DIR ke volume yang lebih lega atau sesuaikan DVP_MIGRATION_RESERVE_GIB secara sadar.")
        return 3
    copied = merged = updated = database_restored = conflicts = same = 0
    migrated_from: list[str] = []
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    for candidate in candidates:
        candidate_label = re_sub_safe(candidate.parent.name)
        candidate_counts = {"copied": 0, "merged": 0, "updated": 0,
                            "database-restored": 0, "conflict-archived": 0, "same": 0}
        for source in candidate.rglob("*"):
            if not source.is_file() or source.is_symlink() or _database_sidecar(source):
                continue
            if any(part in {"__pycache__", ".pytest_cache"} for part in source.parts):
                continue
            relative = source.relative_to(candidate)
            try:
                status = _merge_or_copy_file(target, source, relative, candidate_label, stamp)
            except OSError as exc:
                print(f"[WARN] Tidak dapat memigrasikan {source}: {exc}")
                continue
            candidate_counts[status] += 1
        migrated_from.append(str(candidate))
        copied += candidate_counts["copied"]
        merged += candidate_counts["merged"]
        updated += candidate_counts["updated"]
        database_restored += candidate_counts["database-restored"]
        conflicts += candidate_counts["conflict-archived"]
        same += candidate_counts["same"]
        print(f"[INFO] Sumber data lama: {candidate}")
        print("       " + ", ".join(f"{key}={value}" for key, value in candidate_counts.items() if value))

    recovered = _restore_previous_conflicts(target)
    sanitized = _sanitize_known_demo_source_records(target)
    removed_demo = sum(sanitized.values())
    if removed_demo:
        print("[INFO] Fixture demo lama dibersihkan (hanya ID/URL contoh yang dikenal): " +
              ", ".join(f"{key}={value}" for key, value in sanitized.items() if value))
    summary = _data_summary(target)
    print(f"[OK] Data root aktif: {target}")
    print(f"[INFO] Data lama diperiksa: {len(migrated_from)} lokasi")
    print(f"[INFO] Total file disalin: {copied}; JSON digabung: {merged}; riwayat diperbarui: {updated}; DB dipulihkan: {database_restored}; sama: {same}; konflik diamankan: {conflicts}")
    print(f"[INFO] Arsip migrasi sebelumnya dipulihkan: {recovered['copied']} file; {recovered['merged']} JSON digabung; {recovered['updated']} riwayat diperbarui; {recovered['database_restored']} DB dipulihkan.")
    print(f"[INFO] Riwayat tersedia: {summary['sources']} sumber; {summary['source_video_history']} video sumber; {summary['download_batches']} batch unduhan.")
    print("[INFO] Migrasi bersifat copy-only. Folder sumber lama tidak dihapus.")
    return 0


def re_sub_safe(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value)
    return cleaned[:80] or "legacy"


if __name__ == "__main__":
    raise SystemExit(main())
