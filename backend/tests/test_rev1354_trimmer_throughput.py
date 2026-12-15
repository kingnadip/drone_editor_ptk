import cv2
import numpy as np
from app.services.shared_ai.policy import trimmer_detector_policy
from app.services.video_service import advance_capture, iter_frames


def test_profile_preserves_reference_and_focused_audit():
    ref=trimmer_detector_policy(600,1,'reference'); fast=trimmer_detector_policy(600,1,'operational')
    assert ref['estimated_scan_inferences']==72 and fast==ref
    assert fast['focused_candidates_max']==10 and fast['focused_samples_per_candidate']==3 and fast['quality_audit_unchanged']
    assert trimmer_detector_policy(60,1,'operational')['estimated_scan_inferences']==21
    assert trimmer_detector_policy(3600,1,'operational')['estimated_scan_inferences']==432


class Capture:
    def __init__(self, refuse=False):self.pos=0;self.grabs=0;self.seeks=0;self.refuse=refuse
    def set(self,k,v):
        self.seeks+=1
        if self.refuse:return False
        self.pos=int(v);return True
    def get(self,k):return self.pos
    def grab(self):self.pos+=1;self.grabs+=1;return True


def test_decoder_short_gap_no_seek():
    c=Capture();assert advance_capture(c,0,15);assert c.grabs==15 and c.seeks==0 and c.pos==15


def test_decoder_long_gap_seek_and_refusal():
    c=Capture();assert advance_capture(c,0,120);assert c.seeks==1 and c.grabs==0
    c=Capture(True);assert advance_capture(c,0,120);assert c.grabs==120 and c.pos==120
    assert not advance_capture(c,120,50)
    assert not advance_capture(Capture(True),0,120,lambda: True)


def test_real_video_sampling_keeps_timestamp_and_pixels(tmp_path):
    path=str(tmp_path/'source.avi'); writer=cv2.VideoWriter(path,cv2.VideoWriter_fourcc(*'MJPG'),30,(160,90))
    assert writer.isOpened()
    for i in range(90):writer.write(np.full((90,160,3),i*2,dtype=np.uint8))
    writer.release()
    rows=list(iter_frames(path,2,160,preserve_resolution=True))
    assert len(rows)==6
    for j,(t,frame) in enumerate(rows):assert t==j*.5 and abs(float(frame.mean())-j*30)<3


def test_queue_observability(monkeypatch,tmp_path):
    from app.services import trimmer_operations as ops
    from app.workers import batch_worker as worker
    from datetime import datetime
    p=tmp_path/'result.mp4';p.write_bytes(b'synthetic placeholder for telemetry only')
    now=datetime.now().astimezone().isoformat(timespec='seconds')
    base={'location_name':'GT Cilegon Timur','project_name':'GT Cilegon Timur','project_location':None,'filename':'sample.mp4','progress':0,'started_at':None,'batch_status':'running','batch_id':1,'retry_after':None}
    rows=[dict(base,id=i,video_id=i,status='waiting' if i>=3 else 'analyzing',stage='Menunggu slot resource bersama' if i==1 else 'PASS 1') for i in range(1,5)]
    monkeypatch.setattr(worker,'active_items',lambda:[1,2])
    monkeypatch.setattr(ops.multipc,'allows',lambda *args:True)
    monkeypatch.setattr(ops.db,'query',lambda sql,args=(): rows if 'FROM batch_items' in sql else [dict(base,id=1,finished_at=now)])
    monkeypatch.setattr(ops.db,'get_settings',lambda:{'trimmer_profile':'operational'})
    monkeypatch.setattr(ops.monitoring_dashboard,'config',lambda:{'nodes':['GT Cilegon Timur'],'aliases':{}})
    monkeypatch.setattr(ops.editorial_pipeline,'latest_auto_generated_plans',lambda:[{'video_id':1,'created_at':now,'auto_render_status':'completed','auto_render_output_path':str(p),'auto_render_qa':{'created_at':now,'status':'technical_pass_content_unverified'}}])
    monkeypatch.setattr(ops,'resource_snapshot',lambda:{'summary':{'available_ram_gb':8,'cpu_load_percent':95},'storage':{'free_bytes':20*1024**3}})
    monkeypatch.setattr(ops.admission,'capacity',lambda:0)
    q=ops._build_queue_status(); assert q['counts']['active']==1 and q['counts']['admission_wait']==1 and q['counts']['hourly_cooldown_wait']==2
    assert q['concurrency']['effective_limit'] == 0 and q['concurrency']['active_videos'] == 1
    assert q['concurrency']['per_node_parallel_limit'] == 1
    assert q['concurrency']['per_project_parallel_limit'] == 1
    assert q['hour']['technical_qa_master_nodes']==1 and 'CPU >= 90%' in q['reasons']
    assert q['hour']['analyzed_videos']==1 and q['hour']['analyzed_master_nodes']==1


def test_detection_only_defers_unused_full_resolution_stages(monkeypatch):
    from concurrent.futures import Future
    from types import SimpleNamespace
    from app.services.shared_ai import pipeline as p
    calls=[]
    class Scheduler:
        def submit(self,spec,deps):
            f=Future();f.set_result(spec.task({k:v.result() for k,v in deps.items()}));return f
    class Orchestrator:
        def register_completed_root(self,*a,**k):pass
        def execute_stage(self,k,**kw):calls.append(kw['stage']);return kw['compute']()
    monkeypatch.setattr(p,'get_shared_scheduler',lambda:Scheduler())
    monkeypatch.setattr(p,'get_shared_orchestrator',lambda:Orchestrator())
    monkeypatch.setattr(p,'get_visual_evidence_store',lambda:None)
    monkeypatch.setattr(p,'detect_regions_shared',lambda *a,**k:[{'label':'car','class_id':2,'confidence':.8,'box':[0,0,.5,.5]}])
    frame=np.zeros((32,32,3),np.uint8);detector=SimpleNamespace(available=True,name='test')
    fast=p.build_frame_evidence(frame,video_path='test.mp4',timestamp_ms=100,detector=detector,detection_only=True)
    assert calls==[] and fast['feature'] is None
    assert fast['orchestration']=='shared_detection_store_single_flight'
    calls.clear();full=p.build_frame_evidence(frame,video_path='test.mp4',timestamp_ms=100,detector=detector)
    assert calls==['feature','quality','scene','detection'] and fast['detection']==full['detection']
