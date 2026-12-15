"""Fast visual triage for source identity resolution from WhatsApp reports and manually submitted YouTube sources.

This process is intentionally separate from both download preflight checks and
full-video AI Analysis. It only inspects a tiny preview to help confirm that a
candidate uploader/video is consistent with the transport-monitoring context.
It does not produce traffic, weather, queue, or full-timeline analysis results.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from ..core.config import paths


_ALLOWED_RESULT_FIELDS = (
    "status",
    "sampled_frames",
    "duration_seconds",
    "vehicle_frames",
    "vehicle_detections",
    "vehicle_labels",
    "mean_vehicle_confidence",
    "repeated_vehicle_evidence",
    "aerial_vehicle_evidence",
    "aerial_transport_identity_evidence",
    "aerial_scale_frames",
    "scene_categories",
    "scene_frames",
    "transport_scene_frames",
    "detector",
    "visual_scan_mode",
    "visual_scan_performed",
    "detector_ready",
    "aerial_transport_vision",
    "visual_metrics",
    "reason",
)


def scan_source_identification_preview(
    item: dict[str, Any], *, duration_seconds: int = 8, samples: int = 3, max_height: int = 240
) -> dict[str, Any]:
    """Run a bounded preview-only scan for source identification.

    The scan always uses a dedicated temporary folder and result namespace. It
    never invokes the downloader's preflight helper or the full AI Analysis
    queue, and its output is deliberately limited to source-triage evidence.
    """
    from ..downloader.ytdlp import YtDlpDownloader
    from .video_relevance import check_video_content

    url = str(item.get("watch_url") or item.get("url") or "").strip()
    if not url:
        return {
            "status": "pending",
            "reason": "URL video tidak tersedia untuk pemantauan visual identifikasi.",
            "sampled_frames": 0,
            "visual_scan_mode": "source_identification_fast",
        }

    duration = max(5, min(12, int(duration_seconds or 8)))
    frame_count = max(2, min(4, int(samples or 3)))
    height = max(144, min(360, int(max_height or 240)))
    sample_root = paths.data / "temporary" / "source_identification"
    sample_root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="dvp_identify_", dir=str(sample_root)) as temp_dir:
        preview = YtDlpDownloader().download_preview(
            url,
            Path(temp_dir),
            duration_seconds=duration,
            max_height=height,
        )
        raw = check_video_content(preview, samples=frame_count, fast_mode=True)
        # If the object detector is offline, use the optional local multimodal
        # model as a separate semantic check. This is loopback-only Ollama; no
        # cloud/API key is used. An unavailable model leaves the candidate pending.
        try:
            from . import ai_connectors
            vision = ai_connectors.classify_aerial_transport_monitoring(str(preview))
        except Exception as exc:
            vision = {"available": False, "relevant": None,
                      "reason": f"Vision lokal belum tersedia: {type(exc).__name__}: {str(exc)[:160]}"}
        raw["aerial_transport_vision"] = vision
        if vision.get("available") and vision.get("relevant") is True and float(vision.get("confidence") or 0) >= 0.82:
            raw.update({"status": "relevant", "aerial_transport_identity_evidence": True,
                        "aerial_vehicle_evidence": False,
                        "mean_vehicle_confidence": float(vision.get("confidence") or 0),
                        "reason": vision.get("reason") or "Vision lokal menemukan sudut drone dan area transportasi/pemantauan."})
        elif vision.get("available") and vision.get("relevant") is False and float(vision.get("confidence") or 0) >= 0.92:
            raw.update({"status": "irrelevant", "repeated_vehicle_evidence": False,
                        "reason": vision.get("reason") or "Vision lokal menilai video bukan footage drone untuk pantauan transportasi."})

    result = {key: raw.get(key) for key in _ALLOWED_RESULT_FIELDS if key in raw}
    result.setdefault("status", "pending")
    result["sampled_frames"] = max(int(result.get("sampled_frames") or 0),
                                   int((result.get("aerial_transport_vision") or {}).get("frames_reviewed") or 0))
    result["visual_scan_performed"] = bool(result["sampled_frames"] > 0)
    result.update({
        "process_id": "source_identification",
        "process_label": "Pemantauan visual identifikasi sumber",
        "process_role": "source_identity_triage_only",
        "decision_scope": "source_identity_and_content_triage",
        "analysis_process": "not_run",
        "download_preflight_process": "not_run",
        "sample_resolution_max": height,
        "sample_duration_seconds": duration,
        "visual_scan_mode": "source_identification_fast",
    })
    return result
