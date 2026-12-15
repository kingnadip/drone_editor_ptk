"""Akses SQLite yang aman untuk multi-thread (satu koneksi per thread, mode WAL)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from ..core.config import DEFAULT_SETTINGS, paths
from ..core.templates_config import all_templates

SCHEMA_VERSION = 17

# Kolom yang ditambahkan setelah versi 1 (database lama dimigrasi otomatis).
_ADDED_COLUMNS = {
    "source_videos": [("location_name", "TEXT"), ("traffic_condition", "TEXT"), ("event_date", "TEXT"),
                      ("event_time", "TEXT"), ("source_origin", "TEXT"), ("source_meta_json", "TEXT"),
                      ("template_code", "TEXT")],
    "final_videos": [("source_video_id", "INTEGER REFERENCES source_videos(id) ON DELETE CASCADE")],
    "export_jobs": [("attempts", "INTEGER NOT NULL DEFAULT 0"), ("stage", "TEXT"), ("wait_reason", "TEXT"), ("updated_at", "TEXT"), ("worker_pid", "INTEGER"), ("worker_host", "TEXT"), ("dispatch_failures", "INTEGER NOT NULL DEFAULT 0"), ("retry_after", "REAL")],
    "batch_items": [("last_progress_at", "TEXT"), ("retry_after", "REAL"), ("error_code", "TEXT"), ("error_stage", "TEXT"),
                    ("error_recommendation", "TEXT"), ("queue_entered_at", "REAL"), ("defer_reason", "TEXT"),
                    ("defer_kind", "TEXT"), ("defer_count", "INTEGER NOT NULL DEFAULT 0")],
    "traffic_sessions": [("scene_key", "TEXT")],
}
_local = threading.local()
_write_lock = threading.RLock()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    paths.database_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(paths.database), timeout=15, check_same_thread=False,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    # Concurrent startup/worker connections can briefly contend while SQLite
    # switches journal mode. Retry SQLITE_BUSY instead of surfacing a false
    # local_db_failed to the Strategi reader.
    last_error = None
    for attempt in range(7):
        try:
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
            last_error = None
            break
        except sqlite3.OperationalError as exc:
            last_error = exc
            text = str(exc).lower()
            if "locked" not in text and "busy" not in text:
                conn.close()
                raise
            time.sleep(min(1.5, .05 * (2 ** attempt)))
    if last_error is not None:
        # Existing WAL/DELETE journal mode is usable even when another process
        # temporarily prevents a mode change. Verify the current mode, then keep
        # a bounded 15-second busy timeout for normal reads/writes.
        try:
            conn.execute("PRAGMA journal_mode").fetchone()
        except sqlite3.Error:
            conn.close()
            raise last_error
    conn.execute("PRAGMA foreign_keys=ON")
    # FULL durability is intentional for a workstation that may be restarted or lose power.
    # In WAL mode NORMAL can lose the most recent committed transactions after a
    # hard reset; FULL syncs the WAL at each commit while retaining WAL concurrency.
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA wal_autocheckpoint=1000")
    return conn


def get_conn() -> sqlite3.Connection:
    # Prevent an API request from implicitly creating a fresh empty SQLite file
    # after the startup storage guard has detected a missing/moved persistent DB.
    from ..core.storage_integrity import ensure_runtime_allowed
    ensure_runtime_allowed()
    conn = getattr(_local, "conn", None)
    db_path = getattr(_local, "db_path", None)
    if conn is None or db_path != str(paths.database):
        conn = _connect()
        _local.conn = conn
        _local.db_path = str(paths.database)
    return conn


def close_thread_conn() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


def health_check() -> dict:
    """Non-destructive SQLite diagnostic used by connection and operations UI."""
    result = {"ok": False, "database": str(paths.database), "exists": False,
              "journal_mode": None, "quick_check": None, "free_bytes": None,
              "error_type": None, "sqlite_error_code": None}
    try:
        paths.database_dir.mkdir(parents=True, exist_ok=True)
        conn = get_conn()
        result["exists"] = paths.database.is_file()
        result["journal_mode"] = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        result["quick_check"] = str(conn.execute("PRAGMA quick_check(1)").fetchone()[0])
        result["free_bytes"] = int(shutil.disk_usage(paths.database_dir).free)
        result["ok"] = result["quick_check"] == "ok" and result["free_bytes"] > 32 * 1024 * 1024
        if result["quick_check"] != "ok": result["error_type"] = "database_integrity_check_failed"
        elif result["free_bytes"] <= 32 * 1024 * 1024: result["error_type"] = "disk_space_low"
    except sqlite3.Error as exc:
        result["error_type"] = type(exc).__name__
        result["sqlite_error_code"] = getattr(exc, "sqlite_errorcode", None)
        result["sqlite_error_name"] = getattr(exc, "sqlite_errorname", None)
    except OSError as exc:
        result["error_type"] = type(exc).__name__
    return result



def checkpoint(mode: str = "PASSIVE") -> dict[str, int | str | None]:
    """Checkpoint committed WAL frames without deleting or replacing user data."""
    selected = str(mode or "PASSIVE").upper()
    if selected not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
        selected = "PASSIVE"
    conn = get_conn()
    row = conn.execute(f"PRAGMA wal_checkpoint({selected})").fetchone()
    return {
        "mode": selected,
        "busy": int(row[0]) if row else None,
        "log_frames": int(row[1]) if row else None,
        "checkpointed_frames": int(row[2]) if row else None,
    }


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for k in list(d.keys()):
        if k.endswith("_json"):
            raw = d.pop(k)
            key = k[:-5]
            try:
                d[key] = json.loads(raw) if raw else None
            except (TypeError, ValueError):
                d[key] = None
    return d


def _encode(values: dict) -> dict:
    out = {}
    for k, v in values.items():
        if k.endswith("_json") and not isinstance(v, (str, type(None))):
            v = json.dumps(v, ensure_ascii=False)
        elif isinstance(v, bool):
            v = int(v)
        elif isinstance(v, Path):
            v = str(v)
        out[k] = v
    return out


def query(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    cur = get_conn().execute(sql, tuple(params))
    return [row_to_dict(r) for r in cur.fetchall()]


def query_one(sql: str, params: Iterable[Any] = ()) -> dict | None:
    cur = get_conn().execute(sql, tuple(params))
    return row_to_dict(cur.fetchone())


def scalar(sql: str, params: Iterable[Any] = ()):
    row = get_conn().execute(sql, tuple(params)).fetchone()
    return row[0] if row else None


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    with _write_lock:
        cur = get_conn().execute(sql, tuple(params))
        return cur.lastrowid


def insert(table: str, values: dict) -> int:
    values = _encode(values)
    cols = ", ".join(values.keys())
    ph = ", ".join("?" for _ in values)
    return execute(f"INSERT INTO {table} ({cols}) VALUES ({ph})", values.values())


def update(table: str, row_id: int, values: dict) -> None:
    if not values:
        return
    values = _encode(values)
    sets = ", ".join(f"{k} = ?" for k in values)
    execute(f"UPDATE {table} SET {sets} WHERE id = ?", [*values.values(), row_id])


def get(table: str, row_id: int) -> dict | None:
    return query_one(f"SELECT * FROM {table} WHERE id = ?", (row_id,))


class transaction:
    """Context manager transaksi eksplisit (BEGIN IMMEDIATE)."""

    def __enter__(self):
        _write_lock.acquire()
        try:
            self.conn = get_conn()
            self.conn.execute("BEGIN IMMEDIATE")
            return self.conn
        except BaseException:
            _write_lock.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.conn.execute("COMMIT")
            else:
                self.conn.execute("ROLLBACK")
        finally:
            _write_lock.release()
        return False


# ----------------------------------------------------------------- init
def init_db() -> None:
    paths.ensure()
    conn = get_conn()
    schema = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
    with _write_lock:
        conn.executescript(schema)
        _migrate(conn)
        if scalar("SELECT COUNT(*) FROM schema_version") == 0:
            conn.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
        else:
            conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
    sync_templates()
    ensure_default_settings()


def _migrate(conn: sqlite3.Connection) -> None:
    """Tambahkan kolom baru ke database lama (AI Drone Trimmer v1) tanpa menghapus data."""
    for table, cols in _ADDED_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, decl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_final_source ON final_videos(source_video_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_export_queue_kind_status ON export_jobs(kind, status, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_export_queue_due ON export_jobs(status, retry_after, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_batch_items_due_queue ON batch_items(status, retry_after, queue_entered_at, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_batch_items_batch_status_due ON batch_items(batch_id, status, retry_after, queue_entered_at, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_batch_jobs_status_id ON batch_jobs(status, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_analysis_jobs_done_finished ON analysis_jobs(status, finished_at, video_id)")
    # Legacy waiting rows receive a one-time queue timestamp at migration time.
    # It is deliberately not inferred from event_date: archive footage imported today
    # must age from the moment it entered this PC's durable queue.
    conn.execute("UPDATE batch_items SET queue_entered_at=? WHERE queue_entered_at IS NULL", (time.time(),))
    # Requeue only the known Rev135.37 missing-aging-helper failure signature.
    # This is a status repair, not a media/result deletion; the video and its
    # prior analysis evidence remain untouched.
    conn.execute("""UPDATE batch_items SET retry_after=NULL, error=NULL, error_code=NULL,
        error_stage=NULL, error_recommendation=NULL,
        stage='Pemulihan Rev135.39: admission runtime diperbarui',
        defer_reason=NULL, defer_kind=NULL, defer_count=0, progress=0,
        status='waiting', queue_entered_at=COALESCE(queue_entered_at, ?)
        WHERE status IN ('waiting','failed','analyzing')
          AND instr(lower(COALESCE(error,'')), '_background_aging_seconds') > 0
          AND instr(lower(COALESCE(error,'')), 'not defined') > 0
          AND (NOT EXISTS (SELECT 1 FROM batch_jobs b WHERE b.id=batch_items.batch_id)
               OR batch_id IN (SELECT id FROM batch_jobs WHERE status IN ('queued','running','failed')))""", (time.time(),))
    # If that exact worker bug had already marked its parent batch failed, resume
    # only that batch; paused/cancelled/completed batches remain untouched.
    conn.execute("""UPDATE batch_jobs SET status='queued', error=NULL, finished_at=NULL, recovered=1
        WHERE status='failed' AND id IN (
            SELECT DISTINCT batch_id FROM batch_items
            WHERE status='waiting' AND stage='Pemulihan Rev135.39: admission runtime diperbarui')""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_media_library_created ON media_library(created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_media_library_batch ON media_library(downloader_batch_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_traffic_sessions_scene ON traffic_sessions(node_key, scene_key, id DESC)")
    # Exact event identity lookup for the pre-analysis duplicate gate. The
    # previous COALESCE/SUBSTR predicate forced a broad scan on every queue tick.
    conn.execute("CREATE INDEX IF NOT EXISTS ix_source_videos_event_date_time ON source_videos(event_date, event_time, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_location_groups_event_date_time ON location_groups(event_date, event_time, id DESC)")
    # Daily Monitoring resolves the latest export/analysis and active batch state
    # for each source row. These composite indexes keep the correlated lookups
    # bounded instead of repeatedly scanning the full child tables.
    conn.execute("CREATE INDEX IF NOT EXISTS ix_export_jobs_final_kind_status_id ON export_jobs(final_video_id, kind, status, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_analysis_jobs_video_status_finished ON analysis_jobs(video_id, status, finished_at DESC, started_at DESC, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_batch_items_video_status ON batch_items(video_id, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_source_video_jobs_video_updated ON source_video_jobs(video_id, updated_at DESC, job_id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_source_videos_path_nocase ON source_videos(path COLLATE NOCASE)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_source_videos_uploaded_at ON source_videos(uploaded_at DESC, project_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_export_jobs_status_kind_finished ON export_jobs(status, kind, finished_at DESC, final_video_id)")


def sync_templates() -> None:
    """Sinkronkan konfigurasi template terpusat ke tabel templates/template_points."""
    ts = now_iso()
    with transaction() as conn:
        for t in all_templates():
            conn.execute(
                """INSERT INTO templates(code, name, location_type, description, route_outbound_json,
                       route_return_json, turnarounds_json, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(code) DO UPDATE SET name=excluded.name,
                       location_type=excluded.location_type, description=excluded.description,
                       route_outbound_json=excluded.route_outbound_json,
                       route_return_json=excluded.route_return_json,
                       turnarounds_json=excluded.turnarounds_json, updated_at=excluded.updated_at""",
                (t["code"], t["name"], t["location_type"], t["description"],
                 json.dumps(t["route_outbound"]), json.dumps(t["route_return"]),
                 json.dumps(t["turnarounds"]), ts))
            for p in t["points"]:
                conn.execute(
                    """INSERT INTO template_points(template_code, code, number, name, description,
                           importance, zone_weight) VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(template_code, code) DO UPDATE SET number=excluded.number,
                           name=excluded.name, description=excluded.description,
                           importance=excluded.importance, zone_weight=excluded.zone_weight""",
                    (t["code"], p["code"], p["number"], p["name"], p["description"],
                     p["importance"], p["zone_weight"]))


def ensure_default_settings() -> None:
    existing = {r["key"] for r in query("SELECT key FROM settings")}
    legacy = bool(existing) and "quality_profile_version" not in existing
    for k, v in DEFAULT_SETTINGS.items():
        if k not in existing:
            execute("INSERT INTO settings(key, value_json) VALUES (?, ?)", (k, json.dumps(v)))
    # Patch30: operator requested a three-lane global target. Persist once, not every boot.
    with transaction() as conn:
        marker = conn.execute("SELECT 1 FROM settings WHERE key=?", ("patch30_three_lane_target_applied",)).fetchone()
        if not marker:
            for key in ("global_trimmer_concurrency", "default_concurrency"):
                conn.execute("UPDATE settings SET value_json=? WHERE key=?", (json.dumps(3), key))
            conn.execute("INSERT INTO settings(key,value_json) VALUES (?,?)", ("patch30_three_lane_target_applied", "true"))
    # Rev135.5: retire the sparse Rev135.4 profile, including persisted settings.
    # Preserve every other operator setting and all media/results. Idempotent.
    execute("UPDATE settings SET value_json=? WHERE key=? AND value_json=?",
            (json.dumps("reference"), "trimmer_profile", json.dumps("operational")))
    if legacy:
        _upgrade_export_quality()
    # Rev. 15 quality gate: tighten the old stock defaults while preserving
    # operator-tuned values that differ from Rev. 14 defaults.
    stored = get_settings()
    old_defaults = {
        "quality_profile_version": 2,
        "max_segment_blur_fraction": 0.22,
        "min_good_frame_fraction": 0.82,
        "max_obstruction_fraction": 0.48,
        "min_candidate_score": 0.22,
    }
    new_defaults = {
        "quality_profile_version": 3,
        "max_segment_blur_fraction": 0.15,
        "min_good_frame_fraction": 0.90,
        "max_obstruction_fraction": 0.22,
        "min_candidate_score": 0.42,
    }
    profile_version = int(stored.get("quality_profile_version", 1) or 1)
    if profile_version < 3:
        for key, old_value in old_defaults.items():
            if stored.get(key) == old_value:
                execute("UPDATE settings SET value_json=? WHERE key=?", (json.dumps(new_defaults[key]), key))
        profile_version = 3
    # Rev. 21: lower the stock obstruction tolerance from 0.22 to 0.18.
    # Preserve values outside the previous stock default because they may be operator-tuned.
    if profile_version < 4:
        if stored.get("max_obstruction_fraction") == 0.22:
            execute("UPDATE settings SET value_json=? WHERE key=?", (json.dumps(0.18), "max_obstruction_fraction"))
        profile_version = 4
    # Rev. 23: require zero sampled blur in auto-cut windows and raise the
    # absolute sharpness floor. Only untouched stock values are migrated.
    if profile_version < 5:
        rev5_defaults = {
            "min_blur_laplacian_variance": (15.0, 25.0),
            "max_segment_blur_fraction": (0.15, 0.0),
            "min_good_frame_fraction": (0.90, 1.0),
        }
        for key, (old_value, new_value) in rev5_defaults.items():
            if stored.get(key) == old_value:
                execute("UPDATE settings SET value_json=? WHERE key=?", (json.dumps(new_value), key))
        profile_version = 5
    # Rev. 24 / Rev93: restore a balanced tolerance profile. Earlier stock
    # migration forced zero blur and 100% good frames, which rejected otherwise
    # usable drone footage. Only untouched stock values are relaxed; operator
    # overrides remain intact.
    if profile_version < 6:
        rev6_defaults = {
            "min_blur_laplacian_variance": (25.0, 18.0),
            "max_segment_blur_fraction": (0.0, 0.18),
            "min_good_frame_fraction": (1.0, 0.80),
        }
        for key, (old_value, new_value) in rev6_defaults.items():
            if stored.get(key) == old_value:
                execute("UPDATE settings SET value_json=? WHERE key=?", (json.dumps(new_value), key))
        profile_version = 6
    execute("INSERT INTO settings(key, value_json) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
            ("quality_profile_version", json.dumps(profile_version)))


def _upgrade_export_quality() -> None:
    """Database lama memakai profil ekspor cepat (CRF 20, preset medium, maks 1080p, NVENC).
    Naikkan ke profil kualitas tinggi sekali saja; nilai yang sudah lebih baik dibiarkan."""
    st = get_settings()
    upd = {}
    if int(st.get("export_crf", 16)) > 18:
        upd["export_crf"] = 16
    if st.get("export_preset") not in ("slow", "slower", "veryslow"):
        upd["export_preset"] = "slow"
    if int(st.get("export_max_height") or 0) in (720, 1080):
        upd["export_max_height"] = 0
    if st.get("use_gpu_encoder"):
        upd["use_gpu_encoder"] = False
    for k, v in upd.items():
        execute("UPDATE settings SET value_json=? WHERE key=?", (json.dumps(v), k))


def get_settings() -> dict:
    out = dict(DEFAULT_SETTINGS)
    for r in get_conn().execute("SELECT key, value_json FROM settings").fetchall():
        try:
            out[r["key"]] = json.loads(r["value_json"])
        except ValueError:
            pass
    return out


def set_settings(values: dict) -> dict:
    for k, v in values.items():
        if k not in DEFAULT_SETTINGS:
            raise KeyError(k)
        if k == "trimmer_profile" and v == "operational":
            v = "reference"  # stale clients cannot re-enable the retired sparse policy
        execute("INSERT INTO settings(key, value_json) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                (k, json.dumps(v)))
    return get_settings()
