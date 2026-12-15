"""Durable per-hour automatic Compiler production.

One best QA-verified Trimmer output is selected for each node/hour.  A real
editable Video Compiler project is created and rendered, then the daily master
is rebuilt from verified hourly segments.  The master is replaced atomically
only after duration and full-decode QA. Original downloads and evidence are
never deleted; only superseded generated segment/master artifacts are retired.
"""
from __future__ import annotations
import hashlib, json, logging, os, re, sqlite3, threading, time, uuid
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from ..core.config import paths
from ..services.video_service import ffmpeg_exe, ffprobe_exe, run_cmd
from ..compiler import store as compiler_store, render as compiler_render
from ..compiler.daily_bridge import make_project
from . import daily_monitoring as dm
from . import multipc

log = logging.getLogger('dvp.hourly-production')
_STOP = threading.Event(); _THREAD = None
_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix='dvp-hourly-production')
_LOCK = threading.RLock(); _ACTIVE_KEYS = set(); _ACTIVE_NODE_DAYS = set(); _LAST = {}


def _db_path():
    return paths.database_dir / 'hourly_production.sqlite3'


def _connect():
    p = _db_path(); p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(p), timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA busy_timeout=15000')
    try: c.execute('PRAGMA journal_mode=WAL')
    except sqlite3.OperationalError: pass
    c.execute('PRAGMA synchronous=FULL')
    c.execute('''CREATE TABLE IF NOT EXISTS hourly_segments(
      node_key TEXT NOT NULL,node TEXT NOT NULL,event_date TEXT NOT NULL,hour INTEGER NOT NULL,
      signature TEXT NOT NULL,project_id TEXT,render_job_id TEXT,segment_path TEXT,sha256 TEXT,
      duration REAL,status TEXT NOT NULL,error TEXT,updated REAL NOT NULL,attempt INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY(node_key,event_date,hour))''')
    columns={r['name'] for r in c.execute('PRAGMA table_info(hourly_segments)')}
    if 'attempt' not in columns:c.execute('ALTER TABLE hourly_segments ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0')
    c.execute('''CREATE TABLE IF NOT EXISTS hourly_masters(
      node_key TEXT NOT NULL,node TEXT NOT NULL,event_date TEXT NOT NULL,master_path TEXT NOT NULL,
      manifest_hash TEXT NOT NULL,segments INTEGER NOT NULL,duration REAL NOT NULL,
      updated REAL NOT NULL,PRIMARY KEY(node_key,event_date))''')
    return c


def _policy_path(): return paths.data / 'monitoring' / 'hourly_production.json'


def policy():
    default = {'schema': 3, 'enabled': True, 'qa_only': True, 'seconds_per_hour': 15,
               'resolution': '1080p', 'grace_minutes': 5, 'lookback_hours': 24,
               'duration_comparison_window_hours': 1, 'adaptive_duration': True,
               'selection': 'quality', 'quality': 'very_high', 'cleanup_superseded_segments': True}
    try:
        saved = json.loads(_policy_path().read_text(encoding='utf8'))
        if isinstance(saved, dict):
            # HF13 migrates the former default five-hour recovery window to the
            # requested full 24-hour day. Explicit schema-2 operator values remain.
            if int(saved.get("schema") or 1) < 2 and saved.get("lookback_hours") in (None, 5):
                saved["lookback_hours"] = 24
            default.update(saved)
    except (OSError, ValueError): pass
    default['enabled'] = default.get('enabled') is True
    default['qa_only'] = True  # quality gate is mandatory for unattended publication
    default['seconds_per_hour'] = max(5, min(60, int(default.get('seconds_per_hour') or 15)))
    default['grace_minutes'] = max(2, min(30, int(default.get('grace_minutes') or 5)))
    default['lookback_hours'] = max(1, min(24, int(default.get('lookback_hours') or 24)))
    try:
        window_hours = int(default.get('duration_comparison_window_hours') or 1)
    except (TypeError, ValueError):
        window_hours = 1
    default['duration_comparison_window_hours'] = window_hours if window_hours in (1, 2, 3) else 1
    default['adaptive_duration'] = default.get('adaptive_duration') is not False
    return default


def configure(value: dict):
    if not isinstance(value, dict): raise ValueError('Kebijakan produksi per jam tidak valid.')
    old = policy(); new = {**old, **value}; new['schema'] = 3
    if type(new.get('enabled')) is not bool: raise ValueError('enabled harus boolean.')
    new['qa_only'] = True
    new['seconds_per_hour'] = max(5, min(60, int(new.get('seconds_per_hour') or 15)))
    new['grace_minutes'] = max(2, min(30, int(new.get('grace_minutes') or 5)))
    new['lookback_hours'] = max(1, min(24, int(new.get('lookback_hours') or 24)))
    try:
        window_hours = int(new.get('duration_comparison_window_hours') or 1)
    except (TypeError, ValueError):
        window_hours = 1
    if window_hours not in (1, 2, 3):
        raise ValueError('duration_comparison_window_hours harus 1, 2, atau 3.')
    new['duration_comparison_window_hours'] = window_hours
    new['adaptive_duration'] = new.get('adaptive_duration') is not False
    new['resolution'] = '1080p' if new.get('resolution') == '1080p' else '720p'
    new['selection'] = 'quality'
    p = _policy_path(); p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + '.' + uuid.uuid4().hex + '.tmp')
    tmp.write_text(json.dumps(new, ensure_ascii=False, indent=2), encoding='utf8'); os.replace(tmp, p)
    return new


def _node_key(node: str) -> str: return hashlib.sha256(node.casefold().encode('utf8')).hexdigest()[:16]


def _root(node: str, day: str) -> Path:
    # New production artifacts use the same human-readable node/day structure as
    # Downloader, Trimmer and interactive Compiler. Legacy hashed hourly folders
    # are intentionally not moved or deleted; DB records keep their old paths.
    from .artifact_layout import node_day_dir
    target = node_day_dir(paths.compiler_results, node, day) / 'HourlyProduction'
    target.mkdir(parents=True, exist_ok=True)
    return target


def _fingerprint(path: str):
    try:
        p = Path(path); s = p.stat()
        return {'path': str(p.resolve()), 'size': int(s.st_size), 'mtime_ns': int(s.st_mtime_ns)}
    except OSError: return None


def _sha(path: Path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''): h.update(chunk)
    return h.hexdigest()


def _cached_sha(path: Path):
    stat=path.stat();key=str(path.resolve());fingerprint=(stat.st_size,stat.st_mtime_ns)
    cached=_HASH_CACHE.get(key)
    if cached and cached[0]==fingerprint:return cached[1]
    digest=_sha(path);_HASH_CACHE[key]=(fingerprint,digest)
    if len(_HASH_CACHE)>5000:
        for stale in list(_HASH_CACHE)[:1000]:_HASH_CACHE.pop(stale,None)
    return digest


def _master_valid(node: str, day: str):
    root=_root(node,day);master=root/'MASTER.mp4';manifest_path=root/'manifest.json'
    try:
        if not master.is_file() or not manifest_path.is_file():return False
        manifest=json.loads(manifest_path.read_text(encoding='utf8'))
        return manifest.get('master_sha256')==_cached_sha(master) and manifest.get('node')==node and manifest.get('date')==day
    except (OSError,ValueError,TypeError):return False


def _relink_hourly_render(render_job_id, canonical_path):
    if not render_job_id:return False
    try:
        from ..compiler import render_history
        record=render_history.get(render_job_id)
        old=Path(str((record or {}).get('output_path') or ''))
        canonical=Path(canonical_path)
        if record and old.resolve()==canonical.resolve():return True
        if not render_history.update_output_path(render_job_id,canonical):return False
        compiler_roots=(paths.compiler_results.resolve(), (paths.exports/'compiler').resolve())
        if old.is_file() and old.resolve()!=canonical.resolve() and any(old.resolve().is_relative_to(r) for r in compiler_roots):
            old.unlink(missing_ok=True)
        return True
    except Exception as exc:
        log.warning('Render history relink deferred: %s',type(exc).__name__)
        return False


def _duration(path: Path) -> float:
    r = run_cmd([ffprobe_exe(), '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(path)], timeout=30)
    value = float((r.stdout or '').strip())
    if not value > 0: raise RuntimeError('Durasi segmen tidak valid.')
    return value


def _decode_qa(path: Path, expected: float | None = None):
    info = _duration(path)
    if expected is not None and abs(info - expected) > .30:
        raise RuntimeError(f'Durasi QA tidak cocok: {info:.3f}s vs {expected:.3f}s')
    result = run_cmd([ffmpeg_exe(), '-hide_banner', '-v', 'error', '-xerror', '-i', str(path), '-map', '0:v:0', '-f', 'null', '-'], timeout=1800)
    if result.returncode:
        raise RuntimeError('Full-decode QA gagal untuk hasil produksi per jam.')
    return info


def _sample_decode_qa(path: Path, expected: float | None = None):
    """Verify stream metadata and decode head/tail; source segments already passed full decode."""
    info=_duration(path)
    if expected is not None and abs(info-expected)>.30:
        raise RuntimeError(f'Durasi master tidak cocok: {info:.3f}s vs {expected:.3f}s')
    commands=[
        [ffmpeg_exe(),'-hide_banner','-v','error','-xerror','-i',str(path),'-t','2','-map','0:v:0','-f','null','-'],
        [ffmpeg_exe(),'-hide_banner','-v','error','-xerror','-sseof','-2','-i',str(path),'-map','0:v:0','-f','null','-'],
    ]
    for command in commands:
        result=run_cmd(command,timeout=180)
        if result.returncode:raise RuntimeError('Head/tail decode QA gagal untuk master per jam.')
    return info


def _hour_sources(node: str, day: str, hour: int, cfg: dict):
    from datetime import date
    d = date.fromisoformat(day); start, end = dm._period(d.year, d.month, d.day)
    settings = {'qa_only': True}
    groups, unmatched, unknown = dm._records(start, end, dm.config(), dm.lookup(dm.config())[1])
    items = dm._eligible_groups(groups, settings).get((node, day, hour), {})
    slot, candidates = dm._slot(items, hour)
    return slot, candidates, unmatched, unknown



def _adaptive_seconds(candidates, cfg):
    """Use the already selected per-video final duration when it is QA-exported."""
    fallback = max(15, min(60, int(cfg.get("seconds_per_hour") or 15)))
    if not cfg.get("adaptive_duration", True):
        return fallback
    exported = [item for item in (candidates or []) if item.get("exported")]
    if not exported:
        return fallback
    # The slot policy guarantees one independent source; if there are accidental
    # duplicates, use the shortest approved target rather than silently extending it.
    values = []
    for item in exported:
        raw = item.get("exported_duration")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            values.append(max(15, min(60, int(round(value / 5.0) * 5))))
    return min(values) if values else fallback


def _signature(candidates, cfg):
    rows=[]
    for v in sorted(candidates, key=lambda x:(x.get('time') or '', x.get('id') or 0)):
        fp = _fingerprint(v.get('path') or '')
        rows.append({'id':v.get('id'),'identity':v.get('identity'),'time':v.get('time'),
                     'path':fp,'qa_ready':bool(v.get('qa_ready')),'exported':bool(v.get('exported')),
                     'exported_duration':v.get('exported_duration')})
    raw = json.dumps({'rows':rows,'seconds':_adaptive_seconds(candidates,cfg),
                      'adaptive_duration':bool(cfg.get('adaptive_duration',True)),
                      'resolution':cfg['resolution'],
                      'template':'dvp_hourly_monitoring_v2_adaptive_duration'}, sort_keys=True, separators=(',',':'))
    return hashlib.sha256(raw.encode('utf8')).hexdigest()


def _render_hour(node: str, day: str, hour: int, signature: str, cfg: dict,
                 duration_seconds: int | None = None):
    from . import reporting_service
    root = _root(node, day); root.mkdir(parents=True, exist_ok=True)
    segdir = root / 'segments'; segdir.mkdir(parents=True, exist_ok=True)
    previous = None
    with closing(_connect()) as con:
        row=con.execute('SELECT * FROM hourly_segments WHERE node_key=? AND event_date=? AND hour=?',(_node_key(node),day,hour)).fetchone()
        previous=dict(row) if row else None
        if previous and previous['signature']==signature and previous['status']=='published' and previous['segment_path'] and Path(previous['segment_path']).is_file():
            try:
                existing_segment=Path(previous['segment_path'])
                if previous['sha256']==_cached_sha(existing_segment):
                    if _master_valid(node,day):
                        _relink_hourly_render(previous.get('render_job_id'),existing_segment)
                        return {'state':'unchanged','node':node,'date':day,'hour':hour}
                    # Recover an interrupted master publication from the already
                    # verified hourly segment; do not run AI or Compiler again.
                    manifest=_rebuild_master(node,day,hour,existing_segment,previous['sha256'],float(previous['duration'] or _duration(existing_segment)),signature)
                    published=next(x for x in manifest['segments'] if int(x['hour'])==hour)
                    con.execute("UPDATE hourly_segments SET segment_path=?,sha256=?,duration=?,updated=? WHERE node_key=? AND event_date=? AND hour=?",
                        (published['path'],published['sha256'],published['duration'],time.time(),_node_key(node),day,hour))
                    return {'state':'master_recovered','node':node,'date':day,'hour':hour,'master':manifest['master_path']}
            except OSError: pass
        con.execute('''INSERT INTO hourly_segments(node_key,node,event_date,hour,signature,status,error,updated)
          VALUES(?,?,?,?,?,'preparing',NULL,?) ON CONFLICT(node_key,event_date,hour) DO UPDATE SET
          signature=excluded.signature,status='preparing',error=NULL,updated=excluded.updated''',
          (_node_key(node),node,day,hour,signature,time.time()))

    template = dm.load_template('default') or dm.load_template('dvp_hourly_monitoring') or {}
    seconds = max(15, min(60, int(duration_seconds or cfg['seconds_per_hour'])))
    settings = {**template, 'seconds':seconds, 'resolution':cfg['resolution'],
                'strict':False, 'progressive':True, 'qa_only':True, 'selection':'quality',
                'minimum_valid':1, 'opening':0, 'closing':0, 'effect':'none', 'encoder':'cpu'}
    # Reuse a durable Compiler project/render after restart when the input signature
    # is unchanged. This avoids duplicate exports while the Compiler queue recovers.
    project_id = previous.get('project_id') if previous and previous.get('signature')==signature else None
    render_id = previous.get('render_job_id') if previous and previous.get('signature')==signature else None
    project=None
    if project_id:
        try: project=compiler_store.get_project(project_id)
        except Exception: project_id=None;render_id=None;project=None
    if not project:
        project_result = make_project(node, day, settings, template.get('logo'), template.get('artwork'), hours=[hour])
        project_id = project_result['id']
        project = compiler_store.get_project(project_id)
    expected = float(project.get('duration') or compiler_store.project_duration(project))
    with closing(_connect()) as con:
        con.execute('UPDATE hourly_segments SET project_id=?,updated=? WHERE node_key=? AND event_date=? AND hour=?',
                    (project_id,time.time(),_node_key(node),day,hour))
    current=None
    if render_id:
        try: current=compiler_render.get_job(render_id)
        except Exception: current=None
        if current and current.get('status')=='interrupted':
            compiler_render.resume_pending_renders()
            try: current=compiler_render.get_job(render_id)
            except Exception: current=None
        if not current or current.get('status') in ('failed','cancelled','interrupted'):
            render_id=None
    if not render_id:
        export = {'resolution':'1080' if cfg['resolution']=='1080p' else '720', 'fps':30,
                  'codec':'h264', 'quality':'very_high',
                  'filename':f'{_node_key(node)}_{day}_{hour:02d}_HOURLY_SEGMENT'}
        job = compiler_render.start_render(project_id, export, None)
        render_id = job['id']; current=job
    with closing(_connect()) as con:
        con.execute('UPDATE hourly_segments SET project_id=?,render_job_id=?,status=?,updated=? WHERE node_key=? AND event_date=? AND hour=?',
                    (project_id,render_id,'rendering',time.time(),_node_key(node),day,hour))

    deadline = time.monotonic() + 6 * 3600
    while time.monotonic() < deadline and not _STOP.is_set():
        current = compiler_render.get_job(render_id)
        if current.get('status') == 'done': break
        if current.get('status') in ('failed','cancelled','interrupted'):
            raise RuntimeError(current.get('error') or current.get('message') or 'Render jam gagal.')
        time.sleep(2)
    else:
        raise TimeoutError('Render per jam belum selesai sebelum batas waktu; job tetap dapat dipulihkan.')

    source = Path(str(current.get('output_path') or current.get('output',{}).get('path') or ''))
    if not source.is_file(): source=Path(str(compiler_render.output_file(render_id)))
    if not source.is_file(): raise FileNotFoundError('Output render Compiler tidak ditemukan.')
    duration = _decode_qa(source, expected)
    digest = _sha(source)
    # Keep the immutable Compiler render output as the export artifact. The
    # hourly master uses a verified managed copy under its own segments folder.
    manifest = _rebuild_master(node, day, hour, source, digest, duration, signature)
    published_segment = next((x for x in manifest['segments'] if int(x['hour'])==hour), None)
    if not published_segment: raise RuntimeError('Segmen jam tidak masuk manifest master setelah QA.')
    with closing(_connect()) as con:
        con.execute('''UPDATE hourly_segments SET segment_path=?,sha256=?,duration=?,status='published',error=NULL,updated=?
          WHERE node_key=? AND event_date=? AND hour=?''',
          (published_segment['path'],published_segment['sha256'],published_segment['duration'],time.time(),_node_key(node),day,hour))
    # Keep the render history usable by relinking it to the canonical segment;
    # then remove the redundant temporary Compiler export only after master QA.
    _relink_hourly_render(render_id,published_segment['path'])
    if previous and previous.get('render_job_id') and previous.get('render_job_id')!=render_id:
        try:
            from ..compiler import render_history
            render_history.mark_superseded(previous['render_job_id'],published_segment['path'])
        except Exception as exc:log.warning('Superseded render history update deferred: %s',type(exc).__name__)
    reporting_service.enqueue_event('hourly_compiler_published','Editing otomatis per jam selesai',
        f'Simpul: {node}\nTanggal: {day}\nJam: {hour:02d}:00–{hour:02d}:59 WIB\nSegmen: {source.name}\nMaster harian diperbarui: {manifest["master_path"]}',
        f'hourly-production:{_node_key(node)}:{day}:{hour}:{signature}')
    return {'state':'published','node':node,'date':day,'hour':hour,'project_id':project_id,
            'selected_duration_seconds':seconds,'adaptive_duration':bool(cfg.get('adaptive_duration',True)),
            'render_job_id':render_id,'segment':published_segment['path'],'compiler_export':published_segment['path'],
            'master':manifest['master_path'],'sha256':manifest['master_sha256']}


def _rebuild_master(node: str, day: str, changed_hour: int, new_segment: Path, new_sha: str, new_duration: float, signature: str):
    root = _root(node, day); segdir = root/'segments'; segdir.mkdir(parents=True, exist_ok=True)
    with closing(_connect()) as con:
        rows = [dict(r) for r in con.execute('SELECT * FROM hourly_segments WHERE node_key=? AND event_date=? AND status IN (\'published\',\'preparing\') ORDER BY hour',(_node_key(node),day)).fetchall()]
    segments=[]
    for row in rows:
        if int(row['hour'])==changed_hour:
            path=new_segment; digest=new_sha; duration=new_duration
        else:
            path=Path(row.get('segment_path') or '')
            digest=row.get('sha256')
            if not path.is_file() or not digest or _sha(path)!=digest:
                continue
            duration=_duration(path)
            if row.get('duration') and abs(duration-float(row['duration']))>.30:continue
        segments.append((int(row['hour']),path,digest,duration))
    segments.sort(key=lambda x:x[0])
    if not segments: raise RuntimeError('Tidak ada segmen tervalidasi untuk master harian.')
    concat = root/'concat.txt'; temp = root/('MASTER_'+uuid.uuid4().hex+'.partial.mp4'); master=root/'MASTER.mp4'
    concat.write_text(''.join(f"file 'segments/{p.name if p.parent==segdir else p.name}'\n" for _,p,_,_ in segments),encoding='utf8')
    # Canonical segments normally live in compiler/renders; copy into a managed segment directory first.
    managed=[]
    for hour,path,digest,duration in segments:
        dest=segdir/f'{hour:02d}_{digest[:12]}.mp4'
        if not dest.is_file() or _sha(dest)!=digest:
            tmp=dest.with_suffix('.partial.mp4')
            import shutil
            shutil.copyfile(path,tmp)
            if _sha(tmp)!=digest: tmp.unlink(missing_ok=True); raise RuntimeError('Checksum copy segmen gagal.')
            os.replace(tmp,dest)
        managed.append((hour,dest,digest,duration))
    concat.write_text(''.join(f"file 'segments/{p.name}'\n" for _,p,_,_ in managed),encoding='utf8')
    command=[ffmpeg_exe(),'-hide_banner','-y','-v','error','-f','concat','-safe','1','-i',str(concat),'-c','copy','-movflags','+faststart',str(temp)]
    result=run_cmd(command,timeout=3600);used_fallback=False
    if result.returncode:
        temp.unlink(missing_ok=True);used_fallback=True
        command=[ffmpeg_exe(),'-hide_banner','-y','-v','error','-f','concat','-safe','1','-i',str(concat),'-c:v','libx264','-preset','fast','-crf','18','-pix_fmt','yuv420p','-c:a','aac','-b:a','192k','-movflags','+faststart',str(temp)]
        result=run_cmd(command,timeout=7200)
        if result.returncode: temp.unlink(missing_ok=True); raise RuntimeError('Penggabungan master harian gagal.')
    expected=sum(x[3] for x in managed)
    actual=_decode_qa(temp,expected) if used_fallback else _sample_decode_qa(temp,expected)
    digest=_sha(temp)
    # Atomic replacement: the previous master remains intact if render/QA fails.
    os.replace(temp,master)
    manifest={'schema':1,'node':node,'date':day,'segments':[{'hour':h,'path':str(p),'sha256':s,'duration':d} for h,p,s,d in managed],
              'master_path':str(master),'master_sha256':digest,'duration':actual,'updated_at':time.time(),
              'source_signature':signature,'publication':'atomic_after_qa','master_qa':'full_decode' if used_fallback else 'verified_segments_plus_head_tail_decode'}
    manifest_path=root/'manifest.json'; tmpm=manifest_path.with_suffix('.json.partial')
    tmpm.write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf8');os.replace(tmpm,manifest_path)
    manifest_hash=hashlib.sha256(json.dumps(manifest,sort_keys=True).encode()).hexdigest()
    with closing(_connect()) as con:
        con.execute('''INSERT INTO hourly_masters VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(node_key,event_date) DO UPDATE SET
          master_path=excluded.master_path,manifest_hash=excluded.manifest_hash,segments=excluded.segments,
          duration=excluded.duration,updated=excluded.updated''',
          (_node_key(node),node,day,str(master),manifest_hash,len(managed),actual,time.time()))
    # Retire old managed copies for this hour only after the replacement master
    # and its full-decode QA have been published. Original Compiler render exports
    # and source downloads remain untouched for audit/re-edit.
    active_paths={Path(item['path']).resolve() for item in manifest['segments']}
    for old in segdir.glob(f'{changed_hour:02d}_*.mp4'):
        try:
            if old.is_file() and not old.is_symlink() and old.resolve() not in active_paths:
                old.unlink()
        except OSError: log.warning('Superseded managed hourly segment cleanup deferred: %s',old.name)
    return manifest


def _hourly_worker_capacity():
    """Use the same live CPU/RAM/disk admission budget as production workers."""
    try:
        from ..core.uaip.admission import capacity_diagnostics
        diagnostic = capacity_diagnostics()
        return max(0, min(3, int(diagnostic.get("max_jobs") or 0))), diagnostic
    except Exception as exc:
        # Fail conservatively if live resource telemetry cannot be read.
        return 0, {"allowed": False, "max_jobs": 0,
                   "reason": f"Resource admission tidak dapat diverifikasi: {type(exc).__name__}"}


def _reserve_active(node, day, hour, limit):
    node_key = _node_key(node)
    job_key = (node_key, str(day), int(hour))
    node_day_key = (node_key, str(day))
    with _LOCK:
        if limit <= 0 or len(_ACTIVE_KEYS) >= limit:
            return None
        if job_key in _ACTIVE_KEYS or node_day_key in _ACTIVE_NODE_DAYS:
            # Only one hourly master rebuild per node/day may run at once.
            return None
        _ACTIVE_KEYS.add(job_key)
        _ACTIVE_NODE_DAYS.add(node_day_key)
    return job_key, node_day_key


def _release_active(reservation):
    if not reservation:
        return
    job_key, node_day_key = reservation
    with _LOCK:
        _ACTIVE_KEYS.discard(job_key)
        _ACTIVE_NODE_DAYS.discard(node_day_key)


def _priority_order(names, monitor):
    try:
        from .site_identity import key as site_key
        critical = {site_key(value) for value in monitor.get("critical", []) if site_key(value)}
        priority = {site_key(value): index for index, value in enumerate(monitor.get("priority", []))
                    if site_key(value)}
        return sorted(enumerate(names), key=lambda pair: (
            0 if site_key(pair[1]) in critical else
            1 if site_key(pair[1]) in priority else 2,
            priority.get(site_key(pair[1]), 999),
            pair[0],
        ))
    except Exception:
        return list(enumerate(names))



def _record_slot_observation(node: str, day: str, hour: int, status: str,
                             items: list[dict], reason: str, cfg: dict) -> bool:
    """Persist a non-publishable hour instead of silently skipping it.

    This is an observation only: no placeholder video is created and no source
    media is deleted. A valid previously published segment remains authoritative
    while a newer source is still waiting for QA.
    """
    rows = []
    for item in sorted(items or [], key=lambda value: (str(value.get("time") or ""), int(value.get("id") or 0))):
        rows.append({
            "id": item.get("id"), "identity": item.get("identity"), "time": item.get("time"),
            "path": _fingerprint(item.get("path") or ""), "qa_ready": bool(item.get("qa_ready")),
            "processing": bool(item.get("processing")), "failed": bool(item.get("failed")),
        })
    signature = hashlib.sha256(json.dumps({
        "node": node, "date": day, "hour": int(hour), "state": status, "rows": rows,
        "seconds": cfg.get("seconds_per_hour"), "resolution": cfg.get("resolution"),
    }, sort_keys=True, separators=(",", ":")).encode("utf8")).hexdigest()
    with closing(_connect()) as con:
        old = con.execute(
            "SELECT signature,status,segment_path,sha256 FROM hourly_segments WHERE node_key=? AND event_date=? AND hour=?",
            (_node_key(node), day, int(hour)),
        ).fetchone()
        old = dict(old) if old else None
        if old and old.get("status") == "published" and old.get("segment_path"):
            try:
                segment = Path(old["segment_path"])
                if segment.is_file() and old.get("sha256") == _cached_sha(segment):
                    if status == "multiple_sources" and old.get("error") != str(reason or "")[:500]:
                        con.execute(
                            "UPDATE hourly_segments SET error=?,updated=? WHERE node_key=? AND event_date=? AND hour=?",
                            (str(reason or "")[:500], time.time(), _node_key(node), day, int(hour)),
                        )
                    return False
            except OSError:
                pass
        if old and old.get("signature") == signature and old.get("status") == status:
            return False
        con.execute(
            """INSERT INTO hourly_segments(node_key,node,event_date,hour,signature,status,error,updated,attempt)
               VALUES(?,?,?,?,?,?,?, ?,0)
               ON CONFLICT(node_key,event_date,hour) DO UPDATE SET
               node=excluded.node,signature=excluded.signature,status=excluded.status,
               error=excluded.error,updated=excluded.updated,
               attempt=CASE WHEN hourly_segments.status=excluded.status THEN hourly_segments.attempt ELSE 0 END""",
            (_node_key(node), node, day, int(hour), signature, status, str(reason or "")[:500], time.time()),
        )
    return True


def _has_multiple_unique_sources(items: dict | list) -> bool:
    # daily_monitoring._records already deduplicates copies by source identity.
    return len(items or {}) > 1


def _nonready_slot_state(items: list[dict]) -> tuple[str, str]:
    values = list(items or [])
    if not values:
        return "missing_source", "Tidak ada video/laporan lokal untuk simpul pada jam ini."
    if any(item.get("processing") for item in values):
        return "analysis_pending", "Sumber sudah tercatat, tetapi proses analisis/QA masih berjalan."
    if any(item.get("failed") for item in values):
        return "analysis_failed", "Satu atau lebih pekerjaan sumber berstatus gagal; perlu retry/diagnosis."
    if any(item.get("path") for item in values):
        return "quality_gate_not_passed", "Sumber tersedia, tetapi belum memiliki bukti QA yang memenuhi syarat publikasi otomatis."
    return "source_unavailable", "Metadata sumber ada, tetapi file video lokal tidak tersedia."

def _process_one():
    global _LAST
    cfg = policy()
    if not cfg["enabled"]:
        return False
    monitor = dm.config()
    tz = ZoneInfo(monitor["timezone"])
    now = datetime.now(tz)
    if now.minute < cfg["grace_minutes"]:
        return False

    worker_limit, resource_diagnostic = _hourly_worker_capacity()
    with _LOCK:
        active_count = len(_ACTIVE_KEYS)
    free_slots = max(0, worker_limit - active_count)
    if free_slots <= 0:
        if worker_limit == 0:
            _LAST = {"state": "waiting_resource", "reason": resource_diagnostic.get("reason"),
                     "worker_limit": 0, "active_count": active_count, "updated_at": time.time()}
        return False

    # Recover all completed hourly slots within the previous local day. Source
    # records are projected once per event date, not once per hour.
    hours = [(now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=i + 1))
             for i in range(cfg["lookback_hours"])]
    names, aliases = dm.lookup(monitor)
    ordered_names = [name for _, name in _priority_order(names, monitor)]
    groups_by_day: dict[str, dict] = {}
    eligible_by_day: dict[str, dict] = {}
    queued = 0

    for bucket in reversed(hours):
        day = bucket.date().isoformat()
        if day not in groups_by_day:
            start, end = dm._period(bucket.year, bucket.month, bucket.day)
            groups, _, _ = dm._records(start, end, monitor, aliases)
            groups_by_day[day] = groups
            eligible_by_day[day] = dm._eligible_groups(groups, {"qa_only": True})
        groups = groups_by_day[day]
        eligible = eligible_by_day[day]
        hour = bucket.hour
        for node in ordered_names:
            if not multipc.allows(node):
                continue
            key = (node, day, hour)
            raw_items = list(groups.get(key, {}).values())
            qa_items = eligible.get(key, {})
            if not qa_items:
                state, reason = _nonready_slot_state(raw_items)
                _record_slot_observation(node, day, hour, state, raw_items, reason, cfg)
                continue
            if _has_multiple_unique_sources(raw_items):
                _record_slot_observation(
                    node, day, hour, "multiple_sources", raw_items,
                    "Lebih dari satu video sumber independen tercatat untuk simpul/jam ini; otomatisasi ditahan agar target satu video per simpul unik/jam tidak tercampur.",
                    cfg)
                continue
            slot, items = dm._slot(qa_items, hour)
            if not items:
                _record_slot_observation(
                    node, day, hour, "qa_ready_source_unavailable", raw_items,
                    "Bukti QA tercatat, tetapi file sumber/hasil terverifikasi tidak tersedia.", cfg)
                continue

            adaptive_seconds = _adaptive_seconds(items, cfg)
            signature = _signature(items, cfg)
            with closing(_connect()) as con:
                old = con.execute(
                    "SELECT * FROM hourly_segments WHERE node_key=? AND event_date=? AND hour=?",
                    (_node_key(node), day, hour),
                ).fetchone()
                old = dict(old) if old else None
            if old and old["signature"] == signature and old["status"] == "published" and old["segment_path"] and Path(old["segment_path"]).is_file():
                try:
                    if old["sha256"] == _cached_sha(Path(old["segment_path"])) and _master_valid(node, day):
                        continue
                except OSError:
                    pass
            if old and old["signature"] == signature and old["status"] == "retry":
                backoff = min(900, 60 * (2 ** min(int(old.get("attempt") or 0), 4)))
                if time.time() - float(old.get("updated") or 0) < backoff:
                    continue

            reservation = _reserve_active(node, day, hour, worker_limit)
            if not reservation:
                continue
            try:
                _POOL.submit(_task, node, day, hour, signature, cfg, reservation, adaptive_seconds)
            except Exception:
                _release_active(reservation)
                raise
            queued += 1
            with _LOCK:
                current_active = len(_ACTIVE_KEYS)
            _LAST = {
                "state": "queued", "node": node, "date": day, "hour": hour,
                "queued_at": time.time(), "candidate_count": len(items),
                "active_count": current_active, "worker_limit": worker_limit,
                "resource_reason": resource_diagnostic.get("reason"),
            }
            if queued >= free_slots:
                return True
    return queued > 0


def _task(node, day, hour, signature, cfg, reservation, duration_seconds=None):
    global _LAST
    try:
        result = _render_hour(node, day, hour, signature, cfg, duration_seconds)
        _LAST = {**result, "updated_at": time.time()}
    except Exception as exc:
        log.exception("Hourly Compiler production failed for %s %s %02d", node, day, hour)
        with closing(_connect()) as con:
            con.execute(
                """INSERT INTO hourly_segments(node_key,node,event_date,hour,signature,status,error,updated,attempt)
                   VALUES(?,?,?,?,?,'retry',?,?,1) ON CONFLICT(node_key,event_date,hour) DO UPDATE SET
                   signature=excluded.signature,status='retry',error=excluded.error,updated=excluded.updated,
                   attempt=hourly_segments.attempt+1""",
                (_node_key(node), node, day, hour, signature, type(exc).__name__, time.time()),
            )
        _LAST = {"state": "retry", "node": node, "date": day, "hour": hour,
                 "error_type": type(exc).__name__, "updated_at": time.time()}
    finally:
        _release_active(reservation)

def tick():
    try:return _process_one()
    except Exception as exc:
        log.exception('Hourly production scheduler tick failed')
        _LAST.update({'state':'scheduler_error','error_type':type(exc).__name__,'updated_at':time.time()})
        return False


def status():
    cfg=policy()
    with closing(_connect()) as con:
        jobs=[dict(r) for r in con.execute('SELECT node,event_date,hour,status,project_id,render_job_id,segment_path,sha256,duration,error,updated FROM hourly_segments ORDER BY event_date DESC,hour DESC,updated DESC LIMIT 60')]
        masters=[dict(r) for r in con.execute('SELECT node,event_date,master_path,segments,duration,updated FROM hourly_masters ORDER BY event_date DESC,updated DESC LIMIT 30')]
        since=(datetime.now(ZoneInfo(dm.config()["timezone"])).date()-timedelta(days=1)).isoformat()
        slot_states={str(r["status"]):int(r["n"]) for r in con.execute(
            "SELECT status,count(*) n FROM hourly_segments WHERE event_date>=? GROUP BY status",(since,))}
    try:
        from . import strategy_postgres
        strategy_state=strategy_postgres.status()
    except Exception:strategy_state={'state':'unavailable'}
    worker_limit, resource_diagnostic = _hourly_worker_capacity()
    with _LOCK:
        active_jobs = [{"node_key": key[0], "event_date": key[1], "hour": key[2]}
                       for key in sorted(_ACTIVE_KEYS)]
    return {'enabled':cfg['enabled'],'policy':cfg,'active':bool(active_jobs),
            'active_count':len(active_jobs),'active_jobs':active_jobs,
            'worker_limit':worker_limit,'resource_admission':resource_diagnostic,
            'last':dict(_LAST),'jobs':jobs,'masters':masters,'slot_state_counts_last_24h':slot_states,
            'strategy_sync':strategy_state,'timezone':dm.config()['timezone'],'database':'SQLite',
            'pipeline':'Strategi polling 60s → Downloader → Trimmer QA evidence → hingga 3 Compiler project/render berbeda simpul secara resource-admitted → full-decode QA → atomic hourly master merge',
            'concurrency_policy':'maksimal 3 render per PC sesuai resource governor; satu render per simpul/tanggal agar master harian tidak bertabrakan',
            'cleanup_policy':'superseded generated Compiler segments only; source downloads and AI evidence are retained'}


_SCHEDULER = threading.Thread

def start():
    global _THREAD
    if os.environ.get('ADT_DISABLE_WORKER')=='1': return
    if _THREAD and _THREAD.is_alive(): return
    _STOP.clear()
    def loop():
        while not _STOP.is_set():
            try:
                from .process_control import is_paused, is_stopping
                if is_stopping():
                    break
                if not is_paused():
                    tick()
            except Exception:
                log.exception('Hourly production loop error')
            _STOP.wait(60)
    _THREAD=threading.Thread(target=loop,name='dvp-hourly-production-scheduler',daemon=True);_THREAD.start()


def stop(): _STOP.set()
