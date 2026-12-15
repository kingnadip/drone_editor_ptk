"""Persistent cross-process orchestration ledger for shared visual evidence DAG.

The legacy module queues remain authoritative for their public job/report contracts.
This ledger coordinates reusable frame stages across Trimmer, Analysis and Transport,
while the bounded DAGScheduler dispatches stage execution inside each process.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from threading import RLock
from typing import Any, Callable

ORCHESTRATION_VERSION = "dvp.shared-visual-dag.v2"
_DEFAULT_TTL = 30 * 86400


class SharedDAGOrchestrator:
    def __init__(self, db_path: str | Path | None = None, *, lease_seconds: int = 180,
                 wait_seconds: float = 30.0, max_records: int = 500_000,
                 ttl_seconds: int = _DEFAULT_TTL):
        self._explicit_path = Path(db_path).expanduser() if db_path else None
        self.lease_seconds = max(15, int(lease_seconds))
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.max_records = max(1000, int(max_records))
        self.ttl_seconds = max(3600, int(ttl_seconds))
        self._schema_lock = RLock()
        self._initialized: set[str] = set()
        self._maintenance_lock = RLock()
        self._maintenance_interval_seconds = 300.0
        self._maintenance_write_interval = 512
        self._writes_since_maintenance = 0
        self._last_maintenance_at = -1e12
        self._maintenance_runs = 0
        self._last_maintenance_seconds = 0.0

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        override = os.getenv("DVP_SHARED_DAG_DB")
        if override:
            return Path(override).expanduser()
        from ...core.config import paths
        return paths.data / "intelligence" / "shared_ai" / "global_dag.sqlite3"

    def _connect(self):
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=15.0)
        conn.execute("PRAGMA busy_timeout=15000")
        key = str(path.resolve())
        with self._schema_lock:
            if key not in self._initialized:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS dag_tasks (
                        task_key TEXT PRIMARY KEY,
                        consumer TEXT NOT NULL,
                        source_key TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        status TEXT NOT NULL,
                        priority INTEGER NOT NULL DEFAULT 50,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        lease_owner TEXT,
                        lease_until REAL,
                        error TEXT,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        finished_at REAL
                    );
                    CREATE INDEX IF NOT EXISTS idx_dag_tasks_status_priority
                        ON dag_tasks(status, priority DESC, created_at);
                    CREATE INDEX IF NOT EXISTS idx_dag_tasks_source
                        ON dag_tasks(source_key, stage, updated_at);
                    CREATE TABLE IF NOT EXISTS dag_edges (
                        parent_key TEXT NOT NULL,
                        child_key TEXT NOT NULL,
                        PRIMARY KEY(parent_key, child_key)
                    );
                    CREATE INDEX IF NOT EXISTS idx_dag_edges_child ON dag_edges(child_key);
                    CREATE INDEX IF NOT EXISTS idx_dag_tasks_updated_status ON dag_tasks(updated_at,status);
                    CREATE TABLE IF NOT EXISTS dag_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_key TEXT NOT NULL,
                        event TEXT NOT NULL,
                        detail_json TEXT NOT NULL,
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_dag_events_created ON dag_events(created_at);
                """)
                conn.commit()
                self._initialized.add(key)
        return conn

    def _event(self, conn, task_key: str, event: str, detail: dict | None = None):
        conn.execute("INSERT INTO dag_events(task_key,event,detail_json,created_at) VALUES(?,?,?,?)",
                     (task_key, event, json.dumps(detail or {}, ensure_ascii=False, default=str), time.time()))

    def register_stage(self, task_key: str, *, consumer: str, source_key: str, stage: str,
                       dependencies: tuple[str, ...] = (), priority: int = 70) -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""INSERT INTO dag_tasks(task_key,consumer,source_key,stage,status,priority,created_at,updated_at)
                VALUES(?,?,?,?, 'pending',?,?,?) ON CONFLICT(task_key) DO UPDATE SET
                consumer=excluded.consumer, source_key=excluded.source_key, stage=excluded.stage,
                priority=MAX(dag_tasks.priority, excluded.priority), updated_at=excluded.updated_at""",
                (str(task_key), str(consumer), str(source_key), str(stage), int(priority), now, now))
            for parent in dependencies:
                conn.execute("INSERT OR IGNORE INTO dag_edges(parent_key,child_key) VALUES(?,?)",
                             (str(parent), str(task_key)))
            self._event(conn, str(task_key), "registered", {"consumer": consumer, "stage": stage,
                                                               "dependencies": list(dependencies)})
            conn.commit()
        finally:
            conn.close()

    def register_completed_root(self, task_key: str, *, consumer: str, source_key: str, stage: str = "frame") -> None:
        """Register a deterministic source-frame root node as already available."""
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("""INSERT INTO dag_tasks(task_key,consumer,source_key,stage,status,priority,
                created_at,updated_at,finished_at) VALUES(?,?,?,?, 'succeeded',100,?,?,?)
                ON CONFLICT(task_key) DO UPDATE SET status='succeeded',lease_owner=NULL,
                lease_until=NULL,updated_at=excluded.updated_at,finished_at=excluded.finished_at""",
                (str(task_key), str(consumer), str(source_key), str(stage), now, now, now))
            conn.commit()
        finally:
            conn.close()

    def _claim(self, task_key: str, owner: str) -> tuple[str, float | None]:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status,lease_until FROM dag_tasks WHERE task_key=?", (task_key,)).fetchone()
            if row is None:
                conn.rollback()
                return "missing", None
            status, lease_until = row
            if status == "succeeded":
                conn.commit()
                return "completed", None
            if status == "running" and lease_until and float(lease_until) > now:
                conn.commit()
                return "busy", float(lease_until)
            # Dependencies must have completed. Missing or failed parents fail closed.
            parents = conn.execute("""SELECT p.task_key,p.status FROM dag_edges e
                LEFT JOIN dag_tasks p ON p.task_key=e.parent_key WHERE e.child_key=?""", (task_key,)).fetchall()
            if any(parent_status != "succeeded" for _, parent_status in parents):
                conn.commit()
                return "blocked", None
            conn.execute("""UPDATE dag_tasks SET status='running', attempts=attempts+1,
                lease_owner=?, lease_until=?, updated_at=?, error=NULL WHERE task_key=?""",
                (owner, now + self.lease_seconds, now, task_key))
            self._event(conn, task_key, "claimed", {"owner": owner})
            conn.commit()
            return "owner", now + self.lease_seconds
        finally:
            conn.close()

    def _finish(self, task_key: str, owner: str, status: str, error: str | None = None):
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""UPDATE dag_tasks SET status=?, error=?, lease_owner=NULL,
                lease_until=NULL, updated_at=?, finished_at=? WHERE task_key=?
                AND (lease_owner=? OR status='running')""",
                (status, error[:1000] if error else None, now, now if status in {"succeeded", "failed"} else None,
                 task_key, owner))
            self._event(conn, task_key, status, {"error": error[:500] if error else None})
            if self._maintenance_due():
                self._prune(conn, now)
            conn.commit()
        finally:
            conn.close()

    def _maintenance_due(self) -> bool:
        now = time.monotonic()
        with self._maintenance_lock:
            self._writes_since_maintenance += 1
            due = (self._writes_since_maintenance >= self._maintenance_write_interval
                   or now - self._last_maintenance_at >= self._maintenance_interval_seconds)
            if due:
                self._writes_since_maintenance = 0
                self._last_maintenance_at = now
            return due

    def _prune(self, conn, now: float):
        started = time.perf_counter()
        cutoff = now - self.ttl_seconds
        conn.execute("DELETE FROM dag_events WHERE created_at<?", (cutoff,))
        conn.execute("DELETE FROM dag_edges WHERE child_key IN (SELECT task_key FROM dag_tasks WHERE updated_at<?)", (cutoff,))
        conn.execute("DELETE FROM dag_edges WHERE parent_key IN (SELECT task_key FROM dag_tasks WHERE updated_at<?)", (cutoff,))
        conn.execute("DELETE FROM dag_tasks WHERE updated_at<? AND status IN ('succeeded','failed')", (cutoff,))
        count = int(conn.execute("SELECT COUNT(*) FROM dag_tasks").fetchone()[0])
        if count > self.max_records:
            conn.execute("DELETE FROM dag_edges WHERE child_key IN (SELECT task_key FROM dag_tasks WHERE status IN ('succeeded','failed') ORDER BY updated_at LIMIT ?)",
                         (count - self.max_records,))
            conn.execute("DELETE FROM dag_edges WHERE parent_key IN (SELECT task_key FROM dag_tasks WHERE status IN ('succeeded','failed') ORDER BY updated_at LIMIT ?)",
                         (count - self.max_records,))
            conn.execute("DELETE FROM dag_tasks WHERE task_key IN (SELECT task_key FROM dag_tasks WHERE status IN ('succeeded','failed') ORDER BY updated_at LIMIT ?)",
                         (count - self.max_records,))
        with self._maintenance_lock:
            self._maintenance_runs += 1
            self._last_maintenance_seconds = round(time.perf_counter() - started, 6)

    def execute_stage(self, task_key: str, *, consumer: str, source_key: str, stage: str,
                      dependencies: tuple[str, ...], compute: Callable[[], Any], store: Any,
                      priority: int = 70) -> Any:
        """Run one stage with durable dependency/lease tracking and evidence reuse."""
        cached = store.get(task_key)
        if cached is not None:
            self.register_stage(task_key, consumer=consumer, source_key=source_key,
                                stage=stage, dependencies=dependencies, priority=priority)
            conn = self._connect()
            try:
                conn.execute("UPDATE dag_tasks SET status='succeeded',finished_at=?,updated_at=? WHERE task_key=?",
                             (time.time(), time.time(), task_key)); conn.commit()
            finally:
                conn.close()
            return cached
        self.register_stage(task_key, consumer=consumer, source_key=source_key,
                            stage=stage, dependencies=dependencies, priority=priority)
        owner = uuid.uuid4().hex
        state, lease_until = self._claim(task_key, owner)
        if state == "completed":
            cached = store.get(task_key)
            if cached is not None:
                return cached
            # The evidence row may have expired independently; reacquire the task.
            conn = self._connect()
            try:
                conn.execute("UPDATE dag_tasks SET status='pending',finished_at=NULL,updated_at=? WHERE task_key=?",
                             (time.time(), task_key)); conn.commit()
            finally:
                conn.close()
            state, lease_until = self._claim(task_key, owner)
        if state == "blocked":
            raise RuntimeError(f"Shared DAG stage '{stage}' is blocked by an incomplete dependency.")
        if state == "missing":
            raise RuntimeError(f"Shared DAG task '{task_key}' disappeared before claim.")
        if state == "busy":
            deadline = time.monotonic() + self.wait_seconds
            while time.monotonic() < deadline:
                time.sleep(0.5)
                cached = store.get(task_key)
                if cached is not None:
                    return cached
                state, lease_until = self._claim(task_key, owner)
                if state == "owner":
                    break
                if state == "completed":
                    cached = store.get(task_key)
                    if cached is not None:
                        return cached
                if state not in {"busy"}:
                    break
            if state == "busy":
                # Bounded wait: preserve availability rather than blocking a module forever.
                # Detection itself has a second cross-process single-flight lease.
                self._event_only(task_key, "bounded_duplicate_fallback", {"stage": stage})
                owner = "bounded-fallback-" + owner
        try:
            value = compute()
            store.put(task_key, source_key, stage, value)
            self._finish(task_key, owner, "succeeded")
            return value
        except BaseException as exc:
            self._finish(task_key, owner, "failed", str(exc))
            raise

    def _event_only(self, task_key: str, event: str, detail: dict):
        conn = self._connect()
        try:
            self._event(conn, task_key, event, detail); conn.commit()
        finally:
            conn.close()

    def recover_expired(self) -> int:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT task_key FROM dag_tasks WHERE status='running' AND lease_until<?", (now,)).fetchall()
            conn.execute("UPDATE dag_tasks SET status='pending',lease_owner=NULL,lease_until=NULL,updated_at=? WHERE status='running' AND lease_until<?",
                         (now, now))
            for (key,) in rows:
                self._event(conn, key, "lease_recovered", {})
            conn.commit()
            return len(rows)
        finally:
            conn.close()

    def status(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            counts = {str(status): int(count) for status, count in conn.execute(
                "SELECT status,COUNT(*) FROM dag_tasks GROUP BY status").fetchall()}
            total = int(conn.execute("SELECT COUNT(*) FROM dag_tasks").fetchone()[0])
            edges = int(conn.execute("SELECT COUNT(*) FROM dag_edges").fetchone()[0])
            recent = conn.execute("SELECT task_key,consumer,stage,status,attempts,updated_at,error FROM dag_tasks ORDER BY updated_at DESC LIMIT 10").fetchall()
            with self._maintenance_lock:
                maintenance = {"maintenance_runs": self._maintenance_runs,
                               "writes_since_maintenance": self._writes_since_maintenance,
                               "last_maintenance_seconds": self._last_maintenance_seconds}
            return {"version": ORCHESTRATION_VERSION, "state": "active", "tasks": total,
                    "edges": edges, "status_counts": counts, "maintenance": maintenance,
                    "recent": [{"task_key": r[0], "consumer": r[1], "stage": r[2], "status": r[3],
                                "attempts": r[4], "updated_at": r[5], "error": r[6]} for r in recent]}
        finally:
            conn.close()


_ORCHESTRATOR: SharedDAGOrchestrator | None = None
_ORCHESTRATOR_LOCK = RLock()

def get_shared_orchestrator() -> SharedDAGOrchestrator:
    global _ORCHESTRATOR
    with _ORCHESTRATOR_LOCK:
        if _ORCHESTRATOR is None:
            _ORCHESTRATOR = SharedDAGOrchestrator()
        return _ORCHESTRATOR
