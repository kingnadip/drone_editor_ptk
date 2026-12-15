from __future__ import annotations

import json
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

from . import UAIP_VERSION
from . import store
from .resources import MIN_ANALYSIS_RAM_GB

TERMINAL = {"succeeded", "failed", "cancelled", "partially_succeeded"}
ALLOWED_POOLS = {"cpu", "gpu", "io", "training", "render"}
Handler = Callable[[dict[str, Any]], Any]


class WorkflowError(ValueError):
    pass


class GlobalOrchestrator:
    """Persistent local DAG scheduler with pool isolation and resumable state.

    Legacy Rev132.1 queues are deliberately not deleted. Modules can adopt their
    job IDs as source references while new workloads use this common control plane.
    """
    def __init__(self) -> None:
        store.init_db()
        self._handlers: dict[str, Handler] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._executors = {
            # Executors expose a safe upper bound; per-pool dispatch limits are
            # computed dynamically from current RAM, CPU pressure and GPU presence.
            "cpu": ThreadPoolExecutor(max_workers=2, thread_name_prefix="uaip-cpu"),
            "gpu": ThreadPoolExecutor(max_workers=1, thread_name_prefix="uaip-gpu"),
            "io": ThreadPoolExecutor(max_workers=2, thread_name_prefix="uaip-io"),
            "training": ThreadPoolExecutor(max_workers=1, thread_name_prefix="uaip-train"),
            "render": ThreadPoolExecutor(max_workers=1, thread_name_prefix="uaip-render"),
        }
        self._futures: dict[str, Future] = {}
        self._future_pools: dict[str, str] = {}
        self._register_builtins()
        self.recover_interrupted()

    def _register_builtins(self) -> None:
        self.register_handler("uaip.system_diagnostics", lambda payload: diagnostics_snapshot())
        self.register_handler("uaip.artifact_integrity", lambda payload: artifact_integrity(payload))

    def register_handler(self, name: str, handler: Handler) -> None:
        if not name or not callable(handler):
            raise ValueError("Nama handler dan callable wajib diisi.")
        with self._lock:
            self._handlers[name] = handler

    def handlers(self) -> list[str]:
        with self._lock:
            return sorted(self._handlers)

    def create_job(self, workflow_id: str, title: str, tasks: list[dict[str, Any]],
                   payload: dict[str, Any] | None = None, priority: int = 50,
                   source_module: str | None = None, source_job_id: str | None = None) -> dict[str, Any]:
        if not tasks:
            raise WorkflowError("Workflow harus berisi minimal satu task.")
        seen: set[str] = set()
        normalized = []
        for raw in tasks:
            key = str(raw.get("task_key") or raw.get("id") or "").strip()
            if not key or key in seen:
                raise WorkflowError("task_key wajib unik dan tidak boleh kosong.")
            seen.add(key)
            pool = str(raw.get("worker_pool") or "io").lower()
            if pool not in ALLOWED_POOLS:
                raise WorkflowError(f"Worker pool tidak dikenal: {pool}")
            deps = [str(x) for x in raw.get("depends_on", [])]
            normalized.append({
                "task_key": key, "title": str(raw.get("title") or key),
                "handler": str(raw.get("handler") or ""), "worker_pool": pool,
                "depends_on": deps, "payload": raw.get("payload") or {},
                "max_attempts": max(1, min(5, int(raw.get("max_attempts") or 2))),
            })
        for task in normalized:
            missing = set(task["depends_on"]) - seen
            if missing:
                raise WorkflowError(f"Dependency task tidak ditemukan: {', '.join(sorted(missing))}")
            if task["task_key"] in task["depends_on"]:
                raise WorkflowError("Task tidak boleh bergantung kepada dirinya sendiri.")
        _assert_acyclic(normalized)
        job_id = store.new_id("job")
        timestamp = store.now()
        with store.connect() as con:
            con.execute("""INSERT INTO uaip_jobs(job_id,workflow_id,title,status,priority,payload_json,
                created_at,updated_at,source_module,source_job_id,version)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (job_id, workflow_id, title or workflow_id, "queued", int(priority),
                 store.json_dump(payload or {}), timestamp, timestamp, source_module, source_job_id, UAIP_VERSION))
            for task in normalized:
                con.execute("""INSERT INTO uaip_tasks(task_id,job_id,task_key,title,handler,worker_pool,status,
                    depends_json,payload_json,max_attempts,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (store.new_id("task"), job_id, task["task_key"], task["title"], task["handler"],
                     task["worker_pool"], "queued", store.json_dump(task["depends_on"]),
                     store.json_dump(task["payload"]), task["max_attempts"], timestamp, timestamp))
            _event(con, job_id, None, "job_created", f"Workflow {workflow_id} dibuat.", {"task_count": len(normalized)})
        self._wake_event.set()
        return self.get_job(job_id)

    def append_tasks(self, job_id: str, tasks: list[dict[str, Any]]) -> dict[str, Any]:
        """Append tasks to a live job without replacing or restarting completed work.

        New tasks are serialized after the last task by default. Dependencies may
        reference existing task keys or tasks in the appended batch. This is used
        for operator-requested provisioning retries while another provisioning
        batch is already running.
        """
        if not tasks:
            return self.get_job(job_id)
        with self._lock, store.connect() as con:
            job = con.execute("SELECT status,cancel_requested FROM uaip_jobs WHERE job_id=?", (job_id,)).fetchone()
            if not job:
                raise KeyError(job_id)
            if job["status"] in TERMINAL:
                raise WorkflowError("Tidak dapat menambahkan task ke job yang sudah terminal.")
            if job["cancel_requested"]:
                raise WorkflowError("Job sedang dibatalkan; task baru tidak dapat ditambahkan.")

            existing_rows = con.execute("SELECT task_key,status FROM uaip_tasks WHERE job_id=? ORDER BY created_at,rowid", (job_id,)).fetchall()
            existing = {str(row["task_key"]): str(row["status"]) for row in existing_rows}
            last_row = con.execute("SELECT task_key,status FROM uaip_tasks WHERE job_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1", (job_id,)).fetchone()
            last_key = str(last_row["task_key"]) if last_row else None

            normalized: list[dict[str, Any]] = []
            new_keys: set[str] = set()
            for raw in tasks:
                key = str(raw.get("task_key") or raw.get("id") or "").strip()
                if not key or key in existing or key in new_keys:
                    raise WorkflowError("task_key baru wajib unik di dalam job.")
                pool = str(raw.get("worker_pool") or "io").lower()
                if pool not in ALLOWED_POOLS:
                    raise WorkflowError(f"Worker pool tidak dikenal: {pool}")
                deps = [str(x) for x in raw.get("depends_on", [])]
                if not deps and (last_key or normalized):
                    deps = [normalized[-1]["task_key"] if normalized else last_key]
                normalized.append({
                    "task_key": key, "title": str(raw.get("title") or key),
                    "handler": str(raw.get("handler") or ""), "worker_pool": pool,
                    "depends_on": deps, "payload": raw.get("payload") or {},
                    "max_attempts": max(1, min(5, int(raw.get("max_attempts") or 2))),
                })
                new_keys.add(key)
            known = set(existing) | new_keys
            for task in normalized:
                missing = set(task["depends_on"]) - known
                if missing:
                    raise WorkflowError(f"Dependency task tidak ditemukan: {', '.join(sorted(missing))}")
                if task["task_key"] in task["depends_on"]:
                    raise WorkflowError("Task tidak boleh bergantung kepada dirinya sendiri.")
            # Validate the combined DAG, including edges to already persisted tasks.
            graph = {str(row["task_key"]): store.json_load(
                con.execute("SELECT depends_json FROM uaip_tasks WHERE job_id=? AND task_key=?", (job_id, row["task_key"])).fetchone()[0], [])
                for row in existing_rows}
            graph.update({task["task_key"]: task["depends_on"] for task in normalized})
            visiting: set[str] = set(); visited: set[str] = set()
            def visit(node: str) -> None:
                if node in visiting:
                    raise WorkflowError("DAG tidak boleh memiliki dependency cycle.")
                if node in visited:
                    return
                visiting.add(node)
                for dependency in graph.get(node, []):
                    if dependency in graph:
                        visit(dependency)
                visiting.remove(node); visited.add(node)
            for key in graph:
                visit(key)

            ts = store.now()
            for task in normalized:
                con.execute("""INSERT INTO uaip_tasks(task_id,job_id,task_key,title,handler,worker_pool,status,
                    depends_json,payload_json,max_attempts,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (store.new_id("task"), job_id, task["task_key"], task["title"], task["handler"],
                     task["worker_pool"], "queued", store.json_dump(task["depends_on"]),
                     store.json_dump(task["payload"]), task["max_attempts"], ts, ts))
            con.execute("UPDATE uaip_jobs SET status='queued',finished_at=NULL,error=NULL,updated_at=? WHERE job_id=?", (ts, job_id))
            _event(con, job_id, None, "tasks_appended", "Task baru ditambahkan ke workflow yang sedang berjalan.",
                   {"task_keys": [task["task_key"] for task in normalized]})
        self._wake_event.set()
        return self.get_job(job_id)

    def create_diagnostic_job(self) -> dict[str, Any]:
        return self.create_job("system_diagnostics", "UAIP system diagnostics", [
            {"task_key": "diagnostics", "title": "Pemeriksaan runtime, storage, dan worker",
             "handler": "uaip.system_diagnostics", "worker_pool": "io"}
        ])

    def adopt_legacy_job(self, module: str, legacy_job_id: str, title: str, status: str,
                         payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Record a compatibility reference without duplicating legacy job execution."""
        with store.connect() as con:
            row = con.execute("SELECT * FROM uaip_jobs WHERE source_module=? AND source_job_id=?",
                              (module, str(legacy_job_id))).fetchone()
            if row:
                con.execute("UPDATE uaip_jobs SET status=?,updated_at=? WHERE job_id=?",
                            (normalize_external_status(status), store.now(), row["job_id"]))
                job_id = row["job_id"]
            else:
                job_id = store.new_id("job")
                ts = store.now()
                con.execute("""INSERT INTO uaip_jobs(job_id,workflow_id,title,status,payload_json,created_at,
                    updated_at,source_module,source_job_id) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (job_id, f"legacy.{module}", title, normalize_external_status(status),
                     store.json_dump(payload or {}), ts, ts, module, str(legacy_job_id)))
                _event(con, job_id, None, "legacy_job_linked", "Job Rev132.1 ditautkan ke Global Job Registry.",
                       {"module": module, "legacy_job_id": str(legacy_job_id)})
        if normalize_external_status(status) == "queued":
            self._wake_event.set()
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict[str, Any]:
        with store.connect() as con:
            row = con.execute("SELECT * FROM uaip_jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            tasks = con.execute("SELECT * FROM uaip_tasks WHERE job_id=? ORDER BY created_at,task_key", (job_id,)).fetchall()
            events = con.execute("SELECT * FROM uaip_job_events WHERE job_id=? ORDER BY event_id DESC LIMIT 80", (job_id,)).fetchall()
        return _job_payload(row, tasks, events)

    def list_jobs(self, limit: int = 100, status: str | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(500, int(limit)))
        with store.connect() as con:
            if status:
                rows = con.execute("SELECT job_id FROM uaip_jobs WHERE status=? ORDER BY created_at DESC LIMIT ?",
                                   (status, limit)).fetchall()
            else:
                rows = con.execute("SELECT job_id FROM uaip_jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            try: result.append(self.get_job(row["job_id"]))
            except KeyError: pass
        return result

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with store.connect() as con:
            row = con.execute("SELECT status FROM uaip_jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row: raise KeyError(job_id)
            if row["status"] in TERMINAL: return self.get_job(job_id)
            con.execute("UPDATE uaip_jobs SET cancel_requested=1,status='cancelling',updated_at=? WHERE job_id=?",
                        (store.now(), job_id))
            con.execute("UPDATE uaip_tasks SET status='cancelled',updated_at=?,finished_at=? WHERE job_id=? AND status IN ('queued','retry_pending')",
                        (store.now(), store.now(), job_id))
            _event(con, job_id, None, "cancel_requested", "Pembatalan diminta oleh operator.", {})
        self._wake_event.set()
        return self.get_job(job_id)

    def retry_job(self, job_id: str) -> dict[str, Any]:
        with store.connect() as con:
            row = con.execute("SELECT status FROM uaip_jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row: raise KeyError(job_id)
            if row["status"] not in {"failed", "cancelled", "partially_succeeded"}:
                raise WorkflowError("Hanya job gagal, dibatalkan, atau partially_succeeded yang dapat di-retry.")
            con.execute("UPDATE uaip_tasks SET status='queued',error=NULL,result_json=NULL,attempt=0,started_at=NULL,finished_at=NULL,updated_at=? WHERE job_id=? AND status IN ('failed','cancelled','retry_pending')",
                        (store.now(), job_id))
            con.execute("UPDATE uaip_jobs SET status='queued',error=NULL,result_json=NULL,cancel_requested=0,finished_at=NULL,updated_at=? WHERE job_id=?",
                        (store.now(), job_id))
            _event(con, job_id, None, "retry_requested", "Job diantrekan ulang oleh operator.", {})
        self._wake_event.set()
        return self.get_job(job_id)

    def recover_interrupted(self) -> int:
        with store.connect() as con:
            now = store.now()
            rows = con.execute("SELECT job_id,cancel_requested,status FROM uaip_jobs WHERE status IN ('running','preparing','validating','committing','cancelling')").fetchall()
            for row in rows:
                jid = row["job_id"]
                if row["cancel_requested"] or row["status"] == "cancelling":
                    con.execute("UPDATE uaip_tasks SET status='cancelled',updated_at=?,finished_at=? WHERE job_id=? AND status IN ('running','queued','retry_pending')", (now, now, jid))
                    con.execute("UPDATE uaip_jobs SET status='cancelled',updated_at=?,finished_at=? WHERE job_id=?", (now, now, jid))
                    _event(con, jid, None, "cancel_recovered", "Pembatalan pengguna dipertahankan setelah restart.", {})
                    continue
                con.execute("UPDATE uaip_tasks SET status='retry_pending',updated_at=?,error=COALESCE(error,'Recovered after application restart') WHERE job_id=? AND status='running'",
                            (now, jid))
                con.execute("UPDATE uaip_jobs SET status='queued',updated_at=?,cancel_requested=0 WHERE job_id=?",
                            (now, jid))
                _event(con, jid, None, "job_recovered", "Job dipulihkan setelah aplikasi restart.", {})
            if rows:
                self._wake_event.set()
            return len(rows)

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive(): return
            self._stop.clear()
            self._wake_event.set()
            self._thread = threading.Thread(target=self._loop, name="uaip-global-orchestrator", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake_event.set()
        with self._lock:
            thread = self._thread
        if thread and thread.is_alive(): thread.join(timeout=3)
        for executor in self._executors.values():
            executor.shutdown(wait=False, cancel_futures=False)

    def _loop(self) -> None:
        # Event-driven dispatch starts newly created jobs and dependent tasks as
        # soon as their predecessor completes. A one-second fallback still
        # reconciles jobs recovered from disk or external legacy queues.
        while not self._stop.is_set():
            self._wake_event.wait(timeout=1.0)
            self._wake_event.clear()
            if self._stop.is_set():
                break
            try:
                self._refresh_job_states()
                self._dispatch_ready()
            except Exception:
                # A scheduler exception must never terminate the API process.
                time.sleep(1.0)

    def _refresh_job_states(self) -> None:
        with store.connect() as con:
            rows = con.execute("SELECT job_id,cancel_requested,workflow_id,status,started_at FROM uaip_jobs WHERE status NOT IN ('succeeded','failed','cancelled','partially_succeeded')").fetchall()
            for job in rows:
                if job["cancel_requested"]:
                    con.execute("UPDATE uaip_tasks SET status='cancelled',updated_at=?,finished_at=COALESCE(finished_at,?) WHERE job_id=? AND status IN ('queued','retry_pending')",
                                (store.now(), store.now(), job["job_id"]))
                tasks = con.execute("SELECT status,result_json FROM uaip_tasks WHERE job_id=?", (job["job_id"],)).fetchall()
                states = [x["status"] for x in tasks]
                if not states: continue
                ts = store.now()
                if all(x in TERMINAL for x in states):
                    if job["cancel_requested"]:
                        final = "partially_succeeded" if "succeeded" in states else "cancelled"
                    elif all(x == "succeeded" for x in states):
                        final = "succeeded"
                        if job["workflow_id"] == "uaip_first_run_provisioning":
                            outcomes = [(store.json_load(t["result_json"], {}) or {}).get("state") for t in tasks]
                            if any(state != "ready" for state in outcomes):
                                final = "partially_succeeded" if "ready" in outcomes or any(state not in {"failed",None} for state in outcomes) else "failed"
                    else:
                        final = "partially_succeeded" if "succeeded" in states else "failed"
                    con.execute("UPDATE uaip_jobs SET status=?,updated_at=?,finished_at=? WHERE job_id=?", (final, ts, ts, job["job_id"]))
                    _event(con, job["job_id"], None, "job_" + final, "Workflow berakhir dengan status " + final + ".", {})
                elif job["cancel_requested"]:
                    if job["status"] != "cancelling":
                        con.execute("UPDATE uaip_jobs SET status='cancelling',updated_at=? WHERE job_id=?", (ts, job["job_id"]))
                elif "running" in states:
                    if job["status"] != "running" or job["started_at"] is None:
                        con.execute("UPDATE uaip_jobs SET status='running',started_at=COALESCE(started_at,?),updated_at=? WHERE job_id=?", (ts, ts, job["job_id"]))

    def _dispatch_ready(self) -> None:
        try:
            from ...services.process_control import is_paused
            if is_paused():
                return
        except Exception:
            pass
        active_per_pool: dict[str, int] = {k: 0 for k in self._executors}
        active_ids: set[str] = set()
        with self._lock:
            for task_id, future in list(self._futures.items()):
                if future.done():
                    self._futures.pop(task_id, None)
                    self._future_pools.pop(task_id, None)
                else:
                    active_ids.add(task_id)
                    pool_name = self._future_pools.get(task_id)
                    if pool_name in active_per_pool:
                        active_per_pool[pool_name] += 1
        with store.connect() as con:
            candidates = con.execute("""SELECT t.*,j.cancel_requested,j.status job_status,j.payload_json job_payload
                FROM uaip_tasks t JOIN uaip_jobs j ON j.job_id=t.job_id
                WHERE t.status IN ('queued','retry_pending') AND j.cancel_requested=0
                ORDER BY j.priority ASC,j.created_at ASC,t.created_at ASC LIMIT 100""").fetchall()
            for row in candidates:
                if row["task_id"] in active_ids: continue
                if row["handler"] not in self._handlers: continue  # registered adapter required
                deps = store.json_load(row["depends_json"], [])
                if deps:
                    dep_rows = con.execute(f"SELECT task_key,status FROM uaip_tasks WHERE job_id=? AND task_key IN ({','.join('?' for _ in deps)})",
                                           (row["job_id"], *deps)).fetchall()
                    dep_status = {x["task_key"]: x["status"] for x in dep_rows}
                    if any(dep_status.get(dep) in {"failed", "cancelled"} for dep in deps):
                        con.execute("UPDATE uaip_tasks SET status='failed',error='Dependency task gagal atau dibatalkan',updated_at=?,finished_at=? WHERE task_id=?",
                                    (store.now(), store.now(), row["task_id"]))
                        continue
                    if not all(dep_status.get(dep) == "succeeded" for dep in deps): continue
                pool = row["worker_pool"]
                if row['handler']=='uaip.provision_item' and con.execute("SELECT 1 FROM uaip_tasks WHERE handler='uaip.provision_item' AND status='running' LIMIT 1").fetchone(): continue
                if active_per_pool[pool] >= _pool_limit(pool): continue
                active_per_pool[pool] += 1
                con.execute("UPDATE uaip_tasks SET status='running',attempt=attempt+1,started_at=COALESCE(started_at,?),updated_at=? WHERE task_id=?",
                            (store.now(), store.now(), row["task_id"]))
                _event(con, row["job_id"], row["task_id"], "task_started", row["title"], {"worker_pool": pool})
                payload = store.json_load(row["payload_json"], {})
                job_payload = store.json_load(row["job_payload"], {})
                future = self._executors[pool].submit(self._run_handler, row["task_id"], row["job_id"], row["handler"],
                                                     {**job_payload, **payload, "job_id": row["job_id"], "task_key": row["task_key"]})
                with self._lock:
                    self._futures[row["task_id"]] = future
                    self._future_pools[row["task_id"]] = pool

    def _run_handler(self, task_id: str, job_id: str, handler_name: str, payload: dict[str, Any]) -> None:
        try:
            result = self._handlers[handler_name](payload)
            with store.connect() as con:
                ts = store.now()
                con.execute("UPDATE uaip_tasks SET status='succeeded',result_json=?,error=NULL,updated_at=?,finished_at=? WHERE task_id=?",
                            (store.json_dump(result), ts, ts, task_id))
                _event(con, job_id, task_id, "task_succeeded", "Task berhasil diselesaikan.", {"result": result if isinstance(result, dict) else {"value": str(result)[:500]}})
        except Exception as exc:  # noqa: BLE001
            with store.connect() as con:
                row = con.execute("SELECT t.attempt,t.max_attempts,j.cancel_requested FROM uaip_tasks t JOIN uaip_jobs j ON j.job_id=t.job_id WHERE t.task_id=?", (task_id,)).fetchone()
                retry = bool(row and row["attempt"] < row["max_attempts"] and not row["cancel_requested"])
                status = "retry_pending" if retry else "failed"
                ts = store.now()
                con.execute("UPDATE uaip_tasks SET status=?,error=?,updated_at=?,finished_at=? WHERE task_id=?",
                            (status, f"{type(exc).__name__}: {exc}"[:1500], ts, None if retry else ts, task_id))
                _event(con, job_id, task_id, "task_retry" if retry else "task_failed", str(exc)[:500], {"attempt": row["attempt"] if row else None})
        finally:
            self._wake_event.set()


def _pool_limit(pool: str) -> int:
    """Adaptive concurrency for a local workstation; never assumes CUDA exists."""
    try:
        from .resources import resource_snapshot
        snapshot = resource_snapshot()
        rec = snapshot.get("recommendations") or {}
        gpu = snapshot.get("gpu") or {}
        summary = snapshot.get("summary") or {}
        available_ram = float(summary.get("available_ram_gb") or 0)
        cpu_load = float(summary.get("cpu_load_percent") or 0)
        if pool == "gpu":
            return 1 if gpu.get("available") else 0
        if pool == "cpu":
            if available_ram < MIN_ANALYSIS_RAM_GB or cpu_load >= 90: return 0
            configured = int(rec.get("max_cpu_workers") or 1)
            return max(1, min(2, configured, 1 if available_ram < 5.5 or cpu_load >= 75 else 2))
        if pool == "io":
            return max(1, min(2, int(rec.get("max_io_workers") or 1)))
        if pool == "training":
            return 1 if (available_ram >= 8.0 and cpu_load < 45.0
                         and bool(snapshot.get("resource_state", {}).get("training_allowed"))) else 0
        if pool == "render":
            return 1 if available_ram >= 3.0 and cpu_load < 85 else 0
    except Exception:
        # Conservative fallback: do not spawn parallel heavy work when telemetry fails.
        return {"cpu": 1, "gpu": 0, "io": 1, "training": 0, "render": 1}.get(pool, 1)
    return 1


def _assert_acyclic(tasks: list[dict[str, Any]]) -> None:
    deps = {x["task_key"]: x["depends_on"] for x in tasks}
    visiting: set[str] = set(); visited: set[str] = set()
    def visit(node: str) -> None:
        if node in visiting: raise WorkflowError("DAG tidak boleh memiliki dependency cycle.")
        if node in visited: return
        visiting.add(node)
        for dep in deps[node]: visit(dep)
        visiting.remove(node); visited.add(node)
    for key in deps: visit(key)


def _event(con, job_id: str, task_id: str | None, event_type: str, message: str, detail: dict) -> None:
    con.execute("INSERT INTO uaip_job_events(job_id,task_id,event_type,message,detail_json,created_at) VALUES(?,?,?,?,?,?)",
                (job_id, task_id, event_type, message[:1000], store.json_dump(detail), store.now()))


def _job_payload(row, tasks, events) -> dict[str, Any]:
    return {"job_id": row["job_id"], "workflow_id": row["workflow_id"], "title": row["title"],
            "status": row["status"], "priority": row["priority"], "payload": store.json_load(row["payload_json"]),
            "result": store.json_load(row["result_json"], None), "error": row["error"],
            "created_at": row["created_at"], "updated_at": row["updated_at"], "started_at": row["started_at"],
            "finished_at": row["finished_at"], "cancel_requested": bool(row["cancel_requested"]),
            "source_module": row["source_module"], "source_job_id": row["source_job_id"],
            "tasks": [{"task_id": t["task_id"], "task_key": t["task_key"], "title": t["title"],
                       "handler": t["handler"], "worker_pool": t["worker_pool"], "status": t["status"],
                       "depends_on": store.json_load(t["depends_json"], []),
                       "payload": store.json_load(t["payload_json"]), "result": store.json_load(t["result_json"], None),
                       "error": t["error"], "attempt": t["attempt"], "max_attempts": t["max_attempts"]} for t in tasks],
            "events": [{"event_id": e["event_id"], "task_id": e["task_id"], "type": e["event_type"],
                        "message": e["message"], "detail": store.json_load(e["detail_json"]), "created_at": e["created_at"]}
                       for e in events]}


def normalize_external_status(value: str) -> str:
    value = str(value or "unknown").lower()
    mapping = {"waiting": "queued", "pending": "queued", "analyzing": "running", "processing": "running",
               "completed": "succeeded", "done": "succeeded", "success": "succeeded", "error": "failed"}
    return mapping.get(value, value if value in {"queued", "running", "succeeded", "failed", "cancelled", "partially_succeeded"} else "queued")


def diagnostics_snapshot() -> dict[str, Any]:
    from .resources import resource_snapshot
    from .models import list_models
    from .datasets import list_datasets
    return {"resources": resource_snapshot(), "model_count": len(list_models()),
            "dataset_count": len(list_datasets()), "control_plane_db": str(store.db_path()), "checked_at": store.now()}


def artifact_integrity(payload: dict[str, Any]) -> dict[str, Any]:
    from .artifacts import verify_artifacts
    return verify_artifacts(limit=int(payload.get("limit", 500)))


_orchestrator: GlobalOrchestrator | None = None
_orchestrator_lock = threading.Lock()


def get_orchestrator() -> GlobalOrchestrator:
    global _orchestrator
    with _orchestrator_lock:
        if _orchestrator is None:
            _orchestrator = GlobalOrchestrator()
        return _orchestrator
