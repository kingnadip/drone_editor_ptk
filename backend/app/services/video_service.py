"""Operasi video: probe metadata (ffprobe), sampling frame (OpenCV), proxy preview."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator

import numpy as np

from ..core.config import paths
from ..core.logging_setup import get_logger

log = get_logger("video")

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def capture_timeout_policy() -> dict:
    """Bound OpenCV decoder open/read calls so one bad stream cannot pin a worker forever."""
    def bounded_env(name: str, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(os.environ.get(name, default))
        except (TypeError, ValueError, OverflowError):
            value = default
        return max(minimum, min(maximum, value))

    return {
        "open_timeout_ms": bounded_env("DVP_OPENCV_OPEN_TIMEOUT_MS", 15000, 1000, 120000),
        "read_timeout_ms": bounded_env("DVP_OPENCV_READ_TIMEOUT_MS", 30000, 1000, 300000),
        "backend_preference": "FFmpeg",
    }


def open_capture(path: str | Path, *, extra_params: list[int] | None = None):
    """Open a local video with explicit FFmpeg open/read timeouts.

    OpenCV's timeout properties are open-only and are supported by the FFmpeg
    backend used by the packaged opencv-python runtime. We intentionally do not
    fall back to an unbounded VideoCapture constructor: a decoder that cannot
    honor bounded reads must fail visibly and let the durable queue retry.
    """
    import cv2

    policy = capture_timeout_policy()
    open_prop = getattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC", None)
    read_prop = getattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC", None)
    ffmpeg_backend = getattr(cv2, "CAP_FFMPEG", None)
    if open_prop is None or read_prop is None or ffmpeg_backend is None:
        raise RuntimeError(
            "OpenCV build tidak menyediakan timeout decoder FFmpeg; "
            "diperlukan CAP_PROP_OPEN_TIMEOUT_MSEC dan CAP_PROP_READ_TIMEOUT_MSEC."
        )

    params = [int(open_prop), int(policy["open_timeout_ms"]),
              int(read_prop), int(policy["read_timeout_ms"])]
    if extra_params:
        params.extend(int(value) for value in extra_params)

    backends = [int(ffmpeg_backend)]
    cap_any = getattr(cv2, "CAP_ANY", None)
    if cap_any is not None and int(cap_any) not in backends:
        backends.append(int(cap_any))
    errors = []
    for backend in backends:
        cap = None
        try:
            cap = cv2.VideoCapture(str(path), backend, params)
            if cap is not None and cap.isOpened():
                get_backend_name = getattr(cap, "getBackendName", None)
                actual_backend = ""
                if callable(get_backend_name):
                    try:
                        actual_backend = str(get_backend_name() or "").upper()
                    except Exception:
                        actual_backend = ""
                if actual_backend and "FFMPEG" not in actual_backend:
                    errors.append(f"backend {backend}: backend aktual {actual_backend} tidak menjamin timeout FFmpeg")
                    cap.release()
                    cap = None
                    continue
                if backend != int(ffmpeg_backend) and not actual_backend:
                    errors.append(f"backend {backend}: backend aktual tidak dapat diverifikasi sebagai FFmpeg")
                    cap.release()
                    cap = None
                    continue
                return cap
            errors.append(f"backend {backend}: stream tidak dapat dibuka")
        except Exception as exc:  # noqa: BLE001 - try the next bounded backend
            errors.append(f"backend {backend}: {type(exc).__name__}: {str(exc)[:180]}")
        finally:
            if cap is not None:
                try:
                    if not cap.isOpened():
                        cap.release()
                except Exception:
                    try:
                        cap.release()
                    except Exception:
                        pass
    raise RuntimeError(
        f"Decoder video tidak dapat dibuka dengan timeout terbatas "
        f"(open={policy['open_timeout_ms']} ms, read={policy['read_timeout_ms']} ms): "
        + " | ".join(errors[:2])
    )


def _iter_ffmpeg_pipe_frames(proc, frame_bytes: int, *, timeout_seconds: float,
                             should_stop: Callable[[], bool] | None = None) -> Iterator[bytes]:
    """Read raw FFmpeg frames with a wall-clock deadline and cooperative stop."""
    frames: queue.Queue = queue.Queue(maxsize=1)
    reader_stop = threading.Event()

    def publish(value):
        while not reader_stop.is_set():
            try:
                frames.put(value, timeout=0.25)
                return True
            except queue.Full:
                continue
        return False

    def reader():
        try:
            while not reader_stop.is_set():
                data = proc.stdout.read(frame_bytes)
                if not publish((data, None)):
                    return
                if len(data) < frame_bytes:
                    return
        except Exception as exc:  # noqa: BLE001
            publish((None, exc))

    thread = threading.Thread(target=reader, name="dvp-ffmpeg-frame-reader", daemon=True)
    thread.start()
    try:
        while True:
            started = time.monotonic()
            result = None
            while result is None:
                if should_stop and should_stop():
                    return
                remaining = float(timeout_seconds) - (time.monotonic() - started)
                if remaining <= 0:
                    raise TimeoutError(
                        f"FFmpeg tidak mengirim frame selama {float(timeout_seconds):.0f} detik."
                    )
                try:
                    result = frames.get(timeout=min(0.5, remaining))
                except queue.Empty:
                    continue
            data, error = result
            if error is not None:
                raise RuntimeError(f"Pembacaan pipe FFmpeg gagal: {type(error).__name__}: {str(error)[:220]}") from error
            if data is None or len(data) < frame_bytes:
                return
            yield data
    finally:
        reader_stop.set()
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
        except Exception:
            pass
        try:
            stream = getattr(proc, "stdout", None)
            if stream is not None:
                stream.close()
        except Exception:
            pass
        thread.join(timeout=1.0)


def _binary_names(stem: str) -> tuple[str, ...]:
    suffix = ".exe" if os.name == "nt" else ""
    return (stem + suffix, stem)


def find_ffmpeg() -> str | None:
    """Resolve FFmpeg from explicit config, PATH, or the bundled imageio wheel.

    Downloader previously knew how to find the imageio-ffmpeg executable while
    Trimmer only called ``shutil.which``. That split made the same installation
    download media successfully but fail when Trimmer needed to decode/proxy it.
    """
    for key in ("DVP_FFMPEG_BINARY", "FFMPEG_BINARY", "IMAGEIO_FFMPEG_EXE"):
        configured = os.environ.get(key, "").strip().strip('"')
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_dir():
                for name in _binary_names("ffmpeg"):
                    exe = candidate / name
                    if exe.is_file():
                        return str(exe.resolve())
            elif candidate.is_file():
                return str(candidate.resolve())

    location = os.environ.get("FFMPEG_LOCATION", "").strip().strip('"')
    if location:
        candidate = Path(location).expanduser()
        if candidate.is_dir():
            for name in _binary_names("ffmpeg"):
                exe = candidate / name
                if exe.is_file():
                    return str(exe.resolve())
        elif candidate.is_file():
            return str(candidate.resolve())

    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        bundled = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if bundled.is_file():
            return str(bundled.resolve())
    except Exception as exc:  # noqa: BLE001 - optional bundled runtime
        log.debug("FFmpeg bundled imageio-ffmpeg tidak tersedia: %s", exc)
    return None


def find_ffprobe() -> str | None:
    """Resolve FFprobe independently; imageio-ffmpeg does not bundle FFprobe."""
    for key in ("DVP_FFPROBE_BINARY", "FFPROBE_BINARY"):
        configured = os.environ.get(key, "").strip().strip('"')
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_dir():
                for name in _binary_names("ffprobe"):
                    exe = candidate / name
                    if exe.is_file():
                        return str(exe.resolve())
            elif candidate.is_file():
                return str(candidate.resolve())

    exe = shutil.which("ffprobe")
    if exe:
        return exe

    # Most native FFmpeg distributions ship ffmpeg and ffprobe side by side.
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        sibling = Path(ffmpeg).with_name(_binary_names("ffprobe")[0])
        if sibling.is_file():
            return str(sibling.resolve())
        # On POSIX the executable may be named without a suffix.
        sibling = Path(ffmpeg).with_name("ffprobe")
        if sibling.is_file():
            return str(sibling.resolve())
    return None


def ffmpeg_exe() -> str:
    exe = find_ffmpeg()
    if not exe:
        raise RuntimeError(
            "FFmpeg tidak ditemukan. Pasang FFmpeg di PATH atau pastikan paket "
            "imageio-ffmpeg tersedia pada virtual environment aplikasi."
        )
    return exe


def ffprobe_exe() -> str:
    exe = find_ffprobe()
    if not exe:
        raise RuntimeError(
            "FFprobe tidak ditemukan. Metadata Trimmer akan mencoba fallback OpenCV; "
            "untuk operasi yang memerlukan FFprobe, pasang FFmpeg full build yang "
            "menyertakan ffprobe.exe atau tambahkan lokasinya ke PATH."
        )
    return exe


def run_cmd(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          creationflags=_NO_WINDOW, encoding="utf-8", errors="replace")


def _parse_rate(rate: str | None) -> float | None:
    if not rate or rate in ("0/0", "0"):
        return None
    try:
        if "/" in rate:
            a, b = rate.split("/")
            return float(a) / float(b) if float(b) else None
        return float(rate)
    except ValueError:
        return None


def parse_creation_time(raw: str | None) -> datetime | None:
    """Kembalikan datetime aware (UTC) jika metadata waktu dapat dipercaya."""
    if not raw:
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(raw.strip()[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if dt.year < 2005 or dt > now + timedelta(days=1):
        return None  # nilai default kamera / tidak valid
    return dt


def _probe_ffprobe(path: str) -> dict:
    res = run_cmd([ffprobe_exe(), "-v", "error", "-print_format", "json", "-show_format",
                   "-show_streams", path], timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe gagal: {res.stderr.strip()[:300]}")
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None:
        raise RuntimeError("Tidak ada stream video di dalam file.")
    fmt = data.get("format", {})
    duration = None
    for cand in (fmt.get("duration"), v.get("duration")):
        try:
            duration = float(cand)
            break
        except (TypeError, ValueError):
            continue
    if not duration or duration <= 0:
        raise RuntimeError("Durasi video tidak dapat dibaca.")
    tags = {**(fmt.get("tags") or {}), **(v.get("tags") or {})}
    raw_ct = tags.get("creation_time") or tags.get("com.apple.quicktime.creationdate")
    ct = parse_creation_time(raw_ct)
    gps_raw = (tags.get("location") or tags.get("location-eng") or
               tags.get("com.apple.quicktime.location.ISO6709") or tags.get("gps") or "")
    gps = None
    if gps_raw:
        match = re.search(r"([+-]\d{1,2}(?:\.\d+)?)([+-]\d{1,3}(?:\.\d+)?)([+-]\d+(?:\.\d+)?)?", str(gps_raw))
        if match:
            try:
                lat, lon = float(match.group(1)), float(match.group(2))
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    gps = {"latitude": lat, "longitude": lon,
                           "altitude_m": float(match.group(3)) if match.group(3) else None,
                           "raw": str(gps_raw)[:160]}
            except (TypeError, ValueError):
                gps = None
    camera_make = tags.get("make") or tags.get("com.apple.quicktime.make")
    camera_model = tags.get("model") or tags.get("com.apple.quicktime.model")
    software = tags.get("software") or tags.get("com.apple.quicktime.software")
    width, height = v.get("width"), v.get("height")
    rotation = None
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rotation = sd["rotation"]
    if rotation in (90, -90, 270, -270) and width and height:
        width, height = height, width
    return {
        "duration": round(duration, 3),
        "width": width,
        "height": height,
        "fps": round(_parse_rate(v.get("avg_frame_rate")) or _parse_rate(v.get("r_frame_rate")) or 0, 3) or None,
        "codec": v.get("codec_name"),
        "pix_fmt": v.get("pix_fmt"),
        "audio_codec": a.get("codec_name") if a else None,
        "audio_sample_rate": int(a["sample_rate"]) if a and a.get("sample_rate") else None,
        "bit_rate": int(fmt["bit_rate"]) if fmt.get("bit_rate") else None,
        "size_bytes": int(fmt["size"]) if fmt.get("size") else os.path.getsize(path),
        "creation_time": ct.isoformat() if ct else None,
        "creation_time_raw": raw_ct,
        "format_name": fmt.get("format_name"),
        "rotation": rotation,
        "orientation": "portrait" if height and width and int(height) > int(width) else "landscape" if height and width else "unknown",
        "gps": gps,
        "camera_make": str(camera_make)[:120] if camera_make else None,
        "camera_model": str(camera_model)[:160] if camera_model else None,
        "software": str(software)[:160] if software else None,
        "metadata_tags": {str(k): str(value)[:180] for k, value in tags.items()
                          if str(k).casefold() in {"creation_time", "location", "location-eng", "com.apple.quicktime.location.iso6709", "make", "model", "software"}},
        "metadata_probe": "ffprobe",
    }


def _probe_opencv(path: str) -> dict:
    """Read minimum viable media metadata when a separate FFprobe binary is absent.

    OpenCV is a required Trimmer dependency and can read duration/dimensions/FPS
    for common MP4/MOV/AVI/MKV sources. This fallback intentionally does not invent
    audio or creation-time metadata that OpenCV cannot verify.
    """
    try:
        import cv2
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"OpenCV tidak tersedia untuk fallback metadata: {exc}") from exc

    cap = open_capture(path)
    try:
        if not cap.isOpened():
            raise RuntimeError("OpenCV tidak dapat membuka stream video.")
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        frame_count = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if not (0 < fps <= 240) or frame_count <= 0 or width <= 0 or height <= 0:
            raise RuntimeError(
                "OpenCV membuka file tetapi metadata FPS/frame/dimensi tidak valid "
                f"(fps={fps:g}, frames={frame_count:g}, size={width}x{height})."
            )
        duration = frame_count / fps
        if not (0 < duration < 7 * 24 * 3600):
            raise RuntimeError(f"Durasi hasil fallback OpenCV tidak valid: {duration:g} detik.")
        fourcc_value = int(cap.get(cv2.CAP_PROP_FOURCC) or 0)
        fourcc = "".join(chr((fourcc_value >> (8 * i)) & 0xFF) for i in range(4)).strip("\x00 ")
        rotation = None
        try:
            if hasattr(cv2, "CAP_PROP_ORIENTATION_META"):
                raw_rotation = int(cap.get(cv2.CAP_PROP_ORIENTATION_META) or 0)
                rotation = raw_rotation if raw_rotation else None
        except Exception:
            rotation = None
        if rotation in (90, -90, 270, -270):
            width, height = height, width
        return {
            "duration": round(duration, 3), "width": width, "height": height,
            "fps": round(fps, 3), "codec": fourcc or None, "pix_fmt": None,
            "audio_codec": None, "audio_sample_rate": None, "bit_rate": None,
            "size_bytes": os.path.getsize(path), "creation_time": None,
            "creation_time_raw": None, "format_name": Path(path).suffix.lower().lstrip("."),
            "rotation": rotation, "orientation": "portrait" if height > width else "landscape",
            "gps": None, "camera_make": None, "camera_model": None,
            "metadata_probe": "opencv_fallback",
            "metadata_warning": "FFprobe tidak tersedia; metadata video dibaca dari OpenCV. Audio dan creation_time tidak diasumsikan.",
        }
    finally:
        cap.release()


def probe(path: str | Path) -> dict:
    """Read media metadata with FFprobe, then fall back to OpenCV if needed."""
    path = str(Path(path).expanduser())
    if not os.path.isfile(path):
        raise RuntimeError(f"File tidak ditemukan: {path}")
    ffprobe_error = None
    if find_ffprobe():
        try:
            return _probe_ffprobe(path)
        except Exception as exc:  # noqa: BLE001 - try the independent OpenCV reader
            ffprobe_error = f"{type(exc).__name__}: {str(exc)[:240]}"
            log.warning("FFprobe gagal pada %s; mencoba metadata OpenCV: %s", Path(path).name, ffprobe_error)
    else:
        ffprobe_error = "Executable FFprobe tidak tersedia"

    try:
        result = _probe_opencv(path)
        result["metadata_warning"] = (
            "FFprobe tidak tersedia/gagal; metadata video dibaca melalui OpenCV. "
            "Metadata audio dan creation_time tidak diisi."
        )
        result["ffprobe_fallback_reason"] = ffprobe_error
        return result
    except Exception as cv_exc:  # noqa: BLE001 - include both readers in the final diagnostic
        raise RuntimeError(
            f"Metadata video gagal dibaca. FFprobe: {ffprobe_error or 'tidak tersedia'}. "
            f"OpenCV: {type(cv_exc).__name__}: {str(cv_exc)[:260]}"
        ) from cv_exc


def make_proxy(src: str, dst: str, height: int = 480, encoder: str = "libx264") -> str:
    """Buat proxy H.264 ringan agar preview dapat diputar browser (mis. sumber H.265)."""
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    tmp = dst + ".part.mp4"
    venc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "28"]
    if encoder == "h264_nvenc":
        venc = ["-c:v", "h264_nvenc", "-preset", "p2", "-cq", "30"]
    cmd = [ffmpeg_exe(), "-y", "-v", "error", "-i", src, "-vf", f"scale=-2:{height}",
           *venc, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
           tmp]
    res = run_cmd(cmd)
    if res.returncode != 0 and encoder != "libx264":
        return make_proxy(src, dst, height, "libx264")
    if res.returncode != 0:
        raise RuntimeError(f"Gagal membuat proxy: {res.stderr.strip()[:300]}")
    os.replace(tmp, dst)
    return dst


def advance_capture(cap, next_index: int, target: int, should_stop=None, seek_gap: int = 90,
                    max_fallback_grabs: int | None = None, metrics: dict | None = None) -> bool:
    """Position a decoder at an exact frame without unbounded fallback decoding.

    ``seek_gap`` controls when a verified frame seek is preferable to sequential
    grabs. ``max_fallback_grabs`` optionally bounds the number of frames decoded
    after a refused/approximate seek. When that bound is exceeded the caller must
    treat the sample as unavailable (and, for Trimmer PASS 5, keep the candidate
    review-only) rather than silently spending minutes decoding a large gap.
    """
    import cv2

    def add_metric(name: str, value: int = 1) -> None:
        if metrics is None:
            return
        metrics[name] = int(metrics.get(name, 0)) + int(value)

    if target < next_index:
        add_metric("position_errors")
        return False

    gap = int(target - next_index)
    if gap > max(0, int(seek_gap)):
        add_metric("seek_attempts")
        try:
            ok = cap.set(cv2.CAP_PROP_POS_FRAMES, float(target))
            actual = cap.get(cv2.CAP_PROP_POS_FRAMES)
            if ok and np.isfinite(actual) and abs(actual - target) < 0.5:
                add_metric("seek_successes")
                add_metric("frames_skipped_by_verified_seek", gap)
                return True

            # Some OpenCV backends return False even when they have moved to a
            # verifiable intermediate frame. Continue only when the remaining
            # sequential fallback is bounded.
            if (not np.isfinite(actual) or abs(actual - round(actual)) > 0.01
                    or not next_index <= actual <= target):
                add_metric("seek_failures")
                return False
            next_index = int(round(actual))
            fallback_gap = int(target - next_index)
            add_metric("seek_failures")
            if max_fallback_grabs is not None and fallback_gap > max(0, int(max_fallback_grabs)):
                add_metric("bounded_fallback_rejections")
                return False
            add_metric("fallback_grab_frames", fallback_gap)
        except Exception:
            add_metric("seek_errors")
            return False

    while next_index < target:
        if should_stop and should_stop():
            add_metric("stopped_during_advance")
            return False
        if not cap.grab():
            add_metric("grab_failures")
            return False
        next_index += 1
        add_metric("grabbed_frames")
    return True


def iter_frames(path: str, sample_fps: float, width: int,
                should_stop: Callable[[], bool] | None = None,
                preserve_resolution: bool = False,
                ) -> Iterator[tuple[float, np.ndarray]]:
    """Ambil frame BGR tersampel; dapat menjaga resolusi sumber untuk detektor objek kecil."""
    import cv2

    cap = None
    try:
        params = []
        if hasattr(cv2, "CAP_PROP_HW_ACCELERATION"):
            params = [cv2.CAP_PROP_HW_ACCELERATION, getattr(cv2, "VIDEO_ACCELERATION_ANY", 1)]
        cap = open_capture(path, extra_params=params)
    except Exception as exc:  # noqa: BLE001 - continue to the bounded FFmpeg pipe fallback
        log.warning("OpenCV bounded decoder tidak tersedia untuk %s; mencoba pipe FFmpeg: %s",
                    Path(path).name, str(exc)[:240])
    if cap is not None and cap.isOpened():
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        if fps <= 0 or fps > 240:
            fps = 30.0
        step = max(1, int(round(fps / sample_fps)))
        idx = 0
        got_any = False
        # Nearby samples: advance decoder once instead of decoding the same GOP
        # repeatedly. Wide gaps may seek, but a refused seek must not mislabel time.
        frame_total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        next_index = 0
        try:
            while idx < frame_total if frame_total > 0 else True:
                if should_stop and should_stop(): break
                if not advance_capture(cap, next_index, idx, should_stop):
                    if got_any and frame_total > 0 and not (should_stop and should_stop()):
                        raise RuntimeError("Scan video tidak lengkap: posisi frame tidak dapat diverifikasi.")
                    break
                ok, frame = cap.read()
                if not ok or frame is None:
                    if got_any and frame_total > 0 and not (should_stop and should_stop()):
                        raise RuntimeError("Scan video tidak lengkap: decoder berhenti sebelum sampel terakhir.")
                    break
                next_index = idx + 1
                got_any = True
                if preserve_resolution:
                    yield idx / fps, frame
                else:
                    h, w = frame.shape[:2]
                    small = cv2.resize(frame, (width, max(2, int(h * width / w))), interpolation=cv2.INTER_AREA)
                    yield idx / fps, small
                idx += step
        finally:
            cap.release()
        if got_any:
            return
    # Fallback FFmpeg pipe
    log.info("OpenCV tidak dapat membaca %s, memakai pipe FFmpeg", path)
    meta = probe(path)
    if preserve_resolution:
        w = max(2, int(meta.get("width") or width))
        h = max(2, int(meta.get("height") or width))
        w -= w % 2; h -= h % 2
    else:
        w = width
        h = int(round((meta["height"] or 9) * width / (meta["width"] or 16) / 2) * 2)
    cmd = [ffmpeg_exe(), "-v", "error", "-i", path, "-vf", f"fps={sample_fps},scale={w}:{h}",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            creationflags=_NO_WINDOW)
    frame_bytes = w * h * 3
    i = 0
    read_timeout = capture_timeout_policy()["read_timeout_ms"] / 1000.0
    for buf in _iter_ffmpeg_pipe_frames(
            proc, frame_bytes, timeout_seconds=read_timeout, should_stop=should_stop):
        yield i / sample_fps, np.frombuffer(buf, np.uint8).reshape(h, w, 3)
        i += 1
    if i == 0 and not (should_stop and should_stop()):
        raise RuntimeError(
            "FFmpeg tidak menghasilkan frame saat fallback decoder. Periksa codec/kerusakan "
            "file dan ketersediaan decoder FFmpeg."
        )


def thumbnail(path: str, t: float, dst: str, width: int = 320) -> str:
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    res = run_cmd([ffmpeg_exe(), "-y", "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", path,
                   "-frames:v", "1", "-vf", f"scale={width}:-2", dst], timeout=60)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip()[:200])
    return dst


def proxy_path_for(video_id: int) -> str:
    return str(paths.temporary / "proxies" / f"video_{video_id}.mp4")


def run_ffmpeg_progress(cmd: list[str], duration: float, on_progress: Callable[[float], None] | None = None,
                        should_cancel: Callable[[], bool] | None = None,
                        on_proc: Callable[[subprocess.Popen], None] | None = None) -> tuple[int, str]:
    """Jalankan FFmpeg sambil membaca ``-progress`` agar persentase dapat dilaporkan.

    ``cmd`` dimulai dengan path ffmpeg; argumen progres disisipkan otomatis.
    Mengembalikan (returncode, stderr-ringkas). Bila ``should_cancel`` bernilai True proses dihentikan
    dan returncode -999 dikembalikan.
    """
    import threading
    # CPU/FFmpeg thread cap controls concurrency, not resolution, CRF, codec or sampling.
    from ..core.uaip.resources import resource_snapshot
    threads=str(max(1,int(resource_snapshot()['recommendations']['cpu_inference_threads'])))
    args=list(cmd[1:]); prefix=[]
    for flag in ('-filter_threads','-filter_complex_threads'):
        if flag not in args: prefix += [flag,threads]
    if '-threads' not in args and args:
        prefix += ['-threads',threads]  # decoder
        args[-1:-1]=['-threads',threads]  # output encoder
    full = [cmd[0], "-progress", "pipe:1", "-nostats", *prefix,*args]
    proc = subprocess.Popen(full, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
    if on_proc:
        on_proc(proc)
    err_tail: list[str] = []

    def _drain():
        for line in proc.stderr:
            err_tail.append(line)
            if len(err_tail) > 60:
                del err_tail[:20]
    th = threading.Thread(target=_drain, daemon=True)
    th.start()
    cancelled = False
    for line in proc.stdout:
        if should_cancel and should_cancel():
            cancelled = True
            proc.kill()
            break
        key, _, val = line.strip().partition("=")
        if key in ("out_time_us", "out_time_ms") and on_progress and duration > 0:
            try:
                sec = int(val) / 1_000_000
            except ValueError:
                continue
            on_progress(max(0.0, min(1.0, sec / duration)))
    proc.wait()
    th.join(timeout=2)
    if cancelled:
        return -999, "dibatalkan"
    return proc.returncode, "".join(err_tail)[-800:]
