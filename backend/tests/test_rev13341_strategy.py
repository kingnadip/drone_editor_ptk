from datetime import datetime,date,time,timezone,timedelta
import json,uuid
import pytest
from app.core.config import paths
from app.database import db
from app.services import strategy_postgres as s,multipc as m

@pytest.fixture
def local(monkeypatch,tmp_path):
    old=paths.data
    def select(name):
        db.close_thread_conn();monkeypatch.setenv('ADT_DATA_DIR',str(tmp_path/name));monkeypatch.setenv('DVP_UAIP_DB',str(tmp_path/name/'control.sqlite3'));paths.refresh();db.init_db()
    select('A');monkeypatch.setattr(s,'_crypt',lambda v,protect:bytes(x^0x42 for x in v));s._STOP.clear()
    yield select
    db.close_thread_conn();monkeypatch.setenv('ADT_DATA_DIR',str(old));paths.refresh()


def config(**kw):
    return dict(host='db.example.test',port=5432,database='testdb',username='readonly',password='testing-secret',sslmode='require',interval=60,days=7,date_from='2026-04-01',date_to='2026-04-07',enabled=False,rights_confirmed=False,**kw) if not kw else {**config(),**kw}


def row(**kw):
    return {**dict(id=uuid.UUID('00000000-0000-4000-8000-000000000001'),tanggal=datetime(2026,4,7),jam=time(6,15),waktu=datetime(2026,4,7,5,15,tzinfo=timezone(timedelta(hours=7))),link_live=r'https\://youtube.com/live/testVid0001?feature=share',video_id='testVid0001',nama_lokasi='Pel. Gilimanuk',lokasi='Pel. Gilimanuk',video_title='PEL. GILIMANUK - BALI | 06.15 WITA',id_lokasi_livestreaming=6,deleted_at=None),**kw}

MASTER=[dict(id=6,nama_lokasi='Pel. Gilimanuk',latitude=-8.1619244,longitude=114.4370341),dict(id=1,nama_lokasi='Pel. Merak',latitude=-5.9296279,longitude=105.9943078)]

class Result:
    def __init__(self,rows):self.rows=rows
    def fetchall(self):return self.rows
    def fetchone(self):return self.rows[0]
class Fake:
    def __init__(self,rows):self.rows=rows;self.calls=[];self.read_only=False
    def __enter__(self):return self
    def __exit__(self,*a):pass
    def execute(self,q,args=()):
        assert self.read_only
        self.calls.append((q,args))
        assert q.startswith(('SELECT','SHOW'))
        return Result([{'transaction_read_only':'on'}] if q.startswith('SHOW') else MASTER if q==s.MASTER_SQL else self.rows)

def test_normalize_wita_and_escaped_url():
    p=s.normalize_video(row());assert p['video_id']=='testVid0001' and p['event']['timezone']=='WITA' and p['event']['time']=='06:15'
    assert s.normalize_video(row(link_live='https://evil.test/live/testVid0001'))['video_id'] is None
    assert s.normalize_video(row(video_id='abcdefghijk'))['video_id'] is None
    assert s.normalize_video(row(deleted_at=datetime.now()))['deleted']


def test_save_no_secret_status_and_host_change(local):
    with pytest.raises(ValueError): s._validate(config(interval=1200))
    with pytest.raises(ValueError): s._validate(config(interval=3600))
    assert s._validate(config())['interval']==60
    s.save(config());assert 'testing-secret' not in s._file().read_text();assert 'encrypted_password' not in json.dumps(s.status())
    legacy=json.loads(s._file().read_text(encoding='utf8'));legacy['interval']=1200;s._file().write_text(json.dumps(legacy),encoding='utf8')
    assert s._read()['interval']==60
    assert s._credentials()[1]=='testing-secret'
    with pytest.raises(ValueError):s.save(config(host='another.example.test',password=''))
    with pytest.raises(ValueError):s.save(config(sslmode='disable'))


def test_read_only_preview_no_writes(local,monkeypatch):
    f=Fake([row()]);monkeypatch.setattr(s,'_connect',lambda *a:f)
    r=s.test_connection(config());assert r['ok'] and r['sample_count']==1 and not s._file().exists()
    assert len(f.calls)==3 and f.calls[2][1]==(datetime(2026,4,1),datetime(2026,4,8))
    assert db.scalar('SELECT count(*) FROM source_video_jobs')==0


def test_sync_metadata_authorization_dedup_master_and_soft_delete(local,monkeypatch):
    monkeypatch.setattr(s,'FALLBACK_RECONCILE_SECONDS',0)
    from app.api import routes_sources
    monkeypatch.setattr(routes_sources,'_schedule_report_video_job',lambda job_id:True)
    f=Fake([row()]);monkeypatch.setattr(s,'_connect',lambda *a:f);s.save(config())
    assert s.sync_once()['states']=={'metadata_only':1};assert db.scalar('SELECT count(*) FROM source_video_jobs')==0
    master={s._name_key(item['name']):item for item in s.master_rows()}
    assert master[s._name_key('Pelabuhan Gilimanuk - Bali')]['lon']==114.4370341
    assert master[s._name_key('Pel. Merak')]['lat']==-5.9296279
    s.save(config(rights_confirmed=True,password=''));assert s.sync_once()['states']=={'queued':1}
    assert s.sync_once()['states']=={'existing_job':1};assert db.scalar('SELECT count(*) FROM source_video_jobs')==1
    f.rows=[row(deleted_at=datetime.now())];assert s.sync_once()['states']=={'source_deleted':1};assert db.scalar('SELECT count(*) FROM source_video_jobs')==1
    assert len(s.status()['inbox_counts'])==1


def test_keyset_cursor_persist_and_reset(local,monkeypatch):
    f=Fake([row(id=uuid.UUID(int=i+1),video_id=None,link_live=None) for i in range(500)]);monkeypatch.setattr(s,'_connect',lambda *a:f);s.save(config())
    first=s.sync_once();assert not first['scan_complete'] and first['pages']==2 and first['rows']==1000
    f.rows=[];assert s.sync_once()['scan_complete']
    assert '(s."tanggal",s."id") >' in f.calls[-1][0];assert len(f.calls[-1][1])==4
    before_calls=len(f.calls)
    third=s.sync_once()
    assert third['sync_mode']=='idle_cached' and third['pages']==0
    # A completed full-window scan is not restarted on every five-minute poll.
    assert len(f.calls)==before_calls
    assert not any('(s."tanggal",s."id") >' in query for query,_args in f.calls[before_calls:])


def test_multipc_coordinator_sync_and_master(local,monkeypatch):
    from app.api import routes_sources
    monkeypatch.setattr(routes_sources,'_schedule_report_video_job',lambda job_id:True)
    a=m.identity();mf=m.new_manifest();local('B');b=m.identity();mf['members'][b['id']]='B';mf['assignments']={'Pel. Gilimanuk':b['id']}
    local('A');m.stage('offline',mf);m.activate();s.save(config(rights_confirmed=True));f=Fake([row()]);monkeypatch.setattr(s,'_connect',lambda *a:f)
    assert s.sync_once()['states']=={'offered':1};env=m.snapshot();assert len(env['body']['strategy_master'])==2
    assert 'testing-secret' not in json.dumps(env) and 'db.example.test' not in json.dumps(env)
    local('B');m.stage('offline',mf);m.activate();assert s.sync_once()['reason']=='coordinator_only';assert m.ingest(env)['accepted']
    assert db.scalar('SELECT count(*) FROM source_video_jobs')==1
    received={s._name_key(item['name']):item for item in s.master_rows()}
    assert received[s._name_key('Pel. Gilimanuk')]['lat']==-8.1619244
    assert not m.ingest(env)['accepted']
    old=env['body']['seq'];c=db.get_conn();s.receive_master(c,[],env['body']['epoch'],old-1);assert len(s.master_rows())==2


def test_api_local_origin_and_redaction(local,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes_strategy import router
    app=FastAPI();app.include_router(router);client=TestClient(app,base_url='http://127.0.0.1',client=('127.0.0.1',1234))
    assert client.post('/api/v2/strategy/configure',json=config(),headers={'Origin':'https://evil.test'}).status_code==403
    assert client.post('/api/v2/strategy/configure',json=config()).status_code==200
    assert 'testing-secret' not in client.get('/api/v2/strategy/status').text
    def fail(*a):raise RuntimeError('secret in raw driver error testing-secret')
    monkeypatch.setattr(s,'_connect',fail);r=client.post('/api/v2/strategy/test',json=config());assert not r.json()['ok'] and 'testing-secret' not in r.text
    assert TestClient(app,base_url='http://127.0.0.1',client=('10.0.0.2',50000)).get('/api/v2/strategy/status').status_code==403


def test_existing_downloader_video_prevents_duplicate(local,monkeypatch):
    from test_rev1334_multipc import seed
    v=seed('Pel. Gilimanuk')
    db.update('source_videos',v,{'source_meta_json':{'video_id':'testVid0001'}})
    f=Fake([row()]);monkeypatch.setattr(s,'_connect',lambda *a:f);s.save(config(rights_confirmed=True))
    assert s.sync_once()['states']=={'existing_video':1}
    assert db.scalar('SELECT count(*) FROM source_video_jobs')==0


def test_strategy_sync_schedules_existing_youtube_one_shot_worker(local,monkeypatch):
    from app.api import routes_sources
    scheduled=[]
    monkeypatch.setattr(routes_sources,'_schedule_report_video_job',lambda job_id:scheduled.append(job_id) or True)
    f=Fake([row()]);monkeypatch.setattr(s,'_connect',lambda *a:f);s.save(config(rights_confirmed=True))
    result=s.sync_once()
    assert result['queued_jobs']==1 and result['scheduled_jobs']==1
    assert len(scheduled)==1 and scheduled[0].startswith('strategy_')
    payload=json.loads(db.query_one('SELECT payload_json AS payload FROM source_video_jobs WHERE job_id=?',(scheduled[0],))['payload'])
    assert payload['source']=='strategy_postgresql' and payload['rights_confirmed'] is True
    assert payload['report_metadata']['location']=='Pelabuhan Gilimanuk'


def test_multipc_manifest_draft_is_content_addressed_and_persistent(local):
    manifest=m.new_manifest()
    first=m.save_manifest_draft(manifest)
    loaded=m.load_manifest_draft()
    assert loaded['exists'] and loaded['manifest']==manifest
    same=m.save_manifest_draft(manifest)
    assert same['revision']==first['revision'] and same['sha256']==first['sha256']
    changed={**manifest,'members':{**manifest['members'],manifest['coordinator']:'Renamed Coordinator'}}
    second=m.save_manifest_draft(changed)
    assert second['revision']==first['revision']+1
    assert m.load_manifest_draft()['sha256']==second['sha256']
    history=list((m._root()/'manifest-history').glob('*.json'))
    assert len(history)==2


def test_strategy_inbox_snapshots_and_first_dispatch_state_survive_rescan(local,monkeypatch):
    monkeypatch.setattr(s,'FALLBACK_RECONCILE_SECONDS',0)
    from app.api import routes_sources
    monkeypatch.setattr(routes_sources,'_schedule_report_video_job',lambda job_id:True)
    f=Fake([row()]);monkeypatch.setattr(s,'_connect',lambda *a:f);s.save(config(rights_confirmed=True))
    assert s.sync_once()['states']=={'queued':1}
    first=s.status()['recent'][0]
    assert first['state']=='queued' and first['source_revisions']==1
    assert s.sync_once()['states']=={'existing_job':1}
    repeated=s.status()['recent'][0]
    assert repeated['state']=='queued' and repeated['source_revisions']==1
    f.rows=[row(video_title='PEL. GILIMANUK - BALI | 06.15 WITA · revised metadata')]
    s.sync_once()
    revised=s.status()['recent'][0]
    assert revised['state']=='queued' and revised['source_revisions']==2
    assert revised['pipeline_status'] is None or revised['pipeline_status']=='queued_source_discovery'
    assert s.status()['inbox_revision_count']==2


def test_manifest_draft_api_persists_new_and_assignment_suggestions(local):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes_multipc import router
    app=FastAPI();app.include_router(router)
    client=TestClient(app,base_url='http://127.0.0.1',client=('127.0.0.1',1234))
    created=client.post('/api/v2/multipc/manifest/new',json={})
    assert created.status_code==200
    manifest=created.json()['manifest']
    assert client.get('/api/v2/multipc/manifest/draft').json()['manifest']==manifest
    assigned=client.post('/api/v2/multipc/manifest/assign',json=manifest)
    assert assigned.status_code==200
    assert client.get('/api/v2/multipc/manifest/draft').json()['manifest']==assigned.json()['manifest']



def test_strategy_database_exact_event_duplicate_is_held_before_download(local, monkeypatch):
    from datetime import datetime, time, timezone, timedelta
    import uuid
    from app.services import strategy_postgres as strategy
    from app.api import routes_sources

    def strategy_row(ident, video_id):
        return {
            "id": uuid.UUID(int=ident), "tanggal": datetime(2026, 4, 7), "jam": time(6, 15),
            "waktu": datetime(2026, 4, 7, 5, 15, tzinfo=timezone(timedelta(hours=7))),
            "link_live": f"https://youtube.com/live/{video_id}", "video_id": video_id,
            "nama_lokasi": "Pel. Gilimanuk", "lokasi": "Pel. Gilimanuk",
            "video_title": "PEL. GILIMANUK - BALI | 06.15 WITA", "id_lokasi_livestreaming": 6,
            "deleted_at": None,
        }

    from test_rev13341_strategy import Fake, config
    scheduled=[]
    monkeypatch.setattr(routes_sources, "_schedule_report_video_job", lambda job_id: scheduled.append(job_id) or True)
    fake=Fake([strategy_row(1,"testVid0001"),strategy_row(2,"testVid0002")])
    monkeypatch.setattr(strategy,"_connect",lambda *a:fake)
    strategy.save(config(rights_confirmed=True))
    result=strategy.sync_once()
    assert result["states"] == {"queued":1,"duplicate_review_pending":1}
    assert db.scalar("SELECT count(*) FROM source_video_jobs")==1
    assert len(scheduled)==1
    review=strategy.list_duplicate_reviews()
    assert review["counts"]["pending"]==1
    item=review["items"][0]
    assert item["candidate_video_id"]=="testVid0002" and item["existing_video_id"]=="testVid0001"
    assert item["event_date"]=="2026-04-07" and item["event_time"]=="06:15"


def test_strategy_database_duplicate_operator_approval_releases_persisted_job(local, monkeypatch):
    from datetime import datetime, time, timezone, timedelta
    import uuid
    from app.services import strategy_postgres as strategy
    from app.api import routes_sources
    from test_rev13341_strategy import Fake, config

    rows=[
        {"id":uuid.UUID(int=11),"tanggal":datetime(2026,4,7),"jam":time(6,15),"waktu":datetime(2026,4,7,5,15,tzinfo=timezone(timedelta(hours=7))),"link_live":"https://youtube.com/live/testVid0001","video_id":"testVid0001","nama_lokasi":"Pel. Gilimanuk","lokasi":"Pel. Gilimanuk","video_title":"PEL. GILIMANUK | 06.15 WITA","id_lokasi_livestreaming":6,"deleted_at":None},
        {"id":uuid.UUID(int=12),"tanggal":datetime(2026,4,7),"jam":time(6,15),"waktu":datetime(2026,4,7,5,15,tzinfo=timezone(timedelta(hours=7))),"link_live":"https://youtube.com/live/testVid0002","video_id":"testVid0002","nama_lokasi":"Pel. Gilimanuk","lokasi":"Pel. Gilimanuk","video_title":"PEL. GILIMANUK | 06.15 WITA","id_lokasi_livestreaming":6,"deleted_at":None},
    ]
    scheduled=[]
    monkeypatch.setattr(routes_sources,"_schedule_report_video_job",lambda job_id:scheduled.append(job_id) or True)
    monkeypatch.setattr(strategy,"_connect",lambda *a:Fake(rows))
    strategy.save(config(rights_confirmed=True))
    strategy.sync_once()
    review=strategy.list_duplicate_reviews()["items"][0]
    result=strategy.decide_duplicate_review(review["id"],"approve","Pengecekan manual menyatakan video ini perlu diproses.")
    assert result["status"]=="approved" and result["dispatch_state"]=="queued"
    assert db.scalar("SELECT count(*) FROM source_video_jobs")==2
    assert len(scheduled)==2


def test_strategy_source_primary_key_accepts_institutional_integer_ids():
    payload=s.normalize_video(row(id=123456))
    assert payload['source_id']=='123456'
    assert payload['video_id']=='testVid0001'


def test_strategy_timestamp_event_date_is_converted_to_wib_calendar_day():
    utc_midnight=datetime(2026,4,6,17,30,tzinfo=timezone.utc)
    payload=s.normalize_video(row(tanggal=utc_midnight))
    assert payload['event']['date']=='2026-04-07'
    payload=s.normalize_video(row(tanggal='2026-04-06T17:30:00Z'))
    assert payload['event']['date']=='2026-04-07'
