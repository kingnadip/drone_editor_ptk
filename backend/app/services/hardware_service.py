"""Deteksi perangkat: GPU NVIDIA / CUDA dengan fallback CPU otomatis."""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import threading
import time

from ..core.config import CONCURRENCY_OPTIONS
from ..core.uaip.resources import MIN_ANALYSIS_RAM_GB
from ..core.logging_setup import get_logger

log = get_logger("hardware")
_cache: dict | None = None
_cache_ts = 0.0
_lock = threading.Lock()
_probe_state_lock = threading.Lock()
_probe_running = False
_probe_waiters = 0
_net_lock = threading.Lock()
_net_previous: dict | None = None
_runtime_cache: dict | None = None
_runtime_cache_ts = 0.0
_RUNTIME_CACHE_TTL = 300.0


def _run(cmd: list[str], timeout: float = 5.0) -> str | None:
    try:
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
        if out.returncode == 0:
            return out.stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _nvidia_smi() -> list[dict]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    out = _run([exe, "--query-gpu=name,memory.total,memory.used,utilization.gpu,driver_version",
                "--format=csv,noheader,nounits"])
    gpus = []
    for line in (out or "").strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 5:
            def num(x):
                try:
                    return float(x)
                except ValueError:
                    return None
            gpus.append({"name": parts[0], "memory_total_mb": num(parts[1]),
                         "memory_used_mb": num(parts[2]), "utilization_pct": num(parts[3]),
                         "driver": parts[4]})
    return gpus


def _opencv_cuda() -> int:
    try:
        import cv2
        return int(cv2.cuda.getCudaEnabledDeviceCount())
    except Exception:  # noqa: BLE001 - modul cuda bisa tidak ada
        return 0


def _onnx_cuda() -> bool:
    try:
        import onnxruntime as ort  # opsional
        return "CUDAExecutionProvider" in ort.get_available_providers()
    except Exception:  # noqa: BLE001
        return False


def _torch_cuda() -> tuple[bool, str | None]:
    """The optional Rev60 Torch runtime is CPU-only; CUDA stays with OpenCV/ONNX providers."""
    return False, None


def _ffmpeg_encoders(exe: str | None = None) -> set[str]:
    exe = exe or shutil.which("ffmpeg")
    if not exe:
        return set()
    out = _run([exe, "-hide_banner", "-encoders"], timeout=10) or ""
    names = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and len(parts[0]) == 6:
            names.add(parts[1])
    return names


def _ram() -> tuple[float | None, float | None]:
    try:
        import psutil
        vm = psutil.virtual_memory()
        return vm.total / 2**30, vm.available / 2**30
    except Exception:  # noqa: BLE001
        return None, None



def _ffmpeg_hwaccels(exe: str | None = None) -> list[str]:
    """Return FFmpeg's compiled hardware-acceleration methods (not a runtime guarantee)."""
    exe = exe or shutil.which("ffmpeg")
    if not exe:
        return []
    out = _run([exe, "-hide_banner", "-hwaccels"], timeout=10) or ""
    values = []
    for line in out.splitlines():
        value = line.strip().lower()
        if value and not value.endswith(":") and value not in {"hardware acceleration methods", "hardware acceleration methods:"}:
            if re.fullmatch(r"[a-z0-9_]+", value):
                values.append(value)
    return sorted(set(values))


def _ffmpeg_hw_decoders(exe: str | None = None) -> list[str]:
    """List hardware decoder names present in this FFmpeg build."""
    exe = exe or shutil.which("ffmpeg")
    if not exe:
        return []
    out = _run([exe, "-hide_banner", "-decoders"], timeout=12) or ""
    prefixes = ("h264_", "hevc_", "av1_", "vp9_", "mpeg2_")
    values = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and len(parts[0]) == 6 and parts[1].startswith(prefixes):
            if any(token in parts[1] for token in ("cuvid", "qsv", "d3d11va", "dxva2", "vaapi", "videotoolbox")):
                values.append(parts[1])
    return sorted(set(values))


def _onnx_runtime_capabilities() -> dict[str, Any]:
    try:
        import onnxruntime as ort
        providers = list(ort.get_available_providers())
        return {"available": True, "version": str(ort.__version__), "providers": providers,
                "cpu": "CPUExecutionProvider" in providers,
                "cuda": "CUDAExecutionProvider" in providers,
                "directml": "DmlExecutionProvider" in providers,
                "openvino_ep": "OpenVINOExecutionProvider" in providers,
                "tensorrt": "TensorrtExecutionProvider" in providers}
    except Exception as exc:  # optional runtime must not prevent diagnostics
        return {"available": False, "version": None, "providers": [], "error_type": type(exc).__name__,
                "cpu": False, "cuda": False, "directml": False, "openvino_ep": False, "tensorrt": False}


def _openvino_capabilities() -> dict[str, Any]:
    try:
        import openvino as ov
        devices = []
        try:
            devices = list(ov.Core().available_devices)
        except Exception:
            pass
        return {"available": True, "version": str(getattr(ov, "__version__", "unknown")),
                "devices": devices, "cpu": "CPU" in devices, "gpu": any(str(x).startswith("GPU") for x in devices)}
    except Exception as exc:
        return {"available": False, "version": None, "devices": [], "error_type": type(exc).__name__,
                "cpu": False, "gpu": False}


def runtime_capabilities(*, force: bool = False) -> dict[str, Any]:
    """Inventory optional execution providers and FFmpeg hardware paths.

    This is diagnostic-only: it never installs runtimes, downloads weights, changes
    detector defaults, or enables hardware decoding/encoding automatically.
    """
    global _runtime_cache, _runtime_cache_ts
    now = time.monotonic()
    with _lock:
        if _runtime_cache is not None and not force and now - _runtime_cache_ts < _RUNTIME_CACHE_TTL:
            return dict(_runtime_cache)
    info = detect(force=force)
    ffmpeg_path = info.get("ffmpeg_path")
    onnx = _onnx_runtime_capabilities()
    openvino = _openvino_capabilities()
    hwaccels = _ffmpeg_hwaccels(ffmpeg_path)
    hw_decoders = _ffmpeg_hw_decoders(ffmpeg_path)
    try:
        from .onnx_session_pool import stats as onnx_session_stats
        sessions = onnx_session_stats()
    except Exception:
        sessions = {"sessions": 0, "hits": 0, "misses": 0, "evictions": 0}
    benchmark_candidates=["CPUExecutionProvider"] if onnx.get("cpu") else []
    if onnx.get("cuda") and info.get("mode")=="cuda":benchmark_candidates.insert(0,"CUDAExecutionProvider")
    if onnx.get("directml") and os.name=="nt":benchmark_candidates.append("DmlExecutionProvider")
    if onnx.get("openvino_ep") and openvino.get("available"):benchmark_candidates.append("OpenVINOExecutionProvider")
    if onnx.get("tensorrt") and info.get("mode")=="cuda":benchmark_candidates.append("TensorrtExecutionProvider")
    result = {
        "schema": "dvp.runtime-capabilities.v1",
        "hardware": {"mode": info.get("mode"), "device_name": info.get("device_name"),
                     "ram_available_gb": info.get("ram_available_gb"), "cpu_cores": info.get("cpu_cores"),
                     "cpu_load_percent": info.get("cpu_load_percent"), "gpus": info.get("gpus") or []},
        "onnxruntime": onnx,
        "openvino": openvino,
        "ffmpeg": {"available": bool(info.get("ffmpeg_available")), "path": ffmpeg_path,
                   "encoders": list(info.get("ffmpeg_encoders") or sorted(_ffmpeg_encoders(ffmpeg_path))),
                   "hardware_acceleration_methods": hwaccels,
                   "hardware_decoders": hw_decoders,
                   "hardware_decode_auto_enabled": False,
                   "hardware_encode_auto_enabled": False},
        "session_cache": sessions,
        "routing": {"default": "existing-configured-runtime", "auto_activation": False,
                    "benchmark_candidates": benchmark_candidates,
                    "selection_policy": "benchmark_then_operator_approval",
                    "note": "Kandidat provider disusun dari runtime dan perangkat yang terdeteksi; belum tervalidasi untuk akurasi atau stabilitas footage operasional."},
    }
    with _lock:
        _runtime_cache = result
        _runtime_cache_ts = now
    return dict(result)

def recommended_concurrency(info: dict) -> tuple[int, int]:
    """Return a hardware ceiling and a current recommendation (maximum 3 videos).

    The ceiling uses installed hardware; the recommendation also uses current free
    RAM and CPU pressure. Runtime admission rechecks live telemetry every few
    seconds, so a cached hardware page never authorizes oversubscription.
    """
    ram = float(info.get("ram_total_gb") or 0)
    available = float(info.get("ram_available_gb") or 0)
    logical = int(info.get("cpu_cores") or 0)
    physical = int(info.get("cpu_physical_cores") or max(1, logical // 2))
    cpu_load = info.get("cpu_load_percent")
    cpu_load = float(cpu_load) if cpu_load is not None else 80.0

    if ram < 12 or physical < 4 or logical < 6:
        max_allowed = 1
    elif ram >= 12 and physical >= 4 and logical >= 6:
        # Three-lane is a supported ceiling for a 4C/8T, >=12 GB workstation;
        # the live recommendation below still requires low CPU and free RAM.
        max_allowed = 3

    gpu_mem = None
    if info.get("gpus"):
        gpu_mem = info["gpus"][0].get("memory_total_mb")
    if info.get("mode") == "cuda" and gpu_mem:
        if gpu_mem < 2048:
            max_allowed = min(max_allowed, 1)
        elif gpu_mem < 4096:
            max_allowed = min(max_allowed, 2)

    if available < MIN_ANALYSIS_RAM_GB or cpu_load >= 90:
        recommended = 1  # hard stop is exposed separately by the live resource gate
    elif (ram >= 24 and available >= 12.5 and physical >= 8
          and logical >= 12 and cpu_load < 65):
        recommended = 3
    elif max_allowed >= 3 and available >= 5.5 and cpu_load < 30:
        recommended = 3
    elif max_allowed >= 2 and available >= 5.5 and cpu_load < 82:
        recommended = 2
    else:
        recommended = 1
    return min(recommended, max_allowed), max_allowed


def detect(force: bool = False) -> dict:
    global _cache, _cache_ts, _probe_running, _probe_waiters
    with _probe_state_lock:
        _probe_waiters += 1
        _probe_running = True
    try:
        with _lock:
            if _cache and not force and time.time() - _cache_ts < 300:
                return dict(_cache)
            gpus = _nvidia_smi()
            cv_cuda = _opencv_cuda()
            ort_cuda = _onnx_cuda() if gpus else False
            # Resolve the same bundled/runtime binaries used by Trimmer. Previously
            # health checks and analysis disagreed when FFmpeg came from imageio-ffmpeg.
            try:
                from .video_service import find_ffmpeg, find_ffprobe
                ffmpeg_path = find_ffmpeg()
                ffprobe_path = find_ffprobe()
            except Exception:  # noqa: BLE001 - diagnostics must not prevent app startup
                ffmpeg_path = shutil.which("ffmpeg")
                ffprobe_path = shutil.which("ffprobe")
            encoders = _ffmpeg_encoders(ffmpeg_path)
            try:
                import cv2  # noqa: F401
                opencv_metadata_fallback = True
            except Exception:
                opencv_metadata_fallback = False
            cuda_available = bool(gpus) and (cv_cuda > 0 or ort_cuda)
            nvenc = bool(gpus) and "h264_nvenc" in encoders
            ram_total, ram_avail = _ram()
            try:
                import psutil
                cpu_physical = psutil.cpu_count(logical=False)
                cpu_load = psutil.cpu_percent(interval=0.08)
            except Exception:
                cpu_physical = None
                cpu_load = None
            cpu_name = platform.processor() or platform.machine()
            logical_cores = os.cpu_count() or 1
            info = {
                "mode": "cuda" if cuda_available else "cpu",
                "device_name": (gpus[0]["name"] if cuda_available and gpus else (cpu_name or "CPU")),
                "cuda_available": cuda_available,
                "cuda_status": ("CUDA aktif" if cuda_available else
                                ("GPU NVIDIA terdeteksi, tetapi runtime CUDA (OpenCV/ONNX Runtime) tidak tersedia"
                                 if gpus else "GPU NVIDIA tidak terdeteksi — memakai CPU")),
                "gpus": gpus,
                "opencv_cuda_devices": cv_cuda,
                "onnxruntime_cuda": ort_cuda,
                "torch_cuda": False,
                "nvenc_available": nvenc,
                "ffmpeg_encoders": sorted(encoders),
                "ffmpeg_available": bool(ffmpeg_path),
                "ffmpeg_path": ffmpeg_path,
                "ffprobe_available": bool(ffprobe_path),
                "ffprobe_path": ffprobe_path,
                "ffprobe_fallback_available": opencv_metadata_fallback,
                "cpu_name": cpu_name,
                "cpu_cores": logical_cores,
                "cpu_physical_cores": cpu_physical or max(1, logical_cores // 2),
                "cpu_load_percent": round(float(cpu_load), 1) if cpu_load is not None else None,
                "ram_total_gb": round(ram_total, 1) if ram_total else None,
                "ram_available_gb": round(ram_avail, 1) if ram_avail else None,
                "platform": f"{platform.system()} {platform.release()}",
            }
            rec, max_allowed = recommended_concurrency(info)
            info["recommended_concurrency"] = rec
            info["max_concurrency"] = max_allowed
            info["concurrency_options"] = [1, 2, 3]
            _cache, _cache_ts = info, time.time()
            log.info("Perangkat: mode=%s, perangkat=%s", info["mode"], info["device_name"])
            return dict(info)
    finally:
        with _probe_state_lock:
            _probe_waiters = max(0, _probe_waiters - 1)
            _probe_running = _probe_waiters > 0



def dashboard_snapshot() -> dict:
    """Return a non-blocking hardware snapshot for the dashboard.

    The first hardware probe may invoke FFmpeg/OpenCV/NVIDIA subprocesses. The
    dashboard must never wait for those probes; startup already schedules the
    full probe in the background. A cached snapshot is preferred, otherwise a
    small CPU-only placeholder is returned while the probe runs.
    """
    global _probe_running
    # _cache is replaced atomically by detect(); do not acquire its heavy probe
    # lock here because that lock is held while FFmpeg/OpenCV subprocesses run.
    cached = dict(_cache) if _cache else None
    age = max(0.0, time.time() - _cache_ts) if _cache else None
    should_refresh = cached is None or (age is not None and age >= 300)
    if should_refresh:
        with _probe_state_lock:
            if not _probe_running:
                _probe_running = True
                def run_probe():
                    global _probe_running
                    try:
                        detect(force=True)
                    except Exception:
                        log.exception("Background dashboard hardware probe gagal; snapshot sebelumnya dipertahankan")
                    finally:
                        with _probe_state_lock:
                            _probe_running = False
                try:
                    threading.Thread(target=run_probe, name="dvp-dashboard-hardware-probe", daemon=True).start()
                except Exception:
                    with _probe_state_lock:
                        _probe_running = False
                    log.exception("Tidak dapat memulai background dashboard hardware probe")
    if cached:
        cached["snapshot_age_seconds"] = round(age or 0, 1)
        cached["snapshot_stale"] = bool(age is not None and age >= 300)
        return cached
    logical = os.cpu_count() or 1
    return {
        "mode": "initializing", "device_name": platform.processor() or platform.machine() or "CPU",
        "cuda_available": False, "cuda_status": "Pemeriksaan perangkat berjalan di latar belakang",
        "gpus": [], "opencv_cuda_devices": 0, "onnxruntime_cuda": False,
        "torch_cuda": False, "nvenc_available": False, "ffmpeg_encoders": [],
        "ffmpeg_available": None, "ffmpeg_path": None, "ffprobe_available": None,
        "ffprobe_path": None, "ffprobe_fallback_available": False,
        "cpu_name": platform.processor() or platform.machine(), "cpu_cores": logical,
        "cpu_physical_cores": max(1, logical // 2), "cpu_load_percent": None,
        "ram_total_gb": None, "ram_available_gb": None,
        "platform": f"{platform.system()} {platform.release()}",
        "recommended_concurrency": 1, "max_concurrency": 1,
        "concurrency_options": [1, 2, 3], "snapshot_stale": True,
        "snapshot_age_seconds": None,
    }


def clamp_concurrency(requested: int) -> tuple[int, str | None]:
    info = detect()
    if requested not in CONCURRENCY_OPTIONS:
        raise ValueError("Concurrency harus 1, 2, atau 3.")
    if requested > info["max_concurrency"]:
        return info["max_concurrency"], (
            f"Concurrency {requested} melebihi kemampuan perangkat; dibatasi menjadi {info['max_concurrency']}.")
    return requested, None


def usage() -> dict:
    """Return lightweight host usage and aggregate network byte-rate telemetry.

    Network rates are host-interface totals, not a YouTube-only throughput test
    and not a promise of available bandwidth. The first sample has no rate yet.
    """
    global _net_previous
    out = {"cpu_percent": None, "ram_percent": None, "gpu": [],
           "network": {"rx_bytes_total": None, "tx_bytes_total": None,
                       "rx_bytes_per_sec": None, "tx_bytes_per_sec": None,
                       "sample_interval_seconds": None, "scope": "all_host_interfaces"}}
    try:
        import psutil
        out["cpu_percent"] = psutil.cpu_percent(interval=None)
        out["ram_percent"] = psutil.virtual_memory().percent
        counters = psutil.net_io_counters()
        now = time.monotonic()
        current = {"rx": int(counters.bytes_recv), "tx": int(counters.bytes_sent), "at": now}
        out["network"]["rx_bytes_total"] = current["rx"]
        out["network"]["tx_bytes_total"] = current["tx"]
        with _net_lock:
            previous = _net_previous
            if previous and now > float(previous.get("at") or 0):
                elapsed = now - float(previous["at"])
                out["network"].update({
                    "rx_bytes_per_sec": round(max(0, current["rx"] - int(previous["rx"])) / elapsed, 1),
                    "tx_bytes_per_sec": round(max(0, current["tx"] - int(previous["tx"])) / elapsed, 1),
                    "sample_interval_seconds": round(elapsed, 2),
                })
            _net_previous = current
    except Exception:  # noqa: BLE001
        pass
    out["gpu"] = _nvidia_smi()
    return out
