"""Shared admission: production first, background ageing at job boundaries."""
from contextlib import contextmanager
import threading
import os, time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from collections import deque
from pathlib import Path
from .resources import resource_snapshot, MIN_ANALYSIS_RAM_GB
_cv=threading.Condition()
_active=0
_production_queue=deque()
_roles={}
_wait_roles={}
_recent=deque(maxlen=40)
_waiting_high=0
_waiting_background=0
_waiting_render=0
_render_queue=deque()
_background_since=None
_shutdown=threading.Event()
_maintenance=False
_provision_since=None
_provision_waiters=0
_provision_grace_seconds=600
_preview_active=False
# Live slot ownership is process-local and diagnostic only. It is never used to
# reclaim a running worker or to bypass the resource governor.
_active_records: dict[int, dict] = {}


def _record_active_slot(token, *, role: str, priority: str) -> None:
    now = time.monotonic()
    _active_records[id(token)] = {
        "role": str(role or "other"),
        "priority": str(priority or "production"),
        "started_monotonic": now,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "thread_name": threading.current_thread().name,
        "thread_ident": threading.get_ident(),
    }


def _release_active_slot(token) -> None:
    _active_records.pop(id(token), None)


def _system_paused() -> bool:
    try:
        from ...services.process_control import is_paused
        return bool(is_paused())
    except Exception:
        # Control-plane read errors must not permanently disable the legacy queue.
        return False


def _system_stopping() -> bool:
    try:
        from ...services.process_control import is_stopping
        return bool(is_stopping())
    except Exception:
        return False

def begin_shutdown():
    _shutdown.set()
    with _cv: _cv.notify_all()

def reset_shutdown():
    global _provision_since
    with _cv:
        _shutdown.clear()
        _provision_since=None
        _cv.notify_all()

def admission_status(include_capacity: bool = True):
    # Dispatchers that already sampled capacity can request only live slot
    # occupancy, avoiding a second CPU/GPU probe in the same scheduler tick.
    capacity_info = capacity_diagnostics() if include_capacity else {}
    with _cv:
        recent=list(_recent)
        role_metrics={}
        for row in recent:
            role=str(row.get("role") or "other")
            bucket=role_metrics.setdefault(role,{"samples":0,"wait_total_seconds":0.0,"work_total_seconds":0.0,
                                                   "wait_max_seconds":0.0,"work_max_seconds":0.0})
            wait=max(0.0,float(row.get("wait_seconds") or 0.0)); work=max(0.0,float(row.get("work_seconds") or 0.0))
            bucket["samples"]+=1; bucket["wait_total_seconds"]+=wait; bucket["work_total_seconds"]+=work
            bucket["wait_max_seconds"]=max(bucket["wait_max_seconds"],wait)
            bucket["work_max_seconds"]=max(bucket["work_max_seconds"],work)
        for bucket in role_metrics.values():
            count=max(1,int(bucket["samples"]))
            bucket["wait_avg_seconds"]=round(bucket.pop("wait_total_seconds")/count,3)
            bucket["work_avg_seconds"]=round(bucket.pop("work_total_seconds")/count,3)
            bucket["wait_max_seconds"]=round(bucket["wait_max_seconds"],3)
            bucket["work_max_seconds"]=round(bucket["work_max_seconds"],3)
        now_mono = time.monotonic()
        active_work = []
        for record in _active_records.values():
            age = max(0.0, now_mono - float(record.get("started_monotonic") or now_mono))
            active_work.append({
                "role": record.get("role") or "other",
                "priority": record.get("priority") or "production",
                "started_at": record.get("started_at"),
                "active_seconds": round(age, 1),
                "thread_name": record.get("thread_name"),
                "thread_ident": record.get("thread_ident"),
            })
        active_work.sort(key=lambda row: row["active_seconds"], reverse=True)
        current_capacity = capacity_info.get("max_jobs") if isinstance(capacity_info, dict) else None
        over_capacity = (max(0, int(_active) - max(0, int(current_capacity)))
                         if current_capacity is not None else None)
        return {"active_slots":_active,"active_roles":dict(_roles),"waiting_roles":dict(_wait_roles),"recent_slots":recent,
                "active_work": active_work,
                "active_work_telemetry_complete": len(active_work) == int(_active),
                "over_capacity_slots": over_capacity,
                "role_metrics":role_metrics,"queue_wait_time_seconds":round(sum(float(x.get("wait_seconds") or 0) for x in recent),3),
                "slot_work_time_seconds":round(sum(float(x.get("work_seconds") or 0) for x in recent),3),
                "last_slot":dict(recent[-1]) if recent else None,"production_waiters":_waiting_high,
                "background_waiters":_waiting_background,"render_waiters":_waiting_render,"maintenance_active":_maintenance,
                "provisioning_waiters":_provision_waiters,
                "provisioning_wait_seconds":round(time.monotonic()-_provision_since,1) if _provision_since is not None else 0,
                "provisioning_fairness_seconds":_provision_grace_seconds,
                "background_aging_seconds":_background_aging_seconds(),
                "capacity": capacity_info,
                "runtime": {"module_file": str(Path(__file__).resolve()),
                            "aging_helper_available": callable(globals().get("_background_aging_seconds")),
                            "aging_helper_seconds": _background_aging_seconds()},
                "shutting_down":_shutdown.is_set(),"preview_active":_preview_active}

def shutdown_requested():
    return _shutdown.is_set()

def production_waiting():
    with _cv: return _waiting_high>0


def _background_aging_seconds() -> int:
    """Durable fairness threshold for background work (default 15 min, clamp 1–60 min)."""
    raw = os.environ.get("DVP_ADMISSION_AGING_SECONDS", "900")
    try:
        value = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        value = 900
    return max(60, min(3600, value))


def background_job_aged(queued_at: float | None, *, now: float | None = None) -> bool:
    """Use persisted wall-clock queue time so retries/restarts cannot reset fairness."""
    try:
        stamp = float(queued_at or 0.0)
        current = time.time() if now is None else float(now)
    except (TypeError, ValueError, OverflowError):
        return False
    if stamp <= 0 or current < stamp:
        return False
    return (current - stamp) >= _background_aging_seconds()


@contextmanager
def maintenance_slot(*, provisioning=False, fair=True, wait_seconds=60):
    """Ordinary maintenance stays nonblocking. Eligible provisioning gets an
    aged opportunity at a job boundary, never preempts an active production job.
    Only a live bounded waiter can reserve that boundary (no stale reservation).
    No RAM/CPU gate is bypassed by ageing.
    """
    global _active,_maintenance,_provision_since,_provision_waiters
    allowed=False
    token=object()
    with _cv:
        aged=False
        if provisioning and fair and not _shutdown.is_set():
            if _provision_since is None: _provision_since=time.monotonic()
            aged=time.monotonic()-_provision_since>=_provision_grace_seconds
        if aged: _provision_waiters+=1
        deadline=time.monotonic()+max(0,wait_seconds)
        try:
            while not _shutdown.is_set():
                if _system_stopping():
                    break
                if _system_paused():
                    _cv.wait(min(1.0, max(0.05, deadline-time.monotonic())))
                    continue
                if not _active and (not _waiting_high or aged):
                    _active+=1; _maintenance=True; allowed=True
                    _record_active_slot(token, role=("provisioning" if provisioning else "maintenance"),
                                        priority="maintenance")
                    if provisioning and fair: _provision_since=None
                    break
                if not aged or time.monotonic()>=deadline: break
                _cv.wait(min(1,max(0,deadline-time.monotonic())))
        finally:
            if aged: _provision_waiters-=1
            _cv.notify_all()
    try: yield allowed
    finally:
        if allowed:
            with _cv:
                _active-=1; _maintenance=False; _release_active_slot(token); _cv.notify_all()
class AdmissionStopped(RuntimeError): pass
class AdmissionDeferred(RuntimeError): pass

def today_event_date():
    try:
        from ...services.monitoring_dashboard import config as monitoring_config
        zone=ZoneInfo(monitoring_config().get('timezone') or 'Asia/Jakarta')
    except Exception:
        zone=ZoneInfo('Asia/Jakarta')
    return datetime.now(zone).date().isoformat()

def event_priority(event_date):
    """Explicit historical event dates are background; current/unknown dates stay production."""
    value=str(event_date or '').strip()[:10]
    # Unknown dates are treated conservatively as production; only explicit
    # non-current dates are background/history work.
    return 'production' if not value or value == today_event_date() else 'background'

def capacity_diagnostics(snapshot=None):
    """Role-specific Trimmer admission with a realistic working-disk reserve.

    A 10 GiB floor incorrectly blocked analysis of already-downloaded media on
    compact workstations. Analysis is streaming and keeps a bounded frame cache;
    exports/provisioning retain their own larger disk policies.
    """
    r = snapshot if isinstance(snapshot, dict) else resource_snapshot()
    summary = r.get("summary") if isinstance(r.get("summary"), dict) else {}
    storage = r.get("storage") if isinstance(r.get("storage"), dict) else {}
    recommendations = r.get("recommendations") if isinstance(r.get("recommendations"), dict) else {}
    try: ram = float(summary.get("available_ram_gb") or 0.0)
    except (TypeError, ValueError): ram = 0.0
    try: cpu = float(summary.get("cpu_load_percent") if summary.get("cpu_load_percent") is not None else 100.0)
    except (TypeError, ValueError): cpu = 100.0
    free_raw = storage.get("free_bytes")
    try: free_bytes = int(free_raw) if free_raw is not None else None
    except (TypeError, ValueError, OverflowError): free_bytes = None
    try:
        min_disk_gb = float(os.environ.get("DVP_TRIMMER_MIN_FREE_DISK_GB", "2.0"))
    except (TypeError, ValueError, OverflowError):
        min_disk_gb = 2.0
    min_disk_gb = max(1.0, min(8.0, min_disk_gb))
    free_gb = (free_bytes / 1024**3) if free_bytes is not None else None
    performance_profile = str(r.get("performance_profile") or recommendations.get("performance_profile") or
                              os.environ.get("DVP_PERFORMANCE_PROFILE", "balanced")).casefold()
    responsive = performance_profile == "responsive"
    min_ram = max(MIN_ANALYSIS_RAM_GB, 2.2 if responsive else MIN_ANALYSIS_RAM_GB)
    cpu_ceiling = 82.0 if responsive else 90.0
    recommended = max(0, min(3, int(recommendations.get("max_ai_jobs") or 0)))
    reason = None
    if ram < min_ram:
        reason = f"RAM tersedia {ram:.1f} GB; satu worker analisis memerlukan minimal {min_ram:.1f} GB."
    elif cpu >= cpu_ceiling:
        reason = f"CPU {cpu:.0f}%; admission analisis ditahan sampai beban turun di bawah {cpu_ceiling:.0f}%."
    elif free_bytes is None:
        reason = "Ruang disk volume data tidak dapat dibaca; admission ditahan demi keamanan."
    elif free_gb < min_disk_gb:
        reason = f"Ruang disk tersisa {free_gb:.1f} GB; analisis memerlukan cadangan minimal {min_disk_gb:.1f} GB."
    elif recommended <= 0:
        reason = str(recommendations.get("trimmer_concurrency_reason") or "Resource governor belum mengizinkan worker Trimmer.")
    allowed = recommended if reason is None else 0
    return {"allowed": allowed > 0, "max_jobs": allowed, "reason": reason or "Resource headroom memenuhi admission Trimmer.",
            "available_ram_gb": round(ram, 2), "cpu_load_percent": round(cpu, 1),
            "free_disk_gb": round(free_gb, 2) if free_gb is not None else None,
            "minimum_free_disk_gb": round(min_disk_gb, 2),
            "recommended_max_ai_jobs": recommended,
            "performance_profile": performance_profile,
            "cpu_admission_ceiling_percent": cpu_ceiling,
            "minimum_available_ram_gb": min_ram}


def capacity():
    return int(capacity_diagnostics().get("max_jobs") or 0)



@contextmanager
def preview_slot(*, wait_seconds=30, stop_event=None):
    """Bounded admission for 480p preview renders.

    Preview work has its own executor and may use a lighter resource floor than
    model inference, but it never pre-empts active work under constrained load.
    A timed-out preview is returned to the durable queue with a visible reason.
    """
    global _active, _preview_active
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    queued = time.monotonic()
    role = 'preview'
    token = object()
    with _cv:
        _wait_roles[role] = _wait_roles.get(role, 0) + 1
    admitted = None
    last_reason = 'Menunggu slot preview.'
    try:
        while True:
            if _shutdown.is_set() or _system_stopping() or (stop_event is not None and stop_event.is_set()):
                raise AdmissionStopped('Preview dihentikan karena backend sedang shutdown.')
            if _system_paused():
                pause_started = time.monotonic()
                while _system_paused():
                    if _shutdown.is_set() or _system_stopping() or (stop_event is not None and stop_event.is_set()):
                        raise AdmissionStopped('Preview dihentikan karena backend sedang shutdown.')
                    with _cv:
                        _cv.wait(1.0)
                # Operator pause time must not consume the ordinary admission
                # timeout; after Resume the job receives its remaining wait budget.
                deadline += max(0.0, time.monotonic() - pause_started)
                continue
            try:
                snap = resource_snapshot(force=False)
                summary = snap.get('summary') or {}
                available = float(summary.get('available_ram_gb') or 0.0)
                cpu = float(summary.get('cpu_load_percent') or 100.0)
                free = int((snap.get('storage') or {}).get('free_bytes') or 0)
                max_ai_jobs = int((snap.get('recommendations') or {}).get('max_ai_jobs') or 0)
            except Exception:
                available, cpu, free, max_ai_jobs = 0.0, 100.0, 0, 0
            if free < 1024 * 1024**2:
                last_reason = 'Preview menunggu: ruang disk kosong kurang dari 1 GB.'
                resource_ok = False
            elif available < 1.2:
                last_reason = f'Preview menunggu: RAM tersedia {available:.1f} GB; diperlukan minimal 1.2 GB.'
                resource_ok = False
            elif cpu >= 97:
                last_reason = f'Preview menunggu: utilisasi CPU {cpu:.0f}% terlalu tinggi.'
                resource_ok = False
            else:
                resource_ok = True
                last_reason = 'Preview menunggu slot aman; pekerjaan produksi/AI sedang memakai resource.'
            with _cv:
                # Preview owns one lightweight lane independent of the AI-worker
                # count. It may overlap one active production/AI slot only when
                # measured RAM headroom is healthy; it never pre-empts or passes
                # a waiting final export.
                can_overlap = available >= 2.8 and cpu < 85.0 and _active <= 1
                safe_boundary = _waiting_high == 0 and (_active == 0 or can_overlap)
                if resource_ok and not _preview_active and not _maintenance and not _provision_waiters and safe_boundary:
                    _preview_active = True
                    _active += 1
                    _roles[role] = _roles.get(role, 0) + 1
                    admitted = time.monotonic()
                    _record_active_slot(token, role=role, priority="preview")
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdmissionDeferred(last_reason + ' Job dikembalikan ke antrean dan akan dicoba lagi otomatis.')
                _cv.wait(min(2.0, remaining))
    finally:
        with _cv:
            _wait_roles[role] = max(0, _wait_roles.get(role, 1) - 1)
            if not _wait_roles[role]:
                _wait_roles.pop(role, None)
            _cv.notify_all()
    try:
        yield
    finally:
        with _cv:
            _preview_active = False
            _active = max(0, _active - 1)
            _release_active_slot(token)
            _roles[role] = max(0, _roles.get(role, 1) - 1)
            if not _roles[role]:
                _roles.pop(role, None)
            _recent.append({'role': role, 'wait_seconds': round(admitted - queued, 2),
                            'work_seconds': round(time.monotonic() - admitted, 2)})
            _cv.notify_all()


def production_pending(exclude_item_id=None):
    """Current-day queued work and all already-running work protect the queue boundary.

    A historical batch item may exclude itself while acquiring its own background
    slot; other active jobs still count so background work does not fan out.
    """
    from ...database import db
    today=today_event_date()
    try:
        from ...services import multipc
        if multipc.configuration()['mode']=='independent':
            return bool(db.scalar("""SELECT EXISTS(
                SELECT 1 FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
                JOIN source_videos v ON v.id=i.video_id LEFT JOIN location_groups g ON g.id=v.location_group_id
                WHERE b.status IN ('running','queued') AND i.id<>COALESCE(?, -1)
                  AND (i.status IN ('analyzing','analyzed','processing') OR
                       (i.status='waiting' AND (i.retry_after IS NULL OR i.retry_after<=?)
                        AND (COALESCE(NULLIF(v.event_date,''),g.event_date)=? OR COALESCE(NULLIF(v.event_date,''),g.event_date) IS NULL)))
            ) OR EXISTS(
                SELECT 1 FROM export_jobs e JOIN final_videos f ON f.id=e.final_video_id
                WHERE (e.status='running' AND e.kind='final') OR
                      (e.status='queued' AND e.kind='final' AND (f.event_date=? OR f.event_date IS NULL OR f.event_date=''))
            )""", (exclude_item_id,time.time(),today,today)))
        rows=db.query("""SELECT i.id,i.status,v.location_name,p.name,p.location_name AS project_location,
                COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date
            FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
            JOIN source_videos v ON v.id=i.video_id LEFT JOIN location_groups g ON g.id=v.location_group_id
            JOIN projects p ON p.id=v.project_id
            WHERE b.status IN ('running','queued')
              AND i.status IN ('waiting','analyzing','analyzed','processing')
              AND (i.retry_after IS NULL OR i.retry_after<=?)""",(time.time(),))
        for r in rows:
            if exclude_item_id is not None and int(r.get('id') or -1)==int(exclude_item_id):
                continue
            if r['status'] in ('analyzing','analyzed','processing'):
                return True
            if r['status']=='waiting':
                event_date=str(r.get('event_date') or '').strip()
                if event_date and event_date[:10] != today:
                    continue
                if multipc.allows(r['location_name'],r['name'],r['project_location']):
                    return True
        exports=db.query("""SELECT e.final_video_id,e.status,f.event_date FROM export_jobs e
            JOIN final_videos f ON f.id=e.final_video_id
            WHERE e.status IN ('queued','running') AND e.kind='final'""")
        for e in exports:
            event_date=str(e.get('event_date') or '').strip()
            if e['status']=='queued' and event_date and event_date[:10] != today:
                continue
            if e['status']=='running' or multipc.final_allowed(e['final_video_id']):
                return True
        return False
    except Exception:
        # A failed queue read must fail closed rather than let history pre-empt production.
        return True

@contextmanager
def slot(stop_event=None, priority='production', role='other', defer_if_production=False,
         ignore_item_id=None, wait_seconds=None, background_queued_at=None):
    global _active,_waiting_high,_waiting_background,_waiting_render,_background_since
    high=priority=='production'
    render_lane=bool(high and role=='export')
    ticket=object(); queued=time.monotonic(); admitted=None
    deadline=None if wait_seconds is None else queued+max(0.0,float(wait_seconds))
    # Always initialise a diagnostic reason before entering the wait loop.
    # Capacity may be positive while another role owns the shared slot; in that
    # case the timeout branch must not reference an unbound local variable.
    last_reason = f"Slot resource bersama untuk {role} sedang menunggu giliran."
    with _cv:
        _wait_roles[role]=_wait_roles.get(role,0)+1
        if high:
            _waiting_high+=1
            if render_lane:
                _waiting_render+=1; _render_queue.append(ticket)
            else:
                _production_queue.append(ticket)
        else:
            _waiting_background+=1
            if _background_since is None: _background_since=time.monotonic()
        try:
            while True:
                if _shutdown.is_set() or _system_stopping() or (stop_event is not None and stop_event.is_set()): raise AdmissionStopped('Shutdown requested while waiting for AI capacity')
                if _system_paused():
                    remaining = None if deadline is None else deadline-time.monotonic()
                    if remaining is not None and remaining <= 0:
                        raise AdmissionDeferred(f'Pekerjaan {role} dijeda oleh operator; job tetap berada pada antrean durable.')
                    _cv.wait(2.0 if remaining is None else min(2.0, max(0.05, remaining)))
                    continue
                # At most one aged background job at a boundary, not preemption.
                # A durable queue timestamp is authoritative for persisted jobs.
                # The process-local clock remains a fallback for ephemeral background work.
                aged = background_job_aged(background_queued_at) or (
                    _waiting_background > 0 and _background_since is not None
                    and time.monotonic() - _background_since >= _background_aging_seconds()
                )
                if not high and defer_if_production and not aged and production_pending(exclude_item_id=ignore_item_id):
                    raise AdmissionDeferred('Background job ditunda agar pekerjaan event hari ini mendapat slot lebih dahulu.')
                # Use the public capacity gate as the single admission authority.
                # This also keeps diagnostics, tests, and runtime overrides aligned.
                current_capacity = int(capacity() or 0)
                if current_capacity <= 0:
                    capacity_info = capacity_diagnostics()
                    last_reason = "Menunggu resource Trimmer: " + str(capacity_info.get("reason") or "kapasitas belum tersedia")
                if render_lane:
                    # A due production export owns the next free slot. Analysis
                    # workers leave one slot reserved while a render is waiting,
                    # so the next completed video can be exported promptly.
                    eligible=bool(_render_queue and _render_queue[0] is ticket)
                    can_enter=_active<current_capacity
                elif high:
                    eligible=bool(_production_queue and _production_queue[0] is ticket)
                    reserve=(current_capacity if _waiting_render and current_capacity<=1 else
                             1 if _waiting_render else 0)
                    can_enter=_active<max(0,current_capacity-reserve)
                else:
                    # An aged background task may use a free boundary, but never
                    # jumps ahead of a waiting final export (the P1 render lane).
                    eligible = ((aged and _waiting_render == 0) or
                                (not _waiting_high and not production_pending(exclude_item_id=ignore_item_id)))
                    can_enter=_active<current_capacity
                if eligible and not _maintenance and not _provision_waiters and can_enter:
                    _active+=1; admitted=time.monotonic(); _roles[role]=_roles.get(role,0)+1
                    _record_active_slot(ticket, role=role, priority=priority)
                    if not high: _background_since=time.monotonic() if _waiting_background>1 else None
                    break
                if _maintenance:
                    last_reason = "Admission ditahan karena maintenance sedang aktif."
                elif _provision_waiters:
                    last_reason = "Admission memberi prioritas pada provisioning yang sudah menunggu."
                elif not eligible:
                    last_reason = ("Menunggu giliran ekspor produksi." if render_lane
                                   else "Menunggu antrean produksi yang lebih dahulu." if high
                                   else "Menunggu slot setelah pekerjaan produksi.")
                elif not can_enter:
                    reserve = (current_capacity if _waiting_render and current_capacity <= 1
                               else 1 if _waiting_render else 0)
                    last_reason = (f"Slot resource bersama penuh: aktif {_active}/{current_capacity}, "
                                   f"reservasi ekspor {reserve}.")
                remaining=None if deadline is None else deadline-time.monotonic()
                if remaining is not None and remaining<=0:
                    raise AdmissionDeferred(
                        f"Pekerjaan {role} menunggu resource lebih dari {float(wait_seconds):.0f} detik; "
                        f"{last_reason} Pekerjaan dikembalikan ke antrean durable dan akan dicoba kembali otomatis."
                    )
                _cv.wait(2.0 if remaining is None else min(2.0,max(0.05,remaining)))
        finally:
            _wait_roles[role]-=1
            if not _wait_roles[role]: _wait_roles.pop(role,None)
            if high:
                _waiting_high-=1
                if render_lane:
                    _waiting_render-=1; _render_queue.remove(ticket)
                else:
                    _production_queue.remove(ticket)
            else:
                _waiting_background-=1
                if not _waiting_background: _background_since=None
            _cv.notify_all()
    try: yield
    finally:
        with _cv:
            _active-=1; _release_active_slot(ticket); _roles[role]-=1
            if not _roles[role]: _roles.pop(role,None)
            _recent.append({"role":role,"wait_seconds":round(admitted-queued,2),"work_seconds":round(time.monotonic()-admitted,2)})
            _cv.notify_all()
