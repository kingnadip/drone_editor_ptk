"""Conservative overlap reconciliation shared by tiled/ensemble inference.
No confidence boosting, no invented labels, no merging neighboring vehicles.
"""
import math
from .canonical_vehicle_taxonomy import normalize_class_label, is_road_user_vehicle


def iou(a,b):
    inter=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
    aa=max(0,a[2]-a[0])*max(0,a[3]-a[1]);bb=max(0,b[2]-b[0])*max(0,b[3]-b[1])
    return inter/max(1e-12,aa+bb-inter)


def reconcile(rows, *, same_class_iou=.65, conflict_iou=.85):
    out=[]
    # Spatial buckets avoid pairwise comparison against every distant vehicle.
    buckets={}
    def cells(b):
        return [(x,y) for y in range(max(0,min(31,int(b[1]*32))), max(0,min(31,int(b[3]*32)))+1) for x in range(max(0,min(31,int(b[0]*32))),max(0,min(31,int(b[2]*32)))+1)]
    def add(index,b):
        for key in cells(b):buckets.setdefault(key,set()).add(index)
    # Prefer the strongest uncut box when confidence is nearly equal; use a
    # conservative same-class IoU gate so closely spaced vehicles are not merged.
    # Do not average
    # tile-edge boxes or add agreement bonuses to uncalibrated scores.
    for source in sorted(rows,key=lambda r:float(r.get('confidence',0)),reverse=True):
        row=dict(source); label=normalize_class_label(row.get('label'))
        box=row.get('box')
        if not isinstance(box,(list,tuple)) or len(box)!=4 or not all(math.isfinite(float(v)) for v in box) or box[2]<=box[0] or box[3]<=box[1]:continue
        match=None; conflict=False; match_index=None
        nearby=sorted(set().union(*(buckets.get(k,set()) for k in cells(box))))
        for i in nearby:
            old=out[i]
            other=normalize_class_label(old.get('label')); overlap=iou(old['box'],box)
            same=(label==other) if label else old.get('class_id')==row.get('class_id')
            if same and overlap>=same_class_iou:match=old;match_index=i;break
            if label!=other and is_road_user_vehicle(label) and is_road_user_vehicle(other) and overlap>=conflict_iou:
                match=old;match_index=i;conflict=True;break
        if match is None:
            row['supporting_models']=list(dict.fromkeys([*row.get('supporting_models',[]),str(row.get('model_source') or 'unknown')]))
            add(len(out),box);out.append(row);continue
        sources=list(dict.fromkeys([*match.get('supporting_models',[]),*row.get('supporting_models',[]),str(row.get('model_source') or 'unknown')]))
        match['supporting_models']=sources
        if conflict:
            alternatives={normalize_class_label(match.get('label')),label,*match.get('alternative_classes',[]),*row.get('alternative_classes',[])}
            match['alternative_classes']=sorted(x for x in alternatives if x)
            # Conservative: do not count a disputed type as a confirmed class.
            match['classification_candidate']=True
            match['class_conflict']=True
        elif not match.get('class_conflict'):
            if match.get('tile_edge_clipped') and not row.get('tile_edge_clipped') and float(row.get('confidence',0))>=float(match.get('confidence',0))-.08:
                match['box']=list(box);match['tile_edge_clipped']=False;add(match_index,box)
            match['ensemble_consensus']=len(sources)>1
    return out
