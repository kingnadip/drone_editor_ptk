"""Pusat Operasi: diagnostik runtime, antrean lintas modul, dan retry terarah."""
from __future__ import annotations

import shutil
import uuid
import json
import os
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from ..core.config import paths, APP_NAME, APP_VERSION
from ..core.release_identity import BUILD_IDENTITY, RELEASE_LABEL, RECOVERY_REVISION
from ..database import db
from ..services import batch_service, export_service, hardware_service, process_control

router = APIRouter(prefix="/api/system", tags=["Pusat Operasi"])


def _check(name: str, status: str, detail: str, recommendation: str | None = None) -> dict:
    return {"name": name, "status": status, "detail": detail, "recommendation": recommendation}


@router.get("/diagnostics")
def diagnostics():
    """Pemeriksaan lokal ringan; tidak mengunduh bobot model dan tidak memulai inferensi."""
    checks: list[dict] = []
    hw = hardware_service.detect()

    try:
        integrity = str(db.scalar("PRAGMA quick_check") or "unknown")
        checks.append(_check("Database SQLite", "ok" if integrity.lower() == "ok" else "error",
                             integrity, None if integrity.lower() == "ok" else "Cadangkan folder data lalu periksa database."))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("Database SQLite", "error", str(exc)[:300], "Jalankan diagnosis database sebelum memproses video."))

    try:
        paths.ensure()
        probe = paths.temporary / f".rev26_write_probe_{uuid.uuid4().hex}.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        checks.append(_check("Penyimpanan data", "ok", "Folder data dapat ditulis."))
    except OSError as exc:
        checks.append(_check("Penyimpanan data", "error", str(exc)[:300], "Periksa izin folder data dan ruang disk."))

    try:
        disk = shutil.disk_usage(paths.data)
        free_gb = round(disk.free / (1024 ** 3), 2)
        status = "error" if free_gb < 0.5 else "warn" if free_gb < 2 else "ok"
        checks.append(_check("Ruang disk", status, f"{free_gb:.2f} GB tersedia pada volume data.",
                             "Sisakan setidaknya 2 GB sebelum analisis atau ekspor besar." if status != "ok" else None))
    except OSError as exc:
        checks.append(_check("Ruang disk", "warn", str(exc)[:300]))

    checks.append(_check("FFmpeg", "ok" if hw.get("ffmpeg_available") else "error",
                         (f"Tersedia: {hw.get('ffmpeg_path')}" if hw.get("ffmpeg_available") else "Tidak ditemukan"),
                         None if hw.get("ffmpeg_available") else "Pasang FFmpeg di PATH atau pastikan paket imageio-ffmpeg tersedia."))
    if hw.get("ffprobe_available"):
        checks.append(_check("FFprobe", "ok", f"Tersedia: {hw.get('ffprobe_path')}"))
    elif hw.get("ffprobe_fallback_available"):
        checks.append(_check("FFprobe", "info", "Executable FFprobe tidak ditemukan; metadata dasar video memakai fallback OpenCV.",
                             "Untuk operasi inspeksi/render lanjutan yang memerlukan FFprobe, pasang FFmpeg full build yang menyertakan ffprobe.exe."))
    else:
        checks.append(_check("FFprobe", "warn", "FFprobe dan fallback OpenCV tidak tersedia.",
                             "Pasang FFmpeg full build yang menyertakan ffprobe.exe dan pastikan OpenCV terpasang."))

    try:
        import cv2
        checks.append(_check("OpenCV", "ok", f"Versi {cv2.__version__}"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("OpenCV", "error", str(exc)[:300], "Pasang dependency backend dari requirements.txt."))

    try:
        from ..services.ai_service import detector_health_snapshot
        model_status = detector_health_snapshot()
        model_ready = bool(model_status.get("ready"))
        active_name = str(model_status.get("model_name") or "Detektor lokal")
        detail = (f"{active_name} siap · {model_status.get('active_runtime') or 'CPU'} · Apache-2.0 · tanpa login/API berbayar."
                  if model_ready else str(model_status.get("error") or model_status.get("note") or
                                           "Detektor produksi sesuai profil hardware sedang menunggu runtime/unduhan; checkpoint alternatif yang tervalidasi dicoba otomatis."))
        recommendation = None if model_ready else (
            "Periksa koneksi internet/proxy ke Hugging Face dan status provisioning ONNX Runtime CPU. "
            "YOLOX-S OpenCV Zoo tetap menjadi fallback; tidak memerlukan layanan AI berbayar.")
        checks.append(_check("Model AI detector", "ok" if model_ready else "warn", detail, recommendation))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("Model AI detector", "warn", str(exc)[:240],
                             "Periksa panel AI Studio untuk status unduhan RT-DETRv4-S dan fallback YOLOX-S."))

    onnx_files = sorted(p.name for p in paths.models.glob("*.onnx") if p.is_file()) if paths.models.exists() else []
    checks.append(_check("Model ONNX lokal", "ok" if onnx_files else "info",
                         ", ".join(onnx_files[:5]) if onnx_files else "Belum ada cache model ONNX; RT-DETRv4-S dan YOLOX-S akan diunduh otomatis.",
                         None if onnx_files else "ONNX Runtime CPU disiapkan otomatis oleh provisioning untuk RT-DETRv4-S."))
    checks.append(_check("Perangkat analisis", "ok", f"{hw.get('mode', 'cpu').upper()} · {hw.get('device_name') or 'CPU'}"))

    try:
        from ..core.power_awake import guard as system_awake_guard
        power = system_awake_guard.status()
        if power.get("active"):
            checks.append(_check("Windows unattended power guard", "ok",
                "SYSTEM_REQUIRED aktif; lock screen dan layar mati diizinkan, automatic idle sleep dicegah."))
        elif power.get("reason") == "non_windows":
            checks.append(_check("Windows unattended power guard", "info", "Hanya berlaku pada Windows."))
        else:
            checks.append(_check("Windows unattended power guard", "warn",
                str(power.get("last_error") or power.get("reason") or "Belum aktif"),
                "Jalankan start.bat /status sebagai pengguna Windows yang sama dan periksa powercfg /requests."))
    except Exception as exc:
        checks.append(_check("Windows unattended power guard", "warn", str(exc)[:240]))

    try:
        from ..services.shared_ai.pipeline import pipeline_status
        shared_ai = pipeline_status()
        frame_cache = shared_ai.get("frame_broker") or {}
        evidence = shared_ai.get("evidence_store") or {}
        checks.append(_check(
            "Global Visual Evidence DAG", "ok" if shared_ai.get("state") == "active" else "warn",
            (f"{shared_ai.get('pipeline')} · stage: frame/feature/quality/scene/detection · "
             f"evidence tersimpan: {evidence.get('records', 0)} · DAG task: {(shared_ai.get('orchestration') or {}).get('tasks', 0)} · "
             f"frame lintas proses: {frame_cache.get('persistent_frames', 0)}"),
            None if shared_ai.get("state") == "active" else "Periksa shared AI scheduler dan database evidence."))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("Global Visual Evidence DAG", "warn", str(exc)[:300],
                             "Periksa izin folder data dan konfigurasi DVP_SHARED_FRAME_DB/DVP_VISUAL_EVIDENCE_DB."))

    errors = sum(1 for c in checks if c["status"] == "error")
    warnings = sum(1 for c in checks if c["status"] == "warn")
    return {"status": "error" if errors else "warn" if warnings else "ok",
            "summary": {"passed": len(checks) - errors - warnings, "warnings": warnings, "errors": errors},
            "checks": checks, "hardware": hw, "data_dir": str(paths.data),
            "models_dir": str(paths.models)}


@router.get("/runtime-capabilities")
def runtime_capabilities(force_check: bool = False):
    """Read-only ONNX/OpenVINO/GPU/FFmpeg capability inventory; no runtime is activated."""
    try:
        return hardware_service.runtime_capabilities(force=force_check)
    except Exception as exc:  # diagnostics must fail soft
        return {"schema": "dvp.runtime-capabilities.v1", "error_type": type(exc).__name__,
                "routing": {"auto_activation": False}}


@router.get("/jobs")
def jobs(request: Request, limit: int = 60):
    limit = max(10, min(150, int(limit)))
    item_rows = db.query("""SELECT bi.id, bi.batch_id, bi.video_id, bi.status, bi.progress, bi.stage,
                                  bi.error, bi.attempts, bi.candidate_count, bi.started_at, bi.finished_at,
                                  v.filename, b.name AS batch_name, p.name AS project_name
                           FROM batch_items bi
                           JOIN source_videos v ON v.id=bi.video_id
                           JOIN batch_jobs b ON b.id=bi.batch_id
                           JOIN projects p ON p.id=b.project_id
                           ORDER BY COALESCE(bi.finished_at, bi.started_at, b.created_at) DESC, bi.id DESC
                           LIMIT ?""", (limit,))
    export_rows = db.query("""SELECT e.id, e.final_video_id, e.kind, e.status, e.progress, e.attempts,
                                    e.error, e.output_path, e.duration, e.encoder, e.created_at, e.finished_at,
                                    f.batch_id, f.location_name, p.name AS project_name
                             FROM export_jobs e
                             JOIN final_videos f ON f.id=e.final_video_id
                             JOIN projects p ON p.id=f.project_id
                             ORDER BY e.id DESC LIMIT ?""", (limit,))
    counts = {}
    for status in ("waiting", "analyzing", "analyzed", "processing", "review", "done", "failed", "cancelled"):
        counts[status] = int(db.scalar("SELECT COUNT(*) FROM batch_items WHERE status=?", (status,)) or 0)
    exports = {status: int(db.scalar("SELECT COUNT(*) FROM export_jobs WHERE status=?", (status,)) or 0)
               for status in ("queued", "running", "done", "failed")}
    failed_batches = db.query("""SELECT b.id AS batch_id, b.name AS batch_name, p.name AS project_name,
                                       COUNT(*) AS failed_count
                                FROM batch_items bi JOIN batch_jobs b ON b.id=bi.batch_id
                                JOIN projects p ON p.id=b.project_id
                                WHERE bi.status='failed' GROUP BY b.id ORDER BY failed_count DESC, b.id DESC""")

    # Downloader jobs live in their own JSON history manager. Read them through
    # the app's existing manager so the Operations page covers the whole platform.
    download_tasks: list[dict] = []
    download_counts = {k: 0 for k in ("pending", "downloading", "processing", "success", "skipped", "failed", "cancelled")}
    downloader_module = getattr(request.app.state, "downloader", None)
    manager = getattr(downloader_module, "jobs", None)
    if manager is not None:
        try:
            for batch_obj in manager.list()[:max(5, min(40, limit // 2))]:
                batch = batch_obj.to_dict(include_jobs=True)
                for job in batch.get("jobs", []):
                    status = job.get("status") or "pending"
                    download_counts[status] = download_counts.get(status, 0) + 1
                    meta = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
                    download_tasks.append({
                        "id": job.get("id"), "batch_id": batch.get("id"), "batch_status": batch.get("status"),
                        "index": job.get("index"), "status": status, "progress": job.get("download_progress", 0),
                        "filename": job.get("final_filename") or job.get("base_name") or job.get("url"),
                        "location": meta.get("location"), "url": job.get("url"), "error": job.get("error"),
                        "attempts": job.get("attempts", 0), "updated_at": job.get("updated_at"),
                        "output_path": job.get("output_path"),
                    })
        except Exception:  # noqa: BLE001 - downloader history is isolated from Trimmer status
            download_tasks = []
    download_tasks.sort(key=lambda row: row.get("updated_at") or "", reverse=True)
    return {"analysis_counts": counts, "export_counts": exports, "download_counts": download_counts,
            "analysis_tasks": item_rows, "export_tasks": export_rows,
            "download_tasks": download_tasks[:limit], "failed_batches": failed_batches}


@router.post("/batches/{batch_id}/retry-failed")
def retry_failed_batch(batch_id: int):
    try:
        return batch_service.retry_failed_items(batch_id)
    except batch_service.NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except batch_service.ValidationError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/exports/{export_id}/retry")
def retry_export(export_id: int):
    job = db.get("export_jobs", export_id)
    if not job:
        raise HTTPException(404, "Pekerjaan ekspor tidak ditemukan.")
    if job.get("status") not in ("failed",):
        raise HTTPException(409, "Hanya ekspor yang gagal dapat diulang secara manual.")
    try:
        return export_service.start_export(job["final_video_id"], job["kind"])
    except export_service.ExportError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/operations-health")
def operations_health(force_check: bool = False):
    """Read-only 24/7 health view; expensive SQLite checks are opt-in."""
    from ..core.uaip import admission
    from ..core.uaip.resources import resource_snapshot
    from ..database import maintenance as db_maintenance
    from ..services import multipc, telegram_alerts
    from ..core import storage_integrity
    runtime_identity = {
        "app": APP_NAME,
        "application_version": APP_VERSION,
        "release_label": RELEASE_LABEL,
        "recovery_revision": RECOVERY_REVISION,
        "build_identity": BUILD_IDENTITY,
        "package_root": str(Path(__file__).resolve().parents[3]),
        "operations_module_file": str(Path(__file__).resolve()),
        "admission_module_file": str(Path(admission.__file__).resolve()),
        "python_executable": sys.executable,
        "process_id": os.getpid(),
    }
    storage = storage_integrity.status(paths.data, paths.database)
    if storage.get("integrity_state") == "attention_required" or storage.get("runtime_blocked"):
        try:
            from ..core.power_awake import guard as system_awake_guard
            power = system_awake_guard.status()
        except Exception as exc:
            power = {"enabled": False, "active": False, "last_error": str(exc)[:240]}
        try:
            from ..services import process_control
            control = process_control.status()
        except Exception as exc:
            control = {"state": "unavailable", "error_type": type(exc).__name__}
        try:
            from ..services import media_library_service
            media_reconciliation = media_library_service.reconciliation_status()
        except Exception:
            media_reconciliation = {"state": "not_started"}
        return {
            "state": "storage_recovery_only", "recovery_only": True,
            "database": {"ok": False, "error_type": "StorageIntegrityError"},
            "storage": storage, "power": power, "process_control": control,
            "runtime": runtime_identity,
            "media_reconciliation": media_reconciliation,
            "message": ("Database telah dipulihkan tetapi proses ini masih recovery-only; restart melalui start.bat untuk menginisialisasi worker."
                        if storage.get("runtime_blocked") and storage.get("integrity_state") == "verified"
                        else "Database tidak dibuka atau dibuat ulang. Pulihkan storage anchor dan database persisten yang terdaftar."),
        }
    try:
        if force_check:
            database = db.health_check()
        else:
            import shutil
            maintenance_state = db_maintenance.status()
            conn = db.get_conn()
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            free_bytes = int(shutil.disk_usage(paths.database_dir).free)
            database = {"ok": maintenance_state.get("state") != "degraded" and free_bytes > 32 * 1024**2,
                        "exists": paths.database.is_file(), "journal_mode": journal_mode,
                        "quick_check": maintenance_state.get("quick_check"), "free_bytes": free_bytes,
                        "maintenance_state": maintenance_state.get("state")}
    except Exception as exc:
        database = {"ok": False, "error_type": type(exc).__name__}
    try:
        cluster = multipc.status()
    except Exception as exc:
        cluster = {"state": "unavailable", "error_type": type(exc).__name__}
    try:
        telegram = telegram_alerts.status()
    except Exception as exc:
        telegram = {"state": "unavailable", "error_type": type(exc).__name__}
    try:
        from ..services import network_guard
        network = network_guard.status()
    except Exception as exc:
        network = {"state": "unavailable", "online": None, "error_type": type(exc).__name__}
    try:
        resources = resource_snapshot()
    except Exception as exc:
        resources = {"error_type": type(exc).__name__}
    try:
        from ..core.power_awake import guard as system_awake_guard
        power = system_awake_guard.status()
    except Exception as exc:
        power = {"enabled": False, "active": False, "last_error": str(exc)[:240]}
    exports = {status: int(db.scalar("SELECT COUNT(*) FROM export_jobs WHERE status=?", (status,)) or 0)
               for status in ("queued", "running", "done", "failed")}
    preview = db.query("""SELECT id,status,progress,stage,wait_reason,error,updated_at FROM export_jobs
                        WHERE kind='preview' ORDER BY id DESC LIMIT 8""")
    try:
        from ..services.shared_ai.pipeline import pipeline_status
        shared_ai = pipeline_status()
    except Exception as exc:
        shared_ai = {"state":"unavailable","error_type":type(exc).__name__}
    try:
        from ..workers import batch_worker
        active_trimmer_items = batch_worker.active_items()
        trimmer_worker = batch_worker.runtime_status()
    except Exception as exc:
        active_trimmer_items = []
        trimmer_worker = {"state": "unavailable", "error_type": type(exc).__name__}
    try:
        from ..services.trimmer_operations import queue_status_refresher_status
        queue_snapshot_refresher = queue_status_refresher_status()
    except Exception as exc:
        queue_snapshot_refresher = {"running": False, "error_type": type(exc).__name__}
    try:
        waiting_row = db.query_one("""SELECT COUNT(*) AS count,MIN(queue_entered_at) AS oldest
            FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
            WHERE i.status='waiting' AND b.status IN ('running','queued')
              AND (i.retry_after IS NULL OR i.retry_after<=?)""", (__import__('time').time(),)) or {}
        active_persisted = int(db.scalar("""SELECT COUNT(*) FROM batch_items i JOIN batch_jobs b ON b.id=i.batch_id
            WHERE i.status IN ('analyzing','analyzed','processing') AND b.status IN ('running','queued')""") or 0)
        queue_waiting = int(waiting_row.get('count') or 0)
        oldest_stamp = float(waiting_row.get('oldest') or 0)
        oldest_wait_seconds = max(0.0, __import__('time').time() - oldest_stamp) if oldest_stamp > 0 else None
        capacity_info = admission.capacity_diagnostics()
        from ..services.monitoring_dashboard import throughput as trimmer_throughput
        hourly_throughput = trimmer_throughput()
        stall_reasons = []
        active_local_workers = int(trimmer_worker.get('active_item_count') or 0)
        watchdog_status = trimmer_worker.get('stall_watchdog') or {}
        if queue_waiting and not trimmer_worker.get('dispatcher_alive'):
            stall_reasons.append('Dispatcher Trimmer tidak aktif; antrean durable tidak sedang dipindai.')
        if queue_waiting and int(capacity_info.get('max_jobs') or 0) <= 0:
            stall_reasons.append(str(capacity_info.get('reason') or 'Resource governor belum memberi slot analisis.'))
        if queue_waiting and trimmer_worker.get('dispatcher_alive') and int(capacity_info.get('max_jobs') or 0) > 0 and active_persisted >= int(capacity_info.get('max_jobs') or 1):
            stall_reasons.append('Kapasitas lokal sedang dipakai pekerjaan aktif; periksa progres dan lease pekerjaan tersebut.')
        if active_local_workers > int(capacity_info.get('max_jobs') or 0):
            stall_reasons.append(
                f"{active_local_workers} worker lokal masih aktif saat kapasitas aman "
                f"{int(capacity_info.get('max_jobs') or 0)}; dispatcher menahan pekerjaan baru."
            )
        if int(watchdog_status.get('suspected_stalls') or 0) > 0:
            stall_reasons.append("Watchdog mendeteksi worker tanpa progres; lihat worker_activity untuk item dan umur progres.")
        if active_local_workers and not trimmer_worker.get("watchdog_alive", False):
            stall_reasons.append("Watchdog progres Trimmer tidak aktif; worker yang macet tidak dapat dipulihkan otomatis.")
        dispatcher = trimmer_worker.get("dispatcher") or {}
        dispatcher_tick_age = None
        try:
            from datetime import datetime
            tick = datetime.fromisoformat(str(dispatcher.get("last_tick_at") or ""))
            dispatcher_tick_age = max(0.0, __import__("time").time() - tick.timestamp())
        except (TypeError, ValueError):
            pass
        if queue_waiting and dispatcher_tick_age is not None and dispatcher_tick_age > 120:
            stall_reasons.append(f"Heartbeat dispatcher sudah {int(dispatcher_tick_age)} detik; thread hidup belum tentu sedang melakukan dispatch.")
        watchdog_heartbeat = trimmer_worker.get("watchdog") or {}
        watchdog_tick_age = None
        try:
            from datetime import datetime
            tick = datetime.fromisoformat(str(watchdog_heartbeat.get("last_tick_at") or ""))
            watchdog_tick_age = max(0.0, __import__("time").time() - tick.timestamp())
        except (TypeError, ValueError):
            pass
        if active_local_workers and watchdog_tick_age is not None and watchdog_tick_age > 120:
            stall_reasons.append(f"Heartbeat watchdog progres sudah {int(watchdog_tick_age)} detik.")
        refresher_tick_age = None
        try:
            from datetime import datetime
            tick = datetime.fromisoformat(str(queue_snapshot_refresher.get("last_tick_at") or ""))
            refresher_tick_age = max(0.0, __import__("time").time() - tick.timestamp())
        except (TypeError, ValueError):
            pass
        if queue_waiting and not queue_snapshot_refresher.get("running"):
            stall_reasons.append("Backend queue snapshot refresher tidak aktif.")
        elif queue_waiting and refresher_tick_age is not None and refresher_tick_age > 120:
            stall_reasons.append(f"Heartbeat queue snapshot refresher sudah {int(refresher_tick_age)} detik.")
        trimmer_queue_diagnostics = {
            'waiting_due': queue_waiting, 'active_persisted': active_persisted,
            'active_local_workers': active_local_workers,
            'worker_activity': trimmer_worker.get('worker_activity') or [],
            'stall_watchdog': watchdog_status,
            'dispatcher_tick_age_seconds': round(dispatcher_tick_age, 1) if dispatcher_tick_age is not None else None,
            'watchdog_heartbeat': watchdog_heartbeat,
            'watchdog_tick_age_seconds': round(watchdog_tick_age, 1) if watchdog_tick_age is not None else None,
            'queue_snapshot_refresher_tick_age_seconds': round(refresher_tick_age, 1) if refresher_tick_age is not None else None,
            'active_admission_work': [],
            'queue_snapshot_refresher': queue_snapshot_refresher,
            'oldest_wait_seconds': round(oldest_wait_seconds, 1) if oldest_wait_seconds is not None else None,
            'resource_capacity': int(capacity_info.get('max_jobs') or 0),
            'resource_reason': capacity_info.get('reason'), 'stall_reasons': stall_reasons,
            'target_unique_nodes_per_hour': 24,
            'ingested_unique_nodes_last_hour': int(hourly_throughput.get('unique_nodes_ingested') or 0),
            'downloaded_unique_nodes_last_hour': int(hourly_throughput.get('unique_nodes_downloaded') or 0),
            'processed_unique_nodes_last_hour': int(hourly_throughput.get('unique_nodes_analysed') or 0),
            'exported_unique_nodes_last_hour': int(hourly_throughput.get('unique_nodes_exported') or 0),
            'remaining_to_hourly_target': int(hourly_throughput.get('remaining_to_target') or 0),
            'registered_master_nodes': int(hourly_throughput.get('registered_master_nodes') or 0),
        }
    except Exception as exc:
        trimmer_queue_diagnostics = {'state': 'unavailable', 'error_type': type(exc).__name__}
    try:
        batch_queue = {str(row.get('status') or 'unknown'):int(row.get('count') or 0)
                       for row in db.query("SELECT status,COUNT(*) AS count FROM batch_items GROUP BY status")}
    except Exception:
        batch_queue = {}
    analysis_stage_profiles = []
    try:
        for row in db.query("SELECT id,status,result_json,started_at,finished_at FROM analysis_jobs ORDER BY id DESC LIMIT 5"):
            try:
                result = json.loads(row.get('result_json') or '{}') if isinstance(row.get('result_json'),str) else (row.get('result_json') or {})
                timings = result.get('performance_stage_seconds') if isinstance(result,dict) else None
                if isinstance(timings,dict) and timings:
                    analysis_stage_profiles.append({'job_id':row.get('id'),'status':row.get('status'),
                        'started_at':row.get('started_at'),'finished_at':row.get('finished_at'),
                        'stage_seconds':{str(k):round(float(v),3) for k,v in timings.items()
                                         if isinstance(v,(int,float)) and float(v)>=0}})
            except (TypeError,ValueError,json.JSONDecodeError):
                continue
    except Exception:
        analysis_stage_profiles = []
    try:
        from ..services import media_library_service
        media_reconciliation = media_library_service.reconciliation_status()
    except Exception as exc:
        media_reconciliation = {"state": "unavailable", "error_type": type(exc).__name__}
    admission_state = admission.admission_status()
    trimmer_queue_diagnostics["active_admission_work"] = admission_state.get("active_work") or []
    trimmer_queue_diagnostics["over_capacity_slots"] = admission_state.get("over_capacity_slots")
    return {"runtime": runtime_identity,
            "database": database, "storage": storage, "media_reconciliation": media_reconciliation,
            "database_maintenance": db_maintenance.status(),
            "multipc": cluster, "telegram": telegram, "network": network, "shared_ai": shared_ai,
            "active_trimmer_items": active_trimmer_items, "trimmer_worker": trimmer_worker,
            "trimmer_queue_diagnostics": trimmer_queue_diagnostics, "batch_queue": batch_queue,
            "recent_analysis_stage_profiles": analysis_stage_profiles,
            "admission": admission_state,
            "power": power,
            "resources": {"summary": resources.get("summary"), "storage": resources.get("storage"),
                          "gpu": resources.get("gpu"), "resource_tier": resources.get("resource_tier"),
                          "hardware_profile": resources.get("hardware_profile"),
                          "resource_state": resources.get("resource_state"),
                          "recommendations": resources.get("recommendations")},
            "exports": exports, "recent_previews": preview}


@router.get("/storage-integrity")
def storage_integrity_status():
    """Read-only persistent database summary and alternate-root diagnostics."""
    from ..core import storage_integrity
    return storage_integrity.status(paths.data, paths.database)


@router.get("/process-control")
def process_control_status(request: Request):
    """Current operator pause/stop state plus a lightweight active-work snapshot."""
    payload = process_control.status()
    active = {"analysis": 0, "ai_analysis": 0, "duplicate_scan": 0, "recognition": 0,
              "provisioning": 0, "exports": 0, "downloads": 0, "compiler_renders": 0}
    try:
        active["analysis"] = int(db.scalar(
            "SELECT COUNT(*) FROM batch_items WHERE status IN ('analyzing','processing')"
        ) or 0)
    except Exception:
        pass
    try:
        active["exports"] = int(db.scalar(
            "SELECT COUNT(*) FROM export_jobs WHERE status IN ('running','processing')"
        ) or 0)
    except Exception:
        pass
    try:
        from ..services import ai_analysis_queue, duplicate_scan_queue, monitoring_recognition_queue
        for key, module in (("ai_analysis", ai_analysis_queue),
                            ("duplicate_scan", duplicate_scan_queue),
                            ("recognition", monitoring_recognition_queue)):
            try:
                snapshot = module.queue_status(limit=1)
                counts = snapshot.get("counts") or {}
                active[key] = int(counts.get("processing") or snapshot.get("active_jobs") or 0)
            except Exception:
                pass
    except Exception:
        pass
    try:
        from ..core.uaip.orchestrator import get_orchestrator
        active["provisioning"] = sum(
            1 for job in get_orchestrator().list_jobs(limit=100, status="running")
            for task in job.get("tasks", []) if task.get("status") == "running"
        )
    except Exception:
        pass
    try:
        manager = getattr(getattr(request.app.state, "downloader", None), "jobs", None)
        if manager is not None:
            for batch in manager.list():
                active["downloads"] += sum(
                    1 for job in batch.jobs
                    if str(getattr(job.status, "value", job.status)) in {"downloading", "processing"}
                )
    except Exception:
        pass
    try:
        from ..compiler import render as compiler_render
        active["compiler_renders"] = sum(
            1 for job in compiler_render.list_jobs() if job.get("status") == "running"
        )
    except Exception:
        pass
    payload["active_work"] = active
    payload["active_work_total"] = sum(active.values())
    return payload


@router.post("/process-control/{action}")
def process_control_action(action: str):
    """Operator controls. STOP is always accepted regardless of active job counts."""
    action = str(action or "").strip().lower()
    if action == "pause":
        return process_control.pause_all()
    if action == "resume":
        try:
            return process_control.resume_all()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    if action == "stop":
        # No active-job/revision guard here by design: explicit operator STOP is
        # authoritative. The request returns immediately; shutdown proceeds in
        # the managed supervisor and preserves persistent user data.
        return process_control.stop_all()
    raise HTTPException(status_code=404, detail="Aksi process control tidak dikenal. Gunakan pause, resume, atau stop.")
