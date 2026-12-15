"""Leakage-safe drone-domain COCO evaluation.

Dataset split is grouped by source video/flight session (never adjacent frames)
and balanced against explicit day/night, weather, density, object-scale and
camera-motion labels when those labels are present in image metadata.
"""
import argparse, copy, hashlib, json, random
from collections import Counter
from pathlib import Path

CONDITION_FIELDS = {
    'day_night': {'day': ('day', 'daylight', 'siang'), 'night': ('night', 'low_light', 'dark', 'malam')},
    'weather': {'cloudy': ('cloudy', 'overcast', 'mendung'), 'clear': ('clear', 'cerah'),
                'rain': ('rain', 'hujan'), 'fog': ('fog', 'kabut')},
    'density': {'high_density': ('high', 'dense', 'padat', 'high_density', 'tinggi', 'kepadatan tinggi'),
                'low_density': ('low', 'sparse', 'low_density', 'rendah')},
    'object_scale': {'small_objects': ('small', 'tiny', 'distant', 'objek_kecil', 'objek kecil', 'kecil')},
    'camera_motion': {'drone_moving': ('moving', 'motion', 'drone_moving', 'bergerak'),
                      'camera_static': ('static', 'fixed', 'diam')},
}


def _condition_tags(image):
    tags = set()
    raw = []
    for key in ('conditions', 'condition', 'tags', 'weather', 'lighting', 'density',
                'object_scale', 'camera_motion', 'scene_type'):
        value = image.get(key)
        if isinstance(value, str): raw.append(value.casefold())
        elif isinstance(value, (list, tuple, set)): raw.extend(str(x).casefold() for x in value)
    for field, mapping in CONDITION_FIELDS.items():
        value = image.get(field)
        if isinstance(value, str): raw.append(value.casefold())
        for label, aliases in mapping.items():
            if any(alias in text for text in raw for alias in aliases): tags.add(label)
    return tags


def stratified_group_split(dataset, seed=42, ratios=(.70, .15, .15)):
    groups = {}
    for im in dataset['images']:
        source = im.get('source_video') or im.get('flight_session')
        if not isinstance(source, str) or not source.strip():
            raise ValueError('Every image needs source_video or flight_session; frame-level random split is forbidden.')
        groups.setdefault(source, []).append(im)
    if len(groups) < 3: raise ValueError('At least three independent source video/session groups are required.')
    if len(ratios) != 3 or any(x <= 0 for x in ratios) or abs(sum(ratios)-1) > 1e-6:
        raise ValueError('Split ratios must be positive and sum to 1.')
    rng = random.Random(seed)
    rows=[]; total_labels=Counter()
    for key, images in groups.items():
        labels=Counter(label for im in images for label in _condition_tags(im))
        total_labels.update(labels)
        rows.append({'key':key,'images':images,'size':len(images),'labels':labels})
    rng.shuffle(rows)
    # Rare conditions and larger sessions are assigned first to reduce imbalance.
    rarity={label:1/max(1,count) for label,count in total_labels.items()}
    rows.sort(key=lambda r:(-sum(rarity[x] for x in r['labels']),-r['size'],r['key']))
    names=('train','validation','test'); buckets={name:[] for name in names}
    sizes=Counter(); label_counts={name:Counter() for name in names}
    total_images=sum(r['size'] for r in rows)
    targets={name:total_images*ratios[i] for i,name in enumerate(names)}
    label_targets={name:{label:count*ratios[i] for label,count in total_labels.items()}
                   for i,name in enumerate(names)}
    # Seed each partition with one independent source group, then minimize the
    # global weighted deviation. A per-bucket-only objective incorrectly fills
    # the 15% holdouts before the 70% training partition.
    for i,name in enumerate(names):
        group=rows[i];buckets[name].append(group);sizes[name]+=group['size'];label_counts[name].update(group['labels'])
    for group in rows[3:]:
        best=None
        for i,name in enumerate(names):
            candidate_sizes=dict(sizes);candidate_sizes[name]+=group['size']
            size_cost=sum(((candidate_sizes[n]-targets[n])/max(1,total_images))**2 for n in names)
            label_cost=0.0
            for n in names:
                for label,target in label_targets[n].items():
                    value=label_counts[n][label]+(group['labels'][label] if n==name else 0)
                    label_cost+=((value-target)/max(1.0,total_labels[label]))**2
            overshoot=sum((max(0,candidate_sizes[n]-targets[n])/max(1,targets[n]))**2 for n in names)
            cost=5.0*size_cost+0.25*label_cost+2.0*overshoot
            candidate=(cost,i,name)
            if best is None or candidate<best:best=candidate
        name=best[2];buckets[name].append(group);sizes[name]+=group['size'];label_counts[name].update(group['labels'])
    result={}
    split_summary={}
    for name in names:
        images=[im for group in buckets[name] for im in group['images']]
        image_ids={im['id'] for im in images}
        result[name]={**dataset,'images':images,
                      'annotations':[a for a in dataset['annotations'] if a['image_id'] in image_ids]}
        split_summary[name]={'source_groups':[g['key'] for g in buckets[name]],'images':len(images),
                             'conditions':dict(label_counts[name])}
    for value in result.values():
        value.setdefault('info',{})
        if isinstance(value['info'],dict):value['info']['source_group_split']={'seed':seed,'ratios':dict(zip(names,ratios)),'summary':split_summary}
    return result


def split_dataset(dataset,seed=42):
    return stratified_group_split(dataset,seed=seed)


def metrics(gt,pred,thresholds):
    from pycocotools.coco import COCO
    from pycocotools.cocoeval import COCOeval
    import numpy as np
    coco=COCO();coco.dataset=copy.deepcopy(gt);coco.createIndex()
    ids=set(coco.getImgIds());cats=set(coco.getCatIds());pred=[p for p in pred if p['image_id'] in ids and p['category_id'] in cats]
    if pred:det=coco.loadRes(copy.deepcopy(pred))
    else:
        det=COCO();det.dataset={'images':copy.deepcopy(gt['images']),'categories':copy.deepcopy(gt['categories']),'annotations':[]};det.createIndex()
    ev=COCOeval(coco,det,'bbox');ev.evaluate();ev.accumulate();ev.summarize()
    rows=[];area_all=ev.params.areaRng[0];ti=int(np.where(np.isclose(ev.params.iouThrs,.5))[0][0]);maxdet=ev.params.maxDets[-1]
    entries=[x for x in ev.evalImgs if x is not None and x['aRng']==area_all and x['maxDet']==maxdet]
    for th in thresholds:
        tp=fp=total=0
        for e in entries:
            total+=int(np.sum(~np.asarray(e['gtIgnore'],dtype=bool)))
            eligible=(np.asarray(e['dtScores'])>=th)&(~np.asarray(e['dtIgnore'][ti],dtype=bool));matched=np.asarray(e['dtMatches'][ti])>0
            tp+=int(np.sum(eligible&matched));fp+=int(np.sum(eligible&~matched))
        precision=tp/(tp+fp) if tp+fp else 0.;recall=tp/total if total else 0.
        rows.append({'threshold':th,'precision':precision,'recall':recall,'f1':2*precision*recall/(precision+recall) if precision+recall else 0.,'tp':tp,'fp':fp,'fn':total-tp})
    return {'mAP50_95':float(ev.stats[0]),'mAP50':float(ev.stats[1]),
            'AP_small':float(ev.stats[3]),'AP_medium':float(ev.stats[4]),'AP_large':float(ev.stats[5]),
            'threshold_results':rows}


def main():
    parser=argparse.ArgumentParser();sub=parser.add_subparsers(dest='command',required=True)
    s=sub.add_parser('split');s.add_argument('dataset',type=Path);s.add_argument('output',type=Path);s.add_argument('--seed',type=int,default=42)
    e=sub.add_parser('evaluate');e.add_argument('ground_truth',type=Path);e.add_argument('predictions',type=Path);e.add_argument('output',type=Path);e.add_argument('--partition',choices=['validation','test'],required=True);e.add_argument('--threshold',type=float)
    a=parser.parse_args()
    if a.command=='split':
        data=json.loads(a.dataset.read_text(encoding='utf8'));a.output.mkdir(parents=True,exist_ok=True)
        for key,value in split_dataset(data,a.seed).items():(a.output/(key+'.json')).write_text(json.dumps(value,indent=2,ensure_ascii=False),encoding='utf8')
    else:
        if a.partition=='test' and a.threshold is None:parser.error('Test requires a fixed threshold selected on validation.')
        if a.threshold is not None and not 0<=a.threshold<=1:parser.error('Threshold must be 0..1.')
        gt=json.loads(a.ground_truth.read_text(encoding='utf8'));pred=json.loads(a.predictions.read_text(encoding='utf8'))
        thresholds=[a.threshold] if a.threshold is not None else [i/100 for i in range(10,91,5)]
        result=metrics(gt,pred,thresholds);result['partition']=a.partition
        if a.partition=='validation':result['recommended_threshold']=max(result['threshold_results'],key=lambda r:r['f1'])['threshold']
        result['ground_truth_sha256']=hashlib.sha256(a.ground_truth.read_bytes()).hexdigest();result['prediction_sha256']=hashlib.sha256(a.predictions.read_bytes()).hexdigest()
        a.output.parent.mkdir(parents=True,exist_ok=True);a.output.write_text(json.dumps(result,indent=2),encoding='utf8')
if __name__=='__main__':main()
