import io, shutil, subprocess
import pytest
from PIL import Image
from app.services import daily_monitoring as dm
from app.database import db
from app.api.routes_uaip_operations import DailyRenderBody, daily_preview
from test_rev134_daily_monitoring import workspace

@pytest.mark.parametrize('panel',['#ffffff','#000000','#825010','#aabbcc','#091423'])
def test_panel_text_contrast(panel):
    assert dm._contrast(panel,dm._panel_ink(panel))>=4.5

@pytest.mark.parametrize('style',['ribbon','cinema'])
def test_new_layouts(workspace,style):
    out=workspace/(style+'.png'); dm.overlay(out,'GT Cilegon Timur','2026-11-30',8,None,1280,720,style=style,panel='#ffffff',accent='#eeeeee')
    with Image.open(out) as im: assert im.size==(1280,720) and im.mode=='RGBA'

@pytest.mark.parametrize('effect',['rise','reveal'])
def test_new_effect_actual_encode(workspace,effect):
    if not shutil.which('ffmpeg'):pytest.skip('FFmpeg unavailable')
    img=workspace/'overlay.png';Image.new('RGBA',(320,180),(12,30,55,180)).save(img);out=workspace/'segment.mp4'
    assert dm._encode(dm.ffmpeg_exe(),['-f','lavfi','-i','color=blue:s=320x180:r=30','-loop','1','-framerate','30','-i',str(img)],dm.overlay_graph(320,180,effect),1,out)=='cpu'
    assert abs(dm._duration(out)-1)<.12

def test_quality_candidate_ranking(monkeypatch):
    items=[{'id':i,'path':str(i),'exported':False} for i in range(3)]
    monkeypatch.setattr(dm,'_duration',lambda path:10)
    monkeypatch.setattr(dm,'_quality_candidate',lambda path,*a: (int(path)/3,1))
    item,start,score=dm.choose_clip(items,5,'quality');assert item['id']==2 and start==1 and score==0.95*(2/3)
    items.append({'id':3,'path':'3','exported':True});assert dm.choose_clip(items,5,'quality')[0]['id']==3
    assert dm.choose_clip(items[:3],5,'center')[0]['id']==0

def test_actual_preview_route(workspace):
    if not shutil.which('ffmpeg'):pytest.skip('FFmpeg unavailable')
    source=workspace/'actual.mp4';subprocess.run(['ffmpeg','-loglevel','error','-y','-f','lavfi','-i','color=c=blue:s=320x180:r=30','-t','5','-c:v','libx264','-pix_fmt','yuv420p',str(source)],check=True)
    project=db.insert('projects',{'name':'test','template_code':db.query('SELECT code FROM templates')[0]['code'],'created_at':db.now_iso(),'updated_at':db.now_iso()})
    db.insert('source_videos',{'project_id':project,'filename':source.name,'path':str(source),'event_date':'2026-11-30','event_time':'08:15','location_name':'GT Cilegon Timur','uploaded_at':db.now_iso()})
    body=DailyRenderBody(node='GT Cilegon Timur',date='2026-11-30',seconds=5,resolution='720p',style='ribbon',effect='rise')
    result=daily_preview(body,8);assert result.media_type=='image/jpeg'
    with Image.open(io.BytesIO(result.body)) as im:
        assert im.size==(1280,720)
        red,green,blue=im.getpixel((640,350));assert blue>red+50
    assert not dm._folder(body.node,body.date).exists()
    with pytest.raises(ValueError):dm.preview_frame(body.node,body.date,9,body.model_dump())
