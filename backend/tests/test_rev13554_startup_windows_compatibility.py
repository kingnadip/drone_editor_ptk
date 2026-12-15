from pathlib import Path


def test_task_scheduler_action_inspection_is_windows_powershell_51_safe():
    root = Path(__file__).resolve().parents[2]
    ops = root / "scripts" / "ops"
    helper = (ops / "task_action_helpers.ps1").read_text(encoding="utf-8-sig")
    assert "function Get-DvpTaskActionSummary" in helper
    assert "FirstArguments" in helper and "InspectionError" not in helper
    install = (ops / "install_24_7.ps1").read_text(encoding="utf-8-sig")
    stop = (ops / "stop_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "Get-TaskActionInfo" in install
    assert "task_action_helpers.ps1" in stop
    install = (ops / "install_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "String]::IsNullOrWhiteSpace([string]$wakeArgs[0])" not in install
    assert "$existing.Actions[0]" not in install


def test_explicit_start_opens_dashboard_after_live_identity_probe():
    root = Path(__file__).resolve().parents[2]
    ops = root / "scripts" / "ops"
    request = (ops / "launch_application.ps1").read_text(encoding="utf-8-sig")
    runner = (ops / "run_managed.ps1").read_text(encoding="utf-8-sig")
    assert "Open-DvpDashboard -Url $url -State $healthy" in request
    assert "operator_start_request" in request
    assert "start_managed_hidden.ps1" in request
    assert "install_24_7.ps1" not in request and "Task Scheduler bukan prasyarat START" in request
    assert "DVP_DISABLE_BROWSER" in runner
    assert "else { $env:DVP_OPEN_BROWSER = '1' }" in runner
    assert "stateFresh)" not in request


def test_start_success_message_does_not_assume_port_8000():
    root = Path(__file__).resolve().parents[2]
    start = (root / "start.bat").read_text(encoding="utf-8-sig")
    assert "http://127.0.0.1:8000/" not in start
