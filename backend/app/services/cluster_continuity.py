"""Signed heartbeat, coordinator lease election and ordered successor status.
The shared path is independent of monitored PCs; SQLite stays local and only signed state projections cross SMB.
"""
from __future__ import annotations
import threading,time,hmac,hashlib
from pathlib import Path
from . import multipc as m
from . import telegram_alerts

INTERVAL=30
STALE=120
_STOP=threading.Event();_THREAD=None;_REGISTRY_STOP=threading.Event();_REGISTRY_THREAD=None
_CAPABILITY_THREAD=None
CAPABILITY_REFRESH_SECONDS = 300.0
REGISTRY_REQUEST_INTERVAL_SECONDS = 5.0
_STATE={};_LOCK=threading.Lock();_PROCESS_STARTED_AT=time.time()

def ring_order(cfg):
    manifest=cfg['manifest'];members=manifest['members']
    return manifest.get('ring') or sorted(members,key=lambda pc:(members[pc].casefold(),pc))

def successors(cfg,pc):
    ring=ring_order(cfg);i=ring.index(pc)
    return ring[i+1:]+ring[:i]

def envelope(body,cfg):
    return {'body':body,'hmac':m._sign(body,cfg)}

def verified(path,cfg):
    try:
        v=m._read(path);b=v['body']
        if b.get('epoch')!=cfg['epoch'] or not hmac.compare_digest(v['hmac'],m._sign(b,cfg)):return None
        return b
    except (OSError,ValueError,KeyError,TypeError):return None

def root(cfg):
    return Path(cfg['folder'])/'UAIP-continuity-v1'/cfg['epoch']

def tick(cfg=None,now=None,notify=True):
    cfg=cfg or m.configuration();now=time.time() if now is None else now
    if cfg['mode']!='folder':return {'mode':cfg['mode'],'members':[],'automatic_takeover':False}
    r=root(cfg);pc=cfg['self'];members=cfg['manifest']['members'];hb=r/'heartbeat'
    previous=verified(hb/(pc+'.json'),cfg)
    if previous and previous.get('process_started_at')==_PROCESS_STARTED_AT and -15<=now-float(previous.get('at') or 0)<=STALE:
        online_since=float(previous.get('online_since') or previous.get('at') or now)
    else:online_since=now
    try:
        from . import job_registry
        capability_snapshot=job_registry.peek_local_capabilities_snapshot()
        capabilities=capability_snapshot.get('capabilities') or {}
        capabilities_at=float(capability_snapshot.get('observed_at') or 0.0)
    except Exception:
        capabilities={};capabilities_at=0.0
    m._atomic(hb/(pc+'.json'),envelope({'epoch':cfg['epoch'],'pc':pc,'at':now,
        'process_started_at':_PROCESS_STARTED_AT,'online_since':online_since,
        'capabilities_at':capabilities_at,'capabilities':capabilities},cfg))
    rows={}
    for peer in ring_order(cfg):
        b=verified(hb/(peer+'.json'),cfg);age=None
        if b and b.get('pc')==peer:
            try:
                delta=now-float(b['at']);age=round(max(0,delta)) if -15<=delta<=365*86400 else None
            except (ValueError,TypeError,OverflowError):pass
        caps=(b.get('capabilities') if b and age is not None and age<=STALE
              and -15<=now-float(b.get('capabilities_at') or 0)<=600 else {})
        caps=caps if isinstance(caps,dict) else {}
        rows[peer]={'id':peer,'name':members[peer],'age_seconds':age,
            'state':'unknown' if age is None else 'online' if age<=STALE else 'stale',
            'capabilities':{k:caps.get(k) for k in ('ram_available_gb','ram_total_gb','cpu_load_percent',
                'free_disk_gb','resource_tier','gpu_mode','nvenc_available','ffmpeg_available') if k in caps},
            'capabilities_fresh':bool(caps)}
    try:
        from . import coordinator_lease
        authority=coordinator_lease.tick(cfg,rows,now)
    except Exception as exc:
        authority={'state':'authority_unavailable','automatic_takeover':True,'error_type':type(exc).__name__}
    for peer,row in rows.items():
        next_pc=next((x for x in successors(cfg,peer) if rows[x]['state']=='online'),None)
        row.update(successor=next_pc,successor_name=members.get(next_pc))
        if not notify or next_pc!=pc or peer==pc or row['state']=='unknown':continue
        f=r/'alerts'/(peer+'.json');old=verified(f,cfg) or {}
        # Durable outbox delivery is asynchronous: a Telegram timeout must never
        # block heartbeat publication or coordinator lease renewal.
        if row['state']=='stale':
            if old.get('state') in ('stale','queued_stale'):
                continue
            event='stale';process_identity=str((verified(hb/(peer+'.json'),cfg) or {}).get('process_started_at') or 'unknown')
            text=f"UAIP · PERINGATAN MULTI-PC\nPC: {row['name']}\nHeartbeat tidak diterima selama {row['age_seconds']} detik.\nKandidat cadangan: {members[pc]}\nStatus: takeover hanya dilakukan setelah lease, credential shadow, snapshot registry dan fencing terverifikasi."
        elif row['state']=='online' and old.get('state') in ('stale','queued_stale'):
            event='recovered';process_identity=str((verified(hb/(peer+'.json'),cfg) or {}).get('process_started_at') or 'unknown')
            text=f"UAIP · PEMULIHAN MULTI-PC\nPC: {row['name']}\nHeartbeat kembali diterima.\nPeriksa pekerjaan yang tertunda sebelum melanjutkan."
        else:
            continue
        transition_anchor=str(old.get('at') or process_identity)
        delivery_key=hashlib.sha256(f"{cfg['epoch']}|{peer}|{event}|{process_identity}|{transition_anchor}".encode()).hexdigest()
        if old.get('delivery_key')==delivery_key and old.get('state') in ('queued_stale','queued_recovered','stale','recovered'):
            continue
        receipt=telegram_alerts.enqueue_message(text,dedupe_key='multipc:'+delivery_key,delivery_keys=[delivery_key])
        if receipt.get('queued') or receipt.get('deduplicated'):
            marker_state='queued_stale' if event=='stale' else 'queued_recovered'
            m._atomic(f,envelope({'epoch':cfg['epoch'],'pc':peer,'state':marker_state,
                'delivery_key':delivery_key,'outbox_message_id':receipt.get('message_id'),'at':now},cfg))
    return {'mode':'folder','members':list(rows.values()),'heartbeat_seconds':INTERVAL,'registry_request_interval_seconds':REGISTRY_REQUEST_INTERVAL_SECONDS,'stale_seconds':STALE,'checked_at':now,
            'automatic_takeover':True,'authority':authority}

def _capability_loop():
    """Refresh hardware probes off the heartbeat path; slow FFmpeg probes cannot stall leases."""
    while not _REGISTRY_STOP.is_set():
        try:
            from . import job_registry
            job_registry.local_capabilities(force=True)
        except Exception as exc:
            import logging
            logging.getLogger('dvp.cluster-capabilities').warning('Capability refresh deferred: %s: %s', type(exc).__name__, exc)
        _REGISTRY_STOP.wait(CAPABILITY_REFRESH_SECONDS)

def _registry_loop():
    """Process coordinator requests on a bounded five-second cadence, separate from heartbeats."""
    while not _REGISTRY_STOP.is_set():
        try:
            from . import job_registry
            job_registry.process_pending(m.configuration(),max_requests=8)
        except Exception as exc:
            import logging
            logging.getLogger('dvp.cluster-registry').warning('Registry request cycle deferred: %s',type(exc).__name__)
        _REGISTRY_STOP.wait(REGISTRY_REQUEST_INTERVAL_SECONDS)

def status():
    with _LOCK:return dict(_STATE) or {'members':[],'heartbeat_seconds':INTERVAL,'stale_seconds':STALE,'automatic_takeover':False,'state':'not_started'}

def start():
    global _THREAD,_REGISTRY_THREAD,_CAPABILITY_THREAD
    if _THREAD and _THREAD.is_alive():return
    _STOP.clear();_REGISTRY_STOP.clear()
    _REGISTRY_THREAD=threading.Thread(target=_registry_loop,daemon=True,name='cluster-registry-fast')
    _REGISTRY_THREAD.start()
    _CAPABILITY_THREAD=threading.Thread(target=_capability_loop,daemon=True,name='cluster-capability-refresh')
    _CAPABILITY_THREAD.start()
    def loop():
        while not _STOP.is_set():
            try:
                state=tick()
                from . import job_registry
                job_registry.tick(m.configuration())
            except Exception as exc:state={'members':[],'state':'exchange_unavailable','error_type':type(exc).__name__,'automatic_takeover':False}
            with _LOCK:_STATE.clear();_STATE.update(state)
            _STOP.wait(INTERVAL)
    _THREAD=threading.Thread(target=loop,daemon=True,name='cluster-heartbeat');_THREAD.start()

def stop():
    _STOP.set();_REGISTRY_STOP.set()
    for thread in (_THREAD,_REGISTRY_THREAD,_CAPABILITY_THREAD):
        if thread and thread.is_alive():thread.join(timeout=2.0)
