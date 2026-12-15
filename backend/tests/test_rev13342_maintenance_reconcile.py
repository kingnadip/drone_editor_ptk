import time, sqlite3, json
from pathlib import Path
import pytest
from app.core.config import paths
from app.database import db
from app.services import multipc as m, multipc_reconcile as rec, maintenance_service as maint
from test_rev1334_multipc import peers, seed


def test_progress_recommendation_nonowner_and_no_delete(peers):
    select,a,b,mf,share=peers
    select('A');v=seed('Pel. Gilimanuk');p=paths.data/'PRIVATE.mp4';p.write_bytes(b'original')
    db.insert('analysis_jobs',{'video_id':v,'status':'done','started_at':db.now_iso()})
    one=m.snapshot('2026-11-30');assert one['body']['duplicate_claims']['items'][0]['stage']==2
    assert 'PRIVATE.mp4' not in json.dumps(one)
    select('B');v=seed('Pel. Gilimanuk');(paths.data/'PRIVATE.mp4').write_bytes(b'copy')
    two=m.snapshot('2026-11-30');m.ingest(one)
    result=m.summary('2026-11-30')['reconciliation']['duplicates'][0]
    assert result['preferred']==a['id'] and result['assigned']==b['id']
    assert result['state']=='reassignment_recommended' and not result['automatic_delete']
    assert m.video_allowed(v)  # no unilateral failover
    assert (paths.data/'PRIVATE.mp4').read_bytes()==b'copy'
    select('A');m.ingest(two);assert p.read_bytes()==b'original'


def test_missing_or_active_does_not_authorize_transfer(peers):
    select,a,b,mf,_=peers;select('A');cfg=m.configuration()
    claim={'video':'abcdefghijk','location':'Pel. Gilimanuk','stage':2,'progress':99,'active':False}
    entries={a['id']:{'created':time.time(),'duplicate_claims':{'complete':True,'items':[claim,claim]}}}
    r=rec.report(entries,cfg);assert not r['complete_evidence'];assert r['duplicates'][0]['preferred'] is None
    entries[b['id']]={'created':time.time(),'duplicate_claims':{'complete':True,'items':[{**claim,'active':True}]}}
    assert rec.report(entries,cfg)['duplicates'][0]['state']=='active_work_preserved'


def test_reject_conflicting_id_and_invalid_claim():
    assert rec.video_identity({'metadata':{'video_id':'abcdefghijk'},'source_meta':{'youtube_id':'12345678901'}}) is None
    with pytest.raises(ValueError):rec.validate({'complete':True,'items':[{'video':'bad'}]})


def test_backup_budget_preserves_original_and_existing_files(tmp_path):
    source=tmp_path/'source.sqlite3';target=tmp_path/'backup.sqlite3'
    with sqlite3.connect(source) as c:c.execute('CREATE TABLE evidence(x)');c.execute('INSERT INTO evidence VALUES(1)')
    important=tmp_path/'important.partial';important.write_bytes(b'keep')
    with pytest.raises(TimeoutError):maint.backup_database(source,target,budget=0)
    assert not target.exists() and important.read_bytes()==b'keep'
    assert source.exists() and list(tmp_path.glob('backup.sqlite3.*.partial'))==[]
    assert maint.backup_database(source,target)
    before=target.read_bytes();assert not maint.backup_database(source,target);assert target.read_bytes()==before


def test_maintenance_single_db_per_tick_and_defers_active(peers,monkeypatch):
    select,a,b,mf,_=peers;select('A')
    from app.core.uaip import admission,store
    store.db_path().parent.mkdir(parents=True,exist_ok=True)
    with sqlite3.connect(store.db_path()) as c:c.execute('CREATE TABLE IF NOT EXISTS example(x)')
    # Test does not require actual disk capacity or Telegram.
    monkeypatch.setattr(maint.shutil,'disk_usage',lambda _:type('D',(),{'free':100*1024**3})())
    monkeypatch.setattr(maint,'_notify',lambda _:None)
    first=maint.run_maintenance();assert len(first['backups'])==1 and first['files_removed']==0
    second=maint.run_maintenance();assert len(second['backups'])==2
    with admission.maintenance_slot() as ok:
        assert ok
        # Add another eligible database.
        p=paths.data/'intelligence/shared_ai/visual_evidence.sqlite3';p.parent.mkdir(parents=True,exist_ok=True)
        with sqlite3.connect(p) as c:c.execute('CREATE TABLE example(x)')
        r=maint.run_maintenance();assert r['status']=='deferred_production' and 'visual_evidence' in r['pending']


def test_no_false_ack_on_failed_deterministic_job(peers):
    select,a,b,mf,_=peers;select('A');assert m.offer('abcdefghijk',{'location':'Pel. Gilimanuk'},True)
    snap=m.snapshot();select('B')
    import hashlib
    jid='cluster_'+hashlib.sha256(b'abcdefghijk').hexdigest()[:24];now=db.now_iso()
    db.get_conn().execute('INSERT INTO source_video_jobs VALUES(?,?,?,?,?,?)',(jid,'abcdefghijk','failed','{}',now,now))
    m.ingest(snap);assert m.status()['handoff']['received']==0


def test_failed_atomic_write_only_removes_new_partial(tmp_path,monkeypatch):
    unrelated=tmp_path/'unrelated.partial';unrelated.write_bytes(b'keep')
    monkeypatch.setattr(m.os,'replace',lambda *_:(_ for _ in ()).throw(OSError('network')))
    with pytest.raises(OSError):m._atomic(tmp_path/'out.json',{'x':1})
    assert list(tmp_path.iterdir())==[unrelated] and unrelated.read_bytes()==b'keep'


def test_disk_guard_no_emergency_deletion(tmp_path,monkeypatch):
    from app.downloader import ytdlp
    important=tmp_path/'user.mp4';important.write_bytes(b'keep')
    monkeypatch.setattr(ytdlp.shutil,'disk_usage',lambda _:type('D',(),{'free':9*1024**3})())
    with pytest.raises(ytdlp.DownloadFailedError) as error:ytdlp.ensure_download_headroom(tmp_path)
    assert error.value.retryable and error.value.retry_after_seconds==900
    assert important.read_bytes()==b'keep'


def test_unowned_waiting_batch_does_not_starve_background(peers):
    select,a,b,mf,_=peers;select('A');v=seed('Pel. Gilimanuk')
    from app.core.uaip import admission
    video=db.get('source_videos',v);p=db.get('projects',video['project_id']);now=db.now_iso()
    batch=db.insert('batch_jobs',{'project_id':p['id'],'name':'existing','template_code':p['template_code'],'final_duration':30,'trip_mode':'outbound','concurrency':1,'status':'queued','created_at':now})
    item=db.insert('batch_items',{'batch_id':batch,'video_id':v,'status':'waiting','progress':.7})
    assert not admission.production_pending()
    db.update('batch_items',item,{'status':'analyzing'})
    assert admission.production_pending()


def test_draft_progress_owner_dominates_group_and_does_not_activate(peers):
    select,a,b,mf,_=peers;select('A');cfg=m.configuration()
    def claim(vid,stage):return {'video':vid,'location':'Pel. Gilimanuk','stage':stage,'progress':90,'active':False}
    x='a'*64;y='b'*64
    def entry(items):return {'created':time.time(),'duplicate_claims':{'complete':True,'items':items}}
    entries={a['id']:entry([claim(x,3),claim(y,2)]),b['id']:entry([claim(x,1),claim(y,1)])}
    draft=rec.suggest_manifest(entries,cfg);assert draft['changes'][0]['to']==a['id']
    assert draft['manifest']['assignments']['Pel. Gilimanuk']==a['id']
    assert cfg['manifest']['assignments']['Pel. Gilimanuk']==b['id']
    entries[b['id']]=entry([claim(x,1),claim(y,3)])
    assert not rec.suggest_manifest(entries,cfg)['changes']
    entries[b['id']]=entry([claim(x,1),claim(y,1),claim('c'*64,3)])
    assert not rec.suggest_manifest(entries,cfg)['changes']
    entries.pop(b['id'])
    with pytest.raises(ValueError):rec.suggest_manifest(entries,cfg)
