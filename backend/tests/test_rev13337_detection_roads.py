"""Regression of dense detection evidence and bounded GIS road recovery."""
import json
import subprocess
import threading
from pathlib import Path
import numpy as np
import pytest
from app.services import ai_service as ai
from app.services.opencv_zoo_yolox import OpenCVZooYoloXDetector


def row(i, confidence=.8):
    x=.02+(i%10)*.09;y=.02+(i//10)*.15
    cid,label=[(2,'car'),(7,'truck'),(3,'motorcycle')][i%3]
    return {'class_id':cid,'label':label,'confidence':confidence,'box':[x,y,x+.03,y+.05]}


class FakeDetector:
    name='fixture';available=validated=runtime_self_tested=True
    class_names=('person','bicycle','car','motorcycle','airplane','bus','train','truck','boat')
    vehicle_class_ids={1,2,3,5,7};person_class_ids={0}
    def detect_regions(self,frame):return [row(i) for i in range(40)]


def test_dense_pass1_keeps_all_classes_and_ensemble_mapping(monkeypatch):
    detector=ai.EnsembleDetector([FakeDetector()]);assert detector.class_names.get(7)=='truck'
    monkeypatch.setattr(ai,'detect_regions_shared',lambda d,f,**kw:d.detect_regions(f))
    frame=np.random.default_rng(4).integers(0,255,(100,160,3),dtype=np.uint8)
    samples=ai.extract_features([(0.,frame),(2.,frame)],detector,1.,None,2.,None)
    assert not samples.detector_failed and not samples.detector_error_count
    assert len(samples.detection_snapshots)==2
    for snap in samples.detection_snapshots:
        assert len(snap['detections'])==40 and snap['raw_detection_count']==40
        assert {d['label'] for d in snap['detections']}=={'car','truck','motorcycle'}


def test_candidate_is_visible_but_not_qualified():
    output=ai._road_overlay_detections([row(0,.3),row(1,.8)],limit=500,include_candidates=True)
    assert len(output)==2 and output[1]['classification_candidate'] is True
    assert not output[0]['classification_candidate']
    assert len(ai._road_overlay_detections([row(0,.3),row(1,.8)]))==1


def test_transient_detection_failure_does_not_disable_rest(monkeypatch):
    detector=FakeDetector();calls=[]
    def infer(d,f,**kw):
        calls.append(1)
        if len(calls)==1:raise RuntimeError('transient')
        return d.detect_regions(f)
    monkeypatch.setattr(ai,'detect_regions_shared',infer)
    frame=np.random.default_rng(5).integers(0,255,(100,160,3),dtype=np.uint8)
    s=ai.extract_features([(0.,frame),(2.,frame),(4.,frame)],detector,1.,None,4.,None)
    assert s.detector_error_count==1 and not s.detector_failed and len(s.detection_snapshots)==2


def test_selftest_executes_backend_and_rejects_bad_tensor():
    class Net:
        def __init__(self):self.calls=0;self.shape=(1,8400,85)
        def setInput(self,blob):assert blob.shape==(1,3,640,640)
        def getUnconnectedOutLayersNames(self):return ['out']
        def forward(self,names):self.calls+=1;return [np.zeros(self.shape,np.float32)]
    d=OpenCVZooYoloXDetector.__new__(OpenCVZooYoloXDetector);d._lock=threading.Lock();d.ov_request=d.ort_session=None;d.net=Net();d.runtime='fixture'
    assert d.self_test()['actual_forward'] and d.net.calls==1
    d.net.shape=(1,1,85)
    with pytest.raises(RuntimeError,match='Kontrak'):d.self_test()


def test_padding_prediction_does_not_extend_into_next_tile():
    d=OpenCVZooYoloXDetector.__new__(OpenCVZooYoloXDetector);d.grids=np.zeros((2,2),np.float32);d.expanded_strides=np.ones((2,1),np.float32);d.confidence=.28;d.nms=.5
    raw=np.zeros((2,85),np.float32);raw[:,4]=1;raw[:,7]=.9
    raw[:,:4]=[[95,50,np.log(30),np.log(20)],[140,50,np.log(10),np.log(10)]]
    out=d._decode(raw,1.,100,0,400,200,(100,100),{})
    assert len(out)==1 and out[0]['box'][2]==.5


def test_player_exact_samples_keep_unmatched_boxes_and_retired_gis_surface_is_absent():
    root=Path(__file__).resolve().parents[2];source=(root/'frontend/src/trimmer/components/VideoPlayer.jsx').read_text()
    js=source[source.index('const detectionBox'):source.index('/**')]
    js+='''\nconst assert=require('assert');const rows=[{time:0,pass:1,detections:[{label:'car',track_id:1,box:[.1,.1,.2,.2]},{label:'truck',track_id:2,box:[.4,.4,.5,.5]},{label:'motorcycle',box:[.7,.7,.8,.8]}]},{time:2,pass:1,detections:[{label:'car',track_id:1,box:[.11,.1,.21,.2]}]}];assert.equal(detectionAtTime(rows,.1).detections.length,3);assert.equal(detectionAtTime(rows,1).detections.length,1);assert(detectionAtTime(rows,1).interpolated);assert.equal(detectionAtTime([{time:0,pass:1,detections:[]},rows[1]],.1),null);'''
    try:subprocess.run(['node','-e',js],check=True,capture_output=True,text=True)
    except FileNotFoundError:pytest.skip('Node unavailable')
    assert not (root/'frontend/src/trimmer/pages/AutoGIS.jsx').exists()
    assert not (root/'frontend/public/gis-map').exists()
    assert not (root/'backend/app/services/auto_gis.py').exists()
