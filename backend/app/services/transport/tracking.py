"""Shared tracker adapter. Detector/model identities remain separate from track identity."""
from __future__ import annotations


def create_bytetrack(frame_rate: float = 5.0):
    """Create ByteTrack with a lost-track horizon calibrated to sampled-video FPS.

    Supervision expresses ``lost_track_buffer`` in reference 30-FPS frames and
    scales it by ``frame_rate``. A 90-frame reference buffer therefore retains
    identities for about three seconds at any supported sample rate.
    """
    try:
        import supervision as sv
        if hasattr(sv, "ByteTrack") and hasattr(sv, "Detections"):
            fps = max(1, min(30, int(round(float(frame_rate or 5.0)))))
            try:
                tracker = sv.ByteTrack(
                    track_activation_threshold=0.25,
                    lost_track_buffer=90,
                    minimum_matching_threshold=0.80,
                    frame_rate=fps,
                )
            except TypeError:
                try:
                    tracker = sv.ByteTrack(frame_rate=fps)
                except TypeError:
                    tracker = sv.ByteTrack()
            return tracker, sv
    except Exception:
        pass
    return None, None


def namespace_track_id(track_id: int, epoch: int) -> int:
    """Make an ID unique across explicit tracker resets without guessing continuity."""
    return int(epoch) * 1_000_000 + int(track_id)



def object_identity_uid(source_session_id: str, tracker_epoch: int, track_id: int) -> str:
    """Globally namespaced ID for one track in one source-analysis session.

    This prevents collisions between videos and tracker resets. It deliberately
    does not claim cross-video re-identification; that requires a validated ReID model.
    """
    import hashlib
    source = str(source_session_id or "").strip()
    if not source:
        raise ValueError("source_session_id wajib untuk object identity.")
    scope = hashlib.sha256(source.encode("utf-8")).hexdigest()[:20]
    return f"dvpobj:{scope}:{int(tracker_epoch)}:{int(track_id)}"

def assign_byte_track(tracker, supervision_module, rows: list[dict]) -> bool:
    if tracker is None or not rows:
        return False
    import numpy as np
    xyxy = np.asarray([r.get("tracking_box_xyxy") or r["box_xyxy"] for r in rows], dtype=np.float32)
    conf = np.asarray([r["confidence"] for r in rows], dtype=np.float32)
    cls = np.asarray([r["class_id"] for r in rows], dtype=int)
    tracked = tracker.update_with_detections(
        supervision_module.Detections(xyxy=xyxy, confidence=conf, class_id=cls))
    ids = getattr(tracked, "tracker_id", None)
    if ids is None:
        return False
    # ByteTrack may filter or reorder rows. Match actual returned boxes/classes,
    # not array positions (which can swap identity between vehicles).
    candidates = []
    tracked_boxes = getattr(tracked, 'xyxy', [])
    tracked_classes = getattr(tracked, 'class_id', None)
    for j, (box, tid) in enumerate(zip(tracked_boxes, ids)):
        if tid is None or int(tid)<0: continue
        for i, original in enumerate(xyxy):
            if tracked_classes is not None and int(tracked_classes[j]) != int(cls[i]): continue
            overlap = IoUObjectTracker._iou(box, original)
            if overlap >= .5: candidates.append((overlap,i,j,int(tid)))
    used_rows=set(); used_tracks=set()
    for score,i,j,tid in sorted(candidates,reverse=True):
        if i in used_rows or tid in used_tracks: continue
        rows[i]['track_id']=tid;used_rows.add(i);used_tracks.add(tid)
    return bool(used_rows)



class IoUObjectTracker:
    """Deterministic motion-aware tracker fallback for sampled aerial footage.

    Boxes are expected in a camera-compensated coordinate space. Association uses
    class gating, predicted position, IoU and area consistency; IDs are never
    silently merged across tracker resets (the caller namespaces each epoch).
    """
    def __init__(self, iou_threshold: float = 0.22, max_age: int = 3):
        self.iou_threshold = float(iou_threshold)
        self.max_age = int(max_age)
        self.next_id = 1
        self.tracks: dict[int, dict] = {}

    @staticmethod
    def _iou(a, b) -> float:
        ax1, ay1, ax2, ay2 = map(float, a)
        bx1, by1, bx2, by2 = map(float, b)
        ix1, iy1, ix2, iy2 = max(ax1, bx1), max(ay1, by1), min(ax2, bx2), min(ay2, by2)
        iw, ih = max(0.0, ix2-ix1), max(0.0, iy2-iy1)
        inter = iw * ih
        aa = max(0.0, ax2-ax1) * max(0.0, ay2-ay1)
        ba = max(0.0, bx2-bx1) * max(0.0, by2-by1)
        return inter / max(1e-9, aa + ba - inter)

    @staticmethod
    def _center(box):
        return ((float(box[0])+float(box[2]))*.5, (float(box[1])+float(box[3]))*.5)

    @staticmethod
    def _area(box):
        return max(1e-6, (float(box[2])-float(box[0])) * (float(box[3])-float(box[1])))

    def _predicted(self, track, frame_index):
        delta=max(1,int(frame_index)-int(track['last_frame']))
        box=track['box'];vx,vy=track.get('velocity',(0.0,0.0))
        max_dx=max(12.0,abs(float(box[2])-float(box[0]))*2.5)
        max_dy=max(12.0,abs(float(box[3])-float(box[1]))*2.5)
        dx=max(-max_dx,min(max_dx,float(vx)*delta));dy=max(-max_dy,min(max_dy,float(vy)*delta))
        return [box[0]+dx,box[1]+dy,box[2]+dx,box[3]+dy]

    def update(self, rows: list[dict], frame_index: int) -> list[dict]:
        frame_index = int(frame_index)
        active = {tid: tr for tid, tr in self.tracks.items()
                  if 0 <= frame_index - tr['last_frame'] <= self.max_age}
        pairs=[]
        for idx,row in enumerate(rows):
            box=row.get('tracking_box_xyxy') or row.get('box_xyxy') or row.get('box') or []
            if len(box)!=4: continue
            cid=int(row.get('class_id',-1));center=self._center(box);area=self._area(box)
            for tid,track in active.items():
                if int(track['class_id'])!=cid: continue
                predicted=self._predicted(track,frame_index)
                iou=self._iou(box,predicted)
                pc=self._center(predicted)
                diag=max(1e-6,((predicted[2]-predicted[0])**2+(predicted[3]-predicted[1])**2)**.5)
                distance=((center[0]-pc[0])**2+(center[1]-pc[1])**2)**.5/diag
                ratio=max(area,self._area(predicted))/max(1e-6,min(area,self._area(predicted)))
                if ratio>5.0 or (iou<self.iou_threshold and distance>.95): continue
                score=.68*iou+.27*max(0.0,1.0-distance)+.05*(1.0-min(1.0,abs(__import__('math').log(ratio))/__import__('math').log(5.0)))
                pairs.append((score,iou,-distance,idx,tid,box,center))
        matched_rows=set();matched_tracks=set()
        for score,iou,neg_distance,idx,tid,box,center in sorted(pairs,reverse=True):
            if idx in matched_rows or tid in matched_tracks: continue
            row=rows[idx];track=active[tid]
            old_center=self._center(track['box']);delta=max(1,frame_index-int(track['last_frame']))
            velocity=((center[0]-old_center[0])/delta,(center[1]-old_center[1])/delta)
            # Damp noisy motion vectors from low-FPS sampled clips.
            velocity=(.65*track.get('velocity',(0.0,0.0))[0]+.35*velocity[0],
                      .65*track.get('velocity',(0.0,0.0))[1]+.35*velocity[1])
            row['track_id']=tid;row['track_hits']=int(track.get('hits',1))+1
            track.update({'box':list(box),'last_frame':frame_index,'hits':row['track_hits'],
                          'velocity':velocity,'last_confidence':float(row.get('confidence',0))})
            matched_rows.add(idx);matched_tracks.add(tid)
        for idx,row in enumerate(rows):
            if idx in matched_rows: continue
            box=row.get('tracking_box_xyxy') or row.get('box_xyxy') or row.get('box') or []
            if len(box)!=4: continue
            tid=self.next_id;self.next_id+=1
            row['track_id']=tid;row['track_hits']=1
            self.tracks[tid]={'box':list(box),'class_id':int(row.get('class_id',-1)),
                              'last_frame':frame_index,'hits':1,'velocity':(0.0,0.0),
                              'last_confidence':float(row.get('confidence',0))}
        for tid in list(self.tracks):
            if frame_index-self.tracks[tid]['last_frame']>self.max_age:self.tracks.pop(tid,None)
        return rows


def deduplicate_frame_tracks(rows):
    """Keep one observation per object ID per frame; surface identity conflicts."""
    best={}; passthrough=[]; conflicts=0; duplicates=0
    for row in rows:
        tid=row.get('track_id')
        if tid is None:
            passthrough.append(row);continue
        tid=int(tid);prior=best.get(tid)
        if prior is None:best[tid]=row;continue
        duplicates+=1
        a=row.get('tracking_box_xyxy') or row.get('box_xyxy') or row.get('box') or []
        b=prior.get('tracking_box_xyxy') or prior.get('box_xyxy') or prior.get('box') or []
        if row.get('class_id')!=prior.get('class_id') or len(a)!=4 or len(b)!=4 or IoUObjectTracker._iou(a,b)<.7:
            conflicts+=1
        if float(row.get('confidence',0))>float(prior.get('confidence',0)):best[tid]=row
    return passthrough+list(best.values()),duplicates,conflicts
