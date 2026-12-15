import io, json, subprocess, shutil
from pathlib import Path
import pytest
from PIL import Image
from pydantic import ValidationError
from app.services import daily_monitoring as dm
from app.services import institutional_template as inst
from app.api.routes_uaip_operations import DailyRenderBody, OfficialStatisticsBody, daily_preview
from test_rev134_daily_monitoring import workspace

NODE='Pel. Gilimanuk'; DAY='2025-12-19'

def options(**kw):
    return DailyRenderBody(node=NODE,date=DAY,style='institutional',seconds=5,resolution='720p',title='Kilas Balik Highlight Pantauan Udara',institutional={'reference_date':'2025-12-25','subtitle':'Angkutan Natal 2025 dan Tahun Baru 2026','period_start':'2025-12-19','period_end':'2026-01-04',**kw}).model_dump(mode='json',exclude={'node','date','logo','artwork'})

@pytest.mark.parametrize('day,expected',[('2025-12-19','H-6'),('2025-12-25','H'),('2025-12-26','H+1')])
def test_offset(day,expected):assert inst.day_offset(day,'2025-12-25')==expected

def test_metadata_and_missing():
    assert inst.day_offset(DAY,None) is None
    assert inst.date_label(DAY)=='19 Des 2025'
    assert inst.time_label({'time':DAY+'T23:55:00+07:00'},23,10)=='23:55–00:05 (+1)'
    assert inst.time_label(None,3,10)=='Slot 03:00–03:59'
    with pytest.raises(ValidationError):options(period_end='2025-01-01')
    with pytest.raises(ValidationError):OfficialStatisticsBody(vehicles=-1)

def test_statistics_scoped_and_snapshot(workspace):
    with pytest.raises(ValueError):dm.save_official_statistics(NODE,DAY,{'vehicles':5})
    assert dm.official_statistics(NODE,DAY)=={}
    v={'passengers':None,'vehicles':0,'source':'fixture','coverage':'00:00–23:59 WIB'}
    dm.save_official_statistics(NODE,DAY,v);s=dm._with_statistics(NODE,DAY,options())
    dm.save_official_statistics(NODE,DAY,{**v,'vehicles':7})
    assert s['official_statistics']['vehicles']==0
    assert dm.official_statistics(NODE,'2025-12-20')=={}

def test_overlay_and_opening(workspace):
    logo=workspace/'logo.png';Image.new('RGBA',(240,120),(255,255,255,200)).save(logo)
    p=workspace/'overlay.png'; settings=options(window_minutes=10); settings['official_statistics']={'passengers':125,'vehicles':15,'coverage':'00:00–23:59 WIB','source':'SIMULASI'}
    dm.overlay(p,NODE,DAY,13,{'time':DAY+'T13:00:00+07:00','exported':False},1920,1080,logo,style='institutional',settings=settings)
    with Image.open(p) as im:
        assert im.getpixel((960,540))[3]==0
        assert im.getpixel((125,85))[3]>0
        assert im.getpixel((1650,100))[3]>0
    card=inst.title_card(NODE,DAY,1280,720,logo,settings,'opening',1)
    assert card.size==(1280,720)
    b=DailyRenderBody(node=NODE,date=DAY,style='institutional')
    result=daily_preview(b,card='opening');assert Image.open(io.BytesIO(result.body)).size==(1280,720)

def test_institutional_master(workspace):
    if not shutil.which('ffmpeg'):pytest.skip('FFmpeg unavailable')
    p=workspace/'source.mp4';subprocess.run(['ffmpeg','-loglevel','error','-y','-f','lavfi','-i','testsrc2=s=320x180:r=30','-t','5','-c:v','libx264','-pix_fmt','yuv420p',str(p)],check=True)
    folder=dm._folder(NODE,DAY);folder.mkdir(parents=True)
    item={'id':1,'time':DAY+'T13:00:00+07:00','path':str(p),'exported':False,'processing':False,'failed':False}
    job={'id':'test','status':'queued','progress':0}; settings={**options(window_minutes=10),'opening':3,'closing':3,'effect':'fade','official_statistics':{'passengers':125,'vehicles':0,'source':'fixture','coverage':'00:00–23:59 WIB'}}
    dm.render(NODE,DAY,job,settings,folder,None,None,{(NODE,DAY,13):{'a':item}})
    assert job['status']=='done',job
    assert abs(dm._duration(folder/'daily.mp4')-126)<.25
    manifest=json.loads((folder/'test'/'manifest.json').read_text());assert manifest['actual_clips']==1 and len(manifest['slots'])==24
    assert manifest['settings']['official_statistics']['vehicles']==0
