"""Operator-controlled global pause/resume/stop for DVP-managed workloads.

The API/control plane, telemetry, SQLite maintenance and power guard remain alive
while paused. Compute/ingestion queues are held at their shared admission gates.
STOP is intentionally different: it writes the launcher's durable stop marker so
the managed supervisor shuts down the backend and its owned process tree without
removing projects, media, databases, outputs, logs or model caches.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.atomic_io import atomic_write_bytes, atomic_write_json
from ..core.config import ROOT_DIR, paths

_LOCK = threading.RLock()
_SCHEMA = 1
_STATE_CACHE: tuple[tuple[str, int, int, int], dict[str, Any]] | None = None


def _state_path() -> Path:
    return paths.data / "maintenance" / "system-process-control.json"


def _stop_path() -> Path:
    # This is the same persistent marker polled by scripts/ops/startup.py and
    # managed_startup_host.ps1. Keep the exact filename/contract in sync.
    return paths.logs / "stop.request"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_state() -> dict[str, Any]:
    global _STATE_CACHE
    path = _state_path()
    try:
        stat = path.stat()
        signature = (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)
        with _LOCK:
            if _STATE_CACHE and _STATE_CACHE[0] == signature:
                return dict(_STATE_CACHE[1])
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and payload.get("schema") == _SCHEMA:
                _STATE_CACHE = (signature, payload)
                return dict(payload)
    except (OSError, ValueError, TypeError):
        pass
    return {
        "schema": _SCHEMA,
        "state": "running",
        "action": "startup_default",
        "updated_at": _now(),
        "paused_at": None,
        "operator_requested": False,
    }


def _write_state(state: str, *, action: str, operator_requested: bool = True,
                 extra: dict[str, Any] | None = None) -> dict[str, Any]:
    with _LOCK:
        current = _read_state()
        now = _now()
        payload = {
            **current,
            "schema": _SCHEMA,
            "state": state,
            "action": action,
            "updated_at": now,
            "operator_requested": bool(operator_requested),
        }
        if state == "paused":
            payload["paused_at"] = current.get("paused_at") or now
        elif state == "running":
            payload["paused_at"] = None
            payload["resumed_at"] = now
        elif state == "stopping":
            payload["stop_requested_at"] = now
        if extra:
            payload.update(extra)
        atomic_write_json(_state_path(), payload)
        return payload


def status() -> dict[str, Any]:
    state = _read_state()
    stop_requested = _stop_path().exists()
    if stop_requested:
        state = {**state, "state": "stopping", "action": "operator_stop_marker"}
    return {
        "schema": _SCHEMA,
        "state": state.get("state", "running"),
        "action": state.get("action"),
        "updated_at": state.get("updated_at"),
        "paused_at": state.get("paused_at"),
        "resumed_at": state.get("resumed_at"),
        "stop_requested_at": state.get("stop_requested_at"),
        "operator_requested": bool(state.get("operator_requested", False)),
        "stop_marker_present": stop_requested,
        "pause_scope": [
            "Trimmer analysis and dispatch",
            "AI Analysis and visual-evidence queues",
            "duplicate scan and monitoring recognition queues",
            "Downloader and media ingestion",
            "Trimmer export and Video Compiler rendering",
            "UAIP model/framework provisioning",
            "PostgreSQL Strategy synchronization and source admission",
            "Daily Monitoring auto-render and hourly production scheduling",
            "Editorial auto-plan, media enrichment and automatic render admission",
        ],
        "control_plane_remains_active": True,
        "pause_semantics": "New work is held at admission gates; active work pauses at supported progress/checkpoint callbacks. Non-interruptible steps may finish before the queue is fully idle.",
        "stop_semantics": "Stops the DVP-managed backend/supervisor process tree. Persistent data and completed outputs are retained; interrupted durable jobs are recovered by startup policy.",
    }


def is_paused() -> bool:
    if _stop_path().exists():
        return False
    return _read_state().get("state") == "paused"


def is_stopping() -> bool:
    return _stop_path().exists() or _read_state().get("state") == "stopping"


def wait_if_resumed(stop_event=None, poll_seconds: float = 0.5) -> bool:
    """Cooperative checkpoint for active worker callbacks.

    Returns False when a worker-local cancel or global STOP is requested. Pause
    never mutates the job's durable status or cancellation flag.
    """
    interval = max(0.1, min(2.0, float(poll_seconds)))
    while is_paused():
        if stop_event is not None and callable(getattr(stop_event, "is_set", None)) and stop_event.is_set():
            return False
        if is_stopping():
            return False
        import time
        time.sleep(interval)
    if stop_event is not None and callable(getattr(stop_event, "is_set", None)) and stop_event.is_set():
        return False
    return not is_stopping()


def pause_all() -> dict[str, Any]:
    if is_stopping():
        return status()
    _write_state("paused", action="operator_pause_all")
    return status()


def resume_all() -> dict[str, Any]:
    if is_stopping():
        raise RuntimeError("STOP sudah diminta. Jalankan start.bat secara manual untuk memulai aplikasi kembali.")
    _write_state("running", action="operator_resume_all")
    media_reconciliation_woken = False
    try:
        from .media_library_service import start_reconciliation_worker, wake_reconciliation_worker
        media_reconciliation_woken = bool(wake_reconciliation_worker())
        if not media_reconciliation_woken:
            start_reconciliation_worker(None, batch_size=50)
            media_reconciliation_woken = True
    except Exception:
        pass
    result = status()
    result["media_reconciliation_woken"] = media_reconciliation_woken
    return result


def reconcile_startup() -> dict[str, Any]:
    """Clear a stale stopping state only after an explicit launcher START removed STOP."""
    if _stop_path().exists():
        return status()
    current = _read_state()
    if current.get("state") in {"stopping", "stopped"}:
        _write_state("running", action="startup_after_explicit_start", operator_requested=False)
    return status()


def _launch_windows_stop_helper() -> dict[str, Any]:
    if os.name != "nt":
        return {"started": False, "reason": "managed_windows_supervisor_not_available"}
    script = ROOT_DIR / "scripts" / "ops" / "stop_24_7.ps1"
    if not script.is_file():
        return {"started": False, "reason": "stop_script_missing"}
    system_root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    powershell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    executable = str(powershell) if powershell.is_file() else "powershell.exe"
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen(
            [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(script), "-Detach"],
            cwd=str(ROOT_DIR), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True,
        )
        return {"started": True, "pid": int(proc.pid)}
    except (OSError, subprocess.SubprocessError) as exc:
        # The stop marker is already durable and is independently observed by
        # the supervisor. Failure to disable a Task Scheduler entry must not
        # reject the operator's STOP request.
        return {"started": False, "reason": f"{type(exc).__name__}: {str(exc)[:240]}"}


def stop_all() -> dict[str, Any]:
    """Accept STOP immediately; never reject it because jobs/revisions are active."""
    now = _now()
    marker = f"USER_STOP {now} source=operations_ui\n".encode("utf-8")
    marker_written = False
    marker_error = None
    try:
        atomic_write_bytes(_stop_path(), marker)
        marker_written = True
    except Exception as exc:  # noqa: BLE001
        marker_error = f"{type(exc).__name__}: {str(exc)[:240]}"

    # Start the independent launcher helper even if the Python state mirror is
    # read-only. The stop marker/helper, not the dashboard state JSON, controls
    # the managed supervisor.
    helper = _launch_windows_stop_helper()
    state_persisted = True
    state_error = None
    try:
        _write_state("stopping", action="operator_stop_all", extra={"stop_requested_at": now})
    except Exception as exc:  # noqa: BLE001
        state_persisted = False
        state_error = f"{type(exc).__name__}: {str(exc)[:240]}"

    accepted = marker_written or bool(helper.get("started"))
    if not accepted:
        raise RuntimeError("STOP belum dapat diteruskan: marker launcher tidak dapat ditulis dan helper supervisor tidak berhasil dijalankan. " + str(marker_error or helper.get("reason") or "unknown error"))
    current = status()
    current.update({
        "state": "stopping",
        "accepted": True,
        "message": "Permintaan STOP diterima. Supervisor sedang menghentikan proses DVP yang dikelola.",
        "stop_helper": helper,
        "stop_marker_written": marker_written,
        "state_persisted": state_persisted,
        "data_retained": True,
    })
    if marker_error:
        current["marker_warning"] = marker_error
    if state_error:
        current["state_warning"] = state_error
    return current
