from pathlib import Path
import json
import os
import subprocess
import sys
import time
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from scripts.ops import startup
from app.core.instance_lock import backend_instance_lock


def test_retry_backoff_bounded():
    assert [startup.retry_delay(x) for x in (0,1,2,3,6,99)] == [5,10,20,40,300,300]


def test_supervisor_lock_blocks_second_instance_and_releases(tmp_path, monkeypatch):
    monkeypatch.setattr(startup, 'user_data_root', lambda: tmp_path/'data')
    monkeypatch.setattr(startup, 'user_log_root', lambda: tmp_path/'logs')
    with startup.supervisor_lock() as first:
        assert first
        with startup.supervisor_lock() as second:
            assert not second
    with startup.supervisor_lock() as next_owner:
        assert next_owner


def test_backend_instance_lock_exclusive(tmp_path):
    with backend_instance_lock(tmp_path):
        with pytest.raises(RuntimeError, match='already owned'):
            with backend_instance_lock(tmp_path):
                pass
    with backend_instance_lock(tmp_path):
        pass


def test_state_file_and_stop_request(tmp_path, monkeypatch):
    monkeypatch.setattr(startup,'user_data_root',lambda:tmp_path/'data')
    monkeypatch.setattr(startup,'user_log_root',lambda:tmp_path/'logs')
    launcher=startup.Launcher({},tmp_path/'logs'/'launch.log')
    startup.set_state(launcher,'retry_wait',error='example',retry_seconds=20)
    payload=json.loads((tmp_path/'logs'/'startup-state.json').read_text())
    assert payload['state']=='retry_wait' and payload['retry_seconds']==20
    assert not startup.stop_requested()
    (tmp_path/'logs'/'stop.request').write_text('stop')
    assert startup.stop_requested()


def test_real_http_health_matches_and_rejects_wrong_identity(monkeypatch):
    from app.core.release_identity import RECOVERY_REVISION
    from app.core.uaip import admission
    payload={'status':'ok','app':'Drone Video Platform','version':startup.expected_app_version(),
             'installation_id':startup.expected_installation_id(),'frontend_source_fingerprint':startup.expected_frontend_source_fingerprint(),
             'recovery_revision':RECOVERY_REVISION,
             'admission_runtime':{'helper_available':True,'module_file':str(Path(admission.__file__).resolve()),
                                  'aging_seconds':admission._background_aging_seconds()}}
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(payload).encode())
        def log_message(self,*args): pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    t=threading.Thread(target=server.serve_forever,daemon=True); t.start()
    try:
        assert startup.wait_for_health(server.server_port,timeout=3)
        payload['installation_id']='another'
        assert not startup.wait_for_health(server.server_port,timeout=3)
    finally:
        server.shutdown();server.server_close();t.join()


def test_process_exit_detected_immediately():
    p=subprocess.Popen([sys.executable,'-c','raise SystemExit(7)'])
    p.wait(timeout=15)
    started=time.monotonic()
    assert not startup.wait_for_health(8000,timeout=180,process=p)
    assert time.monotonic()-started<5


def test_preflight_failure_retries_then_stops(tmp_path,monkeypatch):
    monkeypatch.setattr(startup,'user_data_root',lambda:tmp_path/'data')
    monkeypatch.setattr(startup,'user_log_root',lambda:tmp_path/'logs')
    monkeypatch.setattr(startup,'configure_environment',lambda:{'DVP_HOME':str(tmp_path),'DVP_LOG_DIR':str(tmp_path/'logs'),'DVP_DATA_DIR':str(tmp_path/'data'),'ADT_DATA_DIR':str(tmp_path/'data')})
    monkeypatch.setattr(startup,'existing_dvp_port',lambda:None)
    monkeypatch.setattr(startup,'conflicting_dvp_port',lambda env:None)
    calls=[]
    def fail(*args): calls.append('runtime');return None
    monkeypatch.setattr(startup,'create_or_repair_venv',fail)
    def wait(seconds):
        calls.append(seconds)
        (tmp_path/'logs'/'stop.request').write_text('stop')
    monkeypatch.setattr(startup,'wait_retry',wait)
    monkeypatch.setattr(sys,'argv',['startup.py'])
    assert startup.main()==0
    assert calls==['runtime',10]


def test_backend_crash_restarts_without_reinstall(tmp_path,monkeypatch):
    monkeypatch.setattr(startup,'user_data_root',lambda:tmp_path/'data')
    monkeypatch.setattr(startup,'user_log_root',lambda:tmp_path/'logs')
    monkeypatch.setattr(startup,'configure_environment',lambda:{'DVP_HOME':str(tmp_path),'DVP_LOG_DIR':str(tmp_path/'logs'),'DVP_DATA_DIR':str(tmp_path/'data'),'ADT_DATA_DIR':str(tmp_path/'data')})
    monkeypatch.setattr(startup,'existing_dvp_port',lambda:None)
    monkeypatch.setattr(startup,'conflicting_dvp_port',lambda env:None)
    calls=[]
    monkeypatch.setattr(startup,'create_or_repair_venv',lambda *a:calls.append('runtime') or Path(sys.executable))
    monkeypatch.setattr(startup,'prepare_data',lambda *a:True)
    monkeypatch.setattr(startup,'repair_frontend',lambda *a,**k:True)
    monkeypatch.setattr(startup,'verify_admission_source_runtime',lambda *a:True)
    monkeypatch.setattr(startup,'choose_port',lambda *a:8000)
    def run(*args):
        calls.append('backend')
        if calls.count('backend') == 1: return 130  # exit code alone is not user intent
        (tmp_path/'logs'/'stop.request').write_text('USER_STOP')
        return 130
    monkeypatch.setattr(startup,'run_server',run)
    monkeypatch.setattr(startup,'wait_retry',lambda seconds:calls.append(seconds))
    monkeypatch.setattr(sys,'argv',['startup.py'])
    assert startup.main()==130
    assert calls==['runtime','backend',10,'backend']


def test_existing_library_not_rescanned(tmp_path,monkeypatch):
    data=tmp_path/'data'; (data/'database').mkdir(parents=True)
    (data/'database'/'ai_drone_trimmer.db').touch()
    (data/'.dvp-storage-migration-v1.json').write_text('{"version":1}',encoding='utf-8')
    launcher=startup.Launcher({},tmp_path/'logs'/'launch.log')
    monkeypatch.setattr(launcher,'run',lambda *a,**k:pytest.fail('legacy migration repeated'))
    assert startup.prepare_data(launcher,Path(sys.executable),{'ADT_DATA_DIR':str(data)})


def test_optional_setup_started_once_and_does_not_repair_frontend_after_launch(tmp_path,monkeypatch):
    launcher=startup.Launcher({},tmp_path/'logs'/'launch.log')
    calls=[];done=threading.Event()
    monkeypatch.setattr(startup,'repair_frontend',lambda *a,**k:pytest.fail('frontend repair must finish before backend launch'))
    monkeypatch.setattr(startup,'ensure_youtube_bridge',lambda *a:calls.append('youtube') or done.set())
    monkeypatch.setattr(startup,'stop_requested',lambda:False)
    startup.start_optional_setup(launcher);startup.start_optional_setup(launcher)
    assert done.wait(2) and calls==['youtube']


def test_windows_launcher_contract():
    root=Path(__file__).resolve().parents[2]
    bat=(root/'start.bat').read_text()
    ps=(root/'scripts/ops/install_24_7.ps1').read_text()
    direct=(root/'scripts/ops/launch_application.ps1').read_text(encoding='utf-8-sig')
    assert 'launch_application.ps1' in bat and 'Start-Process' in direct and 'start_managed_hidden.ps1' in direct
    assert 'run_managed.ps1' in (root/'scripts/ops/start_managed_hidden.ps1').read_text(encoding='utf-8-sig')
    assert 'Task Scheduler bukan prasyarat START' in direct and 'install_24_7.ps1' not in direct
    assert 'stop.request' in ps and 'run_managed.ps1' in (root/'scripts/ops/start_managed_hidden.ps1').read_text() and '-WindowStyle Hidden' in (root/'scripts/ops/start_managed_hidden.ps1').read_text()
    assert 'IgnoreNew' in ps and 'PT1M' in ps and '<LogonTrigger>' in ps and '<LogonType>InteractiveToken</LogonType>' in ps
    assert 'Start-ScheduledTask' in ps and 'taskkill.exe' not in ps.lower() and 'Stop-Process' not in ps
    assert 'api/live' in (root/'scripts/ops/startup.py').read_text()
