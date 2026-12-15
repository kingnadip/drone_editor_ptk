"""Production per-frame evidence DAG shared by Trimmer, Analysis and Transport."""
from __future__ import annotations
import copy, hashlib, json, os, time
from concurrent.futures import Future
from pathlib import Path
from threading import Lock, RLock
from typing import Any
import cv2, numpy as np
from .scheduler import JobSpec, get_shared_scheduler
from .visual_evidence_store import get_visual_evidence_store
from .detection import detect_regions_shared, model_fingerprint, detection_cache_stats
from .evidence_store import get_shared_detection_store
from .canonical_vehicle_taxonomy import normalize_class_label, class_group
from .orchestration import get_shared_orchestrator

PIPELINE_VERSION='dvp.global-frame-evidence-dag.v2'
_STATUS_LOCK=RLock()
_STATUS_CACHE=None
_STATUS_CACHE_AT=0.0

def _source_identity(path):
    p=Path(path)
    try:
        s=p.stat(); return hashlib.sha256(f'{p.resolve()}:{s.st_size}:{s.st_mtime_ns}'.encode()).hexdigest()
    except OSError:return hashlib.sha256(str(p.resolve()).encode()).hexdigest()

def _key(source,timestamp,stage,model=''):
    return hashlib.sha256(f'{PIPELINE_VERSION}|{source}|{int(timestamp)}|{stage}|{model}'.encode()).hexdigest()

def _visual_primitives(frame):
    """Lossless, shared color-space conversion for the visual evidence stages."""
    gray=cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY)
    hsv=cv2.cvtColor(frame,cv2.COLOR_BGR2HSV)
    return gray,hsv

def _feature_from_primitives(frame,gray,hsv):
    return {'width':int(frame.shape[1]),'height':int(frame.shape[0]),'brightness':round(float(hsv[:,:,2].mean()),4),'contrast':round(float(gray.std()),4),'saturation':round(float(hsv[:,:,1].mean()),4)}
def _quality_from_primitives(gray):
    lap=float(cv2.Laplacian(gray,cv2.CV_64F).var())
    edges=cv2.Canny(gray,70,150); density=float(np.count_nonzero(edges))/max(1,edges.size)
    return {'laplacian_variance':round(lap,4),'edge_density':round(density,6),'blur_suspected':bool(lap<35.0),'quality_version':'opencv_quality.v1'}
def _scene_from_primitives(hsv):
    hist=cv2.calcHist([hsv],[0,1],None,[16,8],[0,180,0,256]); cv2.normalize(hist,hist)
    return {'histogram_sha256':hashlib.sha256(hist.tobytes()).hexdigest(),'scene_version':'hsv_scene.v1'}
def _feature(frame):
    gray,hsv=_visual_primitives(frame); return _feature_from_primitives(frame,gray,hsv)
def _quality(frame):
    gray,hsv=_visual_primitives(frame); return _quality_from_primitives(gray)
def _scene(frame):
    gray,hsv=_visual_primitives(frame); return _scene_from_primitives(hsv)
def build_frame_evidence(frame, *, video_path:str, timestamp_ms:int, detector:Any=None, consumer:str='unknown', detection_only:bool=False, detection_mode:str='full') -> dict:
    """Resolve Feature -> {Quality, Scene, Detection} DAG; stage outputs persist across processes.

    Detection-only consumers already have a durable cross-process single-flight cache
    in ``detect_regions_shared``. Routing those requests through the outer DAG ledger
    duplicated SQLite task/event transactions around the same inference and added no
    additional evidence or correctness guarantee. Keep the full persistent DAG for
    consumers that request all visual stages.
    """
    if frame is None or not getattr(frame,'size',0):
        return {'status':'empty_frame','consumer':consumer}

    array=np.ascontiguousarray(frame)
    pixels=hashlib.sha256(memoryview(array).cast('B')).hexdigest()
    source=_source_identity(video_path)
    model_fp=(model_fingerprint(detector) if detector is not None else 'no-detector')
    fp=(model_fp+'|ready='+str(bool(getattr(detector,'available',False)))) if detector is not None else 'no-detector'
    frame_identity=hashlib.sha256(f'{source}|{array.shape}|{array.dtype}|{pixels}'.encode()).hexdigest()
    root_key=_key(frame_identity,timestamp_ms,'frame')

    def detection(frame_value):
        if detector is None:
            return {'available':False,'detections':[]}
        rows=detect_regions_shared(
            detector,frame_value,video_path=video_path,timestamp_ms=timestamp_ms,
            frame_digest=pixels,detector_fingerprint=model_fp,
            inference_mode=detection_mode,
        )
        normalized=[]
        for row in rows:
            if not isinstance(row,dict):continue
            label=row.get('label') or row.get('class_name') or 'object'
            canonical=normalize_class_label(label)
            normalized.append({**row,'raw_label':row.get('raw_label',label),
                               'canonical_class':canonical,'class_group':class_group(canonical)})
        return {'available':bool(getattr(detector,'available',False)),
                'detections':normalized,'model_fingerprint':fp}

    if detection_only:
        detection_result=detection(array)
        return {'status':'completed','pipeline':PIPELINE_VERSION,'source_key':source,
                'timestamp_ms':int(timestamp_ms),'feature':None,'quality':None,'scene':None,
                'detection':detection_result,'consumer':str(consumer),'persistent':True,
                'detection_mode': 'coarse' if str(detection_mode).casefold() == 'coarse' else 'full',
                'orchestration':'shared_detection_store_single_flight'}

    store=get_visual_evidence_store()
    scheduler=get_shared_scheduler()
    orchestrator=get_shared_orchestrator()
    orchestrator.register_completed_root(root_key, consumer=consumer, source_key=source)
    root=Future(); root.set_result(array)
    # Independent DAG stages share exactly one grayscale + HSV conversion.
    # Arrays are read-only and all downstream quality metrics remain unchanged.
    primitive_lock=Lock()
    primitive_cache={}
    def primitives():
        with primitive_lock:
            if not primitive_cache:
                gray,hsv=_visual_primitives(array)
                gray.setflags(write=False); hsv.setflags(write=False)
                primitive_cache['gray']=gray; primitive_cache['hsv']=hsv
            return primitive_cache['gray'],primitive_cache['hsv']

    def stage(name, fn, model=''):
        cache_key=_key(frame_identity,timestamp_ms,name,model)
        def execute(deps):
            return orchestrator.execute_stage(
                cache_key,consumer=consumer,source_key=source,stage=name,
                dependencies=(root_key,),compute=lambda:fn(deps['frame']),
                store=store,priority=85 if name=='detection' else 70,
            )
        spec=JobSpec(key=cache_key,task=execute,dependencies=('frame',),
                     priority=85 if name=='detection' else 70,resource='cpu')
        return scheduler.submit(spec,{'frame':root})

    feature_f=stage('feature',lambda _frame:_feature_from_primitives(array,*primitives()))
    quality_f=stage('quality',lambda _frame:_quality_from_primitives(primitives()[0]))
    scene_f=stage('scene',lambda _frame:_scene_from_primitives(primitives()[1]))
    detection_f=stage('detection',detection,fp)
    return {'status':'completed','pipeline':PIPELINE_VERSION,'source_key':source,
            'timestamp_ms':int(timestamp_ms),'feature':feature_f.result(),
            'quality':quality_f.result(),'scene':scene_f.result(),
            'detection':detection_f.result(),'consumer':str(consumer),'persistent':True,
            'orchestration':'shared_visual_evidence_dag'}

def pipeline_status(force: bool = False):
    """Cached operational telemetry; health polling must not scan the evidence DB every request."""
    global _STATUS_CACHE, _STATUS_CACHE_AT
    now = time.monotonic()
    with _STATUS_LOCK:
        if not force and _STATUS_CACHE is not None and now - _STATUS_CACHE_AT < 5.0:
            return copy.deepcopy(_STATUS_CACHE)
        from .frame_broker import frame_broker_stats
        scheduler = get_shared_scheduler()
        result = {'pipeline':PIPELINE_VERSION,'state':'active','evidence_store':get_visual_evidence_store().stats(),
                  'detection_store':get_shared_detection_store().stats(),
                  'frame_broker':frame_broker_stats(),'scheduler':scheduler.status(),
                  'detection_cache':detection_cache_stats(),
                  'stages':['frame','feature','quality','scene','detection'],
                  'consumers':['ai_trimmer','ai_analysis','ai_transport_intelligence'],'orchestration':get_shared_orchestrator().status()}
        _STATUS_CACHE = copy.deepcopy(result)
        _STATUS_CACHE_AT = now
        return result
