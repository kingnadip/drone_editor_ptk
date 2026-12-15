"""Conservative queue evidence from camera-compensated sampled tracks.
No road/lane or physical scale is inferred from vehicle dimensions.
"""
from __future__ import annotations
import math
import numpy as np

class VisualQueue:
    def __init__(self):
        self.previous = {}
    def update(self, rows, t, epoch):
        stopped=[]; current={}
        for r in rows:
            tid=r.get('track_id'); box=r.get('tracking_box_xyxy')
            if tid is None or not box or len(box)!=4: continue
            x1,y1,x2,y2=map(float,box); size=max(1.,math.hypot(x2-x1,y2-y1)); p=np.array([(x1+x2)/2,(y1+y2)/2]); prev=self.previous.get(tid)
            streak=0; speed=None; since=t
            if prev and prev[0]==epoch and 0<t-prev[1]<=4:
                speed=float(np.linalg.norm(p-prev[2])/(t-prev[1])); streak=prev[4]+1 if speed <= .15*min(size,prev[3]) else 0
            if streak: since=prev[5] if prev[4] else prev[1]
            current[tid]=(epoch,t,p,size,streak,since)
            r['relative_speed_px_s']=round(speed,3) if speed is not None else None
            r['stationary_candidate']=streak>=2 and t-since>=2
            if r['stationary_candidate']: stopped.append((tid,p,size))
        self.previous=current
        # Straight, contiguous candidate group; no grouping across distant lanes.
        # A group may still be parking or parallel traffic: label it explicitly.
        best=None; seen=set()
        for tid,p,size in stopped:
            nearby=[(i,q,s) for i,q,s in stopped if np.linalg.norm(q-p)<=10*max(size,s)]
            key=tuple(i for i,_,_ in nearby)
            if len(nearby)<3 or key in seen: continue
            seen.add(key)
            pts=np.array([q for _,q,_ in nearby]); center=pts.mean(axis=0)
            _,_,vt=np.linalg.svd(pts-center,full_matrices=False); axis=vt[0]; normal=vt[1]
            med=float(np.median([s for _,_,s in nearby])); ordered=sorted((float((q-center)@axis),i) for i,q,s in nearby if abs(float((q-center)@normal))<=.55*med)
            group=[]
            for entry in ordered:
                if group and entry[0]-group[-1][0]>2.5*med:
                    best=self._choose(best,group)
                    group=[]
                group.append(entry)
            best=self._choose(best,group)
        return {'status':'stationary_group_candidate' if best else 'insufficient_evidence','queue_extent_px':round(best[0],2) if best else None,'vehicle_count':len(best[1]) if best else None,'track_ids':best[1] if best else [],'stationary_candidates':len(stopped),'queue_length_m':None,'visible_queue_span_m':None,'full_queue_length_available':False,'note':'Rentang pusat kendaraan diam relatif pada citra stabil; kandidat antrean, bukan panjang jalan/lajur atau meter. Parkir belum dapat dikecualikan.'}
    @staticmethod
    def _choose(best,group):
        if len(group)>=3:
            value=(group[-1][0]-group[0][0],[i for _,i in group])
            if best is None or value[0]>best[0]: return value
        return best
