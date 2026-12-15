"""Low-impact, non-destructive housekeeping; one verified SQLite backup per cycle.
No recursive cleanup, live DB file copy, network reset, forced OS reboot or VACUUM.
"""
from __future__ import annotations
import hashlib, json, os, shutil, socket, sqlite3, tempfile, threading, time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from contextlib import closing
from ..core.config import paths
from ..core.storage_layout import resolve_storage_layout
from ..core.logging_setup import get_logger
from . import maintenance_policy as policy, maintenance_scratch as scratch
log = get_logger('maintenance')
_STOP = threading.Event()
_THREAD = None
_LOCK = threading.Lock()
_GIB=1024**3

_TERMINAL_REJECTION_STATES=frozenset({"rejected_visual","rejected_duplicate","rejected_irrelevant","rejected_quality"})

def _prune_json_list(path, *, date_keys=("at",), statuses=_TERMINAL_REJECTION_STATES, days=30):
    """Compatibility helper for terminal-decision metadata; not called automatically.

    Media files, source records, projects, exports and backups are not pruned here.
    """
    target=Path(path)
    try:
        if not target.is_file() or target.is_symlink(): return 0
        rows=json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(rows,list): return 0
        cutoff=datetime.now(timezone.utc)-timedelta(days=max(1,int(days)))
        kept=[]; removed=0
        for row in rows:
            if not isinstance(row,dict) or row.get("status") not in set(statuses):
                kept.append(row); continue
            stamp=None
            for field in date_keys:
                value=row.get(field)
                if not value: continue
                try:
                    stamp=datetime.fromisoformat(str(value).replace("Z","+00:00"))
                    stamp=stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
                    break
                except (TypeError,ValueError): continue
            if stamp is not None and stamp < cutoff: removed += 1
            else: kept.append(row)
        if removed:
            tmp=target.with_name(target.name+".tmp")
            tmp.write_text(json.dumps(kept,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
            os.replace(tmp,target)
        return removed
    except Exception:
        return 0

def _safe_remove(path, managed_root):
    """Remove one file only when it is strictly inside an explicitly managed root."""
    try:
        root=Path(managed_root).resolve(); target=Path(path)
        if target.is_symlink(): return 0
        resolved=target.resolve()
        if resolved==root or root not in resolved.parents or not resolved.is_file(): return 0
        resolved.unlink()
        return 1
    except Exception:
        return 0



def _atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name=tempfile.mkstemp(prefix='.maintenance-',suffix='.partial',dir=path.parent)
    tmp=Path(name)
    try:
        with os.fdopen(fd,'w',encoding='utf8') as f:
            json.dump(value,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        try: tmp.unlink(missing_ok=True)
        except OSError: log.warning('Maintenance partial retained')


def status():
    try: return json.loads((paths.data / 'maintenance' / 'status.json').read_text(encoding='utf-8'))
    except (OSError, ValueError): return {'status':'not_started'}


def backup_database(source: Path, target: Path, *, budget=45, stop_event=None, owned_scratch=False):
    """Online backup includes WAL. Bounded work; never publish partial backup."""
    deadline=time.monotonic()+budget
    def guard(*_):
        if (stop_event is not None and stop_event.is_set()) or time.monotonic()>=deadline:
            raise TimeoutError('Backup time budget / shutdown')
    def check(con):
        con.set_progress_handler(lambda: int(time.monotonic()>=deadline or (stop_event is not None and stop_event.is_set())),10000)
        if con.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise RuntimeError('Backup quick_check failed; existing data preserved')
    if target.exists():
        with closing(sqlite3.connect(target.resolve().as_uri()+'?mode=ro', uri=True,timeout=2)) as existing:check(existing)
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    marker=None
    if owned_scratch:tmp,marker=scratch.allocate()
    else:
        fd, name=tempfile.mkstemp(prefix=target.name+'.',suffix='.partial',dir=target.parent);os.close(fd);tmp=Path(name)
    try:
        with closing(sqlite3.connect(source.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)) as src, closing(sqlite3.connect(tmp,timeout=2)) as dst:
            src.backup(dst,pages=128,sleep=.05,progress=guard)
            check(dst)
        guard()
        # Do not overwrite a pre-existing daily snapshot (single supervisor, but retain on conflict).
        if target.exists():return False
        os.replace(tmp,target)
        return True
    finally:
        # Only the unique incomplete file allocated by this invocation; never a glob.
        try:
            tmp.unlink(missing_ok=True)
            if marker:marker.unlink(missing_ok=True)
        except OSError:log.warning('Backup partial retained')


def _notify(result):
    """One delivery per PC/day/issue, retry if Telegram unavailable."""
    if not result['alerts']:return
    from . import telegram_alerts
    if not telegram_alerts.status()['configured']:return
    marker=paths.data/'maintenance'/'notifications.json'
    try: old=json.loads(marker.read_text(encoding='utf8'))
    except (ValueError,OSError):old={}
    day=policy.now().date().isoformat()
    # No filesystem paths, connection details, or exception messages in alerts.
    codes=sorted(set(result['alert_codes']))
    # Per-code cooldown; repeat if persistent, not every tick.
    stamps=old.get('sent_at',{})
    if not isinstance(stamps,dict):stamps={}
    now=time.time();cooldown=policy.get()['alert_cooldown_minutes']*60
    unsent=[code for code in codes if now-float(stamps.get(code,0))>=cooldown]
    if not unsent:return
    text='UAIP | PERINGATAN MAINTENANCE\nPC: '+socket.gethostname()[:80]+'\nWaktu: '+policy.now().strftime('%d/%m/%Y %H:%M WIB')+'\nStatus: '+result['status']+'\nDisk bebas: '+f"{result['disk_free_bytes']/_GIB:.1f} GiB"+'\nMasalah:\n'+'\n'.join('- '+code for code in unsent)+'\nTindakan: backup ditunda bila ruang tidak cukup; tidak ada penghapusan media. Periksa Pusat Operasi.'
    if telegram_alerts.send(text):
        stamps.update({code:now for code in unsent});_atomic(marker,{'day':day,'sent_at':stamps,'at':now})


def daily_report(result):
    cfg=policy.get();now=policy.now();day=now.date().isoformat()
    if not cfg['report_enabled'] or now.hour<cfg['report_hour']:return
    from . import telegram_alerts
    if not telegram_alerts.status()['enabled'] or not telegram_alerts.status()['configured']:return
    marker=paths.data/'maintenance'/'daily-report.json'
    try:old=json.loads(marker.read_text(encoding='utf8'))
    except (ValueError,OSError):old={}
    if old.get('day')==day:return
    from datetime import timedelta
    yesterday=now.date()-timedelta(days=1)
    try:
        from .daily_monitoring import daily
        rows=daily(yesterday.year,yesterday.month,yesterday.day)['rows']
        ready=sum(r['available'] for r in rows); complete=sum(r['available']==24 for r in rows);masters=sum((r.get('job') or {}).get('status')=='done' for r in rows)
        monitoring=f'{yesterday.isoformat()} · {len(rows)} simpul\nSlot tersedia: {ready}/{len(rows)*24}\nBatch 24/24: {complete}\nMaster tercatat selesai: {masters}'
    except Exception:monitoring='Ringkasan monitoring belum dapat dibaca.'
    text='UAIP | LAPORAN HARIAN\nPC: '+socket.gethostname()[:80]+'\nWaktu: '+now.strftime('%d/%m/%Y %H:%M WIB')+'\n\nMONITORING\n'+monitoring+'\n\nMAINTENANCE\nStatus: '+result['status']+'\nDisk bebas: '+f"{result['disk_free_bytes']/_GIB:.1f} GiB"+'\nBackup terverifikasi: '+str(len(result['verified_today']))+'\nBackup tertunda: '+str(len(result['pending']))+'\nPeringatan: '+(', '.join(result['alert_codes']) or 'Tidak ada')+'\nScratch tidak lengkap dibersihkan: '+str(result['files_removed'])+'\nFile pengguna dihapus: 0'
    if telegram_alerts.send(text):_atomic(marker,{'day':day,'at':time.time()})


def run_maintenance():
    if not _LOCK.acquire(False): return {'status':'already_running'}
    try:
        paths.ensure()
        from ..core.uaip.store import db_path
        from ..core.uaip import admission
        layout=resolve_storage_layout()
        layout.backups.mkdir(parents=True,exist_ok=True)
        free=shutil.disk_usage(paths.data).free
        backup_free=shutil.disk_usage(layout.backups).free
        cfg=policy.get();local=policy.now();floor=cfg['disk_free_gib']*_GIB
        day=local.date().isoformat();root=layout.backups/'maintenance'/day
        shared=paths.data/'intelligence'/'shared_ai'
        sources=[('legacy',paths.database),('uaip',db_path()),('visual_evidence',shared/'visual_evidence.sqlite3'),('detection_evidence',shared/'detection_evidence.sqlite3'),('global_dag',shared/'global_dag.sqlite3'),('cluster_jobs',paths.data/'database'/'cluster_jobs.sqlite3'),('compiler_render_jobs',paths.data/'database'/'compiler_render_jobs.sqlite3')]
        previous=status(); completed=dict(previous.get('verified_today',{})) if previous.get('day')==day else {}
        result={'status':'ok','at':time.time(),'day':day,'disk_free_bytes':free,'backup_disk_free_bytes':backup_free,'backup_root':str(layout.backups),'files_removed':0,'bytes_freed':0,'backups':[], 'verified_today':completed,'pending':[], 'alerts':[], 'alert_codes':[], 'policy':'preserve_all_user_data_and_history; bounded_daily_online_backup'}
        def alert(code,msg):result['alerts'].append(msg);result['alert_codes'].append(code)
        if free<floor:alert('disk_headroom_low',f'Data disk headroom <{cfg["disk_free_gib"]} GiB; production storage guard active')
        if backup_free<floor:alert('backup_disk_headroom_low',f'Backup disk headroom <{cfg["disk_free_gib"]} GiB; backup deferred')
        pending=[]
        # Capacity projection is for database snapshots only (no media growth estimate).
        source_bytes=sum(source.stat().st_size for _,source in sources if source.is_file())
        result['backup_estimate_bytes_per_day']=source_bytes
        result['backup_planning_days']=cfg['planning_days']
        result['backup_estimate_future_bytes']=source_bytes*cfg['planning_days']
        result['backup_projection_warning']=source_bytes*cfg['planning_days']>max(0,backup_free-floor)
        for name,source in sources:
            if not source.is_file():continue
            target=root/(name+'.sqlite3')
            if completed.get(name) and target.is_file():result['backups'].append(str(target));continue
            pending.append((name,source,target))
        result['pending']=[n for n,_,_ in pending]
        if pending and not result['alerts'] and local.hour<cfg['backup_hour']:result['status']='waiting_backup_window'
        if pending and not result['alerts'] and local.hour>=cfg['backup_hour']:
            # Never reserve an active production slot. Use one source per tick, not all five.
            with admission.maintenance_slot() as available:
                if not available:result['status']='deferred_production'
                else:
                    # Rotate failed/deferred components so one large DB cannot starve smaller ones.
                    last=previous.get('last_attempt') if previous.get('day')==day else None
                    if last in [n for n,_,_ in pending]:
                        i=next(i for i,(n,_,_) in enumerate(pending) if n==last)+1;pending=pending[i:]+pending[:i]
                    name,source,target=pending[0];result['last_attempt']=name
                    if shutil.disk_usage(paths.data).free<floor or shutil.disk_usage(layout.backups).free<floor+2*source.stat().st_size:
                        alert('backup_headroom_low',f'{name}: backup deferred by disk guard')
                    else:
                        try:
                            backup_database(source,target,budget=cfg['backup_budget_seconds'],stop_event=_STOP,owned_scratch=True)
                            completed[name]=time.time();result['backups'].append(str(target));result['pending'].remove(name)
                            with closing(sqlite3.connect(source,timeout=2)) as con:
                                # No automatic VACUUM or blocking TRUNCATE checkpoint.
                                opt_deadline=time.monotonic()+5
                                con.set_progress_handler(lambda: int(_STOP.is_set() or time.monotonic()>=opt_deadline),10000)
                                con.execute('PRAGMA optimize')
                        except (TimeoutError,sqlite3.OperationalError) as exc:
                            result['status']='deferred_backup';log.warning('Backup deferred (%s): %s',name,type(exc).__name__)
                        except Exception as exc:alert('backup_verification_failed',f'{name}: {type(exc).__name__}')
        if 'last_attempt' not in result:result['last_attempt']=previous.get('last_attempt') if previous.get('day')==day else None
        # Cleanup only our own registered, abandoned incomplete backup files.
        try:
            cleanup=scratch.clean(cfg['scratch_retention_days'],apply=True);result['housekeeping']=cleanup
            result['files_removed']=cleanup['files_removed'];result['bytes_freed']=cleanup['bytes_freed']
        except Exception:alert('scratch_cleanup_deferred','Scratch cleanup deferred; files retained')
        if result['backup_projection_warning']:alert('backup_capacity_projection','Perkiraan backup melebihi ruang tersedia pada horizon perencanaan; tambah storage/arsip eksternal.')
        if result['alerts']:result['status']='degraded'
        _atomic(paths.data/'maintenance'/'status.json',result)
        _notify(result)
        daily_report(result)
        return result
    finally:_LOCK.release()


def _worker():
    # Stable staggering reduces simultaneous disk IO on office PCs. Missed schedules
    # catch up on restart; no dependency on wall-clock task scheduler.
    delay=30+int(hashlib.sha256(socket.gethostname().encode()).hexdigest()[:4],16)%120
    if _STOP.wait(delay):return
    while not _STOP.is_set():
        try:run_maintenance()
        except Exception:log.exception('Maintenance failed; data retained')
        _STOP.wait(policy.get()['interval_minutes']*60)


def start_worker():
    global _THREAD
    if _THREAD and _THREAD.is_alive():return _THREAD
    _STOP.clear();_THREAD=threading.Thread(target=_worker,daemon=True,name='dvp-safe-maintenance');_THREAD.start();return _THREAD


def stop_worker(wait=False):
    _STOP.set()
    if wait and _THREAD:_THREAD.join(2)


def cleanup_scratch(apply=False):
    if not _LOCK.acquire(False):return {'status':'already_running','files_removed':0}
    try:return scratch.clean(policy.get()['scratch_retention_days'],apply=apply)
    finally:_LOCK.release()
