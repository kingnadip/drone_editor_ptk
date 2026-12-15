import json
from pathlib import Path


def test_render_queue_is_durable_and_recoverable(tmp_path, monkeypatch):
    from app.core.config import paths
    from app.compiler import render_history
    monkeypatch.setattr(paths, 'data', tmp_path)
    job = {'id':'r_rev13510_01','project_id':'p_rev13510_01','status':'running',
           'created_at':'2026-12-01T10:00:00','output_path':str(tmp_path/'exports'/'result.mp4'),
           'settings':{'duration':12},'_spec':{'export':{'resolution':'1080','quality':'very_high'},'replayable':True}}
    render_history.save(job)
    visible = render_history.rows('p_rev13510_01')
    assert visible[0]['status'] == 'interrupted'
    recovered = render_history.recoverable()
    assert recovered[0]['id'] == job['id']
    assert recovered[0]['_spec']['export']['quality'] == 'very_high'


def test_adjustment_layer_is_validated_and_rendered(tmp_path, monkeypatch):
    from app.compiler import store, render
    p=store.blank_project('adjustment')
    p['tracks'].insert(2,{'id':'V3','kind':'video','name':'V3','hidden':False,'muted':False,'volume':1,'locked':False})
    p['clips']=[{'id':'c_adjust_01','track':'V3','start':0,'duration':5,'in':0,'opacity':1,
                 'keyframes':{},'effects':[],
                 'adjustment':{'brightness':.1,'contrast':1.1,'saturation':1.2,'blur':0}}]
    p=store.normalize(p)
    plan=render.build(p,{}, {},tmp_path)
    graph=plan['cmd'][plan['cmd'].index('-filter_complex')+1]
    assert 'eq=brightness=0.10000:contrast=1.10000:saturation=1.20000' in graph
    bad={**p['clips'][0],'adjustment':{'unknown_filter':'drawtext'}}
    p['clips']=[bad]
    try: store.normalize(p)
    except Exception: pass
    else: raise AssertionError('Unallowlisted adjustment filter must be rejected')


def test_interrupted_render_is_requeued_on_startup(tmp_path, monkeypatch):
    from app.core.config import paths
    from app.compiler import render, render_history, store
    monkeypatch.setattr(paths, 'data', tmp_path)
    roots={'temp':tmp_path/'compiler'/'temp','renders':tmp_path/'compiler'/'renders'}
    for folder in roots.values():folder.mkdir(parents=True,exist_ok=True)
    project=store.blank_project('recovery');project['id']='p_recovery_01'
    monkeypatch.setattr(store,'get_project',lambda pid:project)
    monkeypatch.setattr(store,'dirs',lambda:roots)
    monkeypatch.setattr(render,'comparison_plan',lambda *a,**k:{'width':1920,'height':1080,'fps':30,'codec':'h264','codec_label':'H.264','crf':16,'preset':'slow','duration':10,'inputs':1,'layers':1,'cmd':['ffmpeg']})
    submitted=[];monkeypatch.setattr(render._executor,'submit',lambda fn,jid:submitted.append((fn,jid)))
    render._jobs.clear()
    render_history.save({'id':'r_recovery_01','project_id':project['id'],'status':'running','progress':.3,
      'created_at':'2026-12-01T10:00:00','output_path':str(roots['renders']/'old.mp4'),
      'settings':{'duration':10},'_spec':{'export':{'quality':'very_high'},'replayable':True}})
    assert render.resume_pending_renders()==1
    assert submitted and submitted[0][1]=='r_recovery_01'
    assert render._jobs['r_recovery_01']['status']=='queued'
    render._jobs.clear()


def test_cluster_hardware_dependency_gate():
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.services.job_registry import compatibility_check, requirements_for_project
    req=requirements_for_project({'scene_graph_version':2,'export':{'codec':'h264','resolution':'1080'}})
    good={'ffmpeg_available':True,'ffmpeg_major':7,'encoders':['libx264'],'ram_available_gb':8,'cpu_load_percent':5,'project_schema':2}
    assert compatibility_check(req,good)[0]
    assert not compatibility_check(req,{**good,'ram_available_gb':1})[0]
    assert not compatibility_check(req,{**good,'encoders':[]})[0]


def test_motion_tracker_preserves_identity_and_deduplicates_frame():
    from app.services.transport.tracking import IoUObjectTracker, deduplicate_frame_tracks
    tracker=IoUObjectTracker(iou_threshold=.2,max_age=3)
    first=[{'class_id':2,'box':[0,0,20,20],'tracking_box_xyxy':[0,0,20,20],'confidence':.9}]
    second=[{'class_id':2,'box':[2,0,22,20],'tracking_box_xyxy':[2,0,22,20],'confidence':.91}]
    tracker.update(first,0);tracker.update(second,1)
    assert first[0]['track_id']==second[0]['track_id']
    rows,duplicates,conflicts=deduplicate_frame_tracks([second[0],{**second[0],'confidence':.7}])
    assert len(rows)==1 and duplicates==1 and conflicts==0


def test_domain_split_never_leaks_source_sessions():
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from training.evaluation.evaluate_coco import split_dataset
    dataset={'images':[],'annotations':[],'categories':[]}
    for i in range(60):
        dataset['images'].append({'id':i+1,'source_video':f'flight_{i//3}',
          'day_night':'night' if i%4==0 else 'day','weather':'cloudy' if i%5==0 else 'clear',
          'density':'high' if i%6==0 else 'low','object_scale':'small' if i%7==0 else 'normal',
          'camera_motion':'moving' if i%2==0 else 'static'})
    result=split_dataset(dataset,seed=13)
    groups={k:{x['source_video'] for x in v['images']} for k,v in result.items()}
    assert not groups['train'] & groups['validation']
    assert not groups['train'] & groups['test']
    assert not groups['validation'] & groups['test']
    assert sum(len(v['images']) for v in result.values())==60
    assert {k:len(v['images']) for k,v in result.items()}=={'train':42,'validation':9,'test':9}


def test_gilimanuk_panel_is_installed_in_editor_asset_library(tmp_path, monkeypatch):
    from PIL import Image
    from app.core.config import paths
    from app.compiler import assets
    monkeypatch.setattr(paths, 'data', tmp_path)
    rows=assets.list_assets()
    item=next(x for x in rows if x['id']=='shape_pelabuhan_gilimanuk_info_panel')
    found=assets.get_asset(item['id'])
    assert found and found[1].is_file()
    with Image.open(found[1]) as image:
        assert image.mode=='RGBA'
        assert image.getchannel('A').getextrema()[0]==0


def test_cluster_maintenance_digest_aggregates_sqlite_and_peer_state(tmp_path, monkeypatch):
    from app.core.config import paths
    from app.api import routes_multipc
    from app.services import job_registry, replication_policy, project_transfer
    monkeypatch.setattr(paths,'data',tmp_path)
    db=tmp_path/'database';db.mkdir();(db/'main.sqlite3').write_bytes(b'sqlite')
    monkeypatch.setattr(routes_multipc.m,'configuration',lambda:{'mode':'folder'})
    monkeypatch.setattr(routes_multipc.m,'status',lambda:{'continuity':{'heartbeat_seconds':30,'stale_seconds':120,'members':[{'id':'pc2','name':'PC 2','state':'stale','age_seconds':150}]}})
    monkeypatch.setattr(job_registry,'status',lambda cfg:{'state':'available','jobs':[{'state':'queued'}],'database':'SQLite','hardware_aware_admission':True,'dependency_compatibility':True})
    monkeypatch.setattr(replication_policy,'get',lambda:{'projects':{'p1':{'state':'retry','error_type':'TimeoutError'}}})
    monkeypatch.setattr(project_transfer,'listing',lambda:{'transfers':[{'state':'ready'}]})
    digest=routes_multipc.maintenance_digest()
    assert digest['database']=='SQLite' and digest['heartbeat_seconds']==30 and digest['stale_seconds']==120
    assert digest['registry']['jobs_by_state']=={'queued':1}
    assert digest['transfers']['by_state']=={'ready':1}
    assert digest['stale_peers'][0]['id']=='pc2'
    assert {w['code'] for w in digest['warnings']} >= {'peer_stale','replication_retry'}
