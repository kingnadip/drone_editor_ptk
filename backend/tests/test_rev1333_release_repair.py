"""Regression tests for the reported Windows failure; no model downloads."""
import shutil, subprocess
from pathlib import Path
import pytest
from scripts.ops import startup
from app.core.uaip import provisioning
from app.services import ai_service
from app.services.opencv_zoo_yolox import MODEL_SHA256
ROOT=Path(__file__).resolve().parents[2]

def test_postbuild_failure_not_mislabelled():
    class Fake:
        last_command_title='Membangun frontend React/Vite'
        last_command_output='[LAYOUT-TEST] 12 checks passed; 0 failed.\n[FRAMEWORK-TEST] 22 checks passed; 0 failed.\nvite v6.4.6 building for production...\n[ASSET-AUDIT] FAILED (1)\n - assets/UAIPOperations.js: remote visual dependency https://example.invalid/map/embed.html?'
    reason,detail=startup._frontend_failure_details(Fake(),'build gagal')
    assert reason=='frontend_asset_audit_failed' and 'remote visual dependency' in detail

def test_successful_preflight_does_not_mask_vite_error():
    class Fake:
        last_command_title='Membangun frontend React/Vite'
        last_command_output='[LAYOUT-TEST] 12 checks passed; 0 failed.\nVite Error: Could not resolve ./foo.jsx'
    assert startup._frontend_failure_details(Fake(),'build gagal')[0]=='vite_build_failed'

@pytest.mark.skipif(not shutil.which('node'),reason='Node required')
def test_asset_audit_rejects_all_remote_map_resources(tmp_path):
    root=tmp_path/'frontend';shutil.copytree(ROOT/'frontend',root,ignore=shutil.ignore_patterns('node_modules','dist','.dist-staging','.dist-previous'))
    def audit(): return subprocess.run(['node',str(root/'scripts_audit_local_assets.mjs')],capture_output=True,text=True,timeout=30)
    assert audit().returncode==0
    p=root/'src/bad.jsx';p.write_text('const x = {src:"https://example.invalid/map/embed.html"};')
    failure=audit();assert failure.returncode and 'remote visual dependency' in failure.stderr
    p.write_text('img.src=`https://tile.openstreetmap.org/${state.z}/${x}/${y}.png`;');failure=audit();assert failure.returncode!=0 and 'remote visual dependency' in failure.stderr;p.unlink()

def test_yolox_registry_correct_digest_without_backend_runtime(monkeypatch,tmp_path):
    monkeypatch.setenv('DVP_UAIP_DB',str(tmp_path/'uaip.sqlite3'))
    path=tmp_path/'object_detection_yolox_2022nov.onnx'
    def fake_download(url,target,item_id,**kwargs):
        target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(b'test fixture; runtime forward test pending')
        assert kwargs['expected_sha256']==MODEL_SHA256
        return {'path':str(target),'sha256':MODEL_SHA256,'size_bytes':target.stat().st_size,'reused':False}
    monkeypatch.setattr(provisioning,'model_root',lambda:tmp_path)
    monkeypatch.setattr(provisioning,'_download_file',fake_download)
    monkeypatch.setattr(provisioning,'_sha256',lambda _path:MODEL_SHA256)
    monkeypatch.setattr(provisioning.models,'update_model_state',lambda *a,**k:None)
    provisioning.sync_manifest()
    result=provisioning._run_yolox('yolox_s_baseline')
    assert result['weights_sha256']==MODEL_SHA256
    assert result['runtime_forward_test']=='pending_backend_startup'
    item=next(x for x in provisioning.list_items() if x['item_id']=='yolox_s_baseline')
    assert item['sha256']==MODEL_SHA256 and item['total_bytes']==path.stat().st_size
    assert provisioning._probe_ready_item({'item_id':'yolox_s_baseline','kind':'yolox_model'})[0]
    def bad_download(url,target,item_id,**kwargs):
        target.write_bytes(b'bad fixture')
        return {'path':str(target),'sha256':'0'*64,'size_bytes':target.stat().st_size,'reused':False}
    monkeypatch.setattr(provisioning,'_download_file',bad_download)
    with pytest.raises(RuntimeError,match='SHA-256 YOLOX-S tidak valid'):
        provisioning._run_yolox('yolox_s_baseline')

def test_detector_status_correct_artifact(monkeypatch,tmp_path):
    path=tmp_path/'yolox.onnx';path.write_bytes(b'fixture')
    monkeypatch.setattr(ai_service,'_YOLOX_S_STATE',{'ready':True,'state':'ready','model_path':str(path),'weights_sha256':MODEL_SHA256,'runtime':'opencv-dnn-cpu'})
    monkeypatch.setattr(ai_service,'_DETECTOR_RUNTIME_STATUS_CACHE',None);monkeypatch.setattr(ai_service,'_DETECTOR_RUNTIME_STATUS_CACHE_AT',0)
    monkeypatch.setattr(ai_service,'_nanodet_diagnostic_enabled',lambda:False)
    from app.database import db
    monkeypatch.setattr(db,'query',lambda *a:[])
    result=ai_service.detector_runtime_status();assert result['model_path']==str(path) and result['model_size_bytes']==path.stat().st_size
    assert result['weights_sha256']==MODEL_SHA256 and result['progress_percent']==100

def test_menu_identity_summary_utf8():
    script=(ROOT/'scripts/ops/ai_runtime_menu.ps1').read_text()
    assert 'release_identity.py' in script and '$s.recovery_revision -ne $revision' in script
    assert 'AddSeconds(45)' in script and 'if ($Detailed)' in script and 'Show-LocalRuntime' in script and ' -Encoding UTF8' in script

@pytest.mark.skipif(not shutil.which('node'),reason='Node required')
def test_built_asset_audit_rejects_remote_map_embeds(tmp_path):
    dist=tmp_path/'dist';shutil.copytree(ROOT/'frontend/public',dist)
    # Synthetic staging layout tests audit behavior, not a Vite compilation.
    (dist/'assets'/'test.js').write_text('const scope="dvp-platform-module-";')
    (dist/'assets'/'test.css').write_text((ROOT/'frontend/src/shared/platform-framework.css').read_text())
    def audit():return subprocess.run(['node',str(ROOT/'frontend/scripts_audit_local_assets.mjs'),'--dist='+str(dist)],capture_output=True,text=True,timeout=30)
    # Use public CSS with valid relative URLs; copy only its text to the canonical existing static location instead.
    (dist/'assets'/'test.css').unlink()
    r=audit();assert r.returncode==0,r.stderr
    (dist/'assets'/'test.js').write_text('const scope="dvp-platform-module-"; const x={src:"https://example.invalid/map/embed.html"};')
    r=audit();assert r.returncode!=0 and 'remote visual dependency' in r.stderr
