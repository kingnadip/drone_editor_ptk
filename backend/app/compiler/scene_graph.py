"""Versioned clip scene graph shared by compiler preview and FFmpeg export.
Times are seconds relative to the clip; endpoints hold, interpolation belongs to the destination key.
"""
import math
import re

VERSION = 2
LIMITS = {'x': (-.5, 1.5), 'y': (-.5, 1.5), 'offset_x': (-1.5, 1.5), 'offset_y': (-1.5, 1.5), 'opacity': (0, 1)}
EFFECTS = ('mirror_x', 'mirror_y', 'grayscale')


def normalize_clip(c, kind):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', str(c.get('id', ''))):
        raise ValueError('ID layer tidak valid.')
    allowed = {'opacity', 'offset_x', 'offset_y'} if kind == 'text' else {'opacity', 'x', 'y'} if kind in ('video','image') else set()
    raw = c.get('keyframes', {})
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise ValueError('Properti keyframe tidak didukung pada layer ini.')
    result = {}
    for name, keys in raw.items():
        if not isinstance(keys, list) or len(keys) > 16:
            raise ValueError('Maksimum 16 keyframe per properti.')
        values = {}
        for k in keys:
            if not isinstance(k, dict): raise ValueError('Keyframe tidak valid.')
            t, v = float(k['time']), float(k['value'])
            ease = k.get('ease', 'linear')
            if not math.isfinite(t) or not math.isfinite(v) or not 0 <= t <= 86400 or not LIMITS[name][0] <= v <= LIMITS[name][1] or ease not in ('linear', 'smooth', 'hold'):
                raise ValueError('Nilai/waktu/interpolasi keyframe tidak valid.')
            values[round(t, 6)] = {'time': round(t, 6), 'value': v, 'ease': ease}
        if values: result[name] = [values[t] for t in sorted(values)]
    effects = c.get('effects', [])
    if not isinstance(effects, list) or any(not isinstance(e,str) or e not in EFFECTS for e in effects) or (effects and kind not in ('video','image')):
        raise ValueError('Efek tidak didukung pada layer ini.')
    shape = c.get('shape')
    if shape is not None:
        if kind != 'text' or not isinstance(shape, dict) or shape.get('kind') not in ('rectangle','ellipse'):
            raise ValueError('Shape hanya didukung pada track teks/grafik.')
        w,h = float(shape.get('width',.25)), float(shape.get('height',.12))
        fill=shape.get('fill','#102438')
        if not all(math.isfinite(v) and .01 <= v <= 1 for v in (w,h)) or not isinstance(fill,str) or not re.fullmatch(r'#[0-9a-fA-F]{6}',fill):
            raise ValueError('Ukuran atau warna shape tidak valid.')
        padding=float(shape.get('padding',.08)); radius=float(shape.get('radius',.04)); stroke_width=float(shape.get('stroke_width',0))
        stroke=shape.get('stroke')
        if not math.isfinite(padding) or not 0<=padding<=.2 or not math.isfinite(radius) or not 0<=radius<=.2 or not math.isfinite(stroke_width) or not 0<=stroke_width<=20:
            raise ValueError('Padding, radius, atau border shape tidak valid.')
        if stroke is not None and (not isinstance(stroke,str) or not re.fullmatch(r'#[0-9a-fA-F]{6}',stroke)):
            raise ValueError('Warna border shape tidak valid.')
        text_align=shape.get('text_align','center');text_v_align=shape.get('text_v_align','middle')
        if text_align not in ('left','center','right') or text_v_align not in ('top','middle','bottom'):
            raise ValueError('Perataan teks dalam shape tidak valid.')
        c['shape']={'kind':shape['kind'],'width':w,'height':h,'fill':fill,'padding':padding,'radius':radius,
                    'stroke':stroke,'stroke_width':stroke_width,'text_align':text_align,'text_v_align':text_v_align}
    adjustment = c.get('adjustment')
    if adjustment is not None:
        if kind != 'video' or not isinstance(adjustment, dict) or set(adjustment) - {'brightness','contrast','saturation','blur'}:
            raise ValueError('Adjustment layer hanya didukung pada track video dengan parameter yang diizinkan.')
        limits = {'brightness': (-1.0, 1.0, 0.0), 'contrast': (0.0, 3.0, 1.0),
                  'saturation': (0.0, 3.0, 1.0), 'blur': (0.0, 30.0, 0.0)}
        cleaned = {}
        for key, (lo, hi, default) in limits.items():
            value = float(adjustment.get(key, default))
            if not math.isfinite(value) or not lo <= value <= hi:
                raise ValueError('Nilai adjustment layer di luar batas.')
            cleaned[key] = value
        c['adjustment'] = cleaned
    c['keyframes'] = result
    c['effects'] = [e for e in EFFECTS if e in effects]
    return c


def num(v):
    return format(float(v), '.10g')


def expression(keys, t, default):
    """Generate an allowlisted numeric FFmpeg expression, no arbitrary user expressions."""
    if not keys: return num(default)
    expr = num(keys[-1]['value'])
    for a,b in reversed(list(zip(keys,keys[1:]))):
        av,bv = num(a['value']),num(b['value'])
        u = f'(({t})-{num(a["time"])})/{num(b["time"]-a["time"])}'
        ease = b.get('ease','linear')
        q = f'({u})*({u})*(3-2*({u}))' if ease == 'smooth' else '0' if ease == 'hold' else u
        expr = f'if(lt({t},{num(b["time"])}),{av}+({bv}-({av}))*({q}),{expr})'
    return f'if(lt({t},{num(keys[0]["time"])}),{num(keys[0]["value"])},{expr})'
