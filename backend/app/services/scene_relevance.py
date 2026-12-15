"""Template-aware evidence scoring for surveillance/drone editing candidates.

The module combines grounded COCO object detections and ImageNet scene/object
classification labels. It deliberately does not claim GPS or exact landmark
recognition. Strong out-of-scope landscape evidence can reject a candidate;
missing evidence only lowers its ranking and sends it to operator review.
"""
from __future__ import annotations

from typing import Any


SCENIC_LABEL_TERMS = (
    "mountain", "alp", "valley", "volcano", "cliff", "promontory", "lakeside",
    "lakeshore", "seashore", "ocean", "coral reef", "waterfall", "geyser",
    "rainforest", "forest", "grove", "woodland", "conifer", "pine tree", "redwood",
    "sequoia", "tree", "meadow", "prairie", "sandbar", "beach", "coast", "glacier",
    "mount", "peak", "hill", "desert", "canyon", "iceberg", "lakeside", "snowfield",
    "coral", "volcanic", "natural landscape", "countryside", "wilderness", "national park",
    "sunset", "sunrise", "cloud", "clouded sky", "sky", "landscape", "mountain range",
    "mountainous", "forest path", "forest road", "tree canopy", "wooded area", "rural area",
    "ice field", "snowy mountain", "rock face", "cliff dwelling",
)

CLASSIFIER_GROUP_TERMS = {
    "vehicle": (
        "car", "taxi", "cab", "bus", "minibus", "school bus", "truck", "pickup",
        "jeep", "van", "limousine", "sports car", "tow truck", "trailer", "ambulance",
        "fire engine", "police van", "garbage truck", "moving van", "racer", "convertible",
        "streetcar", "trolleybus", "motor scooter", "motorcycle", "minivan",
    ),
    "person": ("person", "pedestrian", "bridegroom", "worker", "scuba diver", "man", "woman"),
    "boat": ("boat", "speedboat", "lifeboat", "container ship", "liner", "pirate ship", "dock", "pier"),
    "train": ("train", "locomotive", "freight car", "passenger car", "streetcar"),
    "bus": ("bus", "minibus", "school bus", "trolleybus"),
    "harbor": ("harbor", "dock", "pier", "shipyard"),
    "large_vehicle": ("large-vehicle", "large vehicle", "truck", "bus"),
    "small_vehicle": ("small-vehicle", "small vehicle", "car", "van"),
    "bridge": ("bridge", "overpass", "viaduct"),
    "roundabout": ("roundabout", "traffic circle"),
}


def _clamp(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            return default
        return max(0.0, min(1.0, number))
    except (TypeError, ValueError, OverflowError):
        return default


def _group_score(values: list[dict], group: str) -> float:
    if not values:
        return 0.0
    counts = [_clamp_count(row.get(group, 0)) for row in values]
    present = sum(1 for count in counts if count > 0) / max(1, len(counts))
    density = sum(min(1.0, count / (2.0 if group == "vehicle" else 1.5)) for count in counts) / max(1, len(counts))
    return max(0.0, min(1.0, 0.68 * present + 0.32 * density))


def _clamp_count(value: Any) -> float:
    try:
        return max(0.0, min(30.0, float(value)))
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _mean_metric(values: list[dict], key: str) -> float | None:
    found = []
    for row in values:
        value = row.get(key)
        try:
            number = float(value)
            if number == number and number not in (float("inf"), float("-inf")):
                found.append(max(0.0, min(1.0, number)))
        except (TypeError, ValueError, OverflowError):
            continue
    return sum(found) / len(found) if found else None


def _behavior_score(values: list[dict], profile: dict, group_scores: dict) -> float | None:
    behavior = str(profile.get("behavior") or "").casefold()
    stationary = _mean_metric(values, "stationary_vehicle_fraction")
    moving = _mean_metric(values, "moving_vehicle_fraction")
    alignment = _mean_metric(values, "queue_alignment_score")
    if behavior in {"queue", "toll_gate_queue", "bottleneck_queue"}:
        parts = [(stationary, 0.52), (alignment, 0.18), (group_scores.get("vehicle", 0.0), 0.30)]
    elif behavior in {"parking_occupancy", "port_loading", "bus_yard"}:
        parts = [(stationary, 0.42), (group_scores.get("vehicle", 0.0), 0.34),
                 (max(group_scores.get("person", 0.0), group_scores.get("boat", 0.0), group_scores.get("bus", 0.0)), 0.24)]
    elif behavior in {"moving_flow", "dropoff", "market_activity"}:
        parts = [(moving, 0.32), (group_scores.get("vehicle", 0.0), 0.46),
                 (group_scores.get("person", 0.0), 0.22)]
    else:
        return None
    available = [(value, weight) for value, weight in parts if value is not None]
    if not available:
        return None
    weight_sum = sum(weight for _, weight in available)
    return max(0.0, min(1.0, sum(float(value) * weight for value, weight in available) / weight_sum))


def score_detector_evidence(frame_signals: list[dict] | None, profile: dict | None) -> dict | None:
    """Score template-point object evidence from per-frame COCO class counts."""
    if not frame_signals or not isinstance(profile, dict) or not profile.get("weights"):
        return None
    values = [row for row in frame_signals if isinstance(row, dict)]
    if not values:
        return None
    weights = profile.get("weights") or {}
    if not isinstance(weights, dict) or not weights:
        return None
    group_scores = {str(group): round(_group_score(values, str(group)), 4) for group in weights}
    weight_total = sum(max(0.0, float(weight)) for weight in weights.values()) or 1.0
    base = sum(group_scores[group] * max(0.0, float(weight)) for group, weight in weights.items()) / weight_total
    requirements = profile.get("required_groups") or []
    requirement_scores = []
    for alternatives in requirements:
        if not isinstance(alternatives, (list, tuple)) or not alternatives:
            continue
        requirement_scores.append(max((group_scores.get(str(group), 0.0) for group in alternatives), default=0.0))
    requirement_floor = min(requirement_scores) if requirement_scores else 1.0
    score = base * (0.35 + 0.65 * requirement_floor) if requirements else base
    behavior_score = _behavior_score(values, profile, group_scores)
    if behavior_score is not None:
        score = 0.78 * score + 0.22 * behavior_score
    coverage_values = [_clamp(row.get("target_coverage")) for row in values
                       if isinstance(row.get("target_coverage"), (int, float))]
    target_coverage = sum(coverage_values) / len(coverage_values) if coverage_values else None
    density_values = []
    for row in values:
        density = sum(_clamp_count(row.get(key, 0)) for key in weights)
        density_values.append(min(1.0, density / 8.0))
    density_score = sum(density_values) / len(density_values) if density_values else 0.0
    tracking_rows = [row for row in values if row.get("tracking_available")]
    return {
        "score": round(max(0.0, min(1.0, score)), 4),
        "group_scores": group_scores,
        "behavior_score": round(behavior_score, 4) if behavior_score is not None else None,
        "behavior": profile.get("behavior"),
        "density_score": round(density_score, 4),
        "stationary_vehicle_fraction": round(_mean_metric(values, "stationary_vehicle_fraction") or 0.0, 4),
        "moving_vehicle_fraction": round(_mean_metric(values, "moving_vehicle_fraction") or 0.0, 4),
        "queue_alignment_score": round(_mean_metric(values, "queue_alignment_score") or 0.0, 4),
        "tracking_available": bool(tracking_rows),
        "target_coverage": round(target_coverage, 6) if target_coverage is not None else None,
        "required_group_scores": [round(x, 4) for x in requirement_scores],
        "frames_with_detector": len(values),
        "frames_with_target_objects": sum(1 for row in values if any(_clamp_count(row.get(k)) > 0 for k in weights)),
        "model": "COCO object + tracking evidence",
    }


def score_imagenet_evidence(categories: list[dict] | None, profile: dict | None) -> dict | None:
    """Weak scene/object evidence from MobileNetV3 ImageNet top classes.

    ImageNet categories are generic labels, not exact template/landmark classes.
    They only support ranking and scenic-outlier rejection when confidence is strong.
    """
    if not categories or not isinstance(profile, dict):
        return None
    normalized = []
    for row in categories:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or "").casefold().strip()
        score = _clamp(row.get("probability", row.get("score", 0.0)))
        if label:
            normalized.append((label, score))
    if not normalized:
        return None
    weights = profile.get("weights") or {}
    groups = set(str(x) for x in weights)
    positive_terms = set()
    for group in groups:
        positive_terms.update(CLASSIFIER_GROUP_TERMS.get(group, ()))
    # Point-specific generic ImageNet cues supplement COCO object classes. They are
    # weak context cues, not proof of a named gate, ticket window, or exact facility.
    positive_terms.update(str(term).casefold().strip() for term in (profile.get("classifier_terms") or []) if str(term).strip())
    target_prob = sum(prob for label, prob in normalized if any(term in label for term in positive_terms))
    scenic_prob = sum(prob for label, prob in normalized if any(term in label for term in SCENIC_LABEL_TERMS))
    target_prob = min(1.0, target_prob)
    scenic_prob = min(1.0, scenic_prob)
    score = max(0.0, min(1.0, 0.10 + 2.25 * target_prob - 1.05 * scenic_prob))
    matched = [label for label, prob in normalized if prob >= 0.08 and any(term in label for term in positive_terms)]
    scenic = [label for label, prob in normalized if prob >= 0.08 and any(term in label for term in SCENIC_LABEL_TERMS)]
    return {
        "score": round(score, 4),
        "target_probability": round(target_prob, 4),
        "scenic_probability": round(scenic_prob, 4),
        "matched_categories": matched[:8],
        "scenic_categories": scenic[:8],
        "top_categories": [{"label": label, "probability": round(prob, 4)} for label, prob in normalized[:8]],
        "model": "MobileNetV3-Small/ImageNet-1K",
    }


def score_color_scene_evidence(color: dict | None) -> dict | None:
    """Coarse offline landscape cue from HSV ratios; never treated as target proof."""
    if not isinstance(color, dict):
        return None
    green = _clamp(color.get("green_fraction"))
    blue = _clamp(color.get("blue_fraction"))
    # Green-heavy frames commonly indicate canopy/forest; blue-heavy frames may be
    # open sea/sky. The combined cue is deliberately conservative and only supports
    # rejection when object/classifier evidence also says the target is absent.
    landscape = min(1.0, 1.25 * green + 0.78 * blue)
    return {"landscape_probability": round(landscape, 4), "green_fraction": round(green, 4),
            "blue_fraction": round(blue, 4), "model": "OpenCV HSV coarse scenery cue"}


def combine_target_evidence(detector: dict | None, classifier: dict | None,
                            color: dict | None = None) -> dict | None:
    color_evidence = score_color_scene_evidence(color)
    if detector is None and classifier is None and color_evidence is None:
        return None
    detector_score = _clamp((detector or {}).get("score")) if detector else None
    classifier_score = _clamp((classifier or {}).get("score")) if classifier else None
    active_scores = []
    if detector_score is not None:
        active_scores.append((detector_score, 0.68 if classifier_score is not None else 0.76))
    if classifier_score is not None:
        active_scores.append((classifier_score, 0.32 if detector_score is not None else 0.35))
    if active_scores:
        total_weight = sum(weight for _, weight in active_scores)
        score = sum(value * weight for value, weight in active_scores) / max(1e-9, total_weight)
    else:
        score = 0.0
    target_prob = _clamp((classifier or {}).get("target_probability")) if classifier else 0.0
    classifier_scenic = _clamp((classifier or {}).get("scenic_probability")) if classifier else 0.0
    color_scenic = _clamp((color_evidence or {}).get("landscape_probability")) if color_evidence else 0.0
    scenic_prob = max(classifier_scenic, color_scenic)
    object_score = detector_score if detector_score is not None else None
    target_coverage = _clamp((detector or {}).get("target_coverage")) if detector and (detector or {}).get("target_coverage") is not None else None
    # A single tiny detected object must not legitimize a frame dominated by mountains
    # or tree canopy. Distant vehicles remain usable when the classifier also recognizes
    # the road/terminal scene; otherwise weak pixel coverage is treated as insufficient.
    weak_object_coverage = target_coverage is not None and target_coverage < 0.0008
    lack_substantial_target = (object_score is None or object_score < 0.22 or weak_object_coverage)
    # Hard wrong-area decisions require strong classifier-backed landscape
    # evidence; coarse colour alone (sea/sky/trees) is not enough to reject.
    scenic_conflict = bool(classifier_scenic >= 0.66 and target_prob < 0.12 and lack_substantial_target)

    # Primary confirmation combines a target-context classifier with object evidence.
    # If semantic models are absent, a stricter temporal fallback may confirm only
    # the transport-scene category after repeated target groups and tracking/coverage;
    # neither path claims exact landmark/GPS identity. A scalar COCO score alone stays
    # review-only.
    classifier_context_ok = bool(
        classifier_score is not None and classifier_score >= 0.48
        and target_prob >= 0.16 and classifier_scenic < 0.66
    )
    detector_context_ok = bool(
        detector_score is not None and detector_score >= 0.22
        and not weak_object_coverage
    )

    # A missing ImageNet/local-Vision model must not make every otherwise-good
    # transport clip unusable.  The fallback is deliberately stricter than a
    # scalar COCO score: it requires repeated target classes across independent
    # timestamps, all configured required object groups, and temporal tracking
    # (or materially visible target pixels).  This confirms a transport-scene
    # category only; it is NOT exact landmark/GPS recognition.
    frames_with_detector = max(0, int((detector or {}).get("frames_with_detector") or 0))
    frames_with_target = max(0, int((detector or {}).get("frames_with_target_objects") or 0))
    target_frame_ratio = (frames_with_target / frames_with_detector) if frames_with_detector else 0.0
    required_scores = [
        _clamp(value) for value in ((detector or {}).get("required_group_scores") or [])
    ]
    required_groups_ok = bool(not required_scores or all(value >= 0.20 for value in required_scores))
    detector_coverage = (detector or {}).get("target_coverage") if detector else None
    try:
        detector_coverage = float(detector_coverage) if detector_coverage is not None else None
    except (TypeError, ValueError, OverflowError):
        detector_coverage = None
    tracking_ok = bool((detector or {}).get("tracking_available"))
    coverage_ok = bool(
        (detector_coverage is not None and detector_coverage >= 0.0008)
        or (tracking_ok and target_frame_ratio >= 0.75)
    )
    detector_temporal_context_ok = bool(
        detector_score is not None and detector_score >= 0.56
        and frames_with_detector >= 3 and frames_with_target >= 3
        and target_frame_ratio >= 0.60 and required_groups_ok
        and coverage_ok
    )

    area_confirmed = bool(not scenic_conflict and classifier_context_ok and detector_context_ok)
    detector_temporal_confirmed = bool(
        not area_confirmed and not scenic_conflict
        and classifier_context_ok is False and detector_temporal_context_ok
    )
    state = ("rejected_wrong_area" if scenic_conflict else
             "matched_by_pretrained_scene" if area_confirmed else
             "matched_by_detector_temporal" if detector_temporal_confirmed else
             "needs_operator_review")
    if scenic_conflict:
        reason = "Frame didominasi kategori lanskap di luar target template tanpa objek target yang terdeteksi."
    elif area_confirmed:
        reason = "Bukti adegan target dan objek transportasi saling mendukung; area template dapat dikonfirmasi untuk seleksi otomatis."
    elif detector_temporal_confirmed:
        reason = ("Model semantik tidak tersedia; kelas objek target muncul berulang pada beberapa timestamp, "
                  "kelompok objek wajib terpenuhi, dan bukti tracking/cakupan mendukung kategori adegan transportasi. "
                  "Konfirmasi ini bukan identifikasi landmark atau GPS.")
    elif detector_score is not None and classifier_score is None:
        reason = "Objek transportasi terdeteksi, tetapi bukti temporal/kelompok objek belum cukup untuk konfirmasi area; kandidat hanya untuk review operator."
    else:
        reason = "Bukti target belum memenuhi kombinasi konteks adegan dan objek; kandidat perlu review operator."
    return {
        "score": round(score, 4),
        "detector_score": round(detector_score, 4) if detector_score is not None else None,
        "target_coverage": round(target_coverage, 6) if target_coverage is not None else None,
        "classifier_score": round(classifier_score, 4) if classifier_score is not None else None,
        "target_probability": round(target_prob, 4),
        "scenic_probability": round(scenic_prob, 4),
        "matched_categories": (classifier or {}).get("matched_categories", []),
        "scenic_categories": (classifier or {}).get("scenic_categories", []),
        "detector_evidence": detector,
        "classifier_evidence": classifier,
        "color_scene_evidence": color_evidence,
        "state": state,
        "area_confirmation": bool(area_confirmed or detector_temporal_confirmed),
        "classifier_context_confirmed": bool(classifier_context_ok),
        "detector_object_evidence_confirmed": bool(detector_context_ok),
        "detector_temporal_context_confirmed": bool(detector_temporal_confirmed),
        "target_frame_ratio": round(target_frame_ratio, 4),
        "required_group_scores": required_scores,
        "reason": reason,
        "match_scope": "transport_scene_category_not_exact_landmark",
        "is_exact_landmark_detection": False,
    }


def target_scene_confirms_area(fit: dict | None, *, minimum_score: float = 0.58) -> bool:
    """Return True only when the evidence explicitly satisfies the area gate.

    A high scalar detector score is not proof that a video belongs to a particular
    port, station, toll gate, terminal, or road-monitoring point. Automatic release
    requires either classifier + object corroboration, or the stricter temporal
    fallback with repeated required object groups and tracking/coverage. The fallback
    confirms a transport-scene category only, not an exact landmark/GPS position.
    Strong local-Vision matching remains a separate accepted confirmation path.
    """
    if not isinstance(fit, dict):
        return False
    state = str(fit.get("state") or "")
    if state == "matched_by_local_vision":
        try:
            return float(fit.get("score") or 0.0) >= 0.70
        except (TypeError, ValueError, OverflowError):
            return False
    try:
        score = float(fit.get("score"))
    except (TypeError, ValueError, OverflowError):
        return False
    if state == "matched_by_detector_temporal":
        # A detector-only fallback needs a higher score than the two-model path.
        return bool(fit.get("area_confirmation") is True
                    and fit.get("detector_temporal_context_confirmed") is True
                    and score >= max(0.62, float(minimum_score)))
    return bool(state == "matched_by_pretrained_scene"
                and fit.get("area_confirmation") is True and score >= float(minimum_score))
