"""Low-impact 24/7 SQLite maintenance for the local operational database.

The service never shares a SQLite file across PCs and never runs VACUUM or a
blocking TRUNCATE checkpoint automatically.
"""
from __future__ import annotations
import threading, time, logging
from datetime import datetime, timezone
from pathlib import Path
from . import db

_STOP = threading.Event()
_THREAD = None
_LOCK = threading.RLock()
log = logging.getLogger("database.maintenance")
_STATE = {"state": "stopped", "last_run_at": None, "last_error": None, "wal_bytes": None,
          "checkpoint": None, "quick_check": None, "optimized_at": None}
_LAST_OPTIMIZE_DAY = None

def run_once(*, force_check=False):
    global _LAST_OPTIMIZE_DAY
    now = time.time()
    wal = Path(str(db.paths.database) + '-wal')
    wal_bytes = wal.stat().st_size if wal.is_file() else 0
    result = {"wal_bytes": wal_bytes, "checkpoint": None, "quick_check": None, "optimized": False}
    conn = db.get_conn()
    try:
        # PASSIVE yields to active readers/writers; it does not force a truncation.
        row = conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        result['checkpoint'] = {"busy": int(row[0]), "log_frames": int(row[1]), "checkpointed_frames": int(row[2])} if row else None
        day = datetime.now(timezone.utc).date().isoformat()
        if force_check or _LAST_OPTIMIZE_DAY != day:
            check = conn.execute('PRAGMA quick_check(1)').fetchone()
            result['quick_check'] = str(check[0]) if check else 'unknown'
            conn.execute('PRAGMA optimize')
            _LAST_OPTIMIZE_DAY = day
            result['optimized'] = True
        with _LOCK:
            effective_check = result.get('quick_check') if result.get('quick_check') is not None else _STATE.get('quick_check')
            result['state'] = 'ok' if effective_check in (None, 'ok') else 'degraded'
            _STATE.update({"state": result['state'], "last_run_at": now, "last_error": None,
                           "wal_bytes": wal_bytes, "checkpoint": result['checkpoint'],
                           "quick_check": effective_check,
                           "optimized_at": now if result['optimized'] else _STATE.get('optimized_at')})
        result['at'] = now
        return result
    except Exception as exc:
        with _LOCK: _STATE.update({"state":"degraded","last_run_at":now,"last_error":type(exc).__name__,"wal_bytes":wal_bytes})
        raise
    finally:
        db.close_thread_conn()

def status():
    with _LOCK: return dict(_STATE)

def _loop(interval_seconds):
    failures = 0
    while not _STOP.is_set():
        try:
            with _LOCK:
                force_check = _STATE.get("quick_check") not in (None, "ok")
            result = run_once(force_check=force_check)
            failures = 0 if result.get("state") == "ok" else failures + 1
            delay = max(300, float(interval_seconds)) if failures == 0 else min(300, 30 * (2 ** min(failures, 3)))
        except Exception as exc:
            failures += 1
            delay = min(300, 30 * (2 ** min(failures, 3)))
            log.warning("SQLite maintenance ditunda (%s); retry dalam %s detik", type(exc).__name__, delay)
        _STOP.wait(delay)

def start_worker(interval_seconds=900):
    global _THREAD
    if _THREAD and _THREAD.is_alive(): return False
    _STOP.clear()
    _THREAD=threading.Thread(target=_loop,args=(interval_seconds,),name='dvp-sqlite-maintenance',daemon=True)
    _THREAD.start()
    return True

def stop_worker(wait=True):
    _STOP.set()
    if wait and _THREAD and _THREAD.is_alive(): _THREAD.join(timeout=3)
