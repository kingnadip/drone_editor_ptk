import base64, subprocess, shutil
from pathlib import Path
import pytest
from PIL import Image
from app.compiler import store, render, scene_graph, daily_bridge


def test_legacy_and_invalid_graph():
    p=store.blank_project('test');p.pop('scene_graph_version')
    p['clips']=[{'id':'a','track':'T1','start':0,'duration':2,'text':'test'}]
    normalized=store.normalize(p)
    assert normalized['scene_graph_version']==2 and normalized['clips'][0]['keyframes']=={}
    p['clips'][0]['keyframes']={'opacity':[{'time':0,'value':1.1}]}
    with pytest.raises(store.CompilerError):store.normalize(p)

@pytest.mark.parametrize('raw',[{'x':[{'time':0,'value':0}]},{'opacity':[{'time':0,'value':0,'ease':'arbitrary'}]},{'opacity':[{'time':float('nan'),'value':0}]}])
def test_invalid_text_keyframes(raw):
    with pytest.raises(ValueError):scene_graph.normalize_clip({'id':'a','keyframes':raw},'text')


def test_keys_sorted_deduped_and_shape():
    c={'id':'a','shape':{'kind':'ellipse','width':.2,'height':.3,'fill':'#aabbcc'},'keyframes':{'opacity':[{'time':1,'value':.2},{'time':0,'value':0},{'time':1,'value':1,'ease':'smooth'}]}}
    scene_graph.normalize_clip(c,'text')
    assert c['keyframes']['opacity']==[{'time':0,'value':0,'ease':'linear'},{'time':1,'value':1,'ease':'smooth'}]
    assert c['shape']['kind']=='ellipse'


def test_ffmpeg_actual_animated_overlay(tmp_path,monkeypatch):
    if not shutil.which('ffmpeg'):pytest.skip('ffmpeg unavailable')
    source=tmp_path/'source.png';Image.new('RGB',(160,90),(0,0,0)).save(source)
    shape=tmp_path/'shape.png';im=Image.new('RGBA',(160,90));im.paste((255,255,255,255),(0,30,20,50));im.save(shape)
    monkeypatch.setattr(store,'all_media',lambda:{'m':{'id':'m','kind':'image','width':160,'height':90,'path':str(source),'has_audio':False}})
    p=store.blank_project();p['clips']=[{'id':'base','track':'V1','media_id':'m','start':0,'duration':2}, {'id':'shape','track':'T1','start':0,'duration':2,'text':'shape','keyframes':{'offset_x':[{'time':0,'value':0},{'time':1,'value':.5,'ease':'linear'}],'opacity':[{'time':0,'value':0},{'time':1,'value':1,'ease':'linear'}]}}]
    p=store.normalize(p); exp={'resolution':'source','fps':24,'quality':'high'}
    plan=render.build(p,exp,{'shape':base64.b64encode(shape.read_bytes()).decode()},tmp_path)
    out=tmp_path/'out.mp4';subprocess.run([*plan['cmd'],str(out)],check=True,capture_output=True,timeout=40)
    def frame(t):
        b=subprocess.check_output(['ffmpeg','-v','error','-ss',str(t),'-i',str(out),'-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','-threads','1','-']);return Image.frombytes('RGB',(160,90),b)
    first,mid,last=frame(0),frame(.5),frame(1.2)
    assert first.getpixel((10,40))[0]<20
    assert 75<mid.getpixel((50,40))[0]<180
    assert last.getpixel((90,40))[0]>220 and last.getpixel((10,40))[0]<20


def test_ffmpeg_effects(tmp_path,monkeypatch):
    if not shutil.which('ffmpeg'):pytest.skip('ffmpeg unavailable')
    source=tmp_path/'source.png';im=Image.new('RGB',(160,90),(0,0,0));im.paste((255,0,0),(0,0,80,45));im.save(source)
    monkeypatch.setattr(store,'all_media',lambda:{'m':{'id':'m','kind':'image','width':160,'height':90,'path':str(source),'has_audio':False}})
    p=store.blank_project();p['clips']=[{'id':'base','track':'V1','media_id':'m','start':0,'duration':.5,'effects':['mirror_x','mirror_y','grayscale']}]
    plan=render.build(store.normalize(p),{'resolution':'source','fps':24,'quality':'high'},{},tmp_path)
    out=tmp_path/'out.mp4';subprocess.run([*plan['cmd'],str(out)],check=True,capture_output=True,timeout=40)
    b=subprocess.check_output(['ffmpeg','-v','error','-i',str(out),'-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','-threads','1','-']);img=Image.frombytes('RGB',(160,90),b)
    rgb=img.getpixel((120,65)); assert max(rgb)-min(rgb)<8 and rgb[0]>50 and img.getpixel((40,20))[0]<10


def test_daily_bridge(tmp_path,monkeypatch):
    from app.services import daily_monitoring as dm
    node='GT Cilegon Timur';day='2025-12-19';src=tmp_path/'input.mp4';src.write_bytes(b'fixture')
    item={'id':1,'time':day+'T08:15:00+07:00','path':str(src),'exported':False,'processing':False,'failed':False}
    monkeypatch.setattr(dm,'_records',lambda *a:({(node,day,8):{'x':item}},0,0))
    monkeypatch.setattr(dm,'choose_clip',lambda c,*a:(c[0],1.5,None) if c else (None,0,None))
    monkeypatch.setattr(dm,'_with_statistics',lambda n,d,s:s)
    monkeypatch.setattr(store,'dirs',lambda:{'media':tmp_path})
    monkeypatch.setattr(daily_bridge.media,'register_file',lambda path,name=None:{'id':store.new_id('m'),'path':path,'name':name,'kind':'image' if str(path).endswith('.png') else 'video'})
    projects=[];monkeypatch.setattr(store,'save_project',lambda p:projects.append(store.normalize(p)) or projects[-1])
    s={'seconds':5,'opening':3,'closing':3,'resolution':'720p','strict':False,'title':'Test','accent':'#6cabc3','panel':'#091423','secondary':'#4a586b','style':'institutional','effect':'slide','institutional':{'reference_date':'2025-12-25'}}
    r=daily_bridge.make_project(node,day,s);p=projects[-1]
    assert r['actual_clips']==1 and p['settings']['length']==126 and len(p['settings']['daily_snapshot']['slots'])==24
    assert len(p['clips'])==27 and next(c for c in p['clips'] if c['track']=='V1')['in']==1.5
    assert sum(bool(c['keyframes']) for c in p['clips'])==24
    with pytest.raises(ValueError):daily_bridge.make_project(node,day,{**s,'strict':True})

def test_capture_scene_reuse(tmp_path,monkeypatch):
    from app.compiler import template_studio as ts
    monkeypatch.setattr(store,'dirs',lambda:{'root':tmp_path})
    p=store.blank_project();p['clips']=[{'id':'a','track':'T1','start':2,'duration':5,'text':'{{location}}','keyframes':{'opacity':[{'time':0,'value':0},{'time':1,'value':1}]}},{'id':'b','track':'T1','start':3,'duration':4,'shape':{'kind':'rectangle','width':.2,'height':.2,'fill':'#111111'}}]
    d=ts.capture(p,'Reusable scene',4);assert len(ts.list_templates())==1 and d['clips'][1]['start']==1
    res=ts.instantiate(ts.get(d['id']),10,4,{'location':'Gilimanuk'})
    assert res[0]['start']==10 and res[0]['text']=='Gilimanuk' and res[0]['id']!='a' and res[1]['start']==11 and res[1]['duration']==3
    assert res[0]['keyframes']['opacity'][1]['value']==1

def test_daily_real_media_registration(tmp_path,monkeypatch):
    if not shutil.which('ffmpeg'):pytest.skip('ffmpeg unavailable')
    from app.services import daily_monitoring as dm
    node='GT Cilegon Timur';day='2025-12-19';src=tmp_path/'input.mp4'
    subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=blue:s=160x90:r=24','-t','5.5','-c:v','libx264','-threads','1',str(src)],check=True,timeout=30)
    item={'id':1,'time':day+'T08:15:00+07:00','path':str(src),'exported':False,'processing':False,'failed':False}
    monkeypatch.setattr(dm,'_records',lambda *a:({(node,day,8):{'x':item}},0,0))
    monkeypatch.setattr(dm,'_with_statistics',lambda n,d,s:s)
    def dirs():
        d={k:tmp_path/k for k in ('root','media','projects','thumbs','proxies','temp','renders')}
        for x in d.values():x.mkdir(exist_ok=True)
        return d
    monkeypatch.setattr(store,'dirs',dirs)
    monkeypatch.setattr(daily_bridge.media._bg,'submit',lambda *a:None)
    s={'seconds':5,'opening':0,'closing':0,'resolution':'720p','strict':False,'title':'Test','accent':'#6cabc3','panel':'#091423','secondary':'#4a586b','style':'institutional','effect':'slide','institutional':{'reference_date':'2025-12-25'}}
    r=daily_bridge.make_project(node,day,s);p=store.get_project(r['id'])
    assert r['actual_clips']==1 and len(p['clips'])==25 and len(p['media'])==25
    video=next(c for c in p['clips'] if c['track']=='V1');assert video['start']==40 and abs(video['in']-.25)<.1
    assert store.get_media(video['media_id'])['path']==str(src.resolve())
    assert len([m for m in p['media'] if m['kind']=='image'])==24
    assert p['export']['resolution']=='720'
