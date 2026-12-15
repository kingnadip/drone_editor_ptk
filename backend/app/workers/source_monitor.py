"""Polling worker for configured public YouTube sources (yt-dlp) and institution REST API."""
from __future__ import annotations
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from ..core.config import paths
from ..api import routes_sources

log = logging.getLogger("app.source_monitor")
_stop = threading.Event()
_thread: threading.Thread | None = None


def _read_state() -> dict:
    p = paths.data / "source_manager" / "monitor_status.json"
    try: return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError): return {"youtube": {}, "institution": {}}


def _write_state(state: dict) -> None:
    folder = paths.data / "source_manager"; folder.mkdir(parents=True, exist_ok=True)
    p = folder / "monitor_status.json"; tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _due(section: dict, interval_minutes: int) -> bool:
    try:
        last = datetime.fromisoformat(section.get("last_attempt_at") or section.get("last_success_at", ""))
        return datetime.now() - last >= timedelta(minutes=interval_minutes)
    except (ValueError, TypeError):
        return True


def _run_once() -> None:
    cfg = routes_sources._config()
    state = _read_state()
    yt = cfg.get("youtube", {})
    # Discovery and authorized media downloads use yt-dlp directly, without
    # credentials. The source-level interval and lock guard avoid
    # overlapping work with the Task Scheduler worker.
    # Handoff and standalone one-shot jobs (including PostgreSQL Strategi) are
    # independent of recurring YouTube source configuration. Always recover
    # them; the previous `if no enabled YouTube sources` guard starved the queue
    # as soon as any recurring source was configured.
    try:
        scheduled = routes_sources._retry_due_report_video_jobs()
        if scheduled:
            log.info("Pemulihan job video satuan: %s dijadwalkan", scheduled)
    except Exception:
        log.exception("Pemulihan job video satuan tertunda")
    if any(x.get("enabled") for x in yt.get("sources", [])):
        block = state.setdefault("youtube_selected_sources", {})
        block["last_attempt_at"] = datetime.now().isoformat(timespec="seconds")
        try:
            result = routes_sources.run_due_youtube_sources()
            block.update({"last_success_at": datetime.now().isoformat(timespec="seconds"),
                          "last_result": {"checked": result.get("checked"), "skipped": result.get("skipped", 0), "errors": result.get("errors", [])},
                          "last_error": "; ".join(x.get("error", "") for x in result.get("errors", [])) or None})
        except Exception as exc:
            block["last_error"] = str(exc)[:1000]
            log.exception("Pemantauan YouTube URL terpilih gagal")
    inst = cfg.get("institution", {})
    if inst.get("enabled") and inst.get("endpoint_url"):
        block = state.setdefault("institution", {})
        if _due(block, int(inst.get("poll_interval_minutes", 60))):
            block["last_attempt_at"] = datetime.now().isoformat(timespec="seconds")
            try:
                result = routes_sources.poll_institution()
                block.update({"last_success_at": datetime.now().isoformat(timespec="seconds"),
                              "last_result": result, "last_error": None})
            except Exception as exc:
                block["last_error"] = str(exc)[:1000]
                log.exception("Polling API instansi gagal")
    _write_state(state)


def _loop() -> None:
    log.info("Source monitor berjalan")
    # Run the first reconciliation immediately after startup; subsequent cycles
    # remain paced to avoid hammering YouTube or institution endpoints.
    while not _stop.is_set():
        try:
            from ..services.process_control import is_paused
            if is_paused():
                _stop.wait(5.0)
                continue
        except Exception:
            pass
        try: _run_once()
        except Exception: log.exception("Source monitor cycle gagal")
        if _stop.wait(60):
            break
    log.info("Source monitor berhenti")


def start() -> None:
    global _thread
    if _thread and _thread.is_alive(): return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="dvp-source-monitor", daemon=True)
    _thread.start()


def stop(wait: bool = True) -> None:
    _stop.set()
    if wait and _thread: _thread.join(timeout=3)
