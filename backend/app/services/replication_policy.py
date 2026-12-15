"""Opt-in project snapshot replication for fenced Compiler failover.
Snapshots are staged every five minutes; remote execution begins only after the
owner is stale and a successor receives a valid lease. Cleanup waits for return QA.
Runs on a separate worker, not the 30-second heartbeat thread.
"""
import time,threading,json,hashlib
from ..core.config import paths
from ..core.atomic_io import atomic_write_json
from . import multipc as m, cluster_continuity as cc, project_transfer as pt, job_registry as registry
from ..compiler import store
_STOP=threading.Event();_WAKE=threading.Event();_THREAD=None;_LOCK=threading.Lock()

def _file():return paths.data/'compiler'/'replication_policy.json'
def get():
    try:return json.loads(_file().read_text(encoding='utf8'))
    except (OSError,ValueError):return {'projects':{},'interval':300}
def configure(pid,enabled):
    project=store.get_project(pid)
    if enabled and (not project.get('clips') or float(project.get('duration') or store.project_duration(project))<=0):
        raise ValueError('Failover render hanya dapat diaktifkan untuk proyek yang memiliki timeline dan durasi valid.')
    with _LOCK:
        policy=get();rows=policy['projects']
        if enabled:rows.setdefault(pid,{})
        else:rows.pop(pid,None)
        _file().parent.mkdir(parents=True,exist_ok=True);atomic_write_json(_file(),policy)
    _WAKE.set()
    return policy

def tick():
    cfg=m.configuration()
    if cfg['mode']!='folder':return
    status=cc.status();target=next((v.get('successor') for v in status.get('members',[]) if v['id']==cfg['self']),None)
    if not target:return
    # At most one changed project per cycle. No bulk copy of all projects.
    for pid,old in get()['projects'].items():
        try:
            p=store.get_project(pid);idx=store.all_media();finger=[]
            for mid in sorted({c.get('media_id') for c in p['clips'] if c.get('media_id')}):
                from pathlib import Path
                st=Path(idx[mid]['path']).stat();finger.append((mid,st.st_size,st.st_mtime_ns))
            sig=hashlib.sha256(json.dumps([p,finger],sort_keys=True).encode()).hexdigest()
            if old.get('signature')==sig and old.get('target')==target:continue
            # If disk is constrained, preserve the existing snapshot and defer.
            result=pt.stage(pid,target);_,b=pt._manifest(cfg,result['id'])
            registry.submit(cfg,{'op':'register','job_id':b['id'],'project':pid,'manifest':m._sign(b,cfg),'requirements':registry.requirements_for_project(p)})
            # Explicit signed opt-in marker: only projects selected in this policy
            # may be executed on a successor after the owner heartbeat is stale.
            marker={'epoch':cfg['epoch'],'transfer_id':b['id'],'origin':cfg['self'],'target':target,
                    'project_id':pid,'mode':'automatic_failover_render','created_at':time.time(),
                    'expected_duration':float(p.get('duration') or 0)}
            m._atomic(pt._path(cfg,b['id'])/'remote-execution.json',cc.envelope(marker,cfg))
            state={'signature':sig,'target':target,'transfer_id':result['id'],'last_success':time.time(),'state':'staged'}
        except Exception as exc:state={**old,'state':'retry','error_type':type(exc).__name__,'last_attempt':time.time()}
        with _LOCK:
            v=get()
            if pid in v['projects']:v['projects'][pid]=state;atomic_write_json(_file(),v)
        break

def start():
    global _THREAD
    if _THREAD and _THREAD.is_alive():return
    _STOP.clear();_WAKE.clear()
    def loop():
        while not _STOP.is_set():
            try:tick()
            except Exception:pass
            _WAKE.wait(300);_WAKE.clear()
    _THREAD=threading.Thread(target=loop,daemon=True,name='project-replication');_THREAD.start()
def stop():_STOP.set();_WAKE.set()
