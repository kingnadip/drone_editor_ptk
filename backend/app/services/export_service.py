"""Ekspor video dengan FFmpeg: video final gabungan, potongan individual, dan preview.

* File sumber tidak pernah diubah (hanya dibaca).
* Stream copy dipakai bila semua segmen kompatibel dan titik potong jatuh pada
  keyframe (mode ``auto``) atau bila dipaksa (``copy``); selain itu re-encode.
* Parameter video disamakan (resolusi, fps, pix_fmt, audio AAC stereo 48 kHz)
  agar penggabungan aman walau sumber berbeda resolusi/frame rate/codec/audio.
* NVENC dipakai bila GPU NVIDIA terdeteksi; gagal -> otomatis libx264 (CPU).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import socket
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..core.config import paths
from ..core.logging_setup import get_logger
from ..database import db
from . import hardware_service, naming_service, timeline_service
from .video_service import ffmpeg_exe, ffprobe_exe, run_cmd, run_ffmpeg_progress

log = get_logger("export")
# The durable admission gate, not a single-thread executor, controls actual
# concurrency. Three workers allow up to three independently completed videos
# to render without waiting behind one long export; constrained hosts still
# execute only the number of jobs admitted by the live resource policy.
_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="export-dispatch")
# Compatibility alias: historical exports share the same stage-prioritized
# dispatcher; event date must never route a completed Trimmer export to a
# lower-priority executor.
_history_executor = _executor
_preview_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="export-preview")
_name_lock = threading.Lock()
_AUTO_EXPORT_LOCK = threading.RLock()
_ACTIVE_EXPORT_IDS: set[int] = set()
_ACTIVE_EXPORT_LOCK = threading.RLock()
_EXPORT_RECONCILE_STOP = threading.Event()
_EXPORT_RECONCILE_THREAD: threading.Thread | None = None


class ExportError(Exception):
    pass


# ====================================================================== parameter
def output_dir_for(final: dict) -> Path:
    """New Trimmer exports follow the Downloader node/day tree.

    ``<root>/<canonical transport node>/<DD-MM-YYYY>/`` is the sole new
    folder hierarchy. The event hour remains in the standardized filename and
    metadata. Historical exports are not moved or rewritten.
    """
    st = db.get_settings()
    base = Path(st["output_dir"]) if st.get("output_dir") else paths.trimmer_results
    project = db.get("projects", final["project_id"]) or {}
    source = db.get("source_videos", final.get("source_video_id")) if final.get("source_video_id") else {}
    source = source or {}
    event_date = final.get("event_date") or source.get("event_date")
    location = (final.get("location_name") or source.get("location_name")
                or project.get("location_name") or project.get("name"))
    from .artifact_layout import node_day_dir
    return node_day_dir(base, location, event_date)


def _even(x: int) -> int:
    return max(2, int(x) // 2 * 2)


def target_params(segs: list[dict], settings: dict) -> dict:
    """Parameter output: resolusi & frame rate ASLI sumber dipertahankan.

    * Resolusi = resolusi sumber yang paling banyak dipakai; hanya diperkecil bila pengguna
      menetapkan batas tinggi (``export_max_height`` > 0).
    * Frame rate = frame rate sumber bila seragam (filter fps tidak dipasang sama sekali, sehingga
      timing frame asli utuh); bila sumber berbeda-beda dipakai yang paling banyak.
    """
    vids = {s["video_id"]: db.get("source_videos", s["video_id"]) for s in segs}
    res = Counter((v["width"], v["height"]) for v in vids.values() if v and v.get("width"))
    w, h = res.most_common(1)[0][0] if res else (1920, 1080)
    original_h = h
    max_h = int(settings.get("export_max_height") or 0)
    if max_h and h > max_h:
        w, h = w * max_h / h, max_h
    fps_count = Counter(round(v["fps"], 3) for v in vids.values() if v and v.get("fps"))
    uniform_fps = len(fps_count) == 1
    if fps_count:
        fps = fps_count.most_common(1)[0][0]
    else:
        fps = float(settings.get("export_fps", 30))
    return {"width": _even(w), "height": _even(h), "fps": fps, "uniform_fps": uniform_fps,
            "upscale_low_resolution": False, "source_height_mode": original_h}


def choose_encoder(settings: dict) -> str:
    hevc = settings.get("export_codec") == "hevc"
    hw = hardware_service.detect()
    if settings.get("use_gpu_encoder") and hw.get("nvenc_available"):
        return "hevc_nvenc" if hevc else "h264_nvenc"
    if hevc and _has_encoder("libx265"):
        return "libx265"
    return "libx264"


_ENC_CACHE: dict[str, bool] = {}


def _has_encoder(name: str) -> bool:
    if name not in _ENC_CACHE:
        try:
            res = run_cmd([ffmpeg_exe(), "-hide_banner", "-encoders"], timeout=30)
            _ENC_CACHE[name] = f" {name} " in res.stdout
        except Exception:  # noqa: BLE001
            _ENC_CACHE[name] = False
    return _ENC_CACHE[name]


def quality_summary(settings: dict, encoder: str | None = None) -> dict:
    enc = encoder or choose_encoder(settings)
    crf = int(settings.get("export_crf", 16))
    return {"encoder": enc, "codec": "H.265 (HEVC)" if "265" in enc or "hevc" in enc else "H.264 (AVC)",
            "crf": crf + (2 if enc == "libx265" else 0), "preset": settings.get("export_preset", "slow"),
            "audio": f"AAC {int(settings.get('export_audio_bitrate', 320))} kbps 48 kHz stereo",
            "pix_fmt": "yuv420p"}


def _venc_args(encoder: str, settings: dict, preview: bool = False) -> list[str]:
    crf = int(settings.get("export_crf", 16))
    if preview:
        return ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-threads", "2"]
    if encoder in ("h264_nvenc", "hevc_nvenc"):
        args = ["-c:v", encoder, "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", str(crf), "-b:v", "0",
                "-spatial-aq", "1", "-temporal-aq", "1", "-bf", "3"]
        return args + (["-profile:v", "high"] if encoder == "h264_nvenc" else ["-tag:v", "hvc1"])
    if encoder == "libx265":
        return ["-c:v", "libx265", "-preset", settings.get("export_preset", "slow"), "-crf", str(crf + 2),
                "-tag:v", "hvc1", "-x265-params", "log-level=error"]
    return ["-c:v", "libx264", "-preset", settings.get("export_preset", "slow"), "-crf", str(crf),
            "-profile:v", "high"]


def _aenc_args(settings: dict, preview: bool = False) -> list[str]:
    br = 128 if preview else int(settings.get("export_audio_bitrate", 320))
    return ["-c:a", "aac", "-b:a", f"{br}k", "-ar", "48000", "-ac", "2"]


def keyframe_aligned(path: str, t: float, tol: float = 0.05) -> bool:
    res = run_cmd([ffprobe_exe(), "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
                   "-read_intervals", f"{max(0, t - 1):.3f}%+2", "-show_entries", "frame=pts_time",
                   "-of", "csv=p=0", path], timeout=60)
    if res.returncode != 0:
        return False
    for line in res.stdout.split():
        try:
            if abs(float(line.strip().strip(",")) - t) <= tol:
                return True
        except ValueError:
            continue
    return False


def can_stream_copy(segs: list[dict], settings: dict) -> tuple[bool, str]:
    mode = settings.get("export_mode", "auto")
    if mode == "reencode":
        return False, "re-encode dipaksa oleh pengaturan"
    vids = [db.get("source_videos", s["video_id"]) for s in segs]
    sig = {(v["codec"], v["width"], v["height"], round(v["fps"] or 0, 2), v["audio_codec"]) for v in vids}
    if len(sig) > 1:
        return False, "parameter video sumber berbeda (resolusi/fps/codec/audio)"
    codec = vids[0]["codec"] if vids else None
    if codec not in ("h264", "hevc"):
        return False, f"codec {codec} tidak didukung untuk stream copy"
    max_h = int(settings.get("export_max_height") or 0)
    if max_h and vids and vids[0]["height"] and vids[0]["height"] > max_h and mode != "copy":
        return False, "resolusi sumber melebihi batas ekspor, perlu diskalakan"
    # Source-only export: only cut accuracy and stream compatibility can trigger re-encode.
    if mode == "copy":
        return True, "stream copy dipaksa oleh pengaturan (titik potong mengikuti keyframe; transisi fade dilewati)"
    if len(segs) > 1:
        return False, "multi-segmen memerlukan video/audio crossfade ber-overlap; re-encode terkontrol"
    for s in segs:
        v = db.get("source_videos", s["video_id"])
        if not keyframe_aligned(v["path"], s["start"]):
            return False, "titik potong tidak jatuh pada keyframe; re-encode untuk ketepatan durasi"
    return True, "semua segmen kompatibel dan selaras keyframe"


# ====================================================================== render
def _render_part(src: dict, start: float, end: float, dst: str, params: dict, encoder: str,
                 settings: dict, preview: bool = False, on_progress=None, quality_features: dict | None = None,
                 transition_seconds: float = 0.0) -> str:
    dur = end - start
    w, h, fps = params["width"], params["height"], params["fps"]
    filters = []
    if (src.get("width"), src.get("height")) != (w, h):
        # skala berkualitas tinggi (lanczos) hanya bila resolusi sumber memang berbeda
        filters.append(f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                       f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black")
    filters.append("setsar=1")
    transition_seconds = max(0.0, min(float(transition_seconds or 0.0), dur / 4.0))
    if transition_seconds > 0.001:
        filters.append(
            f"fade=t=in:st=0:d={transition_seconds:.4f},"
            f"fade=t=out:st={max(0.0, dur - transition_seconds):.4f}:d={transition_seconds:.4f}"
        )
    if not params.get("uniform_fps", False) or preview:
        filters.append(f"fps={fps}")
    filters.append("format=yuv420p")
    cmd = [ffmpeg_exe(), "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", src["path"]]
    has_audio = bool(src.get("audio_codec"))
    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    cmd += ["-t", f"{dur:.3f}", "-map", "0:v:0", "-map", "0:a:0" if has_audio else "1:a:0",
            "-vf", ",".join(filters)]
    if transition_seconds > 0.001:
        cmd += ["-af", (f"afade=t=in:st=0:d={transition_seconds:.4f},"
                         f"afade=t=out:st={max(0.0, dur - transition_seconds):.4f}:d={transition_seconds:.4f}")]
    cmd += [*_venc_args(encoder, settings, preview), "-pix_fmt", "yuv420p",
            *_aenc_args(settings, preview),
            "-video_track_timescale", "90000", "-movflags", "+faststart", "-shortest", dst]
    code, err = run_ffmpeg_progress(cmd, dur, on_progress)
    if code != 0:
        if encoder not in ("libx264",) and not preview:
            log.warning("Encoder %s gagal, fallback ke libx264: %s", encoder, err[-300:])
            return _render_part(src, start, end, dst, params, "libx264", settings, preview, on_progress,
                                quality_features=quality_features, transition_seconds=transition_seconds)
        raise ExportError(f"FFmpeg gagal memotong {src['filename']}: {err.strip()[-400:]}")
    return encoder


def _copy_part(src: dict, start: float, end: float, dst: str) -> None:
    cmd = [ffmpeg_exe(), "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", src["path"],
           "-t", f"{end - start:.3f}", "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
           "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", dst]
    res = run_cmd(cmd)
    if res.returncode != 0:
        raise ExportError(f"Stream copy gagal: {res.stderr.strip()[-300:]}")


def _concat(parts: list[str], dst: str, metadata: dict, copy_mode: bool) -> None:
    lst = Path(dst).with_suffix(".concat.txt")
    lst.write_text("".join(f"file '{Path(p).as_posix()}'\n" for p in parts), encoding="utf-8")
    meta_args = []
    for k, v in metadata.items():
        if v is not None:
            meta_args += ["-metadata", f"{k}={v}"]
    cmd = [ffmpeg_exe(), "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
           "-map", "0:v", "-map", "0:a?", "-c", "copy", *meta_args, "-movflags", "+faststart", dst]
    res = run_cmd(cmd)
    lst.unlink(missing_ok=True)
    if res.returncode != 0:
        raise ExportError(f"Penggabungan gagal: {res.stderr.strip()[-400:]}")


def _crossfade_concat(parts: list[str], part_lengths: list[float], dst: str, metadata: dict,
                     encoder: str, settings: dict, fps: float,
                     on_progress=None) -> dict:
    """Join normalized parts with a real video/audio overlap, never a black flash."""
    if len(parts) < 2 or len(parts) != len(part_lengths):
        raise ExportError("Crossfade memerlukan minimal dua bagian dengan durasi yang valid.")
    if any(float(length) <= 0.5 for length in part_lengths):
        raise ExportError("Ada potongan terlalu pendek untuk transisi crossfade yang aman.")

    transition = min(0.25, max(0.12, min(float(x) for x in part_lengths) * 0.20))
    graph = []
    for index in range(len(parts)):
        graph.append(
            f"[{index}:v]settb=AVTB,setpts=PTS-STARTPTS,fps={fps:.6f},"
            f"format=yuv420p[v{index}]"
        )
        graph.append(
            f"[{index}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{index}]"
        )

    current_video = "v0"
    current_audio = "a0"
    current_duration = float(part_lengths[0])
    for index in range(1, len(parts)):
        join = min(transition, float(part_lengths[index - 1]) * 0.25,
                   float(part_lengths[index]) * 0.25)
        offset = max(0.0, current_duration - join)
        next_video = f"vx{index}"
        next_audio = f"ax{index}"
        graph.append(
            f"[{current_video}][v{index}]xfade=transition=fade:duration={join:.4f}:"
            f"offset={offset:.4f}[{next_video}]"
        )
        graph.append(
            f"[{current_audio}][a{index}]acrossfade=d={join:.4f}:c1=tri:c2=tri[{next_audio}]"
        )
        current_video, current_audio = next_video, next_audio
        current_duration += float(part_lengths[index]) - join

    graph.append(f"[{current_video}]format=yuv420p[vout]")
    graph.append(f"[{current_audio}]alimiter=limit=0.98:level=0:attack=5:release=50[aout]")
    meta_args = []
    for key, value in metadata.items():
        if value is not None:
            meta_args += ["-metadata", f"{key}={value}"]
    cmd = [ffmpeg_exe(), "-y", "-v", "error", "-hide_banner",
           "-filter_complex_threads", "2"]
    for part in parts:
        cmd += ["-threads", "1", "-i", part]
    cmd += ["-filter_complex", ";".join(graph), "-map", "[vout]", "-map", "[aout]",
            *_venc_args(encoder, settings, False), *_aenc_args(settings, False),
            "-pix_fmt", "yuv420p", "-r", f"{fps:.6f}", "-fps_mode", "cfr",
            "-t", f"{current_duration:.4f}", *meta_args, "-movflags", "+faststart", dst]
    code, error = run_ffmpeg_progress(cmd, current_duration, on_progress=on_progress)
    if code != 0:
        raise ExportError(f"Crossfade video/audio gagal: {str(error or '')[-600:]}")
    return {"transition_seconds_per_join": round(transition, 4),
            "joins": len(parts) - 1, "duration_seconds": round(current_duration, 3),
            "video_overlap_used": True, "audio_crossfade_used": True}



def _progress_cb(eid: int, before: float, total: float, seg_dur: float):
    state = {"last": 0.0, "last_at": 0.0}

    def cb(frac: float) -> None:
        try:
            from .process_control import wait_if_resumed
            if not wait_if_resumed():
                return
        except Exception:
            pass
        p = round(0.95 * (before + frac * seg_dur) / total, 3)
        now = time.monotonic()
        if ((p >= 0.95 and state["last"] < 0.95) or (p - state["last"] >= 0.02 and now - state["last_at"] >= 2.5)):
            state["last"] = p
            state["last_at"] = now
            db.update("export_jobs", eid, {"progress": p, "stage": "rendering",
                                           "updated_at": db.now_iso()})
    return cb


def media_duration(path: str) -> float | None:
    res = run_cmd([ffprobe_exe(), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path])
    try:
        return round(float(res.stdout.strip()), 3)
    except ValueError:
        return None


def _reserved_names() -> set[str]:
    rows = db.query("SELECT output_path FROM export_jobs WHERE output_path IS NOT NULL AND status IN ('queued','running')")
    return {Path(r["output_path"]).name for r in rows}


# ====================================================================== job
def validate_for_export(final: dict, kind: str) -> list[str]:
    errors = []
    if not final["segments"]:
        errors.append("Video final belum memiliki segmen.")
    if kind == "final":
        ds = final["duration_status"]
        # Durasi lebih PENDEK dari target (mis. sebagian video dihapus/ditolak) diizinkan langsung.
        # Hanya durasi yang MELEBIHI target yang perlu persetujuan operator.
        if ds["state"] == "over" and not final.get("approved_duration_mismatch"):
            errors.append(f"{ds['message']} Setujui durasi aktual ({ds['total']:.1f} dtk) atau sesuaikan timeline.")
    if kind in ("final", "individual") and not final.get("output_filename"):
        errors.append(final.get("filename_error") or "Nama file belum dapat dibentuk.")
    return errors


def export_info(final_id: int) -> dict:
    """Informasi sebelum ekspor: sumber, parameter output, mode, dan perkiraan ukuran file."""
    final = timeline_service.get_final(final_id)
    st = db.get_settings()
    segs = final["segments"]
    if not segs:
        return {"sources": [], "segments": 0, "duration": 0, "mode": None}
    vids = {}
    for s in segs:
        v = db.get("source_videos", s["video_id"])
        if v and v["id"] not in vids:
            vids[v["id"]] = v
    params = target_params(segs, st)
    copy_ok, reason = can_stream_copy(segs, st)
    dur = sum(s["end"] - s["start"] for s in segs)
    abr = int(st.get("export_audio_bitrate", 320)) * 1000
    if copy_ok:
        est_bits = sum((vids[s["video_id"]].get("bit_rate") or 0) * (s["end"] - s["start"]) for s in segs)
    else:
        # perkiraan: bitrate sumber sebagai acuan, dibatasi oleh perkiraan bit-per-piksel CRF
        crf = int(st.get("export_crf", 16))
        bpp = 0.11 * (0.86 ** (crf - 16))
        if "265" in choose_encoder(st) or "hevc" in choose_encoder(st):
            bpp *= 0.6
        model = params["width"] * params["height"] * (params["fps"] or 30) * bpp
        src_br = [v.get("bit_rate") for v in vids.values() if v.get("bit_rate")]
        vbr = min(model, max(src_br) * 1.15) if src_br else model
        est_bits = (vbr + abr) * dur
    return {
        "sources": [{"id": v["id"], "filename": v["filename"], "width": v["width"], "height": v["height"],
                     "fps": v["fps"], "duration": v["duration"], "codec": v["codec"],
                     "audio_codec": v.get("audio_codec"), "bit_rate": v.get("bit_rate"),
                     "size_bytes": v.get("size_bytes")} for v in vids.values()],
        "segments": len(segs), "duration": round(dur, 2),
        "output": {"width": params["width"], "height": params["height"], "fps": params["fps"],
                   "keeps_source_resolution": all((v["width"], v["height"]) == (params["width"], params["height"]) for v in vids.values()),
                   "keeps_source_fps": params["uniform_fps"]},
        "mode": "copy" if copy_ok else "reencode", "mode_reason": reason,
        "quality": None if copy_ok else quality_summary(st),
        "estimated_size_bytes": int(est_bits / 8) if est_bits else None,
    }


def _executor_for_final(final: dict | None):
    """Final exports share one dispatcher; stage priority is independent of event date."""
    return _executor


def _submit_export_job(eid: int, final: dict | None = None) -> bool:
    """Submit a durable export at most once per process, including queued futures."""
    try:
        from .process_control import is_paused
        if is_paused():
            return False  # reconciler will submit the unchanged durable row on Resume
    except Exception:
        pass
    eid = int(eid)
    with _ACTIVE_EXPORT_LOCK:
        if eid in _ACTIVE_EXPORT_IDS:
            return False
        _ACTIVE_EXPORT_IDS.add(eid)
    try:
        job = db.get("export_jobs", eid)
        if final is None:
            final = timeline_service.get_final(job["final_video_id"]) if job else None
        executor = _preview_executor if job and job.get("kind") == "preview" else _executor_for_final(final)
        def run_guarded():
            try:
                _run_job(eid)
            except Exception as exc:  # noqa: BLE001
                # Future exceptions used to be swallowed by ThreadPoolExecutor,
                # leaving a durable row queued with no visible reason.
                log.exception("Dispatch worker ekspor %s gagal sebelum menyelesaikan job", eid)
                try:
                    current = db.get("export_jobs", eid)
                    failures = int((current or {}).get("dispatch_failures") or 0) + 1
                    now = db.now_iso()
                    if failures >= 5:
                        db.update("export_jobs", eid, {
                            "status": "failed", "stage": "dispatch_failed", "dispatch_failures": failures,
                            "wait_reason": None, "error": f"Dispatch worker gagal 5 kali: {type(exc).__name__}: {str(exc)[:600]}",
                            "finished_at": now, "updated_at": now, "worker_pid": None, "worker_host": None,
                            "retry_after": None})
                        if current and current.get("kind") == "final":
                            db.update("final_videos", int(current["final_video_id"]), {"status":"failed", "updated_at":now})
                    else:
                        delay = min(300, 15 * (2 ** (failures - 1)))
                        db.update("export_jobs", eid, {
                            "status": "queued", "stage": "dispatch_retry", "dispatch_failures": failures,
                            "wait_reason": f"Worker gagal sebelum render ({type(exc).__name__}); retry dalam {delay} detik.",
                            "error": f"Dispatch error: {type(exc).__name__}: {str(exc)[:600]}",
                            "updated_at": now, "worker_pid": None, "worker_host": None,
                            "retry_after": time.time() + delay})
                except Exception:
                    log.exception("Gagal menyimpan status dispatch retry untuk ekspor %s", eid)
            finally:
                try:
                    db.close_thread_conn()
                except Exception:
                    pass
                with _ACTIVE_EXPORT_LOCK:
                    _ACTIVE_EXPORT_IDS.discard(eid)
        executor.submit(run_guarded)
        return True
    except Exception as exc:
        with _ACTIVE_EXPORT_LOCK:
            _ACTIVE_EXPORT_IDS.discard(eid)
        log.exception("Submit ekspor %s gagal; status job disimpan untuk retry", eid)
        try:
            current = db.get("export_jobs", eid)
            failures = int((current or {}).get("dispatch_failures") or 0) + 1
            now = db.now_iso()
            if failures >= 5:
                db.update("export_jobs", eid, {"status":"failed", "stage":"dispatch_failed",
                    "dispatch_failures":failures, "error":f"Executor submit gagal 5 kali: {type(exc).__name__}: {str(exc)[:600]}",
                    "wait_reason":None, "finished_at":now, "updated_at":now, "retry_after":None})
                if current and current.get("kind") == "final":
                    db.update("final_videos", int(current["final_video_id"]), {"status":"failed", "updated_at":now})
            else:
                delay = min(300, 15 * (2 ** (failures - 1)))
                db.update("export_jobs", eid, {"status":"queued", "stage":"dispatch_retry",
                    "dispatch_failures":failures, "error":f"Executor submit error: {type(exc).__name__}: {str(exc)[:600]}",
                    "wait_reason":f"Executor belum dapat menerima job; retry dalam {delay} detik.",
                    "updated_at":now, "retry_after":time.time()+delay})
        except Exception:
            log.exception("Gagal menyimpan status submit retry untuk ekspor %s", eid)
        return False


def start_export(final_id: int, kind: str = "final") -> dict:
    if kind not in ("final", "individual", "preview"):
        raise ExportError("Jenis ekspor tidak dikenal.")
    from . import multipc
    if not multipc.final_allowed(final_id): raise ExportError("Multi-PC: ekspor dimiliki PC lain.")
    final = timeline_service.get_final(final_id)
    errs = validate_for_export(final, kind)
    if errs:
        raise ExportError(" ".join(errs))
    now = db.now_iso()
    eid = db.insert("export_jobs", {"final_video_id": final_id, "kind": kind, "status": "queued",
                                    "progress": 0, "stage": "queued", "wait_reason": None,
                                    "dispatch_failures": 0, "retry_after": None,
                                    "created_at": now, "updated_at": now})
    if kind == "final":
        db.update("final_videos", final_id, {"status": "exporting", "updated_at": db.now_iso()})
    _submit_export_job(eid, final)
    return db.get("export_jobs", eid)


def ensure_auto_export(final_id: int) -> dict:
    """Automatically queue the final render as soon as AI selection produces a valid timeline.

    Manual preview/individual exports remain explicit. Final exports are automatic,
    idempotent across repeated selection and dashboard refresh calls, and still obey
    the normal export validation (e.g. an over-target duration needs approval).
    """
    settings = db.get_settings()
    if settings.get("auto_export_enabled") is False:
        return {"status": "disabled", "final_video_id": final_id,
                "reason": "Ekspor otomatis dinonaktifkan melalui pengaturan."}
    with _AUTO_EXPORT_LOCK:
        rows = db.query("SELECT id, status, output_path, attempts FROM export_jobs "
                        "WHERE final_video_id=? AND kind='final' ORDER BY id DESC LIMIT 1",
                        (final_id,))
        if rows:
            latest = rows[0]
            if latest.get("status") in {"queued", "running"}:
                return {"status": latest.get("status"), "export_id": latest.get("id"),
                        "final_video_id": final_id, "already_scheduled": True}
            if latest.get("status") == "done" and latest.get("output_path") and os.path.isfile(latest["output_path"]):
                return {"status": "done", "export_id": latest.get("id"),
                        "final_video_id": final_id, "already_exported": True}
        try:
            job = start_export(final_id, "final")
            return {"status": job.get("status") or "queued", "export_id": job.get("id"),
                    "final_video_id": final_id, "automatic": True}
        except ExportError as exc:
            # Never bypass timeline safety or duration approval just to auto-export.
            return {"status": "blocked_validation", "final_video_id": final_id,
                    "reason": str(exc)}
        except Exception as exc:  # noqa: BLE001
            log.exception("Ekspor otomatis final %s tidak dapat dijadwalkan", final_id)
            return {"status": "retry_required", "final_video_id": final_id,
                    "reason": f"{type(exc).__name__}: {str(exc)[:300]}"}


def recover_orphaned_exports(stale_seconds: int = 900) -> int:
    """Requeue jobs whose owning process is proven gone; never steal a live peer job."""
    import datetime as _dt
    rows = db.query("SELECT id,final_video_id,kind,worker_pid,worker_host,updated_at,created_at FROM export_jobs WHERE status='running'")
    recovered = 0
    host = socket.gethostname()[:128]
    now = _dt.datetime.now().astimezone()
    for row in rows:
        owner_host = str(row.get('worker_host') or '')
        pid = int(row.get('worker_pid') or 0)
        orphaned = False
        if owner_host and owner_host != host:
            # SQLite is node-local; if an old record names another host, fail closed.
            continue
        if owner_host == host and pid > 0:
            try:
                import psutil
                orphaned = not psutil.pid_exists(pid)
            except Exception:
                stamp = row.get('updated_at') or row.get('created_at')
                try:
                    parsed = _dt.datetime.fromisoformat(str(stamp))
                    if parsed.tzinfo is None: parsed = parsed.astimezone()
                    orphaned = (now - parsed).total_seconds() >= max(60, int(stale_seconds))
                except Exception:
                    orphaned = False
        else:
            stamp = row.get('updated_at') or row.get('created_at')
            try:
                parsed = _dt.datetime.fromisoformat(str(stamp))
                if parsed.tzinfo is None: parsed = parsed.astimezone()
                orphaned = (now - parsed).total_seconds() >= max(60, int(stale_seconds))
            except Exception:
                orphaned = False
        if not orphaned:
            continue
        db.update("export_jobs", int(row['id']), {
            "status": "queued", "progress": 0.0, "stage": "recovered_after_worker_exit",
            "wait_reason": "Worker sebelumnya berhenti sebelum menyelesaikan render; job dipulihkan otomatis.",
            "error": "Worker sebelumnya berhenti; pekerjaan dijadwalkan ulang tanpa menghapus sumber.",
            "updated_at": db.now_iso(), "worker_pid": None, "worker_host": None,
            "retry_after": None, "finished_at": None})
        if row.get('kind') == 'final':
            db.update("final_videos", int(row['final_video_id']), {"status": "exporting", "updated_at": db.now_iso()})
        recovered += 1
    if recovered:
        log.warning("Memulihkan %d job ekspor yang worker-nya sudah berhenti", recovered)
    return recovered


def resume_pending_exports() -> int:
    """Recover orphaned local workers, then resume durable queued exports."""
    recover_orphaned_exports()
    rows = db.query("SELECT id,final_video_id FROM export_jobs WHERE status='queued' AND (retry_after IS NULL OR retry_after<=?) ORDER BY id", (time.time(),))
    ordered=[]
    for row in rows:
        final=timeline_service.get_final(row["final_video_id"])
        # Old and current event dates are equal at the final-export stage.
        ordered.append((int(row["id"]),final))
    for eid,final in sorted(ordered,key=lambda item:item[0]):
        _submit_export_job(eid,final)
    if rows:
        log.info("Melanjutkan %d pekerjaan ekspor yang tertunda", len(rows))
    return len(rows)


def start_export_reconciler(interval_seconds: float = 5.0) -> bool:
    """Continuously re-dispatch queued exports after admission waits or restarts."""
    global _EXPORT_RECONCILE_THREAD
    if _EXPORT_RECONCILE_THREAD and _EXPORT_RECONCILE_THREAD.is_alive():
        return False
    _EXPORT_RECONCILE_STOP.clear()
    def loop():
        while not _EXPORT_RECONCILE_STOP.wait(max(3.0, float(interval_seconds))):
            try:
                rows = db.query("SELECT id,final_video_id FROM export_jobs WHERE status='queued' AND (retry_after IS NULL OR retry_after<=?) ORDER BY id LIMIT 200", (time.time(),))
                for row in rows:
                    try:
                        final = timeline_service.get_final(int(row["final_video_id"]))
                        _submit_export_job(int(row["id"]), final)
                    except Exception:
                        log.exception("Rekonsiliasi ekspor %s gagal; akan dicoba pada siklus berikutnya", row.get("id"))
            except Exception:
                log.exception("Pemantau antrean ekspor gagal; siklus berikutnya akan mencoba kembali")
    _EXPORT_RECONCILE_THREAD = threading.Thread(target=loop, daemon=True, name="dvp-export-reconciler")
    _EXPORT_RECONCILE_THREAD.start()
    return True


def stop_export_reconciler() -> None:
    _EXPORT_RECONCILE_STOP.set()


def _run_job(eid: int) -> None:
    from ..core.uaip.admission import AdmissionDeferred, AdmissionStopped, event_priority, preview_slot, slot
    from . import multipc
    job=db.get("export_jobs",eid)
    if not job:
        db.close_thread_conn()
        return
    if not multipc.final_allowed(job["final_video_id"]):
        db.update("export_jobs", eid, {"status": "queued", "stage": "waiting_owner",
                                       "wait_reason": "Pekerjaan dimiliki PC lain menurut konfigurasi Multi-PC; worker lokal tidak mengambil alih.",
                                       "retry_after": time.time() + 60, "updated_at": db.now_iso(),
                                       "worker_pid": None, "worker_host": None})
        db.close_thread_conn()
        return
    final=timeline_service.get_final(job["final_video_id"])
    # Final Trimmer export is P1 regardless of the recording/event date.
    # Historical dates remain metadata for reporting, not scheduler priority.
    priority = "production"
    try:
        if job.get("kind") == "preview":
            with preview_slot(wait_seconds=6):
                _run_job_admitted(eid)
        else:
            with slot(priority=priority, role='export', wait_seconds=30):
                _run_job_admitted(eid)
    except AdmissionDeferred as exc:
        # Bounded preview/export admission: release the executor thread and let
        # the durable reconciler retry when CPU/RAM/disk headroom recovers.
        now = db.now_iso()
        db.update("export_jobs", eid, {"status": "queued", "progress": 0.0,
                                       "stage": "waiting_resources", "wait_reason": str(exc)[:700],
                                       "error": str(exc)[:700], "updated_at": now,
                                       "retry_after": time.time() + 5,
                                       "worker_pid": None, "worker_host": None})
    except AdmissionStopped:
        db.update("export_jobs", eid, {"status": "queued", "stage": "paused_shutdown",
                                       "wait_reason": "Backend sedang shutdown; job akan dipulihkan saat startup.",
                                       "updated_at": db.now_iso(), "retry_after": time.time() + 30,
                                       "worker_pid": None, "worker_host": None})
    finally:
        db.close_thread_conn()


def _run_job_admitted(eid: int) -> None:
    job = db.get("export_jobs", eid)
    from . import multipc
    if not job: return
    if not multipc.final_allowed(job["final_video_id"]):
        db.update("export_jobs", eid, {"status": "queued", "stage": "waiting_owner",
                                       "wait_reason": "Kepemilikan Multi-PC berubah sebelum render; worker lokal tidak mengambil alih.",
                                       "retry_after": time.time() + 60, "updated_at": db.now_iso(),
                                       "worker_pid": None, "worker_host": None})
        return
    attempt = int(job.get("attempts") or 0) + 1
    try:
        now = db.now_iso()
        db.update("export_jobs", eid, {"status": "running", "attempts": attempt, "error": None,
                                       "wait_reason": None, "stage": "starting", "updated_at": now,
                                       "worker_pid": os.getpid(), "worker_host": socket.gethostname()[:128],
                                       "retry_after": None})
        final = timeline_service.get_final(job["final_video_id"])
        if job["kind"] == "final":
            _export_final(eid, final)
        elif job["kind"] == "individual":
            _export_individual(eid, final)
        else:
            _export_preview(eid, final)
        db.update("export_jobs", eid, {"status": "done", "progress": 1.0, "stage": "completed",
                                       "wait_reason": None, "finished_at": db.now_iso(),
                                       "updated_at": db.now_iso(), "worker_pid": None, "worker_host": None,
                                       "retry_after": None, "dispatch_failures": 0, "error": None})
        if job["kind"] == "final":
            db.update("final_videos", job["final_video_id"], {"status": "exported", "updated_at": db.now_iso()})
            _mark_items_done(final)
    except Exception as e:  # noqa: BLE001
        log.exception("Ekspor %s gagal (percobaan %s)", eid, attempt)
        settings = db.get_settings()
        max_retries = max(0, min(3, int(settings.get("export_retry_attempts", 2) or 0)))
        if attempt <= max_retries:
            db.update("export_jobs", eid, {"status": "queued", "attempts": attempt,
                                           "progress": 0.0, "output_path": None, "stage": "retry_wait",
                                           "wait_reason": f"Percobaan {attempt}/{max_retries} gagal; menunggu retry otomatis.",
                                           "error": f"Percobaan {attempt}/{max_retries} gagal: {str(e)[:760]} — dijadwalkan ulang otomatis.",
                                           "finished_at": None, "updated_at": db.now_iso(),
                                           "retry_after": time.time() + 15,
                                           "worker_pid": None, "worker_host": None})
            if job["kind"] == "final":
                db.update("final_videos", job["final_video_id"], {"status": "exporting", "updated_at": db.now_iso()})
            # Re-submit after the current worker releases its DB connection.
            _submit_export_job(eid)
        else:
            db.update("export_jobs", eid, {"status": "failed", "attempts": attempt,
                                           "stage": "failed", "wait_reason": None,
                                           "error": str(e)[:1000], "finished_at": db.now_iso(),
                                           "updated_at": db.now_iso(), "worker_pid": None, "worker_host": None,
                                           "retry_after": None})
            if job["kind"] == "final":
                db.update("final_videos", job["final_video_id"], {"status": "failed", "updated_at": db.now_iso()})
    finally:
        db.close_thread_conn()


def _mark_items_done(final: dict) -> None:
    vids = {s["video_id"] for s in final["segments"]}
    for vid in vids:
        db.execute("UPDATE batch_items SET status='done', finished_at=? WHERE video_id=? AND status='review'",
                   (db.now_iso(), vid))
    if final.get("batch_id"):
        from . import batch_service
        batch_service.refresh_batch_status(final["batch_id"])



def _post_render_quality_check(path: str) -> dict:
    """Validate the rendered derivative can be probed and fully decoded before publication."""
    target = Path(path)
    if not target.is_file() or target.stat().st_size < 1024:
        raise ExportError("QA pascarender gagal: file output tidak ada atau terlalu kecil.")
    try:
        from . import video_service
        info = video_service.probe(str(target))
    except Exception as exc:
        raise ExportError(f"QA pascarender gagal membaca metadata output: {str(exc)[:220]}") from exc
    if not int(info.get("width") or 0) or not int(info.get("height") or 0) or float(info.get("duration") or 0) <= 0:
        raise ExportError("QA pascarender gagal: stream video, resolusi, atau durasi output tidak valid.")
    decode = run_cmd([ffmpeg_exe(), "-hide_banner", "-v", "error", "-i", str(target),
                      "-map", "0:v:0", "-f", "null", "-"], timeout=300)
    if decode.returncode != 0:
        raise ExportError(f"QA pascarender menemukan frame/bitstream rusak: {(decode.stderr or '')[-500:]}")
    return {"status": "passed", "decode_complete": True, "width": int(info.get("width") or 0),
            "height": int(info.get("height") or 0), "fps": info.get("fps"),
            "duration_seconds": round(float(info.get("duration") or 0), 3),
            "size_bytes": int(target.stat().st_size),
            "checks": ["file_integrity", "ffprobe_stream_metadata", "full_video_decode"]}


def _metadata(final: dict) -> dict:
    m = dict(final["metadata"])
    # Truthful processing provenance; never remove/forge origin information.
    provenance = {
        "application": "DroneVideoPlatform",
        "workflow": "source_only_trim_export",
        "operations": ["trim", "concatenate_selected_segments"],
        "visual_enhancement_applied": False,
        "generative_editing_applied": False,
        "synthetic_frames_added": False,
        "technical_normalization": "only when required by source stream compatibility or an explicit export size cap; exact output parameters are recorded in the export sidecar",
        "pixel_content_synthesized": False,
    }
    payload = {"project_metadata": m, "processing_provenance": provenance}
    return {"title": final.get("output_filename", "").removesuffix(".mp4"),
            "comment": json.dumps(payload, ensure_ascii=False),
            "location": m.get("nama_lokasi"), "description": f"{m.get('jenis_lokasi')} - {m.get('kondisi_lalin')}"}


def _export_final(eid: int, final: dict) -> None:
    st = db.get_settings()
    segs = final["segments"]
    out_dir = output_dir_for(final)
    with _name_lock:
        out = naming_service.unique_path(out_dir, final["output_filename"], _reserved_names())
        db.update("export_jobs", eid, {"output_path": str(out)})
    copy_ok, reason = can_stream_copy(segs, st)
    if len(segs) > 1 and copy_ok and str(st.get("export_mode") or "auto").lower() != "copy":
        copy_ok = False
        reason = "Crossfade audio/video ber-overlap memerlukan re-encode terkontrol; stream-copy akan menimbulkan hard cut/flash."
    encoder = "copy" if copy_ok else choose_encoder(st)
    params = target_params(segs, st)
    tmp = Path(tempfile.mkdtemp(prefix=f"export_{eid}_", dir=paths.temporary))
    try:
        parts: list[str] = []
        part_lengths: list[float] = []
        used_enc = set()
        desired_total = sum(float(x["end"]) - float(x["start"]) for x in segs) or 1.0
        for i, seg in enumerate(segs):
            render_start, render_end = float(seg["start"]), float(seg["end"])
            part = str(tmp / f"part_{i:03d}.mp4")
            part_dur = render_end - render_start
            src = db.get("source_videos", seg["video_id"])
            if copy_ok:
                _copy_part(src, render_start, render_end, part)
            else:
                before = sum(part_lengths)
                used_enc.add(_render_part(src, render_start, render_end, part, params, encoder, st,
                                           on_progress=_progress_cb(eid, before, max(desired_total, 1.0), part_dur),
                                           transition_seconds=0.0))
            parts.append(part)
            part_lengths.append(part_dur)
            db.update("export_jobs", eid, {"progress": round(min(0.94, 0.90 * sum(part_lengths) / max(desired_total, 1.0)), 3)})
        part_out = str(out) + ".part.mp4"
        crossfade_report = {"transition_seconds_per_join": 0.0, "joins": 0,
                            "duration_seconds": sum(part_lengths), "video_overlap_used": False,
                            "audio_crossfade_used": False}
        if copy_ok:
            _concat(parts, part_out, _metadata(final), True)
        elif len(parts) > 1:
            crossfade_report = _crossfade_concat(
                parts, part_lengths, part_out, _metadata(final), encoder, st, float(params["fps"]),
                on_progress=lambda frac: db.update("export_jobs", eid, {
                    "progress": round(min(0.985, 0.90 + 0.085 * max(0.0, min(1.0, float(frac)))), 3)
                }),
            )
        else:
            shutil.copy2(parts[0], part_out)
        post_render_qa = _post_render_quality_check(part_out)
        os.replace(part_out, out)
        dur = media_duration(str(out)) or sum(part_lengths)
        sidecar = out.with_suffix(".json")
        sidecar.write_text(json.dumps({
            "file": out.name, "metadata": final["metadata"],
            "export_mode": "stream copy" if copy_ok else "re-encode",
            "mode_reason": reason, "encoder": ",".join(sorted(used_enc)) or encoder, "params": params,
            "transition_report": crossfade_report,
            "processing_provenance": {"operations": (["trim", "video_audio_crossfade_overlap", "encode"]
                                                       if crossfade_report.get("joins") else ["trim", "hard_concat"]),
                "visual_enhancement_applied": False, "generative_editing_applied": False,
                "synthetic_frames_added": False, "crossfade_applied": bool(crossfade_report.get("joins")),
                "micro_dip_to_black_applied": False,
                "micro_dip_seconds_per_edge": 0.0,
                "transition_seconds_per_join": float(crossfade_report.get("transition_seconds_per_join") or 0.0),
                "video_overlap_used": bool(crossfade_report.get("video_overlap_used")),
                "audio_crossfade_used": bool(crossfade_report.get("audio_crossfade_used")),
                "frame_interpolation": False, "object_manipulation": False,
                "technical_reencode_applied": not copy_ok,
                "source_video_pixels_reencoded": not copy_ok,
                "resolution_resampled": bool(not copy_ok and any(
                    (db.get("source_videos", s["video_id"]).get("width"), db.get("source_videos", s["video_id"]).get("height")) != (params["width"], params["height"])
                    for s in segs if db.get("source_videos", s["video_id"]))),
                "fps_filter_applied": bool(not copy_ok and not params.get("uniform_fps", False)),
                "pixel_format_normalized_to_yuv420p": not copy_ok,
                "audio_reencoded_to_aac_48khz_stereo": not copy_ok},
            "segments": [{"order": s["order_index"] + 1, "video": s["video_filename"], "start": s["start"],
                          "end": s["end"], "point": s["point_code"], "direction": s["direction"],
                          "role": s["role"], "edited_by_operator": bool(s["edited"]),
                          "quality_trim": (s.get("quality_features") or {}).get("quality_trim"),
                          "quality_warning": bool((s.get("quality_features") or {}).get("eligible") is False
                                                  or ((s.get("quality_features") or {}).get("frame_quality_audit") or {}).get("auto_cut_passed") is False
                                                  or (s.get("quality_features") or {}).get("quality_flags")
                                                  or (s.get("quality_features") or {}).get("rejection_reasons")),
                          "quality_flags": (s.get("quality_features") or {}).get("quality_flags") or [],
                          "rejection_reasons": (s.get("quality_features") or {}).get("rejection_reasons") or [],
                          "frame_quality_audit": (s.get("quality_features") or {}).get("frame_quality_audit")}
                         for s in segs],
            "duration_target": final["target_duration"], "duration_actual": dur,
            "selection_report": final.get("selection_report_json") or final.get("selection_report"),
            "warnings": final.get("warnings") or final.get("warnings_json") or [],
            "post_render_quality_check": post_render_qa,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        db.update("export_jobs", eid, {"mode": "copy" if copy_ok else "reencode",
                                       "encoder": ",".join(sorted(used_enc)) or encoder,
                                       "duration": dur, "output_files_json": [str(out), str(sidecar)]})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _export_individual(eid: int, final: dict) -> None:
    st = db.get_settings()
    segs = final["segments"]
    base = output_dir_for(final) / (final["output_filename"].removesuffix(".mp4") + "_segmen")
    # Retry must not replace the manifest of a possibly completed prior segment set.
    if base.exists() and any(base.iterdir()):
        import uuid
        base = base.with_name(base.name + "_retry_" + uuid.uuid4().hex[:8])
    params = target_params(segs, st)
    encoder = choose_encoder(st)
    files = []
    for i, s in enumerate(segs):
        src = db.get("source_videos", s["video_id"])
        name = naming_service.segment_filename(final["output_filename"], i + 1, s["point_code"] or "X",
                                               s["direction"] or "outbound")
        with _name_lock:
            out = naming_service.unique_path(base, name)
            out.touch()
        part = str(out) + ".part.mp4"
        _render_part(src, s["start"], s["end"], part, params, encoder, st,
                     on_progress=_progress_cb(eid, i, len(segs), 1.0), quality_features=s.get("quality_features"))
        _post_render_quality_check(part)
        os.replace(part, out)
        files.append(str(out))
        db.update("export_jobs", eid, {"progress": round((i + 1) / len(segs), 3), "output_files_json": files})
    (base / "segmen.json").write_text(json.dumps({
        "final_video": final["output_filename"], "metadata": final["metadata"],
        "segments": [{"file": Path(f).name, "video": s["video_filename"], "start": s["start"], "end": s["end"],
                      "point": s["point_code"], "direction": s["direction"],
                      "edited_by_operator": bool(s.get("edited"))}
                     for f, s in zip(files, segs)],
        "processing_provenance": {"operations": ["trim"], "visual_enhancement_applied": False,
                                  "generative_editing_applied": False, "synthetic_frames_added": False,
                                  "technical_reencode_applied": True, "source_video_pixels_reencoded": True,
                                  "resolution_resampled": any(
                                      (db.get("source_videos", s["video_id"]).get("width"), db.get("source_videos", s["video_id"]).get("height")) != (params["width"], params["height"])
                                      for s in segs if db.get("source_videos", s["video_id"])),
                                  "fps_filter_applied": bool(not params.get("uniform_fps", False)),
                                  "pixel_format_normalized_to_yuv420p": True,
                                  "audio_reencoded_to_aac_48khz_stereo": True},
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    db.update("export_jobs", eid, {"output_path": str(base), "mode": "reencode", "encoder": encoder})


def _export_preview(eid: int, final: dict) -> None:
    st = db.get_settings()
    segs = final["segments"]
    out = paths.temporary / "previews" / f"final_{final['id']}_{eid}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    params = target_params(segs, st)
    scale = 480 / params["height"] if params["height"] > 480 else 1
    params = {"width": _even(params["width"] * scale), "height": _even(params["height"] * scale),
              "fps": min(params["fps"], 30), "uniform_fps": False}
    tmp = Path(tempfile.mkdtemp(prefix=f"preview_{eid}_", dir=paths.temporary))
    try:
        parts = []
        # Preview always uses the low-CPU libx264 ultrafast path in _venc_args;
        # report the actual encoder rather than the machine's preferred final encoder.
        enc = "libx264"
        for i, s in enumerate(segs):
            src = db.get("source_videos", s["video_id"])
            if not src or not src.get("path") or not Path(src["path"]).is_file():
                raise ExportError(f"Sumber preview segmen {i + 1} tidak ditemukan atau tidak dapat diakses.")
            part = str(tmp / f"p_{i:03d}.mp4")
            db.update("export_jobs", eid, {"stage": f"preview_segment_{i + 1}_of_{len(segs)}",
                                           "updated_at": db.now_iso()})
            before = sum(float(x["end"]) - float(x["start"]) for x in segs[:i])
            total = max(0.001, sum(float(x["end"]) - float(x["start"]) for x in segs))
            _render_part(src, s["start"], s["end"], part, params, enc, st, preview=True,
                         on_progress=_progress_cb(eid, before, total, float(s["end"]) - float(s["start"])),
                         quality_features=s.get("quality_features"))
            parts.append(part)
            db.update("export_jobs", eid, {"progress": round(0.9 * (i + 1) / len(segs), 3),
                                           "stage": "concatenating_preview", "updated_at": db.now_iso()})
        _concat(parts, str(out), {"title": "Preview"}, False)
        _post_render_quality_check(str(out))
        duration = media_duration(str(out))
        if not duration or duration <= 0:
            raise ExportError("Preview selesai dirender tetapi durasi MP4 tidak dapat diverifikasi oleh FFprobe.")
        db.update("export_jobs", eid, {"output_path": str(out), "duration": duration,
                                       "mode": "preview", "encoder": enc,
                                       "stage": "preview_quality_verified", "updated_at": db.now_iso()})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def wait_all(timeout: float = 600) -> None:
    """Untuk pengujian: tunggu antrean ekspor kosong."""
    import time
    t0 = time.time()
    while time.time() - t0 < timeout:
        n = db.scalar("SELECT COUNT(*) FROM export_jobs WHERE status IN ('queued','running')")
        if not n:
            return
        time.sleep(0.2)
    raise TimeoutError("Ekspor belum selesai")
