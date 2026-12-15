"""Tracking/counting evaluation for drone-domain validation and test sets.

Input JSON schema:
{
  "frames": [{"frame_id": 1, "gt": [{"track_id": 1, "bbox_xyxy": [x1,y1,x2,y2]}],
              "pred": [{"track_id": 10, "bbox_xyxy": [...], "class_id": 2}]}],
  "counts": {"video_a": {"ground_truth": 12, "predicted": 11}},
  "runtime_samples": [{"latency_ms": 40, "fps": 25, "ram_mb": 1200}],
  "editorial_accepted": 8, "editorial_reviewed": 10
}
HOTA is delegated to TrackEval when its adapter/data are supplied; this script does
not fabricate HOTA from a simplified proxy.
"""
from __future__ import annotations
import argparse, json, math
from pathlib import Path
from collections import defaultdict


def iou(a,b):
    ax1,ay1,ax2,ay2=map(float,a);bx1,by1,bx2,by2=map(float,b)
    iw=max(0,min(ax2,bx2)-max(ax1,bx1));ih=max(0,min(ay2,by2)-max(ay1,by1))
    inter=iw*ih;aa=max(0,ax2-ax1)*max(0,ay2-ay1);bb=max(0,bx2-bx1)*max(0,by2-by1)
    return inter/max(1e-9,aa+bb-inter)


def _assignment(gt,pred,threshold):
    pairs=[]
    for i,g in enumerate(gt):
        for j,p in enumerate(pred):
            if g.get('class_id') is not None and p.get('class_id') is not None and g['class_id']!=p['class_id']:continue
            score=iou(g['bbox_xyxy'],p['bbox_xyxy'])
            if score>=threshold:pairs.append((score,i,j))
    used_g=set();used_p=set();matches=[]
    for score,i,j in sorted(pairs,reverse=True):
        if i not in used_g and j not in used_p:
            used_g.add(i);used_p.add(j);matches.append((i,j,score))
    return matches


def evaluate(data,threshold=.5):
    pair_counts=defaultdict(int);gt_total=pred_total=tp=0;id_switches=0;last_pred_for_gt={}
    for frame in data.get('frames',[]):
        gt=frame.get('gt') or [];pred=frame.get('pred') or []
        gt_total+=len(gt);pred_total+=len(pred)
        matches=_assignment(gt,pred,threshold);tp+=len(matches)
        for i,j,_ in matches:
            gid=str(gt[i]['track_id']);pid=str(pred[j]['track_id']);pair_counts[(gid,pid)]+=1
            prior=last_pred_for_gt.get(gid)
            if prior is not None and prior!=pid:id_switches+=1
            last_pred_for_gt[gid]=pid
    # Global identity assignment maximizes matched detections per GT/pred ID pair.
    gt_ids=sorted({g for g,_ in pair_counts});pred_ids=sorted({p for _,p in pair_counts})
    matrix=[[pair_counts[(g,p)] for p in pred_ids] for g in gt_ids]
    try:
        from scipy.optimize import linear_sum_assignment
        import numpy as np
        if matrix:
            gi,pi=linear_sum_assignment(-np.asarray(matrix,dtype=float))
            idtp=sum(matrix[i][j] for i,j in zip(gi,pi))
        else:idtp=0
    except Exception:
        candidates=sorted(((v,i,j) for i,row in enumerate(matrix) for j,v in enumerate(row)),reverse=True)
        ug=set();up=set();idtp=0
        for value,i,j in candidates:
            if i not in ug and j not in up:ug.add(i);up.add(j);idtp+=value
    idfn=max(0,gt_total-idtp);idfp=max(0,pred_total-idtp)
    idf1=2*idtp/max(1,2*idtp+idfp+idfn)
    count_rows=list((data.get('counts') or {}).values())
    count_mae=(sum(abs(float(x['predicted'])-float(x['ground_truth'])) for x in count_rows)/len(count_rows)) if count_rows else None
    runtime=data.get('runtime_samples') or []
    latencies=sorted(float(x['latency_ms']) for x in runtime if x.get('latency_ms') is not None)
    fps=[float(x['fps']) for x in runtime if x.get('fps') is not None]
    ram=[float(x['ram_mb']) for x in runtime if x.get('ram_mb') is not None]
    p95=latencies[min(len(latencies)-1,max(0,math.ceil(.95*len(latencies))-1))] if latencies else None
    reviewed=int(data.get('editorial_reviewed') or 0);accepted=int(data.get('editorial_accepted') or 0)
    hota_status='not_evaluated_trackeval_adapter_required'
    hota=None
    return {'IoU_threshold':threshold,'IDF1':idf1,'IDTP':idtp,'IDFP':idfp,'IDFN':idfn,
            'ID_switches':id_switches,'detection_TP':tp,'ground_truth_observations':gt_total,
            'predicted_observations':pred_total,'Counting_MAE':count_mae,
            'FPS_mean':sum(fps)/len(fps) if fps else None,'latency_p95_ms':p95,
            'RAM_mean_MB':sum(ram)/len(ram) if ram else None,
            'editorial_acceptance_rate':accepted/reviewed if reviewed else None,
            'HOTA':hota,'HOTA_status':hota_status}


def main():
    ap=argparse.ArgumentParser();ap.add_argument('input',type=Path);ap.add_argument('output',type=Path);ap.add_argument('--iou',type=float,default=.5)
    args=ap.parse_args()
    if not 0<args.iou<=1:ap.error('--iou must be in (0,1]')
    data=json.loads(args.input.read_text(encoding='utf8'));result=evaluate(data,args.iou)
    result['input_sha256']=__import__('hashlib').sha256(args.input.read_bytes()).hexdigest()
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(result,indent=2),encoding='utf8')
if __name__=='__main__':main()
