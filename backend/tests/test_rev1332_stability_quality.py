import json
from pathlib import Path
from types import SimpleNamespace
import numpy as np
from PIL import Image
from app.core.uaip import store, artifacts
from app.services import ai_analysis_queue as ai
from app.services.shared_ai.detection import model_fingerprint
from app.services.shared_ai.policy import resolve_sampling_policy
from scripts.ops import verify_visual_runtime

ROOT=Path(__file__).resolve().parents[2]

def test_runtime_probe_requires_dnn(monkeypatch):
    monkeypatch.setattr(verify_visual_runtime.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0,stdout='{"ok":true,"opencv_dnn_onnx":false}',stderr=''))
    assert not verify_visual_runtime._probe()[0]

def test_reference_quality_floor_preserves_requested_sampling(monkeypatch):
    import psutil
    monkeypatch.setattr(psutil,'cpu_percent',lambda **kwargs:90)
    monkeypatch.setattr(psutil,'virtual_memory',lambda:SimpleNamespace(available=3*1024**3))
    monkeypatch.setattr('os.cpu_count',lambda:8)
    p=resolve_sampling_policy(900)
    assert (p['feature_fps'],p['detector_fps'],p['feature_width'],p['audit_fps'])==(2.0,1.0,512,2.)
    assert resolve_sampling_policy(900,requested_detector_fps=1/3)['detector_fps']==.3333

def test_tile_size_changes_cache_identity():
    x=SimpleNamespace(name='detector',tile_size=800,max_tiles=32)
    before=model_fingerprint(x);x.tile_size=640
    assert model_fingerprint(x)!=before

def test_partial_trimmer_report_is_not_complete_and_fallback_upgrade_is_bounded(tmp_path,monkeypatch):
    sig=(50,100); r={'size_bytes':50,'mtime_ns':100,'detection_policy_version':ai.AI_ANALYSIS_DETECTION_POLICY_VERSION,'process_id':'shared_visual_evidence_reuse'}
    assert not ai._report_current(r,*sig)
    monkeypatch.setattr(ai, '_trimmer_preview_report', lambda path, refs, signature: {'process_id':'shared_visual_evidence_reuse','size_bytes':signature[0],'mtime_ns':signature[1]})
    reused=ai._trimmer_reuse_report('foo',[{'type':'source_videos','id':1}],sig)
    assert reused['process_id']=='shared_visual_evidence_reuse' and reused['size_bytes']==50
    r.update(process_id='full_video_analysis',detector_available=False)
    assert ai._report_current(r,*sig,False) and not ai._report_current(r,*sig,True)
    r['detector_upgrade_attempted']=True
    assert ai._report_current(r,*sig,True)
    monkeypatch.setattr(ai,'BASE',tmp_path)
    ai._preserve_previous_report('key',r);ai._preserve_previous_report('key',r)
    assert len(list((tmp_path/'report_history').glob('*.json')))==1


def test_artifacts_same_bytes_different_kind(tmp_path,monkeypatch):
    monkeypatch.setenv('DVP_UAIP_DB',str(tmp_path/'db.sqlite'));store.init_db()
    p=tmp_path/'x';p.write_bytes(b'same')
    a=artifacts.register_file(p,'a',copy_into_store=False);b=artifacts.register_file(p,'b',copy_into_store=False)
    assert a['artifact_id']!=b['artifact_id']
    assert artifacts.register_file(p,'a',copy_into_store=False)['artifact_id']==a['artifact_id']

def test_launcher_visible_and_single_owner():
    helper = (ROOT / 'scripts/ops/browser_launch.ps1').read_text(encoding='utf-8-sig')
    root_bats = {x.name for x in ROOT.glob('*.bat')}
    assert root_bats == {'start.bat', 'stop.bat', 'DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat', 'SETUP_AI_STACK.bat'}
    assert not (ROOT / 'scripts/legacy_launchers').exists()
    start = (ROOT / 'start.bat').read_text(encoding='utf-8-sig')
    assert '/menu' in start and 'launch_application.ps1' in start
    assert '/status' in start and '/stop' in start and '/install-24-7' in start
    assert '/memory' in start and '/ai-status' in start and '/maintenance' in start
    setup = (ROOT / 'SETUP_AI_STACK.bat').read_text(encoding='utf-8-sig')
    assert 'ai_setup_menu.ps1' in setup
    assert [p.name for p in ROOT.glob('DroneVideoPlatform_Rev*.bat')] == ['DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat']
    assert not (ROOT / 'scripts/ops/INSTALL_PRETRAINED_VISION.bat').exists()
    assert 'Start-Process -FilePath $Url -ErrorAction Stop' in helper and 'browser-request.lock' in helper
