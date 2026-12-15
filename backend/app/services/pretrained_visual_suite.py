"""Runtime MobileNetV3 pretrained untuk alur analisis/editing.

MobileNetV3-Small ImageNet-1K berjalan sebagai classifier + visual encoder.
PyTorch/TorchVision CPU wheels hanya dipasang setelah permintaan operator atau
training yang diminta, dengan admission RAM/disk/CPU; bukan dependency startup.
Wheels berada di lokasi cache pendek, terpisah dari virtualenv proyek. Selama
provisioning, analisis tetap menggunakan detector ONNX utama + OpenCV.
Tidak ada head CNN-GRU/LSTM acak yang dipakai sebagai classifier drone.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from ..core.config import ROOT_DIR, paths
from ..core.storage_layout import resolve_storage_layout
from ..core.logging_setup import get_logger

log = get_logger("pretrained_visual")
_LOCK = threading.RLock()
_INSTALL_LOCK = threading.RLock()
_MODEL = None
_DEVICE = None
_CATEGORIES: list[str] = []
_LOAD_ERROR = None
_LAST_FAILURE = 0.0
_INSTALL_STATE = "not_started"
_INSTALL_ERROR: str | None = None
_INSTALL_STARTED_AT: float | None = None
_INSTALL_FINISHED_AT: float | None = None
_INSTALL_THREAD: threading.Thread | None = None


_RUNTIME_DIAGNOSTICS_CACHE: dict | None = None
_RUNTIME_DIAGNOSTICS_CACHE_AT = 0.0
_RUNTIME_DIAGNOSTICS_LOCK = threading.Lock()
_RUNTIME_PROBE_LOCK = threading.Lock()
_RUNTIME_PROBE_THREAD_LOCK = threading.Lock()
_RUNTIME_PROBE_THREAD: threading.Thread | None = None
_TORCH_IMPORT_LOCK = threading.Lock()
_TORCH_IMPORT_ATTEMPTED = False
_TORCH_IMPORT_ERROR: str | None = None
_TORCH_MODULES: tuple[object, object] | None = None
TORCH_CPU_VERSION = "2.14.1"
TORCHVISION_CPU_VERSION = "0.29.1"


def _torch_site_dir() -> Path:
    """Short external target for CPU wheels; avoids Windows MAX_PATH in project venvs."""
    path = resolve_storage_layout().torch_site
    os.environ["DVP_TORCH_SITE"] = str(path)
    return path


def _torch_cache_dir() -> Path:
    configured = os.environ.get("TORCH_HOME")
    path = Path(configured).expanduser() if configured else resolve_storage_layout().ai_cache / "torch"
    os.environ["TORCH_HOME"] = str(path)
    return path


def _prepare_torch_import_path() -> None:
    site = _torch_site_dir()
    if site.is_dir() and str(site) not in sys.path:
        sys.path.insert(0, str(site))
    _torch_cache_dir().mkdir(parents=True, exist_ok=True)



def _import_torch_runtime():
    """Import Torch/TorchVision only after a clean-process runtime probe succeeds."""
    global _TORCH_IMPORT_ATTEMPTED, _TORCH_IMPORT_ERROR, _TORCH_MODULES
    with _TORCH_IMPORT_LOCK:
        if _TORCH_MODULES is not None:
            return _TORCH_MODULES
        if _TORCH_IMPORT_ATTEMPTED:
            raise RuntimeError(
                "Import PyTorch/TorchVision sebelumnya gagal pada proses backend ini; "
                "restart backend setelah memperbaiki runtime. " + (_TORCH_IMPORT_ERROR or "")
            )
        _TORCH_IMPORT_ATTEMPTED = True
        try:
            _prepare_torch_import_path()
            import torch
            import torchvision
            _TORCH_MODULES = (torch, torchvision)
            return _TORCH_MODULES
        except Exception as exc:
            _TORCH_IMPORT_ERROR = f"{type(exc).__name__}: {str(exc)[:700]}"
            raise RuntimeError(
                "Import pertama PyTorch/TorchVision gagal; fallback YOLOX-S/OpenCV tetap aktif. "
                + _TORCH_IMPORT_ERROR
            ) from exc



def _probe_script() -> Path:
    return ROOT_DIR / "scripts" / "ops" / "torch_runtime_probe.py"



def _runtime_diagnostics_unlocked(*, force: bool = False, self_test: bool = False,
                                   site_path: Path | None = None) -> dict:
    """Probe Torch in a fresh process, optionally against a staged short-path wheel directory."""
    global _RUNTIME_DIAGNOSTICS_CACHE, _RUNTIME_DIAGNOSTICS_CACHE_AT
    if site_path is None and not self_test and not force and _RUNTIME_DIAGNOSTICS_CACHE is not None and time.time() - _RUNTIME_DIAGNOSTICS_CACHE_AT < 120:
        return dict(_RUNTIME_DIAGNOSTICS_CACHE)
    if site_path is None and not self_test and not force:
        from ..core.uaip.resources import resource_snapshot
        if resource_snapshot()['summary']['available_ram_gb']<2.8:
            if _RUNTIME_DIAGNOSTICS_CACHE is not None:
                return {**_RUNTIME_DIAGNOSTICS_CACHE,'probe_deferred_resource':True}
            return {'ok':False,'error':'Pemeriksaan Torch ditunda: RAM kritis','probe_deferred_resource':True}
    script = _probe_script()
    if not script.is_file():
        details = {"torch": None, "torchvision": None, "ok": False, "error": f"Probe script tidak ditemukan: {script}",
                   "cuda_available": False, "cuda_version": None, "weight_cache_present": False, "device": None,
                   "cuda_device_name": None, "cuda_memory_free_bytes": None, "cuda_memory_total_bytes": None}
    else:
        command = [sys.executable, str(script)] + (["--self-test"] if self_test else [])
        env = os.environ.copy()
        env["DVP_TORCH_SITE"] = str(site_path or _torch_site_dir())
        env["TORCH_HOME"] = str(_torch_cache_dir())
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=1200 if self_test else 20,
                                    cwd=str(ROOT_DIR), check=False, env=env)
            payload = None
            for line in reversed((result.stdout or "").splitlines()):
                try:
                    candidate = json.loads(line)
                    if isinstance(candidate, dict) and "ok" in candidate:
                        payload = candidate
                        break
                except ValueError:
                    continue
            if payload is None:
                detail = (result.stderr or result.stdout or "Probe tidak menghasilkan status JSON")[-1200:]
                payload = {"ok": False, "error": detail, "torch_version": None, "torchvision_version": None,
                           "cuda_available": False, "cuda_version": None, "device": None, "weight_cache_present": False,
                           "cuda_device_name": None, "cuda_memory_free_bytes": None, "cuda_memory_total_bytes": None}
            details = {
                "torch": payload.get("torch_version"), "torchvision": payload.get("torchvision_version"),
                "ok": bool(payload.get("ok")) and (not self_test or payload.get("self_test") == "passed"),
                "error": payload.get("error"), "cuda_available": bool(payload.get("cuda_available")),
                "cuda_version": payload.get("cuda_version"), "device": payload.get("device"),
                "cuda_device_name": payload.get("cuda_device_name"),
                "cuda_memory_free_bytes": payload.get("cuda_memory_free_bytes"),
                "cuda_memory_total_bytes": payload.get("cuda_memory_total_bytes"),
                "weight_cache_present": bool(payload.get("weight_cache_present")),
                "self_test": payload.get("self_test", "not_requested"), "return_code": result.returncode,
            }
        except (OSError, subprocess.SubprocessError) as exc:
            details = {"torch": None, "torchvision": None, "ok": False,
                       "error": f"Isolated runtime probe gagal: {type(exc).__name__}: {exc}",
                       "cuda_available": False, "cuda_version": None, "device": None, "weight_cache_present": False,
                       "cuda_device_name": None, "cuda_memory_free_bytes": None, "cuda_memory_total_bytes": None}
    if site_path is None and not self_test:
        with _RUNTIME_DIAGNOSTICS_LOCK:
            _RUNTIME_DIAGNOSTICS_CACHE = dict(details)
            _RUNTIME_DIAGNOSTICS_CACHE_AT = time.time()
    return details


def _runtime_diagnostics(*, force: bool = False, self_test: bool = False,
                         site_path: Path | None = None) -> dict:
    """Single-flight wrapper: concurrent API pages share one isolated Torch probe."""
    with _RUNTIME_PROBE_LOCK:
        return _runtime_diagnostics_unlocked(force=force, self_test=self_test, site_path=site_path)


def _schedule_runtime_diagnostics() -> None:
    global _RUNTIME_PROBE_THREAD
    with _RUNTIME_PROBE_THREAD_LOCK:
        if _RUNTIME_PROBE_THREAD is not None and _RUNTIME_PROBE_THREAD.is_alive():
            return
        def run_probe():
            try:
                _runtime_diagnostics()
            except Exception as exc:
                log.debug("Background Torch status probe failed: %s", exc)
        _RUNTIME_PROBE_THREAD = threading.Thread(target=run_probe, name="uaip-torch-status-probe", daemon=True)
        _RUNTIME_PROBE_THREAD.start()


def runtime_diagnostics_snapshot(*, quick: bool = False) -> dict:
    """Return cached Torch health immediately; quick API callers never wait for imports."""
    if not quick:
        return _runtime_diagnostics()
    with _RUNTIME_DIAGNOSTICS_LOCK:
        if _RUNTIME_DIAGNOSTICS_CACHE is not None and time.time() - _RUNTIME_DIAGNOSTICS_CACHE_AT < 120:
            return dict(_RUNTIME_DIAGNOSTICS_CACHE)
    _schedule_runtime_diagnostics()
    return {"ok": False, "probe_pending": True, "error": "Runtime probe berjalan di background; baseline ONNX/OpenCV tetap aktif.",
            "torch": None, "torchvision": None, "cuda_available": False, "device": None,
            "weight_cache_present": _weight_cache_present()}


def _packages_available() -> bool:
    """Return True only after a fresh process imports the required APIs."""
    return bool(_runtime_diagnostics().get("ok"))


def _weight_cache_present() -> bool:
    """Locate Torch Hub cache without importing torch in this process."""
    candidates: list[Path] = []
    torch_home = os.environ.get("TORCH_HOME")
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if torch_home:
        candidates.append(Path(torch_home) / "hub" / "checkpoints")
    else:
        candidates.append(_torch_cache_dir() / "hub" / "checkpoints")
    if xdg_cache:
        candidates.append(Path(xdg_cache) / "torch" / "hub" / "checkpoints")
    candidates.append(Path.home() / ".cache" / "torch" / "hub" / "checkpoints")
    return any(directory.is_dir() and any(directory.glob("mobilenet_v3_small-*.pth")) for directory in candidates)



def _install_runtime(index_name: str = "cpu", *, no_cache: bool = False, allow_upgrade: bool = False) -> None:
    """Install official CPU Torch/TorchVision wheels into a short external staging path.

    The previous installation error came from a 260-character path under
    backend\\.venv\\Lib\\site-packages\\torch\\include. --target relocates those
    long headers to DVP_HOME\ai\torch instead.
    """
    if sys.version_info < (3, 11):
        raise RuntimeError("Runtime Torch/TorchVision untuk aplikasi ini memerlukan Python 3.11 atau lebih baru.")
    if sys.maxsize <= 2**32:
        raise RuntimeError("PyTorch Windows memerlukan Python 64-bit. Instal Python 3.11+ x64, lalu jalankan start.bat kembali.")
    pip_check = subprocess.run([sys.executable, "-m", "pip", "--version"],
                               capture_output=True, text=True, timeout=30, check=False)
    if pip_check.returncode != 0:
        ensure = subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"],
                                capture_output=True, text=True, timeout=180, check=False)
        if ensure.returncode != 0:
            raise RuntimeError("pip tidak tersedia dan ensurepip gagal: " + (ensure.stderr or ensure.stdout or "")[-500:])
        pip_check = subprocess.run([sys.executable, "-m", "pip", "--version"],
                                   capture_output=True, text=True, timeout=30, check=False)
        if pip_check.returncode != 0:
            raise RuntimeError("pip tetap tidak dapat dijalankan setelah ensurepip: " +
                               (pip_check.stderr or pip_check.stdout or "")[-500:])
    target = _torch_site_dir()
    stage = target.with_name(target.name + "-staging")
    backup = target.with_name(target.name + "-previous")
    target.parent.mkdir(parents=True, exist_ok=True)
    for stale in (stage, backup):
        if stale.exists():
            shutil.rmtree(stale, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    # PyTorch wheels are public, free CPU binaries; no account or API token is
    # required. Let pip resolve the wheel metadata and all declared dependencies.
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        free_bytes = shutil.disk_usage(target.parent).free
        if free_bytes < 4 * 1024**3:
            raise RuntimeError(
                "Ruang kosong pada drive cache Torch kurang dari 4 GB. "
                f"Tersedia {free_bytes / 1024**3:.1f} GB di {target.parent}. "
                "Kosongkan ruang lalu tekan Retry."
            )
    except OSError:
        pass
    command = [sys.executable, "-m", "pip", "install",
               "--disable-pip-version-check", "--no-input", "--no-warn-script-location",
               "--retries", "8", "--timeout", "60", "--only-binary=:all:",
               "--target", str(stage),
               "--index-url", "https://download.pytorch.org/whl/cpu"]
    if no_cache:
        command.append("--no-cache-dir")
    command.extend([f"torch=={TORCH_CPU_VERSION}", f"torchvision=={TORCHVISION_CPU_VERSION}"])
    log_dir = target.parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"torch-install-{time.strftime('%Y%m%d-%H%M%S')}.log"
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=2400, check=False,
                                creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                               | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)))
    except subprocess.TimeoutExpired as exc:
        shutil.rmtree(stage, ignore_errors=True)
        stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        log_path.write_text(stdout + "\n" + stderr, encoding="utf-8", errors="replace")
        raise RuntimeError(f"Pemasangan PyTorch/TorchVision melewati batas 40 menit. Log: {log_path}") from exc
    pip_output = (result.stdout or "") + "\n" + (result.stderr or "")
    log_path.write_text(pip_output, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        shutil.rmtree(stage, ignore_errors=True)
        detail = pip_output[-3000:] or "pip gagal tanpa pesan"
        raise RuntimeError(
            f"Pemasangan PyTorch/TorchVision CPU gagal (kode {result.returncode}). "
            f"Target pendek: {stage} ({len(str(stage))} karakter). Log lengkap: {log_path}. "
            f"Rincian: {detail}"
        )
    diagnostics = _runtime_diagnostics(force=True, self_test=True, site_path=stage)
    if not diagnostics.get("ok"):
        shutil.rmtree(stage, ignore_errors=True)
        raise RuntimeError("Wheel CPU selesai diunduh tetapi self-test proses terpisah gagal: "
                           + str(diagnostics.get("error") or "hasil tensor tidak valid"))
    moved_old = False
    try:
        if target.exists():
            os.replace(target, backup)
            moved_old = True
        os.replace(stage, target)
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    except Exception:
        if target.exists() and moved_old:
            shutil.rmtree(target, ignore_errors=True)
        if backup.exists() and not target.exists():
            os.replace(backup, target)
        raise
    with _RUNTIME_DIAGNOSTICS_LOCK:
        global _RUNTIME_DIAGNOSTICS_CACHE, _RUNTIME_DIAGNOSTICS_CACHE_AT
        _RUNTIME_DIAGNOSTICS_CACHE = None
        _RUNTIME_DIAGNOSTICS_CACHE_AT = 0.0
    final = _runtime_diagnostics(force=True, self_test=True)
    if not final.get("ok"):
        raise RuntimeError("Runtime CPU sudah dipindah tetapi verifikasi akhir gagal: " + str(final.get("error") or "unknown"))



def _nvidia_smi_output() -> str:
    """Read NVIDIA driver capability without requiring an installed CUDA toolkit."""
    candidates = [shutil.which("nvidia-smi")]
    if os.name == "nt":
        candidates.extend([
            str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) /
                "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"),
            str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"),
        ])
    for executable in candidates:
        if not executable or not Path(executable).is_file():
            continue
        try:
            result = subprocess.run([executable], capture_output=True, text=True,
                                    timeout=8, check=False)
            if result.returncode == 0 and result.stdout:
                return result.stdout[:12000]
        except (OSError, subprocess.SubprocessError):
            continue
    return ""


def _cuda_channel_candidates() -> list[str]:
    """Return up to two official CUDA wheel channels compatible with the driver."""
    existing_channel = None
    runtime = _runtime_diagnostics()
    cuda_version = runtime.get("cuda_version")
    if cuda_version:
        major_minor = str(cuda_version).split(".")[:2]
        existing_channel = f"cu{major_minor[0]}{major_minor[1]}"
    output = _nvidia_smi_output()
    match = re.search(r"CUDA Version:\s*(\d+)\.(\d+)", output, flags=re.IGNORECASE)
    if not match:
        return [existing_channel] if existing_channel else []
    driver_version = (int(match.group(1)), int(match.group(2)))
    # Official PyTorch wheel channels, newest first. Channels are attempted only
    # when nvidia-smi reports a driver supporting that CUDA runtime.
    # Keep this list aligned with the current official wheel channels. The
    # newest release currently publishes cu132, cu130 and cu126; guessing
    # cu134/cu128/etc. repeatedly caused avoidable install failures.
    supported = [
        ((13, 2), "cu132"), ((13, 0), "cu130"), ((12, 6), "cu126"),
    ]
    compatible = [channel for required, channel in supported if driver_version >= required]
    # One preferred channel and one lower compatible fallback are sufficient.
    ordered = compatible[:2]
    if existing_channel and existing_channel in compatible and existing_channel not in ordered:
        ordered[-1:] = [existing_channel]
    return ordered[:2]


def _cuda_runtime_active() -> bool:
    diagnostics = _runtime_diagnostics()
    return bool(diagnostics.get("ok") and diagnostics.get("cuda_available"))



def _install_best_runtime(*, no_cache: bool = False) -> None:
    """Use one predictable, license-neutral CPU wheel path; avoid fragile CUDA guessing."""
    global _INSTALL_STATE, _INSTALL_ERROR
    with _INSTALL_LOCK:
        _INSTALL_STATE = "checking_runtime"
        _INSTALL_ERROR = None
    current = _runtime_diagnostics(force=True, self_test=False)
    if current.get("ok"):
        log.info("Torch/TorchVision runtime yang sudah tersedia lulus import probe (%s); tidak dipasang ulang.", current.get("torch"))
        return
    with _INSTALL_LOCK:
        _INSTALL_STATE = "installing_cpu_runtime"
    _install_runtime("cpu", no_cache=no_cache, allow_upgrade=False)
    final = _runtime_diagnostics(force=True, self_test=True)
    if not final.get("ok"):
        raise RuntimeError("CPU runtime belum lolos tensor self-test: " + str(final.get("error") or "unknown"))




def _bootstrap_worker() -> None:
    """Install/validate MobileNet runtime and weights with one transient retry."""
    global _INSTALL_STATE, _INSTALL_ERROR, _INSTALL_FINISHED_AT, _LOAD_ERROR, _LAST_FAILURE
    last_error = None
    for attempt in range(2):
        try:
            _install_best_runtime(no_cache=bool(attempt))
            with _INSTALL_LOCK:
                _INSTALL_STATE = "loading_weights"
                _INSTALL_ERROR = None
            _LOAD_ERROR = None
            _LAST_FAILURE = 0.0
            model, device, categories, error = _load_model(allow_install=False, force=True)
            if model is None:
                raise RuntimeError(error or "MobileNetV3 tidak lolos self-test setelah bootstrap.")
            with _INSTALL_LOCK:
                _INSTALL_STATE = "installed"
                _INSTALL_ERROR = None
                _INSTALL_FINISHED_AT = time.time()
            log.info("MobileNetV3 pretrained aktif (%s; %d kategori).", device, len(categories))
            return
        except Exception as exc:  # noqa: BLE001 — YOLOX-S/OpenCV remains operational
            last_error = exc
            log.warning("Pemasangan MobileNet/Torch percobaan %d/2 gagal: %s", attempt + 1, exc)
            if not attempt:
                time.sleep(5)
    with _INSTALL_LOCK:
        _INSTALL_STATE = "failed_fallback_active"
        _INSTALL_ERROR = str(last_error)[:1600]
        _INSTALL_FINISHED_AT = time.time()
    log.warning("MobileNetV3 belum siap; YOLOX-S/OpenCV fallback tetap aktif: %s", last_error)


def _optional_runtime_admission() -> tuple[bool, str | None]:
    """Protect the always-on detector pipeline from optional Torch provisioning."""
    try:
        from ..core.uaip.resources import resource_snapshot
        summary = resource_snapshot(force=True).get("summary") or {}
        free_ram = float(summary.get("available_ram_gb") or 0.0)
        cpu_load = float(summary.get("cpu_load_percent") or 100.0)
        free_disk = shutil.disk_usage(_torch_site_dir().parent).free / (1024 ** 3)
    except Exception as exc:
        return False, f"Telemetry resource tidak tersedia; provisioning Torch ditahan demi menjaga backend: {type(exc).__name__}: {exc}"
    if free_ram < 3.5:
        return False, f"RAM bebas {free_ram:.1f} GB; minimum 3,5 GB untuk provisioning Torch opsional."
    if cpu_load >= 75:
        return False, f"CPU sedang {cpu_load:.0f}%; provisioning Torch ditunda sampai di bawah 75%."
    if free_disk < 8.0:
        return False, f"Disk bebas {free_disk:.1f} GB; minimum 8 GB untuk Torch/MobileNet/S3D opsional."
    return True, None


def start_auto_install() -> dict:
    """Queue the public free CPU runtime only after an explicit request and resource admission."""
    global _INSTALL_THREAD, _INSTALL_STARTED_AT, _INSTALL_STATE, _INSTALL_ERROR
    with _INSTALL_LOCK:
        if _MODEL is not None:
            _INSTALL_STATE = "installed"
            return {"state": "installed", "message": "MobileNetV3 dan Torch/TorchVision siap."}
        if _INSTALL_THREAD is not None and _INSTALL_THREAD.is_alive():
            return {"state": _INSTALL_STATE, "message": "Pemasangan MobileNet/Torch sedang berlangsung.", "error": _INSTALL_ERROR}
    admitted, reason = _optional_runtime_admission()
    if not admitted:
        with _INSTALL_LOCK:
            _INSTALL_STATE = "deferred_resource"
            _INSTALL_ERROR = reason
            _INSTALL_FINISHED_AT = time.time()
        return {"state": "deferred_resource", "message": reason, "error": reason}
    with _INSTALL_LOCK:
        # Recheck under the lock because another explicit request may have won
        # the resource-admission race while telemetry was being collected.
        if _MODEL is not None:
            _INSTALL_STATE = "installed"
            return {"state": "installed", "message": "MobileNetV3 dan Torch/TorchVision siap."}
        if _INSTALL_THREAD is not None and _INSTALL_THREAD.is_alive():
            return {"state": _INSTALL_STATE, "message": "Pemasangan MobileNet/Torch sedang berlangsung.", "error": _INSTALL_ERROR}
        _INSTALL_STATE = "queued"
        _INSTALL_ERROR = None
        _INSTALL_STARTED_AT = time.time()
        _INSTALL_THREAD = threading.Thread(target=_bootstrap_worker, name="pretrained-visual-bootstrap", daemon=True)
        _INSTALL_THREAD.start()
        return {"state": "queued", "message": "Runtime CPU Torch/TorchVision dan bobot MobileNetV3 sedang disiapkan sesuai permintaan operator; YOLOX-S/OpenCV tetap aktif."}


def retry_auto_install() -> dict:
    """Retry the free CPU model setup after a network/runtime failure."""
    global _INSTALL_ERROR, _LAST_FAILURE
    _INSTALL_ERROR = None
    _LAST_FAILURE = 0.0
    return start_auto_install()


def _load_model(*, allow_install: bool = True, force: bool = False):
    """Load the official MobileNetV3-Small ImageNet weights after isolated probe."""
    global _MODEL, _DEVICE, _CATEGORIES, _LOAD_ERROR, _LAST_FAILURE
    with _LOCK:
        if _MODEL is not None:
            return _MODEL, _DEVICE, list(_CATEGORIES), None
        if not allow_install and not force:
            from ..core.uaip.resources import resource_snapshot
            if resource_snapshot()['summary']['available_ram_gb']<3.5:
                return None,None,[],'Advisory MobileNet ditunda: RAM tersedia kurang dari 3.5 GiB.'
        if not allow_install and not force and not _weight_cache_present():
            return None,None,[], 'Checkpoint menunggu provisioning; produksi tidak mengunduh model.'
        if not force and _LOAD_ERROR and time.time() - _LAST_FAILURE < 60:
            return None, None, [], _LOAD_ERROR
        runtime = _runtime_diagnostics()
        if not runtime.get("ok"):
            _LOAD_ERROR = f"Runtime PyTorch/TorchVision belum siap: {runtime.get('error') or 'probe belum berhasil'}"
            _LAST_FAILURE = time.time()
            if allow_install:
                start_auto_install()
            return None, None, [], _LOAD_ERROR
        try:
            torch, torchvision = _import_torch_runtime()
            weights_enum = torchvision.models.MobileNet_V3_Small_Weights
            network_fn = torchvision.models.mobilenet_v3_small
            try:
                torch.set_num_threads(max(1, min(4, int(os.environ.get("DVP_CPU_INFERENCE_THREADS", "2") or 2))))
            except RuntimeError:
                pass
            try:
                torch.set_num_interop_threads(1)
            except RuntimeError:
                pass
            weights = weights_enum.DEFAULT
            if not force and not allow_install:
                from pathlib import Path
                checkpoint=Path(torch.hub.get_dir())/'checkpoints'/weights.url.rsplit('/',1)[-1]
                if not checkpoint.is_file(): return None,None,[],'Checkpoint menunggu provisioning.'
                network=network_fn(weights=None).eval()
                network.load_state_dict(torch.load(checkpoint,map_location='cpu',weights_only=True))
            else:
                network = network_fn(weights=weights).eval()
            categories = list(weights.meta.get("categories") or [])
            device = torch.device("cpu")
            network.to(device)
            dummy = torch.zeros((1, 3, 224, 224), dtype=torch.float32, device=device)
            with torch.inference_mode():
                feature_map = network.features(dummy)
                pooled = network.avgpool(feature_map).flatten(1)
                logits = network.classifier(pooled)
            if (pooled.ndim != 2 or pooled.shape[-1] < 128 or logits.ndim != 2 or logits.shape[-1] < 900
                    or not bool(torch.isfinite(pooled).all()) or not bool(torch.isfinite(logits).all())):
                raise RuntimeError("Self-test MobileNetV3 menghasilkan tensor tidak valid")
            _MODEL, _DEVICE, _CATEGORIES = network, device, categories
            _LOAD_ERROR = None
            return _MODEL, _DEVICE, list(_CATEGORIES), None
        except Exception as exc:
            _LOAD_ERROR = f"MobileNetV3 pretrained tidak aktif: {type(exc).__name__}: {str(exc)[:500]}"
            _LAST_FAILURE = time.time()
            log.warning(_LOAD_ERROR)
            if allow_install and not _packages_available():
                start_auto_install()
            return None, None, [], _LOAD_ERROR



def _move_backbone_to_cpu(torch_module=None) -> bool:
    """Downgrade a loaded CUDA backbone to CPU after real-footage inference fails."""
    global _DEVICE
    if _MODEL is None:
        return False
    try:
        if torch_module is None:
            torch_module, _ = _import_torch_runtime()
        cpu_device = torch_module.device("cpu")
        _MODEL.to(cpu_device)
        _DEVICE = cpu_device
        try:
            torch_module.cuda.empty_cache()
        except Exception:
            pass
        log.warning("MobileNetV3 dialihkan otomatis ke CPU setelah inferensi GPU gagal.")
        return True
    except Exception as exc:
        log.warning("Fallback MobileNetV3 ke CPU gagal: %s", exc)
        return False



def suite_status(*, quick: bool = False) -> dict:
    """Return runtime state; quick mode uses a cached/background probe for UI navigation."""
    runtime = runtime_diagnostics_snapshot(quick=quick)
    installed = bool(runtime.get("ok"))
    with _INSTALL_LOCK:
        state = _INSTALL_STATE
        install_error = _INSTALL_ERROR
        started_at = _INSTALL_STARTED_AT
        finished_at = _INSTALL_FINISHED_AT
    model_loaded = _MODEL is not None
    if model_loaded:
        state = "installed"
    elif installed and state in {"not_started", "queued", "checking_runtime"}:
        state = "runtime_ready_weights_pending"
    elif runtime.get("probe_pending") and state in {"not_started", "queued", "checking_runtime"}:
        state = "runtime_probe_pending"
    message = ("MobileNetV3-Small aktif pada CPU." if model_loaded else
               "Status runtime sedang diperiksa di background; inferensi produksi ONNX/OpenCV tetap tersedia." if runtime.get("probe_pending") else
               "Runtime Torch/TorchVision siap; bobot MobileNetV3 akan dimuat saat dibutuhkan." if installed else
               "Runtime Torch CPU sedang dipasang melalui provisioning/retry yang diminta operator; YOLOX-S/OpenCV tetap aktif." if state in {"queued", "checking_runtime", "installing_cpu_runtime", "loading_weights"} else
               ("Provisioning Torch ditunda karena RAM/disk/CPU belum memenuhi ambang: " + str(install_error or "resource admission")) if state == "deferred_resource" else
               "Runtime Torch/TorchVision belum siap; periksa log instalasi atau tekan Retry. YOLOX-S/OpenCV tetap aktif.")
    return {
        "state": state, "preferred_backbone": "MobileNetV3-Small/ImageNet-1K",
        "torch_version": runtime.get("torch"), "torchvision_version": runtime.get("torchvision"),
        "torch_installed": installed, "torchvision_installed": installed,
        "cuda_available": bool(runtime.get("cuda_available")), "device": runtime.get("device") or ("cpu" if installed else None),
        "model_available": model_loaded, "backbone_runtime": "cpu" if installed else "unavailable",
        "backbone_error": install_error or _LOAD_ERROR or runtime.get("error"),
        "auto_install": {"state": state, "attempts": 0, "error": install_error,
                          "started_at": started_at, "finished_at": finished_at,
                          "message": message},
        "torch_site": str(_torch_site_dir()), "torch_cache": str(_torch_cache_dir()),
        "fallback": "NanoDet-Plus ONNX + OpenCV DNN CPU", "message": message,
    }

def _prepare(frame_bgr: np.ndarray) -> np.ndarray:
    """Apply the official MobileNetV3 ImageNet resize-short-side/center-crop transform."""
    rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
    h, w = rgb.shape[:2]
    if h < 1 or w < 1:
        raise ValueError("Frame kosong untuk MobileNetV3.")
    scale = 256.0 / float(min(h, w))
    resized_w = max(224, int(round(w * scale)))
    resized_h = max(224, int(round(h * scale)))
    # TorchVision ImageNet metadata specifies bilinear resize before center crop.
    rgb = cv2.resize(rgb, (resized_w, resized_h), interpolation=cv2.INTER_LINEAR)
    left = max(0, (resized_w - 224) // 2)
    top = max(0, (resized_h - 224) // 2)
    rgb = rgb[top:top + 224, left:left + 224].astype(np.float32) / 255.0
    rgb = (rgb - np.asarray([0.485, 0.456, 0.406], np.float32)) / np.asarray([0.229, 0.224, 0.225], np.float32)
    return np.transpose(rgb, (2, 0, 1))


def _candidate_priority(candidate: dict) -> float:
    """Template-first score used before deciding which candidate frames MobileNet sees."""
    features = candidate.get("features") or {}
    detector = features.get("detector_scene_evidence") or {}
    detector_score = float(detector.get("score") or 0.0)
    coverage = float(detector.get("target_coverage") or 0.0)
    color = features.get("scene_color_evidence") or {}
    landscape = min(1.0, 1.25 * float(color.get("green_fraction") or 0.0)
                    + 0.78 * float(color.get("blue_fraction") or 0.0))
    quality = max(0.0, min(1.0, float(candidate.get("quality_score") or 0.0)))
    stability = max(0.0, min(1.0, float(candidate.get("stability_score") or 0.0)))
    relevance = max(0.0, min(1.0, float(candidate.get("relevance_score") or 0.0)))
    target_fit = features.get("target_scene_fit") or {}
    fit_score = float(target_fit.get("score") or features.get("area_match_score") or 0.0)
    scenic_penalty = 0.0
    if landscape >= 0.50 and detector_score < 0.30 and fit_score < 0.50:
        scenic_penalty = 0.34 * landscape
    elif landscape >= 0.50:
        scenic_penalty = 0.10 * landscape
    tiny_target_penalty = 0.08 if detector_score >= 0.30 and 0 < coverage < 0.0008 and landscape >= 0.58 else 0.0
    return (0.42 * detector_score + 0.22 * fit_score + 0.18 * quality
            + 0.10 * stability + 0.08 * relevance - scenic_penalty - tiny_target_penalty)


def _rank_candidate_windows(candidates: list[dict], max_candidates: int) -> list[dict]:
    """Round-robin point/direction coverage, then fill by target-first score."""
    limit = max(1, min(32, int(max_candidates)))
    # Include quality-rejected and wrong-area candidates too: this model is for
    # operator evidence/review, not for silently pruning difficult footage.
    valid = [c for c in candidates if isinstance(c, dict)
             and float(c.get("end", 0) or 0) > float(c.get("start", 0) or 0)]
    groups: dict[tuple[str, str], list[dict]] = {}
    for candidate in valid:
        key = (str(candidate.get("point_code") or "?"), str(candidate.get("direction") or "?"))
        groups.setdefault(key, []).append(candidate)
    for group in groups.values():
        group.sort(key=_candidate_priority, reverse=True)
    # First inspect one candidate from every point/direction, then the second-best, etc.
    ordered_keys = sorted(groups, key=lambda key: _candidate_priority(groups[key][0]), reverse=True)
    ranked: list[dict] = []
    depth = 0
    while len(ranked) < limit:
        added = False
        for key in ordered_keys:
            group = groups[key]
            if depth < len(group):
                ranked.append(group[depth])
                added = True
                if len(ranked) >= limit:
                    break
        if not added:
            break
        depth += 1
    return ranked



def analyze_candidates(video_path: str, candidates: list[dict], *, max_candidates: int = 12,
                       frames_per_candidate: int = 4, _cpu_retry: bool = False) -> dict:
    """Add generic pretrained visual embeddings and ImageNet scene labels as advisory evidence."""
    model, device, categories, error = _load_model(allow_install=False)
    if model is None:
        return {"available": False, "status": "runtime_missing", "model": "MobileNetV3-Small", "reason": error,
                "frames_scored": 0, "candidates_scored": 0,
                "auto_install_state": _INSTALL_STATE, "fallback_active": True}
    try:
        torch, _ = _import_torch_runtime()
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return {"available": False, "model": "MobileNetV3-Small", "reason": "Video tidak dapat dibuka untuk CNN.",
                    "frames_scored": 0, "candidates_scored": 0}
        ranked = _rank_candidate_windows(candidates, max_candidates=max_candidates)
        requests = []
        for cidx, candidate in enumerate(ranked):
            start, end = float(candidate["start"]), float(candidate["end"])
            fractions = np.linspace(0.12, 0.88, max(2, min(6, int(frames_per_candidate))))
            for fraction in fractions:
                requests.append((cidx, start + (end - start) * float(fraction)))
        requests.sort(key=lambda x: x[1])
        tensors: list[np.ndarray] = []
        owners: list[int] = []
        for cidx, sec in requests:
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, sec) * 1000.0)
            ok, frame = cap.read()
            if ok and frame is not None and frame.size:
                tensors.append(_prepare(frame)); owners.append(cidx)
        cap.release()
        if not tensors:
            return {"available": False, "model": "MobileNetV3-Small", "reason": "Tidak ada frame yang dapat dibaca.",
                    "frames_scored": 0, "candidates_scored": 0}
        emb_chunks: list[np.ndarray] = []
        class_rows: list[list[tuple[str, float]]] = []
        with torch.inference_mode():
            for offset in range(0, len(tensors), 16):
                batch = torch.from_numpy(np.stack(tensors[offset:offset + 16])).to(device)
                feature_map = model.features(batch)
                pooled = model.avgpool(feature_map).flatten(1)
                logits = model.classifier(pooled)
                embeddings = torch.nn.functional.normalize(pooled.float(), p=2, dim=1)
                probabilities = torch.nn.functional.softmax(logits.float(), dim=1)
                emb_chunks.extend(embeddings.detach().cpu().numpy())
                top_values, top_indices = torch.topk(probabilities, k=min(12, probabilities.shape[-1]), dim=1)
                for row_values, row_indices in zip(top_values.detach().cpu().numpy(), top_indices.detach().cpu().numpy()):
                    class_rows.append([(categories[int(index)] if int(index) < len(categories) else str(int(index)), float(probability))
                                       for index, probability in zip(row_indices, row_values)])
        per_candidate: dict[int, list[np.ndarray]] = {}
        per_candidate_classes: dict[int, dict[str, list[float]]] = {}
        for owner, embedding, labels in zip(owners, emb_chunks, class_rows):
            per_candidate.setdefault(owner, []).append(np.asarray(embedding, dtype=np.float32))
            label_map = per_candidate_classes.setdefault(owner, {})
            present = {label: probability for label, probability in labels}
            for label in set(label_map) | set(present):
                label_map.setdefault(label, []).append(float(present.get(label, 0.0)))
        scored = 0
        for cidx, candidate in enumerate(ranked):
            vectors = per_candidate.get(cidx) or []
            if not vectors: continue
            matrix = np.stack(vectors)
            consecutive = [float(np.clip(np.dot(a, b), -1.0, 1.0)) for a, b in zip(matrix[:-1], matrix[1:])]
            coherence = float(np.mean(consecutive)) if consecutive else 0.5
            spread = float(np.mean(np.linalg.norm(matrix - matrix.mean(axis=0), axis=1)))
            temporal_score = float(np.clip(0.75 * ((coherence + 1.0) / 2.0) + 0.25 * (1.0 - min(1.0, spread)), 0, 1))
            signature = matrix.mean(axis=0); signature /= float(np.linalg.norm(signature) + 1e-9)
            class_map = per_candidate_classes.get(cidx) or {}; frame_count = max(1, len(vectors))
            scene_categories = [{"label": label, "probability": round(float(sum(values) / frame_count), 5)}
                                for label, values in class_map.items()]
            scene_categories.sort(key=lambda row: row["probability"], reverse=True); scene_categories = scene_categories[:12]
            features = candidate.setdefault("features", {})
            features["pretrained_visual"] = {"model": "MobileNetV3-Small/ImageNet-1K", "frames": len(vectors),
                "temporal_coherence": round(coherence, 4), "feature_spread": round(spread, 4),
                "score": round(temporal_score, 4), "scene_categories": scene_categories,
                "role": "ImageNet generic scene/object classification + visual embedding; not a drone-specific classifier"}
            candidate["pretrained_visual_score"] = round(temporal_score, 4)
            features["pretrained_visual_signature"] = np.round(signature[:48], 4).tolist()
            scored += 1
        return {"available": bool(scored), "status": "scored" if scored else "no_candidate_scored",
                "model": "MobileNetV3-Small/ImageNet-1K", "device": str(device),
                "frames_scored": len(tensors), "candidates_scored": scored, "max_candidates": len(ranked),
                "class_labels": len(categories), "temporal_head": "embedding_coherence_not_classifier", "scene_classifier": True}
    except Exception as exc:
        log.warning("MobileNetV3 inference fallback: %s", exc)
        return {"available": False, "model": "MobileNetV3-Small", "reason": str(exc)[:320],
                "frames_scored": 0, "candidates_scored": 0, "fallback_active": True}

