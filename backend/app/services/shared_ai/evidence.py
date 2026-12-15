"""Helpers for attaching source/model provenance to shared evidence reports."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..visual_evidence_contract import build_evidence_provenance
from .detection import model_fingerprint


def provenance_for_file(path: str | Path, detector: Any, *,
                         video_id: str | int | None = None,
                         sampling_profile: str = "adaptive_shared.v2",
                         inference_profile: dict | None = None,
                         producer: str = "shared_detection_engine") -> dict:
    source_signature = {}
    try:
        stat = Path(path).stat()
        source_signature = {"size_bytes": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)}
    except OSError:
        pass
    return build_evidence_provenance(
        video_id=video_id,
        model_id=str(getattr(detector, "name", detector.__class__.__name__)),
        model_hash=model_fingerprint(detector),
        sampling_profile=sampling_profile,
        inference_profile=inference_profile,
        producer=producer,
        source_signature=source_signature,
    )
