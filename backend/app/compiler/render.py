"""Render komposisi timeline Video Compiler menjadi satu video final dengan FFmpeg native.

Model komposisi (sama persis dengan preview di browser):
* Kanvas W×H dengan warna latar; durasi = panjang timeline.
* Track visual ditumpuk dari bawah ke atas mengikuti urutan track (V1 paling bawah secara default).
  Di dalam satu track, klip yang mulai belakangan berada di atas (dipakai untuk crossfade).
* Klip visual: sumber di-"contain" ke kanvas, dikalikan ``scale``, titik tengahnya di (x·W, y·H),
  opacity, serta fade in/out alpha (fade dari/ke lapisan di bawahnya — di V1 berarti dari/ke hitam).
* Teks: gambar PNG transparan seukuran kanvas yang dirender browser (font & gaya identik dengan preview).
* Audio: setiap klip memiliki volume × volume track, amplop fade in/out dengan volume awal/akhir,
  lalu ditempatkan (adelay) dan dicampur tanpa normalisasi agar level tetap seperti yang diatur.
"""
from __future__ import annotations

import base64
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from ..core.logging_setup import get_logger
from ..services import hardware_service
from ..services.video_service import ffmpeg_exe, run_cmd, run_ffmpeg_progress
from . import media as media_mod
from . import store, render_history
from .scene_graph import expression
from .store import CompilerError

log = get_logger("compiler.render")
# Up to three queued renders can wait concurrently. The shared UAIP admission
# gate remains the authority for actual CPU/RAM/disk concurrency, so this does
# not force three simultaneous FFmpeg encoders on a constrained workstation.
_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="compiler-render")
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_retry_counts: dict[str, int] = {}
_retry_timers: dict[str, threading.Timer] = {}

ASPECTS = {"16:9": 16 / 9, "9:16": 9 / 16, "1:1": 1.0, "4:3": 4 / 3}
RESOLUTIONS = {"720": 720, "1080": 1080, "1440": 1440, "2160": 2160}
FPS_OPTIONS = (24, 25, 30, 50, 60)
QUALITY = {  # (preset, CRF H.264, CRF H.265)
    "high": ("slow", 18, 22),
    "very_high": ("slow", 16, 20),
    "max": ("veryslow", 14, 18),
}
AUDIO_BITRATE = "320k"


def _even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


def _reference_media(p: dict) -> dict | None:
    lib = store.all_media()
    v1 = sorted((c for c in p["clips"] if c["track"] == "V1" and c.get("media_id")), key=lambda c: c["start"])
    for c in v1 + [c for c in p["clips"] if c.get("media_id")]:
        m = lib.get(c["media_id"])
        if m and m["kind"] in ("video", "image") and m.get("width"):
            return m
    return None


def canvas(p: dict, export: dict | None = None) -> dict:
    """Ukuran kanvas & fps output dari pengaturan proyek + ekspor."""
    export = {**p.get("export", {}), **(export or {})}
    ref = _reference_media(p)
    aspect = p["settings"].get("aspect", "16:9")
    res = str(export.get("resolution", "1080"))
    if aspect == "original":
        rw, rh = (ref["width"], ref["height"]) if ref else (1920, 1080)
        ratio = rw / rh
    else:
        ratio = ASPECTS.get(aspect, 16 / 9)
        rw = rh = None
    if res == "source":
        if aspect == "original" and ref:
            w, h = rw, rh
        else:
            short = min(ref["width"], ref["height"]) if ref else 1080
            w, h = (short * ratio, short) if ratio >= 1 else (short, short / ratio)
    else:
        short = RESOLUTIONS.get(res, 1080)
        w, h = (short * ratio, short) if ratio >= 1 else (short, short / ratio)
    fps_opt = export.get("fps", "source")
    if fps_opt in ("source", None, ""):
        fps = (ref or {}).get("fps") if ref and ref["kind"] == "video" else None
        fps = fps or float(p["settings"].get("fps") or 30)
        fps = min(fps, 60.0)
    else:
        fps = float(fps_opt)
    return {"width": _even(w), "height": _even(h), "fps": round(fps, 3), "aspect": aspect}


def _fit(mw: int, mh: int, cw: int, ch: int, scale: float) -> tuple[int, int]:
    r = min(cw / mw, ch / mh) * max(0.01, scale)
    return _even(mw * r), _even(mh * r)


def _ffnum(x: float) -> str:
    return f"{x:.4f}".rstrip("0").rstrip(".") if x % 1 else str(int(x))


def _vol_expr(base: float, dur: float, fi: float, fo: float, vs: float, ve: float) -> str:
    """Amplop volume per frame audio (t relatif terhadap awal klip)."""
    parts = "1"
    if fo > 0:
        fo = min(fo, dur)
        parts = f"if(gt(t,{dur - fo:.4f}),{ve:.4f}+(1-{ve:.4f})*max(0,{dur:.4f}-t)/{fo:.4f},{parts})"
    if fi > 0:
        fi = min(fi, dur)
        parts = f"if(lt(t,{fi:.4f}),{vs:.4f}+(1-{vs:.4f})*t/{fi:.4f},{parts})"
    return f"{base:.4f}*({parts})"


def build(p: dict, export: dict, text_images: dict[str, str], workdir: Path, *, canvas_override=None) -> dict:
    """Susun argumen FFmpeg (input + filter_complex script). Mengembalikan dict cmd/duration/info."""
    cv = canvas_override or canvas(p, export)
    W, H, fps = cv["width"], cv["height"], cv["fps"]
    D = store.project_duration(p)
    if D <= 0:
        raise CompilerError("Timeline masih kosong — tambahkan minimal satu klip.")
    lib = store.all_media()
    tracks = {t["id"]: t for t in p["tracks"]}
    inputs: list[list[str]] = []
    graph: list[str] = []
    audio_labels: list[str] = []
    bg = (p["settings"].get("background") or "#000000").lstrip("#")
    graph.append(f"color=c=0x{bg}:s={W}x{H}:r={_ffnum(fps)}:d={D:.4f},format=yuv420p,setsar=1[base]")
    cur = "base"
    n_vis = 0

    # ------------------------------------------------------------------ visual (bawah -> atas)
    visual_tracks = [t for t in p["tracks"] if t["kind"] in ("video", "image", "text")]
    for t in reversed(visual_tracks):
        if t.get("hidden"):
            continue
        clips = sorted((c for c in p["clips"] if c["track"] == t["id"]), key=lambda c: c["start"])
        for c in clips:
            start, dur = float(c["start"]), float(c["duration"])
            if start >= D:
                continue
            dur = min(dur, D - start)
            if t["kind"] == "video" and isinstance(c.get('adjustment'), dict) and not c.get('media_id'):
                a = c['adjustment']
                filters = (f"eq=brightness={float(a.get('brightness',0)):.5f}:"
                           f"contrast={float(a.get('contrast',1)):.5f}:"
                           f"saturation={float(a.get('saturation',1)):.5f}:"
                           f"enable='gte(t,{start:.6f})*lt(t,{start+dur:.6f})'")
                if float(a.get('blur', 0)) > 0:
                    filters += f",gblur=sigma={float(a['blur']):.4f}:enable='gte(t,{start:.6f})*lt(t,{start+dur:.6f})'"
                out = f"adj{n_vis}"
                graph.append(f"[{cur}]{filters},format=yuv420p[{out}]")
                cur = out
                n_vis += 1
                continue
            idx = len(inputs)
            if t["kind"] == "text":
                data = text_images.get(c["id"])
                png = workdir / f"text_{c['id']}.png"
                if not data:
                    if not (c.get('text') or c.get('shape')):continue
                    from .scene_raster import raster
                    raster(c,W,H,png)
                else:png.write_bytes(base64.b64decode(data.split(",", 1)[-1]))
                inputs.append(["-loop", "1", "-framerate", _ffnum(fps), "-t", f"{dur:.4f}", "-i", str(png)])
                sw, sh, ox, oy = W, H, 0, 0
            else:
                m = lib.get(c.get("media_id") or "")
                if not m:
                    raise CompilerError(f"Media untuk klip di {t['id']} tidak ada di pustaka.")
                if not Path(m["path"]).is_file():
                    raise CompilerError(f"File sumber tidak ditemukan: {m['path']}")
                if m["kind"] == "image":
                    inputs.append(["-loop", "1", "-framerate", _ffnum(fps), "-t", f"{dur:.4f}", "-i", m["path"]])
                else:
                    inputs.append(["-ss", f"{float(c.get('in', 0)):.4f}", "-t", f"{dur:.4f}", "-i", m["path"]])
                sw, sh = _fit(m["width"] or W, m["height"] or H, W, H, float(c.get("scale", 1.0)))
                ox = round(float(c.get("x", 0.5)) * W - sw / 2)
                oy = round(float(c.get("y", 0.5)) * H - sh / 2)
            chain = [f"[{idx}:v:0]setpts=PTS-STARTPTS", f"fps={_ffnum(fps)}"]
            if t["kind"] != "text":
                chain.append(f"scale={sw}:{sh}:flags=lanczos")
            chain += ["setsar=1", "format=yuva420p"]
            keys = c.get("keyframes", {})
            effects = c.get("effects", [])
            if "mirror_x" in effects: chain.append("hflip")
            if "mirror_y" in effects: chain.append("vflip")
            if "grayscale" in effects: chain.append("hue=s=0")
            # Opacity uses clip-local PTS before the final timeline shift.
            if keys.get("opacity"):
                alpha = expression(keys["opacity"], "T", 1)
                chain.append(f"geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='alpha(X,Y)*({alpha})'")
            op = float(c.get("opacity", 1.0))
            if not keys.get("opacity") and op < 0.999:
                chain.append(f"colorchannelmixer=aa={max(0.0, op):.4f}")
            fin = float(c.get("video_fade_in", 0) or 0)
            if c.get("transition") == "crossfade":
                fin = max(fin, float(c.get("transition_duration", 1.0) or 0))
            fout = float(c.get("video_fade_out", 0) or 0)
            if fin > 0:
                chain.append(f"fade=t=in:st=0:d={min(fin, dur):.4f}:alpha=1")
            if fout > 0:
                fo = min(fout, dur)
                chain.append(f"fade=t=out:st={dur - fo:.4f}:d={fo:.4f}:alpha=1")
            chain.append(f"setpts=PTS+{start:.4f}/TB")
            lbl = f"v{n_vis}"
            graph.append(",".join(chain) + f"[{lbl}]")
            out = f"o{n_vis}"
            tlocal = f"(t-{start:.6f})"
            if t["kind"] == "text":
                # Browser raster uses zero offset for animated axes; translate the canvas.
                if keys.get("offset_x"): ox = f"({expression(keys['offset_x'], tlocal, 0)})*{W}"
                if keys.get("offset_y"): oy = f"({expression(keys['offset_y'], tlocal, 0)})*{H}"
            else:
                if keys.get("x"): ox = f"({expression(keys['x'], tlocal, .5)})*{W}-{sw/2}"
                if keys.get("y"): oy = f"({expression(keys['y'], tlocal, .5)})*{H}-{sh/2}"
            graph.append(f"[{cur}][{lbl}]overlay=x='{ox}':y='{oy}':eval=frame:eof_action=pass:format=auto:"
                         f"enable='gte(t,{start:.6f})*lt(t,{start + dur:.6f})'[{out}]")
            cur = out
            n_vis += 1
            # audio milik klip video di track video
            if t["kind"] == "video" and m.get("has_audio") and not t.get("muted") and not c.get("source_audio_muted"):
                lab = _audio_chain(graph, idx, c, t, dur, start)
                if lab:
                    audio_labels.append(lab)

    # ------------------------------------------------------------------ audio track
    for t in p["tracks"]:
        if t["kind"] != "audio" or t.get("muted"):
            continue
        for c in sorted((c for c in p["clips"] if c["track"] == t["id"]), key=lambda c: c["start"]):
            start, dur = float(c["start"]), float(c["duration"])
            if start >= D:
                continue
            dur = min(dur, D - start)
            m = lib.get(c.get("media_id") or "")
            if not m or not m.get("has_audio"):
                continue
            if not Path(m["path"]).is_file():
                raise CompilerError(f"File sumber tidak ditemukan: {m['path']}")
            idx = len(inputs)
            inputs.append(["-ss", f"{float(c.get('in', 0)):.4f}", "-t", f"{dur:.4f}", "-i", m["path"]])
            lab = _audio_chain(graph, idx, c, t, dur, start)
            if lab:
                audio_labels.append(lab)

    graph.append(f"[{cur}]format=yuv420p[vout]")
    graph.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{D:.4f}[asil]")
    mix_in = "".join(f"[{a}]" for a in audio_labels) + "[asil]"
    graph.append(f"{mix_in}amix=inputs={len(audio_labels) + 1}:normalize=0:dropout_transition=0:duration=longest,"
                 f"atrim=0:{D:.4f},alimiter=limit=0.98:level=0:attack=5:release=50[aout]")

    script = workdir / "graph.txt"
    script.write_text(";\n".join(graph), encoding="utf-8")
    codec = export.get("codec", "h264")
    quality = export.get("quality", "very_high")
    preset, crf264, crf265 = QUALITY.get(quality, QUALITY["very_high"])
    if codec == "hevc" and _has_encoder("libx265"):
        venc = ["-c:v", "libx265", "-preset", preset if preset != "veryslow" else "slower", "-crf", str(crf265),
                "-tag:v", "hvc1", "-x265-params", "log-level=error"]
        codec_label, crf = "H.265 (HEVC)", crf265
    else:
        venc = ["-c:v", "libx264", "-preset", preset, "-crf", str(crf264), "-profile:v", "high"]
        codec_label, crf = "H.264 (AVC)", crf264
        codec = "h264"
    cmd = [ffmpeg_exe(), "-y", "-v", "error", "-hide_banner", "-filter_complex_threads", "2"]
    for a in inputs:
        i = a.index("-i")
        cmd += [*a[:i], "-threads", "1", *a[i:]]
    cmd += [*_graph_args(script), "-map", "[vout]", "-map", "[aout]",
            *venc, "-threads", "4", "-pix_fmt", "yuv420p", "-r", _ffnum(fps), "-fps_mode", "cfr",
            "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", "48000", "-ac", "2",
            "-t", f"{D:.4f}", "-movflags", "+faststart"]
    return {"cmd": cmd, "duration": D, "width": W, "height": H, "fps": fps, "codec": codec,
            "codec_label": codec_label, "crf": crf, "preset": venc[3], "inputs": len(inputs),
            "layers": n_vis, "audio_clips": len(audio_labels)}


def _audio_chain(graph: list[str], idx: int, c: dict, t: dict, dur: float, start: float) -> str | None:
    vol = float(c.get("volume", 1.0)) * float(t.get("volume", 1.0))
    if vol <= 0:
        return None
    fi, fo = float(c.get("fade_in", 0) or 0), float(c.get("fade_out", 0) or 0)
    vs, ve = float(c.get("vol_start", 0) or 0), float(c.get("vol_end", 0) or 0)
    expr = _vol_expr(vol, dur, fi, fo, vs, ve)
    ms = int(round(start * 1000))
    lbl = f"au{idx}"
    graph.append(f"[{idx}:a:0]asetpts=PTS-STARTPTS,aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                 f"atrim=0:{dur:.4f},volume='{expr}':eval=frame,adelay={ms}|{ms}[{lbl}]")
    return lbl


def _ffmpeg_major() -> int:
    if "major" not in _VER:
        try:
            out = run_cmd([ffmpeg_exe(), "-hide_banner", "-version"], timeout=30).stdout
            m = re.search(r"ffmpeg version \D*(\d+)", out)
            _VER["major"] = int(m.group(1)) if m else 0   # build git/nightly tanpa nomor versi -> 0
        except Exception:  # noqa: BLE001
            _VER["major"] = 0
    return _VER["major"]


def _graph_args(script: Path) -> list[str]:
    """Filter graph untuk FFmpeg lintas versi.

    * ``-filter_complex_script`` dihapus di FFmpeg 8, diganti ``-/filter_complex <file>`` (FFmpeg ≥ 7).
    * Graph kecil dikirim langsung (inline) — berlaku di semua versi; graph besar memakai file agar tidak
      melewati batas panjang baris perintah Windows (~32 rb karakter).
    """
    graph = script.read_text(encoding="utf-8").replace("\n", "")
    if len(graph) < 12000:
        return ["-filter_complex", graph]
    major = _ffmpeg_major()
    if major >= 7 or major == 0:
        return ["-/filter_complex", str(script)]
    return ["-filter_complex_script", str(script)]


_VER: dict[str, int] = {}
_ENC: dict[str, bool] = {}


def _has_encoder(name: str) -> bool:
    if name not in _ENC:
        try:
            _ENC[name] = f" {name} " in run_cmd([ffmpeg_exe(), "-hide_banner", "-encoders"], timeout=30).stdout
        except Exception:  # noqa: BLE001
            _ENC[name] = False
    return _ENC[name]


# ====================================================================== perkiraan & sistem
def estimate(p: dict, export: dict) -> dict:
    cv = canvas(p, export)
    D = store.project_duration(p)
    preset, crf264, crf265 = QUALITY.get(export.get("quality", "very_high"), QUALITY["very_high"])
    crf = crf265 if export.get("codec") == "hevc" else crf264
    bpp = 0.10 * (0.86 ** (crf - 16)) * (0.6 if export.get("codec") == "hevc" else 1.0)
    vbr = cv["width"] * cv["height"] * cv["fps"] * bpp
    size = (vbr + 320_000) * D / 8
    return {**cv, "duration": round(D, 3), "estimated_size_bytes": int(size),
            "encoder": "libx265" if export.get("codec") == "hevc" else "libx264", "preset": preset, "crf": crf,
            "warnings": system_warnings(cv["width"], cv["height"], D)}


def system_info() -> dict:
    hw = hardware_service.detect()
    return {"cpu_cores": hw.get("cpu_cores"), "ram_total_gb": hw.get("ram_total_gb"),
            "ram_available_gb": hw.get("ram_available_gb"), "ffmpeg": hw.get("ffmpeg_available"),
            "hevc": _has_encoder("libx265") if hw.get("ffmpeg_available") else False}


def system_warnings(w: int, h: int, dur: float) -> list[str]:
    hw = hardware_service.detect()
    warn = []
    cores = hw.get("cpu_cores") or 0
    ram = hw.get("ram_total_gb") or 0
    pixels = w * h
    if not hw.get("ffmpeg_available"):
        warn.append("FFmpeg tidak ditemukan — render tidak dapat dijalankan.")
    if pixels >= 3840 * 2160 * 0.9:
        if ram and ram < 8:
            warn.append(f"Render 4K membutuhkan RAM ≥ 8 GB (terdeteksi {ram} GB). Pilih 1080p/1440p bila render gagal.")
        if cores and cores < 4:
            warn.append(f"CPU {cores} core: render 4K kualitas maksimum akan sangat lama.")
    elif pixels >= 2560 * 1440 * 0.9 and ram and ram < 6:
        warn.append(f"RAM {ram} GB terbatas untuk 1440p; tutup aplikasi lain selama render.")
    if cores and cores <= 2 and dur > 120:
        warn.append("Prosesor 2 core: render video panjang dengan preset lambat dapat memakan waktu lama.")
    return warn


# ====================================================================== job
def _public(job: dict) -> dict:
    return {k: v for k, v in job.items() if not k.startswith("_")}


def comparison_plan(p, export, text_images, work):
    """Bound FFmpeg input count by slot. Preserve clip-local animation for contained clips.
    Static layers may span slots; reject animated/audio crossing cuts rather than change timing.
    """
    cfg=p['settings'].get('comparison')
    if not cfg:return build(p,export,text_images,work)
    from copy import deepcopy
    D=store.project_duration(p);cv=canvas(p,export)
    opening=float(cfg['opening']);step=float(cfg['seconds']);slot_count=int(cfg.get('slots_per_side',24))
    if not 1<=slot_count<=24 or not 1<=step<=60:raise CompilerError('Manifest slot perbandingan tidak valid.')
    cuts=sorted({0.,D,*[t for t in (opening+i*step for i in range(slot_count+1)) if 0<t<D]})
    if any(abs(t*cv['fps']-round(t*cv['fps']))>1e-4 for t in cuts):raise CompilerError('Batas segmen perbandingan harus tepat pada frame output.')
    kinds={t['id']:t for t in p['tracks']};lib=store.all_media();parts=[]
    for i,(a,b) in enumerate(zip(cuts,cuts[1:])):
        q=deepcopy(p);q['settings']['length']=b-a;q['clips']=[]
        for original in p['clips']:
            st=float(original['start']);en=st+float(original['duration'])
            if en<=a+1e-8 or st>=b-1e-8:continue
            c=deepcopy(original);left=max(a,st);right=min(b,en)
            if left>st+1e-8 or right<en-1e-8:
                track=kinds[c['track']];m=lib.get(c.get('media_id'),{})
                if c.get('keyframes') or any(c.get(k) for k in ('video_fade_in','video_fade_out','fade_in','fade_out','transition')) or (not track.get('muted') and (track['kind']=='audio' or m.get('has_audio'))):
                    raise CompilerError('Layer animasi/audio melewati batas slot. Potong layer pada batas slot atau hapus animasi/fade sebelum ekspor perbandingan.')
                if m.get('kind') in ('video','audio'):c['in']=float(c.get('in',0))+left-st
            c.update(start=left-a,duration=right-left);q['clips'].append(c)
        directory=work/f'segment_{i:03d}';directory.mkdir()
        # Resolve source export once, not independently per segment (opening can be a PNG).
        fixed={**export,'fps':cv['fps'],'resolution':str(min(cv['width'],cv['height']))}
        if p['settings'].get('aspect')=='original':raise CompilerError('Perbandingan memerlukan rasio output tetap (mis. 16:9).')
        part=build(q,fixed,text_images,directory,canvas_override=cv);part['output']=str(directory/'segment.mp4');parts.append(part)
    if not parts:raise CompilerError('Timeline kosong.')
    return {**parts[0], 'duration':D,'segments':parts,'inputs':max(x['inputs'] for x in parts),'layers':sum(x['layers'] for x in parts)}


def run_comparison_plan(plan, target, progress, cancelled):
    """Render sequentially, then concatenate video streams; no shell invocation."""
    done=0.;segments=plan['segments']
    for seg in segments:
        if cancelled():return -999,''
        code,err=run_ffmpeg_progress(seg['cmd']+[seg['output']],seg['duration'],lambda f:progress(.94*(done+f*seg['duration'])/plan['duration']),should_cancel=cancelled)
        if code:return code,err
        done+=seg['duration']
    manifest=Path(segments[0]['output']).parent.parent/'concat.txt'
    # Only generated relative filenames (no user path interpolation).
    manifest.write_text(''.join(f"file 'segment_{i:03d}/segment.mp4'\n" for i in range(len(segments))),encoding='utf8')
    return run_ffmpeg_progress([ffmpeg_exe(),'-y','-v','error','-f','concat','-safe','1','-i',str(manifest),'-c:v','copy','-c:a','aac','-ar','48000','-ac','2','-t',f"{plan['duration']:.4f}",'-movflags','+faststart',str(target)],plan['duration'],lambda f:progress(.94+.06*f),should_cancel=cancelled)


def _prepare_render(pid: str, export: dict | None, text_images: dict[str, str] | None, *, job_id: str | None = None, created_at: str | None = None) -> dict:
    """Build a fresh render plan from a persisted project and enqueue it durably."""
    p = store.get_project(pid)
    export = {**p["export"], **(export or {})}
    with _jobs_lock:
        if any(j["status"] in ("queued", "running") and j["project_id"] == pid for j in _jobs.values()):
            raise CompilerError("Proyek ini sedang dirender. Tunggu atau batalkan render sebelumnya.")
    d = store.dirs()
    jid = job_id or store.new_id("r")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", str(jid)):
        raise CompilerError("ID render tidak valid untuk pemulihan antrean.")
    work = d["temp"] / jid
    # A previous process may have left only an incomplete temporary render. This
    # folder is owned by the render ID and is safe to rebuild; source media remain untouched.
    if work.is_symlink():
        raise CompilerError("Folder kerja render tidak aman; symlink ditolak.")
    if work.exists():
        if work.resolve().parent != d["temp"].resolve():
            raise CompilerError("Folder kerja render keluar dari direktori sementara.")
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    plan = comparison_plan(p, export, text_images or {}, work)
    project_settings = p.get("settings") or {}
    node_name = (project_settings.get("location_name") or project_settings.get("node_name")
                 or project_settings.get("monitoring_node") or p.get("location_name") or p["name"])
    event_date = project_settings.get("event_date") or project_settings.get("date")
    event_time = project_settings.get("event_time") or project_settings.get("time")
    traffic = project_settings.get("traffic_condition") or project_settings.get("traffic")
    if export.get("filename"):
        requested_name = str(export.get("filename"))
        if not requested_name.lower().endswith(".mp4"):
            requested_name += ".mp4"
        fname = media_mod._SAFE.sub("_", requested_name)
    else:
        from ..downloader.naming import build_base_name
        base_name = build_base_name(event_date, event_time, node_name, traffic)
        fname = media_mod._SAFE.sub("_", f"Edited_{base_name}.mp4")
    from ..services.artifact_layout import node_day_dir
    node_output_dir = node_day_dir(d["renders"], node_name, event_date)
    out = node_output_dir / fname
    i = 1
    while out.exists():
        out = node_output_dir / f"{Path(fname).stem}_{i:02d}.mp4"
        i += 1
    from ..core.uaip.admission import event_priority
    event_date=str(p.get("settings",{}).get("event_date") or "")[:10]
    render_priority=event_priority(event_date)
    job = {"id": jid, "project_id": pid, "project_name": p["name"], "event_date": event_date or None,
           "priority": render_priority, "status": "queued", "progress": 0.0,
           "eta_seconds": None, "elapsed_seconds": 0,
           "message": "Ekspor masuk antrean; menunggu worker Compiler dan slot resource.",
           "wait_reason": "queue_dispatch", "retry_in_seconds": 0,
           "output_path": str(out), "filename": out.name, "created_at": created_at or store.now_iso(), "error": None,
           "settings": {"width": plan["width"], "height": plan["height"], "fps": plan["fps"],
                        "codec": plan["codec_label"], "crf": plan["crf"], "preset": plan["preset"],
                        "quality": export.get("quality"), "duration": round(plan["duration"], 3)},
           "result": None, "_cancel": False, "_work": str(work), "_plan": plan, "_verify_decode": bool(p.get("settings",{}).get("comparison")), "_spec": {"export": export, "replayable": True}}
    with _jobs_lock:
        _jobs[jid] = job
    render_history.save(job)
    _executor.submit(_run, jid)
    return _public(job)


def start_render(pid: str, export: dict | None, text_images: dict[str, str] | None) -> dict:
    return _prepare_render(pid, export, text_images)


def resume_pending_renders() -> int:
    """Rebuild queued/running Compiler jobs after restart, preserving their IDs."""
    resumed = 0
    records = render_history.recoverable()
    rank = {'critical': 0, 'priority': 1, 'normal': 2, 'background': 3}
    records.sort(key=lambda row: (rank.get(str(row.get('priority') or 'background'), 3), str(row.get('created_at') or '')))
    for record in records:
        jid = str(record.get('id') or '')
        pid = str(record.get('project_id') or '')
        if not jid or not pid or jid in _jobs:
            continue
        try:
            output = Path(str(record.get('output_path') or ''))
            render_root = store.dirs()['renders'].resolve()
            try: output_is_owned = output.resolve().is_relative_to(render_root)
            except (OSError, RuntimeError): output_is_owned = False
            if not output_is_owned: output = Path('')
            # A completed file may have been atomically published just before the
            # previous process stopped. Verify it before deciding to rerender.
            if output.is_file() and output.stat().st_size > 0:
                try: info = media_mod.probe_any(str(output))
                except Exception: info = {}
                expected = float((record.get('settings') or {}).get('duration') or 0)
                if info.get('duration') and (not expected or abs(float(info['duration']) - expected) <= .25):
                    record.update(status='done', progress=1.0, eta_seconds=0,
                                  message='Render dipulihkan: file output lolos pemeriksaan metadata.',
                                  result={"width": info["width"], "height": info["height"], "fps": info["fps"],
                                          "duration": info["duration"], "size_bytes": output.stat().st_size,
                                          "vcodec": info["vcodec"], "acodec": info["acodec"], "format": "MP4"})
                    record['_spec'] = {"export": (record.get('_spec') or {}).get('export') or {}, "replayable": True}
                    render_history.save(record)
                    continue
            spec = record.get('_spec') or {}
            _prepare_render(pid, spec.get('export') or {}, None,
                            job_id=jid, created_at=record.get('created_at'))
            resumed += 1
        except Exception as exc:  # keep other queue entries recoverable
            log.exception('Compiler render %s tidak dapat dipulihkan', jid)
            record.update(status='failed', error=f'Pemulihan antrean gagal: {str(exc)[:900]}',
                          message='Render tidak dapat dipulihkan.', eta_seconds=None)
            render_history.save(record)
    return resumed


def _run(jid: str) -> None:
    from ..core.uaip.admission import AdmissionStopped, admission_status, capacity, slot
    stop_monitor = threading.Event()
    job = _jobs[jid]
    job['_queued_epoch'] = time.time()

    def publish_wait_state():
        """Persist an actionable reason while the shared admission gate is waiting."""
        last_persist = 0.0
        while not stop_monitor.wait(5):
            try:
                status = admission_status()
                cap = capacity()
                active = int(status.get('active_slots') or 0)
                if cap <= 0:
                    reason = 'resource_limit'
                    message = 'Ekspor otomatis menunggu: kapasitas CPU/RAM/disk belum memenuhi batas aman.'
                elif status.get('production_waiters', 0) > 0:
                    reason = 'production_priority'
                    message = 'Ekspor otomatis menunggu giliran pekerjaan produksi prioritas lebih tinggi.'
                elif active >= cap:
                    reason = 'resource_admission'
                    message = f'Ekspor otomatis menunggu slot resource ({active}/{cap} slot sedang digunakan).'
                else:
                    reason = 'queue_dispatch'
                    message = 'Ekspor otomatis menunggu dispatcher Compiler.'
                with _jobs_lock:
                    current = _jobs.get(jid)
                    if not current or current.get('status') != 'queued':
                        return
                    current.update(wait_reason=reason, message=message,
                                   active_resource_slots=active, resource_slot_capacity=cap,
                                   wait_seconds=round(time.time() - float(current.get('_queued_epoch') or time.time()), 1))
                    now = time.time()
                    if now - last_persist >= 10:
                        render_history.save(current)
                        last_persist = now
            except Exception:
                log.exception('Gagal memperbarui diagnostik antrean render %s', jid)

    monitor = threading.Thread(target=publish_wait_state, name=f'compiler-wait-{jid}', daemon=True)
    monitor.start()
    try:
        with slot(priority=job.get('priority','background'), role='compiler'):
            stop_monitor.set()
            _run_admitted(jid)
    except AdmissionStopped:
        _schedule_admission_retry(jid)
    finally:
        stop_monitor.set()


def _schedule_admission_retry(jid: str) -> None:
    with _jobs_lock:
        job = _jobs.get(jid)
        if not job or job.get('status') != 'queued' or jid in _retry_timers:
            return
        attempt = _retry_counts.get(jid, 0) + 1
        _retry_counts[jid] = attempt
        delay = min(300, 15 * (2 ** min(attempt - 1, 4)))
        job.update(message=f"Menunggu slot resource CPU/RAM dan admission produksi tersedia; pemeriksaan ulang dalam {int(delay)} detik.",
                   wait_reason="resource_admission", retry_in_seconds=int(delay), queue_attempt=attempt)
        render_history.save(job)
        def retry():
            with _jobs_lock:
                _retry_timers.pop(jid, None)
                current = _jobs.get(jid)
                if not current or current.get('status') != 'queued':
                    return
            _executor.submit(_run, jid)
        timer = threading.Timer(delay, retry)
        timer.daemon = True
        _retry_timers[jid] = timer
        timer.start()


def _clear_admission_retry(jid: str) -> None:
    with _jobs_lock:
        _retry_counts.pop(jid, None)
        timer = _retry_timers.pop(jid, None)
        if timer: timer.cancel()


def _run_admitted(jid: str) -> None:
    job = _jobs[jid]
    plan = job["_plan"]
    out = Path(job["output_path"])
    part = out.with_name(out.stem + ".rendering.mp4")
    if job["_cancel"]:
        job.update(status="cancelled", message="Render dibatalkan.")
        render_history.save(job)
        _clear_admission_retry(jid)
        return
    t0 = time.time()
    performance_stages={}
    encode_started=t0
    job.update(status="running", message="Merender komposisi timeline…", wait_reason=None,
               retry_in_seconds=0, active_resource_slots=None, resource_slot_capacity=None)
    render_history.save(job)
    last_saved=0.0

    def on_progress(frac: float) -> None:
        nonlocal last_saved
        try:
            from ..services.process_control import wait_if_resumed
            if job.get("_cancel") or not wait_if_resumed():
                return
        except Exception:
            pass
        el = time.time() - t0
        job["progress"] = round(frac, 4)
        job["elapsed_seconds"] = round(el, 1)
        job["eta_seconds"] = round(el * (1 - frac) / frac, 0) if frac > 0.01 else None
        if el-last_saved>=2:
            render_history.save(job);last_saved=el

    try:
        if plan.get("segments"):
            code, err = run_comparison_plan(plan, part, on_progress, lambda: job["_cancel"])
        else:
            code, err = run_ffmpeg_progress(plan["cmd"] + [str(part)], plan["duration"], on_progress,
                                            should_cancel=lambda: job["_cancel"])
        performance_stages["encode_seconds"]=round(max(0.0,time.time()-encode_started),3)
        job["performance_stages"]=dict(performance_stages)
        if code == -999 or job["_cancel"]:
            part.unlink(missing_ok=True)
            job.update(status="cancelled", message="Render dibatalkan.", eta_seconds=None)
            return
        if code != 0:
            part.unlink(missing_ok=True)
            raise CompilerError(f"FFmpeg gagal: {err.strip()[-600:]}")
        info = media_mod.probe_any(str(part))
        if job.get('_verify_decode'):
            qa_started=time.time()
            job.update(progress=.98,message='QA teknis: memeriksa decoding dan durasi…');render_history.save(job)
            if abs(float(info.get('duration') or 0)-plan['duration'])>.25:
                raise CompilerError('Durasi ekspor studio tidak sesuai timeline.')
            check=run_cmd([ffmpeg_exe(),'-v','error','-xerror','-i',str(part),'-map','0:v:0','-f','null','-'],timeout=1800)
            if check.returncode:raise CompilerError('Decode QA studio gagal.')
            if job['_cancel']:
                part.unlink(missing_ok=True);job.update(status='cancelled',message='Render dibatalkan.');return
            job['technical_qa']='decode_passed'
            performance_stages["technical_qa_seconds"]=round(max(0.0,time.time()-qa_started),3)
        else:
            performance_stages["technical_qa_seconds"]=0.0
        publish_started=time.time()
        part.replace(out)
        performance_stages["publish_seconds"]=round(max(0.0,time.time()-publish_started),3)
        performance_stages["total_seconds"]=round(max(0.0,time.time()-t0),3)
        job.update(status="done", progress=1.0, eta_seconds=0, elapsed_seconds=round(time.time() - t0, 1),
                   message="Render selesai.", performance_stages=performance_stages,
                   result={"width": info["width"], "height": info["height"], "fps": info["fps"],
                           "duration": info["duration"], "size_bytes": out.stat().st_size,
                           "vcodec": info["vcodec"], "acodec": info["acodec"], "format": "MP4"})
    except Exception as e:  # noqa: BLE001
        log.exception("Render %s gagal", jid)
        job.update(status="failed", error=str(e)[:1200], message="Render gagal.", eta_seconds=None)
        try:
            from ..services.reporting_service import enqueue_event
            enqueue_event('compiler_render_failed','Ekspor Video Compiler gagal',
                          f"Proyek: {job.get('project_name','—')} · Render: {jid}\nAlasan: {str(e)[:900]}",
                          f"compiler-render:{jid}:failed")
        except Exception:
            pass
    finally:
        _clear_admission_retry(jid)
        render_history.save(job)
        shutil.rmtree(job["_work"], ignore_errors=True)


def get_job(jid: str) -> dict:
    j = _jobs.get(jid) or next((x for x in render_history.rows() if x["id"]==jid),None)
    if not j:
        raise store.NotFoundError("Render tidak ditemukan.")
    return _public(j)


def list_jobs(pid: str | None = None) -> list[dict]:
    saved={j["id"]:j for j in render_history.rows(pid)}
    saved.update({j["id"]:_public(j) for j in _jobs.values() if pid is None or j["project_id"]==pid})
    js=list(saved.values())
    return sorted(js, key=lambda j: j["created_at"], reverse=True)


def cancel(jid: str) -> dict:
    j = _jobs.get(jid)
    if not j:
        raise store.NotFoundError("Render tidak ditemukan.")
    if j["status"] in ("queued", "running"):
        j["_cancel"] = True
        j["message"] = "Membatalkan…"
    return _public(j)


def output_file(jid: str) -> str:
    j = _jobs.get(jid) or next((x for x in render_history.rows() if x["id"]==jid),None)
    if not j or j["status"] != "done" or not Path(j["output_path"]).is_file():
        raise store.NotFoundError("File hasil render belum tersedia.")
    return j["output_path"]


def wait(jid: str, timeout: float = 600) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if _jobs[jid]["status"] not in ("queued", "running"):
            return _public(_jobs[jid])
        time.sleep(0.2)
    raise TimeoutError("Render belum selesai")


