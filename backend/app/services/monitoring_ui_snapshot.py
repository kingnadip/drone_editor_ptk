"""Bounded, non-blocking UI projection with an independent backend refresh loop."""
from __future__ import annotations
import threading
import time
import json
from pathlib import Path
from collections import OrderedDict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from .monitoring_dashboard import dashboard
from ..database import db
from ..core.config import paths
from ..core.calendar_bounds import validate_calendar_date

_LOCK = threading.RLock()
_CACHE = OrderedDict()
_INFLIGHT: set[str] = set()
_DIRTY: set[str] = set()
_DIRTY_REVISION={}
_JSON_ACTIVITY_LOCK=threading.RLock()
_JSON_ACTIVITY_CACHE={}
_FAILURES = {}
_TTL = 30.0
_MAX_ENTRIES = 8
_MAX_INFLIGHT = 2
_AUTO_REFRESH_INTERVAL = 15.0
_AUTO_REFRESH_STOP = threading.Event()
_AUTO_REFRESH_THREAD: threading.Thread | None = None
_LAST_AUTO_REFRESH_AT: float | None = None
_LAST_AUTO_REFRESH_ERROR: str | None = None


def _refresh(day):
    with _LOCK:
        starting_revision=int(_DIRTY_REVISION.get(day,0))
    try:
        payload = dashboard(day)
        with _LOCK:
            _CACHE[day] = (time.monotonic(), payload)
            _CACHE.move_to_end(day)
            while len(_CACHE) > _MAX_ENTRIES:
                _CACHE.popitem(last=False)
            _FAILURES.pop(day, None)
            if int(_DIRTY_REVISION.get(day,0))==starting_revision:
                _DIRTY.discard(day)
    except Exception as exc:
        with _LOCK:
            _FAILURES[day] = (time.monotonic(), type(exc).__name__)
            while len(_FAILURES) > _MAX_ENTRIES:
                _FAILURES.pop(next(iter(_FAILURES)))
    finally:
        try:
            db.close_thread_conn()
        except Exception:
            pass
        with _LOCK:
            _INFLIGHT.discard(day)


def _json_activity_dates(path: Path) -> set[str]:
    """Cache report/source JSON date inventory by mtime; bounded to 64 MiB."""
    try:
        stat=path.stat()
        signature=(int(stat.st_mtime_ns),int(stat.st_size))
    except OSError:
        return set()
    with _JSON_ACTIVITY_LOCK:
        cached=_JSON_ACTIVITY_CACHE.get(str(path))
        if cached and cached[0]==signature:
            return set(cached[1])
    if signature[1]>64*1024*1024:
        dates={'*'}
        with _JSON_ACTIVITY_LOCK:_JSON_ACTIVITY_CACHE[str(path)]=(signature,set(dates))
        return dates
    try:
        payload=json.loads(path.read_text(encoding='utf-8'))
    except (OSError,ValueError,TypeError):
        dates={'*'}
        with _JSON_ACTIVITY_LOCK:_JSON_ACTIVITY_CACHE[str(path)]=(signature,set(dates))
        return dates
    dates=set(); stack=[payload]; visited=0
    date_keys={'date','event_date','report_date','published_at','video_published_at','scheduled_at'}
    while stack and visited<200000:
        value=stack.pop(); visited+=1
        if isinstance(value,dict):
            for key,item in value.items():
                if key in date_keys and isinstance(item,str):
                    raw=item.strip()[:10]
                    if len(raw)==10 and raw[4:5]=='-' and raw[7:8]=='-':
                        dates.add(raw)
                elif isinstance(item,(dict,list)):
                    stack.append(item)
        elif isinstance(value,list):
            stack.extend(value[:200000-visited])
    with _JSON_ACTIVITY_LOCK:
        _JSON_ACTIVITY_CACHE[str(path)]=(signature,set(dates))
        if len(_JSON_ACTIVITY_CACHE)>12:
            for old in list(_JSON_ACTIVITY_CACHE)[:-12]:_JSON_ACTIVITY_CACHE.pop(old,None)
    return dates


def _has_activity(day: str) -> bool:
    """Cheap indexed checks plus mtime-cached persisted YouTube/WhatsApp report dates."""
    try:
        upper=(date.fromisoformat(day)+timedelta(days=1)).isoformat()
        row=db.query_one(
            "SELECT 1 AS found FROM source_videos v LEFT JOIN location_groups g ON g.id=v.location_group_id "
            "WHERE ((v.event_date IS NOT NULL AND v.event_date!='' AND v.event_date>=? AND v.event_date<?) "
            "OR ((v.event_date IS NULL OR v.event_date='') AND g.event_date>=? AND g.event_date<?)) LIMIT 1",
            (day,upper,day,upper))
        if row:return True
    except Exception:
        return True
    try:
        upper=(date.fromisoformat(day)+timedelta(days=1)).isoformat()
        row=db.query_one("SELECT 1 AS found FROM uaip_strategy_source_records WHERE event_date>=? AND event_date<? AND deleted=0 LIMIT 1",(day,upper))
        if row:return True
    except Exception:
        pass
    for name in ('youtube_report_video_jobs.json','youtube_media_pending.json','youtube_download_queue.json','config.json'):
        dates=_json_activity_dates(paths.data/name)
        if '*' in dates or day in dates:
            return True
    return False


def has_month_activity(year: int, month: int) -> bool:
    """Check for any durable source/report date in a month without building dashboard rows."""
    start=f'{int(year):04d}-{int(month):02d}-01'
    if int(month)==12:upper=f'{int(year)+1:04d}-01-01'
    else:upper=f'{int(year):04d}-{int(month)+1:02d}-01'
    try:
        row=db.query_one(
            "SELECT 1 AS found FROM source_videos v LEFT JOIN location_groups g ON g.id=v.location_group_id "
            "WHERE ((v.event_date IS NOT NULL AND v.event_date!='' AND v.event_date>=? AND v.event_date<?) "
            "OR ((v.event_date IS NULL OR v.event_date='') AND g.event_date>=? AND g.event_date<?)) LIMIT 1",
            (start,upper,start,upper))
        if row:return True
    except Exception:
        return True
    try:
        row=db.query_one("SELECT 1 AS found FROM uaip_strategy_source_records WHERE event_date>=? AND event_date<? AND deleted=0 LIMIT 1",(start,upper))
        if row:return True
    except Exception:
        pass
    prefix=start[:7]
    for name in ('youtube_report_video_jobs.json','youtube_media_pending.json','youtube_download_queue.json','config.json'):
        dates=_json_activity_dates(paths.data/name)
        if '*' in dates or any(value.startswith(prefix) for value in dates):return True
    return False


def _empty_snapshot(day: str) -> dict:
    from .monitoring_dashboard import config
    cfg=config()
    names=list(cfg.get('nodes') or [])
    return {'date':day,'snapshot_status':'empty','refreshing':False,'available_dates':[day],
            'rows':[{'name':name,'reported_hours':[0]*24,'hours':0,'exported_hours':0,
                     'qa_ready_hours':0,'failed_hours':0} for name in names],
            'timezone':cfg.get('timezone','Asia/Jakarta'),'registered_nodes':len(names),
            'empty_day':True,'semantics':'Belum ada sumber untuk tanggal ini; tampilan monitoring tidak menjalankan analisis atau membuat pekerjaan.'}


def invalidate(day=None, source=None):
    """Invalidate one date while retaining its last good dashboard snapshot."""
    if day is None:
        day=datetime.now(ZoneInfo('Asia/Jakarta')).date()
    day=validate_calendar_date(day,label='Tanggal perubahan monitoring').isoformat()
    with _LOCK:
        _DIRTY.add(day)
        _DIRTY_REVISION[day]=int(_DIRTY_REVISION.get(day,0))+1
        if len(_DIRTY_REVISION)>512:
            for old_day in list(_DIRTY_REVISION)[:len(_DIRTY_REVISION)-512]:
                if old_day not in _DIRTY:_DIRTY_REVISION.pop(old_day,None)
        previous=_CACHE.get(day)
        if previous:
            _CACHE[day]=(0.0,previous[1])
    return {'invalidated':True,'date':day,'source':source}


def snapshot(day=None):
    raw_day = day if day else datetime.now(ZoneInfo('Asia/Jakarta')).date()
    day = validate_calendar_date(raw_day, label='Tanggal monitoring').isoformat()
    now = time.monotonic()
    with _LOCK:
        previous = _CACHE.get(day)
        failed = _FAILURES.get(day)
        dirty = day in _DIRTY
        fresh = previous is not None and now - previous[0] < _TTL
        if previous and previous[1].get('empty_day') and not dirty and not _has_activity(day):
            return {**previous[1], 'snapshot_status':'empty', 'refreshing':False,
                    'snapshot_age_seconds':round(max(0.0,now-previous[0]),1)}
        if not previous and not dirty and not _has_activity(day):
            payload=_empty_snapshot(day)
            _CACHE[day]=(now,payload)
            _CACHE.move_to_end(day)
            while len(_CACHE)>_MAX_ENTRIES:_CACHE.popitem(last=False)
            return payload
        if (dirty or not fresh) and day not in _INFLIGHT and len(_INFLIGHT) < _MAX_INFLIGHT \
                and (not failed or now - failed[0] >= 15):
            _INFLIGHT.add(day)
            try:
                threading.Thread(target=_refresh, args=(day,), name='monitoring-ui-projection', daemon=True).start()
            except Exception:
                _INFLIGHT.discard(day)
                raise
        refreshing = day in _INFLIGHT
        if previous:
            return {**previous[1], 'snapshot_status': 'ready' if fresh and not dirty else 'stale',
                    'snapshot_age_seconds': round(now - previous[0], 1), 'refreshing': refreshing}
        return {'date': day, 'snapshot_status': 'error' if failed else 'warming', 'rows': [],
                'available_dates': [day], 'error': failed[1] if failed else None,
                'refreshing': refreshing}


def _auto_refresh_loop():
    global _LAST_AUTO_REFRESH_AT, _LAST_AUTO_REFRESH_ERROR
    while not _AUTO_REFRESH_STOP.is_set():
        try:
            from .process_control import is_paused, is_stopping
            if not is_paused() and not is_stopping():
                with _LOCK:
                    dirty_days=list(_DIRTY)
                    cached_days=list(_CACHE.keys())
                today = datetime.now(ZoneInfo('Asia/Jakarta')).date()
                if 2000 <= today.year <= 2050 and today.isoformat() in cached_days and _has_activity(today.isoformat()):
                    dirty_days.append(today.isoformat())
                for day in list(dict.fromkeys(dirty_days))[:_MAX_INFLIGHT]:
                    snapshot(day)
                _LAST_AUTO_REFRESH_ERROR = None
                if dirty_days:
                    _LAST_AUTO_REFRESH_AT = time.time()
        except Exception as exc:
            _LAST_AUTO_REFRESH_ERROR = f'{type(exc).__name__}: {str(exc)[:180]}'
        finally:
            try:
                db.close_thread_conn()
            except Exception:
                pass
        _AUTO_REFRESH_STOP.wait(_AUTO_REFRESH_INTERVAL)


def start_worker():
    global _AUTO_REFRESH_THREAD
    if _AUTO_REFRESH_THREAD and _AUTO_REFRESH_THREAD.is_alive():
        return status()
    _AUTO_REFRESH_STOP.clear()
    _AUTO_REFRESH_THREAD = threading.Thread(target=_auto_refresh_loop,
        name='monitoring-ui-auto-refresh', daemon=True)
    _AUTO_REFRESH_THREAD.start()
    return status()


def stop_worker(wait: bool = False):
    _AUTO_REFRESH_STOP.set()
    thread = _AUTO_REFRESH_THREAD
    if wait and thread and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=3)
    return status()


def status():
    thread = _AUTO_REFRESH_THREAD
    with _LOCK:
        return {'worker_running': bool(thread and thread.is_alive()),
                'inflight_dates': sorted(_INFLIGHT), 'dirty_dates': sorted(_DIRTY), 'last_refresh_at': _LAST_AUTO_REFRESH_AT,
                'last_error': _LAST_AUTO_REFRESH_ERROR,
                'interval_seconds': _AUTO_REFRESH_INTERVAL, 'cache_ttl_seconds': _TTL}
