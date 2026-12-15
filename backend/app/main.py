"""Titik masuk Drone Video Platform (FastAPI).

Satu backend untuk dua modul:
  * Drone Video Downloader  -> /api/downloader/...   (laporan/metadata -> file sumber yang tersedia)
  * Drone Video Trimmer     -> /api/...              (analisis AI & pemotongan video)
  * Drone Video Compiler    -> /api/compiler/...     (editor multi-track & render FFmpeg)
  * Integrasi               -> /api/integration/...  (hasil unduhan langsung dibaca Trimmer)
Frontend terdiri dari lima halaman multi-entry Vite di frontend/dist (Dashboard, Downloader, AI Analysis, AI Trimmer, Video Compiler).
Halaman Manajemen Sumber (/sources/) sengaja disajikan langsung dari frontend/sources/index.html oleh FastAPI,
dengan CSS/JS lokal dari /sources-static/ dan aset bersama dari /assets/.

Jalankan:  python -m app.main            (server di http://127.0.0.1:8000)
           python -m app.main --init-db  (hanya menyiapkan database & direktori)
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .api import routes_batch, routes_core, routes_final, routes_integration
from .api import routes_adobe, routes_sources, routes_training, routes_ai_connectors, routes_enhancement, routes_system, routes_intelligence, routes_ai_analysis, routes_editorial, routes_storage, routes_uaip, routes_dataset_manager, routes_social
from .compiler import router as compiler_router
from .core.config import APP_NAME, APP_VERSION, FRONTEND_DIST, paths
from .core.release_identity import RECOVERY_REVISION, BUILD_IDENTITY, RELEASE_LABEL
from .core.frontend_release import (frontend_bundle_is_current, frontend_source_fingerprint,
                                    installation_id)
from .core.logging_setup import get_logger, setup_logging
from .database import db
from .downloader.router import DownloaderModule
from .services import batch_service, export_service, hardware_service
from .services.timeline_service import NotFound, ValidationError
from .workers import batch_worker, source_monitor

log = get_logger("main")

downloader_module = DownloaderModule()
routes_sources.set_downloader_manager(downloader_module.jobs)
FRONTEND_ROOT = Path(__file__).resolve().parents[2] / "frontend"
FRONTEND_RECOVERY = FRONTEND_ROOT / "offline" / "index.html"
PUBLIC_ASSETS = FRONTEND_ROOT / "public" / "assets"
PUBLIC_FAVICON = FRONTEND_ROOT / "public" / "favicon.svg"
SOURCES_STATIC = FRONTEND_ROOT / "public" / "sources-static"
# Exposed by /api/health so a launcher never reuses another extracted copy of
# the same app version or a backend that predates the current frontend source.
APP_INSTALLATION_ID = installation_id(FRONTEND_ROOT)
APP_FRONTEND_SOURCE_FINGERPRINT = frontend_source_fingerprint(FRONTEND_ROOT)


def bootstrap() -> dict:
    """Perform only the schema-critical bootstrap before binding the HTTP API.

    Catalog synchronization, data normalization, recovery scans, hardware probes
    and worker registration are scheduled after the ASGI listener is available.
    """
    from .core import storage_integrity
    try:
        storage_preflight = storage_integrity.preflight(paths.data, paths.database)
    except storage_integrity.StorageIntegrityError as exc:
        storage_integrity.block_runtime(exc)
        log.critical("STORAGE_INTEGRITY_BLOCKED: %s", exc)
        return {"storage_integrity_error": str(exc), "storage_integrity_state": "attention_required",
                "database_path": str(paths.database), "data_root": str(paths.data)}
    setup_logging()
    log.info("Storage integrity preflight: %s", storage_preflight.get("state"))
    # SQLite schema/index migration is the only blocking data operation. It must
    # complete before request handlers can safely access the operational DB.
    db.init_db()
    storage_integrity.record_initialized(paths.data, paths.database)
    return {"database_ready": True, "recovery_pending": True,
            "database_path": str(paths.database), "data_root": str(paths.data)}


# Non-critical initialization is deliberately kept out of the ASGI lifespan.
# Uvicorn must bind its socket and answer /api/health before model downloads,
# media-library reconciliation, export recovery, or hardware probes run.
_STARTUP_STATE = {"state": "not_started", "started_at": None, "finished_at": None,
                  "tasks": {}, "error": None}
_STARTUP_LOCK = __import__("threading").RLock()


def startup_status() -> dict:
    with _STARTUP_LOCK:
        return json.loads(json.dumps(_STARTUP_STATE))


def admission_runtime_identity() -> dict:
    """Return the exact loaded Trimmer admission module identity for health probes."""
    try:
        from .core.uaip import admission as admission_runtime
        return {
            "helper_available": callable(getattr(admission_runtime, "_background_aging_seconds", None)),
            "module_file": str(Path(admission_runtime.__file__).resolve()),
            "aging_seconds": int(admission_runtime._background_aging_seconds()),
            "build_identity": BUILD_IDENTITY,
            "release_label": RELEASE_LABEL,
            "package_root": str(Path(__file__).resolve().parents[2]),
        }
    except Exception as exc:
        return {"helper_available": False, "error_type": type(exc).__name__}


def _set_startup_task(name: str, state: str, error: str | None = None) -> None:
    from datetime import datetime
    with _STARTUP_LOCK:
        _STARTUP_STATE["tasks"][name] = {
            "state": state, "updated_at": datetime.now().isoformat(timespec="seconds"),
            "error": (str(error)[:800] if error else None),
        }


def _apply_startup_runtime_limits():
    from .core.uaip.resources import apply_runtime_limits
    return apply_runtime_limits()


def _initialize_node_registry():
    from .services import monitoring_dashboard
    result = monitoring_dashboard.ensure_persistent_node_registry()
    log.info("Master monitoring nodes aktif: %s (custom=%s)",
             result.get("master_node_count", 0), result.get("custom_node_count", 0))
    return result


def _initialize_uaip_catalogs():
    from .core.uaip import store as uaip_store, models as uaip_models, datasets as uaip_datasets
    uaip_store.init_db()
    models = uaip_models.synchronize_catalog()
    datasets = uaip_datasets.synchronize_catalog()
    return {"models": models, "datasets": datasets}


def _apply_legacy_history_policy():
    if os.environ.get("DVP_ALLOW_LEGACY_HISTORY_RESET") != "1":
        return {"source_history": "disabled_preserve_history", "training_history": "disabled_preserve_history"}
    source_reset = routes_sources.reset_legacy_youtube_source_history_once()
    training_reset = routes_training.reset_legacy_reference_import_history_once()
    return {"source_history": source_reset, "training_history": training_reset}


def _recover_cloud_source_jobs():
    result = routes_sources.recover_cloud_source_jobs()
    if result:
        log.info("Cloud source jobs ditandai interrupted setelah restart: %s", result)
    return result


def _normalize_project_names():
    result = batch_service.normalize_existing_project_names()
    log.info("Standarisasi nama proyek tanpa mengubah ID/batch/video: %s", result)
    return result


def _normalize_video_names():
    result = batch_service.normalize_existing_video_names()
    log.info("Standarisasi nama inventaris video: %s", result)
    return result


def _recover_interrupted_jobs(app: FastAPI):
    result = batch_service.recover_on_startup()
    app.state.recovered = result
    return result


def _initialize_compiler_store():
    from .compiler import store as compiler_store
    compiler_store.dirs()
    result = compiler_store.normalize_existing_project_names()
    log.info("Standarisasi nama proyek Video Compiler tanpa mengubah ID/media/timeline: %s", result)
    return result


def _start_multipc_heartbeat():
    from .services import multipc
    multipc.start()
    return {"running": True}


def _start_database_maintenance():
    from .database import maintenance as database_maintenance
    return database_maintenance.start_worker()


def _start_telegram_outbox():
    from .services import telegram_alerts
    result = telegram_alerts.start_worker()
    telegram_alerts.install_log_alert_handler()
    return result



def _start_network_guard():
    from .services import network_guard
    network_guard.start()
    return network_guard.status()


def _start_strategy_postgres():
    from .services import strategy_postgres
    strategy_postgres.start()
    return {"started": True, "mode": "background_bounded_read_only_sync"}


def _start_daily_monitoring_scheduler():
    from .services import daily_monitoring
    daily_monitoring.start_scheduler()
    return {"started": True, "snapshot_refresh": "backend_cache_aware"}


def _start_hourly_reporting_scheduler():
    from .services import reporting_service
    reporting_service.start_hourly_scheduler()
    return reporting_service.status()


def _start_monitoring_ui_auto_refresh():
    from .services import monitoring_ui_snapshot
    return monitoring_ui_snapshot.start_worker()


def _start_ollama_discovery(app: FastAPI):
    import threading
    from .services import ai_connectors
    thread = threading.Thread(target=ai_connectors.connector_status,
                              name="ollama-local-discovery", daemon=True)
    app.state.ollama_discovery = thread
    thread.start()
    return {"started": True}


def _start_uaip_orchestrator(app: FastAPI):
    from .core.uaip.orchestrator import get_orchestrator
    from .core.uaip.provisioning import register_handler, replan_pending_provisioning
    from .core.uaip.admission import reset_shutdown
    from .core.uaip import download_admission
    reset_shutdown()
    download_admission.reset_shutdown()
    orchestrator = get_orchestrator()
    app.state.uaip_orchestrator = orchestrator
    register_handler(orchestrator)
    replanned = replan_pending_provisioning()
    orchestrator.start()
    return {"started": True, "replanned": replanned}


def _post_startup_initialization(app: FastAPI) -> None:
    """Run optional/recoverable work without holding up the HTTP listener."""
    from datetime import datetime
    with _STARTUP_LOCK:
        _STARTUP_STATE.update({"state": "running", "started_at": datetime.now().isoformat(timespec="seconds"),
                               "finished_at": None, "error": None, "tasks": {}})
    def start_legacy_workers():
        if os.environ.get("ADT_DISABLE_WORKER") == "1":
            return
        from .services import duplicate_scan_queue, monitoring_recognition_queue, ai_analysis_queue, maintenance_service, monitoring_dashboard
        callbacks = [
            ("batch_worker", batch_worker.start), ("source_monitor", source_monitor.start),
            ("maintenance_worker", maintenance_service.start_worker),
            ("ai_analysis_queue", ai_analysis_queue.start_worker),
            ("duplicate_scan_queue", duplicate_scan_queue.start_worker),
            ("monitoring_recognition_queue", monitoring_recognition_queue.start_worker),
            ("monitoring_dashboard", monitoring_dashboard.start_worker),
        ]
        for name, callback in callbacks:
            if getattr(app.state, "shutdown_requested", False):
                break
            try:
                _set_startup_task(name, "running")
                setattr(app.state, name, callback())
                _set_startup_task(name, "ready")
            except Exception as exc:
                _set_startup_task(name, "degraded", exc)
                log.exception("Worker %s gagal; worker lain tetap dijalankan", name)
    # All expensive/recoverable work runs after the HTTP listener is bound.
    # Each step is isolated: one degraded subsystem cannot block other modules.
    tasks = [
        ("runtime_limits", _apply_startup_runtime_limits),
        ("persistent_node_registry", _initialize_node_registry),
        ("uaip_catalogs", _initialize_uaip_catalogs),
        ("legacy_history_policy", _apply_legacy_history_policy),
        ("cloud_source_recovery", _recover_cloud_source_jobs),
        ("project_name_normalization", _normalize_project_names),
        ("video_name_normalization", _normalize_video_names),
        ("interrupted_job_recovery", lambda: _recover_interrupted_jobs(app)),
        ("resume_shot_quality_training", routes_training.resume_interrupted_shot_quality_training),
        ("compiler_store_recovery", _initialize_compiler_store),
        ("multipc_heartbeat", _start_multipc_heartbeat),
        ("sqlite_maintenance", _start_database_maintenance),
        ("telegram_outbox", _start_telegram_outbox),
        ("network_guard", _start_network_guard),
        ("strategy_postgres", _start_strategy_postgres),
        ("daily_monitoring_scheduler", _start_daily_monitoring_scheduler),
        ("hourly_reporting", _start_hourly_reporting_scheduler),
        ("monitoring_ui_auto_refresh", _start_monitoring_ui_auto_refresh),
        ("ollama_local_discovery", lambda: _start_ollama_discovery(app)),
        ("uaip_orchestrator", lambda: _start_uaip_orchestrator(app)),
        ("uaip_background_provisioning", lambda: _schedule_uaip_provisioning(app)),
        # Warm the one-time FFmpeg/GPU/CPU probe away from request handlers.
        ("hardware_probe", lambda: hardware_service.detect(force=True)),
        ("legacy_workers", start_legacy_workers),
        ("trimmer_queue_snapshot_refresher", lambda: __import__(
            "app.services.trimmer_operations", fromlist=["start_queue_status_refresher"]
        ).start_queue_status_refresher(interval_seconds=30)),
        ("downloader_history", lambda: _restore_downloader(app)),
        ("media_library_reconcile", _reconcile_media_library),
        ("resume_exports", export_service.resume_pending_exports),
        ("export_queue_reconciler", export_service.start_export_reconciler),
        ("resume_compiler_renders", lambda: __import__("app.compiler.render", fromlist=["resume_pending_renders"]).resume_pending_renders()),
        ("hourly_compiler_production", lambda: __import__("app.services.hourly_production", fromlist=["start"]).start()),
        ("rolling_compilation_scheduler", lambda: __import__("app.services.rolling_compilation", fromlist=["start"]).start()),
        ("resume_editorial_renders", _resume_editorial_renders),
    ]
    for name, callback in tasks:
        if getattr(app.state, "shutdown_requested", False):
            break
        _set_startup_task(name, "running")
        try:
            callback()
            _set_startup_task(name, "ready")
        except Exception as exc:
            _set_startup_task(name, "degraded", exc)
            log.exception("Tugas startup %s ditunda/gagal; API tetap berjalan", name)
    with _STARTUP_LOCK:
        _STARTUP_STATE["state"] = "degraded" if any(
            item["state"] == "degraded" for item in _STARTUP_STATE["tasks"].values()
        ) else "ready"
        _STARTUP_STATE["finished_at"] = datetime.now().isoformat(timespec="seconds")
    log.info("Inisialisasi latar belakang selesai: %s", _STARTUP_STATE["state"])


def _schedule_uaip_provisioning(app: FastAPI) -> None:
    """Schedule API-owned provisioning only when the standalone worker is not selected."""
    from .core.uaip import provisioning
    settings = provisioning.config()
    if str(settings.get("execution_mode") or "").casefold() == "standalone_worker":
        log.info("UAIP provisioning is owned by the standalone control-plane worker; API startup will not create a duplicate DAG.")
        return
    from .core.uaip.provisioning import ensure_provisioning_job, retire_removed_manifest_tasks
    retired = retire_removed_manifest_tasks()
    if retired:
        log.info("Retired %s persisted optional geospatial/aerial provisioning tasks.", retired)
    orchestrator = getattr(app.state, "uaip_orchestrator", None)
    try:
        from .core.uaip.provisioning import start_resource_supervisor
        start_resource_supervisor(orchestrator)
    except Exception as exc:
        log.warning("UAIP resource supervisor tidak dapat dimulai: %s", exc)
    job = ensure_provisioning_job(orchestrator, check_ready=False)
    if job:
        log.info("UAIP provisioning workflow %s scheduled/reused (%s).", job.get("job_id"), job.get("status"))
    else:
        log.info("UAIP provisioning: seluruh komponen siap, diblokir kebijakan, atau dinonaktifkan.")


def _start_transport_detector() -> None:
    from .services import ai_service
    ai_service.start_detector_bootstrap()


def _launch_ollama_auto_bootstrap() -> None:
    """Launch idempotent local Ollama + Moondream installation without blocking API."""
    if os.environ.get("DVP_DISABLE_OLLAMA_AUTO_BOOTSTRAP", "0") == "1":
        log.info("Ollama auto-bootstrap dinonaktifkan melalui DVP_DISABLE_OLLAMA_AUTO_BOOTSTRAP.")
        return
    script = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "bootstrap_uaip.py"
    if not script.is_file():
        log.warning("UAIP bootstrap script tidak ditemukan: %s", script)
        return
    import subprocess, sys
    log_path = paths.logs / "ollama-bootstrap.log"
    with log_path.open("a", encoding="utf-8") as stream:
        proc = subprocess.Popen([sys.executable, str(script)], cwd=str(script.parents[2]),
                                stdout=stream, stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    log.info("UAIP Ollama bootstrap diluncurkan di background (PID %s).", proc.pid)


def _start_optional_pretrained_models() -> None:
    """Provision advisory Torch suites only after an explicit operator opt-in.

    These optional models are not required by the ONNX detector pipeline and
    must not compete with video analysis for RAM during ordinary 24/7 startup.
    """
    if os.environ.get("DVP_ENABLE_OPTIONAL_NEURAL_BOOTSTRAP", "0") != "1":
        log.info("Optional Torch/MobileNet/S3D provisioning skipped; enable only by explicit operator request.")
        return
    if os.environ.get("DVP_DISABLE_OPTIONAL_NEURAL", "0") == "1":
        log.info("Optional Torch/MobileNet/S3D provisioning disabled by DVP_DISABLE_OPTIONAL_NEURAL.")
        return
    from .services import pretrained_visual_suite, video_temporal_suite
    pretrained_visual_suite.start_auto_install()
    video_temporal_suite.start_auto_install()


def _reconcile_media_library() -> None:
    """Schedule bounded media reconciliation; never hold startup behind a full library scan."""
    from .services import media_library_service
    state = media_library_service.start_reconciliation_worker(downloader_module.jobs, batch_size=50)
    log.info("Media Library reconciliation dijalankan di background: %s", state.get("state"))


def _restore_downloader(app: FastAPI) -> None:
    downloader_module.startup()
    if os.environ.get("ADT_DISABLE_WORKER") != "1" and not app.state.shutdown_requested:
        app.state.event_loop.call_soon_threadsafe(
            lambda: downloader_module.jobs.start_retry_supervisor(interval_seconds=15))
        app.state.event_loop.call_soon_threadsafe(downloader_module.jobs.resume_pending)


def _resume_editorial_renders() -> None:
    from .services import editorial_pipeline
    editorial_pipeline.resume_automatic_renders()
    editorial_pipeline.start_reconciler()


@asynccontextmanager
async def _owned_lifespan(app: FastAPI):
    import asyncio
    app.state.event_loop = asyncio.get_running_loop()
    app.state.shutdown_requested = False
    # A durable operator Pause survives restart; a previous STOP is cleared only
    # after the official START path has removed stop.request.
    try:
        from .services import process_control
        process_control.reconcile_startup()
    except Exception as exc:
        log.warning("System process-control state belum dapat direkonsiliasi: %s", exc)
    from .core.power_awake import guard as system_awake_guard
    app.state.system_awake_guard = system_awake_guard
    # Keep Windows awake during schema bootstrap and unattended initialization;
    # display-off and session lock remain allowed.
    system_awake_guard.start()
    rec = bootstrap()
    app.state.recovered = rec
    if rec.get("storage_integrity_error"):
        app.state.storage_integrity_blocked = True
        app.state.storage_integrity_error = str(rec.get("storage_integrity_error"))
        # Keep the local diagnostics/recovery API and Windows power guard alive,
        # but do not start workers or touch SQLite. The database is never
        # recreated implicitly while the operator restores the persistent store.
        log.critical("API recovery-only mode: database access is blocked until storage is restored.")
        yield
        app.state.shutdown_requested = True
        try: system_awake_guard.stop()
        except Exception: pass
        return
    app.state.storage_integrity_blocked = False
    from .services import multipc
    # Cluster identity/ownership remains a synchronous safety boundary. The
    # heartbeat worker itself is started by the post-listener initializer.
    multipc.activate()
    # Schema is ready; catalog/recovery/worker work now runs on a daemon
    # initializer after this lifespan yields, so Uvicorn can bind immediately.
    import threading
    app.state.post_startup_thread = threading.Thread(
        target=_post_startup_initialization, args=(app,),
        name="dvp-post-startup", daemon=True)
    app.state.post_startup_thread.start()
    log.info("%s %s siap menerima koneksi HTTP. Data: %s", APP_NAME, APP_VERSION, paths.data)
    yield
    app.state.shutdown_requested = True
    try:
        await downloader_module.jobs.stop_retry_supervisor()
    except Exception:
        log.exception("Gagal menghentikan downloader retry supervisor")
    try: app.state.system_awake_guard.stop()
    except Exception: pass
    try:
        from .services import daily_monitoring, monitoring_ui_snapshot, trimmer_operations
        daily_monitoring.stop_scheduler()
        monitoring_ui_snapshot.stop_worker(wait=True)
        trimmer_operations.stop_queue_status_refresher(wait=True)
    except Exception:
        log.exception("Gagal menghentikan daily monitoring/snapshot refresh workers")
    try:
        from .services import network_guard
        network_guard.stop(wait=True)
    except Exception:
        log.exception("Gagal menghentikan network guard")
    try:
        from .services import telegram_alerts
        telegram_alerts.stop_worker(wait=True)
    except Exception:
        log.exception("Gagal menghentikan Telegram outbox worker")
    try:
        from .database import maintenance as database_maintenance
        database_maintenance.stop_worker(wait=True)
    except Exception:
        log.exception("Gagal menghentikan SQLite maintenance worker")
    try:
        from .services import export_service
        export_service.stop_export_reconciler()
    except Exception:
        log.exception("Gagal menghentikan export reconciler secara bersih")
    from .services import hourly_production
    hourly_production.stop()
    try:
        from .services import reporting_service
        reporting_service.stop_hourly_scheduler()
    except Exception:
        log.exception("Gagal menghentikan hourly reporting scheduler")
    from .services import editorial_pipeline
    editorial_pipeline.stop_reconciler()
    try:
        from .services import strategy_postgres, multipc
        strategy_postgres.stop()
        multipc.stop()
    except Exception:
        log.exception("Gagal menghentikan strategy/PostgreSQL atau Multi-PC heartbeat")
    from .core.uaip.admission import begin_shutdown
    from .core.uaip import download_admission
    begin_shutdown()
    download_admission.begin_shutdown()
    try:
        from .core.uaip.provisioning import stop_resource_supervisor
        stop_resource_supervisor()
    except Exception:
        pass
    try:
        from .core.uaip.orchestrator import get_orchestrator
        get_orchestrator().stop()
    except Exception:
        pass
    batch_worker.stop(wait=False)
    source_monitor.stop(wait=False)
    try:
        from .services import duplicate_scan_queue, monitoring_recognition_queue, ai_analysis_queue, maintenance_service, monitoring_dashboard
        monitoring_dashboard.stop_worker()
        maintenance_service.stop_worker(wait=False)
        ai_analysis_queue.stop_worker(wait=False)
        duplicate_scan_queue.stop_worker(wait=False)
        monitoring_recognition_queue.stop_worker(wait=False)
    except Exception:
        pass
    # Flush as much committed WAL state as possible after owned workers have
    # received their stop signals. PASSIVE never blocks active readers/writers.
    try:
        from .database import db as operational_db
        checkpoint_result = operational_db.checkpoint("PASSIVE")
        log.info("SQLite shutdown checkpoint: %s", checkpoint_result)
        operational_db.close_thread_conn()
    except Exception:
        log.exception("SQLite shutdown checkpoint ditunda; WAL tetap dipertahankan")


@asynccontextmanager
async def lifespan(app: FastAPI):
    from .core.instance_lock import backend_instance_lock
    with backend_instance_lock(paths.data):
        async with _owned_lifespan(app):
            yield


app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan)

@app.get("/api/live", include_in_schema=False)
async def liveness():
    # No DB, model, worker locks or thread-pool admission: a busy AI queue must
    # not look like a hung ASGI event loop. Include the loaded admission module
    # identity so a launcher cannot silently reuse an old in-memory backend.
    hw = getattr(hardware_service, "_cache", None) or {}
    return {"status": "ok", "app": APP_NAME, "version": APP_VERSION,
            "installation_id": APP_INSTALLATION_ID,
            "frontend_source_fingerprint": APP_FRONTEND_SOURCE_FINGERPRINT,
            "recovery_revision": RECOVERY_REVISION,
            "release_label": RELEASE_LABEL,
            "build_identity": BUILD_IDENTITY,
            "package_root": str(Path(__file__).resolve().parents[2]),
            "process_id": os.getpid(),
            "mode": hw.get("mode", "initializing"),
            "ffmpeg": hw.get("ffmpeg_available"),
            "ffprobe": hw.get("ffprobe_available"),
            "admission_runtime": admission_runtime_identity()}

app.state.downloader = downloader_module
# Compress large JSON responses (traffic reports, timelines, queue snapshots).
# This reduces local transfer/parse time without changing the response schema.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:8000", "http://127.0.0.1:8000"],
    # UXP panels have an app-specific uxp:// origin. Server stays bound to loopback.
    allow_origin_regex=r"^(uxp://.*|http://(localhost|127\.0\.0\.1)(:\d+)?)$",
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.exception_handler(NotFound)
async def _nf(_: Request, exc: NotFound):
    return JSONResponse({"detail": str(exc)}, status_code=404)


@app.exception_handler(ValidationError)
async def _ve(_: Request, exc: ValidationError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(export_service.ExportError)
async def _ee(_: Request, exc: Exception):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(ValueError)
async def _vae(_: Request, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


app.include_router(downloader_module.router)      # harus sebelum router Trimmer (/api/...)
app.include_router(routes_integration.router)
app.include_router(routes_adobe.router)
app.include_router(routes_sources.router)
app.include_router(routes_training.router)
app.include_router(routes_ai_connectors.router)
app.include_router(routes_enhancement.router)
app.include_router(routes_system.router)
app.include_router(routes_intelligence.router)
app.include_router(routes_ai_analysis.router)
app.include_router(routes_editorial.router)
app.include_router(routes_storage.router)
app.include_router(compiler_router.router)      # Drone Video Compiler (/api/compiler/...)
app.include_router(routes_core.router)
app.include_router(routes_batch.router)
app.include_router(routes_final.router)
app.include_router(routes_uaip.router)
app.include_router(routes_dataset_manager.router)
app.include_router(routes_social.router)
from .api import routes_uaip_operations
app.include_router(routes_uaip_operations.router)
from .api import routes_multipc
app.include_router(routes_multipc.router)
from .api import routes_strategy
app.include_router(routes_strategy.router)
from .api import routes_reporting
app.include_router(routes_reporting.router)

@app.get("/strategy/", include_in_schema=False, dependencies=[Depends(routes_strategy.local_only)])
def strategy_page():
    # Compatibility bookmark: PostgreSQL is now a source connector, not a separate workspace.
    return RedirectResponse(url="/sources/?tab=strategy", status_code=307)

@app.get("/multi-pc/", include_in_schema=False, dependencies=[Depends(routes_multipc.local_only)])
def multipc_page():
    # Compatibility bookmark: SQLite multi-PC controls now live in Operations.
    return RedirectResponse(url="/trimmer/#/operations", status_code=307)


# ---------------------------------------------------------------- frontend assets
class CacheableFrontendStaticFiles(StaticFiles):
    """Cache fingerprinted frontend assets across full-page module navigation."""
    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        filename = Path(full_path).name
        if re.search(r"-[A-Za-z0-9_-]{8,}\.(?:js|mjs|css|woff2|woff|ttf|svg|png|webp|avif)$", filename, re.IGNORECASE):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response


class DynamicFrontendAssets(CacheableFrontendStaticFiles):
    """Resolve /assets against the current build on every request.

    The launcher intentionally starts FastAPI before its background npm/Vite
    repair. A StaticFiles mount bound to whichever directory existed at import
    time becomes stale after frontend/dist is created. That produced the exact
    failure mode where / returned built HTML but every hashed /assets/*.js/css
    request returned 404. Keep the mount stable, but resolve the file against
    dist first and the source public assets second for each request.
    """

    def __init__(self) -> None:
        # A real directory always exists in the distributable project. lookup_path
        # below performs the actual dynamic lookup and does not rely on this root.
        super().__init__(directory=str(PUBLIC_ASSETS), check_dir=True)

    def lookup_path(self, path: str):
        relative = Path(path)
        if relative.is_absolute():
            return "", None
        roots = (FRONTEND_DIST / "assets", PUBLIC_ASSETS)
        for raw_root in roots:
            try:
                root = raw_root.resolve()
                candidate = (root / relative).resolve()
                candidate.relative_to(root)
                if candidate.is_file():
                    return str(candidate), candidate.stat()
            except (OSError, ValueError):
                continue
        return "", None


# Keep canonical fonts/branding reachable even if an interrupted or older Vite
# build contains an /assets directory but missed one of the public asset groups.
# These mounts are intentionally retained for compatibility with existing pages.
for public_group in ("fonts", "branding"):
    public_group_path = PUBLIC_ASSETS / public_group
    if public_group_path.is_dir():
        app.mount(f"/assets/{public_group}", CacheableFrontendStaticFiles(directory=str(public_group_path)), name=f"public-{public_group}")
# IMPORTANT: do not bind this mount to dist/assets at import time. The launcher
# builds Vite after FastAPI has started, so the directory can appear later.
if PUBLIC_ASSETS.is_dir():
    app.mount("/assets", DynamicFrontendAssets(), name="assets")


# Aset dan halaman Manajemen Sumber disajikan langsung dari file statis sederhana;
# dashboard ini tidak bergantung pada bundel React/Vite.
if SOURCES_STATIC.is_dir():
    app.mount("/sources-static", StaticFiles(directory=str(SOURCES_STATIC)), name="sources-static")

# Halaman HTML tidak boleh di-cache browser: setelah build ulang, nama file aset (hash) berubah.
_NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}


def _frontend_bundle_ready() -> bool:
    """Only serve a bundle built from the exact frontend source in this folder."""
    return frontend_bundle_is_current(FRONTEND_ROOT, FRONTEND_DIST, APP_VERSION)


@app.get("/api/system/frontend-status", include_in_schema=False)
def frontend_status():
    storage_error = getattr(app.state, "storage_integrity_error", None)
    ready = _frontend_bundle_ready() and not bool(storage_error)
    repair = {"state": "storage_integrity_blocked" if storage_error else ("ready" if ready else "queued"),
              "message": (f"Database persisten perlu dipulihkan: {storage_error}" if storage_error else
                          ("Dashboard penuh siap digunakan." if ready else "Frontend belum memiliki bundle yang cocok dengan source saat ini.")),
              "attempt": 0, "max_attempts": 1}
    raw_state_path = os.environ.get("DVP_FRONTEND_REPAIR_STATE")
    if raw_state_path:
        try:
            candidate = Path(raw_state_path)
            if candidate.is_file():
                payload = json.loads(candidate.read_text(encoding="utf-8"))
                if (isinstance(payload, dict)
                        and str(payload.get("release_version") or "") == APP_VERSION
                        and str(payload.get("installation_id") or "") == APP_INSTALLATION_ID
                        and str(payload.get("source_fingerprint") or "") == APP_FRONTEND_SOURCE_FINGERPRINT):
                    repair.update({key: payload[key] for key in (
                        "state", "message", "attempt", "max_attempts", "release_version",
                        "installation_id", "source_fingerprint", "updated_at",
                        "diagnostic", "log_path", "command", "exit_code", "reason_code"
                    ) if key in payload})
        except (OSError, ValueError, TypeError):
            pass
    if storage_error:
        repair["state"] = "storage_integrity_blocked"
        repair["message"] = f"Database persisten perlu dipulihkan: {storage_error}"
    elif ready:
        repair["state"] = "ready"
        repair["message"] = "Dashboard penuh siap digunakan."
    return {"ready": bool(ready), "version": APP_VERSION,
            "source_fingerprint": APP_FRONTEND_SOURCE_FINGERPRINT,
            "build_fingerprint": (json.loads((FRONTEND_DIST / "frontend-build-manifest.json").read_text(encoding="utf-8")).get("source_fingerprint")
                                  if ready else None),
            "modules": ["dashboard", "downloader", "analysis", "trimmer", "compiler"] if ready else [],
            "repair": repair}


@app.get("/sources", include_in_schema=False)
def sources_redirect():
    return RedirectResponse("/sources/")


@app.get("/sources/", include_in_schema=False)
def sources_page():
    page = FRONTEND_ROOT / "sources" / "index.html"
    if not page.is_file():
        return JSONResponse({"detail": "Halaman Manajemen Sumber tidak ditemukan."}, status_code=404)
    return FileResponse(str(page), headers=_NO_CACHE)



@app.get("/{full_path:path}", include_in_schema=False)
def spa(full_path: str):
    if getattr(app.state, "storage_integrity_blocked", False) and FRONTEND_RECOVERY.is_file():
        return FileResponse(str(FRONTEND_RECOVERY), headers=_NO_CACHE)
    if full_path == "favicon.svg":
        built_favicon = FRONTEND_DIST / "favicon.svg"
        favicon = built_favicon if built_favicon.is_file() else PUBLIC_FAVICON
        if favicon.is_file():
            return FileResponse(str(favicon), media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})
        return JSONResponse({"detail": "Favicon lokal tidak ditemukan."}, status_code=404)
    if full_path.startswith("api/"):
        return JSONResponse({"detail": "Endpoint tidak ditemukan"}, status_code=404)
    # Never serve a partial dist/index.html: a previous interrupted build could
    # otherwise produce a blank browser page even though a recovery UI exists.
    if _frontend_bundle_ready():
        root = FRONTEND_DIST.resolve()
        candidate = (FRONTEND_DIST / full_path).resolve()
        if full_path and candidate.is_relative_to(root):
            if candidate.is_file():
                return FileResponse(str(candidate), headers=_NO_CACHE if candidate.suffix == ".html" else None)
            # halaman modul: /downloader/ dan /trimmer/ (build multi-halaman Vite)
            if (candidate / "index.html").is_file():
                if not full_path.endswith("/"):
                    return RedirectResponse(f"/{full_path}/")
                return FileResponse(str(candidate / "index.html"), headers=_NO_CACHE)
            first = full_path.split("/", 1)[0]
            if (root / first / "index.html").is_file():
                return FileResponse(str(root / first / "index.html"), headers=_NO_CACHE)
        index = FRONTEND_DIST / "index.html"
        return FileResponse(str(index), headers=_NO_CACHE)
    # The backend remains reachable if the production bundle cannot be built.
    # The local recovery page reports the actual compiler/install diagnosis; it
    # is deliberately not presented as the current React dashboard.
    if FRONTEND_RECOVERY.is_file():
        return FileResponse(str(FRONTEND_RECOVERY), headers=_NO_CACHE)
    return JSONResponse({"detail": "Frontend bundle belum tersedia dan halaman pemulihan tidak ditemukan."},
                        status_code=503)


def main():
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ADT_PORT", "8000")))
    ap.add_argument("--init-db", action="store_true", help="Siapkan database dan direktori lalu keluar")
    args = ap.parse_args()
    if args.init_db:
        from .core.instance_lock import backend_instance_lock
        with backend_instance_lock(paths.data):
            result = bootstrap()
        if result.get("storage_integrity_error"):
            raise SystemExit(78)
        print(f"Database siap: {paths.database}")
        return
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
