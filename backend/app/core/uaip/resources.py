from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import time
import threading
from pathlib import Path
from typing import Any

_SNAPSHOT_CACHE: dict[str, Any] | None = None
_SNAPSHOT_CACHE_AT = 0.0
_SNAPSHOT_LOCK = threading.RLock()
# Resource telemetry is shared by admission, workers and status endpoints.
# Five-second full probes caused repeated CPU sampling and nvidia-smi subprocesses
# while several independent schedulers were waiting. Keep the fast snapshot for
# 15 seconds and the expensive GPU probe for one minute.
_SNAPSHOT_TTL_SECONDS = 15.0
_GPU_SNAPSHOT_TTL_SECONDS = 60.0
_GPU_SNAPSHOT_LOCK = threading.RLock()
_GPU_SNAPSHOT_CACHE: dict[str, Any] | None = None
_GPU_SNAPSHOT_CACHE_AT = 0.0

# A single streaming analysis worker is permitted at this free-RAM floor.
# Heavy models, training, provisioning and parallel workers retain higher floors.
MIN_ANALYSIS_RAM_GB = 2.0
MIN_DOWNLOAD_RAM_GB = 2.0


def _manifest_profile_models(profile_id: str) -> dict[str, Any]:
    """Read model policy from the shipped hardware-profile manifest.

    The manifest is intentionally authoritative for production detector choice;
    resource classification alone must not silently override its CPU-first model.
    Child profiles inherit their parent's model policy and may override fields.
    """
    try:
        manifest_path = Path(__file__).resolve().parents[4] / "config" / "uaip" / "hardware_profiles.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        profiles = manifest.get("profiles") if isinstance(manifest, dict) else {}
        profiles = profiles if isinstance(profiles, dict) else {}
        visited: set[str] = set()

        def resolve(name: str) -> dict[str, Any]:
            if not name or name in visited:
                return {}
            visited.add(name)
            profile = profiles.get(name)
            if not isinstance(profile, dict):
                return {}
            parent = resolve(str(profile.get("inherit") or ""))
            child_models = profile.get("models") if isinstance(profile.get("models"), dict) else {}
            return {**parent, **child_models}

        return resolve(str(profile_id or ""))
    except Exception:
        return {}


def _cpu_identity() -> dict[str, Any]:
    """Read CPU identity without importing a heavyweight ML framework."""
    raw = " ".join(filter(None, [
        os.environ.get("PROCESSOR_IDENTIFIER", ""),
        os.environ.get("PROCESSOR_ARCHITECTURE", ""),
        platform.processor() or "",
    ])).strip()
    vendor = "GenuineIntel" if "GenuineIntel" in raw or "Intel" in raw else (
        "AuthenticAMD" if "AuthenticAMD" in raw or "AMD" in raw else "unknown"
    )
    values: dict[str, int | None] = {"family": None, "model": None, "stepping": None}
    for key in values:
        match = re.search(rf"\b{key}\s+(\d+)\b", raw, flags=re.IGNORECASE)
        if match:
            values[key] = int(match.group(1))
    return {"vendor": vendor, "identifier": raw or platform.processor() or "unknown", **values}


def _gpu_snapshot(*, force: bool = False) -> dict[str, Any]:
    """Detect a physical NVIDIA device; cache expensive nvidia-smi probes."""
    global _GPU_SNAPSHOT_CACHE, _GPU_SNAPSHOT_CACHE_AT
    with _GPU_SNAPSHOT_LOCK:
        now = time.monotonic()
        if (not force and _GPU_SNAPSHOT_CACHE is not None
                and now - _GPU_SNAPSHOT_CACHE_AT < _GPU_SNAPSHOT_TTL_SECONDS):
            return dict(_GPU_SNAPSHOT_CACHE)
        gpu: dict[str, Any] = {"available": False, "provider": None, "devices": [], "cuda": False,
                               "free_memory_mb": None, "total_memory_mb": None,
                               "utilization_percent": None}
        # CUDAExecutionProvider can be present in a wheel even when no NVIDIA GPU
        # is attached. A real device query is required before enabling a GPU pool.
        nvidia_smi = shutil.which("nvidia-smi")
        if nvidia_smi:
            try:
                result = subprocess.run(
                    [nvidia_smi, "--query-gpu=name,memory.free,memory.total,utilization.gpu",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=2, check=False,
                    creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0))
                rows = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
                if result.returncode == 0 and rows:
                    names, free_values, total_values, utilization_values = [], [], [], []
                    for row in rows:
                        parts = [part.strip() for part in row.split(",")]
                        if not parts:
                            continue
                        names.append(parts[0])
                        for values, index in ((free_values, 1), (total_values, 2), (utilization_values, 3)):
                            try:
                                values.append(float(parts[index]))
                            except (IndexError, TypeError, ValueError):
                                pass
                    if names:
                        gpu.update({"available": True, "provider": "nvidia", "devices": names, "cuda": True,
                                    "free_memory_mb": min(free_values) if free_values else None,
                                    "total_memory_mb": min(total_values) if total_values else None,
                                    "utilization_percent": max(utilization_values) if utilization_values else None})
            except Exception:
                pass
        # DirectML provider presence alone does not establish a working GPU.
        _GPU_SNAPSHOT_CACHE = dict(gpu)
        _GPU_SNAPSHOT_CACHE_AT = time.monotonic()
        return dict(gpu)


def _classify_profile(cpu: dict[str, Any], memory: dict[str, Any], gpu: dict[str, Any], os_name: str) -> tuple[str, str, dict[str, Any]]:
    logical = int(cpu.get("logical") or cpu.get("physical") or os.cpu_count() or 4)
    physical_raw = cpu.get("physical")
    # If physical-core telemetry is unavailable, estimate conservatively rather
    # than treating every logical thread as a physical core.
    physical = int(physical_raw) if physical_raw else max(1, logical // 2)
    total_bytes = int(memory.get("total_bytes") or 0)
    available_bytes = int(memory.get("available_bytes") or 0)
    total_gb = total_bytes / 1024**3 if total_bytes else 0.0
    available_gb = available_bytes / 1024**3 if available_bytes else 0.0
    cpu_percent = float(cpu.get("percent")) if cpu.get("percent") is not None else 80.0
    identity = cpu.get("identity") or {}
    intel = identity.get("vendor") == "GenuineIntel"
    is_cpu_only = not bool(gpu.get("available"))

    # Hardware dashboards commonly report logical processors as "cores".
    # Match the 8-thread class using logical count while still sizing worker
    # concurrency conservatively from physical cores below.
    if is_cpu_only and 6 <= logical <= 10 and 12 <= total_gb <= 20:
        profile_id = "cpu_only_16gb_8core"
        profile_label = f"CPU-only · {logical} logical threads · 16 GB RAM"
    elif is_cpu_only and total_gb and total_gb <= 20:
        profile_id = "cpu_only_compact"
        profile_label = "CPU-only · compact memory"
    elif is_cpu_only:
        profile_id = "cpu_only_high_memory"
        profile_label = "CPU-only · high memory"
    else:
        profile_id = "gpu_accelerated"
        profile_label = "GPU-capable"

    ram_headroom = "critical" if available_gb < 1.5 else "low" if available_gb < 3.5 else "moderate" if available_gb < 7.0 else "healthy"
    cpu_pressure = "high" if cpu_percent >= 80 else "elevated" if cpu_percent >= 65 else "normal"
    # The reported Family 6 / Model 158 Intel CPU is within the broad 6th–14th
    # generation Intel Core family supported by OpenVINO 2026 on Windows 11.
    # Keep this as a candidate only; the OpenVINO CPU self-test is authoritative.
    openvino_candidate = bool(intel and os_name == "nt" and (identity.get("family") in (None, 6))
                              and (identity.get("model") in (None, 158)))
    # Balanced/throughput capacity remains hardware-aware. Responsive mode below
    # retains a one-slot fallback but permits two/three independent node lanes
    # when measured RAM, physical cores, CPU and GPU headroom justify them.
    if available_gb < MIN_ANALYSIS_RAM_GB or cpu_percent >= 90:
        max_ai_jobs = 0
        concurrency_reason = "resource_guard"
    elif (total_gb >= 24 and available_gb >= 12.5 and physical >= 8
          and logical >= 12 and cpu_percent < 65):
        max_ai_jobs = 3
        concurrency_reason = "high_headroom"
    # A mid-range 16 GB CPU-only workstation can admit three independent
    # node/project lanes when the machine is genuinely idle. Requiring >=5.5
    # GiB available RAM and <30% CPU at admission prevents the old fixed
    # two-worker ceiling from serializing three unrelated projects, while the
    # live resource gate withdraws new admissions as headroom falls.
    elif (total_gb >= 12 and available_gb >= 5.5 and physical >= 4
          and logical >= 6 and cpu_percent < 30):
        max_ai_jobs = 3
        concurrency_reason = "balanced_three_lane_low_cpu"
    elif (total_gb >= 12 and available_gb >= 5.5 and physical >= 4
          and logical >= 6 and cpu_percent < 82):
        max_ai_jobs = 2
        concurrency_reason = "balanced_headroom"
    else:
        max_ai_jobs = 1
        concurrency_reason = "conservative_single_worker"

    performance_profile = str(os.environ.get("DVP_PERFORMANCE_PROFILE", "balanced") or "balanced").strip().casefold()
    if performance_profile not in {"balanced", "throughput", "responsive"}:
        performance_profile = "responsive"
    if performance_profile == "responsive":
        # The scheduler may run at most three videos, each on a distinct project
        # and canonical node. The responsive governor only opens three lanes when
        # RAM, physical cores and CPU are well below saturation.
        if is_cpu_only:
            if (total_gb >= 48 and available_gb >= 24.0 and physical >= 16
                    and logical >= 24 and cpu_percent < 20):
                max_ai_jobs = 3
                concurrency_reason = "responsive_high_headroom_cpu_three_slots"
            elif (total_gb >= 24 and available_gb >= 10.0 and physical >= 8
                    and logical >= 12 and cpu_percent < 35):
                max_ai_jobs = 2
                concurrency_reason = "responsive_high_headroom_cpu_two_slots"
            elif (12 <= total_gb <= 20 and physical >= 4 and logical >= 6
                    and available_gb >= 4.5 and cpu_percent < 70):
                max_ai_jobs = 3
                concurrency_reason = "responsive_compact_three_slots_bounded_memory"
            elif (total_gb >= 12 and physical >= 4 and logical >= 6
                    and available_gb >= 3.2 and cpu_percent < 78):
                max_ai_jobs = 2
                concurrency_reason = "responsive_compact_two_slots_bounded_memory"
            else:
                max_ai_jobs = 1
                concurrency_reason = "responsive_cpu_single_heavy_slot"
        else:
            gpu_free_mb = gpu.get("free_memory_mb")
            gpu_util = gpu.get("utilization_percent")
            if (total_gb >= 48 and available_gb >= 20.0 and physical >= 12
                    and logical >= 16 and cpu_percent < 25
                    and gpu_free_mb is not None and float(gpu_free_mb) >= 12288
                    and (gpu_util is None or float(gpu_util or 0) < 40)):
                max_ai_jobs = 3
                concurrency_reason = "responsive_high_headroom_gpu_three_slots"
            elif (total_gb >= 24 and available_gb >= 12.0 and cpu_percent < 40
                    and gpu_free_mb is not None and float(gpu_free_mb) >= 6144
                    and (gpu_util is None or float(gpu_util or 0) < 70)):
                max_ai_jobs = 2
                concurrency_reason = "responsive_gpu_high_headroom_two_slots"
            else:
                max_ai_jobs = 1
                concurrency_reason = "responsive_gpu_single_heavy_slot"

    # Never let a responsive fallback override the emergency resource guard.
    if available_gb < max(MIN_ANALYSIS_RAM_GB, 2.2 if performance_profile == "responsive" else MIN_ANALYSIS_RAM_GB) or cpu_percent >= (82 if performance_profile == "responsive" else 90):
        max_ai_jobs = 0
        concurrency_reason = "resource_guard"

    # Leave CPU capacity for Windows, the browser, and other services. The
    # per-worker thread budget is refined again by the Trimmer dispatcher.
    threads = max(1, min(4, physical - 1)) if physical > 1 else 1
    if is_cpu_only and total_gb <= 20:
        # Three videos share CPU inference on the compact 16 GB profile. One
        # inference thread per video avoids oversubscribing a 4C/8T host.
        # High-memory CPU hosts retain a wider per-worker thread budget.
        threads = 1
    elif cpu_percent >= 70 or available_gb < 7.5:
        threads = min(2, threads)
    if performance_profile == "responsive":
        threads = max(1, min(2, threads))
        if cpu_percent >= 65 or available_gb < 6.0:
            threads = 1
    cpu_hot = cpu_percent >= 75
    profile_models = _manifest_profile_models(profile_id)
    requested_detector = str(os.environ.get("DVP_PRODUCTION_DETECTOR") or
                             profile_models.get("production_detector") or "libre_rtdetrv4_s_coco").strip().casefold()
    if requested_detector not in {"opencv_zoo_yolox_s", "libre_rtdetrv4_s_coco"}:
        requested_detector = str(profile_models.get("production_detector") or "libre_rtdetrv4_s_coco").strip().casefold()
    if requested_detector not in {"opencv_zoo_yolox_s", "libre_rtdetrv4_s_coco"}:
        requested_detector = "libre_rtdetrv4_s_coco"
    recommendations = {
        "production_detector": requested_detector,
        "detector_confidence_threshold": 0.25,
        "preferred_detection_runtime": str(profile_models.get("preferred_cpu_backend") or "onnxruntime_cpu"),
        "detector_fallback_order": (["libre_rtdetrv4_s_coco"] if requested_detector == "opencv_zoo_yolox_s"
                                    else ["opencv_zoo_yolox_s"]),
        "inference_batch_size": 1,
        "cpu_inference_threads": threads,
        "max_cpu_workers": 1 if (is_cpu_only or performance_profile == "responsive") else 2,
        "max_ai_jobs": max_ai_jobs,
        "max_trimmer_concurrency": max_ai_jobs,
        "max_gpu_jobs": (0 if not gpu.get("available") or available_gb < 2.8
                         or (gpu.get("free_memory_mb") is not None and float(gpu.get("free_memory_mb") or 0) < 2048)
                         or (gpu.get("utilization_percent") is not None and float(gpu.get("utilization_percent") or 0) >= 95)
                         else 1),
        "trimmer_concurrency_reason": concurrency_reason,
        "gpu_admission_reason": ("gpu_unavailable" if not gpu.get("available") else
                                  "system_ram_guard" if available_gb < 2.8 else
                                  "gpu_vram_guard" if gpu.get("free_memory_mb") is not None and float(gpu.get("free_memory_mb") or 0) < 2048 else
                                  "gpu_utilization_guard" if gpu.get("utilization_percent") is not None and float(gpu.get("utilization_percent") or 0) >= 95 else
                                  "single_gpu_slot"),
        "max_io_workers": 1 if performance_profile == "responsive" or available_gb < 6 or cpu_percent >= 75 else 2,
        "max_training_workers": (1 if available_gb >= 8 and cpu_percent < 35
                                 and os.environ.get("DVP_ENABLE_BACKGROUND_TRAINING", "0") == "1" else 0),
        # Role-specific advisory budgets. These are intentionally separate:
        # an AI inference cap must not implicitly disable a lightweight preview
        # or a bounded FFmpeg export. Admission still validates live headroom.
        "resource_budgets": {
            "trimmer_analysis": max_ai_jobs,
            "ai_inference": max_ai_jobs,
            "ffmpeg_export": (1 if performance_profile == "responsive" or available_gb < 6 or cpu_percent >= 80 else
                              2 if available_gb < 10 or cpu_percent >= 60 else 3),
            "preview_proxy": (1 if available_gb >= (2.8 if performance_profile == "responsive" else 1.2) and cpu_percent < (85 if performance_profile == "responsive" else 97) else 0),
            "background_io": (1 if performance_profile == "responsive" or available_gb < 6 or cpu_percent >= 75 else 2),
            "maintenance_provisioning": (1 if available_gb >= 3.5 and cpu_percent < 75 else 0),
        },
        "max_background_installers": 1 if available_gb >= 3.5 and cpu_percent < 75 else 0,
        "max_active_neural_models": 1 if is_cpu_only else 2,
        "max_concurrent_downloads": 1 if is_cpu_only or performance_profile == "responsive" else 2,
        "background_install_cpu_below_percent": 88,
        "heavy_model_load_min_available_ram_gb": 5.5,
        "heavy_model_load_cpu_below_percent": 75,
        "frame_sampling_fps": 2.0,
        "detector_sampling_fps": 1.0,
        "feature_width": 512,
        "tile_size": 800,
        "max_tiles_per_frame": 24,
        "max_frame_cache_mb": 64 if available_gb < 6 else (128 if available_gb < 12 else 256),
        "training_default": "explicit_opt_in_only" if performance_profile == "responsive" else ("deferred_until_idle" if is_cpu_only else "background_after_core_ready"),
        "training_idle_cpu_below_percent": 35 if performance_profile == "responsive" else 45,
        "training_min_available_ram_gb": 10.0 if performance_profile == "responsive" else 8.0,
        "performance_profile": performance_profile,
        "openvino_cpu_candidate": openvino_candidate,
        "preferred_detection_runtime": str(profile_models.get("preferred_cpu_backend") or "opencv_dnn_cpu_reference").replace("_", "-"),
    }
    state = {
        "ram_headroom": ram_headroom,
        "cpu_pressure": cpu_pressure,
        "cpu_busy": cpu_percent >= 75,
        "background_installation_allowed": available_gb >= 3.5 and cpu_percent < 75,
        "heavy_model_installation_allowed": available_gb >= 5.5 and cpu_percent < 75,
        "training_allowed": (available_gb >= (10.0 if performance_profile == "responsive" else 8.0)
                             and cpu_percent < (35 if performance_profile == "responsive" else 45)
                             and (performance_profile != "responsive" or os.environ.get("DVP_ENABLE_BACKGROUND_TRAINING", "0") == "1")),
        "performance_profile": performance_profile,
        "trimmer_concurrency": max_ai_jobs,
        "trimmer_concurrency_reason": concurrency_reason,
        "gpu_admission_reason": recommendations["gpu_admission_reason"],
    }
    return profile_id, profile_label, {"recommendations": recommendations, "state": state}


def _fallback_host_metrics() -> tuple[dict[str, Any], dict[str, Any]]:
    """Collect useful RAM/CPU telemetry with the Python standard library only.

    The optional AI Manager deliberately runs from an isolated system Python,
    not backend-venv. psutil is therefore not guaranteed to exist there. A zero
    RAM reading must never be fabricated merely because that optional wheel is
    absent; use Windows GlobalMemoryStatusEx/GetSystemTimes or sysconf instead.
    """
    logical = max(1, int(os.cpu_count() or 1))
    cpu: dict[str, Any] = {"logical": logical, "physical": None, "percent": None,
                           "telemetry_source": "stdlib_fallback"}
    memory: dict[str, Any] = {"total_bytes": None, "available_bytes": None, "percent": None,
                              "telemetry_source": "stdlib_fallback"}

    if os.name == "nt":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                memory.update({"total_bytes": int(status.ullTotalPhys),
                               "available_bytes": int(status.ullAvailPhys),
                               "percent": float(status.dwMemoryLoad),
                               "telemetry_source": "windows_GlobalMemoryStatusEx"})
        except Exception:
            pass

        try:
            class FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

            def sample_system_times():
                idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
                okay = ctypes.windll.kernel32.GetSystemTimes(
                    ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
                if not okay:
                    return None
                def ticks(value):
                    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)
                return ticks(idle), ticks(kernel), ticks(user)

            first = sample_system_times()
            if first is not None:
                time.sleep(0.12)
                second = sample_system_times()
                if second is not None:
                    idle_delta = max(0, second[0] - first[0])
                    total_delta = max(0, (second[1] - first[1]) + (second[2] - first[2]))
                    if total_delta > 0:
                        cpu["percent"] = round(max(0.0, min(100.0,
                            100.0 * (1.0 - idle_delta / total_delta))), 1)
                        cpu["telemetry_source"] = "windows_GetSystemTimes"
        except Exception:
            pass

    if memory.get("total_bytes") is None:
        try:
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            total_pages = int(os.sysconf("SC_PHYS_PAGES"))
            available_pages = int(os.sysconf("SC_AVPHYS_PAGES"))
            if page_size > 0 and total_pages > 0:
                total = page_size * total_pages
                available = max(0, page_size * available_pages)
                memory.update({"total_bytes": total, "available_bytes": min(total, available),
                               "percent": round(100.0 * (1.0 - min(total, available) / total), 1),
                               "telemetry_source": "os_sysconf"})
        except (AttributeError, OSError, ValueError, TypeError):
            pass

    return cpu, memory


def _resource_snapshot_locked(*, force: bool = False) -> dict:
    """Return a cheap, cached resource snapshot and a hardware-specific policy."""
    global _SNAPSHOT_CACHE, _SNAPSHOT_CACHE_AT
    now = time.monotonic()
    if not force and _SNAPSHOT_CACHE is not None and now - _SNAPSHOT_CACHE_AT < _SNAPSHOT_TTL_SECONDS:
        return _SNAPSHOT_CACHE

    try:
        import psutil
        vm = psutil.virtual_memory()
        cpu = {
            "logical": psutil.cpu_count(logical=True),
            "physical": psutil.cpu_count(logical=False),
            "percent": psutil.cpu_percent(interval=0.05),
        }
        memory = {"total_bytes": vm.total, "available_bytes": vm.available, "percent": vm.percent}
    except Exception:
        # The independent AI Manager may have no psutil installed. Recover host
        # telemetry with OS APIs rather than reporting 0 GiB and blocking every
        # model installation in the isolated control-plane interpreter.
        cpu, memory = _fallback_host_metrics()
    cpu["identity"] = _cpu_identity()

    try:
        from ..config import paths
        data_path = paths.data
        disk = shutil.disk_usage(data_path if data_path.exists() else data_path.parent)
        storage = {"total_bytes": disk.total, "free_bytes": disk.free,
                   "used_percent": round((disk.used / max(1, disk.total)) * 100, 2), "path": str(data_path)}
    except Exception:
        # Storage telemetry is advisory; a platform probe must never abort jobs.
        storage = {"total_bytes": None, "free_bytes": None, "used_percent": None, "path": None}

    gpu = _gpu_snapshot()
    profile_id, profile_label, policy = _classify_profile(cpu, memory, gpu, os.name)
    total_gb = (memory.get("total_bytes") or 0) / 1024**3
    available_gb = (memory.get("available_bytes") or 0) / 1024**3
    cpu_percent = float(cpu.get("percent")) if cpu.get("percent") is not None else 80.0
    resource_tier = "constrained" if available_gb < 3 else "cpu_balanced" if not gpu["available"] and total_gb <= 20 else "balanced" if available_gb < 12 else "high"
    result = {
        "platform": platform.platform(), "os_name": os.name, "python": platform.python_version(),
        "cpu": cpu, "memory": memory, "gpu": gpu, "storage": storage,
        "resource_tier": resource_tier,
        "performance_profile": str((policy.get("recommendations") or {}).get("performance_profile") or "balanced"),
        "hardware_profile": {"id": profile_id, "label": profile_label, "cpu_only": not gpu["available"]},
        "resource_state": policy["state"],
        "recommendations": policy["recommendations"],
        "summary": {
            "cpu_cores": cpu.get("logical") or cpu.get("physical"),
            "cpu_logical_cores": cpu.get("logical"),
            "cpu_physical_cores": cpu.get("physical") or max(1, int(cpu.get("logical") or 1) // 2),
            "total_ram_gb": round(total_gb, 1),
            "available_ram_gb": round(available_gb, 1),
            "cpu_load_percent": round(cpu_percent, 1),
            "gpu_acceleration": bool(gpu["available"]),
        },
    }
    _SNAPSHOT_CACHE = result
    _SNAPSHOT_CACHE_AT = now
    return result


def resource_snapshot(*, force: bool = False) -> dict:
    """Return one shared telemetry snapshot; concurrent callers share the same probe."""
    with _SNAPSHOT_LOCK:
        return _resource_snapshot_locked(force=force)


def apply_runtime_limits() -> dict[str, Any]:
    """Apply CPU caps inside the current process without importing Torch."""
    snapshot = resource_snapshot(force=True)
    threads = int(snapshot.get("recommendations", {}).get("cpu_inference_threads", 2))
    for name, value in {
        "OMP_NUM_THREADS": str(threads), "MKL_NUM_THREADS": str(threads),
        "OPENBLAS_NUM_THREADS": str(max(1, min(2, threads))),
        "NUMEXPR_NUM_THREADS": str(max(1, min(2, threads))),
        "OMP_WAIT_POLICY": "PASSIVE", "KMP_BLOCKTIME": "0",
        "DVP_CPU_INFERENCE_THREADS": str(threads),
        "DVP_CPU_MAX_CONCURRENT_AI_JOBS": str(snapshot["recommendations"]["max_ai_jobs"]),
    }.items():
        os.environ[name] = value
    try:
        import cv2
        cv2.setNumThreads(threads)
    except Exception:
        pass
    return snapshot
