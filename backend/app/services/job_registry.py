"""Single-authority SQLite job registry. Workers exchange signed envelopes, not DB files.
Selected Compiler project failover consumes verified snapshots under fenced leases.
No execution grant when coordinator is unavailable. Every mutation checks the fence.
"""
import sqlite3,time,re,json,uuid,platform,subprocess,threading,copy
from contextlib import contextmanager
from ..core.config import paths
from . import multipc as m,cluster_continuity as cc

LEASE=120
_RESTORED_FENCE={}
_PROCESS_LOCK=threading.RLock()
_CAPABILITY_LOCK=threading.Lock()
_CAPABILITY_CACHE=None
_CAPABILITY_CACHE_AT=0.0
_CAPABILITY_CACHE_WALL_AT=0.0
_CAPABILITY_CACHE_TTL=300.0
ID=re.compile(r'[a-zA-Z0-9_-]{1,100}\Z')
SHA=re.compile(r'[0-9a-f]{64}\Z')
@contextmanager
def transaction():
    p=paths.data/'database'/'cluster_jobs.sqlite3';p.parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(p,timeout=5,isolation_level=None);con.row_factory=sqlite3.Row
    try:
        con.execute('PRAGMA journal_mode=WAL');con.execute('PRAGMA synchronous=FULL')
        con.execute("CREATE TABLE IF NOT EXISTS jobs(epoch TEXT,id TEXT,origin TEXT,project TEXT,manifest TEXT,executor TEXT,fence INTEGER NOT NULL DEFAULT 0,expires REAL NOT NULL DEFAULT 0,state TEXT NOT NULL,checkpoint TEXT,updated REAL NOT NULL,requirements TEXT NOT NULL DEFAULT '{}',PRIMARY KEY(epoch,id))")
        columns={r['name'] for r in con.execute('PRAGMA table_info(jobs)')}
        if 'requirements' not in columns:con.execute("ALTER TABLE jobs ADD COLUMN requirements TEXT NOT NULL DEFAULT '{}'")
        con.execute('CREATE TABLE IF NOT EXISTS responses(epoch TEXT,request_id TEXT,result TEXT,PRIMARY KEY(epoch,request_id))')
        con.execute('BEGIN IMMEDIATE');yield con;con.commit()
    except BaseException:con.rollback();raise
    finally:con.close()

def process(cfg,request,now=None):
    from . import coordinator_lease
    if not coordinator_lease.is_authority(cfg):raise ValueError('PC ini tidak memegang lease koordinator aktif.')
    authority=coordinator_lease.current(cfg)
    if int(request.get('coordinator_fence') or 0)!=int(authority.get('fence') or 0):
        raise ValueError('Fencing token koordinator sudah berubah; kirim ulang melalui authority aktif.')
    now=time.time() if now is None else now;epoch=cfg['epoch'];members=cfg['manifest']['members'];actor=request.get('actor');jid=request.get('job_id');rid=request.get('request_id');op=request.get('op')
    if actor not in members or not ID.fullmatch(str(jid or '')) or not ID.fullmatch(str(rid or '')):raise ValueError('Identitas registry tidak valid.')
    with transaction() as c:
        old=c.execute('SELECT result FROM responses WHERE epoch=? AND request_id=?',(epoch,rid)).fetchone()
        if old:return json.loads(old[0])
        row=c.execute('SELECT * FROM jobs WHERE epoch=? AND id=?',(epoch,jid)).fetchone()
        if op=='register':
            project=request.get('project');manifest=request.get('manifest');requirements=request.get('requirements') or {}
            if not ID.fullmatch(str(project or '')) or not SHA.fullmatch(str(manifest or '')) or not isinstance(requirements,dict):raise ValueError('Snapshot atau persyaratan job belum valid.')
            requirements_json=json.dumps(requirements,sort_keys=True,separators=(',',':'))
            if row and (row['origin']!=actor or row['manifest']!=manifest or row['project']!=project):raise ValueError('Job ID telah digunakan oleh snapshot lain.')
            if not row:c.execute("INSERT INTO jobs(epoch,id,origin,project,manifest,state,updated,requirements) VALUES(?,?,?,?,?,'queued',?,?)",(epoch,jid,actor,project,manifest,now,requirements_json))
            elif row['requirements'] in ('{}','') and requirements_json!='{}':c.execute('UPDATE jobs SET requirements=?,updated=? WHERE epoch=? AND id=?',(requirements_json,now,epoch,jid))
        else:
            if not row:raise ValueError('Job tidak dikenal.')
            if op=='claim':
                if row['state'] not in ('queued','running') or row['expires']>now:raise ValueError('Lease masih berlaku atau job sudah selesai.')
                if request.get('manifest')!=row['manifest']:raise ValueError('Fingerprint snapshot berbeda.')
                # A peer may claim only when its signed hardware/runtime report satisfies
                # the immutable requirements captured by the owner at registration.
                if actor!=row['origin']:
                    requirements=json.loads(row['requirements'] or '{}')
                    report=request.get('capabilities')
                    ok,reason=compatibility_check(requirements,report)
                    if not ok:raise ValueError('Hardware/dependency tidak kompatibel: '+reason)
                # The current origin has priority; peers must have a verified replica before claiming.
                if actor!=row['origin']:
                    # Actual receipt from project transfer, not an assertion supplied by caller.
                    from .project_transfer import _manifest
                    transfer=request.get('transfer_id')
                    p,b=_manifest(cfg,transfer);receipt=cc.verified(p/'receipt.json',cfg)
                    if b['sender']!=row['origin'] or b['target']!=actor or b['project']['id']!=row['project'] or not receipt or receipt.get('target')!=actor or receipt.get('manifest_hmac')!=m._sign(b,cfg) or row['manifest']!=m._sign(b,cfg):raise ValueError('Replica dan receipt tidak cocok dengan job.')
                    # A fresh origin heartbeat prevents takeover. Unknown is not offline.
                    hb=cc.verified(cc.root(cfg)/'heartbeat'/(row['origin']+'.json'),cfg)
                    if not hb or hb.get('pc')!=row['origin'] or now-float(hb['at'])<=cc.STALE:raise ValueError('Owner belum terverifikasi stale.')
                    if requirements.get('task')=='compiler_render':
                        candidates=eligible_successors(cfg,row['origin'],requirements,now=now,
                                                       actor=actor,actor_capabilities=report)
                        candidate=candidates[0]['pc'] if candidates else None
                    else:
                        # Legacy/non-render registry records retain ordered-ring behavior.
                        def online(pc):
                            peer_hb=cc.verified(cc.root(cfg)/'heartbeat'/(pc+'.json'),cfg)
                            return peer_hb is not None and peer_hb.get('pc')==pc and -15<=now-float(peer_hb['at'])<=cc.STALE
                        candidate=next((x for x in cc.successors(cfg,row['origin']) if online(x)),None)
                    if candidate!=actor:
                        raise ValueError('PC ini bukan kandidat failover paling sesuai; kandidat aktif: '+(candidate or 'tidak ada'))
                c.execute("UPDATE jobs SET executor=?,fence=fence+1,expires=?,state='running',updated=? WHERE epoch=? AND id=?",(actor,now+LEASE,now,epoch,jid))
            elif op in ('renew','checkpoint','finish','release'):
                if row['state']!='running' or row['executor']!=actor or row['fence']!=request.get('fence') or row['expires']<=now:raise ValueError('Lease kedaluwarsa atau fencing token tidak berlaku.')
                if op=='checkpoint':
                    cp=request.get('checkpoint');
                    if not SHA.fullmatch(str(cp or '')):raise ValueError('Checksum checkpoint tidak valid.')
                    c.execute('UPDATE jobs SET checkpoint=?,updated=? WHERE epoch=? AND id=?',(cp,now,epoch,jid))
                elif op=='renew':c.execute('UPDATE jobs SET expires=?,updated=? WHERE epoch=? AND id=?',(now+LEASE,now,epoch,jid))
                elif op=='release':c.execute("UPDATE jobs SET state='queued',expires=0,updated=? WHERE epoch=? AND id=?",(now,epoch,jid))
                else:
                    # Registry records completion only; it cannot authorize publication of unverified output.
                    if not SHA.fullmatch(str(request.get('checkpoint') or '')):raise ValueError('Checksum hasil wajib.')
                    c.execute("UPDATE jobs SET state='done',expires=0,checkpoint=?,updated=? WHERE epoch=? AND id=?",(request['checkpoint'],now,epoch,jid))
            else:raise ValueError('Operasi registry tidak dikenal.')
        result=dict(c.execute('SELECT * FROM jobs WHERE epoch=? AND id=?',(epoch,jid)).fetchone())
        c.execute('INSERT INTO responses VALUES(?,?,?)',(epoch,rid,json.dumps(result)))
        return result

def requirements_for_project(project):
    export=project.get('export') or {};resolution=str(export.get('resolution') or '1080')
    codec=str(export.get('codec') or 'h264').lower()
    from ..compiler.scene_graph import VERSION
    return {'task':'compiler_render','codec':codec,'required_encoders':['libx265' if codec in ('hevc','h265') else 'libx264'],
            'min_ffmpeg_major':5,'min_available_ram_gb':8.0 if resolution in ('2160','4k') else 4.0,
            'max_cpu_load_percent':90.0,'project_schema':int(project.get('scene_graph_version') or VERSION)}


def local_capabilities(*, force=False):
    """Cached, sanitized node capability probe used by heartbeat and failover admission."""
    global _CAPABILITY_CACHE,_CAPABILITY_CACHE_AT,_CAPABILITY_CACHE_WALL_AT
    now=time.monotonic()
    if not force and _CAPABILITY_CACHE is not None and now-_CAPABILITY_CACHE_AT<_CAPABILITY_CACHE_TTL:
        return copy.deepcopy(_CAPABILITY_CACHE)
    with _CAPABILITY_LOCK:
        now=time.monotonic()
        if not force and _CAPABILITY_CACHE is not None and now-_CAPABILITY_CACHE_AT<_CAPABILITY_CACHE_TTL:
            return copy.deepcopy(_CAPABILITY_CACHE)
        result=_build_local_capabilities()
        _CAPABILITY_CACHE=copy.deepcopy(result);_CAPABILITY_CACHE_AT=time.monotonic();_CAPABILITY_CACHE_WALL_AT=time.time()
        return copy.deepcopy(result)


def peek_local_capabilities():
    """Return the last completed capability probe without blocking a heartbeat."""
    if _CAPABILITY_CACHE is None:return {}
    return copy.deepcopy(_CAPABILITY_CACHE)


def peek_local_capabilities_snapshot():
    """Return cached capabilities with their original observation timestamp."""
    if _CAPABILITY_CACHE is None:return {"capabilities":{},"observed_at":0.0}
    return {"capabilities":copy.deepcopy(_CAPABILITY_CACHE),"observed_at":float(_CAPABILITY_CACHE_WALL_AT or 0.0)}


def _build_local_capabilities():
    from . import hardware_service,video_service
    runtime=hardware_service.runtime_capabilities();info=hardware_service.detect()
    exe=video_service.ffmpeg_exe();version='';major=0
    try:
        result=video_service.run_cmd([exe,'-hide_banner','-version'],timeout=15)
        version=(result.stdout or '').splitlines()[0][:180]
        match=re.search(r'ffmpeg version \D*(\d+)',version,re.I);major=int(match.group(1)) if match else 0
    except Exception:pass
    encoders=sorted(hardware_service._ffmpeg_encoders(exe)) if info.get('ffmpeg_available') else []
    try:
        from ..core.uaip.resources import resource_snapshot
        resources=resource_snapshot(force=True)
    except Exception:resources={}
    ort=runtime.get('onnxruntime') or {};ov=runtime.get('openvino') or {};ff=runtime.get('ffmpeg') or {}
    from ..compiler.scene_graph import VERSION
    return {'ffmpeg_available':bool(info.get('ffmpeg_available')),'ffmpeg_major':major,'ffmpeg_version':version,
            'project_schema':VERSION,'encoders':encoders,'ram_available_gb':float(info.get('ram_available_gb') or 0),
            'ram_total_gb':float(info.get('ram_total_gb') or 0),
            'cpu_cores':int(info.get('cpu_cores') or 1),
            'cpu_physical_cores':int(info.get('cpu_physical_cores') or 1),
            'cpu_load_percent':float(info.get('cpu_load_percent') if info.get('cpu_load_percent') is not None else 100.0),
            'gpu_mode':info.get('mode'),'gpus':info.get('gpus') or [],
            'nvenc_available':bool(info.get('nvenc_available')),'python_version':platform.python_version(),
            'onnxruntime_version':ort.get('version'),'onnxruntime_providers':ort.get('providers') or [],
            'openvino_version':ov.get('version'),'openvino_devices':ov.get('devices') or [],
            'ffmpeg_hwaccels':ff.get('hardware_acceleration_methods') or [],
            'ffmpeg_hw_decoders':ff.get('hardware_decoders') or [],
            'resource_tier':resources.get('resource_tier'),
            'free_disk_gb':float(((resources.get('storage') or {}).get('free_bytes') or 0)/1024**3),
            'resource_budgets':(resources.get('recommendations') or {}).get('resource_budgets') or {},
            'runtime_auto_activation':False}


def compatibility_check(requirements,capabilities):
    if not isinstance(capabilities,dict):return False,'laporan kemampuan PC tidak tersedia'
    if requirements.get('task')=='compiler_render':
        if not capabilities.get('ffmpeg_available'):return False,'FFmpeg tidak tersedia'
        if int(capabilities.get('ffmpeg_major') or 0)<int(requirements.get('min_ffmpeg_major') or 0):return False,'versi FFmpeg terlalu lama'
        required=set(requirements.get('required_encoders') or [])
        available=set(capabilities.get('encoders') or [])
        if not required<=available:return False,'encoder wajib tidak tersedia: '+', '.join(sorted(required-available))
        if float(capabilities.get('ram_available_gb') or 0)<float(requirements.get('min_available_ram_gb') or 0):return False,'RAM tersedia di bawah ambang aman'
        cpu_load=float(capabilities.get('cpu_load_percent') if capabilities.get('cpu_load_percent') is not None else 100.0)
        if cpu_load>=float(requirements.get('max_cpu_load_percent') or 90.0):return False,'CPU sedang terlalu sibuk untuk menerima failover'
        if float(capabilities.get('free_disk_gb') or 0)<float(requirements.get('min_free_disk_gb') or 0):return False,'ruang disk kosong di bawah ambang aman'
        if int(capabilities.get('cpu_physical_cores') or 0)<int(requirements.get('min_physical_cores') or 0):return False,'jumlah core fisik tidak memenuhi kebutuhan'
        if int(capabilities.get('project_schema') or 0)<int(requirements.get('project_schema') or 1):return False,'schema Compiler pada PC cadangan lebih lama'
        required_hwaccel=set(requirements.get('required_hwaccels') or [])
        available_hwaccel=set(capabilities.get('ffmpeg_hwaccels') or [])
        if not required_hwaccel<=available_hwaccel:return False,'hardware acceleration wajib tidak tersedia: '+', '.join(sorted(required_hwaccel-available_hwaccel))
    return True,'compatible'


def _capacity_score(requirements, capabilities):
    """Normalized headroom score; compatibility is checked separately and first."""
    required_ram=max(1.0,float(requirements.get('min_available_ram_gb') or 1.0))
    required_disk=max(1.0,float(requirements.get('min_free_disk_gb') or 1.0))
    ram=float(capabilities.get('ram_available_gb') or 0.0)
    disk=float(capabilities.get('free_disk_gb') or 0.0)
    cpu=max(0.0,min(100.0,float(capabilities.get('cpu_load_percent') if capabilities.get('cpu_load_percent') is not None else 100.0)))
    ram_score=min(2.0,ram/required_ram)/2.0
    disk_score=min(2.0,disk/required_disk)/2.0
    cpu_score=max(0.0,(100.0-cpu)/100.0)
    return round(0.45*ram_score+0.20*disk_score+0.35*cpu_score,6)


def eligible_successors(cfg, origin, requirements, *, now=None, actor=None, actor_capabilities=None):
    """Return fresh, compatible successor workers ranked by measured headroom.

    This only chooses workers for the existing selected Compiler failover path;
    it does not reassign Trimmer/AI ownership or move active jobs.
    """
    now=time.time() if now is None else float(now)
    candidates=[]
    for ring_index,pc in enumerate(cc.successors(cfg,origin)):
        hb=cc.verified(cc.root(cfg)/'heartbeat'/(pc+'.json'),cfg)
        if not hb or hb.get('pc')!=pc:
            continue
        try:
            age=now-float(hb.get('at') or 0)
            caps_age=now-float(hb.get('capabilities_at') or 0)
        except (TypeError,ValueError,OverflowError):
            continue
        if not (-15<=age<=cc.STALE):
            continue
        if pc==actor and isinstance(actor_capabilities,dict):
            caps=actor_capabilities
        else:
            if not (-15<=caps_age<=120):continue
            caps=hb.get('capabilities')
        if not isinstance(caps,dict):
            continue
        ok,reason=compatibility_check(requirements,caps)
        if not ok:
            continue
        candidates.append({'pc':pc,'score':_capacity_score(requirements,caps),
                           'ring_index':ring_index,'capabilities_at':hb.get('capabilities_at'),
                           'reason':'compatible_headroom'})
    candidates.sort(key=lambda item:(-item['score'],item['ring_index'],item['pc']))
    return candidates


def submit(cfg,body):
    if cfg['mode']!='folder':raise ValueError('Aktifkan cluster folder terlebih dahulu.')
    from . import coordinator_lease
    authority=coordinator_lease.current(cfg)
    if authority.get('state')!='active':raise ValueError('Lease koordinator belum tersedia; mutasi ditahan fail-closed.')
    r={**body,'actor':cfg['self'],'epoch':cfg['epoch'],'coordinator_fence':int(authority['fence']),
       'request_id':uuid.uuid4().hex,'at':time.time()}
    m._atomic(cc.root(cfg)/'registry'/'requests'/(r['request_id']+'.json'),cc.envelope(r,cfg));return {'request_id':r['request_id'],'state':'queued','coordinator_fence':r['coordinator_fence']}

def submit_wait(cfg, body, timeout=85.0, poll=0.5):
    """Submit a signed mutation and wait for the coordinator's signed response.

    The coordinator heartbeat loop processes requests at 30-second cadence; this
    bounded waiter is used only by remote-render workers, never by request handlers.
    """
    request = submit(cfg, body)
    request_id = request['request_id']
    response_path = cc.root(cfg) / 'registry' / 'responses' / (request_id + '.json')
    deadline = time.monotonic() + max(1.0, float(timeout))
    while time.monotonic() < deadline:
        result = cc.verified(response_path, cfg)
        if result and result.get('request_id') == request_id and result.get('actor') == cfg['self']:
            return result
        time.sleep(max(0.1, min(2.0, float(poll))))
    raise TimeoutError('Coordinator tidak memberi respons terverifikasi sebelum batas waktu.')

def _read_registry_snapshot(cfg):
    from . import coordinator_lease
    body=coordinator_lease._read_envelope(coordinator_lease._state_snapshot_path(cfg),cfg)
    return body if isinstance(body,dict) and body.get('epoch')==cfg['epoch'] else None


def restore_snapshot(cfg):
    '''Restore the last signed registry projection into this PC local SQLite.'''
    from . import coordinator_lease
    authority=coordinator_lease.current(cfg)
    if authority.get('state')!='active' or authority.get('owner')!=cfg['self']:
        raise ValueError('Hanya authority aktif yang boleh memulihkan registry lokal.')
    state=_read_registry_snapshot(cfg)
    if not state:return {'restored':0,'reason':'no_snapshot'}
    if int(state.get('fence') or 0)>int(authority.get('fence') or 0):
        raise ValueError('Snapshot registry berasal dari fencing term yang lebih baru.')
    rows=state.get('jobs')
    if not isinstance(rows,list) or len(rows)>500:raise ValueError('Snapshot registry tidak valid.')
    restored=0
    with transaction() as c:
        for row in rows:
            if not isinstance(row,dict):continue
            required=('id','origin','project','manifest','state','updated')
            if any(k not in row for k in required):continue
            if not ID.fullmatch(str(row['id'])) or not ID.fullmatch(str(row['project'])) or not SHA.fullmatch(str(row['manifest'])):continue
            existing=c.execute('SELECT updated FROM jobs WHERE epoch=? AND id=?',(cfg['epoch'],row['id'])).fetchone()
            if existing and float(existing['updated'] or 0)>=float(row.get('updated') or 0):continue
            c.execute('''INSERT INTO jobs(epoch,id,origin,project,manifest,executor,fence,expires,state,checkpoint,updated,requirements)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(epoch,id) DO UPDATE SET
              origin=excluded.origin,project=excluded.project,manifest=excluded.manifest,executor=excluded.executor,
              fence=excluded.fence,expires=excluded.expires,state=excluded.state,checkpoint=excluded.checkpoint,
              updated=excluded.updated,requirements=excluded.requirements''',
              (cfg['epoch'],row['id'],row['origin'],row['project'],row['manifest'],row.get('executor'),
               int(row.get('fence') or 0),float(row.get('expires') or 0),row['state'],row.get('checkpoint'),
               float(row.get('updated') or 0),row.get('requirements') or '{}'))
            restored+=1
    _RESTORED_FENCE[cfg['epoch']]=int(authority.get('fence') or 0)
    return {'restored':restored,'source_fence':state.get('fence'),'authority_fence':authority.get('fence')}


def process_pending(cfg, max_requests=32):
    """Process signed coordinator requests without rewriting cluster snapshots.

    This function is called on a short cadence; the larger signed status snapshot
    remains on the heartbeat cadence to avoid unnecessary SMB writes.
    """
    from . import coordinator_lease
    if cfg['mode']!='folder' or not coordinator_lease.is_authority(cfg):return 0
    with _PROCESS_LOCK:
        authority=coordinator_lease.current(cfg);fence=int(authority.get('fence') or 0)
        if _RESTORED_FENCE.get(cfg['epoch'])!=fence:
            try:restore_snapshot(cfg)
            except Exception as exc:
                import logging;logging.getLogger('dvp.job-registry').warning('Registry snapshot restore deferred: %s',type(exc).__name__)
                _RESTORED_FENCE[cfg['epoch']]=fence
        root=cc.root(cfg)/'registry';inbox=root/'requests';processed=0
        for path in sorted(inbox.glob('*.json'))[:max(1,min(64,int(max_requests)))]:
            v=cc.verified(path,cfg)
            if not v or v.get('request_id')!=path.stem or not ID.fullmatch(path.stem):continue
            try:
                if abs(time.time()-float(v['at']))>300:raise ValueError('Permintaan terlalu lama; kirim ulang.')
                result={'ok':True,'job':process(cfg,v)}
            except (ValueError,TypeError,KeyError) as exc:result={'ok':False,'message':str(exc)[:200]}
            m._atomic(root/'responses'/path.name,cc.envelope({'epoch':cfg['epoch'],'actor':v['actor'],'request_id':path.stem,**result},cfg))
            path.unlink(missing_ok=True);processed+=1
        return processed


def tick(cfg):
    from . import coordinator_lease
    if cfg['mode']!='folder' or not coordinator_lease.is_authority(cfg):return
    with _PROCESS_LOCK:
        process_pending(cfg,max_requests=64)
        authority=coordinator_lease.current(cfg);fence=int(authority.get('fence') or 0)
        root=cc.root(cfg)/'registry'
        with transaction() as c:
            rows=[dict(r) for r in c.execute("SELECT * FROM jobs WHERE epoch=? ORDER BY CASE WHEN state IN ('queued','running') THEN 0 ELSE 1 END,updated DESC LIMIT 500",(cfg['epoch'],))]
        snapshot={'epoch':cfg['epoch'],'authority':cfg['self'],'fence':fence,'at':time.time(),'jobs':rows}
        m._atomic(coordinator_lease._state_snapshot_path(cfg),cc.envelope(snapshot,cfg))
        m._atomic(root/'status.json',cc.envelope({'epoch':cfg['epoch'],'at':time.time(),'jobs':rows[:200],
            'authority':cfg['self'],'fence':fence},cfg))

def status(cfg):
    if cfg['mode']!='folder':return {'state':'independent','jobs':[],'remote_execution_enabled':False,'artifact_return_enabled':False,'automatic_failback_enabled':False,'replica_lifecycle_enabled':False,'execution_mode':'independent'}
    from . import coordinator_lease
    lease=coordinator_lease.current(cfg)
    if lease.get('state')!='active':return {'state':'authority_unavailable','jobs':[],'authority':lease.get('owner'),
        'fence':lease.get('fence',0),'remote_execution_enabled':False,'artifact_return_enabled':False,
        'automatic_failback_enabled':False,'replica_lifecycle_enabled':False,'execution_mode':'coordinator_lease_unavailable'}
    data=cc.verified(cc.root(cfg)/'registry'/'status.json',cfg) or {}
    if data.get('authority')!=lease.get('owner') or int(data.get('fence') or 0)!=int(lease.get('fence') or 0) or time.time()-data.get('at',0)>90:
        return {'state':'authority_unavailable','jobs':[],'authority':lease.get('owner'),'fence':lease.get('fence',0),
            'remote_execution_enabled':False,'artifact_return_enabled':False,'automatic_failback_enabled':False,
            'replica_lifecycle_enabled':False,'execution_mode':'coordinator_status_unavailable'}
    try:
        from . import remote_execution
        remote=remote_execution.status()
    except Exception:remote={}
    return {'state':'available','jobs':data.get('jobs',[]),'authority':data['authority'],'fence':data['fence'],
            'automatic_execution':bool(remote.get('remote_execution_enabled')),
            'remote_execution_enabled':bool(remote.get('remote_execution_enabled')),
            'artifact_return_enabled':bool(remote.get('artifact_return_enabled')),
            'automatic_failback_enabled':bool(remote.get('automatic_failback_enabled')),
            'replica_lifecycle_enabled':bool(remote.get('replica_lifecycle_enabled')),
            'execution_mode':'signed_folder_exchange_with_fenced_compiler_failover_and_coordinator_election',
            'execution_scope':'selected_compiler_project_failover_only','hardware_aware_admission':True,
            'worker_selection_policy':'fresh_signed_capabilities_ranked_by_ram_cpu_disk_headroom_ring_tiebreak',
            'dependency_compatibility':True,'database':'SQLite'}
