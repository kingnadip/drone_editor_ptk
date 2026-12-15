from datetime import datetime
from pathlib import Path
import os,json,subprocess,shutil,time,sqlite3
import pytest
from PIL import Image
from app.compiler import comparison,store,render,daily_bridge
from app.services import maintenance_policy as policy, maintenance_service as maint, maintenance_scratch as scratch, telegram_alerts as telegram
from app.core.config import paths

@pytest.fixture
def isolated(tmp_path,monkeypatch):
    monkeypatch.setattr(paths,'data',tmp_path)
    return tmp_path


def test_comparison_two_daily_snapshots(isolated,monkeypatch):
    a=('GT Cilegon Timur','2025-12-19');b=('GT Cilegon Timur','2025-12-26');root=isolated
    calls=[]
    def make(node,day,settings,*args,**kwargs):
        calls.append((node,day,kwargs.get('hours')));p=store.blank_project();p['settings']['daily_snapshot']={'slots':[{'hour':h,'date':day} for h in kwargs.get('hours') or range(24)]}
        p['media']=[{'id':day+'v'},{'id':day+'i'}]
        for i,h in enumerate(kwargs.get('hours') or range(24)):
            for track,m in [('V1','v'),('I1','i')]:p['clips'].append({'id':store.new_id('c'),'track':track,'media_id':day+m,'start':i*5,'duration':5,'in':0,'slot_hour':h})
        return p,len(kwargs.get('hours') or range(24))
    monkeypatch.setattr(daily_bridge,'make_project',make);monkeypatch.setattr(store,'dirs',lambda:{'media':root});monkeypatch.setattr(comparison.media,'register_file',lambda p,n:{'id':store.new_id('m'),'kind':'image','path':str(p)})
    saved=[];monkeypatch.setattr(store,'save_project',lambda p:saved.append(store.normalize(p)) or saved[-1])
    s={'seconds':5,'opening':0,'closing':3,'resolution':'720p','title':'Nataru','accent':'#6cabc3','institutional':{'reference_date':'2025-12-25'}}
    result=comparison.make_comparison(a,b,s);p=saved[-1]
    assert result['slots']==48 and p['settings']['length']==128 and len(p['clips'])==99
    assert {'V1','V2','I1','I2'}<=set(c['track'] for c in p['clips'])
    assert {c['x'] for c in p['clips'] if c.get('comparison_side')}=={.25,.75}
    assert len([c for c in p['clips'] if c['start']==0])==1
    assert p['settings']['comparison']['left']['slots'][0]['date']==a[1]
    result=comparison.make_comparison(a,a,s,layout='stacked',hour_a=8,hour_b=16);p=saved[-1]
    assert result['slots']==2 and p['settings']['length']==13 and len(p['clips'])==7
    assert calls[-2:]==[(a[0],a[1],[8]),(a[0],a[1],[16])]
    assert {c['y'] for c in p['clips'] if c.get('comparison_side')}=={.25,.75}
    with pytest.raises(ValueError):comparison.make_comparison(a,a,s)
    with pytest.raises(ValueError):comparison.make_comparison(a,b,{**s,'institutional':{}})


def test_actual_segment_render(isolated,monkeypatch):
    if not shutil.which('ffmpeg'):pytest.skip('FFmpeg unavailable')
    src={}
    for k,color in [('a','red'),('b','blue'),('opening','white')]:
        path=isolated/(k+'.png');Image.new('RGB',(160,90),color).save(path);src[k]={'id':k,'kind':'image','path':str(path),'width':160,'height':90,'has_audio':False}
    monkeypatch.setattr(store,'all_media',lambda:src)
    p=store.blank_project();p['settings'].update(length=3,comparison={'opening':1,'seconds':1,'slots_per_side':2});p['clips']=[{'id':'opening','track':'V1','media_id':'opening','start':0,'duration':1}]
    for i in (1,2):
        for k,x,t in [('a',.25,'V1'),('b',.75,'V2')]:p['clips'].append({'id':f'{k}{i}','track':t,'media_id':k,'start':i,'duration':1,'scale':.48,'x':x,'y':.5})
    plan=render.comparison_plan(store.normalize(p),{'resolution':'source','fps':24,'quality':'high'}, {},isolated)
    assert len(plan['segments'])==3 and plan['inputs']==2 and plan['width']==160
    out=isolated/'final.mp4';code,error=render.run_comparison_plan(plan,out,lambda f:None,lambda:False);assert code==0,error
    def frame(t):
        raw=subprocess.check_output(['ffmpeg','-v','error','-ss',str(t),'-i',str(out),'-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','-threads','1','-']);return Image.frombytes('RGB',(160,90),raw)
    first=frame(.2);both=frame(1.5);last=frame(2.5)
    assert min(first.getpixel((40,45)))>220
    for f in (both,last):assert f.getpixel((40,45))[0]>220 and f.getpixel((120,45))[2]>220
    assert abs(comparison.media.probe_any(str(out))['duration']-3)<.2


def test_policy_validation_and_persistence(isolated):
    p=policy.save({'interval_minutes':20,'backup_hour':2,'watchdog_misses':4,'scratch_retention_days':4})
    assert policy.get()==p and p['interval_minutes']==20 and p['report_hour']==7
    for bad in ({'backup_hour':24},{'watchdog_misses':True},{'disk_free_gib':0},{'unknown':5}):
        with pytest.raises(ValueError):policy.save(bad)
    assert policy.get()==p


def test_scratch_dryrun_and_safety(isolated,monkeypatch):
    import psutil
    f,m=scratch.allocate();f.write_bytes(b'incomplete');v=json.loads(m.read_text());v['pid']=123456789;v['created']=time.time()-5*86400;m.write_text(json.dumps(v))
    past=time.time()-5*86400
    for p in (f,m):os.utime(p,(past,past))
    important=scratch.root()/'important.mp4';important.write_bytes(b'keep')
    unrelated=scratch.root()/'unregistered.partial';unrelated.write_bytes(b'keep');os.utime(unrelated,(past,past))
    complete=isolated/'maintenance'/'backup.sqlite3';complete.write_bytes(b'keep')
    monkeypatch.setattr(psutil,'pid_exists',lambda pid:False)
    assert scratch.clean(days=3,apply=False)['eligible']==1 and f.exists()
    assert scratch.clean(days=3,apply=True)['files_removed']==1 and not f.exists()
    assert all(p.read_bytes()==b'keep' for p in (important,unrelated,complete))


def test_scratch_refuses_active_process_and_link(isolated,monkeypatch):
    import psutil
    f,m=scratch.allocate();f.write_bytes(b'active');d=json.loads(m.read_text());d['created']=time.time()-5*86400;m.write_text(json.dumps(d));past=time.time()-5*86400
    for p in (f,m):os.utime(p,(past,past))
    monkeypatch.setattr(psutil,'pid_exists',lambda pid:True);assert scratch.clean(apply=True)['files_removed']==0
    monkeypatch.setattr(psutil,'pid_exists',lambda pid:False);outside=isolated/'important.mp4';outside.write_bytes(b'keep');f.unlink();f.symlink_to(outside)
    assert scratch.clean(apply=True)['files_removed']==0 and outside.read_bytes()==b'keep'


def test_online_backup_with_owned_scratch(isolated):
    src=isolated/'source.db';dst=isolated/'backup.db'
    with sqlite3.connect(src) as c:c.execute('create table t(x)');c.execute('insert into t values(8)')
    assert maint.backup_database(src,dst,owned_scratch=True)
    with sqlite3.connect(dst) as c:assert c.execute('select x from t').fetchone()[0]==8
    assert list(scratch.root().iterdir())==[] and src.exists()


def test_daily_report_retry_and_dedup(isolated,monkeypatch):
    from app.services import daily_monitoring
    monkeypatch.setattr(policy,'now',lambda:datetime(2026,12,1,8,0))
    monkeypatch.setattr(telegram,'status',lambda:{'enabled':True,'configured':True})
    monkeypatch.setattr(daily_monitoring,'daily',lambda *a:{'rows':[{'available':24,'job':{'status':'done'}},{'available':5}]})
    msgs=[];monkeypatch.setattr(telegram,'send',lambda msg:msgs.append(msg) and False)
    report={'status':'ok','disk_free_bytes':30*2**30,'verified_today':{},'pending':[],'alert_codes':[],'files_removed':0}
    maint.daily_report(report);assert len(msgs)==1 and '29/48' in msgs[0] and '2026-11-30' in msgs[0]
    monkeypatch.setattr(telegram,'send',lambda msg:msgs.append(msg) or True)
    maint.daily_report(report);maint.daily_report(report);assert len(msgs)==2


def test_token_never_returned_and_network_mock(monkeypatch):
    monkeypatch.setattr(telegram,'_credentials',lambda:('123:SECRET','-123',True))
    assert 'SECRET' not in json.dumps(telegram.status())
    class Resp:
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def read(self,*a):return b'{"ok":true}'
    def fake(req,timeout):assert req.full_url.endswith('/sendMessage') and b'chat_id=-123' in req.data;return Resp()
    monkeypatch.setattr(telegram.urllib.request,'urlopen',fake);assert telegram.send_test()
