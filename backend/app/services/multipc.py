"""Local-first multi-PC, static work ownership, signed snapshots and fenced coordinator continuity.
SQLite remains local; the shared folder carries signed files, not a shared database.
"""
from __future__ import annotations
import hashlib, hmac, json, logging, os, re, secrets, socket, threading, time, uuid
from functools import lru_cache
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from ..core.config import paths
from ..database import db

log = logging.getLogger(__name__)
_STOP = threading.Event(); _THREAD = None; _LOCK = threading.RLock()
_MAX = 2 * 1024 * 1024
_ID = re.compile(r'[0-9a-f]{32}\Z')
_LAST = {}; _LAST_SUCCESS = {}; _CACHE = {}
_NODE_CONFIG_CACHE = None; _NODE_CONFIG_CACHE_AT = 0.0


def _root():
    return paths.data / 'multipc'


def _monitoring_node_config():
    global _NODE_CONFIG_CACHE, _NODE_CONFIG_CACHE_AT
    now=time.monotonic()
    with _LOCK:
        if _NODE_CONFIG_CACHE is not None and now-_NODE_CONFIG_CACHE_AT < 1.0:
            return _NODE_CONFIG_CACHE
        from .monitoring_dashboard import config as monitoring_config
        _NODE_CONFIG_CACHE=monitoring_config()
        _NODE_CONFIG_CACHE_AT=now
        return _NODE_CONFIG_CACHE


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf8')


def _read(path):
    with path.open('rb') as f: raw = f.read(_MAX + 1)
    if len(raw) > _MAX: raise ValueError('File multi-PC terlalu besar')
    return json.loads(raw)


def _atomic(path, value):
    raw = _json(value)
    if len(raw) > _MAX: raise ValueError('Payload multi-PC terlalu besar')
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.' + path.name + '.' + uuid.uuid4().hex + '.partial')
    created=False
    try:
        with tmp.open('xb') as f:
            created=True
            f.write(raw); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if created:
            try: tmp.unlink(missing_ok=True)
            except OSError: log.warning('Partial snapshot retained for diagnosis')


def identity():
    with _LOCK:
        p = _root() / 'identity.json'
        if not p.exists():
            _atomic(p, {'id': uuid.uuid4().hex, 'name': socket.gethostname()[:100]})
        d = _read(p)
        if not _ID.fullmatch(d['id']): raise ValueError('Identitas PC rusak')
        return d


@lru_cache(maxsize=1)
def _aliases():
    from .monitoring_dashboard import lookup, ROOT
    return lookup(json.loads((ROOT/'config/monitoring_nodes.json').read_text(encoding='utf8')))[1]


@lru_cache(maxsize=4096)
def _key(name):
    from .site_identity import key
    raw = key(name)
    if not raw: return ''
    aliases = _aliases()
    return key(aliases[raw]) if raw in aliases else raw


def _ownership_key(name, node_cfg=None):
    from .site_identity import compound_group, key
    points = compound_group(name)
    try:
        # Runtime aliases from the editable master-node registry must be applied
        # consistently to project ownership, scheduler cooldown, and throughput.
        from .monitoring_dashboard import canonical_node_key
        node_cfg = node_cfg or _monitoring_node_config()
        if points:
            return 'compound:' + '|'.join(sorted(canonical_node_key(point,node_cfg) for point in points))
        return canonical_node_key(name,node_cfg)
    except Exception:
        if points:
            # All overlapping facilities must belong to one PC, including standalone projects.
            return 'compound:' + '|'.join(sorted(key(point) for point in points))
        return _key(name)


def validate_manifest(m):
    if not isinstance(m, dict) or m.get('schema') != 1: raise ValueError('Manifest schema 1 diperlukan')
    assignment_mode = m.get('assignment_mode', 'manual' if m.get('assignments') else 'automatic')
    if assignment_mode not in ('automatic', 'manual'):
        raise ValueError('assignment_mode harus automatic atau manual')
    if not _ID.fullmatch(str(m.get('cluster_id',''))) or not re.fullmatch(r'[0-9a-f]{64}', str(m.get('secret',''))):
        raise ValueError('Identitas cluster atau secret tidak valid')
    node_cfg = _monitoring_node_config()
    members = m.get('members'); assignments = m.get('assignments')
    if not isinstance(members, dict) or not 1 <= len(members) <= 32: raise ValueError('Anggota 1–32 PC')
    if any(not _ID.fullmatch(str(k)) or not isinstance(v,str) or not 1 <= len(v) <= 100 for k,v in members.items()): raise ValueError('ID/nama PC tidak valid')
    ring=m.get('ring')
    if ring is not None and (not isinstance(ring,list) or any(not isinstance(x,str) for x in ring) or len(ring)!=len(members) or set(ring)!=set(members)):raise ValueError('Ring harus memuat semua ID anggota tepat satu kali.')
    if m.get('coordinator') not in members or m.get('unassigned_owner') not in members: raise ValueError('Koordinator dan owner default wajib anggota')
    if not isinstance(assignments,dict) or len(assignments)>1000: raise ValueError('Assignment tidak valid')
    owners = {}
    assignment_rows = []
    for name, owner in assignments.items():
        if not isinstance(name,str) or not 1<=len(name)<=200 or owner not in members: raise ValueError('Assignment tidak valid')
        k = _ownership_key(name,node_cfg)
        if not k or (k in owners and owners[k]!=owner): raise ValueError('Alias/titik fasilitas gabungan tidak boleh dimiliki PC berbeda: '+name)
        owners[k] = owner
        assignment_rows.append((name, owner))
    # A compound facility and each of its component nodes must have one owner.
    # Otherwise a compound project can resolve to conflicting PCs at dispatch time.
    from .site_identity import compound_group
    for name, owner in assignment_rows:
        for point in compound_group(name):
            point_key = _ownership_key(point, node_cfg)
            previous = owners.get(point_key)
            if previous is not None and previous != owner:
                raise ValueError('Simpul dalam satu proyek/fasilitas gabungan wajib dimiliki PC yang sama: '+name)
            owners[point_key] = owner
    priorities=m.get('priorities',{})
    if not isinstance(priorities,dict) or set(priorities)-set(members): raise ValueError('Priority hanya boleh berisi anggota cluster')
    for pc,names in priorities.items():
        if not isinstance(names,list) or len(names)>3: raise ValueError('Maksimal 3 prioritas per PC')
        seen_priority=set()
        for name in names:
            if not isinstance(name,str) or not 1<=len(name)<=200: raise ValueError('Nama prioritas tidak valid')
            k=_ownership_key(name,node_cfg)
            if not k or k in seen_priority: raise ValueError('Prioritas duplikat / tidak valid')
            seen_priority.add(k)
            if owners.get(k,m.get('unassigned_owner'))!=pc: raise ValueError('Prioritas harus dimiliki PC yang sama pada assignments: '+name)
    return owners


def new_manifest():
    me = identity()
    return {'schema':1,'cluster_id':uuid.uuid4().hex,'secret':secrets.token_hex(32),
            'members':{me['id']:me['name']},'coordinator':me['id'],
            'unassigned_owner':me['id'],'assignments':{},'priorities':{me['id']:[]},
            'assignment_mode':'automatic'}


def auto_assign(manifest):
    """Deterministic balanced assignment. This is a draft operation, not live failover."""
    if not isinstance(manifest, dict):
        raise ValueError('Manifest harus berupa objek')
    # Rebuilding automatic assignment must be able to repair a stale/manual
    # assignment draft. Validate cluster identity and members with empty
    # assignments/priorities first, then derive a fresh consistent map.
    base = {**manifest, 'assignments': {}, 'priorities': {}, 'assignment_mode': 'automatic'}
    validate_manifest(base)
    from .monitoring_dashboard import lookup
    from .project_catalog import catalog
    from .site_identity import compound_group, key as site_key
    members=list(sorted(base['members']))
    result={**base,'assignments':{},'assignment_mode':'automatic'}
    grouped={}
    node_cfg=_monitoring_node_config()
    active_nodes = [n for n in lookup(node_cfg)[0] if n]
    # Archived names remain eligible only for ownership continuity of existing
    # legacy projects. They are not added back to the active monitoring registry,
    # hourly table, or 24-site production denominator.
    archived_nodes = [str(n) for n in (node_cfg.get('archived_nodes') or []) if str(n).strip()]
    assignment_nodes = list(dict.fromkeys(active_nodes + archived_nodes))
    canonical_keys = {site_key(n): site_key(n) for n in assignment_nodes if site_key(n)}
    canonical_keys.update({site_key(alias): site_key(canonical)
                           for alias, canonical in (node_cfg.get('aliases') or {}).items()
                           if site_key(alias) and site_key(canonical) in set(canonical_keys.values())})
    def fast_canonical(value):
        raw = site_key(value)
        return canonical_keys.get(raw, raw)
    def fast_ownership(value):
        parts = compound_group(value)
        if parts:
            return 'compound:' + '|'.join(sorted(fast_canonical(part) for part in parts))
        return fast_canonical(value)
    assignment_key_set = {fast_canonical(n) for n in assignment_nodes}
    for name in assignment_nodes:
        grouped.setdefault(fast_ownership(name), []).append(name)
    projects = catalog()
    for project in projects:
        candidates=[project.get('name'),project.get('location_name'),*(project.get('points') or [])]
        names=[n for n in candidates if n and fast_canonical(n) in assignment_key_set]
        if not names:
            continue
        # Custom multi-point project must be assigned as a whole. Merge overlapping groups.
        keys={fast_ownership(n) for n in names}
        existing=[k for k,v in grouped.items() if k in keys or any(fast_ownership(n) in keys for n in v)]
        merged=list(dict.fromkeys(names+[n for k in existing for n in grouped.pop(k)]))
        if merged: grouped[fast_ownership(merged[0])]=merged
    priority_keys={fast_canonical(n):i for i,n in enumerate(node_cfg.get('priority',[]))}
    critical_keys={fast_canonical(n) for n in node_cfg.get('critical',[])}
    # Allocate compound groups atomically. Balance canonical critical counts first,
    # priority counts second, and total owned nodes last (deterministic tie-break).
    load={pc:[0,0,0] for pc in members}
    def weights(names):
        keys={fast_canonical(n) for n in names}
        return (len(keys & critical_keys), len(keys & set(priority_keys)), len(keys))
    def order(group):
        group_key,names=group; critical,priority,total=weights(names)
        rank=min((priority_keys.get(fast_canonical(n),999) for n in names),default=999)
        return (0 if critical else 1 if priority else 2,-critical,-priority,rank,-total,group_key)
    for _,names in sorted(grouped.items(),key=order):
        critical,priority,total=weights(names)
        if critical:
            pc=min(members,key=lambda p:(load[p][0],load[p][1],load[p][2],p))
        elif priority:
            pc=min(members,key=lambda p:(load[p][1],load[p][0],load[p][2],p))
        else:
            pc=min(members,key=lambda p:(load[p][2],load[p][0],load[p][1],p))
        for i,w in enumerate((critical,priority,total)): load[pc][i]+=w
        result['assignments'].update({n:pc for n in names})
    # Build three initial priorities per PC, ordered by the active master where possible.
    result['priorities']={pc:[] for pc in members}
    for project in projects:
        candidates=[project.get('name'),project.get('location_name'),*(project.get('points') or [])]
        names=[n for n in candidates if n in result['assignments']]
        owners_for_project={result['assignments'].get(n) for n in names}
        owners_for_project.discard(None)
        if len(owners_for_project)!=1: continue
        pc=next(iter(owners_for_project))
        if pc not in result['priorities']: continue
        priority_name = next((n for n in candidates if n in result['assignments']), None)
        if priority_name and priority_name not in result['priorities'][pc]:
            result['priorities'][pc].append(priority_name)
    for name,pc in result['assignments'].items():
        if fast_canonical(name) in critical_keys or fast_canonical(name) in priority_keys:
            if not any(fast_canonical(n)==fast_canonical(name) for n in result['priorities'][pc]):
                result['priorities'][pc].append(name)
    project_by_name={p.get('name'):p for p in projects}
    for pc,names in result['priorities'].items():
        def project_priority(name):
            project=project_by_name.get(name,{})
            aliases=[name,project.get('location_name'),*(project.get('points') or [])]
            keys=[fast_canonical(x) for x in aliases if x]
            critical=any(k in critical_keys for k in keys)
            rank=min((priority_keys.get(k,999) for k in keys),default=999)
            return (0 if critical else 1,rank,str(name).casefold())
        names.sort(key=project_priority)
        unique=[]; seen=set()
        for name in names:
            ownership=fast_ownership(name)
            if ownership not in seen:
                seen.add(ownership);unique.append(name)
        result['priorities'][pc]=unique[:3]
    validate_manifest(result)
    return result



def _manifest_draft_path():
    return _root() / 'manifest-draft.json'


def save_manifest_draft(manifest):
    """Persist a validated coordinator draft independently from active/pending config.

    Content-addressed revisions are immutable; saving the same content is idempotent.
    This keeps create/assign/suggestion/import state across frontend reloads and restarts.
    """
    validate_manifest(manifest)
    payload = json.loads(_json(manifest).decode('utf8'))
    digest = hashlib.sha256(_json(payload)).hexdigest()
    root = _root(); history = root / 'manifest-history'; history.mkdir(parents=True, exist_ok=True)
    revision_path = history / f'{digest}.json'
    if not revision_path.exists():
        _atomic(revision_path, {'schema': 1, 'sha256': digest, 'manifest': payload})
    current_path = _manifest_draft_path()
    current = {}
    if current_path.exists():
        try: current = _read(current_path)
        except Exception: current = {}
    revision = int(current.get('revision') or 0) + (0 if current.get('sha256') == digest else 1)
    envelope = {'schema': 1, 'revision': revision, 'sha256': digest,
                'updated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                'manifest': payload}
    _atomic(current_path, envelope)
    return {'saved': True, 'revision': revision, 'sha256': digest, 'manifest': payload,
            'updated_at': envelope['updated_at']}


def load_manifest_draft():
    path = _manifest_draft_path()
    if not path.is_file(): return {'exists': False, 'revision': 0, 'manifest': None}
    envelope = _read(path)
    manifest = envelope.get('manifest')
    validate_manifest(manifest)
    digest = hashlib.sha256(_json(manifest)).hexdigest()
    if not hmac.compare_digest(digest, str(envelope.get('sha256') or '')):
        raise ValueError('Manifest draft checksum tidak cocok; gunakan revisi historis atau impor ulang.')
    return {'exists': True, 'revision': int(envelope.get('revision') or 0),
            'sha256': digest, 'updated_at': envelope.get('updated_at'), 'manifest': manifest}

def priority_rank(*names):
    # Return 0..2 for explicit first-three projects; 99 otherwise.
    cfg=configuration()
    if cfg['mode']=='independent': return 99
    node_cfg=_monitoring_node_config()
    priorities=(cfg.get('manifest') or {}).get('priorities') or {}
    selected=priorities.get(cfg.get('self'),[]) if isinstance(priorities,dict) else []
    keys={_ownership_key(n,node_cfg) for n in names if isinstance(n,str) and n}
    for index,project in enumerate(selected[:3]):
        if _ownership_key(project,node_cfg) in keys: return index
    return 99


def _local_active_work():
    """Counts locally active work before a cluster ownership epoch is staged."""
    from ..database import db
    checks={
        'trimmer': "SELECT COUNT(*) FROM batch_items WHERE status IN ('analyzing','processing')",
        'analysis': "SELECT COUNT(*) FROM analysis_jobs WHERE status IN ('running','processing')",
        'export': "SELECT COUNT(*) FROM export_jobs WHERE status='running'",
        'source_download': "SELECT COUNT(*) FROM source_video_jobs WHERE status IN ('downloading','processing')",
    }
    result={}
    for name,sql in checks.items():
        try: result[name]=int(db.scalar(sql) or 0)
        except Exception: result[name]=0
    from . import daily_monitoring
    from ..compiler import render
    with daily_monitoring._LOCK:result['daily_composer']=len(daily_monitoring._ACTIVE)
    with render._jobs_lock:result['compiler_render']=sum(j['status'] in ('queued','running') for j in render._jobs.values())
    return result


def stage(mode, manifest=None, folder=''):
    if mode not in ('independent','offline','folder'): raise ValueError('Mode tidak dikenal')
    active=_local_active_work()
    if any(active.values()):
        raise ValueError('Konfigurasi cluster ditolak: hentikan pekerjaan aktif pada PC ini terlebih dahulu ('+', '.join(f'{k}={v}' for k,v in active.items() if v)+')')
    cfg = {'mode':mode}
    if mode != 'independent':
        validate_manifest(manifest)
        if identity()['id'] not in manifest['members']: raise ValueError('ID PC ini belum terdaftar')
        save_manifest_draft(manifest)
        cfg['manifest'] = manifest
        if mode=='folder':
            if not isinstance(folder,str) or not folder.strip() or not Path(folder).is_absolute(): raise ValueError('Gunakan path absolut folder bersama yang telah diizinkan')
            # Never place exchange files inside/above the active data directory.
            target = os.path.normcase(os.path.abspath(folder)); local = os.path.normcase(str(paths.data.absolute()))
            try: common = os.path.commonpath([target,local])
            except ValueError: common = None
            if common in (target,local): raise ValueError('Folder pertukaran harus terpisah dari direktori data lokal')
            cfg['folder']=folder
    _atomic(_root()/'pending.json',cfg)
    return {'restart_required':True}


def activate():
    with _LOCK:
        p=_root()/'pending.json'; active=_root()/'active.json'
        if p.exists():
            cfg=_read(p)
            if cfg['mode']!='independent':
                validate_manifest(cfg['manifest'])
                if identity()['id'] not in cfg['manifest']['members']: raise ValueError('Identitas anggota berbeda')
            os.replace(p,active)
        _CACHE.pop(str(paths.data),None)
        return configuration()


def configuration():
    with _LOCK:
        k=str(paths.data)
        if k not in _CACHE:
            p=_root()/'active.json'
            cfg=_read(p) if p.exists() else {'mode':'independent'}
            if cfg['mode']!='independent':
                cfg['owners']=validate_manifest(cfg['manifest'])
                cfg['self']=identity()['id']
                if cfg['self'] not in cfg['manifest']['members']: raise ValueError('PC bukan anggota cluster')
                cfg['epoch']=hashlib.sha256(_json(cfg['manifest'])).hexdigest()
            _CACHE[k]=cfg
        return _CACHE[k]


def owner(*names, cfg=None):
    cfg=cfg or configuration()
    if cfg['mode']=='independent': return None
    node_cfg=_monitoring_node_config()
    matches={cfg['owners'][k] for n in names if isinstance(n,str) and n and (k:=_ownership_key(n,node_cfg)) in cfg['owners']}
    if len(matches)>1: return 'conflict'
    return next(iter(matches),cfg['manifest']['unassigned_owner'])


def allows(*names):
    cfg=configuration()
    if cfg['mode']=='independent': return True
    return owner(*names,cfg=cfg)==cfg['self']


def video_allowed(video_id):
    if configuration()['mode']=='independent': return True
    row=db.query_one('SELECT v.location_name,p.name,p.location_name AS project_location FROM source_videos v JOIN projects p ON v.project_id=p.id WHERE v.id=?',(video_id,))
    return bool(row and allows(row['location_name'],row['name'],row['project_location']))


def ai_item_allowed(item):
    if configuration()['mode']=='independent': return True
    names=[]
    for ref in item.get('sources') or []:
        table=ref.get('type')
        if table=='source_videos':
            if not video_allowed(ref['id']): return False
            row=db.get(table,ref['id']); names.append((row or {}).get('location_name'))
        elif table=='media_library':
            row=db.get(table,ref['id']) or {}; meta=row.get('metadata') or {}
            if isinstance(meta,dict): names.extend(meta.get(k) for k in ('location','location_name','node_key','node_name') if isinstance(meta.get(k),str))
    # The source-video lookup already accounts for project names. Do not override it with an empty media-only identity.
    if any(r.get('type')=='source_videos' for r in item.get('sources') or []):
        return not names or allows(*names) or all(video_allowed(r['id']) for r in item['sources'] if r.get('type')=='source_videos')
    return allows(*names)


def _schema():
    c=db.get_conn()
    c.execute('CREATE TABLE IF NOT EXISTS uaip_multipc_sequences (epoch TEXT, pc TEXT, seq INTEGER NOT NULL, PRIMARY KEY(epoch,pc))')
    c.execute('CREATE TABLE IF NOT EXISTS uaip_multipc_snapshots (epoch TEXT, pc TEXT, day TEXT, seq INTEGER NOT NULL, received REAL NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(epoch,pc,day))')
    c.execute('CREATE TABLE IF NOT EXISTS uaip_multipc_offers (epoch TEXT, task TEXT, target TEXT, payload TEXT, created REAL, acknowledged REAL, PRIMARY KEY(epoch,task))')
    c.execute('CREATE TABLE IF NOT EXISTS uaip_multipc_receipts (epoch TEXT, task TEXT, sender TEXT, seen REAL, PRIMARY KEY(epoch,task,sender))')
    return c


def _task_id(cfg,target,video_id):
    return hashlib.sha256(_json([cfg['epoch'],target,video_id])).hexdigest()


def offer(video_id,event,rights_confirmed):
    """Durable handoff of an already authorized, public YouTube identifier only."""
    cfg=configuration()
    if cfg['mode']=='independent' or rights_confirmed is not True:return False
    node=event.get('location'); target=owner(node,cfg=cfg)
    if target==cfg['self'] or target not in cfg['manifest']['members'] or not isinstance(node,str) or not 1<=len(node)<=200 or not re.fullmatch(r'[A-Za-z0-9_-]{11}',str(video_id or '')):return False
    task={'task':_task_id(cfg,target,video_id),'target':target,'video_id':video_id,'location':node,'rights_confirmed':True}
    for k in ('date','time','timezone'):
        v=event.get(k)
        if isinstance(v,str) and len(v)<=64: task[k]=v
    with _LOCK:
        _schema().execute('INSERT OR IGNORE INTO uaip_multipc_offers VALUES(?,?,?,?,?,NULL)',(cfg['epoch'],task['task'],target,_json(task).decode(),time.time()))
    return True


def _accept_tasks(c,b,cfg):
    now=time.time(); epoch=cfg['epoch']
    for receipt in b.get('receipts',[]):
        if receipt['sender']==cfg['self']:
            c.execute('UPDATE uaip_multipc_offers SET acknowledged=? WHERE epoch=? AND task=? AND target=? AND acknowledged IS NULL',(now,epoch,receipt['task'],b['pc']))
    for task in b.get('tasks',[]):
        if task['target']!=cfg['self']:continue
        # The existing local per-video queue owns downloading, identity screening,
        # retry and analysis. Never accept remote paths, code, URLs or model files.
        from .strategy_postgres import has_video
        if not has_video(c,task['video_id']) and not c.execute("SELECT 1 FROM source_video_jobs WHERE video_id=? AND status NOT IN ('awaiting_rights','failed') LIMIT 1",(task['video_id'],)).fetchone():
            jid='cluster_'+hashlib.sha256(task['video_id'].encode()).hexdigest()[:24]
            stamp=datetime.now(timezone.utc).isoformat()
            meta={k:task[k] for k in ('location','date','time','timezone') if k in task}
            row={'job_id':jid,'video_id':task['video_id'],'report_metadata':meta,'report_date':meta.get('date'),'rights_confirmed':True,'download_quality':0,'max_channel_playlists':1,'source':'multipc_handoff','cluster_handoff':task['task'],'status':'queued_source_discovery','stage':'Multi-PC: video berizin diterima; verifikasi lokal','created_at':stamp,'updated_at':stamp}
            c.execute('INSERT OR IGNORE INTO source_video_jobs(job_id,video_id,status,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?)',(jid,task['video_id'],row['status'],_json(row).decode(),stamp,stamp))
        if not has_video(c,task['video_id']) and not c.execute("SELECT 1 FROM source_video_jobs WHERE video_id=? AND status NOT IN ('awaiting_rights','failed') LIMIT 1",(task['video_id'],)).fetchone():
            continue  # failed or blocked row is not a durable accepted job
        c.execute('INSERT INTO uaip_multipc_receipts VALUES(?,?,?,?) ON CONFLICT(epoch,task,sender) DO UPDATE SET seen=excluded.seen',(epoch,task['task'],b['pc'],now))


def _sign(body,cfg):
    return hmac.new(bytes.fromhex(cfg['manifest']['secret']),_json(body),hashlib.sha256).hexdigest()


def snapshot(day=None):
    from .monitoring_dashboard import dashboard
    cfg=configuration()
    if cfg['mode']=='independent': raise ValueError('Aktifkan mode multi-PC dahulu')
    report=dashboard(day)
    # Only the assigned owner contributes a monitoring row. The 92-node master
    # retains historical aliases/compound rows for backwards compatibility; a
    # canonical identity must appear once in a signed cluster snapshot, otherwise
    # peers correctly reject the snapshot as duplicate coverage.
    rows=[]; seen_monitoring_keys=set()
    for row in report['rows']:
        if not allows(row['name']):
            continue
        canonical_key=_key(row['name'])
        if not canonical_key or canonical_key in seen_monitoring_keys:
            continue
        seen_monitoring_keys.add(canonical_key)
        rows.append({k:row.get(k) for k in ('name','hours','exported_hours','total','exported','failures','unknown_time','latest','discovered')})
    from ..core.uaip.resources import resource_snapshot
    resource=resource_snapshot().get('summary',{})
    hardware={k:resource.get(k) for k in ('cpu_cores','cpu_physical_cores','total_ram_gb','available_ram_gb','cpu_load_percent','gpu_acceleration')}
    projects=[]
    for p in db.query('SELECT p.name,p.location_name,COUNT(v.id) AS videos,SUM(CASE WHEN EXISTS(SELECT 1 FROM analysis_jobs a WHERE a.video_id=v.id AND a.status=\'done\') THEN 1 ELSE 0 END) AS trimmer_done,SUM(CASE WHEN EXISTS(SELECT 1 FROM final_videos f JOIN export_jobs e ON e.final_video_id=f.id WHERE f.source_video_id=v.id AND e.kind=\'final\' AND e.status=\'done\') THEN 1 ELSE 0 END) AS exported FROM projects p LEFT JOIN source_videos v ON v.project_id=p.id AND v.event_date=? GROUP BY p.id ORDER BY p.name',(report['date'],)):
        if allows(p['name'],p['location_name']): projects.append({'name':p['name'][:200],'location':(p['location_name'] or '')[:200],'videos':p['videos'],'trimmer_done':p['trimmer_done'] or 0,'exported':p['exported'] or 0})
    from .multipc_reconcile import local_claims
    claims=local_claims(report['date'])
    with _LOCK:
        c=_schema(); c.execute('BEGIN IMMEDIATE')
        try:
            c.execute('INSERT INTO uaip_multipc_sequences VALUES(?,?,1) ON CONFLICT(epoch,pc) DO UPDATE SET seq=seq+1',(cfg['epoch'],cfg['self']))
            seq=c.execute('SELECT seq FROM uaip_multipc_sequences WHERE epoch=? AND pc=?',(cfg['epoch'],cfg['self'])).fetchone()[0]
            tasks=[]
            quota=max(1,100//max(1,len(cfg['manifest']['members'])-1))
            for target in sorted(cfg['manifest']['members']):
                if target!=cfg['self']:
                    tasks.extend(json.loads(r[0]) for r in c.execute('SELECT payload FROM uaip_multipc_offers WHERE epoch=? AND target=? AND acknowledged IS NULL ORDER BY created LIMIT ?',(cfg['epoch'],target,quota)))
            receipts=[{'task':r[0],'sender':r[1]} for r in c.execute('SELECT task,sender FROM uaip_multipc_receipts WHERE epoch=? ORDER BY seen DESC LIMIT 2000',(cfg['epoch'],))]
            from .monitoring_dashboard import throughput as node_throughput
            throughput=node_throughput()
            body={'duplicate_claims':claims,'throughput':{'window_minutes':60,'processed_nodes':int(throughput.get('unique_nodes_processed') or 0),'exported_nodes':int(throughput.get('unique_nodes_exported') or 0),'target_nodes':int(throughput.get('target_nodes') or 24)},'tasks':tasks,'receipts':receipts,'hardware':hardware,'schema':1,'epoch':cfg['epoch'],'cluster_id':cfg['manifest']['cluster_id'],'pc':cfg['self'],'seq':seq,'day':report['date'],'created':time.time(),'timezone':report['timezone'],'rows':rows,'projects':projects}
            if cfg['self'] == cfg['manifest'].get('coordinator'):
                from .monitoring_dashboard import export_cluster_node_registry
                body['monitoring_registry'] = export_cluster_node_registry()
            if cfg['self']==cfg['manifest']['coordinator']:
                from . import strategy_postgres as strategy
                strategy._schema(c)
                if c.execute('SELECT 1 FROM uaip_strategy_cursor WHERE master_at>0 LIMIT 1').fetchone():body['strategy_master']=strategy.master_rows(c)
            envelope={'body':body,'hmac':_sign(body,cfg)}
            _validate(envelope,cfg)
            _store(c,body)
            c.execute('COMMIT')
        except BaseException:
            c.execute('ROLLBACK'); raise
    return envelope


def _validate(envelope,cfg):
    if len(_json(envelope))>_MAX or not isinstance(envelope,dict): raise ValueError('Payload tidak valid')
    b=envelope.get('body'); sig=envelope.get('hmac')
    if not isinstance(b,dict) or not isinstance(sig,str) or not hmac.compare_digest(sig,_sign(b,cfg)): raise ValueError('Signature tidak valid')
    if b.get('schema')!=1 or b.get('epoch')!=cfg['epoch'] or b.get('cluster_id')!=cfg['manifest']['cluster_id'] or b.get('pc') not in cfg['manifest']['members']: raise ValueError('Manifest/revisi cluster berbeda')
    if type(b.get('seq')) is not int or not 0<b['seq']<2**63: raise ValueError('Sequence tidak valid')
    if type(b.get('created')) not in (float,int) or not 0<b['created']<=time.time()+300: raise ValueError('Jam PC tidak valid / terlalu jauh ke depan')
    if date.fromisoformat(b['day']).isoformat()!=b['day']: raise ValueError('Tanggal tidak valid')
    from .monitoring_dashboard import config
    if b.get('timezone')!=config()['timezone']: raise ValueError('Zona waktu monitoring berbeda')
    if not isinstance(b.get('rows'),list) or len(b['rows'])>1000 or not isinstance(b.get('projects'),list) or len(b['projects'])>2000: raise ValueError('Jumlah baris tidak valid')
    if 'monitoring_registry' in b:
        registry = b['monitoring_registry']
        if b.get('pc') != cfg.get('manifest', {}).get('coordinator'):
            raise ValueError('Hanya PC coordinator yang boleh mengirim master/prioritas monitoring.')
        if not isinstance(registry, dict) or registry.get('schema') != 1:
            raise ValueError('Master monitoring dalam snapshot tidak valid.')
        nodes = registry.get('nodes'); master_nodes = registry.get('master_nodes'); custom_nodes = registry.get('custom_nodes', [])
        priority = registry.get('priority'); critical = registry.get('critical'); aliases = registry.get('aliases')
        archived = registry.get('archived_nodes', [])
        if (not isinstance(nodes, list) or not 92 <= len(nodes) <= 292
                or not isinstance(master_nodes, list) or len(master_nodes) != 92
                or not isinstance(custom_nodes, list) or len(custom_nodes) > 200
                or any(not isinstance(x, str) or not x.strip() for x in nodes + master_nodes + custom_nodes)
                or not isinstance(priority, list) or any(not isinstance(x, str) for x in priority)
                or not isinstance(critical, list) or any(not isinstance(x, str) for x in critical)
                or not isinstance(archived, list) or any(not isinstance(x, str) for x in archived)
                or not isinstance(aliases, dict)
                or type(registry.get('change_id')) is not int or registry.get('change_id') < 0):
            raise ValueError('Isi master/prioritas coordinator tidak valid.')
        from .site_identity import key as node_key
        canonical_keys = {node_key(x) for x in nodes}
        master_keys = {node_key(x) for x in master_nodes}
        custom_keys = {node_key(x) for x in custom_nodes}
        if (len(canonical_keys) != len(nodes) or len(master_keys) != 92 or len(custom_keys) != len(custom_nodes)
                or len(master_keys & custom_keys) or master_keys | custom_keys != canonical_keys
                or any(node_key(x) not in canonical_keys for x in priority + critical)):
            raise ValueError('Master/prioritas coordinator mengandung duplikasi atau simpul tak dikenal.')
        if any(not isinstance(a, str) or not isinstance(v, str) or node_key(v) not in canonical_keys for a,v in aliases.items()):
            raise ValueError('Alias coordinator mengandung target yang tidak dikenal.')
    seen=set()
    def count(n): return type(n) is int and 0<=n<=10**8
    for r in b['rows']:
        if not isinstance(r,dict) or not isinstance(r.get('name'),str): raise ValueError('Baris tidak valid')
        name=r['name']; k=_key(name)
        if not k or k in seen or owner(name,cfg=cfg)!=b['pc']: raise ValueError(f"Baris bukan milik pengirim / duplikat: name={name!r}, owner={owner(name,cfg=cfg)!r}, sender={b['pc']!r}")
        seen.add(k)
        if r.get('latest') is not None and (not isinstance(r['latest'],str) or len(r['latest'])>64): raise ValueError('Timestamp tidak valid')
        for field in ('hours','exported_hours'):
            if not isinstance(r.get(field),list) or len(r[field])!=24 or not all(count(n) for n in r[field]): raise ValueError('Histogram tidak valid')
        if any(not count(r.get(f)) for f in ('total','exported','failures','unknown_time','discovered')) or r['total']!=sum(r['hours']) or r['exported']!=sum(r['exported_hours']) or any(a>b for a,b in zip(r['exported_hours'],r['hours'])): raise ValueError('Jumlah monitoring tidak konsisten')
    for p in b['projects']:
        if not isinstance(p,dict) or not isinstance(p.get('name'),str) or not isinstance(p.get('location'),str) or owner(p['name'],p['location'],cfg=cfg)!=b['pc'] or not count(p.get('videos')) or not count(p.get('exported')) or p['exported']>p['videos'] or (p.get('trimmer_done') is not None and (not count(p['trimmer_done']) or p['trimmer_done']>p['videos'])): raise ValueError('Proyek tidak valid / bukan milik pengirim')
    hardware=b.get('hardware',{})
    if not isinstance(hardware,dict) or set(hardware)-{'cpu_cores','cpu_physical_cores','total_ram_gb','available_ram_gb','cpu_load_percent','gpu_acceleration'} or any(v is not None and (type(v) not in (int,float,bool) or not 0<=v<=100000) for v in hardware.values()): raise ValueError('Hardware tidak valid')
    if 'strategy_master' in b:
        if b['pc']!=cfg['manifest']['coordinator']:raise ValueError('Master Strategi hanya dari koordinator')
        from .strategy_postgres import validate_master
        validate_master(b['strategy_master'])
    if 'duplicate_claims' in b:
        from .multipc_reconcile import validate
        validate(b['duplicate_claims'])
    if 'throughput' in b:
        t=b['throughput']
        if not isinstance(t,dict) or set(t) not in ({'window_minutes','processed_nodes','target_nodes'},{'window_minutes','processed_nodes','exported_nodes','target_nodes'}) or t.get('window_minutes') not in (60,300) or type(t.get('target_nodes')) is not int or not 1<=t['target_nodes']<=25 or type(t.get('processed_nodes')) is not int or not 0<=t['processed_nodes']<=1000 or ('exported_nodes' in t and (type(t['exported_nodes']) is not int or not 0<=t['exported_nodes']<=1000)):
            raise ValueError('Throughput snapshot tidak valid')
    tasks=b.get('tasks',[]); receipts=b.get('receipts',[])
    if not isinstance(tasks,list) or len(tasks)>100 or not isinstance(receipts,list) or len(receipts)>2000: raise ValueError('Batch handoff tidak valid')
    for t in tasks:
        if not isinstance(t,dict) or set(t)-{'task','target','video_id','location','rights_confirmed','date','time','timezone'} or t.get('target') not in cfg['manifest']['members'] or t['target']==b['pc'] or t.get('rights_confirmed') is not True or not isinstance(t.get('location'),str) or not 1<=len(t['location'])<=200 or owner(t['location'],cfg=cfg)!=t['target'] or not re.fullmatch(r'[A-Za-z0-9_-]{11}',str(t.get('video_id',''))) or t.get('task')!=_task_id(cfg,t['target'],t['video_id']): raise ValueError('Tugas tidak sah')
        if any(k in t and (not isinstance(t[k],str) or len(t[k])>64) for k in ('date','time','timezone')):raise ValueError('Metadata tugas tidak valid')
    for r in receipts:
        if not isinstance(r,dict) or r.get('sender') not in cfg['manifest']['members'] or not re.fullmatch(r'[0-9a-f]{64}',str(r.get('task',''))):raise ValueError('Receipt tidak valid')
    return b


def _store(c,b):
    cur=c.execute('''INSERT INTO uaip_multipc_snapshots VALUES(?,?,?,?,?,?) ON CONFLICT(epoch,pc,day) DO UPDATE SET seq=excluded.seq,received=excluded.received,payload=excluded.payload WHERE excluded.seq>uaip_multipc_snapshots.seq''',(b['epoch'],b['pc'],b['day'],b['seq'],time.time(),_json(b).decode()))
    return bool(cur.rowcount)


def ingest(envelope):
    cfg=configuration()
    if cfg['mode']=='independent': raise ValueError('Mode independent')
    b=_validate(envelope,cfg)
    if b['pc']==cfg['self']: return {'accepted':False,'reason':'own_snapshot'}
    with _LOCK:
        c=_schema(); c.execute('BEGIN IMMEDIATE')
        try:
            accepted=_store(c,b)
            if accepted:
                _accept_tasks(c,b,cfg)
                if 'strategy_master' in b:
                    from .strategy_postgres import receive_master
                    receive_master(c,b['strategy_master'],cfg['epoch'],b['seq'])
            c.execute('COMMIT')
        except BaseException:
            c.execute('ROLLBACK');raise
    registry_sync = None
    coordinator = cfg.get('manifest', {}).get('coordinator')
    if accepted and b.get('pc') == coordinator and isinstance(b.get('monitoring_registry'), dict):
        try:
            from .monitoring_dashboard import apply_cluster_node_registry
            registry_sync = apply_cluster_node_registry(b['monitoring_registry'], coordinator_pc=coordinator)
        except (ValueError, OSError, TypeError) as exc:
            log.warning('Sinkronisasi master/prioritas coordinator tertunda: %s', type(exc).__name__)
            registry_sync = {'applied': False, 'error': type(exc).__name__}
    return {'accepted':accepted, 'monitoring_registry_sync':registry_sync}


def summary(day=None):
    from .monitoring_dashboard import config, lookup
    from zoneinfo import ZoneInfo
    cfg=configuration(); day=day or datetime.now(ZoneInfo(config()['timezone'])).date().isoformat()
    if date.fromisoformat(day).isoformat()!=day: raise ValueError('Tanggal tidak valid')
    if cfg['mode']=='independent':
        from .analysis_slot_leases import status as analysis_slot_status
        registered_nodes = len(lookup(config())[0])
        return {'day':day,'members':[],'rows':[],'projects':[],'mode':'independent',
                'analysis_slots':analysis_slot_status(cfg),
                'throughput':{'window_minutes':60,'target_nodes':24,'minimum_target_nodes':20,
                              'registered_master_nodes':registered_nodes,'max_possible_nodes':registered_nodes,
                              'processed_nodes':None,'complete':False,
                              'note':'Target tetap 24 simpul unik/jam; mode independent tidak mengagregasi snapshot PC.'}}
    entries={r['pc']:json.loads(r['payload']) for r in _schema().execute('SELECT pc,payload FROM uaip_multipc_snapshots WHERE epoch=? AND day=?',(cfg['epoch'],day))}
    members=[]; rows=[]; projects=[]
    today=datetime.now(ZoneInfo(config()['timezone'])).date().isoformat()
    for pc,name in cfg['manifest']['members'].items():
        b=entries.get(pc); age=max(0,time.time()-b['created']) if b else None
        state='missing' if b is None else ('historical' if day!=today else 'stale' if age>300 else 'recent')
        members.append({'id':pc,'name':name,'state':state,'age_seconds':round(age) if age is not None else None,'sequence':b['seq'] if b else None,'cpu_percent':(b.get('hardware') or {}).get('cpu_load_percent') if b else None,'ram_available_gb':(b.get('hardware') or {}).get('available_ram_gb') if b else None,'processed_nodes_last_hour':(b.get('throughput') or {}).get('processed_nodes') if b and state=='recent' and (b.get('throughput') or {}).get('window_minutes')==60 else None,'exported_nodes_last_hour':(b.get('throughput') or {}).get('exported_nodes') if b and state=='recent' and (b.get('throughput') or {}).get('window_minutes')==60 and 'exported_nodes' in (b.get('throughput') or {}) else None})
        if b:
            rows.extend({**r,'pc':name,'state':state} for r in b['rows'])
            projects.extend({**p,'pc':name,'state':state} for p in b['projects'])
    # Missing owner data is explicitly unknown, never a zero count.
    existing={_key(r['name']) for r in rows}
    for n in lookup(config())[0]:
        if _key(n) not in existing: rows.append({'name':n,'pc':cfg['manifest']['members'].get(owner(n,cfg=cfg),'conflict'),'state':'missing','total':None,'exported':None})
    from .multipc_reconcile import report as reconcile
    throughput_complete=bool(day==today and members and all(x['state']=='recent' and x.get('processed_nodes_last_hour') is not None for x in members))
    cluster_processed=sum(x['processed_nodes_last_hour'] or 0 for x in members) if throughput_complete else None
    export_complete=bool(throughput_complete and all(x.get('exported_nodes_last_hour') is not None for x in members))
    cluster_exported=sum(x['exported_nodes_last_hour'] or 0 for x in members) if export_complete else None
    registered_nodes=len(lookup(config())[0]); target_nodes=24; minimum_nodes=20
    try:
        from .analysis_slot_leases import status as analysis_slot_status
        analysis_slots = analysis_slot_status(cfg)
    except Exception as exc:
        analysis_slots = {'enforced': False, 'error': str(exc)[:300]}
    return {'reconciliation':reconcile(entries,cfg),'day':day,'mode':cfg['mode'],'members':members,'rows':rows,'projects':projects,'reported_video_count':sum(r.get('total') or 0 for r in rows),'reported_export_count':sum(r.get('exported') or 0 for r in rows),'complete':all(x['state'] in ('recent','historical') for x in members),'analysis_slots':analysis_slots,'throughput':{'window_minutes':60,'target_nodes':target_nodes,'minimum_target_nodes':minimum_nodes,'registered_master_nodes':registered_nodes,'max_possible_nodes':registered_nodes,'processed_nodes':cluster_processed,'exported_nodes':cluster_exported,'complete':throughput_complete,'export_complete':export_complete,'note':('Target tetap 24 simpul unik/jam; master belum memuat 24 simpul canonical.' if registered_nodes<24 else 'Target tepat 24 simpul unik/jam. Analisis selesai dan final export adalah metrik terpisah; nilai cluster hanya ditampilkan bila snapshot PC segar dan kompatibel.')}}


def status():
    cfg=configuration(); me=identity()
    handoff={}
    if cfg['mode']!='independent':
        c=_schema(); handoff={'pending':c.execute('SELECT count(*) FROM uaip_multipc_offers WHERE epoch=? AND acknowledged IS NULL',(cfg['epoch'],)).fetchone()[0],'acknowledged':c.execute('SELECT count(*) FROM uaip_multipc_offers WHERE epoch=? AND acknowledged IS NOT NULL',(cfg['epoch'],)).fetchone()[0],'received':c.execute('SELECT count(*) FROM uaip_multipc_receipts WHERE epoch=?',(cfg['epoch'],)).fetchone()[0]}
    from .maintenance_service import status as maintenance_status
    from .cluster_continuity import status as continuity_status
    from .remote_execution import status as remote_execution_status
    from .coordinator_lease import status as coordinator_status
    from .analysis_slot_leases import status as analysis_slot_status
    analysis_slots = analysis_slot_status(cfg)
    return {'continuity':continuity_status(),'coordinator_authority':coordinator_status(),'remote_execution':remote_execution_status(),'maintenance':maintenance_status(),'active_work':_local_active_work(),'handoff':handoff,'identity':me,'mode':cfg['mode'],'cluster_id':cfg.get('manifest',{}).get('cluster_id'),'epoch':cfg.get('epoch'),'members':cfg.get('manifest',{}).get('members',{}),'assignments':cfg.get('manifest',{}).get('assignments',{}),'priorities':cfg.get('manifest',{}).get('priorities',{}),'coordinator':cfg.get('manifest',{}).get('coordinator'),'unassigned_owner':cfg.get('manifest',{}).get('unassigned_owner'),'folder':cfg.get('folder'),'analysis_slots':analysis_slots,'restart_required':(_root()/'pending.json').exists(),'last_sync':_LAST.get(str(paths.data),{}),
            'sync_health': {'state':_LAST.get(str(paths.data),{}).get('state','not_yet_synced'),
                            'next_interval_seconds':_LAST.get(str(paths.data),{}).get('next_interval_seconds',90),
                            'cycle_seconds':_LAST.get(str(paths.data),{}).get('cycle_seconds'),
                            'consecutive_failures':_LAST.get(str(paths.data),{}).get('consecutive_failures',0),
                            'last_success_at':_LAST_SUCCESS.get(str(paths.data))}}


def _cycle():
    cfg=configuration()
    if cfg['mode']=='independent': return
    envelope=snapshot(); b=envelope['body']
    # Durable local outbox. Each day is a replaceable full-state snapshot; no deltas lost.
    out=_root()/'outbox'/cfg['epoch']; filename=f"{b['pc']}-{b['day']}.json"
    _atomic(out/filename,envelope)
    if cfg['mode']=='folder':
        root=Path(cfg['folder'])/'UAIP-exchange-v1'/cfg['epoch']
        # Read only expected filenames, no recursive traversal or shared database.
        sent_dir=_root()/'sent'/cfg['epoch']
        sent=0
        for local in (out/f"{cfg['self']}-{(date.fromisoformat(b['day'])-timedelta(days=i)).isoformat()}.json" for i in range(3)):
            if not local.is_file(): continue
            if local.name.startswith(cfg['self']+'-'):
                payload=_read(local); seq=payload['body']['seq']; marker=sent_dir/local.name
                if marker.exists() and _read(marker).get('seq')==seq: continue
                remote=root/local.name
                _atomic(remote,payload); _atomic(marker,{'seq':seq}); sent+=1
                if sent>=10: break
        for pc in cfg['manifest']['members']:
            if pc==cfg['self']: continue
            for days in range(3):
                d=(date.fromisoformat(b['day'])-timedelta(days=days)).isoformat()
                f=root/f'{pc}-{d}.json'
                if f.exists():
                    try:
                        envelope=_read(f)
                        if envelope.get('body',{}).get('pc')!=pc or envelope['body'].get('day')!=d: raise ValueError('Nama file tidak sesuai payload')
                        ingest(envelope)
                    except (OSError,ValueError,KeyError,TypeError): log.warning('Snapshot peer ditolak: %s',pc)
    _LAST[str(paths.data)]={'state':'ok','at':time.time()}
    _LAST_SUCCESS[str(paths.data)] = _LAST[str(paths.data)]['at']


def _loop():
    failures = 0
    while not _STOP.is_set():
        started = time.monotonic()
        try:
            _cycle()
            failures = 0
            try:
                active = sum(int(v or 0) for v in _local_active_work().values())
            except Exception:
                active = 0
            interval = 30 if active else 90
            _LAST[str(paths.data)] = {"state":"ok", "at":time.time(),
                "cycle_seconds":round(time.monotonic()-started,2), "active_work":active,
                "next_interval_seconds":interval, "error_type":None}
            _LAST_SUCCESS[str(paths.data)] = _LAST[str(paths.data)]['at']
        except Exception as e:
            failures += 1
            interval = min(300, 30 * (2 ** min(failures,3)))
            _LAST[str(paths.data)]={'state':'retry','at':time.time(),
                'cycle_seconds':round(time.monotonic()-started,2),
                'next_interval_seconds':interval,'consecutive_failures':failures,
                'error_type':type(e).__name__}
            log.warning('Sinkronisasi multi-PC tertunda: %s',type(e).__name__)
        finally:
            db.close_thread_conn()
        elapsed = time.monotonic() - started
        _STOP.wait(max(5.0, interval - elapsed))


def start():
    global _THREAD
    if _THREAD and _THREAD.is_alive(): return
    _STOP.clear(); _THREAD=threading.Thread(target=_loop,name='uaip-multipc',daemon=True); _THREAD.start()
    from . import cluster_continuity
    cluster_continuity.start()
    from . import replication_policy
    replication_policy.start()
    from . import remote_execution
    remote_execution.start()


def stop():
    _STOP.set()
    from . import cluster_continuity
    cluster_continuity.stop()
    from . import replication_policy
    replication_policy.stop()
    from . import remote_execution
    remote_execution.stop()

def owned_monitoring(report):
    if configuration()['mode']=='independent': return report
    return {**report,'alerts':[a for a in report['alerts'] if allows(a['node'])]}


def final_allowed(final_id):
    if configuration()['mode']=='independent': return True
    row=db.query_one('SELECT f.source_video_id,f.location_name,p.name,p.location_name AS project_location FROM final_videos f JOIN projects p ON f.project_id=p.id WHERE f.id=?',(final_id,))
    return bool(row and (video_allowed(row['source_video_id']) if row['source_video_id'] else allows(row['name'],row['location_name'],row['project_location'])))


def suggest_progress_manifest(day=None):
    from .monitoring_dashboard import config
    from zoneinfo import ZoneInfo
    from .multipc_reconcile import suggest_manifest
    cfg=configuration()
    if cfg['mode']=='independent' or cfg['self']!=cfg['manifest']['coordinator']:
        raise ValueError('Hanya koordinator cluster dapat membuat usulan manifest')
    today=datetime.now(ZoneInfo(config()['timezone'])).date().isoformat()
    day=day or today
    if day!=today:raise ValueError('Usulan progres hanya dari hari ini; data historis bukan keadaan terkini')
    entries={r['pc']:json.loads(r['payload']) for r in _schema().execute('SELECT pc,payload FROM uaip_multipc_snapshots WHERE epoch=? AND day=?',(cfg['epoch'],day))}
    return suggest_manifest(entries,cfg)
