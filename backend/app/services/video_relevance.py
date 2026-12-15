"""Fast visual gate for incoming transport-monitoring drone footage.

This gate is intentionally conservative: it samples frames spread across each video
and uses the hardware-profile-selected RT-DETRv4-S detector with YOLOX-S as a validated fallback. A model-offline or ambiguous
result is deferred (not rejected); verified source URLs are never rejected by channel
name or node-keyword rules.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def check_video_content(path: str | Path, *, samples: int = 5, fast_mode: bool = False) -> dict[str, Any]:
    import cv2
    import numpy as np

    video = Path(path)
    if not video.is_file():
        return {"status": "invalid", "reason": "File video tidak ditemukan."}
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        cap.release()
        return {"status": "pending", "reason": "Codec/container belum dapat dibuka; perlu retry."}
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        if total < 2 or fps <= 0:
            return {"status": "pending", "reason": "Durasi/frame count belum tersedia."}
        duration = total / fps
        count = max(3, min(9, int(samples)))
        positions = sorted(set(int(round(i * (total - 1) / max(1, count - 1))) for i in range(count)))
        frames = []
        technical_metrics = []
        for idx in positions:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if ok and frame is not None and frame.size:
                h, w = frame.shape[:2]
                if w > 1280:
                    frame = cv2.resize(frame, (1280, max(1, round(h * 1280 / w))))
                gray_probe = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                edge_probe = cv2.Canny(gray_probe, 70, 150)
                technical_metrics.append({
                    "time": round(idx / fps, 2),
                    "sharpness_laplacian": round(float(cv2.Laplacian(gray_probe, cv2.CV_64F).var()), 3),
                    "edge_density": round(float(np.count_nonzero(edge_probe)) / max(1, edge_probe.size), 5),
                    "brightness": round(float(gray_probe.mean()) / 255.0, 5),
                    "contrast": round(float(gray_probe.std()) / 128.0, 5),
                })
                frames.append((round(idx / fps, 2), frame))
    finally:
        cap.release()
    if len(frames) < 3:
        return {"status": "pending", "reason": "Kurang dari tiga frame berhasil dibaca."}

    road_vehicle_frames = 0
    road_vehicle_detections = 0
    road_vehicle_labels: dict[str, int] = {}
    non_road_frames = 0
    non_road_detections = 0
    non_road_labels: dict[str, int] = {}
    transport_frames = 0
    transport_detections = 0
    vehicle_confidences: list[float] = []
    vehicle_box_areas: list[float] = []
    aerial_scale_frames = 0
    detector_name = None
    detector_ready = False
    detector_error = None
    try:
        from . import ai_service
        runtime = ai_service.detector_runtime_status()
        if runtime.get("ready"):
            # Use the same SHA-validated local YOLOX-S detector as Transport
            # Intelligence and Trimmer; optional NanoDet is disabled by default.
            detector = ai_service.load_ensemble_detector(use_cuda=False)
            if getattr(detector, "available", False):
                detector_ready = True
                detector_name = getattr(detector, "name", "YOLOX-S / RT-DETRv4-S profile-selected detector")
                from .shared_ai.canonical_vehicle_taxonomy import (
                    class_group, is_non_road_transport, is_road_user_vehicle,
                    is_transport_object, label_from_class_id, normalize_class_label,
                )
                for _, frame in frames:
                    detections = detector.detect_regions(frame) or []
                    road_here = 0
                    non_road_here = 0
                    for item in detections:
                        class_id = item.get("class_id", -1)
                        raw_label = item.get("label") or label_from_class_id(class_id) or f"class-{class_id}"
                        label = normalize_class_label(raw_label)
                        group = class_group(label)
                        # All recognized transport detections are retained. The taxonomy
                        # only separates road traffic from non-road context; it never
                        # suppresses train, airplane, boat, ship or unknown classes.
                        if is_transport_object(label) or is_road_user_vehicle(label):
                            transport_detections += 1
                            if is_non_road_transport(label) or group == "non_road_transport":
                                non_road_here += 1
                                non_road_labels[label] = non_road_labels.get(label, 0) + 1
                            else:
                                road_here += 1
                                road_vehicle_labels[label] = road_vehicle_labels.get(label, 0) + 1
                            try:
                                vehicle_confidences.append(float(item.get("confidence") or 0.0))
                            except (TypeError, ValueError):
                                pass
                            box = item.get("box") or []
                            if isinstance(box, (list, tuple)) and len(box) == 4:
                                try:
                                    area = max(0.0, float(box[2]) - float(box[0])) * max(0.0, float(box[3]) - float(box[1]))
                                    vehicle_box_areas.append(area)
                                except (TypeError, ValueError):
                                    pass
                    if road_here:
                        road_vehicle_frames += 1
                        road_vehicle_detections += road_here
                        recent_areas = vehicle_box_areas[-road_here:]
                        if recent_areas and float(np.median(recent_areas)) <= 0.035:
                            aerial_scale_frames += 1
                    if non_road_here:
                        non_road_frames += 1
                        non_road_detections += non_road_here
                    if road_here or non_road_here:
                        transport_frames += 1
    except Exception as exc:  # noqa: BLE001 - unavailable model must not reject a source
        detector_error = str(exc)[:300]

    # A single incidental vehicle (e.g. a passing car in a travel vlog) is not
    # enough to admit a video as transport-monitoring footage. Require repeated
    # transport-object evidence across time-separated frames. No scene-classifier
    # or PyTorch model is loaded by this path.
    repeated_road_evidence = road_vehicle_frames >= 2 and road_vehicle_detections >= 3
    aerial_road_evidence = repeated_road_evidence and aerial_scale_frames >= 2
    fast_road_evidence = bool(fast_mode and repeated_road_evidence)
    repeated_non_road_context = non_road_frames >= 2 and non_road_detections >= 2
    accepted = aerial_road_evidence or fast_road_evidence or repeated_non_road_context
    # Retain legacy response keys for clients while exposing explicit ontology groups.
    legacy_labels = {**road_vehicle_labels, **non_road_labels}
    if accepted:
        basis = "non_road_transport_context" if not repeated_road_evidence else "road_transport"
        return {
            "status": "relevant", "sampled_frames": len(frames), "duration_seconds": round(duration, 2),
            "vehicle_frames": road_vehicle_frames, "vehicle_detections": road_vehicle_detections,
            "vehicle_labels": legacy_labels, "road_vehicle_labels": road_vehicle_labels,
            "non_road_transport_labels": non_road_labels,
            "road_vehicle_frames": road_vehicle_frames, "road_vehicle_detections": road_vehicle_detections,
            "non_road_transport_frames": non_road_frames, "non_road_transport_detections": non_road_detections,
            "transport_frames": transport_frames, "transport_detections": transport_detections,
            "mean_vehicle_confidence": round(sum(vehicle_confidences) / max(1, len(vehicle_confidences)), 4) if vehicle_confidences else None,
            "repeated_vehicle_evidence": repeated_road_evidence, "aerial_vehicle_evidence": aerial_road_evidence,
            "aerial_scale_frames": aerial_scale_frames, "median_vehicle_box_area": round(float(np.median(vehicle_box_areas)), 5) if vehicle_box_areas else None,
            "fast_vehicle_evidence": fast_road_evidence, "relevance_basis": basis,
            "visual_scan_mode": "fast" if fast_mode else "standard",
            "visual_scan_performed": True, "visual_metrics": technical_metrics,
            "detector": detector_name, "detector_ready": detector_ready,
            "reason": ("Bukti kendaraan jalan berulang ditemukan." if repeated_road_evidence else
                       "Transportasi non-road (train/airplane/boat/ship) dipertahankan sebagai konteks visual; tidak dimasukkan ke hitungan lalu lintas jalan."),
        }
    return {
        "status": "pending", "sampled_frames": len(frames), "duration_seconds": round(duration, 2),
        "vehicle_frames": road_vehicle_frames, "vehicle_detections": road_vehicle_detections,
        "vehicle_labels": legacy_labels, "road_vehicle_labels": road_vehicle_labels,
        "non_road_transport_labels": non_road_labels,
        "road_vehicle_frames": road_vehicle_frames, "road_vehicle_detections": road_vehicle_detections,
        "non_road_transport_frames": non_road_frames, "non_road_transport_detections": non_road_detections,
        "transport_frames": transport_frames, "transport_detections": transport_detections,
        "mean_vehicle_confidence": round(sum(vehicle_confidences) / max(1, len(vehicle_confidences)), 4) if vehicle_confidences else None,
        "repeated_vehicle_evidence": repeated_road_evidence, "aerial_vehicle_evidence": aerial_road_evidence,
        "aerial_scale_frames": aerial_scale_frames, "median_vehicle_box_area": round(float(np.median(vehicle_box_areas)), 5) if vehicle_box_areas else None,
        "fast_vehicle_evidence": fast_road_evidence, "relevance_basis": "insufficient_visual_evidence",
        "visual_scan_mode": "fast" if fast_mode else "standard",
        "visual_scan_performed": True, "visual_metrics": technical_metrics,
        "detector": detector_name, "detector_ready": detector_ready,
        "reason": detector_error or ("Belum ada bukti transportasi berulang; kandidat ditahan untuk retry/pemeriksaan operator. "
                   "Kelas transportasi yang jarang muncul tetap diaktifkan dan tidak diblokir."),
    }
