"""Read-only Trimmer queue observability. Never changes admission or deletes media."""
from datetime import datetime, timedelta
from pathlib import Path
import copy
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from ..core.config import paths
from ..database import db
from ..core.uaip import admission
from ..core.uaip.resources import resource_snapshot, MIN_ANALYSIS_RAM_GB
from . import multipc, monitoring_dashboard, editorial_pipeline
from .site_identity import key

_LOG = logging.getLogger(__name__)
_QUEUE_STATUS_LOCK = threading.RLock()
_QUEUE_STATUS_CACHE = None
_QUEUE_STATUS_CACHE_AT = 0.0
_QUEUE_STATUS_REFRESHING = False
_QUEUE_STATUS_FAILURES = 0
_QUEUE_STATUS_RETRY_AFTER = 0.0
_QUEUE_STATUS_LAST_ERROR = None
_QUEUE_STATUS_TTL_SECONDS = 120.0
_QUEUE_STATUS_REFRESH_STARTED_AT = 0.0
_QUEUE_STATUS_REFRESH_GENERATION = 0
_QUEUE_STATUS_REFRESH_THREADS: set[threading.Thread] = set()
_QUEUE_STATUS_REFRESH_TIMEOUT_SECONDS = 120.0
_QUEUE_STATUS_MAX_REFRESH_THREADS = 2
_QUEUE_STATUS_REFRESHER_THREAD: threading.Thread | None = None
_QUEUE_STATUS_REFRESHER_STOP = threading.Event()
_QUEUE_STATUS_REFRESHER_INTERVAL_SECONDS = 30.0
_QUEUE_STATUS_RECOVERY_THREAD: threading.Thread | None = None
_QUEUE_STATUS_RECOVERY_PROCESS: subprocess.Popen | None = None
_QUEUE_STATUS_RECOVERY_TIMEOUT_SECONDS = 90.0
_QUEUE_STATUS_RECOVERY_LAST_AT = None
_QUEUE_STATUS_RECOVERY_LAST_ERROR = None
_QUEUE_STATUS_REFRESHER_LAST_TICK_AT = None
_QUEUE_STATUS_REFRESHER_LAST_TICK_SECONDS = None
_QUEUE_STATUS_REFRESHER_LAST_ERROR = None
_QUEUE_STATUS_REFRESHER_TICKS = 0


def _build_queue_status(runtime_context: dict | None = None):
    from ..workers import batch_worker
    from .hourly_slot import event_slot_keys
    if isinstance(runtime_context, dict):
        worker_status = runtime_context.get("worker_status") or {}
        cluster_slots = worker_status.get("cluster_analysis_slots") or {"mode": "unknown", "enforced": False}
        a = runtime_context.get("admission") or admission.admission_status(include_capacity=False)
        active = {int(value) for value in (runtime_context.get("active_item_ids") or [])}
        active_node_keys = {str(value) for value in (runtime_context.get("active_node_keys") or [])}
        active_project_ids = {int(value) for value in (runtime_context.get("active_project_ids") or [])}
        active_batch_ids = {int(value) for value in (runtime_context.get("active_batch_ids") or [])}
    else:
        worker_status = batch_worker.runtime_status()
        cluster_slots = worker_status.get('cluster_analysis_slots') or {"mode": "independent", "enforced": False}
        a = admission.admission_status(include_capacity=False)
        active = set(batch_worker.active_items())
        with batch_worker._lock:
            active_node_keys = {node for node in batch_worker._active_nodes if batch_worker._active_node_count(node) > 0}
            active_project_ids = {int(pid) for pid in batch_worker._active_projects if batch_worker._active_project_count(pid) > 0}
            active_batch_ids = {int(bid) for bid in batch_worker._active_batches if batch_worker._active_batch_count(bid) > 0}
    r = resource_snapshot()
    s = r['summary']
    cap = int(admission.capacity_diagnostics(r).get('max_jobs') or 0)
    settings = db.get_settings()
    recommendations = r.get('recommendations') or {}
    raw_resource_limit = recommendations.get('max_trimmer_concurrency')
    if raw_resource_limit is None:
        raw_resource_limit = recommendations.get('max_ai_jobs', 1)
    resource_limit = max(0, min(3, int(raw_resource_limit if raw_resource_limit is not None else 1)))
    configured_global = max(1, min(3, int(settings.get('global_trimmer_concurrency') or settings.get('default_concurrency') or 3)))
    effective_limit = min(3, cap, resource_limit, configured_global)
    if cluster_slots.get("enforced"):
        effective_limit = min(effective_limit, max(0, int(cluster_slots.get("free_slots") or 0)) + len(active))
    cfg=monitoring_dashboard.config(); _, aliases=monitoring_dashboard.lookup(cfg)
    master=set(cfg['nodes'])
    def canonical(row):
        for n in (row.get('location_name'),row.get('project_location'),row.get('project_name')):
            match=aliases.get(key(n))
            if match in master: return match
        return None
    rows = db.query("""SELECT i.id,i.video_id,i.status,i.stage,i.progress,i.started_at,i.last_progress_at,i.retry_after,
        b.status AS batch_status,b.id AS batch_id,b.project_id,v.filename,v.location_name,
        COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date,
        COALESCE(NULLIF(v.event_time,''),g.event_time) AS event_time,
        p.name AS project_name,p.location_name AS project_location
        FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id JOIN source_videos v ON v.id=i.video_id
        LEFT JOIN location_groups g ON g.id=v.location_group_id
        JOIN projects p ON p.id=b.project_id WHERE b.status IN ('running','queued')
        AND i.status IN ('waiting','analyzing','analyzed','processing')""")
    def reservation_node(row):
        raw = row.get('location_name') or row.get('project_location') or row.get('project_name') or ''
        try:
            return monitoring_dashboard.canonical_node_key(raw, cfg) if raw else '__unknown_node__'
        except Exception:
            return key(raw) if raw else '__unknown_node__'
    for row in rows:
        if row.get('status') in ('analyzing','analyzed','processing'):
            active_node_keys.add(reservation_node(row))
            if row.get('project_id') is not None: active_project_ids.add(int(row['project_id']))
            if row.get('batch_id') is not None: active_batch_ids.add(int(row['batch_id']))
    now=time.time()
    cutoff=(datetime.now()-timedelta(minutes=60)).isoformat(timespec='seconds')
    history_cutoff=(datetime.now()-timedelta(days=90)).isoformat(timespec='seconds')
    # The dispatcher already maintains this exact 90-day event-slot projection.
    # Reuse its cache and completion overlay instead of issuing a second full
    # history scan every time the UI snapshot is rebuilt.
    try:
        processed_event_slots, legacy_recent_node_keys, _processed_nodes = (
            batch_worker._load_completed_slot_context(cfg, history_cutoff)
        )
    except Exception:
        _LOG.exception("Queue snapshot tidak dapat menggunakan cache riwayat dispatcher.")
        processed_event_slots, legacy_recent_node_keys = set(), set()
    # The throughput card needs only the last hour. Keep this query narrow and
    # aggregate multiple completed analysis attempts for the same source video.
    recent=db.query("""SELECT v.id,v.location_name,p.location_name AS project_location,
        p.name AS project_name,MAX(j.finished_at) AS finished_at
        FROM analysis_jobs j JOIN source_videos v ON j.video_id=v.id
        JOIN projects p ON p.id=v.project_id
        WHERE j.status='done' AND j.finished_at>=?
        GROUP BY v.id,v.location_name,p.location_name,p.name""",(cutoff,))
    analyzed_video_ids_60m=set()
    analyzed_master_nodes=set()
    for item in recent:
        recent_node = canonical(item)
        if item.get('id') is not None:
            analyzed_video_ids_60m.add(int(item['id']))
        if recent_node:
            analyzed_master_nodes.add(recent_node)
    counts = dict(active=0, admission_wait=0, queued=0, retry=0, remote=0, orphan=0,
                  same_node_wait=0, same_project_wait=0, same_batch_wait=0, hourly_cooldown_wait=0)
    examples = []
    for row in rows:
        if row['id'] in active:
            state = 'admission_wait' if str(row.get('stage') or '').startswith('Menunggu slot') else 'active'
        elif row['status'] != 'waiting': state = 'orphan'
        elif not multipc.allows(row['location_name'],row['project_name'],row['project_location']): state = 'remote'
        elif (row.get('retry_after') or 0)>now: state = 'retry'
        else:
            node = reservation_node(row)
            row_nodes = monitoring_dashboard.registered_nodes_for_values(
                row.get('location_name'), row.get('project_location'), row.get('project_name'), cfg=cfg)
            row_node_keys={monitoring_dashboard.canonical_node_key(n,cfg) for n in row_nodes}
            if not row_node_keys: row_node_keys={node}
            row_slots=event_slot_keys(row_node_keys,row.get('event_date'),row.get('event_time'))
            slot_wait = bool(row_slots & processed_event_slots) or (not row_slots and bool(row_node_keys & legacy_recent_node_keys))
            if slot_wait: state = 'hourly_cooldown_wait'
            elif node in active_node_keys: state = 'same_node_wait'
            elif row.get('project_id') is not None and int(row['project_id']) in active_project_ids: state = 'same_project_wait'
            elif row.get('batch_id') is not None and int(row['batch_id']) in active_batch_ids: state = 'same_batch_wait'
            else: state = 'queued'
        counts[state]+=1
        if state in ('active','admission_wait','orphan','same_node_wait','same_project_wait','same_batch_wait','hourly_cooldown_wait') and len(examples)<12:
            stamp=row.get('last_progress_at') or row.get('started_at')
            try:
                parsed=datetime.fromisoformat(stamp) if stamp else None
                age=max(0,int(time.time()-parsed.timestamp())) if parsed else None
            except (ValueError,TypeError): age=None
            examples.append({**row,'queue_state':state,'seconds_since_progress':age})
    rendered=[]; review_outputs=0
    for plan in editorial_pipeline.latest_auto_generated_plans():
        vid=plan.get('video_id')
        qa=plan.get('auto_render_qa') or {}; ts=str(qa.get('created_at') or '')
        try: recent_qa=datetime.fromisoformat(ts).astimezone().timestamp() >= now-3600
        except (ValueError,TypeError): recent_qa=False
        if plan.get('auto_render_status')!='completed' or not recent_qa: continue
        path=plan.get('auto_render_output_path')
        if not path or not Path(path).is_file(): continue
        if qa.get('status')=='technical_pass_content_unverified':
            try: rendered.append(int(vid))
            except (TypeError,ValueError): continue
        else: review_outputs+=1
    render_nodes=set()
    # Bounded chunks avoid SQLite variable limits.
    for i in range(0,len(rendered),400):
        chunk=rendered[i:i+400]
        q=db.query(f"SELECT v.location_name,p.location_name AS project_location,p.name AS project_name FROM source_videos v JOIN projects p ON p.id=v.project_id WHERE v.id IN ({','.join('?' for _ in chunk)})",chunk)
        render_nodes.update(n for row in q if (n:=canonical(row)))
    reasons=[]
    if s['available_ram_gb']<MIN_ANALYSIS_RAM_GB: reasons.append(f'RAM bebas < {MIN_ANALYSIS_RAM_GB:.1f} GiB untuk satu worker analisis')
    if s['cpu_load_percent']>=90: reasons.append('CPU >= 90%')
    if (r.get('storage',{}).get('free_bytes') or 0)<2*1024**3: reasons.append('Disk bebas < 2 GiB atau tidak terbaca')
    if a['maintenance_active']: reasons.append('Maintenance/provisioning aktif')
    if a['provisioning_waiters']: reasons.append('Provisioning menunggu batas pekerjaan')
    if cap and a['active_slots']>=cap: reasons.append('Semua slot resource bersama terpakai (AI/render)')
    if effective_limit == 1 and resource_limit == 1:
        policy_reason=(r.get('recommendations') or {}).get('trimmer_concurrency_reason') or 'headroom perangkat saat ini'
        reasons.append(f"Resource policy membatasi analisis Trimmer ke 1 worker: {policy_reason}")
    local_active_workers = int(worker_status.get("active_item_count") or 0)
    if local_active_workers > max(0, effective_limit):
        reasons.append(
            f"{local_active_workers} worker lokal aktif saat kapasitas aman {max(0, effective_limit)}; "
            "dispatcher menahan pekerjaan baru dan worker aktif dipantau watchdog."
        )
    if counts['orphan']: reasons.append('Item aktif tanpa worker lokal; periksa log dan recovery startup')
    if counts['same_node_wait'] or counts['same_project_wait'] or counts['same_batch_wait']:
        reasons.append('Video menunggu: hanya satu video aktif per simpul, proyek, dan batch; slot paralel diberikan ke identitas yang berbeda')
    if counts['hourly_cooldown_wait']:
        reasons.append('Slot simpul+tanggal+jam rekaman sudah memiliki hasil; metadata tanggal/jam yang tidak tersedia memakai fallback cooldown 60 menit')
    if a.get('render_waiters'): reasons.append(f"{a['render_waiters']} ekspor menunggu slot prioritas; worker analisis menyisakan kapasitas untuk ekspor")
    if cluster_slots.get('enforced') and int(cluster_slots.get('free_slots') or 0) <= 0:
        reasons.append('Tiga slot analisis cluster sedang digunakan; pekerjaan menunggu lease cluster')
    if cluster_slots.get('error'):
        reasons.append('Folder lease cluster tidak tersedia; dispatcher fail-closed sampai koneksi pulih')
    if not cluster_slots.get('enforced') and cluster_slots.get('mode') == 'offline':
        reasons.append('Mode snapshot offline tidak dapat menegakkan batas tiga slot lintas-PC secara real-time')
    return {'counts':counts,'examples':examples,'capacity':cap,'admission':a,'reasons':reasons,
            'concurrency': {
                'adaptive_enabled': bool(settings.get('adaptive_trimmer_concurrency', True)),
                'configured_default': configured_global,
                'active_videos': counts['active'],
                'reserved_or_waiting_workers': len(active),
                'resource_capacity': cap,
                'resource_limit': resource_limit,
                'effective_limit': max(0, effective_limit),
                'per_node_parallel_limit': 1,
                'analysis_slots_per_unique_node': 1,
                'global_analysis_slots_target': 3,
                'cluster_slot_enforced': bool(cluster_slots.get('enforced')),
                'cluster_slot_mode': cluster_slots.get('mode'),
                'per_node_successful_videos_per_hour': 1,
                'node_success_cooldown_minutes': 0,
                'legacy_missing_event_metadata_cooldown_minutes': 60,
                'uniqueness_mode': 'canonical_node_event_date_hour',
                'target_unique_nodes_per_hour': 24,
                'per_project_parallel_limit': 1,
                'per_batch_parallel_limit': 1,
                'global_target_limit': configured_global,
                'dispatch_policy': 'one_active_analysis_per_unique_node_across_three_global_slots_and_event_date_hour',
                'export_waiters': int(a.get('render_waiters') or 0),
                'worker_pool_max': 3,
                'recommended': resource_limit,
                'physical_cpu_cores': s.get('cpu_physical_cores'),
                'logical_cpu_cores': s.get('cpu_logical_cores'),
                'total_ram_gb': s.get('total_ram_gb'),
                'available_ram_gb': s.get('available_ram_gb'),
                'cpu_load_percent': s.get('cpu_load_percent'),
                'reason': (r.get('recommendations') or {}).get('trimmer_concurrency_reason', 'unknown'),
            },
            'cpu_percent':s['cpu_load_percent'],'ram_free_gb':s['available_ram_gb'],
            'disk_free_gib':round((r.get('storage',{}).get('free_bytes') or 0)/1024**3,1),
            'profile':settings.get('trimmer_profile','reference'),
            'hour':{'window_minutes':60,'uniqueness_mode':'event_date_hour','legacy_fallback_minutes':60,'target_unique_nodes':24,'analyzed_videos':len(analyzed_video_ids_60m),'analyzed_master_nodes':len(analyzed_master_nodes),'remaining_to_target':max(0,24-len(analyzed_master_nodes)),
                    'technical_qa_videos':len(rendered),'technical_qa_master_nodes':len(render_nodes),
                    'outputs_needing_review':review_outputs},'master_nodes':len(master),
            'dispatcher': worker_status.get('dispatcher') or {},
            'worker_activity': worker_status.get('worker_activity') or [],
            'stall_watchdog': worker_status.get('stall_watchdog') or {},
            'cluster_analysis_slots': cluster_slots,
            'performance_policy': {
                'queue_snapshot_ttl_seconds': _QUEUE_STATUS_TTL_SECONDS,
                'resource_snapshot_ttl_seconds': 15.0,
                'completed_slot_history_cache_seconds': 300.0,
                'dispatcher_scan_page_size': 750,
                'queue_ui_refresh_seconds': 60,
                'backend_queue_refresh_seconds': 120,
                'backend_queue_refresher_check_seconds': 30,
                'queue_refresh_timeout_seconds': 120,
                'progress_db_write_interval_seconds': 3.0,
            },
            'updated_at':db.now_iso()}



def queue_live_status():
    """Return an inexpensive aggregate of currently queued/active work.

    This hot-path endpoint intentionally performs one aggregate SQL query and
    avoids resource snapshots, Multi-PC checks, history, editorial-plan scans,
    per-item ordering and filesystem probes. The full analytical projection
    remains available through queue_status().
    """
    from ..workers import batch_worker

    now = time.time()
    summary = db.query_one("""SELECT
        COUNT(*) AS pending_total,
        SUM(CASE WHEN i.status='waiting' THEN 1 ELSE 0 END) AS waiting,
        SUM(CASE WHEN i.status IN ('analyzing','analyzed','processing') THEN 1 ELSE 0 END) AS processing,
        SUM(CASE WHEN i.status='waiting' AND i.retry_after IS NOT NULL AND i.retry_after>? THEN 1 ELSE 0 END) AS retry_wait
        FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
        WHERE b.status IN ('running','queued')
          AND i.status IN ('waiting','analyzing','analyzed','processing')""", (now,)) or {}
    waiting = int(summary.get('waiting') or 0)
    processing = int(summary.get('processing') or 0)
    retry_wait = int(summary.get('retry_wait') or 0)
    activity_status = batch_worker._worker_activity_snapshot()
    return {
        'updated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'worker_activity': activity_status.get("worker_activity", []),
        'stall_watchdog': activity_status.get("stall_watchdog", {}),
        'counts': {
            'pending_total': int(summary.get('pending_total') or 0),
            'queued': waiting,
            'processing': processing,
            'retry_wait': retry_wait,
            'worker_active': len(batch_worker.active_items()),
        },
        # Kept for response-shape compatibility; rows are intentionally omitted
        # because the Batches live strip renders counters only.
        'examples': [],
        'poll_hint_ms': 3000 if waiting or processing else 15000,
    }


def _queue_status_warming():
    """Small schema-compatible placeholder; the first full projection runs off-request."""
    counts = dict(active=0, admission_wait=0, queued=0, retry=0, remote=0, orphan=0,
                  same_node_wait=0, same_project_wait=0, same_batch_wait=0, hourly_cooldown_wait=0)
    capacity_info = {"allowed": False, "max_jobs": 0,
                     "reason": "Ringkasan antrean sedang disiapkan di background."}
    admission_state = {
        "active_slots": 0, "active_roles": {}, "waiting_roles": {}, "recent_slots": [],
        "production_waiters": 0, "background_waiters": 0, "render_waiters": 0,
        "maintenance_active": False, "provisioning_waiters": 0,
        "background_aging_seconds": 900, "capacity": capacity_info,
    }
    return {
        "counts": counts, "examples": [], "capacity": 0, "admission": admission_state,
        "reasons": ["Snapshot antrean sedang disiapkan; status terakhir akan ditampilkan otomatis."],
        "concurrency": {
            "adaptive_enabled": True, "configured_default": 3, "active_videos": 0,
            "reserved_or_waiting_workers": 0, "resource_capacity": 0, "resource_limit": 0,
            "effective_limit": 0, "per_node_parallel_limit": 1,
            "analysis_slots_per_unique_node": 1, "global_analysis_slots_target": 3,
            "cluster_slot_enforced": False, "cluster_slot_mode": "warming",
            "per_node_successful_videos_per_hour": 1, "node_success_cooldown_minutes": 0,
            "legacy_missing_event_metadata_cooldown_minutes": 60,
            "uniqueness_mode": "canonical_node_event_date_hour",
            "target_unique_nodes_per_hour": 24, "per_project_parallel_limit": 1,
            "per_batch_parallel_limit": 1, "global_target_limit": 3,
            "dispatch_policy": "one_active_analysis_per_unique_node_across_three_global_slots_and_event_date_hour",
            "export_waiters": 0, "worker_pool_max": 3, "recommended": 0,
            "physical_cpu_cores": None, "logical_cpu_cores": None,
            "total_ram_gb": None, "available_ram_gb": None,
            "cpu_load_percent": None, "reason": "warming",
        },
        "cpu_percent": None, "ram_free_gb": None, "disk_free_gib": None,
        "profile": "responsive",
        "hour": {
            "window_minutes": 60, "uniqueness_mode": "event_date_hour",
            "legacy_fallback_minutes": 60, "target_unique_nodes": 24,
            "analyzed_videos": 0, "analyzed_master_nodes": 0, "remaining_to_target": 24,
            "technical_qa_videos": 0, "technical_qa_master_nodes": 0,
            "outputs_needing_review": 0,
        },
        "master_nodes": 0, "dispatcher": {},
        "worker_activity": [],
        "stall_watchdog": {"enabled": True, "timeout_seconds": 1200, "active_workers": 0,
                           "suspected_stalls": 0, "cancel_requested": 0},
        "cluster_analysis_slots": {"mode": "warming", "enforced": False, "free_slots": None},
        "updated_at": None,
    }


def _queue_status_snapshot_path():
    return paths.data / "trimmer" / "queue-status-snapshot.json"


def _load_persisted_queue_status():
    """Load the last compact snapshot so a backend restart does not show an empty card."""
    path = _queue_status_snapshot_path()
    try:
        if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        result = payload.get("result") if isinstance(payload, dict) else None
        saved_at = float(payload.get("saved_at") or 0) if isinstance(payload, dict) else 0
        if not isinstance(result, dict) or saved_at <= 0:
            return None
        age = max(0.0, time.time() - saved_at)
        return result, age
    except (OSError, ValueError, TypeError):
        return None


def _persist_queue_status(result):
    path = _queue_status_snapshot_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps({"saved_at": time.time(), "result": result},
                                  ensure_ascii=False, default=str, separators=(",", ":")),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        _LOG.debug("Snapshot antrean tidak dapat disimpan secara persisten.", exc_info=True)


def warm_queue_status():
    """Schedule a non-blocking queue snapshot warmup during backend startup."""
    return queue_status()


def _refresh_queue_status(generation: int | None = None):
    global _QUEUE_STATUS_CACHE, _QUEUE_STATUS_CACHE_AT
    global _QUEUE_STATUS_REFRESHING, _QUEUE_STATUS_FAILURES, _QUEUE_STATUS_RETRY_AFTER
    global _QUEUE_STATUS_LAST_ERROR, _QUEUE_STATUS_REFRESH_STARTED_AT
    current_thread = threading.current_thread()
    try:
        result = _build_queue_status()
        with _QUEUE_STATUS_LOCK:
            is_current = generation is None or generation == _QUEUE_STATUS_REFRESH_GENERATION
            if is_current:
                _QUEUE_STATUS_CACHE = result
                _QUEUE_STATUS_CACHE_AT = time.monotonic()
                _QUEUE_STATUS_FAILURES = 0
                _QUEUE_STATUS_RETRY_AFTER = 0.0
                _QUEUE_STATUS_LAST_ERROR = None
        if is_current:
            _persist_queue_status(result)
    except Exception as exc:
        with _QUEUE_STATUS_LOCK:
            is_current = generation is None or generation == _QUEUE_STATUS_REFRESH_GENERATION
            if is_current:
                _QUEUE_STATUS_FAILURES += 1
                _QUEUE_STATUS_LAST_ERROR = f"{type(exc).__name__}: {str(exc)[:300]}"
                _QUEUE_STATUS_RETRY_AFTER = time.monotonic() + min(
                    60.0, 5.0 * (2 ** min(4, _QUEUE_STATUS_FAILURES - 1))
                )
        _LOG.exception("Pembaruan snapshot antrean Trimmer gagal; snapshot terakhir dipertahankan.")
    finally:
        with _QUEUE_STATUS_LOCK:
            _QUEUE_STATUS_REFRESH_THREADS.discard(current_thread)
            if generation is None or generation == _QUEUE_STATUS_REFRESH_GENERATION:
                _QUEUE_STATUS_REFRESHING = False
                _QUEUE_STATUS_REFRESH_STARTED_AT = 0.0
        try:
            db.close_thread_conn()
        except Exception:
            pass




def _build_queue_status_live_fallback() -> dict | None:
    """Return a tiny bounded SQLite-only view when the full projection is stuck.

    This path deliberately avoids resource probes, 90-day history scans,
    editorial-plan enumeration, filesystem walks and Multi-PC reconciliation.
    It never writes to the database.
    """
    if not paths.database.is_file():
        return None
    conn = None
    try:
        conn = sqlite3.connect(str(paths.database), timeout=1.5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=1500")
        conn.execute("PRAGMA query_only=ON")
        now = time.time()
        row = conn.execute("""SELECT
            COUNT(*) AS pending_total,
            SUM(CASE WHEN i.status='waiting' THEN 1 ELSE 0 END) AS waiting,
            SUM(CASE WHEN i.status IN ('analyzing','analyzed','processing') THEN 1 ELSE 0 END) AS processing,
            SUM(CASE WHEN i.status='waiting' AND i.retry_after IS NOT NULL AND i.retry_after>? THEN 1 ELSE 0 END) AS retry_wait
            FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
            WHERE b.status IN ('running','queued')
              AND i.status IN ('waiting','analyzing','analyzed','processing')""", (now,)).fetchone()
        values = dict(row or {})
        waiting = int(values.get("waiting") or 0)
        processing = int(values.get("processing") or 0)
        retry_wait = int(values.get("retry_wait") or 0)
        try:
            from ..workers import batch_worker
            activity = batch_worker._worker_activity_snapshot()
            active_local = len(batch_worker.active_items())
        except Exception:
            activity = {"worker_activity": [], "stall_watchdog": {"enabled": False}}
            active_local = processing
        return {
            "counts": {
                "active": active_local, "persisted_active": processing, "admission_wait": 0,
                "queued": max(0, waiting - retry_wait), "retry": retry_wait, "remote": 0,
                "orphan": 0, "same_node_wait": 0, "same_project_wait": 0,
                "same_batch_wait": 0, "hourly_cooldown_wait": 0,
                "pending_total": int(values.get("pending_total") or 0),
            },
            "examples": [],
            "capacity": None,
            "admission": {
                "active_slots": None, "active_roles": {}, "waiting_roles": {},
                "recent_slots": [], "active_work": [], "render_waiters": 0,
                "background_aging_seconds": 900, "capacity": {},
            },
            "reasons": [
                "Ringkasan lengkap sedang dipulihkan setelah worker snapshot tertahan. "
                "Angka antrean live di atas berasal dari query SQLite read-only yang dibatasi 1,5 detik."
            ],
            "concurrency": {"effective_limit": None, "global_target_limit": 3},
            "cpu_percent": None, "ram_free_gb": None, "disk_free_gib": None,
            "profile": "unknown",
            "hour": {
                "window_minutes": 60, "analyzed_videos": None,
                "analyzed_master_nodes": None, "remaining_to_target": None,
                "technical_qa_videos": None, "technical_qa_master_nodes": None,
                "outputs_needing_review": None,
            },
            "master_nodes": None, "dispatcher": {},
            "worker_activity": activity.get("worker_activity") or [],
            "stall_watchdog": activity.get("stall_watchdog") or {},
            "cluster_analysis_slots": {"mode": "unknown", "enforced": False, "free_slots": None},
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "snapshot_source": "bounded_sqlite_live_fallback",
        }
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        _LOG.warning("Snapshot fallback read-only tidak tersedia: %s", type(exc).__name__)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _refresh_queue_status_isolated(generation: int) -> None:
    """Hard recovery for two hung in-process refresh threads.

    The child interpreter is bounded by a wall-clock deadline and can be
    terminated safely because the snapshot builder is read-only. A late child
    result is fenced by the same generation token as normal refresh workers.
    """
    global _QUEUE_STATUS_CACHE, _QUEUE_STATUS_CACHE_AT
    global _QUEUE_STATUS_REFRESHING, _QUEUE_STATUS_FAILURES, _QUEUE_STATUS_RETRY_AFTER
    global _QUEUE_STATUS_LAST_ERROR, _QUEUE_STATUS_REFRESH_STARTED_AT
    global _QUEUE_STATUS_RECOVERY_THREAD, _QUEUE_STATUS_RECOVERY_PROCESS
    global _QUEUE_STATUS_RECOVERY_LAST_AT, _QUEUE_STATUS_RECOVERY_LAST_ERROR

    current_thread = threading.current_thread()
    recovery_id = uuid.uuid4().hex
    output_path = paths.temporary / f"trimmer-queue-recovery-{recovery_id}.json"
    context_path = paths.temporary / f"trimmer-queue-recovery-{recovery_id}.context.json"
    process = None
    error = None
    try:
        paths.temporary.mkdir(parents=True, exist_ok=True)
        from ..workers import batch_worker
        runtime_context = batch_worker.queue_snapshot_context()
        runtime_context["admission"] = admission.admission_status(include_capacity=False)
        context_payload = json.dumps(runtime_context, ensure_ascii=False, default=str, separators=(",", ":"))
        if len(context_payload.encode("utf-8")) > 512 * 1024:
            raise RuntimeError("Context worker snapshot terlalu besar untuk recovery terisolasi.")
        context_path.write_text(context_payload, encoding="utf-8")
        backend_dir = Path(__file__).resolve().parents[2]
        command = [
            sys.executable, "-m", "app.services.trimmer_snapshot_worker",
            str(output_path), str(context_path),
        ]
        creationflags = 0x08000000 if os.name == "nt" else 0
        process = subprocess.Popen(
            command, cwd=str(backend_dir), env=os.environ.copy(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        with _QUEUE_STATUS_LOCK:
            _QUEUE_STATUS_RECOVERY_PROCESS = process
        deadline = time.monotonic() + _QUEUE_STATUS_RECOVERY_TIMEOUT_SECONDS
        while process.poll() is None:
            if _QUEUE_STATUS_REFRESHER_STOP.is_set():
                raise RuntimeError("Pemulihan snapshot dibatalkan saat backend shutdown.")
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Worker snapshot terisolasi melewati deadline {_QUEUE_STATUS_RECOVERY_TIMEOUT_SECONDS:.0f} detik."
                )
            time.sleep(0.25)
        if process.returncode != 0:
            raise RuntimeError(f"Worker snapshot terisolasi keluar dengan kode {process.returncode}.")
        if not output_path.is_file() or output_path.stat().st_size > 2 * 1024 * 1024:
            raise RuntimeError("Worker snapshot terisolasi tidak menghasilkan file ringkasan yang valid.")
        result = json.loads(output_path.read_text(encoding="utf-8"))
        if not isinstance(result, dict):
            raise RuntimeError("Payload snapshot terisolasi bukan objek.")
        with _QUEUE_STATUS_LOCK:
            is_current = generation == _QUEUE_STATUS_REFRESH_GENERATION
            if is_current:
                _QUEUE_STATUS_CACHE = result
                _QUEUE_STATUS_CACHE_AT = time.monotonic()
                _QUEUE_STATUS_FAILURES = 0
                _QUEUE_STATUS_RETRY_AFTER = 0.0
                _QUEUE_STATUS_LAST_ERROR = None
                _QUEUE_STATUS_RECOVERY_LAST_ERROR = None
        if is_current:
            _persist_queue_status(result)
            _LOG.warning("Snapshot antrean Trimmer pulih melalui proses terisolasi.")
    except Exception as exc:
        error = f"{type(exc).__name__}: {str(exc)[:300]}"
        _LOG.exception("Pemulihan snapshot antrean melalui proses terisolasi gagal.")
        with _QUEUE_STATUS_LOCK:
            if generation == _QUEUE_STATUS_REFRESH_GENERATION:
                _QUEUE_STATUS_FAILURES += 1
                _QUEUE_STATUS_LAST_ERROR = error
                _QUEUE_STATUS_RETRY_AFTER = time.monotonic() + min(
                    300.0, 15.0 * (2 ** min(4, _QUEUE_STATUS_FAILURES - 1))
                )
                _QUEUE_STATUS_RECOVERY_LAST_ERROR = error
    finally:
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=2.0)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=2.0)
                except Exception:
                    pass
        for temporary_path in (output_path, context_path):
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        with _QUEUE_STATUS_LOCK:
            _QUEUE_STATUS_RECOVERY_LAST_AT = datetime.now().astimezone().isoformat(timespec="seconds")
            if _QUEUE_STATUS_RECOVERY_PROCESS is process:
                _QUEUE_STATUS_RECOVERY_PROCESS = None
            if _QUEUE_STATUS_RECOVERY_THREAD is current_thread:
                _QUEUE_STATUS_RECOVERY_THREAD = None
            if generation == _QUEUE_STATUS_REFRESH_GENERATION:
                _QUEUE_STATUS_REFRESHING = False
                _QUEUE_STATUS_REFRESH_STARTED_AT = 0.0


def queue_status_refresher_status() -> dict:
    with _QUEUE_STATUS_LOCK:
        thread = _QUEUE_STATUS_REFRESHER_THREAD
        recovery = _QUEUE_STATUS_RECOVERY_THREAD
        process = _QUEUE_STATUS_RECOVERY_PROCESS
        return {
            "running": bool(thread and thread.is_alive()),
            "thread_name": thread.name if thread else None,
            "interval_seconds": _QUEUE_STATUS_REFRESHER_INTERVAL_SECONDS,
            "last_tick_at": _QUEUE_STATUS_REFRESHER_LAST_TICK_AT,
            "last_tick_seconds": _QUEUE_STATUS_REFRESHER_LAST_TICK_SECONDS,
            "ticks": _QUEUE_STATUS_REFRESHER_TICKS,
            "last_error": _QUEUE_STATUS_REFRESHER_LAST_ERROR,
            "recovery_active": bool(recovery and recovery.is_alive()),
            "recovery_process_pid": process.pid if process and process.poll() is None else None,
            "recovery_timeout_seconds": _QUEUE_STATUS_RECOVERY_TIMEOUT_SECONDS,
            "recovery_last_at": _QUEUE_STATUS_RECOVERY_LAST_AT,
            "recovery_last_error": _QUEUE_STATUS_RECOVERY_LAST_ERROR,
        }


def _queue_status_refresh_loop():
    global _QUEUE_STATUS_REFRESHER_LAST_TICK_AT, _QUEUE_STATUS_REFRESHER_LAST_TICK_SECONDS
    global _QUEUE_STATUS_REFRESHER_LAST_ERROR, _QUEUE_STATUS_REFRESHER_TICKS
    while not _QUEUE_STATUS_REFRESHER_STOP.wait(_QUEUE_STATUS_REFRESHER_INTERVAL_SECONDS):
        started = time.monotonic()
        error = None
        try:
            # Backend-owned refresh keeps telemetry fresh when browser timers are
            # throttled because the tab is hidden, minimized, or closed.
            queue_status()
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:240]}"
            _LOG.exception("Backend queue snapshot refresher gagal; siklus berikutnya akan mencoba lagi.")
        finally:
            with _QUEUE_STATUS_LOCK:
                _QUEUE_STATUS_REFRESHER_LAST_TICK_AT = datetime.now().astimezone().isoformat(timespec="seconds")
                _QUEUE_STATUS_REFRESHER_LAST_TICK_SECONDS = round(time.monotonic() - started, 3)
                _QUEUE_STATUS_REFRESHER_LAST_ERROR = error
                _QUEUE_STATUS_REFRESHER_TICKS += 1
            try:
                db.close_thread_conn()
            except Exception:
                pass


def start_queue_status_refresher(interval_seconds: float = 30.0) -> dict:
    global _QUEUE_STATUS_REFRESHER_THREAD, _QUEUE_STATUS_REFRESHER_INTERVAL_SECONDS
    try:
        interval = float(interval_seconds)
    except (TypeError, ValueError, OverflowError):
        interval = 30.0
    _QUEUE_STATUS_REFRESHER_INTERVAL_SECONDS = max(30.0, min(300.0, interval))
    with _QUEUE_STATUS_LOCK:
        if _QUEUE_STATUS_REFRESHER_THREAD and _QUEUE_STATUS_REFRESHER_THREAD.is_alive():
            thread = _QUEUE_STATUS_REFRESHER_THREAD
        else:
            _QUEUE_STATUS_REFRESHER_STOP.clear()
            thread = threading.Thread(
                target=_queue_status_refresh_loop,
                name="dvp-trimmer-queue-refresher",
                daemon=True,
            )
            _QUEUE_STATUS_REFRESHER_THREAD = thread
            thread.start()
    queue_status()  # prime immediately; full work remains asynchronous
    return {"started": bool(thread.is_alive()), **queue_status_refresher_status()}


def stop_queue_status_refresher(wait: bool = True) -> None:
    global _QUEUE_STATUS_REFRESHER_THREAD, _QUEUE_STATUS_REFRESHING
    global _QUEUE_STATUS_REFRESH_STARTED_AT, _QUEUE_STATUS_REFRESH_GENERATION
    _QUEUE_STATUS_REFRESHER_STOP.set()
    thread = _QUEUE_STATUS_REFRESHER_THREAD
    with _QUEUE_STATUS_LOCK:
        # Fence outstanding refresh results before the application closes its
        # database connections during shutdown.
        _QUEUE_STATUS_REFRESH_GENERATION += 1
        _QUEUE_STATUS_REFRESHING = False
        _QUEUE_STATUS_REFRESH_STARTED_AT = 0.0
        refresh_threads = list(_QUEUE_STATUS_REFRESH_THREADS)
        recovery_thread = _QUEUE_STATUS_RECOVERY_THREAD
        recovery_process = _QUEUE_STATUS_RECOVERY_PROCESS
    if recovery_process is not None and recovery_process.poll() is None:
        try:
            recovery_process.terminate()
            recovery_process.wait(timeout=2.0)
        except Exception:
            try:
                recovery_process.kill()
            except Exception:
                pass
    deadline = time.monotonic() + 4.0
    if wait and thread and thread.is_alive():
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    if wait:
        for refresh_thread in refresh_threads + ([recovery_thread] if recovery_thread else []):
            if refresh_thread.is_alive():
                refresh_thread.join(timeout=max(0.0, deadline - time.monotonic()))
    with _QUEUE_STATUS_LOCK:
        if thread and not thread.is_alive():
            _QUEUE_STATUS_REFRESHER_THREAD = None


def warm_queue_status():
    """Schedule a non-blocking queue snapshot warmup during backend startup."""
    return queue_status()


def queue_status():
    """Serve stale-while-revalidate telemetry with bounded hard recovery."""
    global _QUEUE_STATUS_CACHE, _QUEUE_STATUS_CACHE_AT
    global _QUEUE_STATUS_REFRESHING, _QUEUE_STATUS_FAILURES, _QUEUE_STATUS_RETRY_AFTER
    global _QUEUE_STATUS_LAST_ERROR, _QUEUE_STATUS_REFRESH_STARTED_AT
    global _QUEUE_STATUS_REFRESH_GENERATION, _QUEUE_STATUS_RECOVERY_THREAD

    with _QUEUE_STATUS_LOCK:
        cold = _QUEUE_STATUS_CACHE is None
    if cold:
        persisted = _load_persisted_queue_status()
        if persisted:
            result, saved_age = persisted
            with _QUEUE_STATUS_LOCK:
                if _QUEUE_STATUS_CACHE is None:
                    _QUEUE_STATUS_CACHE = result
                    _QUEUE_STATUS_CACHE_AT = time.monotonic() - saved_age

    thread_to_start = None
    recovery_thread_to_start = None
    with _QUEUE_STATUS_LOCK:
        now = time.monotonic()
        for existing in list(_QUEUE_STATUS_REFRESH_THREADS):
            if not existing.is_alive():
                _QUEUE_STATUS_REFRESH_THREADS.discard(existing)

        cache = _QUEUE_STATUS_CACHE
        age = max(0.0, now - _QUEUE_STATUS_CACHE_AT) if cache is not None else None
        expired = cache is None or age is None or age >= _QUEUE_STATUS_TTL_SECONDS

        # A timed-out thread is fenced. Python cannot safely kill a thread, so
        # after the two-thread ceiling is reached the next refresh is isolated
        # in a child interpreter with a hard process deadline.
        if (_QUEUE_STATUS_REFRESHING and _QUEUE_STATUS_REFRESH_STARTED_AT
                and now - _QUEUE_STATUS_REFRESH_STARTED_AT >= _QUEUE_STATUS_REFRESH_TIMEOUT_SECONDS):
            _QUEUE_STATUS_REFRESHING = False
            _QUEUE_STATUS_REFRESH_STARTED_AT = 0.0
            _QUEUE_STATUS_REFRESH_GENERATION += 1
            _QUEUE_STATUS_FAILURES += 1
            _QUEUE_STATUS_LAST_ERROR = (
                f"Refresh snapshot melewati batas {_QUEUE_STATUS_REFRESH_TIMEOUT_SECONDS:.0f} detik; "
                "hasil worker lama diabaikan."
            )
            _QUEUE_STATUS_RETRY_AFTER = now
            _LOG.error("%s", _QUEUE_STATUS_LAST_ERROR)

        alive_refresh_threads = sum(1 for thread in _QUEUE_STATUS_REFRESH_THREADS if thread.is_alive())
        refresh_blocked = alive_refresh_threads >= _QUEUE_STATUS_MAX_REFRESH_THREADS
        recovery_alive = bool(_QUEUE_STATUS_RECOVERY_THREAD and _QUEUE_STATUS_RECOVERY_THREAD.is_alive())
        should_recover = bool(
            expired and not _QUEUE_STATUS_REFRESHING and refresh_blocked and not recovery_alive
            and not _QUEUE_STATUS_REFRESHER_STOP.is_set() and now >= _QUEUE_STATUS_RETRY_AFTER
        )
        should_refresh = bool(
            expired and not _QUEUE_STATUS_REFRESHING and not refresh_blocked
            and not _QUEUE_STATUS_REFRESHER_STOP.is_set() and now >= _QUEUE_STATUS_RETRY_AFTER
        )

        if should_recover:
            _QUEUE_STATUS_REFRESHING = True
            _QUEUE_STATUS_REFRESH_STARTED_AT = now
            _QUEUE_STATUS_REFRESH_GENERATION += 1
            generation = _QUEUE_STATUS_REFRESH_GENERATION
            recovery_thread_to_start = threading.Thread(
                target=_refresh_queue_status_isolated,
                args=(generation,),
                name=f"dvp-trimmer-queue-recovery-{generation}",
                daemon=True,
            )
            _QUEUE_STATUS_RECOVERY_THREAD = recovery_thread_to_start
        elif should_refresh:
            _QUEUE_STATUS_REFRESHING = True
            _QUEUE_STATUS_REFRESH_STARTED_AT = now
            _QUEUE_STATUS_REFRESH_GENERATION += 1
            generation = _QUEUE_STATUS_REFRESH_GENERATION
            thread_to_start = threading.Thread(
                target=_refresh_queue_status,
                args=(generation,),
                name=f"dvp-trimmer-queue-snapshot-{generation}",
                daemon=True,
            )
            _QUEUE_STATUS_REFRESH_THREADS.add(thread_to_start)

        refreshing = _QUEUE_STATUS_REFRESHING
        failures = _QUEUE_STATUS_FAILURES
        last_error = _QUEUE_STATUS_LAST_ERROR
        refresh_started_at = _QUEUE_STATUS_REFRESH_STARTED_AT
        refresh_thread_count = alive_refresh_threads + (1 if thread_to_start else 0)
        recovery_active = recovery_alive or recovery_thread_to_start is not None
        if recovery_thread_to_start is not None:
            refresh_thread_count += 1

    for worker_thread in (thread_to_start, recovery_thread_to_start):
        if worker_thread is None:
            continue
        try:
            worker_thread.start()
        except Exception:
            with _QUEUE_STATUS_LOCK:
                if worker_thread is thread_to_start:
                    _QUEUE_STATUS_REFRESH_THREADS.discard(worker_thread)
                if worker_thread is recovery_thread_to_start:
                    _QUEUE_STATUS_RECOVERY_THREAD = None
                if _QUEUE_STATUS_REFRESHING:
                    _QUEUE_STATUS_REFRESHING = False
                    _QUEUE_STATUS_REFRESH_STARTED_AT = 0.0
                _QUEUE_STATUS_FAILURES += 1
                _QUEUE_STATUS_RETRY_AFTER = time.monotonic() + min(
                    60.0, 5.0 * (2 ** min(4, _QUEUE_STATUS_FAILURES - 1))
                )
                failures = _QUEUE_STATUS_FAILURES
                last_error = _QUEUE_STATUS_LAST_ERROR = "Worker snapshot antrean Trimmer tidak dapat dimulai."
                refreshing = False
                should_refresh = False
                recovery_active = False
            _LOG.exception("Worker snapshot antrean Trimmer tidak dapat dimulai.")

    # When a full projection is stale, never present it as current. A small,
    # read-only query with a 1.5-second SQLite busy deadline supplies fresh
    # active/waiting counts while the full snapshot is rebuilt.
    if cache is None or (age is not None and age >= _QUEUE_STATUS_TTL_SECONDS):
        fallback = _build_queue_status_live_fallback()
        if fallback is not None:
            fallback.update({
                "snapshot_status": "degraded",
                "refreshing": bool(refreshing),
                "snapshot_age_seconds": 0.0,
                "full_snapshot_age_seconds": round(age, 1) if age is not None else None,
                "refresh_error": last_error or (
                    "Dua worker refresh lama tertahan; pemulihan snapshot memakai proses terisolasi."
                    if refresh_blocked else
                    "Ringkasan lengkap sedang diperbarui; angka live tetap berasal dari database."
                ),
                "refresh_worker_count": refresh_thread_count,
                "refresh_timeout_seconds": _QUEUE_STATUS_REFRESH_TIMEOUT_SECONDS,
                "refresh_started_age_seconds": (
                    round(max(0.0, time.monotonic() - refresh_started_at), 1) if refresh_started_at else None
                ),
                "refresh_recovery_active": recovery_active,
                "queue_snapshot_refresher": queue_status_refresher_status(),
            })
            return fallback

    if cache is None:
        response = _queue_status_warming()
        blocked_message = (
            "Dua worker refresh snapshot lama tertahan; pemulihan proses terisolasi sedang dijadwalkan."
            if refresh_blocked else None
        )
        response.update({
            "snapshot_status": "error" if failures and not refreshing else "warming",
            "refreshing": bool(refreshing),
            "refresh_error": last_error or blocked_message or (
                "Snapshot belum tersedia; backend akan mencoba ulang otomatis." if failures else None
            ),
            "snapshot_age_seconds": None,
            "refresh_worker_count": refresh_thread_count,
            "refresh_timeout_seconds": _QUEUE_STATUS_REFRESH_TIMEOUT_SECONDS,
            "refresh_recovery_active": recovery_active,
            "queue_snapshot_refresher": queue_status_refresher_status(),
        })
        return response
