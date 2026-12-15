"""Trimmer sampled-track evidence; no extra detector call, no cross-epoch count claim."""
import numpy as np
from .tracking import IoUObjectTracker, namespace_track_id
from .motion import stationary_identity_if_supported
from .visual_queue import VisualQueue

class SampledTracker:
    def __init__(self):
        self.tracker=IoUObjectTracker(.22,2); self.queue=VisualQueue(); self.epoch=0
        self.prev=None; self.t=None; self.matrix=np.eye(3); self.seq=0; self.hits={}; self.samples=0
    def update(self,frame,t,regions,detector):
        import cv2
        from ..traffic_intelligence import _estimate_camera_transform,_transform_box_xyxy
        from ..ai_analysis_queue import _filter_analysis_detection, ROAD_MOTOR_LABELS
        h,w=frame.shape[:2]; scale=min(1.,640/max(h,w)); gray=cv2.cvtColor(cv2.resize(frame,(max(16,int(w*scale)),max(16,int(h*scale)))),cv2.COLOR_BGR2GRAY)
        if self.prev is not None:
            m,_=_estimate_camera_transform(cv2,self.prev,gray,w,h)
            if m is None:
                static=stationary_identity_if_supported(cv2,self.prev,gray)
                if static: m=static[0]
            if m is not None and 0<t-self.t<=4:
                try: self.matrix=self.matrix@np.linalg.inv(m)
                except np.linalg.LinAlgError: m=None
            else: m=None
            if m is None:
                self.epoch+=1; self.tracker=IoUObjectTracker(.22,2); self.matrix=np.eye(3)
        self.prev=gray; self.t=t; self.seq+=1; self.samples+=1
        rows=[]; originals=[]
        for r in regions:
            clean,_,label=_filter_analysis_detection(r,detector)
            if clean is None or label not in ROAD_MOTOR_LABELS: continue
            x1,y1,x2,y2=clean['box']; clean['tracking_box_xyxy']=_transform_box_xyxy([x1*w,y1*h,x2*w,y2*h],self.matrix)
            rows.append(clean); originals.append(r)
        self.tracker.update(rows,self.seq)
        for r,o in zip(rows,originals):
            if r.get('track_id') is None: continue
            tid=namespace_track_id(r['track_id'],self.epoch); r['track_id']=tid; o['track_id']=tid
            self.hits[tid]=self.hits.get(tid,0)+1
        q=self.queue.update(rows,t,self.epoch)
        for r,o in zip(rows,originals):
            if r.get('relative_speed_px_s') is not None: o['track_speed_px_norm']=r['relative_speed_px_s']/max(w,h)
        return q
    def summary(self):
        stable=sum(v>=2 for v in self.hits.values())
        return {'method':'camera_compensated_sparse_iou','samples':self.samples,'epochs':self.epoch+1,'candidate_tracks':len(self.hits),'stable_tracks':stable,'unique_sampled_tracks_estimate':stable if self.epoch==0 and self.samples>=3 else None,'scope':'sampled_trimmer_only_not_traffic_flow'}


def trimmer_sample_positions(item,sig,fps,total):
    from ...database import db
    for ref in item.get('sources') or []:
        if ref.get('type')!='source_videos': continue
        try:
            job=db.query_one("SELECT result_json FROM analysis_jobs WHERE video_id=? AND status='done' ORDER BY id DESC LIMIT 1",(int(ref['id']),)) or {}
            result=job.get('result') or {}; signature=result.get('source_signature') or {}
            if (signature.get('size_bytes'),signature.get('mtime_ns'))!=tuple(sig): continue
            return sorted({max(0,min(total-1,round(float(s['time'])*fps))) for s in result.get('detection_snapshots',[]) if s.get('pass',1)==1 and s.get('time') is not None})
        except (ValueError,TypeError,KeyError): continue
    return []


def align_sample_positions(positions,prior,fps,total):
    import bisect
    if not prior or len(positions)<3: return positions
    # Small bounded shifts only; never replace endpoints or reduce sample count.
    result=[positions[0]]
    for i,p in enumerate(positions[1:-1],1):
        at=bisect.bisect_left(prior,p); nearby=prior[max(0,at-1):at+1]
        v=min(nearby,key=lambda x:abs(x-p)) if nearby else p
        if abs(v-p)>.30*fps or v<=result[-1] or v>=positions[i+1]: v=p
        if v<=result[-1]: v=p
        result.append(v)
    result.append(positions[-1]); return result
