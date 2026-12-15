from pathlib import Path


def test_onnx_session_cache_defaults_to_one_resident_model_on_low_memory_cpu():
    source = (Path(__file__).resolve().parents[1] / "app/services/onnx_session_pool.py").read_text(encoding="utf-8")
    assert 'DVP_ONNX_SESSION_CACHE_SIZE", "1"' in source
    assert "_MAX_SESSIONS = 1" in source
    assert "min(4," in source


def test_start_bat_is_the_only_operator_launcher_and_does_not_spawn_cmd_loops():
    root = Path(__file__).resolve().parents[2]
    start = (root / "start.bat").read_text(encoding="utf-8").casefold()
    assert "launch_application.ps1" in start
    assert "-waitseconds 600" in start
    assert "request_start.ps1" not in start
    assert "wscript" not in start and "cscript" not in start and ".vbs" not in start
    assert "cmd.exe /c" not in start and "start /b" not in start


def test_supervisor_uses_passwordless_logon_and_event_driven_resume_recovery():
    root = Path(__file__).resolve().parents[2]
    scheduler = (root / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "<LogonTrigger>" in scheduler and "<LogonType>InteractiveToken</LogonType>" in scheduler
    assert "<LogonTrigger>" in scheduler and "<LogonType>InteractiveToken</LogonType>" in scheduler
    assert "<Count>255</Count>" in scheduler and "<Interval>PT1M</Interval>" in scheduler
    assert "New-TimeSpan -Minutes 5" not in scheduler
    assert "-RepetitionInterval" not in scheduler
    assert "DVP-UAIP-Wake-Recovery" in scheduler
    assert "<TimeTrigger>" not in scheduler and "<Interval>PT5M</Interval>" not in scheduler
    assert "<WakeToRun>false</WakeToRun>" in scheduler
    assert "run_backend_managed.ps1" in scheduler and "run_managed.ps1" in scheduler and "-DashboardOnly" in scheduler


def test_monitoring_pages_refresh_on_a_bounded_cadence_and_on_foreground_restore():
    root = Path(__file__).resolve().parents[2]
    hourly = (root / "frontend/src/shared/HourlyCoverageTable.jsx").read_text(encoding="utf-8")
    daily = (root / "frontend/src/shared/DailyMonitoring.jsx").read_text(encoding="utf-8")
    assert "AUTO_REFRESH_MS = 60_000" in hourly
    assert "Auto-refresh 60 detik" in hourly
    assert "window.setInterval(() => { void refresh(); }, 15000)" in hourly
    assert "visibilitychange" in hourly and "window.addEventListener('focus', onRestore)" in hourly
    assert "delay=(status==='warming'||summaryStatus==='warming')?15000" in daily
    assert "?30000" in daily and "?15000" in daily and "window.setTimeout" in daily
    assert "window.addEventListener('focus',onRestore)" in daily
    assert "window.clearTimeout(timer)" in daily


def test_optional_torch_suites_are_not_silent_startup_tasks_and_require_headroom():
    root = Path(__file__).resolve().parents[2]
    main = (root / "backend/app/main.py").read_text(encoding="utf-8")
    block = main[main.index("def _start_optional_pretrained_models"):main.index("def _reconcile_media_library")]
    assert 'DVP_ENABLE_OPTIONAL_NEURAL_BOOTSTRAP", "0"' in block
    assert main.count("_start_optional_pretrained_models(") == 1
    visual = (root / "backend/app/services/pretrained_visual_suite.py").read_text(encoding="utf-8")
    assert "def _optional_runtime_admission()" in visual
    assert "free_ram < 3.5" in visual and "cpu_load >= 75" in visual and "free_disk < 8.0" in visual
    temporal = (root / "backend/app/services/video_temporal_suite.py").read_text(encoding="utf-8")
    assert "available_gb < 6.5 or cpu_load >= 70" in temporal


def test_training_exits_cleanly_when_optional_torch_admission_is_deferred():
    root = Path(__file__).resolve().parents[2]
    source = (root / "backend/app/api/routes_training.py").read_text(encoding="utf-8")
    assert 'requested_runtime.get("state") == "deferred_resource"' in source
    assert 'if state == "deferred_resource":' in source
    assert '"status": "deferred_resource"' in source
