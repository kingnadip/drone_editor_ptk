from types import SimpleNamespace
import numpy as np
from app.services.transport.tracking import IoUObjectTracker, assign_byte_track, namespace_track_id
from app.services.transport.visual_queue import VisualQueue
from app.services import traffic_intelligence, ai_analysis_queue


def test_reordered_bytetrack_rows_use_geometry_not_position():
    rows=[{'class_id':2,'confidence':.9,'box_xyxy':[0,0,10,10]}, {'class_id':2,'confidence':.9,'box_xyxy':[30,0,40,10]}]
    class SV:
        Detections=lambda **kw: SimpleNamespace(**kw)
    tr=SimpleNamespace(update_with_detections=lambda _:SimpleNamespace(xyxy=np.array([[30,0,40,10],[0,0,10,10]]),class_id=[2,2],tracker_id=[7,8]))
    assert assign_byte_track(tr,SV,rows)
    assert [r['track_id'] for r in rows]==[8,7]
    assert namespace_track_id(8,0)!=namespace_track_id(8,1)


def test_tracker_uses_stabilized_box():
    tracker=IoUObjectTracker()
    a=[{'class_id':2,'box':[0,.1,.1,.2],'tracking_box_xyxy':[0,0,20,20]}]
    b=[{'class_id':2,'box':[.8,.1,.9,.2],'tracking_box_xyxy':[1,0,21,20]}]
    tracker.update(a,0);tracker.update(b,1)
    assert a[0]['track_id']==b[0]['track_id']


def test_stationary_queue_not_moving_or_meter():
    def frame(dx=0): return [{'track_id':i+1,'tracking_box_xyxy':[i*19+dx,0,i*19+dx+12,10]} for i in range(4)]
    q=VisualQueue()
    assert q.update(frame(),0,0)['queue_extent_px'] is None
    assert q.update(frame(),1.5,0)['queue_extent_px'] is None
    r=q.update(frame(),3,0)
    assert r['vehicle_count']==4 and r['queue_extent_px']==57 and r['queue_length_m'] is None
    assert q.update(frame(),4.5,1)['queue_extent_px'] is None
    q=VisualQueue()
    for t in range(3): r=q.update(frame(10*t),t,0)
    assert r['queue_extent_px'] is None


def test_transport_adapter_preserves_queue(tmp_path,monkeypatch):
    monkeypatch.setattr(traffic_intelligence,'REPORT_DIR',tmp_path)
    monkeypatch.setattr(traffic_intelligence,'_ensure_dirs',lambda:None)
    shared={'detector_available':True,'queue_visual_assessment':{'max_queue_extent_px':57,'queue_candidate_frames':2},'timeline':[{'time':3,'vehicle_detections':4,'queue_visual_evidence':{'queue_extent_px':57,'vehicle_count':4,'status':'stationary_group_candidate'}}]}
    report=traffic_intelligence._build_transport_report_from_shared_evidence(shared,job_id='test',video_path='sample.mp4',video_id=None,node_key='Pelabuhan Ketapang',scene_key=None)
    assert report['timeline'][0]['queue']['queue_extent_px']==57
    assert report['image_space_queue_measurement']['max_queue_extent_px']==57
    assert report['queue_measurement']['queue_length_max_m'] is None


def test_sampling_contract_denser_than_previous():
    positions=ai_analysis_queue.duration_aware_sample_positions(18000,30,interval_seconds=1/.7,max_samples=3000)
    assert len(positions)>=420 and positions[-1]==17999


def test_tile_budget_has_no_spatial_holes():
    from app.services.opencv_zoo_yolox import full_coverage_tiles
    for w,h,budget in [(3840,2160,24),(7680,4320,12),(1000,8000,1)]:
        tile,coords=full_coverage_tiles(w,h,800,budget)
        assert len(coords)<=budget
        for y in range(0,h,31):
            for x in range(0,w,31):
                assert any(a<=x<a+tile and b<=y<b+tile for a,b in coords)


def test_queue_requires_elapsed_time_not_only_frames():
    q=VisualQueue()
    for t in (0,.1,.2):
        r=q.update([{'track_id':i,'tracking_box_xyxy':[i*19,0,i*19+12,10]} for i in range(4)],t,0)
    assert r['queue_extent_px'] is None
