"""Portable tests and Windows source contracts; Windows execution is separate."""
from pathlib import Path
import asyncio
import os
import subprocess
import sys
import time
import uvicorn
from scripts.ops import run_backend, startup

ROOT = Path(__file__).resolve().parents[2]

def test_stop_marker_resolves_persistent_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv('ADT_DATA_DIR', str(tmp_path/'data'))
    assert run_backend.stop_marker() == tmp_path/'logs'/'stop.request'


def test_uvicorn_cooperative_stop(tmp_path, monkeypatch):
    marker = tmp_path/'stop.request'
    monkeypatch.setattr(run_backend, 'stop_marker', lambda: marker)
    async def tick(self, counter):
        return self.should_exit
    monkeypatch.setattr(uvicorn.Server, 'on_tick', tick)
    server = run_backend.StopAwareServer(uvicorn.Config('app.main:app'))
    assert not asyncio.run(server.on_tick(0))
    marker.touch()
    assert asyncio.run(server.on_tick(10))


def test_stop_before_backend_starts(tmp_path, monkeypatch):
    marker = tmp_path/'stop.request'; marker.touch()
    monkeypatch.setattr(run_backend, 'stop_marker', lambda: marker)
    monkeypatch.setattr(sys, 'argv', ['run_backend.py','--port','8000'])
    assert run_backend.main() == 0


def test_windows_job_start_suspended_and_no_global_kill():
    source=(ROOT/'scripts/ops/OwnedJob.cs').read_text()
    assert '0x08000004' in source and '0x2000' in source
    assert source.index('Check(AssignProcessToJobObject(job,process))') < source.index('Check(ResumeThread(pi.thread)')
    wrapper=(ROOT/'scripts/ops/run_managed.ps1').read_text()
    assert 'managed-owner.lock' in wrapper and '$job.Terminate()' in wrapper and '$job.Active' in wrapper
    assert "DVP_NO_BROWSER = '1'" in wrapper and 'Open-DvpDashboard -Url $url' in wrapper
    helper=(ROOT/'scripts/ops/browser_launch.ps1').read_text()
    assert 'Start-Process -FilePath $Url -ErrorAction Stop' in helper and 'browser-request.lock' in helper


def test_stop_requires_verification_before_runtime_lock_cleanup():
    ps=(ROOT/'scripts/ops/stop_24_7.ps1').read_text()
    stop_path = ps[ps.index("Write-DvpStopMarker 'manual_stop'"):]
    assert stop_path.index("Write-DvpStopMarker 'manual_stop'") < stop_path.index('Stop-DvpOwnedTask $backendTaskName')
    assert 'Get-DvpLockedRuntimeFiles' in ps and 'Get-DvpOwnedProcessSet' in ps
    assert 'Remove-DvpUnlockedRuntimeFiles' in ps and 'stop-verified.json' in ps
    assert 'Unregister-ScheduledTask' not in ps  # STOP disables owned tasks; menu 9 refreshes registrations
    assert 'taskkill.exe' in ps.lower() and '/T /F' in ps
    assert 'taskkill /IM' not in ps and 'Stop-Process -Name' not in ps
    assert 'exit 2' in ps


def test_menu_and_restart_contract():
    menu=(ROOT/'start.bat').read_text()
    assert 'stop.bat' in menu and 'PREPARE_REMOVE.bat' not in menu
    assert 'start.bat" /install-24-7' in menu
    assert 'install-24-7' in menu and "Read-Host 'Pilih menu" in menu and 'choice /C' not in menu
    install=(ROOT/'scripts/ops/install_24_7.ps1').read_text()
    assert 'Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force' in install and 'stop.request' in install
    assert 'launch_application.ps1' in (ROOT/'start.bat').read_text() and 'run_managed.ps1' in (ROOT/'scripts/ops/install_24_7.ps1').read_text()
    cleanup=(ROOT/'scripts/ops/CLEANUP_PERMANENT.bat').read_text()
    assert cleanup.index('start.bat" /stop') < cleanup.index('cleanup_permanent.py')


def test_zero_capacity_really_defers_and_releases(monkeypatch):
    import threading
    from app.core.uaip import admission
    limit=[0]; admitted=threading.Event(); finished=threading.Event()
    monkeypatch.setattr(admission, 'capacity', lambda: limit[0])
    def worker():
        with admission.slot(): admitted.set()
        finished.set()
    thread=threading.Thread(target=worker, daemon=True);thread.start()
    try:
        assert not admitted.wait(.1)
        limit[0]=1
        with admission._cv: admission._cv.notify_all()
        assert finished.wait(2)
        assert admission._active==0
    finally:
        limit[0]=1
        with admission._cv: admission._cv.notify_all()
        thread.join(2)


def test_waiting_admission_honors_stop(monkeypatch):
    import threading
    import pytest
    from app.core.uaip import admission
    stop=threading.Event();stop.set()
    monkeypatch.setattr(admission,'capacity',lambda:0)
    with pytest.raises(admission.AdmissionStopped):
        with admission.slot(stop_event=stop): pytest.fail('admitted during stop')


def test_bounded_startup_log_tail(tmp_path):
    p=tmp_path/'log';p.write_bytes(b'x'*200000+b'\nlast diagnostic\n')
    launcher=startup.Launcher({},p)
    launcher._capture_command_output(0,'test',['test'],1)
    assert launcher.last_command_output.endswith('last diagnostic')
    assert len(launcher.last_command_output)<=16000
