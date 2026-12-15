"""Loopback configuration and signed snapshot import/export; not a LAN listener."""
from fastapi import APIRouter, HTTPException, Request, Depends
from urllib.parse import urlsplit
import ipaddress
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
import json, time, shutil
from pathlib import Path
from ..core.config import paths
from ..services import multipc as m

def local_only(request: Request):
    try:
        host=urlsplit('http://'+request.headers.get('host','')).hostname
        peer=ipaddress.ip_address(request.client.host)
        if host not in ('localhost','127.0.0.1','::1') or not peer.is_loopback: raise ValueError()
    except (ValueError,AttributeError): raise HTTPException(403,'Multi-PC setup hanya untuk localhost')

router=APIRouter(prefix='/api/v2/multipc',tags=['Multi-PC local'],dependencies=[Depends(local_only)])

def _require_node_registry_authority():
    # In a cluster, only the coordinator may mutate the authoritative node master.
    try:
        state = m.configuration()
        if state.get('mode') != 'independent':
            manifest = state.get('manifest') or {}
            if state.get('self') != manifest.get('coordinator'):
                raise HTTPException(409, 'Master simpul/prioritas cluster hanya dapat diubah dari PC koordinator. Perubahan koordinator akan disinkronkan melalui snapshot bertanda tangan ke PC anggota.')
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(409, 'Status otoritas Multi-PC belum dapat diverifikasi; perubahan master ditahan agar tidak hanya tersimpan lokal.') from exc


async def body(request):
    if request.headers.get('origin') and request.headers['origin'] not in ('http://'+request.headers.get('host',''),'https://'+request.headers.get('host','')):
        raise HTTPException(403,'Origin tidak diizinkan')
    if request.headers.get('content-type','').split(';')[0]!='application/json': raise HTTPException(415,'Gunakan JSON')
    raw=bytearray()
    async for part in request.stream():
        raw.extend(part)
        if len(raw)>m._MAX: raise HTTPException(413,'Payload terlalu besar')
    try:
        v=json.loads(raw)
        if not isinstance(v,dict): raise ValueError()
        return v
    except ValueError: raise HTTPException(400,'JSON tidak valid')

@router.get('/status')
def status(): return m.status()

@router.get('/coordinator')
def coordinator_status():
    from ..services import coordinator_lease
    return {**coordinator_lease.status(),'lease':coordinator_lease.current(m.configuration())}

@router.post('/coordinator/provision-shadow')
async def coordinator_provision_shadow(request:Request):
    from ..services import coordinator_lease
    d=await body(request)
    try:return await run_in_threadpool(coordinator_lease.provision_shadow,d.get('target'))
    except (ValueError,RuntimeError,OSError) as exc:raise HTTPException(409,str(exc)) from exc

@router.get('/summary')
def summary(day:str|None=None): return m.summary(day)

@router.get('/manifest/draft')
def manifest_draft():
    try: return JSONResponse(m.load_manifest_draft(),headers={'Cache-Control':'no-store'})
    except (ValueError,KeyError,TypeError): raise HTTPException(409,'Manifest draft tersimpan tidak valid; impor ulang file manifest yang benar.')

@router.post('/manifest/draft')
async def save_manifest_draft(request:Request):
    d=await body(request)
    try: return JSONResponse(await run_in_threadpool(m.save_manifest_draft,d.get('manifest')),headers={'Cache-Control':'no-store'})
    except (ValueError,KeyError,TypeError): raise HTTPException(400,'Manifest draft ditolak: schema, identitas, assignment, atau prioritas tidak valid.')

@router.get('/catalog')
def catalog():
    from ..services.project_catalog import catalog as projects
    from ..services.monitoring_dashboard import config,lookup
    return {'projects':projects(),'monitoring':lookup(config())[0]}

@router.get('/nodes')
def node_registry():
    from ..services.monitoring_dashboard import node_registry as read_nodes
    result = read_nodes()
    try:
        from ..workers import batch_worker
        runtime = batch_worker.runtime_status()
        dispatcher = runtime.get('dispatcher') or {}
        from ..core.uaip.admission import capacity_diagnostics
        capacity = capacity_diagnostics()
        result['scheduler'] = {
            'dispatcher_alive': bool(runtime.get('dispatcher_alive')),
            'executor_available': bool(runtime.get('executor_available')),
            'last_tick_at': dispatcher.get('last_tick_at'),
            'last_selected_count': int(dispatcher.get('last_selected_count') or dispatcher.get('last_dispatched') or 0),
            'priority_candidate_rows': int(dispatcher.get('last_priority_candidate_rows') or 0),
            'priority_queue_preview': list(dispatcher.get('priority_queue_preview') or []),
            'effective_global_limit': int(dispatcher.get('last_effective_global_limit') or capacity.get('max_jobs') or 0),
            'capacity_allowed': bool(capacity.get('allowed')),
            'capacity_reason': capacity.get('reason'),
            'last_error': dispatcher.get('last_error'),
        }
    except Exception as exc:
        result['scheduler'] = {'dispatcher_alive': False, 'diagnostic_error': str(exc)[:240]}
    return result

@router.post('/nodes/add')
async def node_add(request:Request):
    _require_node_registry_authority()
    from ..services.monitoring_dashboard import add_node
    d=await body(request)
    if not isinstance(d.get('name'),str) or not isinstance(d.get('priority',False),bool):
        raise HTTPException(422,'Nama simpul wajib berupa teks dan priority harus boolean.')
    try:return await run_in_threadpool(add_node,d['name'],d.get('priority',False))
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc

@router.post('/nodes/priority')
async def node_priority(request:Request):
    _require_node_registry_authority()
    from ..services.monitoring_dashboard import set_node_priority
    d=await body(request)
    if not isinstance(d.get('name'),str) or not isinstance(d.get('priority'),bool):
        raise HTTPException(422,'Nama simpul dan status priority wajib diisi.')
    try:
        result = await run_in_threadpool(set_node_priority, d['name'], d['priority'])
        from ..services.monitoring_dashboard import config as read_config, _resolve_registered_node
        cfg = await run_in_threadpool(read_config)
        canonical = _resolve_registered_node(d['name'], cfg)
        row = next((item for item in result.get('nodes', []) if item.get('name') == canonical), None)
        if row is None or bool(row.get('priority')) is not d['priority']:
            raise HTTPException(500, 'Status prioritas belum berhasil diverifikasi setelah penyimpanan. Coba ulangi dan periksa storage monitoring.')
        scheduler_effect = {}
        dispatcher_woken = False
        try:
            from ..workers import batch_worker
            dispatcher_woken = bool(batch_worker.request_dispatch())
            runtime = batch_worker.runtime_status()
            dispatcher = runtime.get('dispatcher') or {}
            from ..core.uaip.admission import capacity_diagnostics
            capacity = capacity_diagnostics()
            scheduler_effect = {
                'dispatcher_alive': bool(runtime.get('dispatcher_alive')),
                'executor_available': bool(runtime.get('executor_available')),
                'effective_global_limit': int(dispatcher.get('last_effective_global_limit') or capacity.get('max_jobs') or 0),
                'capacity_allowed': bool(capacity.get('allowed')),
                'capacity_reason': capacity.get('reason'),
                'priority_candidate_rows': int(dispatcher.get('last_priority_candidate_rows') or 0),
                'priority_queue_preview': list(dispatcher.get('priority_queue_preview') or []),
                'last_tick_at': dispatcher.get('last_tick_at'),
                'last_error': dispatcher.get('last_error'),
            }
        except Exception as exc:
            scheduler_effect = {'dispatcher_alive': False, 'effective_global_limit': 0,
                                'diagnostic_error': str(exc)[:240]}
        rank = (0 if row.get('critical') else
                next((i + 1 for i, name in enumerate(cfg.get('priority', [])) if name == canonical), 999))
        cluster_state = m.configuration()
        is_cluster_coordinator = (cluster_state.get('mode') != 'independent')
        return {**result, 'updated_node': row, 'persisted': True,
                'priority_applies_from': 'immediate_dispatch_wakeup' if dispatcher_woken else 'next_dispatch_cycle',
                'dispatcher_woken': dispatcher_woken, 'scheduler_effect': scheduler_effect,
                'cluster_registry_sync': 'next_signed_coordinator_snapshot' if is_cluster_coordinator else 'local_independent',
                'cluster_sync_expected_seconds': 90 if is_cluster_coordinator else 0,
                'effective_priority_rank': rank}
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc

@router.post('/nodes/critical')
async def node_critical(request:Request):
    _require_node_registry_authority()
    from ..services.monitoring_dashboard import set_node_critical
    d=await body(request)
    if not isinstance(d.get('name'),str) or not isinstance(d.get('critical'),bool):
        raise HTTPException(422,'Nama simpul wajib berupa teks dan critical harus boolean.')
    try:
        result = await run_in_threadpool(set_node_critical, d['name'], d['critical'])
        dispatcher_woken = False
        try:
            from ..workers import batch_worker
            dispatcher_woken = bool(batch_worker.request_dispatch())
        except Exception:
            pass
        row = result.get('updated_node') or {}
        return {**result, 'dispatcher_woken': dispatcher_woken,
                'operator_message': f"{d['name']}: {'CRITICAL (prioritas tertinggi)' if d['critical'] else 'Critical dinonaktifkan'} tersimpan."}
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc

@router.post('/nodes/alias')
async def node_alias(request:Request):
    _require_node_registry_authority()
    from ..services.monitoring_dashboard import add_node_alias
    d=await body(request)
    if not isinstance(d.get('alias'),str) or not isinstance(d.get('canonical_name'),str):
        raise HTTPException(422,'Alias dan nama simpul master wajib diisi.')
    try:return await run_in_threadpool(add_node_alias,d['alias'],d['canonical_name'])
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.post('/nodes/import')
async def node_registry_import(request:Request):
    _require_node_registry_authority()
    from ..services.monitoring_dashboard import import_node_registry
    d=await body(request)
    try:return await run_in_threadpool(import_node_registry,d)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc

@router.post('/manifest/new')
async def new(request:Request):
    await body(request)
    manifest=await run_in_threadpool(m.new_manifest)
    manifest=await run_in_threadpool(m.auto_assign,manifest)
    saved=await run_in_threadpool(m.save_manifest_draft,manifest)
    return JSONResponse(saved,headers={'Cache-Control':'no-store'})

@router.post('/manifest/assign')
async def assign(request:Request):
    d=await body(request)
    try:
        manifest=await run_in_threadpool(m.auto_assign,d)
        saved=await run_in_threadpool(m.save_manifest_draft,manifest)
        return JSONResponse(saved,headers={'Cache-Control':'no-store'})
    except (ValueError,KeyError,TypeError): raise HTTPException(400,'Usulan assignment ditolak: manifest tidak valid.')

@router.post('/configure')
async def configure(request:Request):
    d=await body(request)
    return await run_in_threadpool(m.stage,d.get('mode'),d.get('manifest'),d.get('folder',''))

@router.post('/snapshot')
async def snapshot(request:Request):
    d=await body(request)
    return JSONResponse(await run_in_threadpool(m.snapshot,d.get('day')),headers={'Cache-Control':'no-store'})

@router.post('/import')
async def ingest(request:Request):
    d=await body(request)
    try: return await run_in_threadpool(m.ingest,d)
    except (ValueError,KeyError,TypeError,OverflowError): raise HTTPException(400,'Snapshot ditolak: format, signature, ownership, atau manifest tidak cocok')

@router.post('/manifest/progress-suggestion')
async def progress_suggestion(request:Request):
    d=await body(request)
    try:
        result=await run_in_threadpool(m.suggest_progress_manifest,d.get('day'))
        saved=await run_in_threadpool(m.save_manifest_draft,result['manifest'])
        return JSONResponse({**result,'draft_revision':saved['revision'],'draft_sha256':saved['sha256']},headers={'Cache-Control':'no-store'})
    except ValueError as exc:raise HTTPException(409,str(exc))

@router.get('/transfers')
def transfer_list():
    from ..services import project_transfer
    try:return project_transfer.listing()
    except (ValueError,OSError) as e:raise HTTPException(409,'Transfer tidak tersedia. Periksa mode folder bersama dan izin.') from e

@router.post('/transfers/stage')
async def transfer_stage(request:Request):
    from ..services import project_transfer
    from ..compiler.store import CompilerError
    d=await body(request)
    try:return await run_in_threadpool(project_transfer.stage,d.get('project_id'),d.get('target'))
    except (ValueError,CompilerError) as e:raise HTTPException(422,str(e)) from e
    except (OSError,TypeError,KeyError):raise HTTPException(409,'Transfer gagal; sumber tidak dihapus.')

@router.post('/transfers/restore')
async def transfer_restore(request:Request):
    from ..services import project_transfer
    from ..compiler.store import CompilerError
    d=await body(request)
    try:return await run_in_threadpool(project_transfer.restore,d.get('id'))
    except (ValueError,CompilerError) as e:raise HTTPException(422,str(e)) from e
    except (OSError,TypeError,KeyError):raise HTTPException(409,'Pemulihan gagal; paket tetap tersedia.')

@router.post('/transfers/cleanup')
async def transfer_cleanup(request:Request):
    from ..services import project_transfer
    d=await body(request)
    try:return await run_in_threadpool(project_transfer.cleanup,d.get('id'))
    except ValueError as e:raise HTTPException(422,str(e)) from e
    except (OSError,TypeError,KeyError):raise HTTPException(409,'Pembersihan staging tertunda; proyek asli tidak dihapus.')

@router.get('/registry')
def registry_status():
    from ..services import job_registry
    return job_registry.status(m.configuration())

@router.get('/maintenance-digest')
def maintenance_digest():
    """One bounded local summary of peer health, registry, transfers and SQLite storage."""
    from ..services import job_registry, replication_policy, project_transfer
    cfg=m.configuration();cluster=m.status();registry=job_registry.status(cfg)
    policy=replication_policy.get();transfer_state=project_transfer.listing()
    transfers=transfer_state.get('transfers',[])
    jobs=registry.get('jobs',[])
    job_counts={}
    for row in jobs:job_counts[row.get('state','unknown')]=job_counts.get(row.get('state','unknown'),0)+1
    transfer_counts={}
    for row in transfers:transfer_counts[row.get('state','unknown')]=transfer_counts.get(row.get('state','unknown'),0)+1
    db_root=Path(paths.data)/'database';db_files=[]
    if db_root.is_dir():
        for file in sorted(db_root.glob('*.sqlite3')):
            if file.is_file() and not file.is_symlink():db_files.append({'name':file.name,'size_bytes':file.stat().st_size})
    try:
        disk=shutil.disk_usage(paths.data)
        disk_info={'total_bytes':disk.total,'used_bytes':disk.used,'free_bytes':disk.free,'free_percent':round(disk.free/max(1,disk.total)*100,2)}
    except OSError:disk_info={'state':'unavailable'}
    continuity=cluster.get('continuity') or {};members=continuity.get('members') or []
    stale=[{'id':x.get('id'),'name':x.get('name'),'age_seconds':x.get('age_seconds')} for x in members if x.get('state')=='stale']
    retries=[{'project_id':pid,'error_type':v.get('error_type')} for pid,v in (policy.get('projects') or {}).items() if v.get('state')=='retry']
    warnings=[]
    if stale:warnings.append({'code':'peer_stale','count':len(stale),'detail':'Heartbeat terlambat; verifikasi jaringan dan PC sebelum tindakan takeover.'})
    if registry.get('state')!='available' and cfg.get('mode')=='folder':warnings.append({'code':'registry_unavailable','detail':'SQLite coordinator registry tidak tersedia.'})
    if retries:warnings.append({'code':'replication_retry','count':len(retries),'detail':'Ada proyek terpilih yang menunggu replikasi ulang.'})
    if disk_info.get('free_percent') is not None and disk_info['free_percent']<15:warnings.append({'code':'disk_low','detail':'Ruang disk lokal di bawah 15%.'})
    return {'generated_at':time.time(),'database':'SQLite','mode':cfg.get('mode'),'heartbeat_seconds':continuity.get('heartbeat_seconds',30),
            'stale_seconds':continuity.get('stale_seconds',120),'automatic_takeover':bool((cluster.get('coordinator_authority') or {}).get('automatic_takeover')),'coordinator_authority':cluster.get('coordinator_authority') or {},'members':members,'stale_peers':stale,
            'remote_execution':cluster.get('remote_execution') or {},
            'registry':{'state':registry.get('state'),'jobs_by_state':job_counts,'lease_seconds':job_registry.LEASE,
                        'hardware_aware_admission':registry.get('hardware_aware_admission',False),
                        'dependency_compatibility':registry.get('dependency_compatibility',False),
                        'remote_execution_enabled':registry.get('remote_execution_enabled',False),
                        'artifact_return_enabled':registry.get('artifact_return_enabled',False),
                        'automatic_failback_enabled':registry.get('automatic_failback_enabled',False),
                        'replica_lifecycle_enabled':registry.get('replica_lifecycle_enabled',False)},
            'replication':{'selected_projects':len(policy.get('projects') or {}),'retrying_projects':retries},
            'transfers':{'count':len(transfers),'by_state':transfer_counts},'disk':disk_info,'sqlite_files':db_files,'warnings':warnings}

@router.post('/registry/register-transfer')
async def registry_register_transfer(request:Request):
    from ..services import job_registry,project_transfer
    d=await body(request);cfg=m.configuration()
    try:
        _,b=project_transfer._manifest(cfg,d.get('id'))
        if b['sender']!=cfg['self']:raise ValueError('Hanya pemilik paket yang mendaftarkan snapshot.')
        return job_registry.submit(cfg,{'op':'register','job_id':b['id'],'project':b['project']['id'],'manifest':m._sign(b,cfg),'requirements':job_registry.requirements_for_project(b['project'])})
    except (ValueError,OSError,TypeError,KeyError) as e:raise HTTPException(422,'Paket tidak valid atau bukan milik PC ini.') from e

@router.post('/registry/claim-transfer')
async def registry_claim_transfer(request:Request):
    from ..services import job_registry,project_transfer
    d=await body(request);cfg=m.configuration()
    try:
        _,b=project_transfer._manifest(cfg,d.get('id'))
        if b['target']!=cfg['self']:raise ValueError('Bukan tujuan.')
        return job_registry.submit(cfg,{'op':'claim','job_id':b['id'],'transfer_id':b['id'],'manifest':m._sign(b,cfg),'capabilities':job_registry.local_capabilities()})
    except (ValueError,OSError,TypeError,KeyError) as e:raise HTTPException(422,'Paket bukan tujuan PC ini.') from e

@router.get('/replication')
def replication_status():
    from ..services import replication_policy
    return replication_policy.get()

@router.post('/replication')
async def replication_config(request:Request):
    from ..services import replication_policy
    from ..compiler.store import CompilerError
    d=await body(request)
    if type(d.get('enabled')) is not bool:raise HTTPException(422,'enabled harus boolean.')
    try:return await run_in_threadpool(replication_policy.configure,d.get('project_id'),d['enabled'])
    except (ValueError,CompilerError,TypeError):raise HTTPException(422,'Proyek tidak valid.')
