"""Central, bounded sampling policy shared by all visual consumers."""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any
import os


@dataclass(frozen=True)
class SamplingPolicy:
    feature_fps_max: float = 2.0
    feature_width_max: int = 512
    detector_fps_max: float = 1.0
    focused_candidates_max: int = 10
    focused_samples_per_candidate: int = 3
    focused_refinement_samples_max: int = 2
    candidate_pool_max: int = 40
    audit_fps_short: float = 5.0
    audit_fps_medium: float = 3.0
    audit_fps_long: float = 2.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


DEFAULT_POLICY = SamplingPolicy()


def resolve_sampling_policy(
    duration_seconds: float,
    *,
    requested_feature_fps: float = 2.0,
    requested_feature_width: int = 512,
    requested_detector_fps: float = 1.0,
    hardware_mode: str = "cpu",
) -> dict[str, Any]:
    """Resolve effective limits. Hardware may lower throughput, never relax caps."""
    duration = max(1.0, float(duration_seconds or 1.0))
    feature_fps = min(2.0, max(0.05, float(requested_feature_fps or 2.0)))
    feature_width = min(512, max(320, int(requested_feature_width or 512)))
    detector_fps = min(1.0, max(0.05, float(requested_detector_fps or 1.0)))
    audit_fps = 5.0 if duration < 180 else 3.0 if duration < 600 else 2.0
    profile = str(os.environ.get("DVP_CPU_PROFILE", "auto")).casefold()
    cpu_count = max(1, int(os.cpu_count() or 4))
    cpu_percent = 0.0
    available_ram_gb = 0.0
    try:
        import psutil
        cpu_percent = float(psutil.cpu_percent(interval=0.03))
        available_ram_gb = float(psutil.virtual_memory().available) / 1024**3
    except Exception:
        pass
    cpu_only_compact = str(hardware_mode or "cpu").casefold() in {"cpu", "opencv", "onnxruntime-cpu"} and cpu_count <= 10
    # Resource pressure changes admission, thread count and cache only. The
    # reference Rev133 sampling contract is unchanged for the same request.
    return {
        **DEFAULT_POLICY.as_dict(),
        "duration_seconds": duration,
        "hardware_mode": str(hardware_mode or "cpu").lower(),
        "feature_fps": round(feature_fps, 4),
        "feature_width": feature_width,
        "detector_fps": round(detector_fps, 4),
        "audit_fps": audit_fps,
        "focused_detection_base_samples": 30,
        "resource_profile": "cpu_only_8core_adaptive" if cpu_only_compact else profile,
        "cpu_load_at_planning": round(cpu_percent, 1),
        "available_ram_gb_at_planning": round(available_ram_gb, 2),
        "adaptive_throttling": False,
        "duration_adaptive_detector_sampling": True,
        "sampling_quality_profile": "balanced_precision_2fps_feature_duration_adaptive_detector",
        "sampling_note": "Full-video feature coverage remains at 2 FPS. The global detector pass uses coarse full-coverage tiles at a duration-aware cadence; the top candidates still receive dense full-tile focused detection and exhaustive native-frame quality auditing in PASS 5.",
        "resource_strategy": "admission_not_quality_reduction",
        "policy_version": "dvp.adaptive-sampling.v6-coarse-global-full-focus",
    }


def focused_sample_fractions(samples: int = 3) -> tuple[float, ...]:
    """Return temporally separated, representative positions within a candidate."""
    count = max(2, min(3, int(samples or 3)))
    if count == 2:
        return (0.20, 0.80)
    return (0.15, 0.50, 0.85)


def candidate_needs_refinement(candidate: dict[str, Any]) -> tuple[bool, str]:
    """Only explicit uncertainty signals trigger extra focused samples."""
    features = candidate.get("features") if isinstance(candidate.get("features"), dict) else {}
    raw_flags = candidate.get("quality_flags") or features.get("quality_flags") or []
    if isinstance(raw_flags, str):
        raw_flags = [raw_flags]
    flags = set(str(x).strip().upper() for x in raw_flags)
    explicit = bool(
        candidate.get("focused_detection_uncertain")
        or features.get("focused_detection_uncertain")
        or candidate.get("tracking_discontinuity")
        or features.get("tracking_discontinuity")
    )
    risk_keys = ("occlusion_detected", "scene_change_near_boundary",
                 "detection_conflict", "motion_unstable")
    explicit = explicit or any(bool(candidate.get(k) or features.get(k)) for k in risk_keys)
    risk_flags = {"OCCLUSION", "DETECTION_CONFLICT", "TRACK_DISCONTINUITY",
                  "SCENE_CHANGE_BOUNDARY", "MOTION_UNSTABLE"}
    if explicit or flags.intersection(risk_flags):
        return True, "explicit_uncertainty_or_temporal_risk"
    return False, ""


def trimmer_detector_policy(duration_seconds: float, requested_fps: float, profile: str,
                            hardware_mode: str = "cpu") -> dict:
    """Use cheap coarse discovery globally, then retain dense full-resolution candidate verification.

    The prior 0.7 FPS full-tile scan performed hundreds of expensive tiled inferences
    before the focused pass.  Coarse mode still covers the whole source frame but caps
    global tiles (4 for <=1440p, 8 for larger aerial frames); PASS 2 retains the original
    full detector tile budget for selected candidates and PASS 5 remains exhaustive.
    """
    import math
    duration = max(1.0, float(duration_seconds))
    requested = min(1.0, max(0.05, float(requested_fps)))
    hardware = str(hardware_mode or "cpu").casefold()
    if hardware in {"cuda", "gpu", "directml", "mps"}:
        cap = 0.50 if duration >= 600 else 0.55 if duration >= 180 else 0.80
    else:
        cap = 0.12 if duration >= 600 else 0.22 if duration >= 180 else 0.35
    fps = min(requested, cap)
    # Retired sparse profile is intentionally normalized even for stale callers.
    profile = "reference_coarse_global_full_focus"
    return {"profile": profile, "detector_fps": round(fps, 4),
            "estimated_scan_inferences": math.ceil(duration * fps),
            "global_detection_mode": "coarse_full_coverage_tiles",
            "coarse_tile_budget": "4 (<=1440p), 8 (>1440p)",
            "focused_detection_mode": "full_tile_coverage",
            "focused_candidates_max": 10, "focused_samples_per_candidate": 3,
            "max_refinement_samples_per_candidate": 2,
            "quality_audit_unchanged": True,
            "policy_note": "Only global discovery is coarsened; selected candidates retain dense full-tile detection and PASS-5 native-frame audit."}
