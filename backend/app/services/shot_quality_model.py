"""Runtime for a user-fine-tuned temporal CNN-RNN drone-footage classifier.

Preferred ONNX contract:
  input  clips: float32 [B,T,3,224,224], ImageNet-normalized RGB
  output probabilities: float32 [B,2], class order [bad, good]

A legacy 2-D `shot_quality.onnx` model is still supported as a backward-compatible
fallback. Temporal inference requires ONNX Runtime; it is not silently replaced
with a still-image guess if the runtime is missing.
"""
from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

from ..core.config import paths
from ..core.storage_layout import resolve_storage_layout
from ..core.logging_setup import get_logger

log = get_logger("shot_quality_model")
_SESSION_CACHE: dict[tuple[str, int], object] = {}


def _model_paths() -> tuple[Path, Path]:
    return paths.models / "shot_quality_temporal.onnx", paths.models / "shot_quality_temporal.meta.json"


def _legacy_paths() -> tuple[Path, Path]:
    return paths.models / "shot_quality.onnx", paths.models / "shot_quality.meta.json"


def _read_meta(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _onnx_runtime_probe() -> tuple[bool, str | None]:
    import os, sys
    training_site = os.environ.get("DVP_TRAINING_SITE") or str(resolve_storage_layout().torch_training)
    if Path(training_site).is_dir() and training_site not in sys.path:
        sys.path.insert(0, training_site)
    try:
        import onnxruntime as ort  # noqa: F401
        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:300]}"


def _validation_gate(metadata: dict) -> bool:
    validation = metadata.get("validation", {})
    counts = metadata.get("validation_source_counts", {})
    return bool(metadata.get("auto_cut_ready")) and \
        int(counts.get("good", 0)) >= 5 and int(counts.get("bad", 0)) >= 5 and \
        float(validation.get("precision_good", 0.0)) >= 0.85 and \
        float(validation.get("recall_good", 0.0)) >= 0.70 and \
        float(validation.get("f1_good", 0.0)) >= 0.78


def status() -> dict:
    temporal, temporal_meta = _model_paths()
    legacy, legacy_meta = _legacy_paths()
    if temporal.is_file():
        metadata = _read_meta(temporal_meta)
        ready = _validation_gate(metadata)
        runtime_available, runtime_error = _onnx_runtime_probe()
        return {
            "available": bool(runtime_available), "trained": True, "runtime_available": bool(runtime_available),
            "runtime_error": runtime_error, "model_type": "temporal_cnn_rnn",
            "architecture": metadata.get("architecture", "unknown"),
            "architecture_label": metadata.get("architecture_label", "Temporal CNN model"),
            "sequence_length": int(metadata.get("sequence_length", 8) or 8),
            "requires_onnxruntime": True, "auto_cut_ready": bool(ready and runtime_available),
            "model": str(temporal), "model_size_mb": round(temporal.stat().st_size / 1048576, 2),
            "trained_at": metadata.get("trained_at"), "metrics": metadata.get("validation", {}),
            "validation_source_counts": metadata.get("validation_source_counts", {}),
            "class_names": metadata.get("classes", ["bad", "good"]),
            "message": ("Model temporal lolos gerbang validasi dan runtime ONNX siap." if ready and runtime_available else
                        "Bobot model tersedia tetapi ONNX Runtime belum siap: " + str(runtime_error) if not runtime_available else
                        "Model temporal tersedia, tetapi belum memenuhi gerbang validasi auto-cut; hanya untuk review."),
        }
    if legacy.is_file():
        metadata = _read_meta(legacy_meta)
        ready = _validation_gate(metadata)
        runtime_available, runtime_error = _onnx_runtime_probe()
        return {
            "available": bool(runtime_available), "trained": True, "runtime_available": bool(runtime_available),
            "runtime_error": runtime_error, "model_type": "legacy_frame_cnn",
            "architecture": metadata.get("model", "legacy_image_classifier"),
            "sequence_length": 1, "requires_onnxruntime": False,
            "auto_cut_ready": bool(ready and runtime_available), "model": str(legacy),
            "model_size_mb": round(legacy.stat().st_size / 1048576, 2),
            "trained_at": metadata.get("trained_at"), "metrics": metadata.get("validation", {}),
            "validation_source_counts": metadata.get("validation_source_counts", {}),
            "class_names": metadata.get("classes", ["bad", "good"]),
            "message": ("Model tersedia tetapi ONNX Runtime belum siap: " + str(runtime_error) if not runtime_available else
                        "Model frame lama tersedia tetapi belum lolos gerbang validasi; hanya untuk review. Gunakan model temporal untuk menilai perubahan antarframe." if not ready else
                        "Model frame lama memenuhi gerbang validasi yang tercatat."),
        }
    return {"available": False, "trained": False, "model_type": None, "auto_cut_ready": False,
            "message": "Belum ada model kualitas footage terlatih. Gunakan contoh video Baik/Buruk lalu latih CNN temporal."}


def _ort_session(model_path: Path):
    # Optional ONNX runtime is installed into an isolated short-path target by
    # the training bootstrap. Add it lazily without mutating the core venv.
    import os, sys
    training_site = os.environ.get("DVP_TRAINING_SITE") or str(resolve_storage_layout().torch_training)
    if Path(training_site).is_dir() and training_site not in sys.path:
        sys.path.insert(0, training_site)
    key = (str(model_path), model_path.stat().st_mtime_ns)
    cached = _SESSION_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        from ..core.uaip.runtime_paths import activate_runtime
        activate_runtime("onnx")
    except Exception:
        pass
    import onnxruntime as ort  # type: ignore
    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, min(4, int(os.environ.get("DVP_CPU_INFERENCE_THREADS", "4") or 4)))
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    available = set(ort.get_available_providers())
    preferred = [name for name in ("CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider")
                 if name in available]
    if not preferred:
        preferred = ["CPUExecutionProvider"]
    session = ort.InferenceSession(str(model_path), sess_options=options, providers=preferred)
    _SESSION_CACHE.clear()  # release old model revisions after atomic replacement
    _SESSION_CACHE[key] = session
    return session


def _probabilities(raw: np.ndarray) -> np.ndarray:
    values = np.asarray(raw, dtype=np.float32).reshape(-1)
    if values.size < 2:
        raise ValueError("Output model kualitas harus memiliki dua kelas [bad, good].")
    values = values[:2]
    if np.any(values < 0) or not np.isfinite(values).all() or values.sum() <= 0 or values.sum() > 1.5:
        values = np.exp(values - np.max(values))
    return values / max(1e-9, float(values.sum()))


def _preprocess_frame(frame: np.ndarray) -> np.ndarray:
    rgb = cv2.cvtColor(cv2.resize(frame, (224, 224), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
    arr = rgb.astype(np.float32) / 255.0
    mean = np.asarray([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.asarray([0.229, 0.224, 0.225], dtype=np.float32)
    arr = (arr - mean) / std
    return np.transpose(arr, (2, 0, 1))


def _sample_frames(cap: cv2.VideoCapture, start: float, end: float, sequence_length: int) -> list[np.ndarray]:
    span = max(0.0, float(end) - float(start))
    fractions = np.linspace(0.06, 0.94, sequence_length)
    output = []
    for fraction in fractions:
        cap.set(cv2.CAP_PROP_POS_MSEC, (float(start) + span * float(fraction)) * 1000.0)
        ok, frame = cap.read()
        if ok and frame is not None:
            output.append(_preprocess_frame(frame))
    return output


def _score_temporal(path: str, start: float, end: float, model_path: Path, metadata: dict) -> dict:
    sequence_length = max(4, min(16, int(metadata.get("sequence_length", 8) or 8)))
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return {"available": False, "status": "unavailable", "message": "Video tidak dapat dibuka."}
    try:
        frames = _sample_frames(cap, start, end, sequence_length)
    finally:
        cap.release()
    if len(frames) < max(4, int(sequence_length * 0.75)):
        return {"available": False, "status": "unavailable", "message": "Frame urutan temporal valid terlalu sedikit."}
    # Duplicate only a missing tail frame due to a damaged/short segment; do not
    # invent intermediate motion. Such a clip will still be penalised by legacy CV gates.
    while len(frames) < sequence_length:
        frames.append(frames[-1].copy())
    blob = np.stack(frames[:sequence_length], axis=0)[None, ...].astype(np.float32)
    session = _ort_session(model_path)
    inputs = session.get_inputs()
    if not inputs:
        raise ValueError("Model ONNX tidak memiliki input.")
    raw = session.run(None, {inputs[0].name: blob})[0]
    probabilities = _probabilities(raw)
    good = float(probabilities[1])
    min_threshold = float((metadata.get("thresholds") or {}).get("reject_good_below", 0.42))
    accept_threshold = float((metadata.get("thresholds") or {}).get("accept_good_at", 0.70))
    ready = _validation_gate(metadata)
    if good < min_threshold:
        verdict = "rejected"
    elif good >= accept_threshold and ready:
        verdict = "accepted"
    else:
        verdict = "needs_review"
    return {"available": True, "status": verdict, "model_type": "temporal_cnn_rnn",
            "good_probability": round(good, 4), "bad_probability": round(float(probabilities[0]), 4),
            "auto_cut_ready": ready, "frames_scored": len(frames), "sequence_length": sequence_length,
            "architecture": metadata.get("architecture"), "model": model_path.name}


def _score_legacy(path: str, start: float, end: float, model_path: Path, metadata: dict, frame_count: int = 5) -> dict:
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return {"available": False, "status": "unavailable", "message": "Video tidak dapat dibuka."}
    try:
        frames = _sample_frames(cap, start, end, max(3, min(5, int(frame_count))))
    finally:
        cap.release()
    if len(frames) < 3:
        return {"available": False, "status": "unavailable", "message": "Frame valid kurang dari tiga."}
    scores = []
    try:
        # OpenCV DNN is retained for compatibility with the previous 2-D ONNX model.
        net = cv2.dnn.readNetFromONNX(str(model_path))
        for frame in frames:
            net.setInput(frame[None, ...].astype(np.float32))
            scores.append(float(_probabilities(net.forward())[1]))
    except Exception:
        session = _ort_session(model_path)
        name = session.get_inputs()[0].name
        for frame in frames:
            raw = session.run(None, {name: frame[None, ...].astype(np.float32)})[0]
            scores.append(float(_probabilities(raw)[1]))
    mean_good = float(np.mean(scores))
    min_good = float(np.min(scores))
    ready = _validation_gate(metadata)
    verdict = "rejected" if mean_good < 0.48 else (
        "accepted" if mean_good >= 0.68 and min_good >= 0.32 and ready else "needs_review")
    return {"available": True, "status": verdict, "model_type": "legacy_frame_cnn",
            "good_probability": round(mean_good, 4), "auto_cut_ready": ready,
            "minimum_frame_probability": round(min_good, 4), "frames_scored": len(scores),
            "frame_scores": [round(x, 4) for x in scores], "model": model_path.name}


def score_clip_quality(path: str, start: float, end: float, frame_count: int = 8) -> dict:
    """Score a clip using temporal CNN-RNN when available, otherwise legacy 2-D model."""
    temporal, temporal_meta = _model_paths()
    if temporal.is_file():
        metadata = _read_meta(temporal_meta)
        try:
            return _score_temporal(path, start, end, temporal, metadata)
        except ImportError as exc:
            log.warning("ONNX Runtime belum tersedia untuk model temporal: %s", exc)
            return {"available": False, "status": "runtime_missing", "message": "Pasang ONNX Runtime untuk inferensi model temporal."}
        except Exception as exc:  # noqa: BLE001
            log.warning("Inferensi CNN temporal gagal: %s", exc)
            return {"available": False, "status": "unavailable", "message": str(exc)[:300]}
    legacy, legacy_meta = _legacy_paths()
    if not legacy.is_file():
        return {"available": False, "status": "not_trained", "message": "Model kualitas belum dilatih."}
    try:
        return _score_legacy(path, start, end, legacy, _read_meta(legacy_meta), frame_count=5)
    except Exception as exc:  # noqa: BLE001
        log.warning("Inferensi model kualitas lama gagal: %s", exc)
        return {"available": False, "status": "unavailable", "message": str(exc)[:300]}
