import shutil, subprocess
from pathlib import Path
import pytest
from PIL import Image
from app.compiler import template_studio as ts, store, briefing, media, render
from app.compiler.scene_raster import append_scene
from app.services import daily_monitoring as dm
from app.services.transport.tracking import deduplicate_frame_tracks
from test_rev134_daily_monitoring import workspace
from test_rev1352_integrated import settings


def test_duplicate_track_observation():
    a={'track_id':1,'class_id':2,'box_xyxy':[1,1,10,10],'confidence':.7}
    b={**a,'confidence':.9}
    rows,n,c=deduplicate_frame_tracks([a,b]);assert rows==[b] and n==1 and c==0
    rows,n,c=deduplicate_frame_tracks([a,{**b,'box_xyxy':[40,40,60,60]}]);assert len(rows)==1 and n==c==1


def test_scene_import_capture_and_real_render(workspace):
    if not shutil.which('ffmpeg'):pytest.skip('ffmpeg unavailable')
    p=store.blank_project();p['clips']=[{'track':'T1','start':0,'duration':2,'shape':{'kind':'rectangle','width':.5,'height':.5,'fill':'#ff0000'},'keyframes':{'opacity':[{'time':0,'value':0},{'time':1,'value':1}]}}]
    scene=ts.capture(p,'Red graphic',0); imported=ts.import_scene(scene)
    assert imported['id']!=scene['id'];assert imported['clips'][0]['keyframes']==scene['clips'][0]['keyframes']
    with pytest.raises(store.CompilerError):ts.import_scene({**scene,'clips':[{'track':'V1','media_id':'x'}]})
    s=ts.freeze({'scene_template_id':scene['id'],'seconds':2,'institutional':{'reference_date':'2025-12-25'}})
    clips=ts.daily_layers(s,'Pel. Gilimanuk','2025-12-26',0,{'time':'2025-12-26T00:00:00+08:00'})
    empty=workspace/'blank.png';Image.new('RGBA',(320,180)).save(empty)
    inputs=['-f','lavfi','-i','color=black:s=320x180:r=30:d=2','-loop','1','-framerate','30','-t','2','-i',str(empty)]
    inputs,graph=append_scene(inputs,dm.overlay_graph(320,180,'none'),clips,320,180,workspace)
    out=workspace/'scene.mp4';dm._encode(shutil.which('ffmpeg'),inputs,graph,2,out)
    import cv2
    cap=cv2.VideoCapture(str(out));cap.set(cv2.CAP_PROP_POS_MSEC,100);ok,a=cap.read();assert ok;cap.set(cv2.CAP_PROP_POS_MSEC,1500);ok,b=cap.read();cap.release();assert ok
    assert int(a[90,160,2])<50 and int(b[90,160,2])>180


@pytest.mark.parametrize('mode',['side_by_side','stacked'])
def test_split_selected_ids(workspace,monkeypatch,mode):
    src=workspace/'source.png';Image.new('RGB',(160,90),'#3a5680').save(src)
    entry={'id':'m1','kind':'image','name':'footage.png','path':str(src),'width':160,'height':90,'has_audio':False};store.put_media(entry);chosen=[]
    def fake(node,day,s,*args,**kw):
        chosen.append(kw['video_ids']);p=store.blank_project();p['settings']['daily_snapshot']={'settings':{},'slots':[]};p['media']=[entry];p['clips']=[{'id':'c1','track':'V1','media_id':'m1','start':0,'duration':s['seconds']}];return p,1
    monkeypatch.setattr(briefing.daily_bridge,'make_project',fake);monkeypatch.setattr(media._bg,'submit',lambda *a,**k:None)
    opts={**settings(),'opening':1,'closing':0,'institutional':{'reference_date':'2025-12-25'}}
    result=briefing.make(mode,[('GT Cilegon Timur','2025-12-19',0,12),('GT Cilegon Timur','2025-12-19',0,13)],opts);assert chosen==[{0:12},{0:13}]
    p=store.get_project(result['id']);assert len([c for c in p['clips'] if c['track'].startswith('V')])==2
    if mode=='side_by_side' and shutil.which('ffmpeg'):
        w=workspace/'split_render';w.mkdir();plan=render.comparison_plan(p,{'resolution':'720','fps':30,'quality':'high'},{},w);out=workspace/'split.mp4';code,err=render.run_comparison_plan(plan,out,lambda _:None,lambda:False);assert code==0,err;assert out.is_file()
    with pytest.raises(ValueError):briefing.make(mode,[('GT Cilegon Timur','2025-12-19',0,12),('GT Cilegon Timur','2025-12-19',1,12)],opts)


def test_production_disabled_reason(workspace):
    result=dm.production_status('Pel. Gilimanuk','2025-12-26');assert result['reason']=='scheduler_disabled'


def test_protected_master_survives_retirement(workspace):
    node='Pel. Gilimanuk';day='2025-12-26';folder=dm._folder(node,day);folder.mkdir(parents=True)
    # Publication/retirement contract only: synthetic bytes and QA fixture, not actual media QA.
    for i in (1,2):
        work=folder/(str(i)*32);work.mkdir();f=work/'master.mp4';f.write_bytes(b'fixture'+bytes([i]));manifest={'actual_clips':i,'slots':[{'hour':j,'video_id':j+1} for j in range(i)],'qa':{'decode':'passed'}}
        dm._publish(folder,work,f,manifest,True)
        if i==1:assert dm.protect_master(node,day,work.name)['protected']
    assert (folder/('1'*32)/'published.mp4').is_file();assert dm.output(node,day).parent.name=='2'*32
    assert any(v['protected'] for v in dm.versions(node,day))
