"""Durable operational reporting through Telegram Bot API.

Creates separate ZIP bundles for downloads, Trimmer evidence, editing exports and
hourly outputs. Events are persisted in the UAIP SQLite database and retried
with bounded backoff. Source files are copied into ZIPs; this service never
removes or rewrites original media/evidence.
"""
from __future__ import annotations
import hashlib, json, os, re, time, zipfile, threading, logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from ..core.config import paths
from ..core.uaip import store

log=logging.getLogger('dvp.reporting')
def _timezone_name():
    try:
        from . import daily_monitoring
        return str(daily_monitoring.config().get('timezone') or 'Asia/Jakarta')
    except Exception:return 'Asia/Jakarta'


def _kind_roots():
    # Keep the public export roots disjoint: an hourly master must never be
    # duplicated into the general editing ZIP, and downloader archives must
    # never absorb Compiler projects. Legacy hourly output is handled explicitly
    # in _safe_files so it remains reportable during migration.
    return {
        'downloads':[paths.download_results,paths.data/'youtube_downloads',paths.data/'downloader'],
        'trimmer':[paths.trimmer_results,paths.trimmer_evidence,paths.trimmer_manifests,
                   paths.data/'intelligence'/'traffic_reports',paths.data/'intelligence'/'ai_analysis_previews',paths.data/'evidence'/'trimmer'],
        'editing':[paths.exports/'compiler',paths.projects,paths.compiler_results,paths.data/'compiler'/'renders'],
        'hourly':[paths.exports/'hourly'],
    }

VIDEO_EXT={'.mp4','.mov','.mkv','.m4v','.avi','.ts','.mxf','.webm'}
ALLOWED_EXT=VIDEO_EXT|{'.json','.csv','.jpg','.jpeg','.png','.xlsx','.pdf','.txt'}
MAX_TELEGRAM_BYTES=48*1024*1024


def _schema(con):
    con.executescript('''
    CREATE TABLE IF NOT EXISTS dvp_telegram_outbox(
      id TEXT PRIMARY KEY,event_type TEXT NOT NULL,title TEXT NOT NULL,message TEXT NOT NULL,
      state TEXT NOT NULL DEFAULT 'pending',attempt INTEGER NOT NULL DEFAULT 0,
      next_attempt REAL NOT NULL DEFAULT 0,created_at REAL NOT NULL,updated_at REAL NOT NULL,
      sent_at REAL,dedupe_key TEXT UNIQUE,last_error TEXT);
    CREATE INDEX IF NOT EXISTS ix_dvp_telegram_outbox_due ON dvp_telegram_outbox(state,next_attempt,created_at);
    CREATE TABLE IF NOT EXISTS dvp_reporting_runs(
      bucket TEXT NOT NULL,kind TEXT NOT NULL,state TEXT NOT NULL,attempt INTEGER NOT NULL DEFAULT 0,
      path TEXT,files INTEGER NOT NULL DEFAULT 0,bytes INTEGER NOT NULL DEFAULT 0,
      next_attempt REAL NOT NULL DEFAULT 0,updated_at REAL NOT NULL,last_error TEXT,
      PRIMARY KEY(bucket,kind));
    ''')


def enqueue_event(event_type:str,title:str,message:str,dedupe_key:str|None=None):
    """Persist an operational alert; no network request occurs in the caller."""
    typ=re.sub(r'[^a-z0-9_.-]','_',str(event_type).lower())[:64] or 'system'
    title=str(title or 'DVP').strip()[:140]
    msg=str(message or '').strip()[:2800]
    if not msg:return {'queued':False,'reason':'empty_message'}
    dedupe=dedupe_key or hashlib.sha256((typ+'|'+title+'|'+msg).encode('utf8')).hexdigest()
    now=time.time();ident=hashlib.sha256((dedupe+'|'+typ).encode('utf8')).hexdigest()
    with store.connect() as con:
        _schema(con)
        con.execute('''INSERT OR IGNORE INTO dvp_telegram_outbox
          (id,event_type,title,message,state,attempt,next_attempt,created_at,updated_at,dedupe_key)
          VALUES(?,?,?,?, 'pending',0,0,?,?,?)''',(ident,typ,title,msg,now,now,dedupe))
    return {'queued':True,'id':ident}


def outbox_status():
    with store.connect() as con:
        _schema(con)
        rows=con.execute('SELECT state,count(*) n FROM dvp_telegram_outbox GROUP BY state').fetchall()
        return {r['state']:int(r['n']) for r in rows}


def flush_events(limit:int=10):
    from . import telegram_alerts
    if not telegram_alerts.status().get('configured') or not telegram_alerts.status().get('enabled'):
        return {'sent':0,'pending':sum(outbox_status().values()),'reason':'telegram_not_configured'}
    now=time.time();sent=0
    with store.connect() as con:
        _schema(con)
        rows=con.execute("SELECT * FROM dvp_telegram_outbox WHERE state IN ('pending','retry') AND next_attempt<=? ORDER BY created_at LIMIT ?",(now,max(1,min(50,int(limit))))).fetchall()
    for row in rows:
        text=f"DVP · {row['title']}\nJenis: {row['event_type']}\nWaktu: {datetime.fromtimestamp(row['created_at']).astimezone().isoformat(timespec='seconds')}\n\n{row['message']}"
        ok=telegram_alerts.send(text)
        with store.connect() as con:
            _schema(con)
            if ok:
                con.execute("UPDATE dvp_telegram_outbox SET state='sent',sent_at=?,updated_at=?,last_error=NULL WHERE id=?",(time.time(),time.time(),row['id']));sent+=1
            else:
                attempt=int(row['attempt'])+1;delay=min(3600,30*(2**min(attempt-1,7)))
                con.execute("UPDATE dvp_telegram_outbox SET state='retry',attempt=?,next_attempt=?,updated_at=?,last_error='telegram_send_failed' WHERE id=?",(attempt,time.time()+delay,time.time(),row['id']))
    return {'sent':sent,'pending':sum(outbox_status().values())}


def _safe_files(kind:str,since:float|None=None,until:float|None=None):
    roots=_kind_roots()
    if kind not in roots:raise ValueError('Jenis paket tidak dikenal')
    result=[];seen=set()
    selected_roots=list(roots[kind])
    # Include pre-Rev135.23 hourly artifacts without making the general editing
    # root recursive over the hourly subtree.
    if kind=='hourly':
        selected_roots.append(paths.compiler_results/'hourly')
    legacy_hourly=(paths.compiler_results/'hourly').resolve()
    for root in selected_roots:
        if not root.exists() or root.is_symlink():continue
        for base,dirs,files in os.walk(root,followlinks=False):
            dirs[:]=[d for d in dirs if not (Path(base)/d).is_symlink()]
            for filename in files:
                p=Path(base)/filename
                try:
                    if p.is_symlink() or p.suffix.lower() not in ALLOWED_EXT:continue
                    rp=p.resolve();rr=root.resolve()
                    if not rp.is_relative_to(rr):continue
                    # Legacy compiler_results contains both general edits and
                    # hourly output. Exclude hourly subtree from editing bundles.
                    if kind=='editing' and rp.is_relative_to(legacy_hourly):continue
                    st=rp.stat()
                    if since is not None and st.st_mtime<since:continue
                    if until is not None and st.st_mtime>=until:continue
                    if st.st_size<=0 or rp in seen:continue
                    seen.add(rp);result.append((rr,rp,st.st_size,st.st_mtime))
                except OSError:continue
    return result


def build_bundle(kind:str,since:float|None=None,until:float|None=None):
    files=_safe_files(kind,since,until)
    if not files:raise ValueError('Belum ada file yang memenuhi periode paket')
    outdir=paths.exports/'bundles';outdir.mkdir(parents=True,exist_ok=True)
    stamp=datetime.now().strftime('%Y%m%d_%H%M%S');name=f'DVP_{kind}_{stamp}.zip';dest=outdir/name
    manifest=[];used=set()
    tmp=dest.with_suffix('.zip.partial')
    try:
        with zipfile.ZipFile(tmp,'w',allowZip64=True) as z:
            for root,p,size,mtime in files:
                rel=(Path(root.name)/p.relative_to(root)).as_posix()
                if rel in used:rel=f"{hashlib.sha256(str(p).encode()).hexdigest()[:8]}_{p.name}"
                used.add(rel)
                z.write(p,rel,compress_type=zipfile.ZIP_STORED if p.suffix.lower() in VIDEO_EXT else zipfile.ZIP_DEFLATED)
                manifest.append({'path':rel,'bytes':size,'mtime':datetime.fromtimestamp(mtime,timezone.utc).isoformat()})
            z.writestr('manifest.json',json.dumps({'kind':kind,'created_at':datetime.now(timezone.utc).isoformat(),'files':manifest},ensure_ascii=False,indent=2))
        os.replace(tmp,dest)
    finally:tmp.unlink(missing_ok=True)
    return {'path':str(dest),'filename':name,'kind':kind,'files':len(manifest),'bytes':dest.stat().st_size}


def hourly_bundle():return build_bundle('hourly',time.time()-3600)


def _send_bundle_telegram(path:str,caption:str,*,group_only:bool=False)->tuple[bool,str|None]:
    """Send a ZIP directly or as ordered binary parts below Telegram's Bot API cap.

    Large ZIP parts are not individually extractable. The caption includes the
    reconstruction instruction; original ZIP remains in the local bundle folder.
    """
    from . import telegram_alerts
    source=Path(path)
    if not source.is_file():return False,'bundle_missing'
    sender = telegram_alerts.send_document_to_group if group_only else telegram_alerts.send_document
    if source.stat().st_size<=MAX_TELEGRAM_BYTES:
        return bool(sender(str(source),caption=caption)),None
    part_size=40*1024*1024
    count=(source.stat().st_size+part_size-1)//part_size
    parts=[]
    try:
        with source.open('rb') as stream:
            for index in range(count):
                part=source.with_name(source.name+f'.part{index+1:03d}')
                remaining=part_size
                with part.open('wb') as output:
                    while remaining:
                        chunk=stream.read(min(1024*1024,remaining))
                        if not chunk:break
                        output.write(chunk);remaining-=len(chunk)
                if part.stat().st_size<=0 or part.stat().st_size>MAX_TELEGRAM_BYTES:return False,'bundle_split_failed'
                parts.append(part)
        for index,part in enumerate(parts,1):
            note=f"{caption} · Bagian {index}/{len(parts)} · Gabungkan semua bagian berurutan menjadi {source.name} sebelum digunakan."
            if not sender(str(part),caption=note[:900]):return False,'telegram_part_send_failed'
        return True,None
    except OSError:return False,'bundle_split_failed'
    finally:
        for part in parts:
            try: part.unlink(missing_ok=True)
            except OSError: pass


def _hourly_kind(bucket:str,kind:str,now:float):
    from . import telegram_alerts
    with store.connect() as con:
        _schema(con);row=con.execute('SELECT * FROM dvp_reporting_runs WHERE bucket=? AND kind=?',(bucket,kind)).fetchone()
    if row and row['state']=='sent':return {'kind':kind,'state':'sent','skipped':True}
    if row and row['next_attempt']>now:return {'kind':kind,'state':row['state'],'retry_at':row['next_attempt']}
    # Each hour is keyed by local wall-clock hour. The rolling 60-minute
    # window ends at the actual attempt time, so exports completed shortly after
    # the hour boundary are included by the first due retry instead of waiting
    # for the next full reporting cycle.
    since=now-3600
    until=now+1
    try:
        saved_path=Path(row['path']) if row and row['path'] else None
        if saved_path and saved_path.is_file():
            result={'path':str(saved_path),'filename':saved_path.name,'kind':kind,'files':int(row['files'] or 0),'bytes':saved_path.stat().st_size}
        else:
            result=build_bundle(kind,since,until)
    except ValueError:
        with store.connect() as con:
            _schema(con);con.execute("INSERT INTO dvp_reporting_runs(bucket,kind,state,next_attempt,updated_at) VALUES(?,?,'empty',?,?) ON CONFLICT(bucket,kind) DO UPDATE SET state='empty',next_attempt=excluded.next_attempt,updated_at=excluded.updated_at",(bucket,kind,now+300,now))
        return {'kind':kind,'state':'empty'}
    ok=False;reason='telegram_not_configured'
    if telegram_alerts.status().get('configured') and telegram_alerts.status().get('enabled'):
        ok,reason=_send_bundle_telegram(result['path'],f"DVP · Paket {kind} · {result['files']} file · {datetime.fromtimestamp(now,ZoneInfo(_timezone_name())).strftime('%d/%m/%Y %H:%M')}")
        if ok:reason=None
    attempt=(int(row['attempt'])+1) if row else 1
    state='sent' if ok else 'retry'
    with store.connect() as con:
        _schema(con)
        con.execute('''INSERT INTO dvp_reporting_runs(bucket,kind,state,attempt,path,files,bytes,next_attempt,updated_at,last_error)
          VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(bucket,kind) DO UPDATE SET state=excluded.state,attempt=excluded.attempt,
          path=excluded.path,files=excluded.files,bytes=excluded.bytes,next_attempt=excluded.next_attempt,
          updated_at=excluded.updated_at,last_error=excluded.last_error''',
          (bucket,kind,state,attempt,result['path'],result['files'],result['bytes'],now+min(1800,60*2**min(attempt,4)),now,reason))
    if not ok:
        enqueue_event('report_bundle_pending',f'Paket {kind} belum terkirim',f"Paket telah dibuat dan disimpan lokal: {result['filename']} ({result['bytes']} byte). Penyebab: {reason}. Sistem akan mencoba kembali jika memungkinkan.",f'{bucket}:{kind}:{reason}')
    return {**result,'state':state,'reason':reason}


_HOURLY_STOP=threading.Event();_HOURLY_THREAD=None

def start_hourly_scheduler():
    global _HOURLY_THREAD
    if _HOURLY_THREAD and _HOURLY_THREAD.is_alive():return
    _HOURLY_STOP.clear()
    def run():
        last_bucket=None
        while not _HOURLY_STOP.wait(60):
            now=time.time();local=datetime.fromtimestamp(now,ZoneInfo(_timezone_name()))
            bucket=local.strftime('%Y%m%d_%H')
            try:
                flush_events(10)
                # Run at minute 5, and continue retries for the same bucket every 60s.
                if local.minute>=5 and bucket!=last_bucket:
                    for kind in ('downloads','trimmer','editing','hourly'):
                        try:_hourly_kind(bucket,kind,now)
                        except Exception:log.exception('Hourly %s package failed',kind)
                    last_bucket=bucket
                elif local.minute>=5 and bucket==last_bucket:
                    # Retry only runs that are not sent/empty and are due; the next scheduler pass is bounded to one minute.
                    with store.connect() as con:
                        _schema(con);due=con.execute("SELECT kind FROM dvp_reporting_runs WHERE bucket=? AND state IN ('retry','empty') AND next_attempt<=?",(bucket,now)).fetchall()
                    for row in due:
                        try:_hourly_kind(bucket,row['kind'],now)
                        except Exception:log.exception('Hourly retry %s failed',row['kind'])
            except Exception:log.exception('Telegram reporting scheduler failed')
    _HOURLY_THREAD=threading.Thread(target=run,name='dvp-telegram-reporting',daemon=True);_HOURLY_THREAD.start()


def stop_hourly_scheduler():_HOURLY_STOP.set()


def status():
    with store.connect() as con:
        _schema(con)
        outbox={r['state']:int(r['n']) for r in con.execute('SELECT state,count(*) n FROM dvp_telegram_outbox GROUP BY state')}
        runs=[dict(r) for r in con.execute('SELECT bucket,kind,state,attempt,files,bytes,updated_at,last_error FROM dvp_reporting_runs ORDER BY bucket DESC,kind LIMIT 12')]
    return {'outbox':outbox,'runs':runs,'schedule':'hourly_at_minute_05_with_rolling_60m_retry','channels':['telegram_bot'],'database':'SQLite'}
