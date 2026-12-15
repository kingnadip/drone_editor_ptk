"""Inference-first local video models using official TorchVision pretrained weights.

S3D (Kinetics-400) is the optional temporal context path; Swin3D-T (Kinetics-400)
is a higher-compute optional transformer path selected only after an explicit request
and hardware/resource checks. These are pretrained action/context classifiers, not
drone-quality classifiers; their outputs are advisory evidence only and never auto-reject footage or enable auto-cut.
No user-provided training data is required for this pretrained inference path.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from ..core.logging_setup import get_logger

log = get_logger("video_temporal_suite")
_LOCK = threading.RLock()
_LOAD_LOCK = threading.Lock()
_MODEL = None
_WEIGHTS = None
_TRANSFORM = None
_CATEGORIES: list[str] = []
_MODEL_ID: str | None = None
_DEVICE = None
_STATE = "not_started"
_ERROR: str | None = None
_STARTED_AT: float | None = None
_FINISHED_AT: float | None = None
_THREAD: threading.Thread | None = None
_INFERENCE_COUNT = 0

_MODEL_REGISTRY = {
    "s3d_kinetics400": {
        "label": "S3D 3D-CNN · Kinetics-400",
        "architecture": "3D CNN / spatial-temporal separable convolution",
        "weight_url": "https://download.pytorch.org/models/s3d-d76dad2f.pth",
        "weight_file": "s3d-d76dad2f.pth",
        "license": "TorchVision official checkpoint; review Kinetics-400 training-data and upstream terms before redistribution/commercial deployment",
        "default_cpu": True,
        "automatic": True,
        "role": "General video action/context classification (advisory)",
    },
    "swin3d_t_kinetics400": {
        "label": "Swin3D-T · Kinetics-400",
        "architecture": "Video Transformer (Swin3D-T)",
        "weight_url": "https://download.pytorch.org/models/swin3d_t-7615ae03.pth",
        "weight_file": "swin3d_t-7615ae03.pth",
        "license": "TorchVision official checkpoint; review Kinetics-400 training-data and upstream terms before redistribution/commercial deployment",
        "default_cpu": False,
        "automatic": True,
        "role": "Higher-compute temporal context classifier (advisory)",
    },
}


def _torch_checkpoint_dir() -> Path:
    """Resolve Torch Hub cache without importing Torch into the API process."""
    torch_home = os.environ.get("TORCH_HOME")
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if torch_home:
        return Path(torch_home) / "hub" / "checkpoints"
    if xdg_cache:
        return Path(xdg_cache) / "torch" / "hub" / "checkpoints"
    return Path.home() / ".cache" / "torch" / "hub" / "checkpoints"


def _runtime_probe(*, quick: bool = False) -> dict:
    try:
        from .pretrained_visual_suite import runtime_diagnostics_snapshot
        return runtime_diagnostics_snapshot(quick=quick)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300], "cuda_available": False,
                "torch": None, "cuda_memory_free_bytes": None, "cuda_memory_total_bytes": None}


def _device_info() -> tuple[bool, str]:
    runtime = _runtime_probe()
    if not runtime.get("ok"):
        return False, "unavailable"
    return bool(runtime.get("cuda_available")), str(runtime.get("torch") or "available")


def _cuda_memory_info() -> tuple[int, int]:
    """Return (free,total) CUDA bytes from a fresh-process probe."""
    runtime = _runtime_probe()
    if not runtime.get("ok") or not runtime.get("cuda_available"):
        return 0, 0
    return int(runtime.get("cuda_memory_free_bytes") or 0), int(runtime.get("cuda_memory_total_bytes") or 0)


def _selected_model_id() -> str:
    requested = os.environ.get("DRONE_TEMPORAL_MODEL", "auto").strip().lower()
    cuda, _ = _device_info()
    if requested in {"s3d", "s3d_kinetics400", "cpu"}:
        return "s3d_kinetics400"
    if requested in {"swin", "swin3d", "swin3d_t", "swin3d_t_kinetics400", "transformer"}:
        return "swin3d_t_kinetics400"
    if cuda:
        free, total = _cuda_memory_info()
        # Swin3D-T is only chosen automatically when there is enough VRAM
        # headroom; otherwise the lighter S3D runs on the available device.
        if total >= 6 * 1024**3 and free >= 3 * 1024**3:
            return "swin3d_t_kinetics400"
    return "s3d_kinetics400"



def _load_model(model_id: str | None = None, *, force: bool = False):
    """Load S3D or optional Swin3D from official TorchVision Kinetics-400 weights."""
    global _MODEL, _WEIGHTS, _TRANSFORM, _CATEGORIES, _MODEL_ID, _DEVICE, _ERROR
    selected = model_id or _selected_model_id()
    with _LOAD_LOCK:
        if _MODEL is not None and _MODEL_ID == selected:
            return _MODEL, _WEIGHTS, _TRANSFORM, _CATEGORIES, _DEVICE, None
        if _MODEL is not None and _MODEL_ID != selected:
            _MODEL = _WEIGHTS = _TRANSFORM = None; _CATEGORIES = []; _MODEL_ID = None
        try:
            if not force:
                from ..core.uaip.resources import resource_snapshot
                if resource_snapshot()['summary']['available_ram_gb']<5.0:
                    return None,None,None,[],None,'Advisory temporal ditunda: RAM tersedia kurang dari 5 GiB.'
            if not force and not (_torch_checkpoint_dir()/_MODEL_REGISTRY[selected]['weight_file']).is_file():
                return None,None,None,[],None,'Checkpoint temporal menunggu provisioning; produksi tidak mengunduh model.'
            runtime = _runtime_probe()
            if not runtime.get("ok"):
                raise RuntimeError("Torch/TorchVision belum siap: " + str(runtime.get("error") or "runtime belum tersedia"))
            from .pretrained_visual_suite import _import_torch_runtime
            torch, torchvision = _import_torch_runtime()
            S3D_Weights = torchvision.models.video.S3D_Weights
            Swin3D_T_Weights = torchvision.models.video.Swin3D_T_Weights
            try:
                torch.set_num_threads(max(1, min(4, int(os.environ.get("DVP_CPU_INFERENCE_THREADS", "2") or 2))))
            except RuntimeError:
                pass
            try:
                torch.set_num_interop_threads(1)
            except RuntimeError:
                pass
            if selected == "swin3d_t_kinetics400":
                weights = Swin3D_T_Weights.KINETICS400_V1
                network = torchvision.models.video.swin3d_t(weights=weights if force else None, progress=force)
            else:
                selected = "s3d_kinetics400"
                weights = S3D_Weights.KINETICS400_V1
                network = torchvision.models.video.s3d(weights=weights if force else None, progress=force)
            if not force:
                checkpoint=_torch_checkpoint_dir()/_MODEL_REGISTRY[selected]['weight_file']
                network.load_state_dict(torch.load(checkpoint,map_location='cpu',weights_only=True))
            network.eval(); device = torch.device("cpu"); network.to(device)
            sample = torch.zeros((1, 3, 16, 224, 224), dtype=torch.float32, device=device)
            with torch.inference_mode(): output = network(sample)
            if output.ndim != 2 or output.shape[-1] != len(weights.meta.get("categories") or []) or not bool(torch.isfinite(output).all()):
                raise RuntimeError(f"Self-test {selected} menghasilkan output yang tidak valid: {tuple(output.shape)}")
            _MODEL, _WEIGHTS, _TRANSFORM = network, weights, weights.transforms()
            _CATEGORIES = list(weights.meta.get("categories") or []); _MODEL_ID, _DEVICE = selected, device; _ERROR = None
            return _MODEL, _WEIGHTS, _TRANSFORM, _CATEGORIES, _DEVICE, None
        except Exception as exc:
            _ERROR = f"{type(exc).__name__}: {str(exc)[:900]}"
            log.warning("Pretrained video model %s belum siap: %s", selected, _ERROR)
            return None, None, None, [], None, _ERROR




def _bootstrap_worker() -> None:
    """Wait for shared CPU runtime and load S3D only with adequate headroom."""
    global _STATE, _ERROR, _FINISHED_AT
    last_error = None
    try:
        try:
            from ..core.uaip.resources import resource_snapshot
            snapshot = resource_snapshot(force=True)
            state = snapshot.get("resource_state", {})
            available_gb = float(snapshot.get("summary", {}).get("available_ram_gb") or 0)
            cpu_load = float(snapshot.get("summary", {}).get("cpu_load_percent") or 0)
            if available_gb and (available_gb < 6.5 or cpu_load >= 70):
                reason = (f"S3D ditunda untuk menjaga respons Windows: RAM tersedia {available_gb:.1f} GB "
                          f"dan CPU {cpu_load:.0f}%. Minimal 6,5 GB RAM bebas dan CPU di bawah 70%.")
                with _LOCK:
                    _STATE = "deferred_resource"; _ERROR = reason; _FINISHED_AT = time.time()
                log.info(reason)
                return
        except Exception:
            # A missing telemetry package must not make the existing fallback fail.
            pass
        from .pretrained_visual_suite import start_auto_install, suite_status
        visual = suite_status()
        if not visual.get("torch_installed"):
            start_auto_install()
        deadline = time.time() + 1800
        while time.time() < deadline:
            visual = suite_status()
            if visual.get("torch_installed"):
                break
            state = (visual.get("auto_install") or {}).get("state")
            if state == "failed_fallback_active":
                raise RuntimeError("Runtime Torch CPU gagal: " + str((visual.get("auto_install") or {}).get("error") or "unknown"))
            time.sleep(3)
        else:
            raise TimeoutError("Menunggu runtime Torch/TorchVision lebih dari 30 menit.")
        with _LOCK:
            _STATE = "loading_weights"; _ERROR = None
        model_id = _selected_model_id()
        for attempt in range(2):
            model, _weights, _transform, categories, _device, error = _load_model(model_id, force=True)
            if model is None and model_id != "s3d_kinetics400":
                model, _weights, _transform, categories, _device, fallback_error = _load_model("s3d_kinetics400", force=True)
                if model is None: error = f"Transformer gagal: {error}; S3D fallback gagal: {fallback_error}"
            if model is not None:
                with _LOCK:
                    _STATE = "installed"; _ERROR = None; _FINISHED_AT = time.time()
                log.info("Pretrained video context aktif: %s (%d kelas).", _MODEL_ID, len(categories))
                return
            last_error = RuntimeError(error or "S3D tidak lolos self-test.")
            if not attempt:
                time.sleep(5)
        raise last_error or RuntimeError("S3D tidak dapat dimuat.")
    except Exception as exc:
        with _LOCK:
            _STATE = "failed_fallback_active"; _ERROR = str(exc)[:1400]; _FINISHED_AT = time.time()
        log.warning("Video context gagal dimuat; YOLOX-S/OpenCV tetap aktif: %s", exc)


def start_auto_install() -> dict:
    """Start S3D setup only after an explicit operator retry/provisioning request."""
    global _THREAD, _STATE, _ERROR, _STARTED_AT
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return {"state": _STATE, "message": "Pemasangan model temporal sedang berlangsung.", "error": _ERROR}
        if _MODEL is not None:
            _STATE = "installed"
            return {"state": "installed", "message": "S3D pretrained temporal context siap."}
        _STATE = "queued"; _ERROR = None; _STARTED_AT = time.time()
        _THREAD = threading.Thread(target=_bootstrap_worker, name="video-temporal-bootstrap", daemon=True)
        _THREAD.start()
        return {"state": "queued", "message": "Permintaan operator untuk menyiapkan S3D Kinetics-400 sedang diproses; fallback OpenCV tetap aktif."}


def retry_install() -> dict:
    """Retry S3D model setup after a network/model download error."""
    global _ERROR
    _ERROR = None
    return start_auto_install()


def status(*, quick: bool = False) -> dict:
    """Report actual shared runtime; quick mode never waits for a Torch import."""
    runtime = _runtime_probe(quick=quick)
    checkpoint_dir = _torch_checkpoint_dir()
    models = []
    for model_id, row in _MODEL_REGISTRY.items():
        present = (checkpoint_dir / row["weight_file"]).is_file()
        models.append({"id": model_id, **{k: row.get(k) for k in ("label", "architecture", "role", "license")},
                       "available": present, "status": "installed" if present else ("ready_to_download" if runtime.get("ok") else "waiting_runtime")})
    with _LOCK:
        state, error, model_id, loaded = _STATE, _ERROR, _MODEL_ID, _MODEL is not None
    if loaded: state = "installed"
    elif runtime.get("probe_pending") and state == "not_started": state = "runtime_probe_pending"
    elif runtime.get("ok") and state == "not_started": state = "ready_to_download"
    return {"state": state, "available": loaded, "auto_cut_ready": False, "model_id": model_id,
            "torch_version": runtime.get("torch"), "torchvision_version": runtime.get("torchvision"),
            "device": "cpu" if runtime.get("ok") else None, "runtime_available": bool(runtime.get("ok")),
            "error": error or (None if runtime.get("ok") else runtime.get("error")),
            "fallback": "YOLOX-S/OpenCV visual analysis", "models": models,
            "training_required": False, "auto_cut_enabled": False,
            "unsupported_pretrained_heads": ["CNN-LSTM", "CNN-GRU", "ConvLSTM", "Pose-LSTM", "LSTM Autoencoder"],
            "message": "S3D adalah klasifikasi konteks gerak umum Kinetics-400, advisory saja; tidak menolak footage dan tidak mengaktifkan auto-cut."}

def _read_clip_frames(video_path: str, start: float, end: float, count: int = 16) -> np.ndarray:
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError("Video tidak dapat dibuka oleh OpenCV.")
    try:
        duration = max(0.05, float(end) - float(start))
        # Avoid using the exact final timestamp because some codecs cannot seek there.
        positions = np.linspace(float(start), max(float(start), float(end) - 0.04), count)
        frames = []
        last_good = None
        for position in positions:
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, position) * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                if last_good is None:
                    continue
                frame = last_good.copy()
            else:
                last_good = frame
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            rgb = cv2.resize(rgb, (256, 256), interpolation=cv2.INTER_AREA if max(rgb.shape[:2]) > 256 else cv2.INTER_LINEAR)
            frames.append(rgb)
        if not frames:
            raise RuntimeError("Tidak ada frame temporal yang berhasil dibaca.")
        while len(frames) < count:
            frames.append(frames[-1].copy())
        return np.asarray(frames[:count], dtype=np.uint8)
    finally:
        cap.release()


def _priority(candidate: dict[str, Any]) -> float:
    return (0.40 * float(candidate.get("quality_score") or 0.0)
            + 0.25 * float(candidate.get("stability_score") or 0.0)
            + 0.20 * float(candidate.get("relevance_score") or 0.0)
            + 0.15 * float((candidate.get("features") or {}).get("area_match_score") or 0.0))



def analyze_candidates(video_path: str, candidates: list[dict], *, max_candidates: int = 4) -> dict:
    """Attach advisory Kinetics-400 action/context predictions; never auto-reject footage."""
    global _INFERENCE_COUNT
    if not candidates:
        return {"available": False, "status": "no_candidates", "scored": 0}
    model, weights, transform, categories, device, error = _load_model()
    if model is None:
        return {"available": False, "status": "runtime_missing", "message": error, "scored": 0}
    try:
        from .pretrained_visual_suite import _import_torch_runtime
        torch, _ = _import_torch_runtime()
        # Keep review-only candidates in the neural context sample; low quality
        # is useful evidence for the operator and must not be erased by this model.
        candidates_ranked = sorted([c for c in candidates if isinstance(c, dict)
            and float(c.get("end", 0) or 0) > float(c.get("start", 0) or 0)], key=_priority, reverse=True)
        limit = max(1, min(12, int(max_candidates))); scored = 0; failures = []
        for candidate in candidates_ranked[:limit]:
            try:
                frame_array = _read_clip_frames(video_path, float(candidate.get("start", 0)), float(candidate.get("end", 0)), 16)
                clip = torch.from_numpy(frame_array).permute(0, 3, 1, 2).contiguous()
                tensor = transform(clip).unsqueeze(0).to(device)
                with torch.inference_mode():
                    logits = model(tensor); probabilities = torch.softmax(logits[0], dim=0)
                    values, indices = torch.topk(probabilities, k=min(5, len(categories)))
                predictions = [{"label": categories[int(index)], "score": round(float(value), 5)}
                               for value, index in zip(values.detach().cpu(), indices.detach().cpu())]
                result = {"available": True, "model": _MODEL_ID, "device": str(device), "dataset": "Kinetics-400",
                          "predictions": predictions, "frames_sampled": 16, "role": "advisory_context_only"}
                candidate.setdefault("features", {})["pretrained_video_context"] = result
                candidate["reason"] = (str(candidate.get("reason") or "") + "; pretrained video context: "
                    + ", ".join(f"{p['label']} {p['score']:.0%}" for p in predictions[:3]))[:1200]
                scored += 1; _INFERENCE_COUNT += 1
            except Exception as exc: failures.append(str(exc)[:180])
        return {"available": scored > 0, "status": "scored" if scored else "no_candidate_scored",
                "model": _MODEL_ID, "device": str(device), "scored": scored,
                "candidate_count": len(candidates), "failures": failures[:3],
                "auto_rejection": False, "training_required": False}
    except Exception as exc:
        return {"available": False, "status": "runtime_error", "message": str(exc)[:500], "scored": 0}

