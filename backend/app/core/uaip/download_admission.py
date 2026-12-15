"""Process-wide, priority-aware admission shared by every download entry point.

Legacy queues remain intact. This gate bounds simultaneous network/media transfers,
orders waiting work by event date and PC priority, and ages long-waiting history so
it cannot be starved indefinitely. It does not impose a fixed hourly ceiling.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import threading
import time
from typing import Iterator

from .resources import resource_snapshot, MIN_DOWNLOAD_RAM_GB

_GIB = 1024 ** 3
_cv = threading.Condition()
_active = 0
_waiting = 0
_roles: dict[str, int] = {}
_wait_roles: dict[str, int] = {}
_waiters: list[dict] = []
_ticket = 0
_shutdown = threading.Event()


def _system_paused() -> bool:
    try:
        from ...services.process_control import is_paused
        return bool(is_paused())
    except Exception:
        return False


def _system_stopping() -> bool:
    try:
        from ...services.process_control import is_stopping
        return bool(is_stopping())
    except Exception:
        return False


class DownloadAdmissionStopped(RuntimeError):
    """Raised when a queued download is cancelled or the backend is stopping."""


def capacity() -> int:
    try:
        snapshot = resource_snapshot()
        summary = snapshot.get("summary", {})
        storage = snapshot.get("storage", {})
        free_raw = storage.get("free_bytes")
        ram_raw = summary.get("available_ram_gb")
        cpu_raw = summary.get("cpu_load_percent")
        recommendations = snapshot.get("recommendations", {})
        recommended_raw = recommendations.get("max_concurrent_downloads")
        responsive = str(snapshot.get("performance_profile") or recommendations.get("performance_profile") or
                         os.environ.get("DVP_PERFORMANCE_PROFILE", "balanced")).casefold() == "responsive"
        ram_floor = max(MIN_DOWNLOAD_RAM_GB, 2.5 if responsive else MIN_DOWNLOAD_RAM_GB)
        cpu_ceiling = 85.0 if responsive else 90.0
        if free_raw is not None and int(free_raw) < 10 * _GIB:
            return 0
        if ram_raw is not None and float(ram_raw) < ram_floor:
            return 0
        if cpu_raw is not None and float(cpu_raw) >= cpu_ceiling:
            return 0
        recommended = int(recommended_raw) if recommended_raw is not None else 1
        return max(1, min(2, recommended))
    except Exception:
        # Missing telemetry must not disable downloads; fail conservatively to one.
        return 1


def begin_shutdown() -> None:
    _shutdown.set()
    with _cv:
        _cv.notify_all()


def reset_shutdown() -> None:
    _shutdown.clear()
    with _cv:
        _cv.notify_all()


def _effective_priority(waiter: dict, now: float) -> int:
    # Two points of ageing per 30 seconds; after 15 minutes even history has
    # accumulated enough credit to compete with a newly queued production job.
    age_bonus = min(60, int(max(0.0, now - waiter["queued_at"]) / 15.0))
    return min(160, int(waiter["priority"]) + age_bonus)


def _ordered_waiters(now: float | None = None) -> list[dict]:
    stamp = time.monotonic() if now is None else now
    return sorted(_waiters, key=lambda row: (-_effective_priority(row, stamp), row["ticket"]))


def status() -> dict:
    limit = capacity()
    with _cv:
        now = time.monotonic()
        queue = [{"role": row["role"], "priority": row["priority"],
                  "effective_priority": _effective_priority(row, now),
                  "wait_seconds": round(max(0.0, now-row["queued_at"]), 1)}
                 for row in _ordered_waiters(now)]
        return {"active": _active, "waiting": _waiting, "active_roles": dict(_roles),
                "waiting_roles": dict(_wait_roles), "capacity": limit,
                "queue": queue, "shutting_down": _shutdown.is_set()}


@contextmanager
def slot(*, stop_event=None, role: str = "download", priority: int = 50,
         poll_seconds: float = 1.0) -> Iterator[None]:
    global _active, _waiting, _ticket
    role = str(role or "download")[:64]
    try:
        base_priority = max(0, min(100, int(priority)))
    except (TypeError, ValueError):
        base_priority = 50
    with _cv:
        _ticket += 1
        waiter = {"ticket": _ticket, "priority": base_priority,
                  "queued_at": time.monotonic(), "role": role}
        _waiters.append(waiter)
        _waiting += 1
        _wait_roles[role] = _wait_roles.get(role, 0) + 1
        _cv.notify_all()

    admitted = False
    queued = True
    try:
        while True:
            if _shutdown.is_set() or _system_stopping() or (stop_event is not None and stop_event.is_set()):
                raise DownloadAdmissionStopped("Download dibatalkan saat menunggu slot resource.")
            limit = capacity()
            with _cv:
                if _shutdown.is_set() or _system_stopping() or (stop_event is not None and stop_event.is_set()):
                    raise DownloadAdmissionStopped("Download dibatalkan saat menunggu slot resource.")
                if _system_paused():
                    _cv.wait(max(0.1, min(1.0, float(poll_seconds))))
                    continue
                head = _ordered_waiters()[0] if _waiters else None
                if head is waiter and limit > 0 and _active < limit:
                    _waiters.remove(waiter)
                    _waiting = max(0, _waiting - 1)
                    _wait_roles[role] = max(0, _wait_roles.get(role, 1) - 1)
                    if not _wait_roles[role]:
                        _wait_roles.pop(role, None)
                    _active += 1
                    _roles[role] = _roles.get(role, 0) + 1
                    admitted = True
                    queued = False
                    _cv.notify_all()
                    break
                _cv.wait(max(0.1, min(5.0, float(poll_seconds))))
    finally:
        if queued:
            with _cv:
                if waiter in _waiters:
                    _waiters.remove(waiter)
                _waiting = max(0, _waiting - 1)
                _wait_roles[role] = max(0, _wait_roles.get(role, 1) - 1)
                if not _wait_roles[role]:
                    _wait_roles.pop(role, None)
                _cv.notify_all()

    try:
        yield
    finally:
        if admitted:
            with _cv:
                _active = max(0, _active - 1)
                _roles[role] = max(0, _roles.get(role, 1) - 1)
                if not _roles[role]:
                    _roles.pop(role, None)
                _cv.notify_all()
