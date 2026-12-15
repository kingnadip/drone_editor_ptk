from pathlib import Path
from datetime import datetime
import subprocess, shutil
import pytest
from app.services import daily_monitoring as dm
from test_rev134_daily_monitoring import workspace


def test_named_presets_and_safe_paths(workspace):
    settings={'seconds':5,'resolution':'720p','strict':True,'accent':'#67d8ff','panel':'#10253a','secondary':'#345b77','style':'broadcast','effect':'slide','title':'UAIP'}
    dm.save_template(settings,name='Ocean-01')
    assert dm.load_template('Ocean-01')['style']=='broadcast'
    assert set(dm.template_list())=={'Ocean-01','dvp_hourly_monitoring','institutional_nataru_2025'}
    with pytest.raises(ValueError):dm.load_template('../private')
    assert dm.configure_scheduler(True,2,'Ocean-01')['enabled']
    with pytest.raises(ValueError):dm.configure_scheduler(True,2,'missing')
    assert dm.configure_scheduler(False,2,'Ocean-01')['enabled'] is False


def test_scheduler_selects_only_complete_previous_day(workspace,monkeypatch):
    from app.services import strategy_postgres
    monkeypatch.setattr(strategy_postgres,'is_reader',lambda:True)
    dm.save_template({'seconds':5,'strict':False},name='default')
    dm.configure_scheduler(True,2,'default')
    called=[]
    monkeypatch.setattr(dm,'daily',lambda y,m,d:{'rows':[{'name':'A','date':'2026-11-30','available':23,'job':None},{'name':'B','date':'2026-11-30','available':24,'job':None}]})
    monkeypatch.setattr(dm,'submit',lambda *a:called.append(a))
    assert not dm.schedule_tick(datetime(2026,12,1,1))
    assert dm.schedule_tick(datetime(2026,12,1,3))
    assert called[0][0]=='B' and called[0][2]['strict'] is True


def test_master_old_version_survives_failed_job(workspace, monkeypatch):
    node='GT Cilegon Timur';day='2026-11-30';
    monkeypatch.setattr(dm, 'lookup', lambda _cfg: ([node], {node.casefold(): node}))
    folder=dm._folder(node,day);work=folder/('a'*32);work.mkdir(parents=True)
    (work/'published.mp4').write_bytes(b'previous'); (folder/'daily.mp4').write_bytes(b'previous')
    dm._write(folder/'job.json',{'id':'b'*32,'status':'failed'})
    assert dm.output(node,day).read_bytes()==b'previous'
    assert dm.output(node,day,'a'*32).read_bytes()==b'previous'
    assert dm.versions(node,day)[0]['id']=='a'*32
    with pytest.raises(ValueError):dm.output(node,day,'../private')

@pytest.mark.parametrize('effect',['fade','slide'])
def test_effect_and_encoder_cpu_fallback(workspace,effect,monkeypatch):
    if not shutil.which('ffmpeg'):pytest.skip('FFmpeg unavailable')
    from PIL import Image
    img=workspace/'overlay.png';Image.new('RGBA',(320,180),(10,30,50,180)).save(img)
    base='[0:v]fps=30[base];'
    graph=base+('[1:v]format=rgba,fade=t=in:st=0:d=0.45:alpha=1[art];[base][art]overlay=0:0:shortest=1[v]' if effect=='fade' else "[base][1:v]overlay=x='if(lt(t,0.45),-w*(1-t/0.45),0)':y=0:shortest=1[v]")
    original=dm._run
    def fail_gpu(args,*a,**kw):
        if 'h264_nvenc' in args:raise RuntimeError('GPU unavailable (simulated)')
        return original(args,*a,**kw)
    monkeypatch.setattr(dm,'_run',fail_gpu)
    out=workspace/'result.mp4'
    assert dm._encode(dm.ffmpeg_exe(),['-f','lavfi','-i','color=blue:s=320x180:r=30','-loop','1','-framerate','30','-i',str(img)],graph,1,out,'nvenc')=='cpu'
    assert abs(dm._duration(out)-1)<.1

def test_content_addressed_library(workspace):
    from PIL import Image
    import io,base64
    stream=io.BytesIO();Image.new('RGBA',(20,20),(1,2,3,0)).save(stream,format='PNG')
    data=base64.b64encode(stream.getvalue()).decode()
    a=dm.save_library_asset(data,'artwork','one');b=dm.save_library_asset(data,'artwork','two');c=dm.save_library_asset(data,'logo','three')
    assert a['id']==b['id'] and c['id']!=a['id']
    assert len(dm.library_assets())==2 and dm.library_asset(a['id'])['data']
    with pytest.raises(ValueError):dm.library_asset('../private')
