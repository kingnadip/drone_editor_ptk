"""Actual local HTTP + cooperative shutdown; no network provisioning or real video."""
import os, sys, tempfile, subprocess, socket, time, json, urllib.request
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
with tempfile.TemporaryDirectory(prefix='dvp-lifecycle-smoke-') as tmp:
    base=Path(tmp); data=base/'data'; marker=base/'logs'/'stop.request'; marker.parent.mkdir()
    env=os.environ.copy(); env.update(ADT_DATA_DIR=str(data),DVP_DATA_DIR=str(data),ADT_DISABLE_WORKER='1',DVP_AI_RUNTIME_ROOT=str(base/'runtime'),DVP_AI_CACHE_ROOT=str(base/'cache'),PYTHONPATH=str(ROOT/'backend'),DVP_DISABLE_OLLAMA_AUTO_BOOTSTRAP='1',DVP_DISABLE_OPTIONAL_NEURAL='1')
    for n in range(2):
        with socket.socket() as sock: sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
        # Disable first-run installer in this test only. The actual runner and ASGI app are used.
        code='from app.core.uaip import provisioning; provisioning.config=lambda: {"automatic_provisioning": False}; import runpy; runpy.run_path('+repr(str(ROOT/'scripts/ops/run_backend.py'))+', run_name="__main__")'
        log=base/f'server-{n}.log'
        with log.open('w') as out:
            p=subprocess.Popen([sys.executable,'-c',code,'--port',str(port)],cwd=ROOT/'backend',env=env,stdout=out,stderr=subprocess.STDOUT)
            try:
                start=time.monotonic()
                while time.monotonic()-start<30:
                    if p.poll() is not None: raise RuntimeError(f'early exit {p.returncode}')
                    try:
                        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health',timeout=1) as r: health=json.load(r)
                        break
                    except OSError: time.sleep(.2)
                else: raise RuntimeError('health timeout')
                assert health['app']=='Drone Video Platform' and health['status']=='ok'
                marker.write_text('intentional stop'); start=time.monotonic()
                assert p.wait(timeout=25)==0
                assert (data/'database'/'ai_drone_trimmer.db').is_file()
                print(f'PASS run {n+1}: actual HTTP health -> STOP marker -> cooperative exit in {time.monotonic()-start:.2f}s')
            except Exception:
                print(log.read_text()[-5000:]); raise
            finally:
                if p.poll() is None: p.kill();p.wait()
                marker.unlink(missing_ok=True)
    print('PASS same SQLite data root opened after cooperative STOP; no user data involved.')
