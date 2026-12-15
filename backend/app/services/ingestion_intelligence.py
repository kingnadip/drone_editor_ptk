"""Shared, source-agnostic media intake inspection.

URL downloads, WhatsApp-linked media, and other Media Library registrations use
this function so metadata/lighting inspection is not reimplemented per source.
The original file is never modified here.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def inspect_video(path: str | Path, *, existing_metadata: dict | None = None,
                  sample_fractions: tuple[float, ...] = (0.08, 0.35, 0.65, 0.92)) -> dict[str, Any]:
    import cv2
    from .video_service import probe as probe_video
    from .visual_condition import assess_video_frames

    media_path = Path(path).expanduser().resolve(strict=True)
    metadata = dict(existing_metadata or {})
    if not metadata.get("media_metadata"):
        try:
            metadata["media_metadata"] = probe_video(media_path)
        except Exception as exc:
            metadata["media_metadata"] = {
                "metadata_probe": "unavailable",
                "metadata_warning": f"{type(exc).__name__}: {str(exc)[:220]}",
            }
    media = metadata.get("media_metadata") if isinstance(metadata.get("media_metadata"), dict) else {}
    visual = metadata.get("visual_condition")
    if not isinstance(visual, dict):
        cap = cv2.VideoCapture(str(media_path))
        frames = []
        try:
            count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            if cap.isOpened() and count > 0:
                for fraction in sample_fractions:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, min(count - 1, int(count * fraction))))
                    ok, frame = cap.read()
                    if ok and frame is not None:
                        frames.append(frame)
        finally:
            cap.release()
        visual = assess_video_frames(frames)
    return {
        "media_metadata": media,
        "visual_condition": visual,
        "standardization_profile": {
            "source_preserved": True,
            "source_container": media.get("container"),
            "source_video_codec": media.get("video_codec"),
            "source_audio_codec": media.get("audio_codec"),
            "source_width": media.get("width"),
            "source_height": media.get("height"),
            "source_fps": media.get("fps"),
            "rotation_degrees": media.get("rotation"),
            "orientation": media.get("orientation", "unknown"),
            "analysis_normalization": "metadata_orientation_and_proxy_profile; source bytes unchanged",
        },
        "ingestion_pipeline": {
            "version": "rev77",
            "metadata_enriched": True,
            "lighting_profiled": True,
            "source_file_preserved": True,
        },
    }
