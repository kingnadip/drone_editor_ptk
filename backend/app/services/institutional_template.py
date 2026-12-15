"""Institutional broadcast graphics, no Adobe or neural inference required."""
from datetime import date, datetime, timedelta
from pathlib import Path
import math, os
from PIL import Image, ImageDraw, ImageFont, ImageColor

MONTHS=('Jan','Feb','Mar','Apr','Mei','Jun','Jul','Agu','Sep','Okt','Nov','Des')

def date_label(value):
    d=date.fromisoformat(str(value)); return f'{d.day:02d} {MONTHS[d.month-1]} {d.year}'

def day_offset(day,reference):
    if not reference:return None
    n=(date.fromisoformat(day)-date.fromisoformat(reference)).days
    return f'H{n:+d}' if n else 'H'

def time_label(item,hour,minutes=0):
    if not item:return f'Slot {hour:02d}:00–{hour:02d}:59'
    dt=datetime.fromisoformat(item['time']); start=dt.strftime('%H:%M')
    if minutes:
        end=dt+timedelta(minutes=minutes)
        return start+'–'+end.strftime('%H:%M')+(' (+1)' if end.date()!=dt.date() else '')
    return start

def font(size,bold=False,italic=False):
    size=max(8,int(size)); suffix='BoldItalic' if bold and italic else 'Bold' if bold else 'Italic' if italic else 'Regular'
    roots=[Path(os.environ.get('LOCALAPPDATA',''))/'Microsoft'/'Windows'/'Fonts',Path(os.environ.get('WINDIR','C:/Windows'))/'Fonts',Path('/usr/share/fonts/truetype/dejavu')]
    names=[f'Poppins-{suffix}.ttf','arialbi.ttf' if bold and italic else 'arialbd.ttf' if bold else 'ariali.ttf' if italic else 'arial.ttf','DejaVuSans-BoldOblique.ttf' if bold and italic else 'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans-Oblique.ttf' if italic else 'DejaVuSans.ttf']
    for name in names:
        for root in roots:
            p=root/name
            if p.is_file():return ImageFont.truetype(str(p),size)
    return ImageFont.load_default(size=size)

def _text(draw,xy,text,size,maxw,fill='white',bold=False,italic=False,anchor='mm',stroke=0):
    text=str(text)
    while size>9 and draw.textlength(text,font=font(size,bold,italic))>maxw:size-=1
    f=font(size,bold,italic)
    while text and draw.textlength(text,font=f)>maxw:text=text[:-1]
    draw.text(xy,text,font=f,fill=fill,anchor=anchor,stroke_width=stroke,stroke_fill=(0,0,0,210))

def _logo(im,logo,box):
    if not logo:return
    with Image.open(logo) as source:
        a=source.convert('RGBA'); a.thumbnail((box[2],box[3]),Image.Resampling.LANCZOS)
        im.alpha_composite(a,(box[0]+(box[2]-a.width)//2,box[1]+(box[3]-a.height)//2))

def _rgb(value):return ImageColor.getrgb(value)[:3]

def _count(value):
    if value is None:return '—'
    if isinstance(value,(int,float)):return f'{value:,}'.replace(',','.')
    return str(value).strip()

def overlay(path,node,day,hour,item,w,h,logo,art,accent,settings):
    """Normalized geometry; transparent center, dark/bright footage readable via card and strokes."""
    im=Image.new('RGBA',(w,h)); S=lambda x:round(x*h/1080)
    if art:
        with Image.open(art) as a:im.alpha_composite(a.convert('RGBA').resize((w,h),Image.Resampling.LANCZOS))
    d=ImageDraw.Draw(im); opts=settings.get('institutional') or {}; stats=dict(settings.get('official_statistics') or {})
    if item:
        if item.get('passengers') is not None:stats['passengers']=item.get('passengers')
        if item.get('vehicles') is not None:stats['vehicles']=item.get('vehicles')
    scale=opts.get('panel_scale',1.0); U=lambda x:S(x*scale)
    x=round(w*.052); y=round(h*.054); cw=U(192); rh=U(118); alpha=round(opts.get('opacity',.78)*255)
    border=(*_rgb(accent),max(alpha,180)); light=(238,242,245,alpha); strip=(*_rgb(accent),max(alpha,225)); dark=(15,22,28,255)
    d.rounded_rectangle((x,y,x+cw,y+rh),radius=U(3),fill=light,outline=border,width=max(1,U(4)))
    offset=day_offset(day,opts.get('reference_date'))
    if offset:
        _text(d,(x+cw//2,y+U(47)),offset,U(61),cw-U(14),dark,True)
        _text(d,(x+cw//2,y+U(94)),date_label(day),U(22),cw-U(12),dark,True)
    else:
        _text(d,(x+cw//2,y+U(57)),date_label(day),U(27),cw-U(12),dark,True)
    y+=rh; sh=U(30); d.rectangle((x,y,x+cw,y+sh),fill=strip)
    # Dark or white ink chosen for the translucent accent strip via a solid backing if needed.
    rgb=_rgb(accent); ink=(0,0,0,255) if sum(c*f for c,f in zip(rgb,(.299,.587,.114)))>145 else (255,255,255,255)
    _text(d,(x+cw//2,y+sh//2),time_label(item,hour,opts.get('window_minutes',0)),U(21),cw-U(8),ink,True,stroke=0)
    y+=sh+U(8)
    if item:
        traffic=item.get('traffic') or item.get('traffic_condition') or 'Tidak Teridentifikasi'
        try:
            from .metadata_normalization import normalize_traffic_condition
            traffic=normalize_traffic_condition(traffic)
        except Exception:traffic=str(traffic or 'Tidak Teridentifikasi')
        sw=U(268);th=U(27)
        d.rounded_rectangle((x,y,x+sw,y+th),radius=U(3),fill=(15,22,28,230),outline=border,width=max(1,U(1)))
        _text(d,(x+sw//2,y+th//2),f'KONDISI LALU LINTAS · {traffic}',U(16),sw-U(12),(245,248,250,255),True,stroke=0)
        y+=th+U(8)
    if item and (opts.get('show_empty_statistics') or stats.get('passengers') is not None or stats.get('vehicles') is not None):
        sw=U(268)
        for name,key in [('Penumpang','passengers'),('Kendaraan','vehicles')]:
            if stats.get(key) is None and not opts.get('show_empty_statistics'):continue
            d.rounded_rectangle((x,y,x+sw,y+U(30)),radius=U(3),fill=(240,244,246,max(alpha,220)))
            # Original vector icons (no external asset/license).
            d.rectangle((x+U(2),y+U(2),x+U(34),y+U(28)),fill=(*rgb,255))
            ix=x+U(18); iy=y+U(14); ic=ink
            if key=='passengers':
                d.ellipse((ix-U(4),iy-U(10),ix+U(4),iy-U(2)),fill=ic);d.line((ix,iy-U(1),ix,iy+U(5)),fill=ic,width=U(3));d.line((ix-U(7),iy+U(1),ix+U(7),iy+U(1)),fill=ic,width=U(2));d.line((ix-U(5),iy+U(11),ix,iy+U(5),ix+U(5),iy+U(11)),fill=ic,width=U(2))
            else:
                d.rounded_rectangle((ix-U(10),iy-U(6),ix+U(10),iy+U(5)),radius=U(3),outline=ic,width=max(1,U(2)));d.ellipse((ix-U(8),iy+U(3),ix-U(3),iy+U(9)),fill=ic);d.ellipse((ix+U(3),iy+U(3),ix+U(8),iy+U(9)),fill=ic)
            _text(d,(x+U(42),y+U(15)),f'{_count(stats.get(key))} {name}' if stats.get(key) is not None else name,U(18),sw-U(48),dark,False,anchor='lm');y+=U(33)
        for line in (stats.get('coverage'),stats.get('source')):
            if not line:continue
            d.rounded_rectangle((x,y,x+sw,y+U(25)),radius=U(3),fill=(15,22,28,220));_text(d,(x+U(6),y+U(12)),line,U(15),sw-U(12),anchor='lm');y+=U(28)
    if item:
        dt=datetime.fromisoformat(item['time']); tz=dt.strftime('%z'); tz={'+0700':'WIB','+0800':'WITA','+0900':'WIT'}.get(tz,tz or 'zona tidak diketahui')
        label=('Jendela rujukan · ' if opts.get('window_minutes') else 'Waktu kejadian · ')+tz
        _text(d,(x,y+U(12)),label,U(15),U(268),anchor='lm',stroke=max(1,S(2)))
    _logo(im,logo,(round(w*.80),round(h*.045),round(w*.15),round(h*.12)))
    _text(d,(x,round(h*.935)),node,S(28),round(w*.65),bold=True,anchor='lm',stroke=max(1,S(3)))
    _text(d,(round(w*.95),round(h*.935)),'00.00–23.59 WIB',S(18),round(w*.24),bold=True,anchor='rm',stroke=max(1,S(2)))
    if not item:_text(d,(w//2,h//2),'DATA VIDEO TIDAK TERSEDIA',S(42),round(w*.85),bold=True,stroke=max(1,S(3)))
    im.save(path)

def title_card(node,day,w,h,logo,settings,label,actual_clips):
    opts=settings.get('institutional') or {}; im=Image.new('RGBA',(w,h),(12,12,12,255)); d=ImageDraw.Draw(im)
    # Layered diagonal wave shapes, generated locally, no stock artwork.
    for j in range(9):
        points=[]
        for x in range(0,w+max(1,w//120),max(1,w//120)):
            y=h*(-.65+j*.23)+.37*h*x/w+.09*h*math.sin(x/w*math.pi*1.4+j*.28)
            points.append((x,round(y)))
        v=20+(j%3)*7
        d.polygon(points+[(w,h),(0,h)],fill=(v,v,v,255))
    _logo(im,logo,(round(w*.38),round(h*.28),round(w*.24),round(h*.18)))
    _text(d,(w//2,round(h*.51)),settings.get('title','MONITORING TRANSPORTASI'),round(h*.031),round(w*.88))
    if opts.get('subtitle'):_text(d,(w//2,round(h*.56)),opts['subtitle'],round(h*.039),round(w*.90),bold=True,italic=True)
    _text(d,(w//2,round(h*.62)),node.upper(),round(h*.060),round(w*.90),bold=True)
    _text(d,(w//2,round(h*.69)),date_label(day),round(h*.030),round(w*.88))
    if opts.get('period_start') and opts.get('period_end'):
        _text(d,(w//2,round(h*.74)),f"Periode kegiatan: {date_label(opts['period_start'])} – {date_label(opts['period_end'])}",round(h*.023),round(w*.9))
    if label=='closing':_text(d,(w//2,round(h*.81)),f'{actual_clips}/24 slot rekaman tersedia' if actual_clips is not None else 'Preview penutup · kelengkapan dihitung saat render',round(h*.026),round(w*.9),bold=True)
    return im.convert('RGB')
