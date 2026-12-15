"""Bounded priority-aware DAG scheduler and single-flight job registry."""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, field
from itertools import count
from queue import Full, PriorityQueue
from threading import Condition, RLock, Thread, current_thread
from typing import Any, Callable
import hashlib
import json


class _AdaptiveResourceGate:
    """A dynamically resized admission gate for shared model inference."""

    def __init__(self, resource: str, maximum: int):
        self.resource = str(resource or "cpu").lower()
        self.maximum = max(1, min(3, int(maximum)))
        self._active = 0
        self._condition = Condition(RLock())

    def capacity(self) -> int:
        try:
            from ...core.uaip.resources import resource_snapshot
            rec = (resource_snapshot().get("recommendations") or {})
            if self.resource == "gpu":
                raw_capacity = rec.get("max_gpu_jobs")
                return max(0, min(self.maximum, int(raw_capacity if raw_capacity is not None else 0)))
            raw_capacity = rec.get("max_ai_jobs")
            return max(0, min(self.maximum, int(raw_capacity if raw_capacity is not None else 1)))
        except Exception:
            # If telemetry is unavailable, permit only one safe CPU inference.
            return 1 if self.resource == "cpu" else 0

    def acquire(self, stopping) -> bool:
        while True:
            current_capacity = self.capacity()
            with self._condition:
                if stopping():
                    return False
                if current_capacity > self._active:
                    self._active += 1
                    return True
                self._condition.wait(2.0)

    def release(self) -> None:
        with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify_all()

    def wake(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def status(self) -> dict:
        with self._condition:
            active = self._active
        try:
            from ...core.uaip.resources import resource_snapshot
            snapshot = resource_snapshot()
            recommendations = snapshot.get("recommendations") or {}
            reason = (recommendations.get("gpu_admission_reason") if self.resource == "gpu"
                      else recommendations.get("trimmer_concurrency_reason"))
            telemetry = {
                "cpu_load_percent": (snapshot.get("summary") or {}).get("cpu_load_percent"),
                "available_ram_gb": (snapshot.get("summary") or {}).get("available_ram_gb"),
                "gpu_available": (snapshot.get("gpu") or {}).get("available"),
                "gpu_free_memory_mb": (snapshot.get("gpu") or {}).get("free_memory_mb"),
                "gpu_utilization_percent": (snapshot.get("gpu") or {}).get("utilization_percent"),
            }
        except Exception:
            reason, telemetry = "telemetry_unavailable_safe_fallback", {}
        return {"active": active, "capacity": self.capacity(), "resource": self.resource,
                "admission_reason": reason, "telemetry": telemetry}


@dataclass(frozen=True)
class JobSpec:
    key: str
    task: Callable[..., Any] = field(compare=False, repr=False)
    dependencies: tuple[str, ...] = ()
    priority: int = 50
    resource: str = "cpu"


@dataclass
class JobResult:
    key: str
    status: str
    value: Any = None
    error: str | None = None


class DAGScheduler:
    """Priority-aware worker scheduler with non-blocking dependency release.

    Dependencies are resolved by callbacks, not by occupying worker threads,
    so a one-worker scheduler cannot deadlock while waiting for its prerequisites.
    """
    def __init__(self, max_workers: int = 3, gpu_concurrency: int = 1,
                 max_queue: int = 32):
        self.max_workers = max(1, min(3, int(max_workers)))
        self.max_queue = max(1, min(256, int(max_queue)))
        self._queue: PriorityQueue = PriorityQueue(maxsize=self.max_queue)
        self._lock = RLock()
        self._inflight: dict[str, Future] = {}
        self._sequence = count()
        self._stopping = False
        self._cpu_gate = _AdaptiveResourceGate("cpu", self.max_workers)
        self._gpu_gate = _AdaptiveResourceGate("gpu", max(1, min(2, int(gpu_concurrency))))
        self._threads = [
            Thread(target=self._worker, name=f"dvp-shared-ai-{index+1}", daemon=True)
            for index in range(self.max_workers)
        ]
        for thread in self._threads:
            thread.start()

    @staticmethod
    def make_key(namespace: str, payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(f"{namespace}:{raw}".encode("utf-8")).hexdigest()

    def submit(self, spec: JobSpec, dependency_futures: dict[str, Future] | None = None) -> Future:
        with self._lock:
            existing = self._inflight.get(spec.key)
            if existing is not None:
                return existing
            if self._stopping:
                raise RuntimeError("Shared AI scheduler is shutting down.")
            result_future = Future()
            self._inflight[spec.key] = result_future
        dependencies = dependency_futures or {}
        missing = [key for key in spec.dependencies if key not in dependencies]
        if missing:
            error = RuntimeError("Missing DAG dependencies: " + ", ".join(missing))
            result_future.set_exception(error)
            self._forget(spec.key)
            return result_future
        if not spec.dependencies:
            self._enqueue(spec, {}, result_future)
            return result_future

        state = {"remaining": len(spec.dependencies), "values": {}, "error": None}
        state_lock = RLock()

        def dependency_done(dependency_key: str, future: Future) -> None:
            try:
                value = future.result()
                with state_lock:
                    state["values"][dependency_key] = value
            except BaseException as exc:
                with state_lock:
                    state["error"] = exc
            with state_lock:
                state["remaining"] -= 1
                ready = state["remaining"] == 0
                error = state["error"]
                values = dict(state["values"])
            if ready:
                if error is not None:
                    if not result_future.done():
                        result_future.set_exception(error)
                    self._forget(spec.key)
                else:
                    self._enqueue(spec, values, result_future)

        for dependency_key in spec.dependencies:
            dependencies[dependency_key].add_done_callback(
                lambda future, dep=dependency_key: dependency_done(dep, future)
            )
        return result_future

    def _enqueue(self, spec: JobSpec, resolved: dict[str, Any], future: Future) -> None:
        if future.done():
            return
        priority = max(0, min(100, int(spec.priority)))
        try:
            self._queue.put_nowait((-priority, next(self._sequence), spec, resolved, future))
        except Full:
            if not future.done():
                future.set_exception(RuntimeError(
                    f"Shared AI scheduler queue is full (limit={self.max_queue})."
                ))
            self._forget(spec.key)

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item[2] is None:
                    return
                _priority, _sequence, spec, resolved, future = item
                if future.cancelled():
                    self._forget(spec.key)
                    continue
                gate = self._gpu_gate if str(spec.resource).lower() == "gpu" else self._cpu_gate
                if not gate.acquire(lambda: self._stopping or future.cancelled()):
                    if not future.done():
                        future.cancel()
                    self._forget(spec.key)
                    continue
                try:
                    value = spec.task(resolved)
                    if not future.done():
                        future.set_result(value)
                except BaseException as exc:
                    if not future.done():
                        future.set_exception(exc)
                finally:
                    gate.release()
                    self._forget(spec.key)
            finally:
                self._queue.task_done()

    def run_once(self, key: str, task: Callable[[], Any], *,
                 resource: str = "cpu", priority: int = 90) -> Any:
        # A DAG stage may call a shared service that itself uses run_once.
        # Execute nested work inline on scheduler workers to avoid self-deadlock.
        if current_thread() in self._threads:
            return task()
        future = self.submit(JobSpec(
            key=str(key), task=lambda _deps: task(),
            priority=priority, resource=resource,
        ))
        return future.result()

    def _forget(self, key: str) -> None:
        with self._lock:
            self._inflight.pop(key, None)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"workers": len(self._threads), "queue_depth": self._queue.qsize(),
                    "queue_limit": self.max_queue, "inflight": len(self._inflight),
                    "cpu_gate": self._cpu_gate.status(), "gpu_gate": self._gpu_gate.status(),
                    "stopping": self._stopping}

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            if self._stopping:
                return
            self._stopping = True
        self._cpu_gate.wake()
        self._gpu_gate.wake()
        if wait:
            # Cancel unresolved DAG nodes before joining workers. A node waiting
            # on a dependency owned by another subsystem must not hang shutdown.
            with self._lock:
                pending = list(self._inflight.values())
            for future in pending:
                if not future.done():
                    future.cancel()
            self._queue.join()
        for _ in self._threads:
            self._queue.put((float("inf"), next(self._sequence), None, {}, None))
        if wait:
            for thread in self._threads:
                thread.join()


_SHARED_SCHEDULER: DAGScheduler | None = None
_SHARED_SCHEDULER_LOCK = RLock()


def get_shared_scheduler() -> DAGScheduler:
    global _SHARED_SCHEDULER
    with _SHARED_SCHEDULER_LOCK:
        if _SHARED_SCHEDULER is None:
            import os
            try: workers = int(os.getenv("DVP_SHARED_AI_INFERENCE_WORKERS", "3") or 3)
            except (TypeError, ValueError): workers = 3
            try: queue_limit = int(os.getenv("DVP_SHARED_AI_MAX_QUEUE", "32") or 32)
            except (TypeError, ValueError): queue_limit = 32
            try: gpu_concurrency = int(os.getenv("DVP_SHARED_AI_GPU_CONCURRENCY", "1") or 1)
            except (TypeError, ValueError): gpu_concurrency = 1
            _SHARED_SCHEDULER = DAGScheduler(
                max_workers=max(1, min(3, workers)), max_queue=queue_limit,
                gpu_concurrency=gpu_concurrency,
            )
        return _SHARED_SCHEDULER
