"""Windows power request for unattended local processing.

The backend renews SYSTEM_REQUIRED while it is alive, allowing the display to
turn off, applications to be switched/minimized, and Windows to lock while
preventing automatic idle sleep. The managed supervisor and passwordless
InteractiveToken Task Scheduler task recover after user logon and system resume.
An explicit Sleep/Hibernate, logoff, shutdown, or power loss still suspends/stops
execution; no local process can guarantee work while the machine is powered off.
Manual Sleep/Hibernate resumes through the Windows resume event. There is no
periodic WakeToRun timer, avoiding repeated wakeups and battery drain.
"""
from __future__ import annotations

import ctypes
import os
import threading
import logging
from ctypes import wintypes
from datetime import datetime, timezone

log = logging.getLogger("dvp.power")
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_thread_execution_state(flags: int) -> bool:
    """Call the Win32 API with an unsigned DWORD signature (0x80000000 is valid)."""
    if os.name != "nt":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    call = kernel32.SetThreadExecutionState
    call.argtypes = [wintypes.DWORD]
    call.restype = wintypes.DWORD
    result = call(wintypes.DWORD(int(flags) & 0xFFFFFFFF))
    return bool(result)


class SystemAwakeGuard:
    def __init__(self):
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._active = False
        self._last_error: str | None = None
        self._last_success_at: str | None = None
        self._last_attempt_at: str | None = None
        self._reason = "not_started"

    def start(self):
        if os.name != "nt":
            self._reason = "non_windows"
            return {"enabled": False, "reason": self._reason}
        if os.environ.get("DVP_ALLOW_SYSTEM_SLEEP", "0").strip().lower() in {"1", "true", "yes"}:
            self._reason = "disabled_by_DVP_ALLOW_SYSTEM_SLEEP"
            return {"enabled": False, "reason": self._reason}
        with self._lock:
            if self._thread and self._thread.is_alive():
                return {"enabled": True, "already_running": True, **self.status()}
            self._stop.clear()
            ready = threading.Event()

            def run():
                first_attempt = True
                try:
                    while not self._stop.is_set():
                        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        with self._lock:
                            self._last_attempt_at = stamp
                        try:
                            ok = _set_thread_execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
                            if not ok:
                                error = ctypes.get_last_error() if os.name == "nt" else 0
                                with self._lock:
                                    self._active = False
                                    self._last_error = f"SetThreadExecutionState returned 0 (WinError {error})"
                                    self._reason = "system_required_failed"
                                if first_attempt:
                                    log.error("Power request SYSTEM_REQUIRED gagal: %s", self._last_error)
                            else:
                                with self._lock:
                                    self._active = True
                                    self._last_error = None
                                    self._last_success_at = stamp
                                    self._reason = "system_required_active"
                                if first_attempt:
                                    log.info("Power request SYSTEM_REQUIRED aktif; layar boleh mati dan lock screen diizinkan")
                        except Exception as exc:  # noqa: BLE001
                            with self._lock:
                                self._active = False
                                self._last_error = f"{type(exc).__name__}: {str(exc)[:300]}"
                                self._reason = "system_required_failed"
                            if first_attempt:
                                log.exception("Power request Windows tidak dapat dijalankan")
                        finally:
                            if first_attempt:
                                ready.set()
                                first_attempt = False
                        self._stop.wait(20)
                finally:
                    try:
                        _set_thread_execution_state(ES_CONTINUOUS)
                    except Exception:
                        pass
                    with self._lock:
                        self._active = False
                    log.info("Power request SYSTEM_REQUIRED dilepas")

            self._thread = threading.Thread(target=run, name="dvp-system-awake-guard", daemon=True)
            self._thread.start()
        ready.wait(2.5)
        status = self.status()
        return {
            "enabled": bool(status.get("active")),
            "display_required": False,
            "lock_screen_allowed": True,
            "automatic_idle_sleep_blocked": bool(status.get("active")),
            **status,
        }

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=3)
        with self._lock:
            if thread and not thread.is_alive():
                self._thread = None
        return {"stopped": True, **self.status()}

    def status(self):
        with self._lock:
            running = bool(self._thread and self._thread.is_alive())
            attempt_at = self._last_attempt_at
            success_at = self._last_success_at
            now = datetime.now(timezone.utc).timestamp()
            def age_of(value):
                try:
                    stamp = datetime.fromisoformat(str(value)).timestamp()
                    return round(max(0.0, now - stamp), 1)
                except (TypeError, ValueError, OverflowError):
                    return None
            return {
                "enabled": bool(self._active),
                "thread_running": running,
                "active": bool(self._active),
                "reason": self._reason,
                "last_attempt_at": attempt_at,
                "last_attempt_age_seconds": age_of(attempt_at),
                "last_success_at": success_at,
                "last_success_age_seconds": age_of(success_at),
                "last_error": self._last_error,
                "display_required": False,
                "lock_screen_allowed": True,
                "automatic_idle_sleep_blocked": bool(self._active),
                "manual_sleep_blocked": False,
                "shutdown_blocked": False,
            }


guard = SystemAwakeGuard()
