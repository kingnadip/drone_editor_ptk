"""Deterministic local raster for reusable text/shape scenes.
Browser and Pillow font metrics are not guaranteed identical; no change to manual Canvas exports.
"""
import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageColor
from ..services.institutional_template import font
from .scene_graph import expression


def rgba(value,alpha=1):
    return (*ImageColor.getrgb(value)[:3],round(max(0,min(1,float(alpha)))*255))


def raster(c,w,h,path):
    im=Image.new('RGBA',(w,h));d=ImageDraw.Draw(im)
    keys=c.get('keyframes',{}); ox=0 if keys.get('offset_x') else float(c.get('offset_x',0));oy=0 if keys.get('offset_y') else float(c.get('offset_y',0))
    if c.get('shape'):
        s=c['shape'];x=(.5+ox)*w;y=(.5+oy)*h;sw=s['width']*w;sh=s['height']*h
        bounds=(x-sw/2,y-sh/2,x+sw/2,y+sh/2)
        if s['kind']=='ellipse':d.ellipse(bounds,fill=s['fill'],outline=s.get('stroke'),width=max(1,round(s.get('stroke_width',0))))
        else:
            radius=max(0,round(min(sw,sh)*float(s.get('radius',.04))))
            if radius:d.rounded_rectangle(bounds,radius=radius,fill=s['fill'],outline=s.get('stroke'),width=max(1,round(s.get('stroke_width',0))))
            else:d.rectangle(bounds,fill=s['fill'],outline=s.get('stroke'),width=max(1,round(s.get('stroke_width',0))))
        if c.get('text'):
            lines=str(c['text']).split('\n');pad=max(2,float(s.get('padding',.08))*min(sw,sh));maxw=max(1,sw-2*pad);maxh=max(1,sh-2*pad)
            px=max(4,round(float(c.get('size',72))*min(w,h)/1080));align=s.get('text_align','center');vpos=s.get('text_v_align','middle')
            while px>4:
                f=font(px,c.get('bold',False),c.get('italic',False));boxes=[d.textbbox((0,0),line or ' ',font=f) for line in lines]
                widths=[b[2]-b[0] for b in boxes];line_heights=[b[3]-b[1] for b in boxes]
                lh=max(line_heights or [px])*1.22
                if max(widths or [1])<=maxw and lh*len(lines)<=maxh:break
                px-=1
            f=font(px,c.get('bold',False),c.get('italic',False));lh=px*1.22;total=lh*len(lines)
            left=bounds[0]+pad;right=bounds[2]-pad;top=bounds[1]+pad;bottom=bounds[3]-pad
            first_y=top if vpos=='top' else bottom-total if vpos=='bottom' else (bounds[1]+bounds[3]-total)/2
            anchor={'left':'lm','right':'rm','center':'mm'}.get(align,'mm')
            ax=left if align=='left' else right if align=='right' else (bounds[0]+bounds[2])/2
            for i,line in enumerate(lines):
                cy=first_y+i*lh+lh/2
                d.text((ax,cy),line,font=f,anchor=anchor,fill=c.get('color','#ffffff'),
                       stroke_width=max(1,round(px*.045)) if c.get('outline') else 0,
                       stroke_fill=c.get('outline_color','#000000'))
    elif c.get('text'):
        px=max(4,round(float(c.get('size',72))*min(w,h)/1080));f=font(px,c.get('bold',False),c.get('italic',False));lines=str(c['text']).split('\n');lh=px*1.22;th=lh*len(lines);tw=max([d.textlength(x or ' ',font=f) for x in lines]+[1]);pad=px*.35 if c.get('bg') else 0;margin=min(w,h)*.06
        align=c.get('align','center');ax=(margin if align=='left' else w-margin if align=='right' else w/2)+ox*w;vp=c.get('vpos','bottom');top=(margin if vp=='top' else (h-th)/2 if vp=='middle' else h-margin-th)+oy*h
        bx=ax if align=='left' else ax-tw if align=='right' else ax-tw/2
        if c.get('bg'):d.rounded_rectangle((bx-pad,top-pad,bx+tw+pad,top+th+pad),radius=px*.18,fill=rgba(c.get('bg_color','#000000'),c.get('bg_opacity',.55)))
        anchor={'left':'lt','right':'rt','center':'mt'}.get(align,'mt')
        for i,line in enumerate(lines):
            y=top+i*lh+(lh-px)/2
            if c.get('shadow'):d.text((ax+px*.04,y+px*.05),line,font=f,anchor=anchor,fill=(0,0,0,166))
            d.text((ax,y),line,font=f,anchor=anchor,fill=c.get('color','#ffffff'),stroke_width=max(1,round(px*.045)) if c.get('outline') else 0,stroke_fill=c.get('outline_color','#000000'))
    im.save(path)
    return Path(path)


def append_scene(inputs,graph,clips,w,h,work,prefix='scene'):
    """Append validated layer-local animation to existing [v] output."""
    graph=graph.removesuffix('[v]')+'[scene_base]';cur='scene_base';idx=2
    # Existing Daily graph has precisely two inputs (footage and institutional PNG).
    for n,c in enumerate(clips):
        if not c.get('text') and not c.get('shape'):continue
        path=raster(c,w,h,work/f'{prefix}_{n:02d}.png');dur=float(c['duration']);start=float(c['start']);keys=c.get('keyframes',{})
        inputs.extend(['-loop','1','-framerate','30','-t',str(dur),'-i',str(path)])
        chain=f'[{idx}:v]format=yuva420p,setpts=PTS-STARTPTS'
        if keys.get('opacity'):chain+=f",geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='alpha(X,Y)*({expression(keys['opacity'],'T',1)})'"
        elif float(c.get('opacity',1))<1:chain+=f",colorchannelmixer=aa={float(c.get('opacity',1)):.6f}"
        fin=min(dur,float(c.get('video_fade_in',0)));fout=min(dur,float(c.get('video_fade_out',0)))
        if fin>0:chain+=f',fade=t=in:st=0:d={fin:.6f}:alpha=1'
        if fout>0:chain+=f',fade=t=out:st={dur-fout:.6f}:d={fout:.6f}:alpha=1'
        label=f'scene_art{n}';out=f'scene_out{n}';t=f'(t-{start:.6f})'
        x=expression(keys.get('offset_x'),t,0);y=expression(keys.get('offset_y'),t,0)
        graph+=f";{chain},setpts=PTS+{start:.6f}/TB[{label}];[{cur}][{label}]overlay=x='({x})*{w}':y='({y})*{h}':eval=frame:eof_action=pass:enable='gte(t,{start:.6f})*lt(t,{start+dur:.6f})'[{out}]"
        cur=out;idx+=1
    return inputs,graph+';'+f'[{cur}]null[v]'
