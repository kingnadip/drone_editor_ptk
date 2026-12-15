"""Progress evidence, not a distributed lease. Never delete legacy project data.
Only a stopped-cluster manifest change may transfer static ownership.
"""
from __future__ import annotations
import re, time, hashlib
from pathlib import Path
from ..database import db

_ID=re.compile(r'[A-Za-z0-9_-]{11}\Z')
_LIMIT=500

def video_identity(row):
    values=set()
    for field in ('source_meta','metadata'):
        data=row.get(field) or {}
        if isinstance(data,dict):
            for key in ('video_id','youtube_video_id','source_video_id','youtube_id'):
                v=data.get(key)
                if isinstance(v,str) and _ID.fullmatch(v): values.add(v)
    return next(iter(values)) if len(values)==1 else None

def local_claims(day):
    # Include non-owner copies; aggregate monitoring intentionally excludes these.
    rows=db.query('''SELECT v.id,v.path,v.source_meta_json,v.metadata_json,v.location_name,p.name AS project,
        EXISTS(SELECT 1 FROM analysis_jobs a WHERE a.video_id=v.id AND a.status='done') AS analyzed,
        EXISTS(SELECT 1 FROM batch_items i WHERE i.video_id=v.id AND i.status IN ('analyzing','processing')) AS active,
        (SELECT MAX(i.progress) FROM batch_items i WHERE i.video_id=v.id AND i.status NOT IN ('failed','cancelled')) AS progress
        FROM source_videos v JOIN projects p ON p.id=v.project_id WHERE v.event_date=? ORDER BY v.id LIMIT ?''',(day,_LIMIT+1))
    claims=[]
    for r in rows[:_LIMIT]:
        vid=video_identity(r)
        if not vid: continue
        name=r['location_name'] or r['project']
        if not name or len(name)>200: continue
        try: media=Path(r['path']).is_file() and Path(r['path']).stat().st_size>0
        except OSError: media=False
        exported=False
        exports=db.query("""SELECT e.output_path,e.status FROM export_jobs e JOIN final_videos f ON e.final_video_id=f.id WHERE f.source_video_id=? AND e.kind='final' AND e.status IN ('done','running')""",(r['id'],))
        for e in exports:
            if e['status']=='running':r['active']=1
            elif e['output_path']:
                try: exported |= Path(e['output_path']).is_file() and Path(e['output_path']).stat().st_size>0
                except OSError: pass
        stage=3 if exported else 2 if media and r['analyzed'] else 1 if media else 0
        # Percent is diagnostic only. Completed, present artifacts outrank any progress counter.
        claims.append({'video':hashlib.sha256(vid.encode('ascii')).hexdigest(),'location':name,'stage':stage,'progress':max(0,min(100,round(100*float(r['progress'] or 0)))) if media else 0,'active':bool(r['active'])})
    return {'complete':len(rows)<=_LIMIT,'items':claims}

def validate(value):
    if not isinstance(value,dict) or set(value)!={'complete','items'} or type(value['complete']) is not bool or not isinstance(value['items'],list) or len(value['items'])>_LIMIT:raise ValueError('Invalid duplicate evidence')
    for c in value['items']:
        if not isinstance(c,dict) or set(c)!={'video','location','stage','progress','active'} or not isinstance(c['video'],str) or not re.fullmatch(r'[0-9a-f]{64}',c['video']) or not isinstance(c['location'],str) or not 1<=len(c['location'])<=200 or type(c['stage']) is not int or not 0<=c['stage']<=3 or type(c['progress']) is not int or not 0<=c['progress']<=100 or type(c['active']) is not bool:raise ValueError('Invalid duplicate claim')

def report(entries,cfg,now=None):
    from . import multipc as m
    now=time.time() if now is None else now
    fresh=all(pc in entries and 0<=now-entries[pc]['created']<=300 and entries[pc].get('duplicate_claims',{}).get('complete') is True for pc in cfg['manifest']['members'])
    groups={}
    for pc,b in entries.items():
        for c in b.get('duplicate_claims',{}).get('items',[]):groups.setdefault(c['video'],[]).append({**c,'pc':pc})
    duplicates=[]
    for vid,items in sorted(groups.items()):
        if len(items)<2:continue
        owners={m.owner(i['location'],cfg=cfg) for i in items}
        assigned=next(iter(owners)) if len(owners)==1 else None
        ranked=sorted(items,key=lambda i:(-i['stage'],-i['progress'],i['pc']!=assigned,i['pc']))
        best=ranked[0]; active=any(i['active'] for i in items)
        # Never equate a report with a lock: even fresh snapshots cannot prove a stopped PC.
        state='incomplete_evidence' if not fresh else 'active_work_preserved' if active else 'ownership_conflict' if assigned is None else 'keep_assigned' if best['pc']==assigned else 'reassignment_recommended'
        duplicates.append({'video':vid,'assigned':assigned,'preferred':best['pc'] if fresh and assigned else None,'state':state,'copies':ranked,'automatic_delete':False})
    return {'complete_evidence':fresh,'duplicates':duplicates,'policy':'static_owner_fenced_by_configuration; progress recommendation only; no legacy deletion'}


def suggest_manifest(entries,cfg,now=None):
    """Conservative draft only: a PC must dominate all observed videos in a
    canonical ownership group. Never automatically activate the draft.
    """
    from . import multipc as m
    import copy
    rec=report(entries,cfg,now)
    if not rec['complete_evidence']:raise ValueError('Evidence semua anggota belum lengkap/terbaru')
    draft=copy.deepcopy(cfg['manifest']);groups={};identity_groups={}
    for pc,b in entries.items():
        for claim in b.get('duplicate_claims',{}).get('items',[]):
            key=m._ownership_key(claim['location'])
            if not key:continue
            groups.setdefault(key,[]).append({**claim,'pc':pc})
            identity_groups.setdefault(claim['video'],set()).add(key)
    changes=[];blocked=[]
    for key,items in sorted(groups.items()):
        owners={m.owner(i['location'],cfg=cfg) for i in items}
        if len(owners)!=1 or any(len(identity_groups[i['video']])>1 for i in items):
            blocked.append({'location':items[0]['location'],'reason':'identity_conflict'});continue
        current=next(iter(owners))
        if any(i['active'] for i in items):
            blocked.append({'location':items[0]['location'],'reason':'active_copy'});continue
        videos={}
        for i in items:videos.setdefault(i['video'],[]).append(i)
        if not any(len({i['pc'] for i in rows})>1 for rows in videos.values()):continue
        # For every ID, intersect PCs tied at the highest observed (stage,progress).
        winners=set(cfg['manifest']['members'])
        for rows in videos.values():
            best=max((i['stage'],i['progress']) for i in rows)
            winners &= {i['pc'] for i in rows if (i['stage'],i['progress'])==best}
        if current in winners:continue
        if len(winners)!=1:
            blocked.append({'location':items[0]['location'],'reason':'split_progress_or_incomplete_copy'});continue
        target=next(iter(winners))
        # Preserve group aliases already in assignment and include observed names.
        names={n for n in draft['assignments'] if m._ownership_key(n)==key}|{i['location'] for i in items}
        # Custom grouped projects may span multiple keys; draft is deliberately
        # not applied automatically, and requires review of the whole catalog.
        for name in sorted(names):draft['assignments'][name]=target
        changes.append({'location':items[0]['location'],'from':current,'to':target,'observed_videos':len(videos)})
    m.validate_manifest(draft)
    return {'manifest':draft,'changes':changes,'blocked':blocked,'requires_all_members_stopped':True,'scope':'selected_day_only'}
