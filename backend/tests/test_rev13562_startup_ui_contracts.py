from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_start_stop_batch_labels_and_pause_resume_cli_are_present():
    start = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    stop = (ROOT / "stop.bat").read_text(encoding="utf-8-sig")
    assert 'if /i "%~1"=="/stop" goto :stop' in start
    assert "\n:stop\n" in start
    assert "\n:pause_process\n" in start
    assert "\n:resume_process\n" in start
    assert "process_control_cli.ps1" in start
    assert "Pilih menu [1-9, P, R, M, 0]" in start
    assert "switch ($c)" in start
    assert 'if "%MENU_RC%"=="10" goto :menu_pause' in start
    assert 'if "%MENU_RC%"=="11" goto :menu_resume' in start
    assert "stop_24_7.ps1" in stop and "STOP_RC" in stop and "start.bat /status" in stop


def test_compiler_scrolls_instead_of_clipping_wide_workspace():
    css = (ROOT / "frontend/src/compiler/styles/compiler-workbench.css").read_text(encoding="utf-8")
    assert "overflow-first workbench guard" in css
    assert ".dvp-platform-page-frame::-webkit-scrollbar" in css
    assert ".dvc-workspace .tl-scroll" in css
    assert "min-width: 900px !important" in css
    assert "@media (max-width: 650px)" in css


def test_daily_monitoring_has_bounded_requests_and_visible_refresh_status():
    ui = (ROOT / "frontend/src/shared/DailyMonitoring.jsx").read_text(encoding="utf-8")
    assert "timeoutMs:45000" in ui
    assert "Permintaan monitoring melewati batas" in ui
    assert "setTimeout" in ui and "1500" in ui and "15000" in ui and "30000" in ui and "60000" in ui and "45000" in ui
    assert "scheduleNext(lastResult)" in ui and "AbortController" in ui
    assert "backend tetap bekerja independen" in ui
    assert 'type="date"' in ui and "Tahun kalender" not in ui and "Bulan<select" not in ui
    assert "lastRefreshedAt" in ui


def test_operations_ui_keeps_pause_resume_stop_controls():
    ui = (ROOT / "frontend/src/trimmer/pages/Operations.jsx").read_text(encoding="utf-8")
    assert "Jeda Semua Proses" in ui
    assert "Lanjutkan Semua Proses" in ui
    assert "Stop Semua Proses" in ui
    assert 'runProcessControl("pause")' in ui
    assert 'runProcessControl("resume")' in ui
    assert 'runProcessControl("stop")' in ui


def test_background_schedulers_respect_global_pause_and_stop():
    strategy = (ROOT / "backend/app/services/strategy_postgres.py").read_text(encoding="utf-8")
    daily = (ROOT / "backend/app/services/daily_monitoring.py").read_text(encoding="utf-8")
    hourly = (ROOT / "backend/app/services/hourly_production.py").read_text(encoding="utf-8")
    assert "if is_paused():" in strategy and "if is_stopping():" in strategy
    assert "if is_paused():" in daily and "if is_stopping():" in daily
    assert "if not is_paused():" in hourly and "if is_stopping():" in hourly


def test_exit_130_diagnostics_do_not_trigger_dependency_reinstall():
    startup = (ROOT / "scripts/ops/startup.py").read_text(encoding="utf-8")
    runner = (ROOT / "scripts/ops/run_backend.py").read_text(encoding="utf-8")
    assert "backend-last-exit.json" in startup
    assert "runner_interpretation" in startup and "runner_signal" in startup
    assert "if code in {70, 71}" in startup
    assert "signal_name" in runner and "backend-runner-exit.json" in runner


def test_platform_shell_does_not_poll_or_classify_the_whole_app_as_backend_offline():
    ui = (ROOT / "frontend/src/shared/PlatformShell.jsx").read_text(encoding="utf-8")
    assert 'fetch("/api/live"' not in ui
    assert "Backend offline" not in ui
    assert "Backend tidak terhubung" not in ui
    assert "Auto 5 menit" in ui


def test_compiler_editor_keeps_react_namespace_import():
    app = (ROOT / "frontend/src/compiler/App.jsx").read_text(encoding="utf-8")
    assert 'import React, { useCallback' in app


def test_storage_recovery_mode_keeps_api_diagnostics_and_blocks_sqlite_creation():
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    db = (ROOT / "backend/app/database/db.py").read_text(encoding="utf-8")
    routes = (ROOT / "backend/app/api/routes_system.py").read_text(encoding="utf-8")
    assert "storage_integrity_blocked" in main
    assert "ensure_runtime_allowed()" in db
    assert '"/storage-integrity"' in routes


def test_pause_holds_editorial_auto_render_and_media_enrichment():
    editorial = (ROOT / "backend/app/services/editorial_pipeline.py").read_text(encoding="utf-8")
    media = (ROOT / "backend/app/services/media_library_service.py").read_text(encoding="utf-8")
    assert "if is_paused() or is_stopping():" in editorial
    assert "if is_paused() or is_stopping():" in media


def test_resume_wakes_pending_media_reconciliation():
    control = (ROOT / "backend/app/services/process_control.py").read_text(encoding="utf-8")
    media = (ROOT / "backend/app/services/media_library_service.py").read_text(encoding="utf-8")
    assert "wake_reconciliation_worker" in control
    assert "start_reconciliation_worker(None, batch_size=50)" in control
    assert "_RECONCILIATION_WAKE.wait(300)" in media
    assert "NOT EXISTS (SELECT 1 FROM source_videos" in media


def test_storage_preflight_runs_before_setup_logging_can_pin_a_new_root():
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    start = main.index("def bootstrap()")
    preflight = main.index("storage_integrity.preflight", start)
    logging_setup = main.index("\n    setup_logging()", start)
    database_init = main.index("db.init_db()", start)
    assert preflight < logging_setup < database_init



def test_dronevideoplatform_menu_wrapper_keeps_startup_errors_visible():
    wrapper = (ROOT / "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat").read_text(encoding="utf-8-sig")
    assert 'if not exist "%~dp0start.bat"' in wrapper
    assert 'call "%~dp0start.bat" /menu' in wrapper
    assert 'set "DVP_MENU_RC=%ERRORLEVEL%"' in wrapper
    assert 'if not "%DVP_MENU_RC%"=="0"' in wrapper
    assert "pause" in wrapper
    assert "exit /b %DVP_MENU_RC%" in wrapper


def test_start_is_scheduler_independent_and_menu9_repairs_machine_local_tasks():
    start = (ROOT / "start.bat").read_text(encoding="utf-8-sig")
    assert 'launch_application.ps1" -WaitSeconds' in start
    assert 'install_24_7.ps1" -RepairTasksOnly' in start
    assert "Validasi/perbaikan auto-start setelah login dijalankan melalui menu 9" in start
    assert "Pilih menu [1-9, P, R, M, 0]" in start
    assert "AUTOSTART_RC" in start


def test_unclassified_managed_browser_exit_recovers_but_clean_operator_close_stays_latched():
    runner = (ROOT / "scripts/ops/run_managed.ps1").read_text(encoding="utf-8-sig")
    assert "$gracefulExit = ($null -ne $exitInfo -and [long]$exitInfo.exit_status -eq 0)" in runner
    assert "treated as system/process failure and dashboard reopen scheduled" in runner
    assert "treated as operator close and automatic reopen paused" in runner


def test_trimmer_pages_are_lazy_loaded_and_prefetched_from_navigation():
    app = (ROOT / "frontend/src/trimmer/App.jsx").read_text(encoding="utf-8")
    assert "const Dashboard = lazy(pageLoaders.dashboard)" in app
    assert "document.addEventListener('pointerdown', prefetch, true)" in app
    assert "document.addEventListener('focusin', prefetch, true)" in app
    assert "prefetchCommon" not in app and "requestIdleCallback" in app
    assert "warmKeys" in app and "code only" in app
    assert "const pageLoaders = {" in app and "document.addEventListener('pointerover', prefetch, true)" in app
    assert "Menyiapkan modul…" in app


def test_background_refresh_keeps_previous_data_without_initial_loading_spinner():
    hook = (ROOT / "frontend/src/trimmer/hooks/useApi.js").read_text(encoding="utf-8")
    assert "const initialLoad = !hasDataRef.current" in hook
    assert "else setRefreshing(true)" in hook
    assert "if (existing?.key === currentKey && !existing.controller.signal.aborted) return existing.promise" in hook
    assert "PERSISTED_CACHE_PREFIX" in hook
    assert "LOAD_CACHE_TTL_MS = AUTO_REFRESH_MS" in hook
    assert "Math.max(1_000, Number(intervalMs) || AUTO_REFRESH_MS)" in hook
    assert "void tick(true)" in hook and 'window.addEventListener("pageshow", onRestore)' in hook


def test_task_scheduler_backend_runs_unattended_and_power_guard_documents_sleep_limit():
    install = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    power = (ROOT / "backend/app/core/power_awake.py").read_text(encoding="utf-8")
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "<LogonTrigger>" in install and "<LogonType>InteractiveToken</LogonType>" in install
    assert "<LogonTrigger>" in install and "<LogonType>InteractiveToken</LogonType>" in install
    assert "<Count>255</Count>" in install and "<Interval>PT1M</Interval>" in install
    assert "<StartWhenAvailable>true</StartWhenAvailable>" in install
    assert "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>" in install
    assert "managed-owner.lock" in install
    assert "ES_SYSTEM_REQUIRED" in power and "An explicit Sleep/Hibernate" in power and "preventing automatic idle sleep" in power
    assert "There is no" in power and "periodic WakeToRun timer" in power
    live = main.split('@app.get("/api/live"', 1)[1].split('app.state.downloader', 1)[0]
    assert '"mode": hw.get("mode", "initializing")' in live
    assert '"ffmpeg": hw.get("ffmpeg_available")' in live


def test_current_core_refresh_is_responsive_and_stale_while_revalidate():
    hook = (ROOT / "frontend/src/trimmer/hooks/useApi.js").read_text(encoding="utf-8")
    dashboard = (ROOT / "frontend/src/trimmer/pages/Dashboard.jsx").read_text(encoding="utf-8")
    daily = (ROOT / "frontend/src/shared/DailyMonitoring.jsx").read_text(encoding="utf-8")
    assert "AUTO_REFRESH_MS = 30 * 1000" in hook
    assert "localStorage" in hook and "last successful projection" in hook
    assert "usePolling(reload, 30000)" in dashboard
    assert 'value={hasDashboard ? (d.projects ?? 0) : "—"}' in dashboard
    assert "timer=null" in daily and "window.setTimeout(()=>{void load();},delay)" in daily and "if(document.hidden)delay=Math.max(delay,60000)" in daily
    assert "status==='warming'" in daily and "status==='stale'" in daily
    assert 'type="date"' in daily


def test_dashboard_hardware_probe_is_non_blocking():
    routes = (ROOT / "backend/app/api/routes_core.py").read_text(encoding="utf-8")
    hardware = (ROOT / "backend/app/services/hardware_service.py").read_text(encoding="utf-8")
    assert "hardware_service.dashboard_snapshot()" in routes
    assert "dvp-dashboard-hardware-probe" in hardware
    assert "Pemeriksaan perangkat berjalan di latar belakang" in hardware
    assert "time.time() - _cache_ts < 300" in hardware
    assert "_RUNTIME_CACHE_TTL = 300.0" in hardware
    assert "age >= 300" in hardware


def test_patch21_storage_guard_discovers_other_populated_roots_without_copying_them():
    integrity = (ROOT / "backend/app/core/storage_integrity.py").read_text(encoding="utf-8")
    assert "discover_populated_alternate_databases" in integrity
    assert "discover_alternate_data_roots" in integrity
    assert "Startup dihentikan agar aplikasi tidak menampilkan workspace kosong" in integrity
    assert "Tidak ada file yang disalin atau dihapus otomatis" in integrity


def test_patch21_orphaned_direct_supervisor_is_handed_over_cooperatively():
    install = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "managed-owner.lock" in install and "backend-instance.lock" in install
    assert "Assert-DvpNoForeignBackend" in install
    assert "Backend DVP release lain masih aktif" in install
    assert "Jalankan STOP dari release tersebut" in install


def test_patch21_sqlite_full_durability_and_shutdown_checkpoint_are_enabled():
    db = (ROOT / "backend/app/database/db.py").read_text(encoding="utf-8")
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert 'PRAGMA synchronous=FULL' in db
    assert 'def checkpoint(' in db
    assert 'operational_db.checkpoint("PASSIVE")' in main


def test_managed_browser_exit_has_dotnet_fallback_when_wmi_is_denied():
    browser = (ROOT / "scripts/ops/browser_launch.ps1").read_text(encoding="utf-8-sig")
    runner = (ROOT / "scripts/ops/run_managed.ps1").read_text(encoding="utf-8-sig")
    assert "Register-DvpManagedChromeExitWatch" in browser
    assert "Register-ObjectEvent -InputObject $Process -EventName Exited" in browser
    assert "dotnet_process_exited_event" in browser
    assert "$global:DvpManagedChromeExitWatchers.Values" in browser
    assert "return @(Get-DvpManagedChromeMainProcessIds).Count" in browser
    assert ".NET Process.Exited watcher" in runner
