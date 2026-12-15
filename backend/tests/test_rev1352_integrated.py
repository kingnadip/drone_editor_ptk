from pathlib import Path
import hashlib,json,subprocess,shutil
from PIL import Image
import pytest
from app.services import strategy_postgres as s,job_registry as jr,project_transfer as pt,cluster_continuity as cc
from app.compiler import briefing,store,media,render_history,render
from app.api import routes_sources as sources
from app.database import db
from test_rev13341_strategy import local,row,config,Fake
from test_rev134_daily_monitoring import workspace
from test_rev1351_progressive_continuity import settings

def test_same_canonical_naming_and_clock(local):
    r=row(tanggal=__import__('datetime').date(2025,2,2),video_title='Pelabuhan Gilimanuk | 02.02.2025 | 06:15 WITA | Lancar',kondisi_lalu_lintas='Lancar')
    p=s.normalize_video(r);item={'title':r['video_title'],'video_id':p['video_id'],'report_metadata':p['event']}
    sources._apply_canonical_youtube_identity(item,{'report_metadata':p['event']})
    assert item['standard_filename']==p['naming']['standard_filename']
    assert item['standard_filename'].startswith('02.02_06.15_') and item['standard_filename'].endswith('_Lancar.mp4')
    assert p['event']['traffic']=='Lancar'
    from app.services.monitoring_intelligence import _parse_time
    assert _parse_time('02.02.2025')==(None,None)

def test_strategy_progress(local,monkeypatch):
    s.save(config(rights_confirmed=True));monkeypatch.setattr(s,'_connect',lambda *a:Fake([row()]));monkeypatch.setattr(sources,'_schedule_report_video_job',lambda j:True)
    synced=s.sync_once();assert synced['ok']
    assert {'postgres_total_ms','local_import_ms','job_dispatch_ms','total_ms'} <= set(synced['timings_ms'])
    p=s.status()['progress'];assert p['registered']==1 and p['waiting']==1
    db.execute("UPDATE source_video_jobs SET status='downloaded'");p=s.status()['progress'];assert p['downloaded']==1 and p['download_percent']==100

def test_registry_lease_fence_and_idempotency(workspace):
    a,b='a'*32,'b'*32;cfg={'epoch':'x','mode':'folder','self':a,'manifest':{'coordinator':a,'members':{a:'A',b:'B'}}}
    def call(op,actor=a,now=100,**kw):return jr.process(cfg,{'op':op,'actor':actor,'request_id':kw.pop('rid',__import__('uuid').uuid4().hex),'job_id':'job',**kw},now=now)
    m='a'*64;call('register',project='p1',manifest=m);first=call('claim',manifest=m,rid='claim1');assert first['fence']==1
    assert call('claim',manifest=m,rid='claim1')['fence']==1
    with pytest.raises(ValueError):call('claim',manifest=m,now=110)
    second=call('claim',manifest=m,now=221);assert second['fence']==2
    with pytest.raises(ValueError):call('checkpoint',now=222,fence=1,checkpoint=m)
    assert call('checkpoint',now=222,fence=2,checkpoint=m)['checkpoint']==m
    assert call('finish',now=223,fence=2,checkpoint=m)['state']=='done'
    with pytest.raises(ValueError):call('claim',manifest=m,now=500)

def test_resume_transfer_prefix(workspace):
    src=workspace/'src.png';src.write_bytes(b'abc'*10000);dest=workspace/'dest.png';sha=hashlib.sha256(src.read_bytes()).hexdigest();tmp=dest.with_name('.'+dest.name+'.'+sha+'.partial');tmp.write_bytes(src.read_bytes()[:4000]);assert pt._safe_copy(src,dest,sha)==(sha,30000);assert dest.read_bytes()==src.read_bytes() and not tmp.exists()

def test_render_history_survives_restart(workspace):
    j={'id':'r1','project_id':'p1','status':'running','progress':.42};render_history.save(j);assert render_history.rows('p1')[0]['status']=='interrupted';assert render_history.rows('p1')[0]['progress']==.42
    j.update(status='done',progress=1);render_history.save(j);assert render_history.rows('p1')[0]['status']=='done'

@pytest.mark.parametrize('mode,count',[('quad',4),('pip',2),('highlights',3),('briefing',1)])
def test_briefing_modes_real_assets(workspace,monkeypatch,mode,count):
    # Actual images, actual project normalization, same compiler planning and renderer.
    src=workspace/'source.png';Image.new('RGB',(160,90),'#3a5680').save(src)
    entry={'id':'m1','kind':'image','name':'footage.png','path':str(src),'width':160,'height':90,'has_audio':False};store.put_media(entry)
    def fake(node,day,s,*args,**kw):
        p=store.blank_project();p['settings']['daily_snapshot']={'settings':{'official_statistics':{'passengers':0,'vehicles':12,'source':'Fixture','coverage':'24 jam'}},'slots':[]};p['media']=[entry];p['clips']=[{'id':'c1','track':'V1','media_id':'m1','start':0,'duration':s['seconds']}];return p,1
    monkeypatch.setattr(briefing.daily_bridge,'make_project',fake);monkeypatch.setattr(media._bg,'submit',lambda *a,**k:None)
    opts={**settings(),'opening':1,'closing':0,'institutional':{'reference_date':'2025-12-25'}}
    r=briefing.make(mode,[('GT Cilegon Timur','2025-12-19',i) for i in range(count)],opts);p=store.get_project(r['id']);assert r['actual_clips']==count and r['thumbnail_url'];assert len([c for c in p['clips'] if c['track'].startswith('V')])==count
    w=workspace/'plan';w.mkdir();plan=render.comparison_plan(p,{'resolution':'source','fps':30,'quality':'high'},{},w);assert len(plan['segments'])==(count if mode=='highlights' else 1)+1

    if mode=='quad' and __import__('os').environ.get('DVP_TEST_BRIEFING_RENDER')=='1':
        target=workspace/'quad.mp4';code,err=render.run_comparison_plan(plan,target,lambda _:None,lambda:False);assert code==0,err;assert target.is_file() and target.stat().st_size>1000
