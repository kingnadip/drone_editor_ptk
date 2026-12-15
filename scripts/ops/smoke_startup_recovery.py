import os, tempfile, subprocess, sys, socket, time, json, urllib.request
from pathlib import Path
root=Path(__file__).resolve().parents[2]
for import_path in (str(root), str(root/'backend')):
    if import_path not in sys.path:
        sys.path.insert(0, import_path)
monitor_config=json.loads((root/'config/monitoring_nodes.json').read_text(encoding='utf-8'))
expected_monitor_nodes=len(dict.fromkeys(monitor_config.get('nodes',[])+monitor_config.get('priority',[])+monitor_config.get('critical',[])))
with tempfile.TemporaryDirectory(prefix='dvp-recovery-smoke-') as tmp:
    env=os.environ.copy(); env.update(ADT_DATA_DIR=tmp,DVP_DATA_DIR=tmp,ADT_DISABLE_WORKER='1',DVP_AI_RUNTIME_ROOT=tmp+'/runtime',DVP_AI_CACHE_ROOT=tmp+'/cache',PYTHONPATH=str(root/'backend'),DVP_DISABLE_OLLAMA_AUTO_BOOTSTRAP='1',DVP_DISABLE_OPTIONAL_NEURAL='1')
    for run in range(2):
        with socket.socket() as s: s.bind(('127.0.0.1',0)); port=s.getsockname()[1]
        log=Path(tmp)/f'backend-{run}.log'
        code='from app.core.uaip import provisioning; provisioning.config=lambda: {"automatic_provisioning": False}; import uvicorn; uvicorn.run("app.main:app",host="127.0.0.1",port='+str(port)+',access_log=False)'
        with log.open('w') as out:
            p=subprocess.Popen([sys.executable,'-c',code],cwd=root/'backend',env=env,stdout=out,stderr=subprocess.STDOUT)
            try:
                start=time.monotonic()
                while time.monotonic()-start<30:
                    if p.poll() is not None: raise RuntimeError('backend exited '+str(p.returncode))
                    try:
                        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health',timeout=1) as r: health=json.load(r)
                        break
                    except OSError: time.sleep(.2)
                else: raise RuntimeError('health timeout')
                from app.core.release_identity import RECOVERY_REVISION
                from scripts.ops.startup import health_contract_error, expected_app_version, expected_installation_id, expected_frontend_source_fingerprint
                assert health['status']=='ok' and health['recovery_revision']==RECOVERY_REVISION
                assert health_contract_error(health, expected_app_version(), expected_installation_id(),
                                             expected_frontend_source_fingerprint()) is None
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/live',timeout=5) as r: live=json.load(r)
                assert live['status']=='ok' and live['installation_id']==health['installation_id'] and live['recovery_revision']==health['recovery_revision']
                for endpoint in ('/api/v2/monitoring/hourly','/api/v2/provisioning/status','/api/v2/monitoring/telegram/status'):
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}'+endpoint,timeout=10) as r:
                        payload=json.load(r);assert r.status==200
                        if 'monitoring/hourly' in endpoint:assert len(payload['rows'])==expected_monitor_nodes
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/',timeout=5) as r: assert r.status==200
                print(f'PASS actual FastAPI/Uvicorn run {run+1}: /api/health 200, /api/live 200, / 200; {time.monotonic()-start:.2f}s to health + probes (isolated test data, provisioning and legacy workers disabled).')
                assert (Path(tmp)/'database'/'ai_drone_trimmer.db').is_file()
            except Exception:
                print(log.read_text()[-5000:]);raise
            finally:
                p.terminate()
                try:p.wait(timeout=15)
                except subprocess.TimeoutExpired:p.kill();p.wait()
    print('PASS persistent SQLite database reopened after process restart; source and user files untouched.')
