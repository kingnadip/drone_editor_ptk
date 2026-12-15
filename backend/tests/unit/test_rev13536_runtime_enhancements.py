from collections import deque
import importlib.util
import os
from pathlib import Path

from app.core.uaip import admission
from app.services import onnx_session_pool
from app.services.shared_ai.pass1_feature_cache import source_signature


def test_onnx_session_pool_reuses_session_and_invalidates_file_revision(tmp_path):
    model=tmp_path/'model.onnx';model.write_bytes(b'first-model')
    onnx_session_pool.clear();created=[]
    factory=lambda: created.append(object()) or created[-1]
    first,meta1=onnx_session_pool.get_or_create(model,['CPUExecutionProvider'],'threads=2',factory)
    second,meta2=onnx_session_pool.get_or_create(model,['CPUExecutionProvider'],'threads=2',factory)
    assert first is second and not meta1['cache_hit'] and meta2['cache_hit']
    model.write_bytes(b'second-model-revision')
    third,meta3=onnx_session_pool.get_or_create(model,['CPUExecutionProvider'],'threads=2',factory)
    assert third is not first and not meta3['cache_hit']
    stats=onnx_session_pool.stats()
    assert stats['sessions']==1 and stats['max_sessions']==1 and stats['hits']==1 and stats['misses']==2 and stats['evictions']==1
    onnx_session_pool.clear()


def test_full_sha256_source_signature_detects_middle_content_change(tmp_path):
    source=tmp_path/'source.mp4'
    source.write_bytes(b'A'*(128*1024)+b'B'*(128*1024)+b'C'*(128*1024))
    first=source_signature(source,full_content_hash=True)
    stat=source.stat()
    # Keep size and mtime fixed while changing bytes outside the head/tail sample.
    with source.open('r+b') as stream:
        stream.seek(160*1024);stream.write(b'X'*1024)
    os.utime(source,ns=(stat.st_atime_ns,stat.st_mtime_ns))
    second=source_signature(source,full_content_hash=True)
    assert first['size_bytes']==second['size_bytes']
    assert first['head_tail_sha256']==second['head_tail_sha256']
    assert first['content_sha256']!=second['content_sha256']
    assert second['fingerprint_mode']=='full_sha256'


def test_admission_status_aggregates_queue_wait_and_slot_work(monkeypatch):
    monkeypatch.setattr(admission,'_recent',deque([
        {'role':'trimmer','wait_seconds':2.0,'work_seconds':5.0},
        {'role':'trimmer','wait_seconds':4.0,'work_seconds':7.0},
        {'role':'compiler','wait_seconds':1.0,'work_seconds':3.0},
    ],maxlen=40))
    result=admission.admission_status()
    trimmer=result['role_metrics']['trimmer']
    assert trimmer['samples']==2
    assert trimmer['wait_avg_seconds']==3.0 and trimmer['wait_max_seconds']==4.0
    assert trimmer['work_avg_seconds']==6.0 and trimmer['work_max_seconds']==7.0
    assert result['queue_wait_time_seconds']==7.0
    assert result['slot_work_time_seconds']==15.0


def test_runtime_benchmark_marks_provider_scope_and_shape_helpers():
    path=Path(__file__).resolve().parents[3]/'scripts'/'ops'/'benchmark_onnx_runtimes.py'
    spec=importlib.util.spec_from_file_location('dvp_runtime_benchmark',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    class Input:
        name='images';shape=[1,3,'height','width'];type='tensor(float)'
    assert module._shape_for(Input(),640)==[1,3,640,640]
    assert module._numpy_dtype('tensor(float)').__name__=='float32'


def test_rtdetr_worker_instances_reuse_persistent_onnx_session(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from app.core.uaip import runtime_paths
    from app.services import rtdetrv4_detector as detector_module

    class Options:
        def __init__(self):
            self.intra_op_num_threads=1;self.inter_op_num_threads=1
        def add_session_config_entry(self,*args): pass
    class Session:
        def get_inputs(self): return [SimpleNamespace(name='images')]
        def get_outputs(self): return [SimpleNamespace(name='pred_logits'),SimpleNamespace(name='pred_boxes')]
        def run(self,*args): return []
    created=[]
    fake_ort=SimpleNamespace(__version__='test-ort',SessionOptions=Options,
        ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL=1),
        GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL=1),
        InferenceSession=lambda *a,**k: created.append(Session()) or created[-1])
    monkeypatch.setitem(sys.modules,'onnxruntime',fake_ort)
    monkeypatch.setattr(runtime_paths,'activate_runtime',lambda name:{'available':True})
    onnx_session_pool.clear()
    model=tmp_path/'detector.onnx';model.write_bytes(b'valid-test-model')
    first=detector_module.RTDETRv4OnnxDetector(model)
    second=detector_module.RTDETRv4OnnxDetector(model)
    assert first.session is second.session
    assert first.session_cache['cache_hit'] is False
    assert second.session_cache['cache_hit'] is True
    assert len(created)==1
    onnx_session_pool.clear()


def test_runtime_capability_inventory_is_diagnostic_only(monkeypatch):
    from app.services import hardware_service as hw
    monkeypatch.setattr(hw,'_runtime_cache',None)
    monkeypatch.setattr(hw,'detect',lambda force=False:{'mode':'cpu','device_name':'CPU','ram_available_gb':4.6,
        'cpu_cores':8,'cpu_load_percent':5,'gpus':[],'ffmpeg_available':True,'ffmpeg_path':'ffmpeg.exe'})
    monkeypatch.setattr(hw,'_onnx_runtime_capabilities',lambda:{'available':True,'version':'1.test',
        'providers':['CPUExecutionProvider','DmlExecutionProvider'],'cpu':True,'cuda':False,'directml':True,
        'openvino_ep':False,'tensorrt':False})
    monkeypatch.setattr(hw,'_openvino_capabilities',lambda:{'available':False,'version':None,'devices':[]})
    monkeypatch.setattr(hw,'_ffmpeg_hwaccels',lambda exe:['d3d11va','qsv'])
    monkeypatch.setattr(hw,'_ffmpeg_hw_decoders',lambda exe:['h264_qsv'])
    monkeypatch.setattr(hw,'_ffmpeg_encoders',lambda exe:{'libx264'})
    monkeypatch.setattr(hw,'_runtime_cache_ts',0.0)
    result=hw.runtime_capabilities(force=True)
    assert result['onnxruntime']['directml'] is True
    assert result['ffmpeg']['hardware_decoders']==['h264_qsv']
    assert result['ffmpeg']['hardware_decode_auto_enabled'] is False
    assert result['routing']['auto_activation'] is False


def test_multipc_compatibility_can_enforce_declared_hardware_requirements():
    from app.services.job_registry import compatibility_check
    requirements={'task':'compiler_render','min_available_ram_gb':4,'min_free_disk_gb':5,
                  'min_physical_cores':4,'project_schema':2,'min_ffmpeg_major':5,
                  'required_encoders':['libx264']}
    caps={'ffmpeg_available':True,'ffmpeg_major':6,'encoders':['libx264'],'ram_available_gb':8,
          'free_disk_gb':3,'cpu_physical_cores':8,'cpu_load_percent':5,'project_schema':2}
    ok,reason=compatibility_check(requirements,caps)
    assert not ok and 'disk' in reason
    caps['free_disk_gb']=10
    assert compatibility_check(requirements,caps)==(True,'compatible')


def test_strict_content_addressed_pass1_key_is_path_independent(tmp_path, monkeypatch):
    from app.services.shared_ai.pass1_feature_cache import make_cache_key
    monkeypatch.setenv('DVP_EVIDENCE_FULL_SHA256','1')
    a=tmp_path/'a.mp4';b=tmp_path/'nested'/'b.mp4';b.parent.mkdir()
    payload=b'byte-identical-drone-video-fixture'*10000
    a.write_bytes(payload);b.write_bytes(payload)
    common={'detector_fingerprint':'model-sha','detector_available':True,'sample_fps':2.0,
            'detector_fps':1.0,'analysis_width':512,'preserve_source_resolution':True,
            'duration_seconds':30,'cv2_version':'test-cv2','feature_revision':'r1'}
    ka,ma=make_cache_key(a,**common);kb,mb=make_cache_key(b,**common)
    assert ka==kb
    assert ma['source']['content_sha256']==mb['source']['content_sha256']
    assert 'path' not in ma['source']
