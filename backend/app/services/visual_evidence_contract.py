"""Versioned contract for reusable visual evidence.

v2 is the write target. v1 remains readable during migration so existing
reports and Rev121 compatibility paths are not invalidated abruptly.
"""
from __future__ import annotations

from typing import Any

VISUAL_EVIDENCE_CONTRACT = "dvp.visual-evidence.v2"
LEGACY_VISUAL_EVIDENCE_CONTRACTS = frozenset({"dvp.visual-evidence.v1"})


def build_evidence_provenance(
    *,
    video_id: str | int | None = None,
    content_hash: str | None = None,
    model_id: str | None = None,
    model_hash: str | None = None,
    class_map_version: str = "road_vehicle_taxonomy.v2",
    preprocessing_version: str = "opencv_preprocess.v1",
    sampling_profile: str = "adaptive_shared.v2",
    inference_profile: dict[str, Any] | None = None,
    producer: str = "shared_detection_engine",
    pipeline_version: str = "rev121",
    source_signature: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "evidence_contract": VISUAL_EVIDENCE_CONTRACT,
        "video_id": str(video_id) if video_id is not None else None,
        "content_hash": content_hash,
        "source_signature": dict(source_signature or {}),
        "model": {
            "model_id": model_id,
            "model_hash": model_hash,
            "class_map_version": class_map_version,
            "preprocessing_version": preprocessing_version,
        },
        "sampling": {"profile": sampling_profile},
        "inference": dict(inference_profile or {}),
        "provenance": {"producer": producer, "pipeline_version": pipeline_version},
    }


def matches_current_file(
    report: object,
    *,
    size_bytes: int,
    mtime_ns: int,
    model_hash: str | None = None,
    preprocessing_version: str | None = None,
    class_map_version: str | None = None,
    allow_legacy: bool = True,
) -> bool:
    """Validate source signature and, when requested, v2 model provenance.

    Legacy v1 reports remain accepted only for source-signature compatibility.
    Callers requiring a particular model/configuration must pass those values;
    legacy reports then fail closed because they lack that provenance.
    """
    if not isinstance(report, dict):
        return False
    try:
        contract = report.get("evidence_contract")
        supported = contract == VISUAL_EVIDENCE_CONTRACT or (
            allow_legacy and contract in LEGACY_VISUAL_EVIDENCE_CONTRACTS
        )
        if not supported:
            return False
        if int(report.get("size_bytes")) != int(size_bytes):
            return False
        if int(report.get("mtime_ns")) != int(mtime_ns):
            return False
        requested = any(value is not None for value in (
            model_hash, preprocessing_version, class_map_version
        ))
        if requested:
            if contract != VISUAL_EVIDENCE_CONTRACT:
                return False
            model = report.get("model") if isinstance(report.get("model"), dict) else {}
            if model_hash is not None and model.get("model_hash") != model_hash:
                return False
            if preprocessing_version is not None and model.get("preprocessing_version") != preprocessing_version:
                return False
            if class_map_version is not None and model.get("class_map_version") != class_map_version:
                return False
        return True
    except (TypeError, ValueError, OverflowError):
        return False
