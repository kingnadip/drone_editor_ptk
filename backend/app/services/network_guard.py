"""Connectivity watchdog that never makes local processing depend on internet.

A small DNS/TCP probe detects external reachability. It records transitions and
queues Telegram notices; it does not restart FastAPI, stop SQLite workers, or
cancel media jobs when the WAN is unavailable.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from ..core.config import paths

_LOCK = threading.RLock()
_STOP = threading.Event()
_THREAD: threading.Thread | None = None
_STATE: dict = {
    "state": "unknown", "online": None, "checked_at": None,
    "npm_registry_online": None, "npm_registry_checked_at": None,
    "last_online_at": None, "last_offline_at": None,
    "consecutive_failures": 0, "last_error": None, "probes": [],
}

# Multiple independent endpoints prevent one blocked domain from being mistaken
# for a complete network outage. No third-party API key or application payload.
_PROBES = (("api.telegram.org", 443), ("www.youtube.com", 443),
           ("www.microsoft.com", 443), ("registry.npmjs.org", 443))


def _probe(host: str, port: int, timeout: float = 2.5) -> tuple[bool, str | None]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, None
    except OSError as exc:
        return False, type(exc).__name__


def probe_once(probe: Callable = _probe) -> dict:
    # Four serial TCP timeouts could occupy the watchdog for ~10 seconds when
    # the WAN is down. Probe concurrently and cap the whole round at 3 seconds.
    collected = {}
    with ThreadPoolExecutor(max_workers=len(_PROBES), thread_name_prefix="dvp-net-probe") as pool:
        futures = {pool.submit(probe, host, port): (host, port) for host, port in _PROBES}
        try:
            for future in as_completed(futures, timeout=3.0):
                host, port = futures[future]
                try:
                    ok, error = future.result()
                except Exception as exc:
                    ok, error = False, type(exc).__name__
                collected[host] = {"host": host, "port": port, "ok": bool(ok), "error": error}
        except TimeoutError:
            pass
    results = [collected.get(host) or {"host": host, "port": port, "ok": False, "error": "ProbeTimeout"}
               for host, port in _PROBES]
    # General WAN state and npm registry reachability are distinct: a reachable
    # Telegram/YouTube endpoint must not trick frontend provisioning into retrying
    # while registry.npmjs.org itself is still unreachable.
    online = any(item["ok"] for item in results if item["host"] != "registry.npmjs.org")
    npm_registry_online = next((bool(item["ok"]) for item in results if item["host"] == "registry.npmjs.org"), None)
    errors = [f"{item['host']}:{item['port']} {item['error']}" for item in results if not item["ok"]]
    now = time.time()
    with _LOCK:
        previous = _STATE.get("online")
        previous_npm_registry = _STATE.get("npm_registry_online")
        _STATE.update({
            "state": "online" if online else "offline", "online": online,
            "npm_registry_online": npm_registry_online,
            "npm_registry_checked_at": now,
            "checked_at": now, "probes": results,
            "last_error": "; ".join(errors)[:500] if errors else None,
            "consecutive_failures": 0 if online else int(_STATE.get("consecutive_failures") or 0) + 1,
        })
        if online:
            _STATE["last_online_at"] = now
        else:
            _STATE["last_offline_at"] = now
        transition = previous is not None and previous != online
        first_offline = previous is None and not online
        npm_registry_transition = (previous_npm_registry is not None and previous_npm_registry != npm_registry_online)
        first_npm_registry_offline = previous_npm_registry is None and npm_registry_online is False
        snapshot = dict(_STATE)
    if transition or first_offline:
        _notify_transition(online, snapshot, initial=first_offline)
    if npm_registry_transition or first_npm_registry_offline:
        _notify_npm_registry_transition(bool(npm_registry_online), snapshot, initial=first_npm_registry_offline)
    _persist(snapshot)
    return snapshot


def _notify_transition(online: bool, state: dict, *, initial: bool = False) -> None:
    try:
        from . import telegram_alerts
        if online:
            telegram_alerts.retry_pending_now()
            body = ("[PEMULIHAN JARINGAN] Koneksi internet kembali tersedia. "
                    "Antrean sumber/unduhan dapat melanjutkan retry; pekerjaan lokal tidak dihentikan selama gangguan.")
            key = "network-restored-" + str(int(state.get("checked_at") or 0) // 60)
        else:
            prefix = "[GANGGUAN JARINGAN AWAL]" if initial else "[GANGGUAN JARINGAN]"
            body = (f"{prefix} Akses internet eksternal tidak terdeteksi pada pemeriksaan terakhir. "
                    "Backend, basis data, antrean lokal, dan analisis file yang sudah tersedia tetap berjalan. "
                    "Pencarian YouTube, unduhan, serta pengiriman Telegram akan mencoba kembali setelah koneksi pulih. "
                    f"Detail probe: {state.get('last_error') or 'semua probe gagal'}")
            key = "network-offline-" + str(int(state.get("last_offline_at") or 0) // 300)
        telegram_alerts.enqueue_message(body, dedupe_key=key)
    except Exception:
        # Connectivity monitoring must never crash the application.
        return


def _notify_npm_registry_transition(online: bool, state: dict, *, initial: bool = False) -> None:
    """Report npm-only outages without confusing them with general WAN status."""
    try:
        from . import telegram_alerts
        checked = int(state.get("npm_registry_checked_at") or state.get("checked_at") or 0)
        if online:
            telegram_alerts.retry_pending_now()
            body = ("[PEMULIHAN REGISTRY NPM] registry.npmjs.org kembali dapat dijangkau. "
                    "Frontend provisioning akan melanjutkan retry otomatis dengan cache persisten.")
            key = "npm-registry-restored-" + str(checked // 60)
        else:
            prefix = "[GANGGUAN REGISTRY NPM AWAL]" if initial else "[GANGGUAN REGISTRY NPM]"
            body = (f"{prefix} registry.npmjs.org tidak dapat dijangkau. Backend dan bundle lama tetap aktif; "
                    "frontend build menunggu probe registry pulih lalu retry dengan exponential backoff. "
                    "Cache npm persisten dipertahankan. Periksa DNS, router/ISP, proxy atau firewall.")
            key = "npm-registry-offline-" + str(checked // 300)
        telegram_alerts.enqueue_message(body, dedupe_key=key)
    except Exception:
        return


def _persist(state: dict) -> None:
    try:
        path = paths.data / "health" / "network-status.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def status() -> dict:
    with _LOCK:
        current = dict(_STATE)
    current["checked_at_iso"] = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(current["checked_at"])) if current.get("checked_at") else None
    current["last_online_at_iso"] = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(current["last_online_at"])) if current.get("last_online_at") else None
    return current


def _loop() -> None:
    interval = max(60, min(600, int(os.environ.get("DVP_NETWORK_PROBE_SECONDS", "180"))))
    while not _STOP.is_set():
        try:
            probe_once()
        except Exception:
            pass
        _STOP.wait(interval)


def start() -> bool:
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return False
    _STOP.clear()
    _THREAD = threading.Thread(target=_loop, name="dvp-network-guard", daemon=True)
    _THREAD.start()
    return True


def stop(wait: bool = True) -> None:
    _STOP.set()
    thread = _THREAD
    if wait and thread and thread.is_alive():
        thread.join(timeout=3)
