"""Build real editable multi-monitoring scenes; all source labels remain independent."""
from copy import deepcopy
from PIL import Image, ImageDraw
from . import daily_bridge, media, store
from ..services import daily_monitoring as dm, institutional_template as inst

MODES={'side_by_side':'Split kiri kanan','stacked':'Split atas bawah','quad':'Quad Comparison','pip':'Picture-in-Picture','highlights':'Multi-day Highlights','briefing':'Executive Video Briefing'}


def _map_scene_layer(clip, x, y, scale):
    """Transform editable text/shape overlays into their comparison panel bounds."""
    c=deepcopy(clip)
    if c.get('shape'):
        shape=dict(c['shape']);shape['width']=min(1.0,float(shape.get('width',.25))*scale);shape['height']=min(1.0,float(shape.get('height',.12))*scale)
        c['shape']=shape
        c['offset_x']=x-.5+float(c.get('offset_x',0))*scale
        c['offset_y']=y-.5+float(c.get('offset_y',0))*scale
        keys=deepcopy(c.get('keyframes') or {})
        for prop in ('offset_x','offset_y'):
            if prop in keys: keys[prop]=[{**k,'value':x-.5+float(k['value'])*scale if prop=='offset_x' else y-.5+float(k['value'])*scale} for k in keys[prop]]
        c['keyframes']=keys
        return c
    align=c.get('align','center');vpos=c.get('vpos','bottom')
    base_x=.06 if align=='left' else .94 if align=='right' else .5
    old_ax=base_x+float(c.get('offset_x',0))
    c['offset_x']=x+(old_ax-.5)*scale-base_x
    size=float(c.get('size',72));lines=max(1,len(str(c.get('text') or '').split('\n')))
    old_h=size*1.22*lines/1080
    base_y=.06 if vpos=='top' else (.5-old_h/2 if vpos=='middle' else .94-old_h)
    old_top=base_y+float(c.get('offset_y',0))
    c['size']=max(4,round(size*scale,3))
    new_h=old_h*scale
    new_base_y=.06 if vpos=='top' else (.5-new_h/2 if vpos=='middle' else .94-new_h)
    new_top=y+(old_top-.5)*scale
    c['offset_y']=new_top-new_base_y
    keys=deepcopy(c.get('keyframes') or {})
    if 'offset_x' in keys:
        keys['offset_x']=[{**k,'value':x+(base_x+float(k['value'])-.5)*scale-base_x} for k in keys['offset_x']]
    if 'offset_y' in keys:
        keys['offset_y']=[{**k,'value':y+(base_y+float(k['value'])-.5)*scale-new_base_y} for k in keys['offset_y']]
    c['keyframes']=keys
    return c


def _map_media_keyframes(keys,x,y,scale):
    result=deepcopy(keys or {})
    if 'x' in result: result['x']=[{**k,'value':x+(float(k['value'])-.5)*scale} for k in result['x']]
    if 'y' in result: result['y']=[{**k,'value':y+(float(k['value'])-.5)*scale} for k in result['y']]
    return result

def make(mode, sources, settings, logo=None, art=None):
    if mode not in MODES: raise ValueError('Mode tidak dikenal.')
    limits={'side_by_side':(2,2),'stacked':(2,2),'quad':(4,4),'pip':(2,2),'highlights':(2,24),'briefing':(1,1)}
    low,high=limits[mode]
    if not low<=len(sources)<=high or len(set(sources))!=len(sources):raise ValueError('Jumlah atau duplikasi pemantauan tidak valid.')
    ids=[x[3] for x in sources if len(x)>3 and x[3] is not None]
    if len(ids)!=len(set(ids)):raise ValueError('Video yang sama tidak boleh dipilih dua kali.')
    if mode=='highlights':sources=sorted(sources,key=lambda x:(x[1],x[2],x[0]))
    if not settings.get('institutional',{}).get('reference_date'):raise ValueError('Isi tanggal acuan H terlebih dahulu.')
    s={**settings,'opening':0,'closing':0,'effect':'none','style':'institutional','strict':True}
    n=s['seconds'];opening=settings.get('opening') or 5;closing=settings.get('closing',0)
    drafts=[daily_bridge.make_project(row[0],row[1],s,logo,art,draft=True,hours=[row[2]],video_ids={row[2]:row[3]} if len(row)>3 and row[3] is not None else None) for row in sources]
    slots=len(sources) if mode=='highlights' else 1
    p=store.blank_project(MODES[mode]+' · '+sources[0][0]);p['export'].update(drafts[0][0]['export'])
    p['settings'].update(length=opening+slots*n+closing,background='#101820',comparison={'layout':mode,'opening':opening,'closing':closing,'seconds':n,'slots_per_side':slots,'sources':[list(x) for x in sources],'snapshots':[d[0]['settings']['daily_snapshot'] for d in drafts]})
    # Track order top to bottom. All media are read through the canonical Compiler.
    if mode=='quad':boxes=[(.25,.25,.46),(.75,.25,.46),(.25,.75,.46),(.75,.75,.46)]
    elif mode=='side_by_side':boxes=[(.25,.5,.48),(.75,.5,.48)]
    elif mode=='stacked':boxes=[(.5,.25,.48),(.5,.75,.48)]
    elif mode=='pip':boxes=[(.5,.5,1),(.81,.76,.33)] # inset overlays; independent H labels
    elif mode=='briefing':boxes=[(.34,.48,.65)]
    else:boxes=[(.5,.5,1)]*len(sources)
    count=len(sources) if mode in ('quad','pip','side_by_side','stacked') else 1
    def track(id,kind,name):return dict(id=id,kind=kind,name=name,hidden=False,muted=kind=='video',locked=False,volume=1)
    p['tracks']=[track('T1','text','T1 · Teks'),track('I5','image','Grafis bersama')]
    # For PiP the inset overlay and footage must sit above the full main overlay.
    for i in reversed(range(count)):
        p['tracks'] += [track('I'+str(i+1),'image',f'Overlay {i+1}'),track('V'+str(i+1),'video',f'Pemantauan {i+1}')]
    p['tracks'] += [track('A1','audio','Audio utama'),track('A2','audio','Musik')]
    seen={}
    for i,(draft,_) in enumerate(drafts):
        j=0 if mode=='highlights' else i
        for m in draft['media']:seen[m['id']]=m
        asset_media_ids={m.get('id') for m in draft['media'] if m.get('asset_id')}
        for old in draft['clips']:
            x,y,scale=boxes[i]
            c=deepcopy(old);c['id']=store.new_id('c')
            is_user_asset=old.get('media_id') in asset_media_ids
            if old['track']=='V1': c['track']='V'+str(j+1)
            elif old['track']=='I1': c['track']='I'+str(j+1)
            elif old['track']=='T1':
                c=_map_scene_layer(c,x,y,scale);c['track']='T1'
            else: c['track']='I'+str(j+1)
            c.update(start=opening+(i*n if mode=='highlights' else 0),video_fade_in=0,comparison_side=str(i+1))
            if c['track'].startswith('V'):
                c.update(x=x,y=y,scale=scale,keyframes=_map_media_keyframes(old.get('keyframes'),x,y,scale))
            elif c['track'].startswith('I'):
                if is_user_asset:
                    c.update(x=x+(float(old.get('x',.5))-.5)*scale,
                             y=y+(float(old.get('y',.5))-.5)*scale,
                             scale=float(old.get('scale',1))*scale,
                             keyframes=_map_media_keyframes(old.get('keyframes'),x,y,scale))
                else: c.update(x=x,y=y,scale=scale,keyframes={})
            p['clips'].append(c)
    work=store.dirs()['media']/('briefing_'+p['id']);work.mkdir(parents=True,exist_ok=False)
    w,h=(1920,1080) if s['resolution']=='1080p' else (1280,720)
    def add(im,label,at,duration):
        if not duration:return
        f=work/(label+'.png');im.save(f);m=media.register_file(str(f),label+'.png');seen[m['id']]=media.public(m)
        p['clips'].append(dict(id=store.new_id('c'),track='I5',media_id=m['id'],start=at,duration=duration,**{'in':0},scale=1,x=.5,y=.5,opacity=1))
        return m['id']
    def card(label):
        im=Image.new('RGB',(w,h),'#101820');d=ImageDraw.Draw(im)
        d.rectangle((0,0,w,round(h*.012)),fill=s['accent'])
        inst._text(d,(w//2,round(h*.12)),settings['title'],round(h*.039),round(w*.9),bold=True)
        inst._text(d,(w//2,round(h*.23)),MODES[mode].upper(),round(h*.045),round(w*.9),bold=True)
        asset=dm._asset(logo,work/'logo.png') if logo else None
        if asset:
            rgba=im.convert('RGBA');inst._logo(rgba,asset,(round(w*.43),round(h*.29),round(w*.14),round(h*.11)));im=rgba;d=ImageDraw.Draw(im)
        labels=sources if len(sources)<=4 else [sources[0],sources[-1]]
        for i,row in enumerate(labels):
            node,day,hour=row[:3];inst._text(d,(w//2,round(h*(.45+i*.1))),f'{node} · {day} · {hour:02d}:00',round(h*.028),round(w*.9))
        if len(sources)>4:inst._text(d,(w//2,round(h*.78)),f'{len(sources)} pemantauan terpilih',round(h*.03),round(w*.9))
        return im
    thumb=add(card('opening'),'opening',0,opening);add(card('closing'),'closing',opening+slots*n,closing)
    if mode=='briefing':
        st=drafts[0][0]['settings']['daily_snapshot']['settings'].get('official_statistics') or {}
        im=Image.new('RGBA',(w,h));d=ImageDraw.Draw(im);x=round(w*.70);right=round(w*.98)
        d.rounded_rectangle((x,round(h*.08),right,round(h*.92)),radius=12,fill='#1c2d3d')
        inst._text(d,((x+right)//2,round(h*.15)),'STATISTIK RESMI',round(h*.031),right-x-20,bold=True)
        # Bars share a common numeric scale; unavailable data is never zero.
        vals=[st.get('passengers'),st.get('vehicles')];den=max([v for v in vals if isinstance(v,int)]+[1])
        for i,(label,v) in enumerate(zip(('Penumpang','Kendaraan'),vals)):
            y=round(h*(.30+i*.22));inst._text(d,(x+15,y),label,round(h*.025),right-x-30,anchor='lm')
            inst._text(d,(x+15,y+round(h*.057)),inst._count(v),round(h*.04),right-x-30,anchor='lm',bold=True)
            if v is not None:d.rectangle((x+15,y+round(h*.10),x+15+round((right-x-30)*v/den),y+round(h*.12)),fill=s['accent'])
        inst._text(d,(x+15,round(h*.79)),st.get('source') or 'Sumber belum diisi',round(h*.019),right-x-30,anchor='lm')
        inst._text(d,(x+15,round(h*.85)),st.get('coverage') or 'Cakupan belum diisi',round(h*.019),right-x-30,anchor='lm')
        add(im,'statistics',opening,n)
    p['media']=list(seen.values());saved=store.save_project(p)
    return {'id':saved['id'],'url':'/compiler/#/p/'+saved['id'],'actual_clips':len(sources),'thumbnail_url':'/api/compiler/media/'+thumb+'/file?proxy=0'}
