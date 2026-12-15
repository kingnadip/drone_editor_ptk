"""Reusable text/shape scenes. Same clip records as Compiler, no second render schema."""
from copy import deepcopy
from pathlib import Path
import re
from . import store


def _root():
    root=store.dirs()['root']/'scene_templates';root.mkdir(parents=True,exist_ok=True);return root


def list_templates():
    rows=[]
    for f in sorted(_root().glob('*.json')):
        d=store._read_json(f,None)
        if isinstance(d,dict) and isinstance(d.get('clips'),list):rows.append(d)
    return rows


def capture(project,name,playhead):
    name=str(name).strip()
    if not name or len(name)>100:raise store.CompilerError('Nama scene template wajib, maksimal 100 karakter.')
    p=store.normalize(deepcopy(project));media_by_id={m.get('id'):m for m in p.get('media',[])}
    active=[]
    for original in p['clips']:
        if not (original['start']<=playhead<original['start']+original['duration']):continue
        if original['track']=='T1' and not original.get('media_id'):
            active.append(deepcopy(original));continue
        if original['track']=='I1' and original.get('media_id'):
            item=media_by_id.get(original['media_id']) or {}
            if item.get('kind')=='image' and item.get('asset_id'):
                clip=deepcopy(original);clip.pop('media_id',None)
                clip['asset_id']=item['asset_id'];clip['asset_name']=item.get('name') or 'Aset gambar'
                active.append(clip)
    if not active or len(active)>32:raise store.CompilerError('Pilih playhead dengan 1–32 layer teks/shape atau aset gambar tersimpan pada T1/I1.')
    origin=min(c['start'] for c in active)
    for c in active:c['start']=round(c['start']-origin,6)
    return import_scene({'name':name,'scene_graph_version':2,'clips':active})


def get(ident):
    if not re.fullmatch(r'scene_[a-f0-9]{12}',ident):return None
    return store._read_json(_root()/(ident+'.json'),None)


def instantiate(template,start,duration,values,project=None):
    result=[]
    for original in template['clips']:
        c=deepcopy(original);relative=c['start']
        if relative>=duration:continue
        c.update(id=store.new_id('c'),start=round(start+relative,3),duration=min(c['duration'],duration-relative))
        if c.get('text'):
            for name,value in values.items():c['text']=c['text'].replace('{{'+name+'}}',value)
        asset_id=c.pop('asset_id',None)
        c.pop('asset_name',None)
        if asset_id:
            from . import assets as AS, media
            registered=AS.import_asset(asset_id)
            c['media_id']=registered['id'];c['track']='I1'
            if project is not None and not any(m.get('id')==registered['id'] for m in project.get('media',[])):
                project.setdefault('media',[]).append(media.public(registered))
        result.append(c)
    if not result:raise store.CompilerError('Durasi tidak mencakup scene template.')
    return result


def import_scene(data):
    if not isinstance(data,dict) or data.get('scene_graph_version')!=2:raise store.CompilerError('Format scene template tidak dikenal.')
    name=str(data.get('name','')).strip(); clips=data.get('clips')
    if not name or len(name)>100 or not isinstance(clips,list) or not 1<=len(clips)<=32:raise store.CompilerError('Scene wajib mempunyai nama dan 1–32 layer.')
    # Strict allowlist: no external file paths, no media references, only text and shapes.
    allowed={'id','track','start','duration','in','text','font','size','color','bold','italic','vpos','align','bg','bg_color','bg_opacity','outline','outline_color','shadow','offset_x','offset_y','opacity','video_fade_in','video_fade_out','keyframes','shape','effects','asset_id','asset_name','x','y','scale'}
    import math
    cleaned=[]
    for c in clips:
        if not isinstance(c,dict) or c.get('track') not in ('T1','I1') or c.get('media_id'):raise store.CompilerError('Hanya layer teks/shape dan aset gambar pustaka yang didukung.')
        if c.get('track')=='I1':
            ident=str(c.get('asset_id') or '')
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',ident):raise store.CompilerError('Aset gambar scene tidak memiliki ID pustaka yang valid.')
            from . import assets as AS
            if not AS.get_asset(ident):raise store.CompilerError('Aset gambar scene tidak tersedia di folder Aset Editor lokal.')
        q={k:deepcopy(v) for k,v in c.items() if k in allowed};q['id']=store.new_id('c')
        numeric=[('start',0,0,3600),('duration',1,.04,3600),('size',72,4,500),('offset_x',0,-1.5,1.5),('offset_y',0,-1.5,1.5),('opacity',1,0,1),('bg_opacity',.55,0,1),('video_fade_in',0,0,3600),('video_fade_out',0,0,3600)]
        if q.get('track')=='I1': numeric += [('x',.5,-.5,1.5),('y',.5,-.5,1.5),('scale',1,.05,3)]
        for key,default,lo,hi in numeric:
            try:v=float(q.get(key,default))
            except (ValueError,TypeError):raise store.CompilerError('Nilai scene tidak valid.')
            if not math.isfinite(v) or not lo<=v<=hi:raise store.CompilerError('Nilai scene di luar batas.')
            q[key]=v
        for key,default in [('color','#ffffff'),('bg_color','#000000'),('outline_color','#000000')]:
            value=q.get(key,default)
            if not isinstance(value,str) or not re.fullmatch(r'#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?',value):raise store.CompilerError('Warna scene tidak valid.')
            q[key]=('#'+''.join(x*2 for x in value[1:])) if len(value)==4 else value
        
        if q.get('track')=='T1': q['text']=str(q.get('text',''))[:1000]
        else:
            q['asset_id']=str(q['asset_id']);q['asset_name']=str(q.get('asset_name') or 'Aset gambar')[:120]
        cleaned.append(q)
    p=store.blank_project(name);p['clips']=cleaned;p=store.normalize(p)
    ident=store.new_id('scene_');result={'id':ident,'name':name,'scene_graph_version':2,'description':'Scene reusable · teks, shape, aset gambar pustaka dan keyframe','clips':p['clips']}
    store._write_json(_root()/(ident+'.json'),result);return result


def daily_layers(settings,node,day,hour,item,project=None):
    from ..services import institutional_template as inst
    template=settings.get('scene_template')
    if not template or not item:return []
    opts=settings.get('institutional') or {};stats=settings.get('official_statistics') or {}
    from datetime import datetime
    tz=datetime.fromisoformat(item['time']).strftime('%z')
    values={'location':node,'date':inst.date_label(day),'time':inst.time_label(item,hour,opts.get('window_minutes',0)),'day_label':inst.day_offset(day,opts.get('reference_date')) or '', 'timezone':{'+0700':'WIB','+0800':'WITA','+0900':'WIT'}.get(tz,tz),'traffic':str(item.get('traffic') or ''),'source':'','passengers':inst._count(stats['passengers']) if stats.get('passengers') is not None else '', 'vehicles':inst._count(stats['vehicles']) if stats.get('vehicles') is not None else ''}
    return instantiate(template,0,settings['seconds'],values,project=project)


def freeze(settings):
    settings=deepcopy(settings);ident=settings.pop('scene_template_id',None)
    if ident:
        template=get(ident)
        if not template:raise ValueError('Scene template tidak ditemukan.')
        settings['scene_template']=template
    return settings
