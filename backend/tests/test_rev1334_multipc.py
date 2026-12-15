import copy,json,time
from pathlib import Path
import pytest
from app.core.config import paths
from app.database import db
from app.services import multipc as m

@pytest.fixture
def peers(monkeypatch,tmp_path):
    old=paths.data
    def select(name):
        db.close_thread_conn();monkeypatch.setenv('ADT_DATA_DIR',str(tmp_path/name));paths.refresh();db.init_db()
    select('A');a=m.identity();manifest=m.new_manifest();select('B');b=m.identity()
    manifest['members'][b['id']]='B';manifest['members'][a['id']]='A';manifest['assignments']={'Pel. Gilimanuk':b['id'],'Pel. Merak, Pel. Indah Kiat, Cikuasa Atas':a['id']}
    share=tmp_path/'exchange'
    for pc in ('A','B'):
        select(pc);m.stage('folder',manifest,str(share));m.activate()
    yield select,a,b,manifest,share
    db.close_thread_conn();monkeypatch.setenv('ADT_DATA_DIR',str(old));paths.refresh()


def test_static_ownership_alias_compound_and_staged_restart(peers):
    select,a,b,mf,_=peers;select('A')
    assert m.allows('Pel. Merak') and m.allows('Cikuasa Atas') and not m.allows('Pelabuhan Gilimanuk - Bali')
    assert m.allows('Simpul Belum Teridentifikasi')
    assert not m.allows('Pel. Merak','Pel. Gilimanuk')
    bad=copy.deepcopy(mf);bad['assignments']['Pel. Indah Kiat']=b['id']
    with pytest.raises(ValueError):m.validate_manifest(bad)
    m.stage('independent');assert not m.allows('Pel. Gilimanuk');m.activate();assert m.allows('Pel. Gilimanuk')


def seed(name):
    template=db.scalar('SELECT code FROM templates LIMIT 1');now=db.now_iso()
    pid=db.insert('projects',{'name':name,'location_name':name,'template_code':template,'created_at':now,'updated_at':now})
    return db.insert('source_videos',{'project_id':pid,'filename':'video.mp4','path':str(paths.data/'PRIVATE.mp4'),'uploaded_at':now,'location_name':name,'event_date':'2026-11-30','event_time':'08:00','source_meta_json':{'youtube_video_id':'abcdefghijk','private':'DO NOT SYNC'}})


def test_two_local_sqlite_databases_snapshot_replay_and_tamper(peers):
    select,a,b,mf,share=peers;select('A');v=seed('Pel. Merak, Pel. Indah Kiat, Cikuasa Atas');assert m.video_allowed(v)
    wrong=seed('Pel. Gilimanuk');assert not m.video_allowed(wrong)
    x=m.snapshot('2026-11-30');y=m.snapshot('2026-11-30');assert x['body']['seq']<y['body']['seq']
    assert 'PRIVATE.mp4' not in json.dumps(y) and 'DO NOT SYNC' not in json.dumps(y) and mf['secret'] not in json.dumps(y)
    select('B');v2=seed('Pel. Gilimanuk');assert m.video_allowed(v2)
    assert m.ingest(y)['accepted'];assert not m.ingest(x)['accepted'];assert not m.ingest(y)['accepted']
    bad=copy.deepcopy(y);bad['body']['rows'][0]['total']+=100
    with pytest.raises(ValueError):m.ingest(bad)
    own=m.snapshot('2026-11-30');result=m.summary('2026-11-30');assert result['reported_video_count']==2
    assert result['complete'] and len(result['members'])==2
    assert not m.ingest(own)['accepted']
    select('A');assert m.ingest(own)['accepted'];assert m.summary('2026-11-30')['reported_video_count']==2


def test_folder_exchange_real_files_and_no_shared_sqlite(peers):
    select,a,b,mf,share=peers
    select('A');m._cycle();select('B');m._cycle();select('A');m._cycle()
    assert len([x for x in m.summary()['members'] if x['state']=='recent'])==2
    files=list(share.rglob('*'));assert any(p.suffix=='.json' for p in files)
    assert not any(p.suffix in ('.db','.sqlite3') for p in files)
    assert m.status()['last_sync']['state']=='ok'


def test_epoch_isolation_and_missing_peer(peers):
    select,a,b,mf,_=peers;select('A');s=m.snapshot();assert not m.summary()['complete']
    assert next(x for x in m.summary()['members'] if x['id']==b['id'])['state']=='missing'
    new=copy.deepcopy(mf);new['assignments']['GT Bawen']=b['id'];select('B');m.stage('offline',new);m.activate()
    with pytest.raises(ValueError):m.ingest(s)
    assert not m.summary()['complete']


def test_auto_assign_deterministic_and_preserves_groups(peers):
    select,a,b,mf,_=peers;select('A');seed('Pel. Merak, Pel. Indah Kiat, Cikuasa Atas')
    plan=m.auto_assign(mf);assert plan==m.auto_assign(mf)
    assert set(plan['assignments'].values())=={a['id'],b['id']}
    assert plan['assignments']['Cikuasa Atas']==plan['assignments']['Pel. Indah Kiat']==plan['assignments']['Pel. Merak, Pel. Indah Kiat, Cikuasa Atas']


def test_reject_shared_data_root_and_nonmember(peers):
    select,a,b,mf,_=peers;select('A')
    with pytest.raises(ValueError):m.stage('folder',mf,str(paths.data))
    select('C')
    with pytest.raises(ValueError):m.stage('offline',mf)


def test_signed_handoff_to_existing_queue_and_receipt(peers):
    select,a,b,mf,_=peers;select('A')
    e={'location':'Pel. Gilimanuk','date':'2026-11-30','time':'08:00','timezone':'WITA'}
    assert not m.offer('abcdefghijk',e,False)
    assert not m.offer('https://example.com',e,True)
    assert m.offer('abcdefghijk',e,True) and m.offer('abcdefghijk',e,True)
    assert m.status()['handoff']['pending']==1
    sent=m.snapshot();assert len(sent['body']['tasks'])==1
    select('B');assert m.ingest(sent)['accepted'];assert not m.ingest(sent)['accepted']
    row=db.query_one('SELECT * FROM source_video_jobs WHERE video_id=?',('abcdefghijk',))
    assert row['status']=='queued_source_discovery' and row['payload']['rights_confirmed'] is True
    assert row['payload']['report_metadata']['location']=='Pel. Gilimanuk'
    assert db.scalar('SELECT count(*) FROM source_video_jobs')==1
    receipt=m.snapshot();assert len(receipt['body']['receipts'])==1
    select('A');assert m.ingest(receipt)['accepted'];assert m.status()['handoff']['pending']==0
    assert m.status()['handoff']['acknowledged']==1
    assert m.snapshot()['body']['tasks']==[]


def test_signed_but_unowned_task_rejected(peers):
    select,a,b,mf,_=peers;select('A');assert m.offer('abcdefghijk',{'location':'Pel. Gilimanuk'},True)
    env=m.snapshot();env['body']['tasks'][0]['location']='Pel. Merak';env['hmac']=m._sign(env['body'],m.configuration())
    select('B');with_error=False
    with pytest.raises(ValueError):m.ingest(env)
    assert db.scalar('SELECT count(*) FROM source_video_jobs')==0


def test_loopback_api_origin_guard(peers):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes_multipc import router
    select,*_=peers;select('A');app=FastAPI();app.include_router(router)
    client=TestClient(app,base_url='http://127.0.0.1',client=('127.0.0.1',50000))
    assert client.get('/api/v2/multipc/status').status_code==200
    assert client.post('/api/v2/multipc/manifest/new',json={},headers={'Origin':'https://untrusted.example'}).status_code==403
    assert client.post('/api/v2/multipc/manifest/new',json={}).status_code==200
    assert client.get('/api/v2/multipc/summary').status_code==200
    assert TestClient(app,base_url='http://127.0.0.1',client=('10.0.0.2',50000)).get('/api/v2/multipc/status').status_code==403
    assert TestClient(app,base_url='http://untrusted.example',client=('127.0.0.1',50000)).get('/api/v2/multipc/status').status_code==403


def test_priority_slots_are_three_per_pc_and_follow_site_ownership(peers):
    select,a,b,mf,share=peers
    mf['priorities']={a['id']:['Pel. Merak'],b['id']:['Pel. Gilimanuk']}
    select('A');m.stage('folder',mf,str(share));m.activate()
    assert m.priority_rank('Pel. Merak')==0
    assert m.priority_rank('Pel. Indah Kiat')==0  # same compound owner group
    assert m.priority_rank('Pel. Gilimanuk')==99
    too_many=copy.deepcopy(mf);too_many['priorities'][a['id']]=['Pel. Merak','Pel. Indah Kiat','Cikuasa Atas','Pel. Wika Beton']
    with pytest.raises(ValueError):m.validate_manifest(too_many)
    wrong_owner=copy.deepcopy(mf);wrong_owner['priorities'][a['id']]=['Pel. Gilimanuk']
    with pytest.raises(ValueError):m.validate_manifest(wrong_owner)


def test_throughput_counts_only_unique_registered_nodes_not_project_owner_group(peers):
    from app.services.monitoring_dashboard import throughput
    select,a,b,mf,share=peers;select('A')
    mf['priorities']={a['id']:['Pel. Merak, Pel. Indah Kiat, Cikuasa Atas'],b['id']:['Pel. Gilimanuk']}
    m.stage('folder',mf,str(share));m.activate()
    now=db.now_iso()
    v1=seed('Pel. Merak');v2=seed('Pel. Merak');v3=seed('Pel. Indah Kiat')
    for vid in (v1,v2,v3):
        db.insert('analysis_jobs',{'video_id':vid,'status':'done','started_at':now,'finished_at':now})
    result=throughput()
    # Pel. Indah Kiat is not yet in the operator's 92-node/custom registry;
    # Multi-PC ownership grouping does not implicitly register a new monitoring node.
    assert result['unique_nodes_processed']==1
    assert result['target_nodes']==24
    assert result['minimum_target_nodes']==20
    assert result['max_possible_nodes']==24


def test_auto_assign_populates_at_most_three_priority_projects_per_member(monkeypatch):
    from app.services import monitoring_dashboard as md, project_catalog
    import uuid
    ids=[uuid.uuid4().hex for _ in range(3)]
    manifest={'schema':1,'cluster_id':uuid.uuid4().hex,'secret':'a'*64,
              'members':{ids[0]:'PC A',ids[1]:'PC B',ids[2]:'PC C'},
              'coordinator':ids[0],'unassigned_owner':ids[0],'assignments':{},'priorities':{}}
    config={'nodes':[],'priority':['Pelabuhan Merak'],'critical':[],'aliases':{},'timezone':'Asia/Jakarta'}
    projects=[{'id':i,'name':f'Project {i}','location_name':name,'points':[name]} for i,name in enumerate(
        ['Pelabuhan Merak','Pelabuhan Ketapang','Pelabuhan Gilimanuk','Pelabuhan Bakauheni','Pelabuhan Ciwandan','Pelabuhan Tanjungwangi'],1)]
    monkeypatch.setattr(md,'config',lambda:config)
    monkeypatch.setattr(md,'lookup',lambda _cfg:(['Pelabuhan Merak','Pelabuhan Ketapang','Pelabuhan Gilimanuk','Pelabuhan Bakauheni','Pelabuhan Ciwandan','Pelabuhan Tanjungwangi'],{}))
    monkeypatch.setattr(project_catalog,'catalog',lambda:projects)
    result=m.auto_assign(manifest)
    assert set(result['priorities'])==set(ids)
    assert all(len(values)<=3 for values in result['priorities'].values())
    assert sum(map(len,result['priorities'].values()))<=9
    m.validate_manifest(result)


def test_manifest_stage_refuses_local_active_analysis(peers):
    select,a,b,mf,share=peers;select('A')
    video=seed('Pel. Merak');now=db.now_iso()
    db.insert('analysis_jobs',{'video_id':video,'status':'running','started_at':now})
    with pytest.raises(ValueError,match='hentikan pekerjaan aktif'):
        m.stage('folder',mf,str(share))
