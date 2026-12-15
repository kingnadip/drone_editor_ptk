import copy, json, shutil, subprocess, time
from pathlib import Path
from datetime import datetime
import pytest
from app.services import daily_monitoring as dm, multipc as mp, cluster_continuity as cc, project_transfer as pt
from app.compiler import store,media
from test_rev134_daily_monitoring import workspace
from test_rev1334_multipc import peers

NODE='GT Cilegon Timur';DAY='2026-11-30'
def settings():return {'seconds':5,'resolution':'720p','strict':False,'progressive':True,'title':'UAIP','accent':'#38bdf8','panel':'#091423','secondary':'#4a586b','style':'classic','encoder':'cpu','opening':0,'closing':0}

def test_real_progressive_2_to_3_and_failed_update(workspace,monkeypatch):
    if not shutil.which('ffmpeg'):pytest.skip('FFmpeg unavailable')
    source=workspace/'source.mp4'
    subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=blue:s=320x180:r=30','-t','5','-threads','1','-c:v','libx264','-pix_fmt','yuv420p',str(source)],check=True)
    folder=dm._folder(NODE,DAY);folder.mkdir(parents=True)
    def groups(hours):return {(NODE,DAY,h):{'a':{'id':h+1,'time':f'{DAY}T{h:02d}:00:00+07:00','path':str(source),'exported':False,'processing':False,'failed':False}} for h in hours}
    def run(id,hours):
        job={'id':id*32,'status':'queued','progress':0,'actual_clips':0};dm.render(NODE,DAY,job,settings(),folder,None,None,groups(hours));return job
    a=run('a',[4,8]);assert a['status']=='done',a
    old=folder/('a'*32)/'published.mp4';assert old.is_file() and dm.output(NODE,DAY)==old
    assert abs(dm._duration(old)-10)<.2
    encodes=[];original=dm._encode
    def count(*a,**k):encodes.append(a[4]);return original(*a,**k)
    monkeypatch.setattr(dm,'_encode',count)
    b=run('b',[1,4,8]);assert b['status']=='done',b
    new=dm.output(NODE,DAY);assert new.parent.name=='b'*32 and not old.exists()
    assert len(encodes)==1 and abs(dm._duration(new)-15)<.2
    record=dm._read(new.parent/'manifest.json');assert [v['hour'] for v in record['slots']]==[1,4,8]
    assert record['master_sha256']==dm._digest_file(new) and source.exists()
    # A missing previously published hour may not replace a verified output.
    c=run('c',[1,4]);assert c['status']=='failed' and dm.output(NODE,DAY)==new
    assert dm._digest_file(new)==record['master_sha256']
    # An encoding/QA failure never deletes the prior master.
    def fail(*a,**kw):raise RuntimeError('simulated FFmpeg failure')
    monkeypatch.setattr(dm,'_encode',fail)
    d=run('d',[1,4,8,10]);assert d['status']=='failed' and new.exists()
    assert len(dm.versions(NODE,DAY))==1
    # Optional long integration test (720p × 24 actual clips).
    import os
    if os.environ.get('DVP_TEST_LONG')=='1':
        monkeypatch.setattr(dm,'_encode',original);e=run('e',list(range(24)))
        assert e['status']=='done' and e['complete'] and e['actual_clips']==24,e
        final=dm.output(NODE,DAY);assert not new.exists() and abs(dm._duration(final)-120)<.2
        assert len(dm.versions(NODE,DAY))==1


def test_progressive_scheduler_change_detection_and_retry(workspace,monkeypatch):
    source=workspace/'source.mp4';source.write_bytes(b'clip')
    dm.save_template(settings(),name='default');dm.configure_scheduler(True,2,'default',True,2,7)
    group={(NODE,DAY,h):{'a':{'id':h+1,'time':f'{DAY}T{h:02d}:00:00+07:00','path':str(source),'exported':False,'processing':False,'failed':False}} for h in [4,8]}
    monkeypatch.setattr(dm,'_records',lambda *a:(group,0,0));calls=[]
    monkeypatch.setattr(dm,'submit',lambda *a,**kw:calls.append(kw))
    now=datetime(2026,12,1,1);assert dm.schedule_tick(now);sig=calls[-1]['input_signature']
    folder=dm._folder(NODE,DAY);dm._write(folder/'job.json',{'id':'a'*32,'status':'done','input_signature':sig})
    assert not dm.schedule_tick(now)
    group[(NODE,DAY,11)]={'a':{'id':12,'time':DAY+'T11:00:00+07:00','path':str(source),'exported':False,'processing':False,'failed':False}}
    assert dm.schedule_tick(now) and calls[-1]['input_signature']!=sig
    sig=calls[-1]['input_signature'];dm._write(folder/'job.json',{'id':'b'*32,'status':'failed','input_signature':sig,'attempt':1,'finished_at':time.time()})
    assert not dm.schedule_tick(now)
    dm._write(folder/'job.json',{'id':'b'*32,'status':'failed','input_signature':sig,'attempt':1,'finished_at':time.time()-601})
    assert dm.schedule_tick(now) and calls[-1]['attempt']==2
    dm._write(folder/'job.json',{'id':'b'*32,'status':'failed','input_signature':sig,'attempt':3,'finished_at':time.time()-601})
    assert not dm.schedule_tick(now)


def test_ring_four_pc_signed_heartbeat_and_recovery(workspace,monkeypatch):
    ids=[c*32 for c in 'abcd'];cfg={'mode':'folder','folder':str(workspace/'share'),'epoch':'e'*64,'self':ids[0],'manifest':{'secret':'f'*64,'members':dict(zip(ids,['A','B','C','D'])),'ring':ids}}
    alerts=[];monkeypatch.setattr(cc.telegram_alerts,'send',lambda text:alerts.append(text) or True)
    for pc in ids:cc.tick({**cfg,'self':pc},now=1000,notify=False)
    # B stale, C stale, D live: D is the next successor after A when B/C unavailable.
    cc.tick({**cfg,'self':ids[3]},now=1130,notify=False)
    r=cc.tick({**cfg,'self':ids[0]},now=1130,notify=False);a=r['members'][0];assert a['successor']==ids[3]
    r=cc.tick({**cfg,'self':ids[3]},now=1131);assert len(alerts)==1 and alerts[0].count('PERINGATAN')==2
    cc.tick({**cfg,'self':ids[3]},now=1132);assert len(alerts)==1
    cc.tick({**cfg,'self':ids[2]},now=1133,notify=False)
    cc.tick({**cfg,'self':ids[3]},now=1134);assert any('PEMULIHAN' in t for t in alerts)
    assert not r['automatic_takeover']
    # Tampered heartbeat is not accepted.
    path=cc.root(cfg)/'heartbeat'/(ids[1]+'.json');v=json.loads(path.read_text());v['body']['at']=1134;path.write_text(json.dumps(v))
    assert cc.tick({**cfg,'self':ids[3]},now=1135,notify=False)['members'][1]['state']=='unknown'


def test_selected_transfer_sha_receipt_and_cleanup(peers,monkeypatch):
    select,a,b,mf,share=peers;select('A')
    from app.core.config import paths
    from PIL import Image
    src=paths.data/'original.png';Image.new('RGBA',(48,32),(12,24,36,255)).save(src)
    project=store.blank_project('Selected only');other=store.create_project('Other remains')
    m={'id':'m123','name':'logo.png','path':str(src),'kind':'image'};store.put_media(m)
    project['media']=[m];project['clips']=[{'id':'c1','track':'I1','media_id':'m123','start':0,'duration':5}];project=store.save_project(project)
    ident=pt.stage(project['id'],b['id'])['id'];cfg=mp.configuration();p,body=pt._manifest(cfg,ident);assert len(body['files'])==1
    assert str(src) not in json.dumps(body)
    with pytest.raises(ValueError):pt.cleanup(ident)
    select('B')
    monkeypatch.setattr(media._bg,'submit',lambda *a,**kw:None)
    payload=p/body['files'][0]['file'];original=payload.read_bytes();payload.write_bytes(b'x'*len(original))
    with pytest.raises(ValueError):pt.restore(ident)
    assert not (p/'receipt.json').exists();payload.write_bytes(original)
    result=pt.restore(ident);assert result['state']=='restored';restored=store.get_project(result['id']);assert restored['name']=='Selected only'
    assert Path(store.get_media(restored['clips'][0]['media_id'])['path']).read_bytes()==src.read_bytes()
    assert pt.restore(ident)['state']=='already_restored'
    select('A');assert pt.cleanup(ident)['removed']==1
    assert src.exists() and store.get_project(project['id']) and store.get_project(other['id'])
    select('B');assert pt.restore(ident)['state']=='already_restored'


def test_cleanup_deferred_does_not_delete_current_or_source(workspace,monkeypatch):
    folder=dm._folder(NODE,DAY);folder.mkdir(parents=True)
    def publish(i,slots):
        work=folder/(i*32);work.mkdir();master=work/'master.mp4';master.write_bytes(i.encode()*32)
        manifest={'actual_clips':len(slots),'slots':[{'hour':h,'video_id':h+1} for h in slots],'qa':{'decode':'passed'}}
        return dm._publish(folder,work,master,manifest,True)
    # Unit test publication only; byte fixtures simulate already validated master.
    publish('a',[1,2]);old=folder/('a'*32)/'published.mp4';original=Path.unlink
    def locked(p,*a,**kw):
        if p==old:raise PermissionError('simulated Windows sharing violation')
        return original(p,*a,**kw)
    with monkeypatch.context() as m:
        m.setattr(Path,'unlink',locked);assert 'tertunda' in publish('b',[1,2,3]);assert old.exists()
    current=dm.output(NODE,DAY);assert current.parent.name=='b'*32
    assert dm.cleanup_retired(folder) is None and not old.exists() and current.exists()


def test_ring_manifest_supports_32_and_rejects_duplicate(workspace):
    ids=[f'{i:032x}' for i in range(32)];mf={'schema':1,'cluster_id':'a'*32,'secret':'b'*64,'members':{x:f'PC-{i}' for i,x in enumerate(ids)},'coordinator':ids[0],'unassigned_owner':ids[0],'assignments':{},'ring':ids}
    assert mp.validate_manifest(mf)=={}
    assert cc.successors({'manifest':mf},ids[-1])[0]==ids[0]
    with pytest.raises(ValueError):mp.validate_manifest({**mf,'ring':ids[:-1]+[ids[0]]})
