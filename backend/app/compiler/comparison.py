"""Two independent daily monitoring snapshots on one editable timeline."""
from copy import deepcopy
import math
from PIL import Image, ImageDraw
from . import daily_bridge, store, media
from ..services import daily_monitoring as dm


def make_comparison(left, right, settings, logo=None, art=None, layout='side_by_side', hour_a=None,hour_b=None):
    if (hour_a is None)!=(hour_b is None):raise ValueError('Pilih kedua jam atau mode 24 slot.')
    if left == right and hour_a==hour_b: raise ValueError('Pilih simpul, tanggal atau jam berbeda untuk pemantauan B.')
    slots=24 if hour_a is None else 1
    if layout not in ('side_by_side','stacked'): raise ValueError('Layout tidak didukung.')
    s={**settings,'opening':0,'closing':0,'effect':'none','style':'institutional'}
    if not s.get('institutional',{}).get('reference_date'):raise ValueError('Isi tanggal acuan H pada template Institutional sebelum membuat perbandingan.')
    a,na=daily_bridge.make_project(*left,s,logo,art,draft=True,hours=None if hour_a is None else [hour_a])
    b,nb=daily_bridge.make_project(*right,s,logo,art,draft=True,hours=None if hour_b is None else [hour_b])
    opening=settings.get('opening') or 5
    closing=settings.get('closing',0)
    seconds=s['seconds']; total=opening+slots*seconds+closing
    p=store.blank_project(f'Perbandingan · {left[0]} {left[1]} vs {right[0]} {right[1]}')
    p['settings'].update(aspect='16:9',fps=30,length=total,background='#101820',comparison={'layout':layout,'opening':opening,'closing':closing,'seconds':seconds,'slots_per_side':slots,'left':a['settings']['daily_snapshot'],'right':b['settings']['daily_snapshot'],'sources':[list(left),list(right)]})
    p['export'].update(a['export'])
    p['tracks'].insert(1,{'id':'I2','kind':'image','name':'I2 · Overlay B','hidden':False,'locked':False,'muted':False,'volume':1})
    p['tracks'].insert(1,{'id':'I3','kind':'image','name':'I3 · Bingkai perbandingan','hidden':False,'locked':False,'muted':False,'volume':1})
    for t in p['tracks']:
        if t['id'] in ('V1','V2'):t.update(muted=True,name=t['id']+' · Pemantauan '+('A' if t['id']=='V1' else 'B'))
        if t['id']=='I1':t['name']='I1 · Overlay A / opening'
    seen={}
    for i,src in enumerate((a,b)):
        for m in src['media']:seen[m['id']]=m
        for original in src['clips']:
            c=deepcopy(original);c['id']=store.new_id('c');c['start']+=opening
            c['track']=('V1' if i==0 else 'V2') if c['track']=='V1' else ('I1' if i==0 else 'I2')
            c.update(scale=.48,x=(.25+.5*i if layout=='side_by_side' else .5),y=(.5 if layout=='side_by_side' else .25+.5*i),keyframes={},video_fade_in=0,comparison_side='AB'[i]);p['clips'].append(c)
    work=store.dirs()['media']/('comparison_'+p['id']);work.mkdir(parents=True,exist_ok=False)
    w,h=(1920,1080) if s['resolution']=='1080p' else (1280,720)
    def text(draw,value,x,y,size,bold=False,max_width=None,fill="white"):
        font=dm._font(size,bold)
        while size>12 and draw.textlength(value,font=font)>(max_width or w*.88):
            size-=2;font=dm._font(size,bold)
        draw.text((x,y),value,font=font,fill=fill,anchor='mm')
    def add_card(label,at,dur):
        if not dur:return
        im=Image.new('RGB',(w,h),'#101820');d=ImageDraw.Draw(im)
        # Same family of restrained procedural waves as the institutional opening.
        for j in range(9):
            points=[(x,round(h*(-.65+j*.23)+.37*h*x/w+.09*h*math.sin(x/w*math.pi*1.4+j*.28))) for x in range(0,w+max(1,w//120),max(1,w//120))]
            v=18+(j%3)*6;d.polygon(points+[(w,h),(0,h)],fill=(v,v+3,v+7))
        d.rectangle((0,0,w,round(h*.012)),fill=s['accent'])
        text(d,settings['title'],w//2,round(h*.19),round(h*.038),True)
        text(d,'PERBANDINGAN PANTAUAN UDARA' if label=='opening' else 'RINGKASAN KELENGKAPAN',w//2,round(h*.29),round(h*.042),True)
        if logo:
            asset=dm._asset(logo,work/'logo.png')
            if asset:
                with Image.open(asset) as raw:
                    lg=raw.convert('RGBA');lg.thumbnail((round(w*.2),round(h*.12)));im.paste(lg,((w-lg.width)//2,round(h*.035)),lg)
        for i,(node,day) in enumerate((left,right)):
            y=round(h*(.47+i*.22));text(d,f'{"AB"[i]} · {node}',w//2,y,round(h*.041),True)
            text(d,f'{day} · '+(f'{(hour_a,hour_b)[i]:02d}:00 · ' if slots==1 else '')+f'{(na,nb)[i]}/{slots} slot valid',w//2,y+round(h*.07),round(h*.028))
        path=work/(label+'.png');im.save(path);m=media.register_file(str(path),label+'.png');seen[m['id']]=media.public(m)
        p['clips'].append({'id':store.new_id('c'),'track':'I1','media_id':m['id'],'start':at,'duration':dur,'in':0,'scale':1,'x':.5,'y':.5,'opacity':1})
        if label=='opening':p['settings']['comparison']['opening_media_id']=m['id']
    # Shared editorial frame uses only the free space outside both full-aspect panels.
    # It remains a separate, editable image layer and never covers the drone image.
    frame=Image.new('RGBA',(w,h));draw=ImageDraw.Draw(frame)
    col=s['accent'];c2='#e0e7ef'
    if layout=='side_by_side':
        text(draw,settings['title'],w//2,round(h*.067),round(h*.031),True)
        text(draw,'PERBANDINGAN  /  PANTAUAN UDARA',w//2,round(h*.119),round(h*.025),True,fill=col)
        for i,(node,day) in enumerate((left,right)):
            x=round(w*(.25+.5*i));label=f'{"AB"[i]}  ·  {node}'
            text(draw,label,x,round(h*.187),round(h*.031),True,max_width=w*.45)
            text(draw,day,x,round(h*.23),round(h*.021),max_width=w*.45,fill=c2)
            x0=round(w*(.25+.5*i-.24));x1=round(w*(.25+.5*i+.24));y0=round(h*.26);y1=round(h*.74)
            draw.rectangle((x0-1,y0-1,x1+1,y1+1),outline=col,width=max(1,round(h*.002)))
        text(draw,'Jam rujukan sesuai masing-masing rekaman  ·  Footage dipertahankan utuh',w//2,round(h*.835),round(h*.024),max_width=w*.94,fill=c2)
        text(draw,f'A: {na}/{slots} slot tersedia     |     B: {nb}/{slots} slot tersedia',w//2,round(h*.889),round(h*.023),fill=col)
    else:
        for i,(node,day) in enumerate((left,right)):
            y=round(h*(.25+.5*i));text(draw,'PEMANTAUAN '+'AB'[i],round(w*.13),y-round(h*.06),round(h*.024),True,max_width=w*.22,fill=col)
            text(draw,node,round(w*.13),y,round(h*.028),True,max_width=w*.22)
            text(draw,day,round(w*.13),y+round(h*.045),round(h*.022),max_width=w*.22,fill=c2)
            text(draw,f'{(na,nb)[i]}/{slots} slot tersedia',round(w*.87),y,round(h*.022),max_width=w*.22,fill=c2)
            draw.rectangle((round(w*.26)-1,round(h*(.25+.5*i-.24))-1,round(w*.74)+1,round(h*(.25+.5*i+.24))+1),outline=col,width=max(1,round(h*.002)))
    path=work/'comparison_frame.png';frame.save(path);m=media.register_file(str(path),'Bingkai perbandingan.png');seen[m['id']]=media.public(m)
    p['clips'].append({'id':store.new_id('c'),'track':'I3','media_id':m['id'],'start':opening,'duration':slots*seconds,'in':0,'scale':1,'x':.5,'y':.5,'opacity':1})
    add_card('opening',0,opening);add_card('closing',opening+slots*seconds,closing)
    p['media']=list(seen.values());saved=store.save_project(p)
    return {'id':saved['id'],'actual_clips':na+nb,'left_clips':na,'right_clips':nb,'slots':2*slots,'slots_per_side':slots,'url':'/compiler/#/p/'+saved['id'],'thumbnail_url':'/api/compiler/media/'+p['settings']['comparison']['opening_media_id']+'/file?proxy=0'}
