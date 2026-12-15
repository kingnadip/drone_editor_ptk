from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_recovery_watchdog_is_local_system_and_uses_explicit_user_log_path():
    installer = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    wake = (ROOT / "scripts/ops/wake_recovery.ps1").read_text(encoding="utf-8-sig")
    assert "<LogonType>InteractiveToken</LogonType>" in installer and "Remove-KnownStaleTask $wakeTaskName" in installer
    assert "<WakeToRun>false</WakeToRun>" in installer
    assert "<StateChange>SessionUnlock</StateChange>" in installer
    assert "Power-Troubleshooter" in installer and "EventID=1" in installer
    assert "Remove-KnownStaleTask $wakeTaskName" in installer
    assert "Remove-KnownStaleTask $wakeTaskName" in installer
    assert "Password akun Windows untuk Wake-Recovery" not in installer
    assert "function Test-DvpKnownWakePrincipal" not in installer
    assert "param([Parameter(Mandatory=$true)][string]$LogDirectory)" in wake
    assert "resolve_storage.ps1" not in wake
    assert "managed-owner.lock" in wake and "Start-ScheduledTask -TaskName $taskName" in wake


def test_backend_password_is_checked_before_replacing_existing_task():
    installer = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "function Test-DvpWindowsAccountPassword" not in installer
    assert "InteractiveToken" in installer and "-Password" not in installer
    assert "Tidak ada password/PIN Windows yang diminta atau disimpan" in installer
    assert "Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force" in installer


def test_frontend_revalidates_on_restore_and_recovers_half_open_websockets():
    hooks = (ROOT / "frontend/src/trimmer/hooks/useApi.js").read_text(encoding="utf-8")
    downloader = (ROOT / "frontend/src/downloader/App.tsx").read_text(encoding="utf-8")
    socket = (ROOT / "frontend/src/downloader/services/websocket.ts").read_text(encoding="utf-8")
    assert "AUTO_REFRESH_MS = 30 * 1000" in hooks
    assert "void reload(true);" in hooks
    assert "void tick(true)" in hooks
    assert "setBackendOnline(false)" in downloader
    assert "}, 15000);" in downloader
    assert "}, 4000);" in downloader
    assert 'document.addEventListener("visibilitychange", this.onForeground)' in socket
    assert 'window.addEventListener("online", this.onForeground)' in socket
    assert "Date.now() - this.lastPongAt > 45000" in socket
    assert 'this.ws.send("snapshot")' in socket


def test_job_and_queue_polling_cadence_is_adaptive_and_backend_dispatcher_wakes_on_completion():
    worker = (ROOT / "backend/app/workers/batch_worker.py").read_text(encoding="utf-8")
    intelligence = (ROOT / "frontend/src/trimmer/pages/Intelligence.jsx").read_text(encoding="utf-8")
    batches = (ROOT / "frontend/src/trimmer/pages/Batches.jsx").read_text(encoding="utf-8")
    assert "_dispatcher_wakeup.set()" in worker
    assert "}, 3000);" in intelligence
    assert "visualTimer = setInterval" in intelligence and "}, 15000);" in intelligence
    assert "duplicateTimer = setInterval" in intelligence and "}, 180000);" in intelligence
    assert "liveBusy ? 3000 : 15000" in batches
    assert "usePolling(queue.reload, 180000)" in batches  # expensive aggregate snapshot stays cached/slow.
