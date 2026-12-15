"""Daily projection and local, metadata-driven 24-slot video composition.
No GIS, discovery or synthetic detection. Original source files are read-only.
"""
from __future__ import annotations
import base64, calendar, copy, hashlib, io, json, logging, math, os, shutil, subprocess, threading, uuid, tempfile, time, re, stat
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageColor
from ..core.config import paths
from ..core.calendar_bounds import MIN_DATE, MAX_DATE, validate_calendar_date, validate_calendar_year
from ..database import db
from .monitoring_dashboard import config, lookup, event_dt
from . import monitoring_dashboard
from .site_identity import key
from . import institutional_template as institution
from .video_service import ffmpeg_exe, ffprobe_exe

_POOL=ThreadPoolExecutor(max_workers=1, thread_name_prefix='daily-render')
_LOCK=threading.Lock()
_PUBLICATION_LOCK=threading.RLock()
_ACTIVE=set()
_RENDER_CONTEXT=threading.local()
_PERIOD_REPORT_CACHE={}
_PERIOD_REPORT_LOCK=threading.RLock()
_PERIOD_MASTER_CACHE={}
_PERIOD_MASTER_LOCK=threading.RLock()
_DAILY_PROJECTION_LOCK=threading.RLock()
_DAILY_PROJECTION_CACHE={}
_DAILY_PROJECTION_REFRESHING=set()
_DAILY_PROJECTION_ACTIVE_KEY=None
_DAILY_PROJECTION_RETRY_AFTER={}
_DAILY_PROJECTION_DIRTY_KEYS=set()
_DAILY_PROJECTION_DIRTY_REVISION={}
_DAILY_PROJECTION_SUMMARY_DIRTY=set()
_DAILY_PROJECTION_SUMMARY_REVISION={}
# PostgreSQL/SQLite-backed day projections are expensive on large histories.
# Keep a longer stale-while-revalidate window and serialize cold refreshes so
# switching dates/modules does not launch competing full-history scans.
_DAILY_PROJECTION_TTL_SECONDS=60.0
_DAILY_PROJECTION_MAX_ACTIVE=2
_DAILY_PROJECTION_LOG=logging.getLogger(__name__)
_PERIOD_SUMMARY_LOCK=threading.RLock()
_PERIOD_SUMMARY_CACHE={}
_PERIOD_SUMMARY_REFRESHING=set()
_PERIOD_SUMMARY_RETRY_AFTER={}
_PERIOD_SUMMARY_TTL_SECONDS=1800.0
_FILE_STAT_LOCK=threading.RLock()
_FILE_STAT_CACHE={}
_FILE_STAT_TTL_SECONDS=45.0


def _cached_file_signature(value):
    """Cache local media stat calls briefly; snapshot rebuilds must not stat the same
    source/export repeatedly while multiple views request the same projection.
    """
    if not value:
        return None
    try:
        path = str(Path(value))
    except (TypeError,ValueError,OSError):
        return None
    now = time.monotonic()
    with _FILE_STAT_LOCK:
        cached = _FILE_STAT_CACHE.get(path)
        if cached and now-cached[0] < _FILE_STAT_TTL_SECONDS:
            return cached[1]
    try:
        stat_value = Path(path).stat()
        result = {"size_bytes": int(stat_value.st_size), "mtime_ns": int(stat_value.st_mtime_ns),
                  "is_file": stat.S_ISREG(stat_value.st_mode)}
        if not result["is_file"]:
            result = None
    except OSError:
        result = None
    with _FILE_STAT_LOCK:
        _FILE_STAT_CACHE[path] = (now,result)
        if len(_FILE_STAT_CACHE) > 20000:
            cutoff = now-_FILE_STAT_TTL_SECONDS
            for old_path,(saved_at,_value) in list(_FILE_STAT_CACHE.items()):
                if saved_at < cutoff:
                    _FILE_STAT_CACHE.pop(old_path,None)
    return result


def _cached_is_file(value):
    return bool(_cached_file_signature(value))

def _render_worker(*args):
    _RENDER_CONTEXT.active=True
    try:return render(*args)
    finally:_RENDER_CONTEXT.active=False


def _folder(node, day):
    return paths.data/'monitoring'/'daily'/day[:4]/day[5:7]/day[8:10]/hashlib.sha256(node.encode()).hexdigest()[:16]

def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    with tmp.open('w',encoding='utf8') as f:
        json.dump(data,f,ensure_ascii=False,indent=2); f.flush(); os.fsync(f.fileno())
    os.replace(tmp,path)

def _read(path):
    try: return json.loads(path.read_text(encoding='utf8'))
    except (OSError, ValueError): return None

def _job(node,day):
    info=_read(_folder(node,day)/'job.json')
    if not info: return None
    # A crash after the pointer switch but before job.json is committed does not invalidate the master.
    if info['status'] in ('queued','running') and info['id'] not in _ACTIVE:
        active=_read(_folder(node,day)/'active_master.json') or {}
        if active.get('id')==info['id'] and re.fullmatch(r'[0-9a-f]{32}',str(info['id'])) and (_folder(node,day)/info['id']/'published.mp4').is_file():
            return {**info,'status':'done','progress':24,'version':info['id'],'actual_clips':active.get('actual_clips',0),'complete':active.get('actual_clips')==24,'error':None}
    # Job queue is local to this backend process; an interrupted job can be retried.
    if info['status'] in ('queued','running') and info['id'] not in _ACTIVE:
        info={**info,'status':'interrupted','error':'Worker lokal tidak lagi aktif; render ulang diperlukan.'}
    return info

def _period(year,month,day=None):
    """Return an inclusive selected day/month, bounded to the supported calendar."""
    try:
        year=validate_calendar_year(year); month=int(month)
        day=int(day) if day is not None else None
    except (TypeError,ValueError):
        raise ValueError('Tahun, bulan, atau tanggal kalender tidak valid; gunakan tahun 2000–2050.') from None
    if not 1<=month<=12:
        raise ValueError('Bulan harus 1–12.')
    try:
        start=date(year,month,day if day is not None else 1)
        end=date(year,month,day if day is not None else calendar.monthrange(year,month)[1])
    except (ValueError,OverflowError):
        raise ValueError('Tanggal kalender tidak valid.') from None
    validate_calendar_date(start)
    validate_calendar_date(end)
    return start,end


def _iso_shift(value,days):
    """Shift a date for SQL text bounds, including year-0000/10000 sentinels."""
    try:
        return (value+timedelta(days=days)).isoformat()
    except OverflowError:
        if value==date.max and days>0:
            return f'10000-01-{days:02d}'
        if value==date.min and days<0:
            return f'0000-12-{32+days:02d}'
        raise


def _available_event_dates(limit=5000):
    """Merge application dates with the durable local Strategy mirror.

    The local 92-node registry and imported Strategy history remain available
    even when the remote PostgreSQL connection is offline or disconnected.
    """
    values=set()
    try:
        rows=db.query("""SELECT DISTINCT substr(event_day,1,10) AS event_day FROM (
            SELECT event_date AS event_day FROM source_videos
             WHERE event_date IS NOT NULL AND event_date!=''
            UNION ALL
            SELECT g.event_date AS event_day FROM location_groups g
             WHERE g.event_date IS NOT NULL AND g.event_date!=''
               AND NOT EXISTS (SELECT 1 FROM source_videos v WHERE v.location_group_id=g.id
                               AND v.event_date IS NOT NULL AND v.event_date!='')
        ) WHERE event_day IS NOT NULL AND length(event_day)>=10
          AND substr(event_day,1,10)>=? AND substr(event_day,1,10)<=?
          ORDER BY event_day DESC LIMIT ?""", (MIN_DATE.isoformat(),MAX_DATE.isoformat(),max(1,min(int(limit),5000))))
        for row in rows:
            raw=str(row.get('event_day') or '')[:10]
            try: values.add(validate_calendar_date(raw).isoformat())
            except ValueError: continue
    except Exception:
        pass
    try:
        # Imported Strategy dates are read from a local SQLite projection.
        # Refresh remains off-thread so calendar navigation is never coupled
        # to the PostgreSQL network connection or its synchronization lock.
        from .strategy_postgres import cached_event_dates
        for raw in cached_event_dates(limit=max(1,min(int(limit),5000))):
            try: values.add(validate_calendar_date(raw).isoformat())
            except (TypeError,ValueError): continue
    except Exception:
        # Strategy history is optional; local records and calendar navigation remain usable.
        pass
    today=datetime.now(ZoneInfo(config()['timezone'])).date()
    if MIN_DATE <= today <= MAX_DATE:
        values.add(today.isoformat())
    return sorted(values,reverse=True)[:max(1,min(int(limit),5000))]


def _period_report_counts(year, month):
    """Deduplicated report coverage from SQLite, YouTube, WhatsApp and Strategy PG."""
    key=(int(year),int(month))
    now=time.monotonic()
    with _PERIOD_REPORT_LOCK:
        cached=_PERIOD_REPORT_CACHE.get(key)
        if cached and now-cached[0]<300:
            return cached[1]
    result={}
    try:
        projection=monitoring_dashboard.dashboard(year=int(year),month=int(month))
        for row in projection.get('rows') or []:
            name=str(row.get('name') or '')
            if name:
                result[key_for_node(name)]={
                    'reported_total':max(0,int(row.get('reported_total') or 0)),
                    'reported_future_total':max(0,int(row.get('reported_future_total') or 0)),
                }
    except Exception:
        result={}
    with _PERIOD_REPORT_LOCK:
        _PERIOD_REPORT_CACHE[key]=(now,result)
        if len(_PERIOD_REPORT_CACHE)>24:
            for stale in list(_PERIOD_REPORT_CACHE)[:8]: _PERIOD_REPORT_CACHE.pop(stale,None)
    return result


def key_for_node(value):
    return key(value)


def _period_master_counts(year, month, names, period_start, period_end):
    """Count published masters once per node/day; cache this filesystem projection."""
    cache_key=(int(year),int(month),tuple(names))
    now=time.monotonic()
    with _PERIOD_MASTER_LOCK:
        cached=_PERIOD_MASTER_CACHE.get(cache_key)
        if cached and now-cached[0]<300:
            return dict(cached[1])
    available=complete=partial=0
    days=(period_end-period_start).days+1
    for offset in range(days):
        day=(period_start+timedelta(days=offset)).isoformat()
        for name in names:
            folder=_folder(name,day)
            active=_read(folder/'active_master.json') or {}
            ident=str(active.get('id') or '')
            if not re.fullmatch(r'[0-9a-f]{32}',ident) or not (folder/ident/'published.mp4').is_file():
                continue
            try: clips=max(0,int(active.get('actual_clips') or 0))
            except (TypeError,ValueError): clips=0
            available+=1
            if clips==24: complete+=1
            elif clips<24: partial+=1
    result={'master_available':available,'master_complete':complete,'master_partial':partial}
    with _PERIOD_MASTER_LOCK:
        _PERIOD_MASTER_CACHE[cache_key]=(now,result)
        if len(_PERIOD_MASTER_CACHE)>24:
            for stale in list(_PERIOD_MASTER_CACHE)[:8]: _PERIOD_MASTER_CACHE.pop(stale,None)
    return dict(result)


def _period_summary(year, month, names, groups, unmatched, unknown, today):
    period_start,period_end=_period(year,month,None)
    days=(period_end-period_start).days+1
    expected=len(names)*days*24
    future_days=sum(1 for offset in range(days) if period_start+timedelta(days=offset)>today)
    expected_future=len(names)*future_days*24
    local_counts={name:0 for name in names}
    local_future_counts={name:0 for name in names}
    slot_counts={'available':0,'processing':0,'failed':0,'unavailable':0,'multiple_sources':0}
    for (name,event_day,hour),items in groups.items():
        if name not in local_counts: continue
        local_counts[name]+=1
        if date.fromisoformat(event_day)>today: local_future_counts[name]+=1
        status=_slot(items,hour)[0]['status']
        if len(items)>1: slot_counts['multiple_sources']+=1
        elif status in ('available','exported'): slot_counts['available']+=1
        elif status in slot_counts: slot_counts[status]+=1
    reports=_period_report_counts(year,month)
    report_only=report_only_future=0
    local_past_total=local_future_total=0
    for name in names:
        node_key=key_for_node(name)
        report=reports.get(node_key,{})
        total=max(0,int(report.get('reported_total') or 0))
        future=max(0,int(report.get('reported_future_total') or 0))
        local=local_counts.get(name,0)
        local_future_count=local_future_counts.get(name,0)
        report_only+=max(0,total-local)
        report_only_future+=max(0,future-local_future_count)
        local_future_total+=local_future_count
        local_past_total+=max(0,local-local_future_count)
    report_only_future=min(report_only,expected_future,report_only_future)
    report_only_past=max(0,report_only-report_only_future)
    future_missing=max(0,expected_future-local_future_total-report_only_future)
    past_expected=max(0,expected-expected_future)
    past_recorded=local_past_total+report_only_past
    missing=max(0,past_expected-past_recorded)
    master=_period_master_counts(year,month,names,period_start,period_end)
    return {
        'period_start':period_start.isoformat(),'period_end':period_end.isoformat(),
        'batch_rows':len(names)*days,'registered_nodes':len(names),'calendar_days':days,
        **master,
        'slot_available':slot_counts['available'],
        'slot_missing':missing,
        'slot_processing':slot_counts['processing']+report_only,
        'slot_failed':slot_counts['failed'],
        'slot_unavailable':slot_counts['unavailable'],
        'slot_multiple_sources':slot_counts['multiple_sources'],
        'slot_future':future_missing,
        'unknown_location_rows':int(unmatched),'unknown_time_rows':int(unknown),
        'semantics':'Metrik periode menghitung seluruh simpul × tanggal × 24 slot. Tabel tetap menampilkan satu tanggal pilihan dan satu baris per simpul. Report PostgreSQL/YouTube/WhatsApp dihitung sebagai proses, bukan file lokal tersedia. Jam dengan beberapa sumber independen dihitung terpisah sebagai konflik, bukan slot tersedia.'
    }

def _official_count(meta, names):
    if not isinstance(meta,dict):return None
    report=meta.get('report_metadata') if isinstance(meta.get('report_metadata'),dict) else {}
    records=[report.get('official_statistics'),meta.get('official_statistics'),report,meta,
             meta.get('strategy_source_record'),meta.get('strategy_location_record'),meta.get('source_record'),meta.get('location_record'),
             report.get('strategy_source_record'),report.get('strategy_location_record'),report.get('source_record'),report.get('location_record')]
    for record in records:
        if not isinstance(record,dict):continue
        indexed={str(k).casefold():v for k,v in record.items()}
        for name in names:
            value=indexed.get(name.casefold())
            if value is not None and str(value).strip() not in ('','-','—','null','None'):
                return value
    return None


def _records(start,end,cfg,aliases):
    # Scope file-stat caching to one projection build. A subsequent snapshot must
    # observe files created/deleted since the prior build immediately.
    with _FILE_STAT_LOCK:
        _FILE_STAT_CACHE.clear()
    zone=ZoneInfo(cfg['timezone']); grouped={}; unmatched=0; unknown=0
    # One-day margin accounts for conversion between Indonesian timezones.
    query=db.query('''SELECT v.id,v.filename,v.path,v.duration,COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date,COALESCE(NULLIF(v.event_time,''),g.event_time) AS event_time,COALESCE(NULLIF(v.location_name,''),g.location_name) AS location_name,v.source_meta_json,v.metadata_json,COALESCE(NULLIF(v.traffic_condition,''),g.traffic_condition) AS traffic_condition,
      (SELECT e.output_path FROM final_videos f JOIN export_jobs e ON e.final_video_id=f.id WHERE f.source_video_id=v.id AND e.kind='final' AND e.status='done' ORDER BY e.id DESC LIMIT 1) AS exported_path,
      (SELECT f.target_duration FROM final_videos f JOIN export_jobs e ON e.final_video_id=f.id WHERE f.source_video_id=v.id AND e.kind='final' AND e.status='done' ORDER BY e.id DESC LIMIT 1) AS exported_duration,
      (SELECT a.id FROM analysis_jobs a WHERE a.video_id=v.id AND a.status='done' ORDER BY COALESCE(a.finished_at,a.started_at) DESC,a.id DESC LIMIT 1) AS analysis_id,
      (SELECT CASE WHEN a.is_heuristic=0 AND json_valid(a.result_json) THEN json_extract(a.result_json,'$.detector_available') ELSE 0 END FROM analysis_jobs a WHERE a.video_id=v.id AND a.status='done' ORDER BY COALESCE(a.finished_at,a.started_at) DESC,a.id DESC LIMIT 1) AS neural_evidence,
      EXISTS(SELECT 1 FROM batch_items i WHERE i.video_id=v.id AND i.status IN ('waiting','analyzing','processing','analyzed','review')) AS processing,
      EXISTS(SELECT 1 FROM batch_items i WHERE i.video_id=v.id AND i.status IN ('failed','error')) AS failed
      FROM source_videos v LEFT JOIN location_groups g ON g.id=v.location_group_id
      WHERE ((v.event_date IS NOT NULL AND v.event_date!='' AND v.event_date >= ? AND v.event_date < ?)
          OR ((v.event_date IS NULL OR v.event_date='') AND g.event_date >= ? AND g.event_date < ?))
      ORDER BY v.id''', (_iso_shift(start,-1),_iso_shift(end,2),_iso_shift(start,-1),_iso_shift(end,2)))
    from .editorial_metadata import resolve
    from .editorial_pipeline import verified_outputs
    verified=verified_outputs()
    for v in query:
        name,event_date,event_time,traffic,metadata_origin=resolve(v,aliases)
        if not name: unmatched+=1; continue
        meta={}
        for m in (v.get('metadata'),v.get('source_meta')):
            if isinstance(m,dict): meta.update(m)
        dt=event_dt(event_date,event_time,meta.get('timezone'),cfg['timezone'])
        if not dt: unknown+=1; continue
        dt=dt.astimezone(zone)
        if not start<=dt.date()<=end: continue
        # A completed export is preferred. A missing local file never counts as ready.
        ep=v.get('exported_path'); sp=v.get('path')
        exported=_cached_is_file(ep); source=_cached_is_file(sp)
        candidate=verified.get(v['id']); qa_ready=False
        if candidate and source and candidate['job_id']==v.get('analysis_id') and candidate['job_id'] is not None:
            sig=_cached_file_signature(sp); expected={k:candidate['source'].get(k) for k in ('size_bytes','mtime_ns')}
            output_sig=_cached_file_signature(candidate.get('path'))
            expected_output=candidate.get('output_signature')
            if sig and {k:sig.get(k) for k in ('size_bytes','mtime_ns')}==expected and output_sig and (not expected_output or {k:output_sig.get(k) for k in ('size_bytes','mtime_ns')}==expected_output):
                ep=candidate['path']; exported=True; qa_ready=bool(v.get('neural_evidence')) and metadata_origin!='filename_conflict'
        ident=str(meta.get('youtube_video_id') or meta.get('video_id') or os.path.normcase(os.path.abspath(sp or str(v['id']))))
        passengers=_official_count(meta,('passengers','passenger_count','total_passengers','jumlah_penumpang','jumlah_penumpang_total','total_penumpang','penumpang_total','jml_penumpang','jumlah_orang','penumpang'))
        vehicles=_official_count(meta,('vehicles','vehicle_count','total_vehicles','jumlah_kendaraan','jumlah_kendaraan_total','total_kendaraan','kendaraan_total','jml_kendaraan','vehicle_total','kendaraan'))
        item={'id':v['id'],'filename':v.get('filename') or Path(sp or '').name,'time':dt.isoformat(),
              'duration':v.get('duration'),'exported_duration':v.get('exported_duration') if exported else None,
              'path':ep if exported else sp if source else None,'exported':exported,
              'processing':bool(v['processing']),'failed':bool(v['failed']),'traffic':traffic,
              'passengers':passengers,'vehicles':vehicles,'identity':ident,'qa_ready':qa_ready,
              'metadata_origin':metadata_origin}
        slot=grouped.setdefault((name,dt.date().isoformat(),dt.hour),{})
        old=slot.get(ident)
        if old is None or (bool(item['path']),item['qa_ready'],item['exported'],-item['id'])>(bool(old['path']),old['qa_ready'],old['exported'],-old['id']): slot[ident]=item
    return grouped,unmatched,unknown

def _eligible_groups(groups,settings):
    if not settings.get('qa_only'):return groups
    return {k:{i:v for i,v in values.items() if v.get('qa_ready')} for k,values in groups.items()}

def _slot(items,hour):
    values=list(items.values())
    values.sort(key=lambda x:(not bool(x['path']),not x['exported'],x['time'],x['id']))
    ready=[v for v in values if v['path']]
    status='exported' if ready and ready[0]['exported'] else 'available' if ready else 'processing' if any(v['processing'] for v in values) else 'failed' if any(v['failed'] for v in values) else 'unavailable' if values else 'missing'
    return {'hour':hour,'status':status,'count':len(values),'time':values[0]['time'] if values else None,'video_id':ready[0]['id'] if ready else values[0]['id'] if values else None},ready

def _slot_with_qa(groups, node, event_day, hour):
    values = groups.get((node, event_day, hour), {})
    slot, _ = _slot(values, hour)
    slot["base_status"] = slot["status"]
    slot["multiple_sources"] = len(values) > 1
    if slot["multiple_sources"]:
        slot["status"] = "multiple_sources"
    slot["qa_ready"] = any(bool(item.get("qa_ready")) for item in values.values())
    return slot


def daily(year,month,day=None,node=None):
    period_start,period_end=_period(year,month,None)
    selected_start,selected_end=_period(year,month,day)
    cfg=config(); names,aliases=lookup(cfg)
    if node and node not in names: raise ValueError('Simpul tidak dikenal.')
    # Read one indexed month projection so the period metrics and selected-day
    # matrix use the same snapshot; the UI still receives one row per node.
    groups,unmatched,unknown=_records(period_start,period_end,cfg,aliases)
    today=datetime.now(ZoneInfo(cfg['timezone'])).date()
    selected_names=[node] if node else names
    row_days=1 if day is not None else (period_end-period_start).days+1
    row_start=selected_start if day is not None else period_start
    rows=[]
    for i in range(row_days):
        d=(row_start+timedelta(days=i)).isoformat()
        for name in selected_names:
            slots=[_slot_with_qa(groups,name,d,h) for h in range(24)]
            if date.fromisoformat(d)>today:
                for slot in slots:
                    if slot['status']=='missing': slot['status']='future'
            job=_job(name,d); folder=_folder(name,d); active=_read(folder/'active_master.json') or {}
            master_count=active.get('actual_clips') if re.fullmatch(r'[0-9a-f]{32}',str(active.get('id',''))) and (folder/active['id']/'published.mp4').is_file() else None
            rows.append({'name':name,'date':d,'slots':slots,'available':sum(s['status'] in ('available','exported') for s in slots),'qa_ready_slots':sum(bool(slot.get('qa_ready')) and slot.get('status') != 'multiple_sources' for slot in slots),'master_clips':master_count,'job':{k:job.get(k) for k in ('id','status','progress','error','actual_clips','complete','cleanup_warning','processed_segments','target_segments','phase','render_percent')} if job else None})
    summary=_period_summary(year,month,selected_names,groups,unmatched,unknown,today)
    available_dates=_available_event_dates(limit=5000)
    available_years=sorted({int(value[:4]) for value in available_dates if len(value)>=4 and value[:4].isdigit() and 2000<=int(value[:4])<=2050} | ({today.year} if 2000<=today.year<=2050 else set()))
    return {'year':year,'month':month,'selected_date':selected_start.isoformat() if day is not None else None,
            'available_years':available_years,'available_dates':available_dates,'nodes':names,'rows':rows,
            'period_summary':summary,'timezone':cfg['timezone'],'unknown_location_rows':unmatched,'unknown_time_rows':unknown,
            'scope':'registered_nodes_local_source_videos_plus_reported_source_coverage',
            'date_selector_scope':'local SQLite source and imported Strategy mirror; YouTube and WhatsApp report coverage are reconciled into period metrics when available'}

def _daily_selected_projection(year, month, day, node=None):
    """Build only the selected day's 24-slot matrix.

    The monthly KPI calculation is deliberately handled by a separate,
    lower-priority projection so a date selection never scans the whole month.
    """
    period_start,period_end=_period(year,month,day)
    cfg=config(); names,aliases=lookup(cfg)
    if node and node not in names: raise ValueError('Simpul tidak dikenal.')
    groups,unmatched,unknown=_records(period_start,period_end,cfg,aliases)
    today=datetime.now(ZoneInfo(cfg['timezone'])).date()
    selected_names=[node] if node else names
    rows=[]
    event_day=period_start.isoformat()
    for name in selected_names:
        slots=[_slot_with_qa(groups,name,event_day,h) for h in range(24)]
        if period_start>today:
            for slot in slots:
                if slot['status']=='missing': slot['status']='future'
        job=_job(name,event_day); folder=_folder(name,event_day); active=_read(folder/'active_master.json') or {}
        master_count=active.get('actual_clips') if re.fullmatch(r'[0-9a-f]{32}',str(active.get('id',''))) and (folder/active['id']/'published.mp4').is_file() else None
        rows.append({'name':name,'date':event_day,'slots':slots,
                     'available':sum(s['status'] in ('available','exported') for s in slots),
                     'qa_ready_slots':sum(bool(slot.get('qa_ready')) and slot.get('status') != 'multiple_sources' for slot in slots),
                     'master_clips':master_count,
                     'job':{k:job.get(k) for k in ('id','status','progress','error','actual_clips','complete','cleanup_warning','processed_segments','target_segments','phase','render_percent')} if job else None})
    available_dates=_available_event_dates(limit=5000)
    available_years=sorted({int(value[:4]) for value in available_dates if len(value)>=4 and value[:4].isdigit() and 2000<=int(value[:4])<=2050} | ({today.year} if 2000<=today.year<=2050 else set()))
    return {'year':int(year),'month':int(month),'selected_date':event_day,
            'available_years':available_years,'available_dates':available_dates,'nodes':names,'rows':rows,
            'period_summary':None,'period_summary_status':'warming','timezone':cfg['timezone'],
            'empty_day':not bool(groups or unmatched or unknown),
            'unknown_location_rows':unmatched,'unknown_time_rows':unknown,
            'scope':'registered_nodes_local_source_videos_plus_reported_source_coverage',
            'date_selector_scope':'local SQLite source and imported Strategy mirror; YouTube and WhatsApp report coverage are reconciled into period metrics when available'}


def _period_summary_cache_path(year,month):
    return paths.data/'monitoring'/'daily-projection-cache'/f'month-{int(year):04d}-{int(month):02d}.json'


def _period_summary_load(year,month):
    key=(int(year),int(month))
    with _PERIOD_SUMMARY_LOCK:
        cached=_PERIOD_SUMMARY_CACHE.get(key)
    if cached is None:
        disk=_read(_period_summary_cache_path(year,month))
        if isinstance(disk,dict) and isinstance(disk.get('summary'),dict):
            try: saved_at=float(disk.get('saved_at') or 0)
            except (TypeError,ValueError): saved_at=0
            if saved_at>0:
                cached={'summary':disk['summary'],'saved_at':saved_at,'error':None}
                with _PERIOD_SUMMARY_LOCK:
                    _PERIOD_SUMMARY_CACHE.setdefault(key,cached)
                    cached=_PERIOD_SUMMARY_CACHE[key]
    return cached


def _refresh_period_summary(key,year,month):
    try:
        period_start,period_end=_period(year,month,None)
        cfg=config(); names,aliases=lookup(cfg)
        groups,unmatched,unknown=_records(period_start,period_end,cfg,aliases)
        today=datetime.now(ZoneInfo(cfg['timezone'])).date()
        summary=_period_summary(year,month,names,groups,unmatched,unknown,today)
        saved_at=time.time()
        entry={'summary':summary,'saved_at':saved_at,'error':None}
        with _PERIOD_SUMMARY_LOCK:
            _PERIOD_SUMMARY_CACHE[key]=entry
            _PERIOD_SUMMARY_RETRY_AFTER.pop(key,None)
            if len(_PERIOD_SUMMARY_CACHE)>24:
                oldest=sorted(_PERIOD_SUMMARY_CACHE.items(),key=lambda item:item[1].get('saved_at',0))
                for old_key,_ in oldest[:-24]: _PERIOD_SUMMARY_CACHE.pop(old_key,None)
        try:
            _write(_period_summary_cache_path(year,month),{'schema':1,'saved_at':saved_at,'summary':summary})
        except OSError:
            _DAILY_PROJECTION_LOG.warning('Ringkasan bulanan Daily Monitoring tidak dapat disimpan ke cache persisten.',exc_info=True)
    except Exception as exc:
        _DAILY_PROJECTION_LOG.exception('Pembaruan ringkasan bulanan Daily Monitoring gagal untuk %s.',key)
        with _PERIOD_SUMMARY_LOCK:
            previous=_PERIOD_SUMMARY_CACHE.get(key)
            if previous:
                previous['error']=f'{type(exc).__name__}: {str(exc)[:300]}'
                previous['error_at']=time.time()
            else:
                _PERIOD_SUMMARY_CACHE[key]={'summary':None,'saved_at':0,'error':f'{type(exc).__name__}: {str(exc)[:300]}','error_at':time.time()}
            failures=int(_PERIOD_SUMMARY_RETRY_AFTER.get(key,{}).get('failures',0))+1
            delay=min(300,10*(2**min(5,failures-1)))
            _PERIOD_SUMMARY_RETRY_AFTER[key]={'failures':failures,'until':time.monotonic()+delay}
    finally:
        with _PERIOD_SUMMARY_LOCK:
            _PERIOD_SUMMARY_REFRESHING.discard(key)


def _schedule_period_summary_refresh(year,month):
    key=(int(year),int(month))
    # The selected-day matrix has priority. Never run the month-wide report
    # aggregation concurrently with a daily snapshot rebuild.
    with _DAILY_PROJECTION_LOCK:
        if _DAILY_PROJECTION_REFRESHING:
            return False
    with _PERIOD_SUMMARY_LOCK:
        retry=_PERIOD_SUMMARY_RETRY_AFTER.get(key) or {}
        if time.monotonic()<float(retry.get('until') or 0):
            return False
        if key in _PERIOD_SUMMARY_REFRESHING or _PERIOD_SUMMARY_REFRESHING:
            return False
        _PERIOD_SUMMARY_REFRESHING.add(key)
    thread=threading.Thread(target=_refresh_period_summary,args=(key,year,month),
                            name='dvp-daily-period-summary',daemon=True)
    try:
        thread.start()
        return True
    except Exception:
        with _PERIOD_SUMMARY_LOCK: _PERIOD_SUMMARY_REFRESHING.discard(key)
        raise


def _period_summary_for_snapshot(year,month):
    cached=_period_summary_load(year,month)
    now=time.time()
    if cached and cached.get('summary'):
        age=max(0.0,now-float(cached.get('saved_at') or 0))
        status='stale' if age>=_PERIOD_SUMMARY_TTL_SECONDS else 'ready'
        if status=='stale':
            with _DAILY_PROJECTION_LOCK:
                daily_busy=bool(_DAILY_PROJECTION_REFRESHING)
            if not daily_busy:
                _schedule_period_summary_refresh(year,month)
        return cached['summary'],status,cached.get('error'),round(age,1)
    with _DAILY_PROJECTION_LOCK:
        daily_busy=bool(_DAILY_PROJECTION_REFRESHING)
    if not daily_busy:
        _schedule_period_summary_refresh(year,month)
    with _PERIOD_SUMMARY_LOCK:
        refreshing=(int(year),int(month)) in _PERIOD_SUMMARY_REFRESHING
    return None,'warming' if refreshing else 'error',(cached or {}).get('error') if cached else None,None


def _daily_projection_cache_path(year, month, day, node):
    identity=f"{int(year):04d}-{int(month):02d}-{int(day):02d}|{node or '*'}"
    token=hashlib.sha256(identity.encode('utf-8')).hexdigest()[:32]
    return paths.data/'monitoring'/'daily-projection-cache'/f'{token}.json'


def _daily_projection_warming(year, month, day, node):
    """Return the registered matrix immediately; empty placeholders are not work items."""
    selected_start,_=_period(year,month,day)
    cfg=config(); names,_=lookup(cfg)
    if node and node not in names:
        raise ValueError('Simpul tidak dikenal.')
    selected_names=[node] if node else names
    rows=[]
    for name in selected_names:
        rows.append({
            'name':name,'date':selected_start.isoformat(),
            'slots':[{'hour':hour,'status':'empty','count':0,'time':None,'video_id':None} for hour in range(24)],
            'available':0,'qa_ready_slots':0,'master_clips':None,'job':None,
        })
    return {
        'year':int(year),'month':int(month),'selected_date':selected_start.isoformat(),
        'available_years':[int(year)],'available_dates':[selected_start.isoformat()],
        'nodes':names,'rows':rows,'period_summary':None,'period_summary_status':'warming','timezone':cfg['timezone'],
        'unknown_location_rows':None,'unknown_time_rows':None,
        'scope':'registered_nodes_local_source_videos_plus_reported_source_coverage',
        'date_selector_scope':'local SQLite source and imported Strategy mirror; YouTube and WhatsApp report coverage are reconciled into period metrics when available',
        'snapshot_status':'warming','refreshing':True,'generated_at':None,
        'empty_day':False,'refresh_error':None,
    }


def _has_day_activity(year, month, day):
    """Cheap indexed existence checks; never launch a full projection for an empty day."""
    start,_=_period(year,month,day)
    lower=start.isoformat(); upper=_iso_shift(start,1)
    try:
        row=db.query_one(
            "SELECT 1 AS found FROM source_videos v LEFT JOIN location_groups g ON g.id=v.location_group_id "
            "WHERE ((v.event_date IS NOT NULL AND v.event_date!='' AND v.event_date>=? AND v.event_date<?) "
            "OR ((v.event_date IS NULL OR v.event_date='') AND g.event_date>=? AND g.event_date<?)) LIMIT 1",
            (lower,upper,lower,upper))
        if row:
            return True
    except Exception:
        # Fail open: schema/storage errors must not hide existing operational data.
        return True
    return False


def _has_external_month_activity(year,month):
    """Check PostgreSQL/YouTube/WhatsApp report presence without building the daily matrix."""
    try:
        from .monitoring_ui_snapshot import has_month_activity
        return bool(has_month_activity(int(year),int(month)))
    except Exception:
        return False


def _empty_period_summary(year,month):
    """Attach a cached report summary when external reports exist, without forcing a day scan."""
    if not _has_external_month_activity(year,month):
        return None,'empty',None,None
    cached=_period_summary_load(year,month)
    if cached and cached.get('error') and not cached.get('summary'):
        return None,'error',cached.get('error'),None
    if cached and cached.get('summary'):
        age=max(0.0,time.time()-float(cached.get('saved_at') or 0))
        status='stale' if age>=_PERIOD_SUMMARY_TTL_SECONDS else 'ready'
        if status=='stale':_schedule_period_summary_refresh(year,month)
        return cached['summary'],status,cached.get('error'),round(age,1)
    _schedule_period_summary_refresh(year,month)
    with _PERIOD_SUMMARY_LOCK:
        refreshing=(int(year),int(month)) in _PERIOD_SUMMARY_REFRESHING
    return None,'warming' if refreshing else 'empty',None,None


def _empty_day_projection(year, month, day, node):
    """Fast, ready 92-node matrix for a date with no local/report activity."""
    selected_start,_=_period(year,month,day)
    cfg=config(); names,_=lookup(cfg)
    if node and node not in names:
        raise ValueError('Simpul tidak dikenal.')
    selected_names=[node] if node else names
    today=datetime.now(ZoneInfo(cfg['timezone'])).date()
    default_status='future' if selected_start>today else 'empty'
    rows=[]
    for name in selected_names:
        slots=[{'hour':hour,'status':default_status,'count':0,'time':None,'video_id':None,
                'qa_ready':False,'source_ids':[]} for hour in range(24)]
        rows.append({'name':name,'date':selected_start.isoformat(),'slots':slots,
                     'available':0,'qa_ready_slots':0,'master_clips':None,'job':None})
    # Empty-day bootstrap must not scan historical source dates. The native date
    # picker accepts any supported date; the master registry is already complete.
    available_dates=[selected_start.isoformat()]
    available_years=[int(year)]
    return {'year':int(year),'month':int(month),'selected_date':selected_start.isoformat(),
            'available_years':available_years,'available_dates':available_dates,
            'nodes':names,'rows':rows,'period_summary':None,'period_summary_status':'empty',
            'timezone':cfg['timezone'],'unknown_location_rows':0,'unknown_time_rows':0,
            'scope':'registered_nodes_local_source_videos_plus_reported_source_coverage',
            'date_selector_scope':'local SQLite source and imported Strategy mirror; YouTube and WhatsApp report coverage are reconciled into period metrics when available',
            'snapshot_status':'empty','refreshing':False,'generated_at':datetime.now().astimezone().isoformat(timespec='seconds'),
            'empty_day':True,'refresh_error':None}


def invalidate_snapshot(day=None, node=None, source=None):
    """Mark a date projection stale without discarding its last valid result."""
    if day is None:
        day=datetime.now(ZoneInfo(config()['timezone'])).date()
    selected=validate_calendar_date(day,label='Tanggal perubahan monitoring')
    year,month,day_num=selected.year,selected.month,selected.day
    keys={(year,month,day_num,'*')}
    if node:
        keys.add((year,month,day_num,str(node)))
    stale_before=time.time()-_DAILY_PROJECTION_TTL_SECONDS-1
    with _DAILY_PROJECTION_LOCK:
        for cache_key in keys:
            _DAILY_PROJECTION_DIRTY_KEYS.add(cache_key)
            _DAILY_PROJECTION_DIRTY_REVISION[cache_key]=int(_DAILY_PROJECTION_DIRTY_REVISION.get(cache_key,0))+1
            if len(_DAILY_PROJECTION_DIRTY_REVISION)>4096:
                for old_key in list(_DAILY_PROJECTION_DIRTY_REVISION)[:len(_DAILY_PROJECTION_DIRTY_REVISION)-4096]:
                    if old_key not in _DAILY_PROJECTION_DIRTY_KEYS:_DAILY_PROJECTION_DIRTY_REVISION.pop(old_key,None)
            cached=_DAILY_PROJECTION_CACHE.get(cache_key)
            if cached:
                cached['saved_at']=min(float(cached.get('saved_at') or stale_before),stale_before)
        month_key=(year,month)
        _DAILY_PROJECTION_SUMMARY_DIRTY.add(month_key)
        _DAILY_PROJECTION_SUMMARY_REVISION[month_key]=int(_DAILY_PROJECTION_SUMMARY_REVISION.get(month_key,0))+1
    with _PERIOD_SUMMARY_LOCK:
        _PERIOD_SUMMARY_CACHE.pop((year,month),None)
        _PERIOD_SUMMARY_RETRY_AFTER.pop((year,month),None)
    for cache_key in keys:
        cache_path=_daily_projection_cache_path(year,month,day_num,None if cache_key[3]=='*' else cache_key[3])
        disk=_read(cache_path)
        if isinstance(disk,dict) and isinstance(disk.get('result'),dict):
            try: old=float(disk.get('saved_at') or stale_before)
            except (TypeError,ValueError): old=stale_before
            _write(cache_path,{**disk,'saved_at':min(old,stale_before)})
    try:
        summary_path=_period_summary_cache_path(year,month)
        disk=_read(summary_path)
        if isinstance(disk,dict) and isinstance(disk.get('summary'),dict):
            try: old=float(disk.get('saved_at') or stale_before)
            except (TypeError,ValueError): old=stale_before
            _write(summary_path,{**disk,'saved_at':min(old,stale_before)})
    except Exception:
        pass
    with _PERIOD_REPORT_LOCK:
        _PERIOD_REPORT_CACHE.clear()
    return {'invalidated':True,'date':selected.isoformat(),'node':node,'source':source}


def _refresh_daily_projection(key, year, month, day, node):
    cache_path=_daily_projection_cache_path(year,month,day,node)
    succeeded=False
    with _DAILY_PROJECTION_LOCK:
        starting_revision=int(_DAILY_PROJECTION_DIRTY_REVISION.get(key,0))
        month_key=(int(year),int(month))
        starting_summary_revision=int(_DAILY_PROJECTION_SUMMARY_REVISION.get(month_key,0))
    try:
        result=_daily_selected_projection(year,month,day,node)
        with _DAILY_PROJECTION_LOCK:
            external_summary_dirty=month_key in _DAILY_PROJECTION_SUMMARY_DIRTY
        if external_summary_dirty:
            result['empty_day']=False
        now=time.time()
        result={**result,'snapshot_status':'ready','refreshing':False,
                'generated_at':datetime.now().astimezone().isoformat(timespec='seconds'),
                'refresh_error':None}
        if isinstance(result.get('period_summary'),dict):
            month_key=(int(year),int(month))
            with _PERIOD_SUMMARY_LOCK:
                _PERIOD_SUMMARY_CACHE[month_key]={'summary':result['period_summary'],'saved_at':now,'error':None}
        with _DAILY_PROJECTION_LOCK:
            _DAILY_PROJECTION_CACHE[key]={'result':result,'saved_at':now}
            _DAILY_PROJECTION_RETRY_AFTER.pop(key,None)
            if len(_DAILY_PROJECTION_CACHE)>48:
                oldest=sorted(_DAILY_PROJECTION_CACHE.items(),key=lambda item:item[1].get('saved_at',0))
                for old_key,_ in oldest[:len(_DAILY_PROJECTION_CACHE)-48]:
                    if old_key not in _DAILY_PROJECTION_REFRESHING:
                        _DAILY_PROJECTION_CACHE.pop(old_key,None)
        try:
            _write(cache_path,{'schema':1,'saved_at':now,'result':result})
        except OSError:
            _DAILY_PROJECTION_LOG.warning('Snapshot Daily Monitoring tidak dapat disimpan ke cache persisten.',exc_info=True)
        succeeded=True
    except Exception as exc:
        _DAILY_PROJECTION_LOG.exception('Pembaruan snapshot Daily Monitoring gagal untuk %s.',key)
        with _DAILY_PROJECTION_LOCK:
            previous=_DAILY_PROJECTION_CACHE.get(key)
            previous_is_real=bool(previous and previous.get('saved_at') and
                                  (previous.get('result') or {}).get('snapshot_status')!='error')
            if previous_is_real:
                retained=copy.deepcopy(previous['result'])
                retained.update({'snapshot_status':'stale','refreshing':False,
                                'refresh_error':f'{type(exc).__name__}: {str(exc)[:300]}'})
                previous['result']=retained
            else:
                try: retained=_daily_projection_warming(year,month,day,node)
                except Exception: retained={'year':int(year),'month':int(month),'selected_date':None,'nodes':[],'rows':[],'period_summary':None,'timezone':'Asia/Jakarta'}
                retained.update({'snapshot_status':'error','refreshing':False,
                                 'refresh_error':f'{type(exc).__name__}: {str(exc)[:300]}'})
                _DAILY_PROJECTION_CACHE[key]={'result':retained,'saved_at':time.time()}
            failures=int(_DAILY_PROJECTION_RETRY_AFTER.get(key,{}).get('failures',0))+1
            delay=min(120,5*(2**min(4,failures-1)))
            _DAILY_PROJECTION_RETRY_AFTER[key]={'failures':failures,'until':time.monotonic()+delay}
    finally:
        global _DAILY_PROJECTION_ACTIVE_KEY
        with _DAILY_PROJECTION_LOCK:
            _DAILY_PROJECTION_REFRESHING.discard(key)
            if _DAILY_PROJECTION_ACTIVE_KEY==key:
                _DAILY_PROJECTION_ACTIVE_KEY=None
        if succeeded:
            month_key=(int(year),int(month))
            with _DAILY_PROJECTION_LOCK:
                summary_dirty=month_key in _DAILY_PROJECTION_SUMMARY_DIRTY
                if summary_dirty and int(_DAILY_PROJECTION_SUMMARY_REVISION.get(month_key,0))==starting_summary_revision:
                    _DAILY_PROJECTION_SUMMARY_DIRTY.discard(month_key)
                if int(_DAILY_PROJECTION_DIRTY_REVISION.get(key,0))==starting_revision:
                    _DAILY_PROJECTION_DIRTY_KEYS.discard(key)
            if summary_dirty or not bool(result.get('empty_day')):
                _schedule_period_summary_refresh(year,month)


def _schedule_daily_projection_refresh(key, year, month, day, node):
    global _DAILY_PROJECTION_ACTIVE_KEY
    with _DAILY_PROJECTION_LOCK:
        if key in _DAILY_PROJECTION_REFRESHING or len(_DAILY_PROJECTION_REFRESHING)>=_DAILY_PROJECTION_MAX_ACTIVE:
            return False
        retry=_DAILY_PROJECTION_RETRY_AFTER.get(key) or {}
        if time.monotonic()<float(retry.get('until') or 0):
            return False
        _DAILY_PROJECTION_REFRESHING.add(key)
        _DAILY_PROJECTION_ACTIVE_KEY=key
    thread=threading.Thread(target=_refresh_daily_projection,
                            args=(key,year,month,day,node),
                            name='dvp-daily-projection-refresh',daemon=True)
    try:
        thread.start()
        return True
    except Exception:
        with _DAILY_PROJECTION_LOCK:
            _DAILY_PROJECTION_REFRESHING.discard(key)
            if _DAILY_PROJECTION_ACTIVE_KEY==key:
                _DAILY_PROJECTION_ACTIVE_KEY=None
        raise


def daily_snapshot(year, month, day, node=None):
    """Return a cached selected-day matrix immediately and refresh it asynchronously.

    The 24-slot day matrix and the month-wide KPI summary are independent
    projections. The day matrix has priority; the month summary is computed
    separately and never delays the selected date's table.
    """
    period_start,_=_period(year,month,day)
    year,month,day=period_start.year,period_start.month,period_start.day
    if node:
        names,_=lookup(config())
        if node not in names:
            raise ValueError('Simpul tidak dikenal.')
    key=(year,month,day,node or '*')
    cached=None
    with _DAILY_PROJECTION_LOCK:
        cached=_DAILY_PROJECTION_CACHE.get(key)
    if cached is None:
        disk_path=_daily_projection_cache_path(year,month,day,node)
        disk=_read(disk_path)
        if isinstance(disk,dict) and isinstance(disk.get('result'),dict):
            try: saved_at=float(disk.get('saved_at') or 0)
            except (TypeError,ValueError): saved_at=0
            if saved_at>0:
                cached={'result':disk['result'],'saved_at':saved_at}
                with _DAILY_PROJECTION_LOCK:
                    _DAILY_PROJECTION_CACHE.setdefault(key,cached)
                    cached=_DAILY_PROJECTION_CACHE[key]
    if cached is None:
        if not _has_day_activity(year,month,day):
            empty=_empty_day_projection(year,month,day,node)
            now=time.time()
            cached={'result':empty,'saved_at':now}
            with _DAILY_PROJECTION_LOCK:
                _DAILY_PROJECTION_CACHE.setdefault(key,cached)
                cached=_DAILY_PROJECTION_CACHE[key]
            try:_write(_daily_projection_cache_path(year,month,day,node),{'schema':1,'saved_at':now,'result':cached['result']})
            except OSError:pass
            response=copy.deepcopy(cached['result'])
            summary,status,error,summary_age=_empty_period_summary(year,month)
            response.update({'period_summary':summary,'period_summary_status':status,'period_summary_error':error})
            if summary_age is not None:response['period_summary_age_seconds']=summary_age
            return response
        warming=_daily_projection_warming(year,month,day,node)
        with _DAILY_PROJECTION_LOCK:
            _DAILY_PROJECTION_CACHE.setdefault(key,{'result':warming,'saved_at':0})
            cached=_DAILY_PROJECTION_CACHE[key]
        _schedule_daily_projection_refresh(key,year,month,day,node)
        with _DAILY_PROJECTION_LOCK:
            refreshing=key in _DAILY_PROJECTION_REFRESHING
        response=copy.deepcopy(cached['result'])
        response.update({'snapshot_status':'warming','refreshing':refreshing,
                         'period_summary':None,'period_summary_status':'warming'})
        return response

    # Patch23 cache files already contain a full month summary. Reuse it as
    # the initial independent summary cache rather than recomputing immediately.
    legacy_summary=(cached.get('result') or {}).get('period_summary')
    if isinstance(legacy_summary,dict):
        with _PERIOD_SUMMARY_LOCK:
            _PERIOD_SUMMARY_CACHE.setdefault((year,month),{
                'summary':legacy_summary,'saved_at':float(cached.get('saved_at') or time.time()),'error':None})

    age=max(0.0,time.time()-float(cached.get('saved_at') or 0)) if cached.get('saved_at') else 0.0
    has_real_snapshot=bool(cached.get('saved_at')) and cached.get('result',{}).get('snapshot_status')!='error'
    with _DAILY_PROJECTION_LOCK:
        dirty=key in _DAILY_PROJECTION_DIRTY_KEYS
    empty_without_activity=bool((cached.get('result') or {}).get('empty_day')) and not _has_day_activity(year,month,day) and not dirty
    if empty_without_activity:
        response=copy.deepcopy(cached['result'])
        summary,status,error,summary_age=_empty_period_summary(year,month)
        response.update({'snapshot_status':'empty','refreshing':False,'period_summary':summary,
                         'period_summary_status':status,'period_summary_error':error})
        if summary_age is not None:response['period_summary_age_seconds']=summary_age
        return response
    if not has_real_snapshot or age>=_DAILY_PROJECTION_TTL_SECONDS or dirty:
        _schedule_daily_projection_refresh(key,year,month,day,node)
    with _DAILY_PROJECTION_LOCK:
        refreshing=key in _DAILY_PROJECTION_REFRESHING
        current=_DAILY_PROJECTION_CACHE.get(key,cached)
    response=copy.deepcopy(current['result'])
    if has_real_snapshot:
        response['snapshot_status']='stale' if age>=_DAILY_PROJECTION_TTL_SECONDS else 'ready'
        response['snapshot_age_seconds']=round(age,1)
    elif response.get('snapshot_status')!='error':
        response['snapshot_status']='warming'
    response['refreshing']=refreshing

    # Keep the date table responsive even if the month-wide report/coverage
    # aggregation is still warming or temporarily unavailable.
    if has_real_snapshot and not bool(response.get('empty_day')):
        summary,status,error,summary_age=_period_summary_for_snapshot(year,month)
    elif has_real_snapshot:
        summary,status,error,summary_age=None,'empty',None,None
    else:
        summary,status,error,summary_age=None,'warming',None,None
    response['period_summary']=summary
    response['period_summary_status']=status
    response['period_summary_error']=error
    if summary_age is not None:
        response['period_summary_age_seconds']=summary_age
    return response


def source_options(node,day,qa_only=False):
    d=date.fromisoformat(day);start,end=_period(d.year,d.month,d.day);cfg=config();names,aliases=lookup(cfg)
    if node not in names:raise ValueError('Simpul tidak dikenal.')
    groups,_,_=_records(start,end,cfg,aliases);groups=_eligible_groups(groups,{'qa_only':qa_only})
    return {'videos':[{'id':v['id'],'hour':h,'time':v['time'],'exported':v['exported'],'qa_ready':v['qa_ready'],'filename':v.get('filename') or Path(v['path']).name} for h in range(24) for v in _slot(groups.get((node,day,h),{}),h)[1]]}


def production_status(node,day):
    from .multipc import allows
    d=date.fromisoformat(day);_period(d.year,d.month,d.day)
    if node not in lookup(config())[0]:raise ValueError('Simpul tidak dikenal.')
    policy=scheduler_config(); template=load_template(policy['preset']); job=_job(node,day)
    rows=_daily_selected_projection(d.year,d.month,d.day,node)['rows']; row=rows[0]
    eligible=row['qa_ready_slots'] if policy.get('qa_only',(template or {}).get('qa_only',False)) else row['available']
    minimum=policy.get('minimum_clips',2) if policy.get('progressive') else 24
    period=(template or {}).get('institutional') or {}; now=datetime.now(ZoneInfo(config()['timezone']))
    if not policy.get('enabled'):reason='scheduler_disabled'
    elif not template:reason='preset_missing'
    elif not allows(node):reason='remote_owner'
    elif template.get('style')=='institutional' and not period.get('reference_date'):reason='reference_date_missing'
    elif period.get('period_start') and period.get('period_end') and not period['period_start']<=day<=period['period_end']:reason='outside_campaign'
    elif policy.get('progressive') and not (period.get('period_start') and period.get('period_end')) and not (now.date()-timedelta(days=policy.get('lookback_days',7)-1)<=d<=now.date()):reason='outside_backlog'
    elif not policy.get('progressive') and (d!=now.date()-timedelta(days=1) or now.hour<policy.get('hour',2)):reason='waiting_schedule'
    elif job and job.get('status') in ('queued','running'):reason='render_'+job['status']
    elif eligible<minimum:reason='waiting_qa_or_source'
    elif _ACTIVE:reason='other_batch_rendering'
    elif job and job.get('status')=='failed' and job.get('attempt',1)>=3:reason='retry_exhausted_for_previous_signature'
    else:reason='awaiting_reconciliation'
    return {'reason':reason,'eligible_slots':eligible,'source_slots':row['available'],'minimum':minimum,'master_clips':row['master_clips'],'job':row['job'],'policy':policy}


def _font(size,bold=False):
    choices=[Path(os.environ.get('WINDIR','C:/Windows'))/'Fonts'/('arialbd.ttf' if bold else 'arial.ttf'),Path('/usr/share/fonts/truetype/dejavu')/('DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf')]
    for p in choices:
        if p.is_file(): return ImageFont.truetype(str(p),size)
    return ImageFont.load_default(size=size)

def _asset(raw, target, transparent=False):
    if not raw: return None
    if len(raw)>12_000_000: raise ValueError('Aset maksimum 8 MB.')
    try:
        data=base64.b64decode(raw,validate=True)
        if len(data)>8*1024*1024: raise ValueError('Aset maksimum 8 MB.')
        with Image.open(io.BytesIO(data)) as im:
            if im.format not in ('PNG','JPEG') or (transparent and im.format!='PNG'): raise ValueError('Logo PNG/JPG; overlay hanya PNG.')
            if im.width*im.height>16_000_000: raise ValueError('Resolusi aset maksimum 16 megapiksel.')
            im.convert('RGBA').save(target)
    except (OSError,ValueError,Image.DecompressionBombError) as e: raise ValueError(f'Aset tidak valid: {e}') from e
    return target

def _luminance(color):
    rgb=ImageColor.getrgb(color)[:3]
    vals=[v/255 for v in rgb]
    return sum(w*(v/12.92 if v<=.04045 else ((v+.055)/1.055)**2.4) for w,v in zip((.2126,.7152,.0722),vals))

def _contrast(a,b):
    x,y=sorted((_luminance(a),_luminance(b)))
    return (y+.05)/(x+.05)

def _panel_ink(panel):
    return 'white' if _contrast(panel,'white')>=_contrast(panel,'black') else 'black'

def overlay(path,node,day,hour,item,width,height,logo=None,art=None,accent='#38bdf8',title='MONITORING TRANSPORTASI',panel='#091423',secondary='#4a586b',style='classic',settings=None):
    if style=='institutional':
        return institution.overlay(path,node,day,hour,item,width,height,logo,art,accent,settings or {})
    im=Image.new('RGBA',(width,height),(0,0,0,0)); draw=ImageDraw.Draw(im); scale=height/720
    def s(v): return round(v*scale)
    if art:
        with Image.open(art) as a: im.alpha_composite(a.resize((width,height),Image.Resampling.LANCZOS))
    bg=(*ImageColor.getrgb(panel),255); draw.rectangle((0,0,width,s(94)), fill=bg); draw.rectangle((0,height-s(66),width,height), fill=bg); draw.rectangle((0,0,s(7),s(94)),fill=accent)
    if style=='broadcast': draw.polygon([(width-s(110),0),(width,0),(width,s(94)),(width-s(35),s(94))],fill=secondary)
    elif style=='minimal': draw.line((0,s(94),width,s(94)),fill=accent,width=s(2))
    elif style=='frame': draw.rectangle((s(8),s(100),width-s(8),height-s(72)),outline=secondary,width=s(2))
    elif style=='ribbon':
        draw.polygon([(width-s(165),0),(width,0),(width,s(94)),(width-s(85),s(94))],fill=secondary)
        draw.line((0,s(92),width,s(92)),fill=accent,width=s(3))
    elif style=='cinema':
        draw.line((s(22),s(92),width-s(22),s(92)),fill=accent,width=s(2))
        draw.line((s(22),height-s(66),width-s(22),height-s(66)),fill=accent,width=s(2))
    ink=_panel_ink(panel); title_ink=accent if _contrast(accent,panel)>=4.5 else ink
    x=s(22)
    if logo:
        with Image.open(logo) as a:
            a.thumbnail((s(110),s(65))); im.alpha_composite(a,(x,s(12))); x+=a.width+s(14)
    def fit(text,maxw,size,bold=False):
        while size>12:
            f=_font(s(size),bold)
            if draw.textlength(text,font=f)<=maxw: return f
            size-=1
        return _font(s(size),bold)
    draw.text((x,s(11)),title,font=fit(title,width-x-s(30 if style not in ('broadcast','ribbon') else 175),16,True),fill=title_ink)
    draw.text((x,s(35)),node,font=fit(node,width-x-s(30 if style not in ('broadcast','ribbon') else 175),30,True),fill=ink)
    traffic=(item.get('traffic') or item.get('traffic_condition') or 'Tidak Teridentifikasi') if item else 'Tidak Teridentifikasi'
    try:
        from .metadata_normalization import normalize_traffic_condition
        traffic=normalize_traffic_condition(traffic)
    except Exception:traffic=str(traffic or 'Tidak Teridentifikasi')
    traffic_label=f'KONDISI LALU LINTAS · {traffic}'
    draw.text((x,s(70)),traffic_label,font=fit(traffic_label,width-x-s(30 if style not in ('broadcast','ribbon') else 175),14,True),fill=title_ink)
    stamp=(item['time'].replace('T',' ')[:19]+' '+item['time'][19:] if item else f'{day} | {hour:02d}:00–{hour:02d}:59')
    draw.text((s(22),height-s(57)),stamp,font=_font(s(17)),fill=ink)
    draw.text((width-s(22),height-s(57)),f'{hour+1:02d}/24  •  {"Klip final" if item and item["exported"] else "Video sumber" if item else "DATA TIDAK TERSEDIA"}',font=_font(s(16)),fill=ink,anchor='ra')
    for i in range(24):
        left=s(22)+round((width-s(44))*i/24); right=s(22)+round((width-s(44))*(i+1)/24)-s(3)
        draw.rectangle((left,height-s(24),right,height-s(13)),fill=accent if i==hour else secondary)
    if not item:
        draw.text((width//2,height//2),'DATA VIDEO TIDAK TERSEDIA',font=_font(s(28),True),fill='white',anchor='mm')
    draw.text((width-s(22),height-s(40)), '00.00–23.59 WIB', font=_font(s(14),True), fill=ink, anchor='ra')
    im.save(path)

def _run(args,timeout=900):
    def invoke():
        return subprocess.run(args,capture_output=True,text=True,encoding='utf8',errors='replace',timeout=timeout,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if getattr(_RENDER_CONTEXT,'active',False) and str(args[0])==str(ffmpeg_exe()):
        from ..core.uaip.admission import slot
        with slot(role='daily_render'):p=invoke()
    else:p=invoke()
    if p.returncode: raise RuntimeError((p.stderr or 'FFmpeg gagal')[-1800:])
    return p.stdout

def _duration(path):
    value=float(_run([ffprobe_exe(),'-v','error','-show_entries','format=duration','-of','default=noprint_wrappers=1:nokey=1',str(path)],30).strip())
    return value if math.isfinite(value) and value>0 else 0

def _concat_compatible(clips):
    """Strict stream-copy gate; never assume matching extensions imply compatibility."""
    fields=('codec_name','profile','level','width','height','pix_fmt','sample_aspect_ratio','time_base','r_frame_rate','avg_frame_rate','extradata_hash','color_range','color_space','color_transfer','color_primaries','field_order')
    first=None
    try:
        for path in clips:
            raw=json.loads(_run([ffprobe_exe(),'-v','error','-show_streams','-show_data_hash','sha256','-of','json',str(path)],30)); streams=raw.get('streams') or []
            if len(streams)!=1 or streams[0].get('codec_type')!='video' or not streams[0].get('extradata_hash'):return False
            signature=tuple(streams[0].get(k) for k in fields)
            if first is None:first=signature
            elif first!=signature:return False
        return first is not None
    except Exception:return False

def _fingerprint(path):
    p=Path(path); st=p.stat(); return {'path':str(p),'size':st.st_size,'mtime_ns':st.st_mtime_ns}

def _encode(exe, inputs, graph, duration, out, encoder='cpu'):
    common=[exe,'-hide_banner','-loglevel','error','-y','-filter_complex_threads','1',*inputs,'-filter_complex',graph,'-map','[v]','-t',str(duration),'-an']
    # Keep segments compatible: GPU choice is per segment, then re-encode master when GPU is requested.
    options={'nvenc':['-c:v','h264_nvenc','-preset','p4','-cq','20'],'qsv':['-c:v','h264_qsv','-global_quality','20'],'amf':['-c:v','h264_amf','-quality','balanced']}
    cpu=['-c:v','libx264','-threads','2','-preset','fast','-crf','20']
    if encoder in options:
        try:
            _run([*common,*options[encoder],'-pix_fmt','yuv420p',str(out)]); return encoder
        except Exception: out.unlink(missing_ok=True)
    _run([*common,*cpu,'-pix_fmt','yuv420p',str(out)]); return 'cpu'

def _quality_candidate(path,length,n):
    # Optional bounded heuristic; does not infer traffic volume or fabricate AI evidence.
    import cv2
    cap=cv2.VideoCapture(str(path)); best=None
    try:
        for start in sorted({0.,max(0.,(length-n)/2),max(0.,length-n)}):
            scores=[]; previous=None
            for offset in (0.15,0.5,0.85):
                cap.set(cv2.CAP_PROP_POS_MSEC,(start+n*offset)*1000); ok,frame=cap.read()
                if not ok: continue
                gray=cv2.cvtColor(cv2.resize(frame,(320,180)),cv2.COLOR_BGR2GRAY)
                sharp=min(1.,cv2.Laplacian(gray,cv2.CV_64F).var()/150.); light=1-abs(float(gray.mean())-125)/125
                motion=0.5 if previous is None else max(0.,1-abs(float(cv2.absdiff(gray,previous).mean())-5)/30)
                scores.append(.65*sharp+.25*max(0,light)+.1*motion); previous=gray
            if len(scores)==3:
                v=sum(scores)/3
                if best is None or v>best[0]:best=(v,start)
    finally:cap.release()
    return best

def choose_clip(candidates,n,selection='center'):
    # Final Trimmer exports retain precedence, but quality mode now scores up to
    # eight exports instead of blindly choosing the first file in the list.
    # Vehicle-count metadata is a small tie-breaker only; visual quality remains
    # dominant and missing counts never become invented values.
    for exported in (True,False):
        valid=[]
        for c in (candidate for candidate in candidates if bool(candidate['exported'])==exported):
            try:length=_duration(c['path'])
            except Exception:continue
            if length<n-.02:continue
            start=0 if exported else max(0,(length-n)/2)
            if selection!='quality':return c,start,None
            visual=None
            try:
                result=_quality_candidate(c['path'],length,n)
                if result is not None:visual,start=result
            except Exception:pass
            raw_count=c.get('vehicles')
            try:vehicle_count=int(re.sub(r'[^0-9]','',str(raw_count))) if raw_count is not None else 0
            except (TypeError,ValueError):vehicle_count=0
            valid.append({'clip':c,'start':start,'visual':visual,'vehicles':max(0,vehicle_count)})
            if len(valid)>=8:break
        if valid:
            scored=[item for item in valid if item['visual'] is not None]
            if not scored:return valid[0]['clip'],valid[0]['start'],None
            max_vehicles=max((item['vehicles'] for item in scored),default=0)
            for item in scored:
                vehicle_tiebreak=(item['vehicles']/max_vehicles) if max_vehicles else 0.0
                item['combined']=.95*float(item['visual'])+.05*vehicle_tiebreak
            best=max(scored,key=lambda item:(item['combined'],float(item['visual']),item['vehicles']))
            return best['clip'],best['start'],best['combined']
    return None,0,None


def overlay_graph(w,h,effect):
    base=f'[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[base];'
    if effect=='fade':return base+'[1:v]format=rgba,fade=t=in:st=0:d=0.45:alpha=1[art];[base][art]overlay=0:0:shortest=1[v]'
    if effect=='slide':return base+"[base][1:v]overlay=x='if(lt(t,0.45),-w*(1-t/0.45),0)':y=0:shortest=1[v]"
    if effect=='rise':return base+"[base][1:v]overlay=x=0:y='if(lt(t,0.45),h*(1-t/0.45),0)':shortest=1[v]"
    if effect=='reveal':return base+"[1:v]format=rgba,fade=t=in:st=0:d=0.45:alpha=1[art];[base][art]overlay=x='if(lt(t,0.45),-w*(1-t/0.45),0)':y=0:shortest=1[v]"
    return base+'[base][1:v]overlay=0:0:shortest=1[v]'

_PREVIEW_LOCK=threading.Lock()
def preview_frame(node,day,hour,settings,logo_data=None,art_data=None,card=None):
    """Real composed still frame from the same source selection and overlay code; no publication."""
    d=date.fromisoformat(day); start,end=_period(d.year,d.month,d.day); cfg=config();names,aliases=lookup(cfg)
    if node not in names or not 0<=hour<=23:raise ValueError('Simpul atau slot tidak valid.')
    from ..compiler.template_studio import freeze
    settings=freeze(_with_statistics(node,day,settings))
    if card:
        if settings.get('style')!='institutional' or card not in ('opening','closing'):raise ValueError('Preview title card hanya untuk Institutional.')
        with tempfile.TemporaryDirectory(prefix='dvp-card-') as tmp:
            logo=_asset(logo_data,Path(tmp)/'logo.png'); result=institution.title_card(node,day,1280,720,logo,settings,card,None); out=io.BytesIO();result.save(out,format='JPEG',quality=90);return out.getvalue()
    if not _PREVIEW_LOCK.acquire(blocking=False):raise ValueError('Preview sedang berjalan; coba kembali.')
    try:
        groups,_,_=_records(start,end,cfg,aliases);groups=_eligible_groups(groups,settings);_,candidates=_slot(groups.get((node,day,hour),{}),hour)
        item,offset,_=choose_clip(candidates,settings['seconds'],settings.get('selection','center'))
        if not item:raise ValueError('Slot tidak memiliki cuplikan valid dengan durasi yang dipilih.')
        with tempfile.TemporaryDirectory(prefix='dvp-preview-') as tmp:
            work=Path(tmp);logo=_asset(logo_data,work/'logo.png');art=_asset(art_data,work/'art.png',True)
            w,h= (1920,1080) if settings['resolution']=='1080p' else (1280,720)
            img=work/'overlay.png'; frame=work/'frame.png'
            overlay(img,node,day,hour,item,w,h,logo,art,settings['accent'],settings['title'],settings.get('panel','#091423'),settings.get('secondary','#4a586b'),settings.get('style','classic'),settings=settings)
            if settings.get('scene_template'):
                from ..compiler.template_studio import daily_layers
                from ..compiler.scene_raster import append_scene
                inputs=['-ss',str(offset),'-i',str(item['path']),'-loop','1','-framerate','30','-i',str(img)]
                inputs,graph=append_scene(inputs,overlay_graph(w,h,settings.get('effect','none')),daily_layers(settings,node,day,hour,item),w,h,work)
                _run([ffmpeg_exe(),'-hide_banner','-loglevel','error','-y','-filter_complex_threads','1',*inputs,'-filter_complex',graph,'-map','[v]','-ss',str(min(.6,settings['seconds']/2)),'-frames:v','1','-threads','1',str(frame)],timeout=90)
                with Image.open(frame) as src:
                    result=src.convert('RGB');result.thumbnail((1280,720));out=io.BytesIO();result.save(out,format='JPEG',quality=90);return out.getvalue()
            _run([ffmpeg_exe(),'-hide_banner','-loglevel','error','-y','-ss',str(offset+min(.6,settings['seconds']/2)),'-i',str(item['path']),'-vf',f'scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1','-frames:v','1','-threads','1',str(frame)],timeout=45)
            with Image.open(frame) as src,Image.open(img) as graphic:
                result=Image.alpha_composite(src.convert('RGBA'),graphic.convert('RGBA'));result.thumbnail((1280,720));out=io.BytesIO();result.convert('RGB').save(out,format='JPEG',quality=90);return out.getvalue()
    finally:_PREVIEW_LOCK.release()


def _digest_file(path):
    with Path(path).open('rb') as f:
        h=hashlib.sha256()
        for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
        return h.hexdigest()

def _signature(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def _input_signature(node,day,groups,settings,logo=None,art=None):
    candidates=[]
    for hour in range(24):
        for item in _slot(groups.get((node,day,hour),{}),hour)[1]:
            try:fp=_fingerprint(item['path'])
            except OSError:continue
            candidates.append([hour,item['id'],item['time'],item.get('traffic'),item.get('exported'),fp])
    return _signature([settings,logo,art,candidates])

def _owned_regular(p,root):
    # No junction/symlink/reparse point, hardlink or path escape; fail closed.
    try:
        p=Path(p);root=Path(root)
        if p.resolve()!=root.resolve()/p.relative_to(root):return False
        for q in (p,*p.parents):
            st=q.lstat()
            if stat.S_ISLNK(st.st_mode) or getattr(st,'st_file_attributes',0)&0x400:return False
            if q==root:break
        st=p.lstat();return stat.S_ISREG(st.st_mode) and st.st_nlink==1
    except (OSError,ValueError):return False

def _current(folder):
    pointer=folder/'active_master.json';v=_read(pointer)
    if not v:
        if pointer.exists():raise ValueError('Pointer master rusak; pulihkan sebelum render.')
        return None
    if not isinstance(v,dict) or not re.fullmatch(r'[0-9a-f]{32}',str(v.get('id',''))):raise ValueError('Pointer master tidak valid.')
    p=folder/v['id']/'published.mp4'
    if not p.is_file():raise ValueError('Master aktif hilang; pulihkan sebelum render.')
    return v

def _covered(manifest):
    return {m['hour'] for m in manifest.get('slots',[]) if m.get('video_id') is not None}

def _publish(folder,work,master,manifest,progressive):
    with _PUBLICATION_LOCK:return _publish_locked(folder,work,master,manifest,progressive)

def _publish_locked(folder,work,master,manifest,progressive):
    previous=_current(folder)
    if progressive and previous:
        old=_read(folder/previous['id']/'manifest.json') or {}
        if not _covered(old)<=_covered(manifest):raise ValueError('Master baru kehilangan slot valid dari master aktif; master lama dipertahankan.')
    if progressive and not previous and (folder/'daily.mp4').is_file():
        # Pre-135.1 legacy master has no pointer. Verify exact provenance before replacing its active view.
        legacy_sha=_digest_file(folder/'daily.mp4');legacy=None
        for f in folder.glob('*/published.mp4'):
            if re.fullmatch(r'[0-9a-f]{32}',f.parent.name) and f.stat().st_size==(folder/'daily.mp4').stat().st_size and _digest_file(f)==legacy_sha:
                legacy=_read(f.parent/'manifest.json');break
        if not legacy or not _covered(legacy)<=_covered(manifest):raise ValueError('Master legacy belum dapat diganti tanpa verifikasi cakupan. Master lama dipertahankan.')
    digest=_digest_file(master)
    with master.open('r+b') as f:os.fsync(f.fileno())
    manifest['master_sha256']=digest;manifest['progressive']=bool(progressive)
    _write(work/'manifest.json',manifest)
    version=work/'published.mp4';os.replace(master,version)
    if _digest_file(version)!=digest:raise RuntimeError('Hash master gagal setelah publikasi staging.')
    if not progressive:
        tmp=folder/'daily.partial.mp4';shutil.copyfile(version,tmp);os.replace(tmp,folder/'daily.mp4')
    # Persist retirement intent before switching the pointer. If the pointer fails to switch,
    # cleanup cannot delete the still-active old version. No recursive deletion is permitted.
    if progressive and previous and previous.get('progressive') and previous['id']!=work.name:
        _write(folder/previous['id']/'retire_pending.json',{'old_id':previous['id'],'old_sha256':previous.get('sha256'),'new_id':work.name,'new_sha256':digest})
    _write(folder/'active_master.json',{'id':work.name,'progressive':bool(progressive),'sha256':digest,'actual_clips':manifest['actual_clips']})
    return cleanup_retired(folder) if progressive else None

def cleanup_retired(folder,limit=8):
    with _PUBLICATION_LOCK:return _cleanup_retired_locked(folder,limit)

def _cleanup_retired_locked(folder,limit):
    try:
        current=_current(folder)
        if not current or not current.get('progressive'):return None
        pending=list(folder.glob('*/retire_pending.json'))[:limit]
        if not pending:return None
        active=folder/current['id'];active_file=active/'published.mp4';active_record=_read(active/'manifest.json') or {}
        if not _owned_regular(active_file,folder) or active_record.get('master_sha256')!=current.get('sha256') or active_record.get('qa',{}).get('decode')!='passed' or _digest_file(active_file)!=current.get('sha256'):return 'Master aktif belum terverifikasi; pembersihan ditunda.'
        warning=None
        for marker in pending:
            try:
                prior=marker.parent;v=_read(marker) or {};old=_read(prior/'manifest.json') or {};old_file=prior/'published.mp4'
                if not re.fullmatch(r'[0-9a-f]{32}',prior.name) or prior.name==current['id'] or v.get('old_id')!=prior.name or not _owned_regular(marker,folder) or not old.get('progressive') or old.get('master_sha256')!=v.get('old_sha256') or not _covered(old)<=_covered(active_record):continue
                if os.path.lexists(prior/'protected.json'):
                    # Explicit operator protection overrides progressive retirement.
                    marker.unlink();continue
                if os.path.lexists(old_file):
                    if not _owned_regular(old_file,folder) or _digest_file(old_file)!=v['old_sha256']:
                        warning='Master lama berubah atau tidak aman; pembersihan ditunda.';continue
                    old_file.unlink()
                for hour in range(24):
                    clip=prior/f'{hour:02d}.mp4';checkpoint=_read(prior/f'{hour:02d}.json') or {}
                    if _owned_regular(clip,folder) and checkpoint.get('sha256') and _digest_file(clip)==checkpoint['sha256']:clip.unlink()
                _write(prior/'superseded.json',{'replaced_by':current['id'],'at':time.time()});marker.unlink()
            except OSError:warning='Master baru aktif; pembersihan master lama tertunda (file terkunci atau izin).'
        return warning
    except (OSError,ValueError,KeyError,TypeError):return 'Pembersihan master lama tertunda; pemeriksaan integritas gagal.'


def render(node,day,job,settings,folder,logo,art,groups):
    state=folder/'job.json'; work=folder/job['id']; work.mkdir(exist_ok=True)
    groups=_eligible_groups(groups,settings)
    n=settings['seconds']; w,h=(1920,1080) if settings['resolution']=='1080p' else (1280,720)
    try:
        job.update(status='running',progress=0,actual_clips=0,processed_segments=0,target_segments=None,phase='selection',render_percent=0); _write(state,job); clips=[]; manifest=[]; exe=ffmpeg_exe()
        progressive=bool(settings.get('progressive')) and not settings.get('strict'); prior=_current(folder) if progressive else None
        visual_signature=_signature([settings,_digest_file(logo) if logo else None,_digest_file(art) if art else None])
        if shutil.disk_usage(folder).free<512*1024*1024: raise RuntimeError('Storage bebas minimal 512 MiB diperlukan.')
        encoder=settings.get('encoder','cpu'); effect=settings.get('effect','none'); opening=settings.get('opening',0); closing=settings.get('closing',0)
        selected=[]
        for hour in range(24):
            _,candidates=_slot(groups.get((node,day,hour),{}),hour)
            item,start,quality=choose_clip(candidates,n,settings.get('selection','center'))
            if item or not progressive:selected.append((hour,item,start,quality))
        job.update(target_segments=len(selected),phase='encoding');_write(state,job)
        for hour,item,start,quality in selected:
            if not item and progressive: continue
            if not item and settings['strict']: raise ValueError(f'Slot {hour:02d}:00 tidak memiliki klip valid minimal {n} detik.')
            img=work/f'{hour:02d}.png'; out=work/f'{hour:02d}.mp4'
            spec={'hour':hour,'video_id':item['id'] if item else None,'time':item['time'] if item else None,'source_kind':'exported' if item and item['exported'] else 'source' if item else 'placeholder','start':start,'duration':n,'quality_score':quality,'template_revision':'135.6' if settings.get('style')=='institutional' else 'legacy','source':_fingerprint(item['path']) if item else None,'visual_signature':visual_signature,'traffic':item.get('traffic') if item else None}
            checkpoint=work/f'{hour:02d}.json'; saved=_read(checkpoint)
            reused=False
            if saved and saved.get('spec')==spec and out.is_file():
                try: reused=abs(_duration(out)-n)<=.12 and saved.get('size')==out.stat().st_size and saved.get('sha256')==_digest_file(out)
                except Exception: pass
            if not reused and progressive and prior and prior['id']!=job['id']:
                oldwork=folder/prior['id']; oldseg=oldwork/out.name; oldsaved=_read(oldwork/checkpoint.name) or {}
                if oldsaved.get('spec')==spec and _owned_regular(oldseg,folder):
                    try:
                        if oldsaved.get('sha256')==_digest_file(oldseg) and abs(_duration(oldseg)-n)<=.12:
                            shutil.copyfile(oldseg,out); saved=oldsaved; _write(checkpoint,saved); reused=True
                    except OSError:pass
            if not reused:
                overlay(img,node,day,hour,item,w,h,logo,art,settings['accent'],settings['title'],settings.get('panel','#091423'),settings.get('secondary','#4a586b'),settings.get('style','classic'),settings=settings)
                inputs=['-ss',str(start),'-i',str(item['path'])] if item else ['-f','lavfi','-i',f'color=c=0x101b2b:s={w}x{h}:r=30']
                graph=overlay_graph(w,h,effect)
                inputs=[*inputs,'-loop','1','-framerate','30','-i',str(img)]
                if settings.get('scene_template') and item:
                    from ..compiler.template_studio import daily_layers
                    from ..compiler.scene_raster import append_scene
                    inputs,graph=append_scene(inputs,graph,daily_layers(settings,node,day,hour,item),w,h,work,prefix=f'scene_{hour:02d}')
                used=_encode(exe,inputs,graph,n,out,encoder)
                if abs(_duration(out)-n)>.12: raise RuntimeError(f'Durasi slot {hour:02d} tidak valid.')
                saved={'spec':spec,'size':out.stat().st_size,'sha256':_digest_file(out),'encoder':used}; _write(checkpoint,saved)
            clips.append(out); manifest.append({**{k:v for k,v in spec.items() if k!='source'},'encoder':saved['encoder']})
            job.update(progress=hour+1,processed_segments=len(manifest),render_percent=round(90*len(manifest)/max(1,len(selected)),1),actual_clips=sum(m['video_id'] is not None for m in manifest)); _write(state,job)
        if not job.get('actual_clips'): raise ValueError('Tidak ada cuplikan valid; video kosong tidak diterbitkan.')
        if progressive and job['actual_clips']<settings.get('minimum_valid',1):raise ValueError('Jumlah klip valid belum memenuhi minimum otomasi.')
        job.update(phase='assembly',render_percent=90);_write(state,job)
        # Optional title cards, separate from 24 hour slots.
        for label,duration in [('opening',opening),('closing',closing)]:
            if not duration:continue
            card=Image.new('RGB',(w,h),settings.get('panel','#091423')); draw=ImageDraw.Draw(card)
            draw.text((w//2,h//3),settings['title'],font=_font(round(h*.035),True),fill=_panel_ink(settings.get('panel','#091423')),anchor='mm')
            draw.text((w//2,h//2),node,font=_font(round(h*.035),True),fill=settings['accent'] if _contrast(settings['accent'],settings.get('panel','#091423'))>=4.5 else _panel_ink(settings.get('panel','#091423')),anchor='mm')
            draw.text((w//2,2*h//3),f'{day} · '+('Monitoring harian' if label=='opening' else f'{job["actual_clips"]}/24 slot tersedia'),font=_font(round(h*.027)),fill=_panel_ink(settings.get('panel','#091423')),anchor='mm')
            if settings.get('style')=='institutional':card=institution.title_card(node,day,w,h,logo,settings,label,job['actual_clips'])
            image=work/f'{label}.png'; card.save(image); out=work/f'{label}.mp4'
            _encode(exe,['-loop','1','-framerate','30','-i',str(image)],'[0:v]format=yuv420p,fade=t=in:d=0.4[v]',duration,out,'cpu')
            if label=='opening':clips.insert(0,out)
            else:clips.append(out)
        listing=work/'concat.txt'; listing.write_text(''.join(f"file '{p.name}'\n" for p in clips),encoding='utf8')
        master=work/'master.mp4'; expected=len(manifest)*n+opening+closing
        # GPU/CPU segments can have different codec parameters. Decode and encode the master uniformly.
        copy_ok=encoder=='cpu' and _concat_compatible(clips)
        codecs=[['-c','copy']] if copy_ok else []
        codecs.append(['-c:v','libx264','-threads','2','-preset','fast','-crf','20','-pix_fmt','yuv420p'])
        for index,codec in enumerate(codecs):
            try:
                _run([exe,'-hide_banner','-loglevel','error','-y','-f','concat','-safe','1','-i',str(listing),*codec,'-movflags','+faststart',str(master)])
                if abs(_duration(master)-expected)>.25:raise RuntimeError('Durasi master tidak sesuai jumlah slot dan title cards.')
                break
            except Exception:
                if index==len(codecs)-1:raise
        job['assembly_mode']='stream_copy' if codec==['-c','copy'] else 'normalized_encode'
        job.update(phase='qa',render_percent=95);_write(state,job)
        _run([exe,'-v','error','-xerror','-i',str(master),'-map','0:v:0','-f','null','-'],timeout=1800)
        record={'node':node,'date':day,'settings':settings,'slots':manifest,'ai_overlay':'not_applied','timezone':config()['timezone'],'qa':{'duration':expected,'decode':'passed'},'assembly_mode':job.get('assembly_mode'),'actual_clips':job['actual_clips']}
        warning=_publish(folder,work,master,record,progressive)
        job.update(status='done',progress=24,phase='published',render_percent=100,error=None,version=job['id'],finished_at=time.time(),complete=job['actual_clips']==24,cleanup_warning=warning); _write(state,job)
    except Exception as e:
        job.update(status='failed',error=str(e),finished_at=time.time()); _write(state,job)
    finally:
        if job['status']=='done':
            for p in work.glob('*.mp4'):
                if p.name!='published.mp4' and not (settings.get('progressive') and not settings.get('strict') and re.fullmatch(r'[0-9]{2}\.mp4',p.name)):p.unlink(missing_ok=True)
            for p in work.glob('[0-9][0-9].png'): p.unlink(missing_ok=True)
        with _LOCK: _ACTIVE.discard(job['id'])

def submit(node,day,settings,logo_data=None,art_data=None,resume=False,input_signature=None,attempt=1):
    d=date.fromisoformat(day); start,end=_period(d.year,d.month,d.day); cfg=config(); names,aliases=lookup(cfg)
    if node not in names: raise ValueError('Simpul tidak dikenal.')
    from .multipc import allows
    if not allows(node):raise ValueError('Batch bukan milik PC ini; failover belum diotorisasi.')
    groups,_,_=_records(start,end,cfg,aliases)
    if not any(_slot(groups.get((node,day,h),{}),h)[1] for h in range(24)): raise ValueError('Tidak ada file video lokal pada batch ini.')
    with _LOCK:
        previous=_job(node,day)
        if previous and previous['status'] in ('queued','running'): raise ValueError('Batch sedang diproses.')
        folder=_folder(node,day)
        if resume:
            if not previous or previous['status'] not in ('failed','interrupted'):raise ValueError('Tidak ada job gagal/interrupted untuk dilanjutkan.')
            job={**previous,'status':'queued','error':None,'attempt':attempt if input_signature else previous.get('attempt',1),'created_at':time.time()}; work=folder/job['id']; original=_read(work/'request.json')
            if not original:raise ValueError('Checkpoint lama tidak memiliki konfigurasi; buat render baru.')
            settings=original['settings']; groups=_eligible_groups(groups,settings); logo=work/'logo.png' if (work/'logo.png').is_file() else None; art=work/'art.png' if (work/'art.png').is_file() else None
            _ACTIVE.add(job['id']);_write(folder/'job.json',job);_POOL.submit(_render_worker,node,day,job,settings,folder,logo,art,groups);return {'id':job['id'],'status':'queued','progress':job.get('progress',0)}
        from ..compiler.template_studio import freeze
        settings=freeze(_with_statistics(node,day,settings))
        groups=_eligible_groups(groups,settings)
        if not any(groups.get((node,day,h)) for h in range(24)):raise ValueError('Belum ada hasil AI Editorial terkini yang lolos QA teknis dan memiliki evidence detektor; tunggu analisis/render, atau pilih mode manual.')
        job={'id':uuid.uuid4().hex,'status':'queued','progress':0,'actual_clips':0,'error':None,'input_signature':input_signature or _input_signature(node,day,groups,settings,logo_data,art_data),'attempt':attempt,'created_at':time.time()}; work=folder/job['id']; work.mkdir(parents=True)
        try:
            logo=_asset(logo_data,work/'logo.png'); art=_asset(art_data,work/'art.png',True); _write(work/'request.json',{'settings':settings})
        except Exception:
            shutil.rmtree(work); raise
        _ACTIVE.add(job['id']); _write(folder/'job.json',job)
        _POOL.submit(_render_worker,node,day,job,settings,folder,logo,art,groups)
        return {'id':job['id'],'status':'queued','progress':0}

def output(node,day,version=None):
    d=date.fromisoformat(day); _period(d.year,d.month,d.day)
    if node not in lookup(config())[0]: raise ValueError('Simpul tidak dikenal.')
    folder=_folder(node,day); current=_current(folder); p=folder/current['id']/'published.mp4' if current else folder/'daily.mp4'
    if version:
        if len(version)!=32 or any(c not in '0123456789abcdef' for c in version):raise ValueError('Versi tidak valid.')
        p=folder/version/'published.mp4'
    if not p.is_file(): raise FileNotFoundError('Video final belum tersedia.')
    return p

def protect_master(node,day,version):
    d=date.fromisoformat(day);_period(d.year,d.month,d.day)
    if node not in lookup(config())[0] or not re.fullmatch(r'[0-9a-f]{32}',version):raise ValueError('Versi/simpul tidak valid.')
    with _PUBLICATION_LOCK:
        folder=_folder(node,day);work=folder/version;file=work/'published.mp4';manifest=_read(work/'manifest.json') or {}
        if not _owned_regular(file,folder) or manifest.get('qa',{}).get('decode')!='passed' or not manifest.get('master_sha256') or _digest_file(file)!=manifest['master_sha256']:
            raise ValueError('Master tidak tersedia atau belum terverifikasi.')
        _write(work/'protected.json',{'version':version,'sha256':manifest['master_sha256'],'at':time.time()})
        return {'id':version,'protected':True}


def save_template(settings,logo_data=None,art_data=None,name='default'):
    """Explicitly save one reusable local template; existing renders remain immutable."""
    from ..compiler.template_studio import freeze
    scene_id=settings.get('scene_template_id');settings=freeze(settings)
    if scene_id:settings['scene_template_id']=scene_id
    root=paths.data/'monitoring'/'templates'; root.mkdir(parents=True,exist_ok=True)
    temp=root/uuid.uuid4().hex; temp.mkdir()
    try:
        _asset(logo_data,temp/'logo.png'); _asset(art_data,temp/'art.png',True)
        _write(root/(_template_name(name)+'.json'),{**settings,'logo':logo_data,'artwork':art_data})
        if logo_data:save_library_asset(logo_data,'logo',name+' - logo')
        if art_data:save_library_asset(art_data,'artwork',name+' - artwork')
    finally: shutil.rmtree(temp,ignore_errors=True)
    return {'saved':True}

def _template_name(name):
    import re
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,48}',name):raise ValueError('Nama preset: 1–48 huruf, angka, _ atau -.')
    return name

def load_template(name='default'):
    saved=_read(paths.data/'monitoring'/'templates'/(_template_name(name)+'.json'))
    if saved is not None:return saved
    if name=='institutional_nataru_2025':
        return {'seconds':15,'resolution':'1080p','strict':False,'progressive':True,'qa_only':True,'title':'Kilas Balik Highlight Pantauan Udara','accent':'#6cabc3','panel':'#091423','secondary':'#4a586b','style':'institutional','effect':'none','opening':5,'closing':0,'encoder':'cpu','selection':'center','institutional':{'subtitle':'Angkutan Natal 2025 dan Tahun Baru 2026','reference_date':'2025-12-25','period_start':'2025-12-19','period_end':'2026-01-04','opacity':.78,'panel_scale':1,'window_minutes':10,'show_empty_statistics':True},'logo':None,'artwork':None}
    if name=='dvp_hourly_monitoring':
        # Built-in unattended production preset. It only consumes Trimmer-verified
        # candidates; no placeholder clips or synthetic statistics are published.
        return {'seconds':15,'resolution':'1080p','strict':False,'progressive':True,'qa_only':True,
                'title':'PANTAUAN TRANSPORTASI','accent':'#58a6c9','panel':'#142333','secondary':'#536579',
                'style':'institutional','effect':'none','opening':0,'closing':0,'encoder':'cpu',
                'selection':'quality','institutional':{'opacity':.78,'panel_scale':.82,'window_minutes':0,'show_empty_statistics':True},'logo':None,'artwork':None}
    return None

def template_list():
    return sorted({'institutional_nataru_2025','dvp_hourly_monitoring',*(p.stem for p in (paths.data/'monitoring'/'templates').glob('*.json') if p.is_file())})

def versions(node,day):
    d=date.fromisoformat(day); _period(d.year,d.month,d.day)
    if node not in lookup(config())[0]:raise ValueError('Simpul tidak dikenal.')
    return [{'id':p.parent.name,'mtime':p.stat().st_mtime,'actual_clips':(_read(p.parent/'manifest.json') or {}).get('actual_clips'),'protected':os.path.lexists(p.parent/'protected.json')} for p in sorted(_folder(node,day).glob('*/published.mp4'),key=lambda p:p.stat().st_mtime,reverse=True) if len(p.parent.name)==32]


_SCHED_STOP=threading.Event()
_SCHED_THREAD=None

def scheduler_config():
    return _read(paths.data/'monitoring'/'schedule.json') or {'enabled':False,'hour':2,'preset':'default'}

def configure_scheduler(enabled,hour,preset,progressive=False,minimum_clips=2,lookback_days=7,qa_only=None):
    _template_name(preset)
    t=load_template(preset)
    if enabled and t is None:raise ValueError('Simpan preset sebelum mengaktifkan scheduler.')
    if enabled and t.get('style')=='institutional':
        opts=t.get('institutional') or {}
        if not opts.get('reference_date'):raise ValueError('Tanggal acuan H wajib untuk otomasi Institutional.')
        if opts.get('period_start') and opts.get('period_end') and (date.fromisoformat(opts['period_end'])-date.fromisoformat(opts['period_start'])).days>365:raise ValueError('Periode otomasi kegiatan maksimum 366 hari.')
    if type(minimum_clips) is not int or not 1<=minimum_clips<=24 or type(lookback_days) is not int or not 1<=lookback_days<=60:raise ValueError('Batas klip 1–24, backlog 1–60 hari.')
    value={'enabled':bool(enabled),'hour':hour,'preset':preset,'progressive':bool(progressive),'minimum_clips':minimum_clips,'lookback_days':lookback_days}
    if qa_only is not None:value['qa_only']=bool(qa_only)
    _write(paths.data/'monitoring'/'schedule.json',value);return value

def schedule_tick(now=None):
    settings=scheduler_config()
    if not settings['enabled']:return False
    now=now or datetime.now(ZoneInfo(config()['timezone']))
    if _ACTIVE:return False
    if settings.get('progressive'):return progressive_tick(now,settings)
    if now.hour<settings['hour']:return False
    day=(now.date()-timedelta(days=1)); t=load_template(settings['preset'])
    if not t:return False
    period=t.get('institutional') or {}
    if t.get('style')=='institutional' and period.get('period_start') and period.get('period_end') and not period['period_start']<=day.isoformat()<=period['period_end']:return False
    if settings.get('qa_only',t.get('qa_only',False)):
        cfg=config(); _,aliases=lookup(cfg); g,_,_=_records(day,day+timedelta(days=1),cfg,aliases); g=_eligible_groups(g,{'qa_only':True})
    else:g=None
    from .multipc import allows
    for row in daily(day.year,day.month,day.day)['rows']:
        if row['available']!=24 or row['job'] or not allows(row['name']):continue
        if g is not None and not all(g.get((row['name'],row['date'],h)) for h in range(24)):continue
        submit(row['name'],row['date'],{**{k:v for k,v in t.items() if k not in ('logo','artwork','scene_template_id')},'strict':True,'qa_only':settings.get('qa_only',t.get('qa_only',False))},t.get('logo'),t.get('artwork'));return True
    return False

def progressive_tick(now,policy):
    from .multipc import allows
    t=load_template(policy['preset'])
    if not t:return False
    cfg=config(); names,aliases=lookup(cfg)
    end=now.date()+timedelta(days=1); start=end-timedelta(days=policy.get('lookback_days',7))
    # An explicit campaign may be historical; avoid applying its H date outside the campaign.
    period=t.get('institutional') or {}
    if t.get('style')=='institutional' and period.get('period_start') and period.get('period_end'):
        start=date.fromisoformat(period['period_start']); end=min(now.date()+timedelta(days=1),date.fromisoformat(period['period_end'])+timedelta(days=1))
        if end<=start:return False
    groups,_,_=_records(start,end,cfg,aliases)
    qa_only=policy.get('qa_only',t.get('qa_only',False));groups=_eligible_groups(groups,{'qa_only':qa_only})
    batches={(node,day) for node,day,hour in groups}
    for node,day in sorted(batches,key=lambda b:(b[1],b[0]),reverse=True):
        if not allows(node):continue
        if sum(bool(_slot(groups.get((node,day,h),{}),h)[1]) for h in range(24))<policy.get('minimum_clips',2):continue
        opts=_with_statistics(node,day,{**{k:v for k,v in t.items() if k not in ('logo','artwork','scene_template_id')},'strict':False,'progressive':True,'qa_only':qa_only,'minimum_valid':policy.get('minimum_clips',2)})
        sig=_input_signature(node,day,groups,opts,t.get('logo'),t.get('artwork'))
        old=_job(node,day) or {}; attempt=1
        if old.get('status') in ('queued','running'):continue
        if old.get('input_signature')==sig:
            if old.get('status')=='done':
                folder=_folder(node,day)
                if next(folder.glob('*/retire_pending.json'),None):
                    warning=cleanup_retired(folder,limit=1)
                    if old.get('cleanup_warning')!=warning:_write(folder/'job.json',{**old,'cleanup_warning':warning})
                continue
            attempt=old.get('attempt',1)+1
            if attempt>3 or time.time()-old.get('finished_at',old.get('created_at',0))<600:continue
        resume=bool(attempt>1 and re.fullmatch(r'[0-9a-f]{32}',str(old.get('id',''))) and (_folder(node,day)/old['id']/'request.json').is_file())
        submit(node,day,opts,t.get('logo'),t.get('artwork'),resume=resume,input_signature=sig,attempt=attempt);return True
    return False

def start_scheduler():
    global _SCHED_THREAD
    if _SCHED_THREAD and _SCHED_THREAD.is_alive():return
    _SCHED_STOP.clear()
    def loop():
        while not _SCHED_STOP.wait(60):
            try:
                from .process_control import is_paused, is_stopping
                if is_stopping():
                    break
                if is_paused():
                    continue
                # Keep the current-day projection warm even when no browser tab is
                # open. daily_snapshot uses stale-while-revalidate and never waits
                # for its database projection on this scheduler thread.
                try:
                    zone=ZoneInfo(config().get('timezone') or 'Asia/Jakarta')
                    today=datetime.now(zone).date()
                    if MIN_DATE <= today <= MAX_DATE:
                        daily_snapshot(today.year,today.month,today.day)
                except Exception as snapshot_exc:
                    _DAILY_PROJECTION_LOG.warning('Background daily snapshot refresh deferred: %s',type(snapshot_exc).__name__)
                schedule_tick()
            except Exception as exc:
                from ..core.logging_setup import get_logger
                get_logger('daily_scheduler').warning('Daily scheduler: %s',type(exc).__name__)
    _SCHED_THREAD=threading.Thread(target=loop,daemon=True,name='daily-scheduler');_SCHED_THREAD.start()

def stop_scheduler():
    _SCHED_STOP.set()


def save_library_asset(data,kind,name):
    if kind not in ('logo','artwork'):raise ValueError('Jenis aset tidak valid.')
    root=paths.data/'monitoring'/'assets';root.mkdir(parents=True,exist_ok=True)
    temp=root/(uuid.uuid4().hex+'.partial.png')
    try:
        if not _asset(data,temp,kind=='artwork'):raise ValueError('Aset kosong.')
        ident=hashlib.sha256(kind.encode()+b'\0'+temp.read_bytes()).hexdigest();target=root/(ident+'.png')
        if not target.exists():os.replace(temp,target)
        _write(root/(ident+'.json'),{'id':ident,'kind':kind,'name':str(name)[:120],'bytes':target.stat().st_size})
        return {'id':ident,'kind':kind,'name':str(name)[:120]}
    finally:temp.unlink(missing_ok=True)

def library_assets():
    root=paths.data/'monitoring'/'assets'
    return [a for p in sorted(root.glob('*.json')) if (a:=_read(p)) and (root/(p.stem+'.png')).is_file()]

def library_asset(ident):
    if len(ident)!=64 or any(c not in '0123456789abcdef' for c in ident):raise ValueError('ID aset tidak valid.')
    root=paths.data/'monitoring'/'assets'; meta=_read(root/(ident+'.json')); p=root/(ident+'.png')
    if not meta or not p.is_file():raise FileNotFoundError('Aset tidak ditemukan.')
    return {**meta,'data':base64.b64encode(p.read_bytes()).decode('ascii')}


def _statistics_path(node,day):
    d=date.fromisoformat(day); _period(d.year,d.month,d.day)
    if node not in lookup(config())[0]:raise ValueError('Simpul tidak dikenal.')
    return _folder(node,day)/'official_statistics.json'

def official_statistics(node,day):
    return _read(_statistics_path(node,day)) or {}

def save_official_statistics(node,day,values):
    p=_statistics_path(node,day)
    if any(values.get(k) is not None for k in ('passengers','vehicles')) and not (values.get('source','').strip() and values.get('coverage','').strip()):
        raise ValueError('Angka resmi memerlukan sumber dan cakupan waktu.')
    _write(p,values);return values

def _with_statistics(node,day,settings):
    return {**settings,'official_statistics':official_statistics(node,day)} if settings.get('style')=='institutional' else settings
