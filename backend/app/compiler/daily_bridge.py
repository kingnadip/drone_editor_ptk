"""Build a non-destructive Compiler scene from Daily Monitoring settings.
The selected source intervals and generated graphic assets are frozen into the project.
Daily batch publishing remains a separate operation; this bridge does not publish a master.
"""
from datetime import date
from pathlib import Path
from PIL import Image, ImageDraw
from . import store, media
from ..services import daily_monitoring as dm
from ..services import institutional_template as institution


def make_project(node, day, settings, logo_data=None, art_data=None, *, draft=False, hours=None, video_ids=None):
    d = date.fromisoformat(day)
    start,end = dm._period(d.year,d.month,d.day)
    cfg=dm.config(); names,aliases=dm.lookup(cfg)
    if node not in names: raise ValueError('Simpul tidak dikenal.')
    from .template_studio import freeze,daily_layers
    settings=freeze(dm._with_statistics(node,day,settings))
    groups,_,_=dm._records(start,end,cfg,aliases)
    groups=dm._eligible_groups(groups,settings)
    n=settings['seconds']; opening=settings.get('opening',0); closing=settings.get('closing',0)
    hours=list(range(24)) if hours is None else list(hours)
    if not hours or len(hours)>24 or len(set(hours))!=len(hours) or any(type(h) is not int or not 0<=h<=23 for h in hours):raise ValueError("Slot jam tidak valid.")
    chosen=[]
    for hour in hours:
        _,candidates=dm._slot(groups.get((node,day,hour),{}),hour)
        if video_ids and hour in video_ids:
            candidates=[v for v in candidates if v['id']==video_ids[hour]]
        item,offset,quality=dm.choose_clip(candidates,n,settings.get('selection','center'))
        if not item and settings['strict']: raise ValueError(f'Slot {hour:02d}:00 belum valid.')
        chosen.append((item,offset,quality))
    if settings.get('progressive') and not settings.get('strict') and not draft:
        selected=[(h,c) for h,c in zip(hours,chosen) if c[0] is not None]
        hours=[h for h,c in selected];chosen=[c for h,c in selected]
    count=sum(item is not None for item,_,_ in chosen)
    if not count: raise ValueError('Tidak ada cuplikan valid untuk Compiler.')
    p=store.blank_project(f'{node} · {day} · Daily Studio')
    p['settings'].update(aspect='16:9',fps=30,length=opening+len(hours)*n+closing,background='#101b2b',
        location=node,event_date=day,timezone=cfg['timezone'],daily_snapshot={'settings':settings,'slots':[]})
    p['export'].update(resolution='1080' if settings['resolution']=='1080p' else '720',fps=30)
    # Source audio is muted, matching the daily composer.
    next(t for t in p['tracks'] if t['id']=='V1')['muted']=True
    work=store.dirs()['media']/('scene_'+p['id']);work.mkdir(parents=True,exist_ok=False)
    logo=dm._asset(logo_data,work/'logo.png'); art=dm._asset(art_data,work/'art.png',True)
    w,h=(1920,1080) if settings['resolution']=='1080p' else (1280,720)
    def add(path,track,at,duration,offset=0,name=None,**extra):
        m=media.register_file(str(path),name)
        if not any(x['id']==m['id'] for x in p['media']):p['media'].append(media.public(m))
        c={'id':store.new_id('c'),'track':track,'media_id':m['id'],'start':at,'duration':duration,'in':offset,'scale':1,'x':.5,'y':.5,'opacity':1,**extra}
        p['clips'].append(c);return c
    def card(label,at,length):
        if not length:return
        path=work/(label+'.png')
        if settings['style']=='institutional':im=institution.title_card(node,day,w,h,logo,settings,label,count)
        else:
            im=Image.new('RGB',(w,h),settings['panel']);draw=ImageDraw.Draw(im)
            ink=dm._panel_ink(settings['panel']);draw.text((w//2,h//3),settings['title'],font=dm._font(round(h*.035),True),fill=ink,anchor='mm')
            draw.text((w//2,h//2),node,font=dm._font(round(h*.035),True),fill=ink,anchor='mm')
            draw.text((w//2,2*h//3),f'{day} · '+('Monitoring harian' if label=='opening' else f'{count}/24 slot tersedia'),font=dm._font(round(h*.027)),fill=ink,anchor='mm')
        im.save(path);add(path,'I1',at,length,name=label+'.png',video_fade_in=min(.4,length))
    card('opening',0,opening)
    for index,(hour,(item,offset,quality)) in enumerate(zip(hours,chosen)):
        at=opening+index*n
        if item:add(item['path'],'V1',at,n,offset,name=Path(item['path']).name,slot_hour=hour)
        path=work/f'overlay_{hour:02d}.png'
        dm.overlay(path,node,day,hour,item,w,h,logo,art,settings['accent'],settings['title'],settings['panel'],settings['secondary'],settings['style'],settings=settings)
        effect=settings.get('effect','none'); keys={}
        if effect in ('slide','reveal'):keys['x']=[{'time':0,'value':-.5},{'time':.45,'value':.5}]
        if effect=='rise':keys['y']=[{'time':0,'value':1.5},{'time':.45,'value':.5}]
        add(path,'I1',at,n,name=f'Overlay {hour:02d}.png',slot_hour=hour,keyframes=keys,video_fade_in=.45 if effect in ('fade','reveal') else 0)
        if item and settings.get('scene_template'):
            for c in daily_layers(settings,node,day,hour,item,project=p):
                c['start']+=at;p['clips'].append(c)
        p['settings']['daily_snapshot']['slots'].append({'hour':hour,'video_id':item['id'] if item else None,'time':item['time'] if item else None,'source_offset':offset,'quality':quality,'missing':not bool(item)})
    card('closing',opening+len(hours)*n,closing)
    if draft: return p, count
    saved=store.save_project(p)
    return {'id':saved['id'],'actual_clips':count,'slots':len(hours),'url':'/compiler/#/p/'+saved['id']}
