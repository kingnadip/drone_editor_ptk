from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any


def _data_root() -> Path:
    from ..config import paths
    return Path(os.environ.get("ADT_DATA_DIR") or os.environ.get("DVP_DATA_DIR") or paths.data).expanduser()


def db_path() -> Path:
    override = os.environ.get("DVP_UAIP_DB")
    return Path(override).expanduser() if override else _data_root() / "database" / "uaip_control_plane.sqlite3"


class _ClosingConnection(sqlite3.Connection):
    """SQLite connection that closes after a ``with`` block.

    sqlite3's default context manager commits/rolls back but does not close the
    connection. The UAIP store consistently uses ``with connect()``; closing
    here prevents long-running UI polling from accumulating open handles.
    """
    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def connect(*, readonly: bool = False) -> sqlite3.Connection:
    path = db_path()
    if readonly:
        # A status query must not create a missing ledger, change journal mode,
        # run schema sync, or write WAL metadata. The caller first verifies that
        # the database already exists. SQLite URI mode=ro rejects all writes.
        if not path.is_file():
            raise FileNotFoundError(f"UAIP ledger belum ada: {path}")
        uri = path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=15, check_same_thread=False, factory=_ClosingConnection)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA busy_timeout=15000")
        return con
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=15, check_same_thread=False, factory=_ClosingConnection)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=FULL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    return con


def init_db() -> None:
    with connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS uaip_jobs (
          job_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, title TEXT NOT NULL,
          status TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 50,
          payload_json TEXT NOT NULL DEFAULT '{}', result_json TEXT,
          error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          started_at REAL, finished_at REAL, cancel_requested INTEGER NOT NULL DEFAULT 0,
          source_job_id TEXT, source_module TEXT, version TEXT NOT NULL DEFAULT 'uaip.rev133.10'
        );
        CREATE INDEX IF NOT EXISTS ix_uaip_jobs_status ON uaip_jobs(status, priority, created_at);
        CREATE TABLE IF NOT EXISTS uaip_tasks (
          task_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES uaip_jobs(job_id) ON DELETE CASCADE,
          task_key TEXT NOT NULL, title TEXT NOT NULL, handler TEXT NOT NULL,
          worker_pool TEXT NOT NULL DEFAULT 'io', status TEXT NOT NULL,
          depends_json TEXT NOT NULL DEFAULT '[]', payload_json TEXT NOT NULL DEFAULT '{}',
          result_json TEXT, error TEXT, attempt INTEGER NOT NULL DEFAULT 0,
          max_attempts INTEGER NOT NULL DEFAULT 2, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          started_at REAL, finished_at REAL, UNIQUE(job_id, task_key)
        );
        CREATE INDEX IF NOT EXISTS ix_uaip_tasks_status ON uaip_tasks(status, worker_pool, created_at);
        CREATE TABLE IF NOT EXISTS uaip_job_events (
          event_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
          task_id TEXT, event_type TEXT NOT NULL, message TEXT NOT NULL,
          detail_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_uaip_events_job ON uaip_job_events(job_id, event_id);
        CREATE TABLE IF NOT EXISTS uaip_artifacts (
          artifact_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, kind TEXT NOT NULL,
          media_id TEXT, job_id TEXT, path TEXT NOT NULL, size_bytes INTEGER NOT NULL,
          mime_type TEXT, schema_version TEXT NOT NULL DEFAULT '1',
          metadata_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL,
          UNIQUE(sha256, kind, schema_version)
        );
        CREATE INDEX IF NOT EXISTS ix_uaip_artifacts_media ON uaip_artifacts(media_id, kind);
        CREATE TABLE IF NOT EXISTS uaip_models (
          model_id TEXT PRIMARY KEY, name TEXT NOT NULL, family TEXT NOT NULL,
          role TEXT NOT NULL, version TEXT NOT NULL DEFAULT 'catalog',
          runtime TEXT, status TEXT NOT NULL, code_license TEXT,
          checkpoint_license TEXT, source_url TEXT, sha256 TEXT,
          local_path TEXT, metadata_json TEXT NOT NULL DEFAULT '{}', updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS uaip_datasets (
          dataset_id TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL DEFAULT 'unversioned',
          status TEXT NOT NULL, license TEXT, source_url TEXT,
          metadata_json TEXT NOT NULL DEFAULT '{}', updated_at REAL NOT NULL,
          PRIMARY KEY(dataset_id, version)
        );
        CREATE TABLE IF NOT EXISTS uaip_artifact_dependencies (
          artifact_id TEXT NOT NULL REFERENCES uaip_artifacts(artifact_id) ON DELETE CASCADE,
          depends_on_artifact_id TEXT NOT NULL REFERENCES uaip_artifacts(artifact_id) ON DELETE RESTRICT,
          relation TEXT NOT NULL DEFAULT 'input', created_at REAL NOT NULL,
          PRIMARY KEY(artifact_id, depends_on_artifact_id, relation),
          CHECK(artifact_id <> depends_on_artifact_id)
        );
        CREATE INDEX IF NOT EXISTS ix_uaip_artifact_deps_input ON uaip_artifact_dependencies(depends_on_artifact_id);
        CREATE TABLE IF NOT EXISTS uaip_provisioning_items (
          item_id TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'pending', phase TEXT NOT NULL DEFAULT 'queued',
          progress REAL NOT NULL DEFAULT 0, downloaded_bytes INTEGER NOT NULL DEFAULT 0,
          total_bytes INTEGER, local_path TEXT, sha256 TEXT, attempt INTEGER NOT NULL DEFAULT 0,
          error TEXT, result_json TEXT NOT NULL DEFAULT '{}', manifest_json TEXT NOT NULL DEFAULT '{}',
          created_at REAL NOT NULL, updated_at REAL NOT NULL, started_at REAL, finished_at REAL
        );
        CREATE INDEX IF NOT EXISTS ix_uaip_provisioning_state ON uaip_provisioning_items(state, updated_at);
        CREATE TABLE IF NOT EXISTS uaip_provisioning_events (
          event_id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL,
          event_type TEXT NOT NULL, message TEXT NOT NULL, detail_json TEXT NOT NULL DEFAULT '{}',
          created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_uaip_provisioning_events_item ON uaip_provisioning_events(item_id, event_id);
        CREATE TABLE IF NOT EXISTS uaip_manifest_revisions (
          revision_hash TEXT PRIMARY KEY, manifest_version TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS uaip_manifest_item_revisions (
          item_id TEXT NOT NULL, revision_hash TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL,
          PRIMARY KEY(item_id, revision_hash),
          FOREIGN KEY(revision_hash) REFERENCES uaip_manifest_revisions(revision_hash) ON DELETE RESTRICT
        );
        CREATE TABLE IF NOT EXISTS uaip_license_records (
          record_id TEXT PRIMARY KEY, subject_type TEXT NOT NULL, subject_id TEXT NOT NULL,
          code_license TEXT, weight_license TEXT, dataset_license TEXT,
          review_status TEXT NOT NULL, notes TEXT, metadata_json TEXT NOT NULL DEFAULT '{}',
          updated_at REAL NOT NULL, UNIQUE(subject_type, subject_id)
        );
        """)
        # Rev133 databases were first created with dataset_id as the sole PK.
        # Rebuild that table once so different immutable dataset versions coexist.
        dataset_info = con.execute("PRAGMA table_info(uaip_datasets)").fetchall()
        pk_columns = [row["name"] for row in sorted(dataset_info, key=lambda r: r["pk"]) if row["pk"]]
        if pk_columns == ["dataset_id"]:
            con.execute("ALTER TABLE uaip_datasets RENAME TO uaip_datasets_legacy")
            con.execute("""CREATE TABLE uaip_datasets (
                dataset_id TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL DEFAULT 'unversioned',
                status TEXT NOT NULL, license TEXT, source_url TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}', updated_at REAL NOT NULL,
                PRIMARY KEY(dataset_id, version))""")
            con.execute("""INSERT OR REPLACE INTO uaip_datasets
                (dataset_id,name,version,status,license,source_url,metadata_json,updated_at)
                SELECT dataset_id,name,version,status,license,source_url,metadata_json,updated_at
                FROM uaip_datasets_legacy""")
            con.execute("DROP TABLE uaip_datasets_legacy")
        con.execute("CREATE INDEX IF NOT EXISTS ix_uaip_datasets_name ON uaip_datasets(name, version)")


def now() -> float:
    return time.time()


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def json_load(value: str | None, fallback: Any = None) -> Any:
    if not value:
        return {} if fallback is None else fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {} if fallback is None else fallback


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"
