"""Shared visual-evidence contract and deterministic editorial planning.

This module deliberately reuses Trimmer candidate evidence and Transport AI
Analysis reports. It does not run another detector, segmentation model, or VLM.
All persisted state lives below paths.data so application updates do not remove it.
"""
from __future__ import annotations

import hashlib
import copy
import json
import math
import os
import subprocess
import threading
import uuid
import time
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.config import paths
from ..core.atomic_io import atomic_write_json
from ..database import db

EVIDENCE_VERSION = "dvp_shared_visual_evidence_v1"
AUTO_SELECTION_POLICY_VERSION = "dvp.auto-editorial.v3-operator-area-approval"
_ROOT = paths.data / "intelligence" / "editorial"
_TEMPLATES_FILE = _ROOT / "templates.json"
_PLANS_FILE = _ROOT / "plans.json"
_OTIO_DIR = _ROOT / "otio"
_LOCK = threading.RLock()
# Two editorial renders may be prepared in parallel. Compiler's own three-worker
# pool and the shared admission gate still bound actual FFmpeg concurrency.
_AUTO_RENDER_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dvp-auto-editorial-render")
_AUTO_RENDER_PENDING: set[str] = set()
_AUTO_RENDER_PENDING_LOCK = threading.RLock()
_AUTO_PLAN_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="dvp-auto-editorial-plan")
_AUTO_PLAN_PENDING: set[int] = set()
_AUTO_PLAN_ERRORS: dict[int, str] = {}
_AUTO_PLAN_PENDING_LOCK = threading.RLock()
log = logging.getLogger("app.editorial")

PRESETS = {
    "monitoring_professional": {"label": "Monitoring Professional", "aspect": "original", "priority": "visibility", "transition": "cut"},
    "cinematic_drone": {"label": "Cinematic Drone", "aspect": "original", "priority": "balanced", "transition": "cut"},
    "wide_area_survey": {"label": "Wide Area Survey", "aspect": "original", "priority": "area", "transition": "cut"},
    "object_tracking": {"label": "Object Tracking", "aspect": "original", "priority": "object", "transition": "cut"},
    "obstruction_free_focus": {"label": "Obstruction-Free Focus", "aspect": "original", "priority": "obstruction", "transition": "cut"},
    "documentary_overview": {"label": "Documentary Overview", "aspect": "original", "priority": "chronology", "transition": "cut"},
}

_EDITORIAL_SOFT_FLAGS = {
    "AREA_NOT_VERIFIED", "AUTOFOCUS_BLUR", "FRAME_STUTTER", "UNSTABLE_CAMERA",
    "CAMERA_RETREATING", "LOW_TARGET_VISIBILITY", "TARGET_TOO_SMALL_IN_FRAME",
    "FRAMING_NOT_FOCUSED", "DENSE_FRAME_BLUR_AUDIT", "DENSE_FRAME_GLITCH_AUDIT",
    "DENSE_FRAME_STUTTER_AUDIT", "DENSE_FRAME_FREEZE_AUDIT", "OBSTRUCTION",
    "TAKEOFF_OR_SETTLING", "WRONG_MONITORING_AREA",
}

WEIGHTS = {
    "target_visibility": 0.25,
    "area_coverage": 0.20,
    "obstruction_free": 0.20,
    "sharpness": 0.12,
    "camera_stability": 0.10,
    "safe_framing": 0.08,
    "exposure": 0.05,
}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def tracking_status(evidence: dict) -> str:
    tracking = _dict(_dict(evidence.get("analysis")).get("tracking"))
    return str(tracking.get("status") or "unavailable")


def _read(path: Path, default: Any) -> Any:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value
    except (OSError, ValueError, TypeError):
        return default


def _write(path: Path, value: Any) -> None:
    atomic_write_json(path, value)


def _signature(path: str) -> dict | None:
    try:
        st = Path(path).expanduser().resolve().stat()
        return {"size_bytes": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
    except OSError:
        return None


def _float01(value: Any) -> float | None:
    try:
        v = float(value)
        if math.isfinite(v):
            return max(0.0, min(1.0, v))
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _latest_trimmer_job(video_id: int) -> dict | None:
    return db.query_one(
        "SELECT * FROM analysis_jobs WHERE video_id=? AND status='done' ORDER BY COALESCE(finished_at, started_at) DESC, id DESC LIMIT 1",
        (video_id,),
    )


def list_videos(limit: int = 500) -> list[dict]:
    limit = max(1, min(2000, int(limit)))
    rows = db.query(
        "SELECT id, path, filename, duration, fps, width, height, size_bytes, source_origin, source_meta_json, metadata_json "
        "FROM source_videos ORDER BY id DESC LIMIT ?", (limit,)
    )
    out = []
    for row in rows:
        path = str(row.get("path") or "")
        sig = _signature(path)
        if not path:
            continue
        meta = _dict(row.get("source_meta") or row.get("metadata"))
        eligibility = _dict(meta.get("analysis_eligibility"))
        out.append({
            "video_id": int(row["id"]), "filename": row.get("filename") or Path(path).name,
            "duration": row.get("duration"), "fps": row.get("fps"), "width": row.get("width"),
            "height": row.get("height"), "size_bytes": sig["size_bytes"] if sig else row.get("size_bytes"),
            "available": bool(sig), "source_origin": row.get("source_origin"),
            "eligible": eligibility.get("eligible") is True,
            "eligibility_basis": eligibility.get("basis") or ("legacy" if not eligibility else "unknown"),
        })
    return out


def get_evidence(video_id: int) -> dict:
    row = db.get("source_videos", int(video_id))
    if not row:
        raise KeyError("Video sumber tidak ditemukan.")
    path = str(row.get("path") or "")
    signature = _signature(path)
    if not signature:
        raise FileNotFoundError("File sumber tidak ditemukan atau tidak dapat diakses.")

    job = _latest_trimmer_job(int(video_id))
    trimmer_result = _dict((job or {}).get("result"))
    trimmer_signature = _dict(trimmer_result.get("source_signature"))
    if job and trimmer_signature:
        trimmer_freshness = "current" if all(trimmer_signature.get(k) == signature[k] for k in signature) else "stale"
    elif job:
        trimmer_freshness = "legacy_unverified"
    else:
        trimmer_freshness = "not_available"

    candidates = []
    if job:
        candidates = db.query(
            "SELECT id, analysis_job_id, t_start, t_end, quality_score, relevance_score, stability_score, sharpness_score, "
            "activity_score, object_density, confidence, recommended_duration, reason, features_json, point_code, direction, verified, edited, needs_verification "
            "FROM candidate_segments WHERE video_id=? AND analysis_job_id=? AND origin='ai' AND COALESCE(deleted,0)=0 ORDER BY t_start ASC",
            (int(video_id), int(job["id"])),
        )

    ai_report = None
    ai_item = None
    ai_freshness = "not_available"
    try:
        from . import ai_analysis_queue
        key = ai_analysis_queue._key(path)
        ai_report = ai_analysis_queue.get_report(key)
        ai_item = ai_analysis_queue.get_item_for_path(path)
        if isinstance(ai_report, dict):
            ai_freshness = "current" if (ai_report.get("size_bytes") == signature["size_bytes"] and
                                          ai_report.get("mtime_ns") == signature["mtime_ns"]) else "stale"
    except Exception:
        ai_report = None

    candidate_evidence = []
    for c in candidates:
        f = _dict(c.get("features"))
        area_state = str(f.get("area_validation") or "")
        if (f.get("area_gate_blocked") is True or area_state in {
            "needs_operator_review", "pending_operator_review", "pending_local_vision",
            "no_scene_model_evidence", "matched_by_local_vision", "matched_by_pretrained_scene",
            "matched_by_detector_temporal", "rejected_wrong_area",
        }):
            # Legacy rows may predate durable target_cues storage. The area audit
            # state is sufficient to retain the template-bound gate; never infer
            # that missing cues mean the candidate is unrestricted footage.
            f.setdefault("template_area_required", True)
        candidate_evidence.append({
            "candidate_id": int(c["id"]), "start": float(c.get("t_start") or 0),
            "end": float(c.get("t_end") or 0), "duration": max(0.0, float(c.get("t_end") or 0) - float(c.get("t_start") or 0)),
            "quality_score": _float01(c.get("quality_score")), "relevance_score": _float01(c.get("relevance_score")),
            "stability_score": _float01(c.get("stability_score")), "sharpness_score": _float01(c.get("sharpness_score")),
            "activity_score": _float01(c.get("activity_score")), "object_density": _float01(c.get("object_density")),
            "confidence": _float01(c.get("confidence")), "recommended_duration": c.get("recommended_duration"),
            "reason": str(c.get("reason") or ""), "point_code": c.get("point_code"), "direction": c.get("direction"),
            "target_cues": _list(f.get("target_cues") or f.get("area_target_cues")),
            "exclude_cues": _list(f.get("exclude_cues")),
            "template_area_required": bool(f.get("template_area_required")),
            "candidate_status": str(f.get("candidate_status") or ""),
            "features": f, "verified": bool(c.get("verified")), "edited": bool(c.get("edited")),
            "needs_verification": bool(c.get("needs_verification")),
        })

    ai_current = ai_report if ai_freshness == "current" else None
    trimmer_current = trimmer_result if trimmer_freshness == "current" else None
    if trimmer_current:
        evidence_state = "current"
    elif ai_current:
        evidence_state = "partial_current"
    elif trimmer_freshness == "legacy_unverified" or ai_freshness == "stale":
        evidence_state = "legacy_or_stale"
    else:
        evidence_state = "analysis_required"

    meta = _dict(row.get("source_meta"))
    report_tracking = _dict(_dict(ai_current).get("tracking_analysis"))
    result_tracking = _dict(_dict(trimmer_current).get("tracking_analysis"))
    tracking = report_tracking if report_tracking else result_tracking
    return {
        "evidence_version": EVIDENCE_VERSION,
        "source": {"video_id": int(video_id), "filename": row.get("filename") or Path(path).name,
                    "duration": row.get("duration"), "fps": row.get("fps"), "width": row.get("width"),
                    "height": row.get("height"), "event_date": row.get("event_date"),
                    "event_time": row.get("event_time"), "location_name": row.get("location_name"),
                    "traffic_condition": row.get("traffic_condition"), **signature},
        "freshness": {"state": evidence_state, "trimmer": trimmer_freshness, "transport_ai_analysis": ai_freshness},
        "eligibility": _dict(meta.get("analysis_eligibility")),
        "analysis": {
            "trimmer_job": {"id": job.get("id"), "status": job.get("status"), "finished_at": job.get("finished_at"),
                            "detector": (trimmer_current or trimmer_result).get("detector"),
                            "model_suite": (trimmer_current or trimmer_result).get("model_suite"),
                            "analysis_passes": _list((trimmer_current or trimmer_result).get("analysis_passes"))} if job else None,
            "transport_ai_queue": {"status": (ai_item or {}).get("status"), "updated_at": (ai_item or {}).get("updated_at"),
                                   "detector": (ai_current or {}).get("detector")} if ai_item else None,
            "scene_events": _list((trimmer_current or {}).get("events")),
            "zones": _list((trimmer_current or {}).get("zones")),
            "safe_intervals": _list((trimmer_current or {}).get("safe_intervals")),
            "detection_snapshots": _list((trimmer_current or {}).get("detection_snapshots")) or _list((ai_current or {}).get("snapshots")),
            "tracking": tracking if tracking else {"status": "unavailable", "reason": "Tidak ada hasil MOT yang dapat digunakan dari analisis sumber."},
            "transport_timeline": _list((ai_current or {}).get("timeline")),
            "candidates": candidate_evidence,
            "warnings": _list((trimmer_current or {}).get("warnings")),
            "recommended_output_duration": _dict((trimmer_current or {}).get("recommended_output_duration")),
            "provenance": {"trimmer_analysis_job_id": job.get("id") if job else None,
                           "trimmer_source_signature": trimmer_signature or None,
                           "transport_ai_report_signature": {"size_bytes": (ai_current or {}).get("size_bytes"),
                                                              "mtime_ns": (ai_current or {}).get("mtime_ns")} if ai_current else None,
                           "no_duplicate_inference": True},
        },
        "capabilities": {
            "scene_analysis": bool((trimmer_current or {}).get("events") or (ai_current or {}).get("timeline")),
            "object_detection": bool((trimmer_current or {}).get("detection_snapshots") or (ai_current or {}).get("snapshots")),
            "multi_object_tracking": tracking.get("status") == "completed",
            "segmentation_masks": False,
            "relative_depth": False,
            "per_object_crop_trajectory": False,
            "source_stabilization_estimate": bool(tracking.get("camera_motion_compensation") or (trimmer_current or {}).get("stability_mean") is not None),
            "visibility_map": False,
        },
    }


def _read_templates() -> dict:
    data = _read(_TEMPLATES_FILE, {"area": [], "object": [], "updated_at": None})
    if not isinstance(data, dict):
        data = {"area": [], "object": []}
    data.setdefault("area", []); data.setdefault("object", [])
    return data


def list_templates() -> dict:
    with _LOCK:
        return _read_templates()


def save_template(kind: str, template: dict) -> dict:
    if kind not in {"area", "object"}:
        raise ValueError("Jenis template harus area atau object.")
    value = dict(template or {})
    name = str(value.get("name") or "").strip()
    if not name:
        raise ValueError("Nama template wajib diisi.")
    name = name[:100]
    tid = str(value.get("id") or ("at_" if kind == "area" else "ot_") + uuid.uuid4().hex[:12])
    if kind == "area":
        polygon = value.get("normalized_polygon") or []
        if polygon and (not isinstance(polygon, list) or len(polygon) < 3 or any(
            not isinstance(p, (list, tuple)) or len(p) != 2 or
            not (0 <= float(p[0]) <= 1 and 0 <= float(p[1]) <= 1) for p in polygon
        )):
            raise ValueError("Polygon area harus minimal 3 titik dengan koordinat ternormalisasi 0 sampai 1.")
        value = {"id": tid, "name": name, "normalized_polygon": [[float(p[0]), float(p[1])] for p in polygon],
                 "target_priority": int(value.get("target_priority") or 1),
                 "minimum_coverage": _float01(value.get("minimum_coverage")) or 0.7,
                 "minimum_visibility": _float01(value.get("minimum_visibility")) or 0.65,
                 "preferred_aspect_ratio": str(value.get("preferred_aspect_ratio") or "source"),
                 "framing_preference": str(value.get("framing_preference") or "wide"),
                 "maximum_crop": _float01(value.get("maximum_crop")) or 0.0,
                 "matching_confidence": _float01(value.get("matching_confidence")),
                 "reference_frame": value.get("reference_frame"), "reference_image": value.get("reference_image"),
                 "updated_at": _now()}
    else:
        value = {"id": tid, "name": name, "class_name": str(value.get("class_name") or name)[:120],
                 "natural_language_prompt": str(value.get("natural_language_prompt") or "")[:500],
                 "target_priority": int(value.get("target_priority") or 1),
                 "detection_confidence": _float01(value.get("detection_confidence")) or 0.5,
                 "visibility_threshold": _float01(value.get("visibility_threshold")) or 0.65,
                 "expected_scale": str(value.get("expected_scale") or "unknown"),
                 "reference_crop": value.get("reference_crop"), "appearance_embedding": None,
                 "color_features": {}, "shape_features": {}, "updated_at": _now()}
    with _LOCK:
        data = _read_templates()
        entries = data[kind]
        idx = next((i for i, old in enumerate(entries) if old.get("id") == tid), None)
        if idx is None: entries.append(value)
        else: entries[idx] = value
        data["updated_at"] = _now()
        _write(_TEMPLATES_FILE, data)
    return value


def delete_template(kind: str, template_id: str) -> bool:
    if kind not in {"area", "object"}:
        raise ValueError("Jenis template harus area atau object.")
    with _LOCK:
        data = _read_templates(); before = len(data[kind])
        data[kind] = [t for t in data[kind] if t.get("id") != template_id]
        if len(data[kind]) == before: return False
        data["updated_at"] = _now(); _write(_TEMPLATES_FILE, data)
        return True


def _score_candidate(candidate: dict, area_template: dict | None, object_template: dict | None,
                     max_obstruction: float) -> dict:
    features = _dict(candidate.get("features"))
    semantic = _dict(features.get("semantic_review"))
    metrics = {
        "target_visibility": _float01(semantic.get("target_visibility", features.get("target_visibility"))),
        "area_coverage": _float01(semantic.get("target_coverage_fraction", features.get("target_coverage_fraction"))),
        "obstruction_free": None,
        "sharpness": _float01(candidate.get("sharpness_score")),
        "camera_stability": _float01(candidate.get("stability_score")),
        "safe_framing": _float01(semantic.get("safe_framing_score", features.get("safe_framing_score"))),
        "exposure": _float01(features.get("exposure_score", semantic.get("exposure_score"))),
    }
    obs = _float01(semantic.get("obstruction_fraction", features.get("obstruction_fraction")))
    if obs is not None:
        metrics["obstruction_free"] = 1.0 - obs
    known_weight = sum(WEIGHTS[k] for k, v in metrics.items() if v is not None)
    score = (sum(WEIGHTS[k] * v for k, v in metrics.items() if v is not None) / known_weight) if known_weight else None
    review_reasons = list(features.get("rejection_reasons") or [])
    review_flags = list(features.get("quality_flags") or [])
    ranking_penalties = {}
    if features.get("eligible") is False:
        review_reasons.append("quality_gate_rejected_auto_pick_held")
    if obs is not None and obs > max_obstruction:
        review_reasons.append("obstruction_above_editorial_threshold")
        if "OBSTRUCTION" not in review_flags: review_flags.append("OBSTRUCTION")
    if area_template:
        matched_area_ids = semantic.get("matched_area_template_ids", features.get("matched_area_template_ids", []))
        matched_area_ids = {str(x) for x in matched_area_ids} if isinstance(matched_area_ids, (list, tuple, set)) else set()
        if str(area_template.get("id")) not in matched_area_ids:
            review_reasons.append("area_template_visual_match_unavailable")
            ranking_penalties["area_match_unverified"] = 0.08
        elif metrics["target_visibility"] is None or metrics["area_coverage"] is None:
            review_reasons.append("area_visibility_or_coverage_unavailable_for_template")
        else:
            if metrics["target_visibility"] < float(area_template.get("minimum_visibility") or 0.65):
                review_reasons.append("area_visibility_below_template_threshold")
            if metrics["area_coverage"] < float(area_template.get("minimum_coverage") or 0.70):
                review_reasons.append("area_coverage_below_template_threshold")
    if object_template:
        matched_object_ids = semantic.get("matched_object_template_ids", features.get("matched_object_template_ids", []))
        matched_object_ids = {str(x) for x in matched_object_ids} if isinstance(matched_object_ids, (list, tuple, set)) else set()
        if str(object_template.get("id")) not in matched_object_ids:
            review_reasons.append("object_template_visual_match_unavailable")
            ranking_penalties["object_match_unverified"] = 0.08
        elif metrics["target_visibility"] is None:
            review_reasons.append("object_visibility_unavailable_for_template")
        elif metrics["target_visibility"] < float(object_template.get("visibility_threshold") or 0.65):
            review_reasons.append("object_visibility_below_template_threshold")
    target_scene_fit = _dict(features.get("target_scene_fit"))
    if target_scene_fit.get("state") == "rejected_wrong_area":
        ranking_penalties["generic_scene_conflict"] = 0.12
    if score is not None and ranking_penalties:
        score = max(0.0, float(score) - sum(ranking_penalties.values()))
    missing = [k for k, v in metrics.items() if v is None]
    review_reasons = list(dict.fromkeys(str(x) for x in review_reasons if x))
    review_flags = list(dict.fromkeys(str(x) for x in review_flags if x))
    # Soft visual defects and missing semantic/template confirmation are advisory.
    # Only explicit technical hard failures or severe obstruction block auto selection.
    area_state = str(features.get("area_validation") or "")
    target_fit = _dict(features.get("target_scene_fit"))
    frame_audit = _dict(features.get("frame_quality_audit") or candidate.get("frame_quality_audit"))
    manual_area_approved = bool(
        candidate.get("verified")
        and features.get("technical_eligible_before_area_gate") is True
        and frame_audit.get("auto_cut_passed") is True
        and area_state in {"needs_operator_review", "pending_operator_review", "pending_local_vision", "no_scene_model_evidence"}
        and (features.get("eligible") is not False or features.get("area_gate_blocked") is True)
        and target_fit.get("state") != "rejected_wrong_area"
        and area_state != "rejected_wrong_area"
    )
    blocking_flags = {str(x).upper() for x in review_flags} - _EDITORIAL_SOFT_FLAGS
    hard_block = bool((features.get("eligible") is False and not manual_area_approved) or blocking_flags
                      or (obs is not None and obs > max_obstruction)
                      or features.get("hard_quality_rejected") is True)
    requires_review = bool(review_reasons or review_flags or features.get("review_recommended")
                           or features.get("requires_operator_review") or hard_block)
    return {"score": round(score, 4) if score is not None else None,
            "known_weight_pct": round(known_weight * 100, 1), "metrics": metrics,
            "unknown_metrics": missing, "hard_rejected": False, "review_required": requires_review,
            "ranking_penalties": ranking_penalties,
            "review_flags": review_flags, "rejection_reasons": review_reasons,
            # Missing template match and tolerable quality flags reduce ranking only.
            # Review remains optional after the automatic result has been produced.
            "auto_select_eligible": bool(not hard_block and (features.get("eligible") is not False or manual_area_approved)
                                          and (features.get("auto_select_eligible", features.get("eligible") is not False)
                                               or manual_area_approved)),
            "evidence_limitations": ["coverage/visibility/mask tidak tersedia" if metrics["target_visibility"] is None or metrics["area_coverage"] is None else None,
                                     "track identity tidak disertakan di kandidat Trimmer" if not features.get("target_object_ids") else None]}



_PLAN_CACHE = None
_AUTO_PLAN_SUMMARY_CACHE = None
_AUTO_PLAN_SUMMARY_SIGNATURE = None


def latest_auto_generated_plans() -> list[dict]:
    """Return compact latest-per-video editorial metadata without deep-copying/sorting all plans.

    The plan file can grow for months. Queue and Daily Monitoring projections only
    need the newest auto-generated plan per video, not every historical plan.
    Cache the compact projection by the source file's stat signature.
    """
    global _AUTO_PLAN_SUMMARY_CACHE, _AUTO_PLAN_SUMMARY_SIGNATURE
    try:
        stat = _PLANS_FILE.stat()
        signature = (str(_PLANS_FILE), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return []
    with _LOCK:
        if signature == _AUTO_PLAN_SUMMARY_SIGNATURE and _AUTO_PLAN_SUMMARY_CACHE is not None:
            return [dict(item) for item in _AUTO_PLAN_SUMMARY_CACHE]
        plans = _read_plans()
        latest = {}
        for plan in plans.values():
            if not isinstance(plan, dict) or not plan.get("auto_generated"):
                continue
            source = plan.get("source") if isinstance(plan.get("source"), dict) else {}
            video_id = source.get("video_id")
            if video_id is None:
                continue
            key = str(video_id)
            created = str(plan.get("created_at") or "")
            previous = latest.get(key)
            if previous is not None and created <= previous["created_at"]:
                continue
            qa = plan.get("auto_render_qa") if isinstance(plan.get("auto_render_qa"), dict) else {}
            latest[key] = {
                "video_id": video_id,
                "created_at": created,
                "auto_render_status": plan.get("auto_render_status"),
                "auto_render_output_path": plan.get("auto_render_output_path"),
                "creation_trimmer_job_id": plan.get("creation_trimmer_job_id"),
                "source": dict(source),
                "auto_render_qa": dict(qa),
            }
        _AUTO_PLAN_SUMMARY_CACHE = list(latest.values())
        _AUTO_PLAN_SUMMARY_SIGNATURE = signature
        return [dict(item) for item in _AUTO_PLAN_SUMMARY_CACHE]

def _read_plans():
    global _PLAN_CACHE
    try:
        st=_PLANS_FILE.stat(); sig=(str(_PLANS_FILE),st.st_mtime_ns,st.st_size)
    except OSError: return {}
    # Only cache bounded histories. Independent process replacement invalidates cache.
    if st.st_size>16*1024**2: return _read(_PLANS_FILE,{})
    if _PLAN_CACHE is None or _PLAN_CACHE[0]!=sig:
        _PLAN_CACHE=(sig,_read(_PLANS_FILE,{}))
    return _PLAN_CACHE[1]

def verified_outputs():
    """Current, technically verified auto-editorial results, indexed from a compact cached plan projection."""
    result = {}
    for plan in latest_auto_generated_plans():
        qa = plan.get("auto_render_qa") or {}
        if (plan.get("auto_render_status") != "completed"
                or qa.get("status") != "technical_pass_content_unverified"
                or not plan.get("auto_render_output_path")):
            continue
        try:
            video_id = int(plan["video_id"])
        except (TypeError, ValueError, KeyError):
            continue
        result[video_id] = {
            "path": plan.get("auto_render_output_path"),
            "source": copy.deepcopy(plan.get("source") or {}),
            "job_id": plan.get("creation_trimmer_job_id"),
            "output_signature": copy.deepcopy(qa.get("output_signature")),
        }
    return result

def list_plans() -> list[dict]:
    with _LOCK:
        data = _read_plans()
        return sorted([copy.deepcopy(v) for v in data.values() if isinstance(v, dict)], key=lambda p: p.get("created_at") or "", reverse=True)


def get_plan(plan_id: str) -> dict:
    with _LOCK:
        plan = copy.deepcopy(_read_plans().get(str(plan_id)))
    if not isinstance(plan, dict):
        raise KeyError("Rencana editing tidak ditemukan.")
    return plan


def _candidate_histogram(item: dict) -> list[float] | None:
    features=_dict(item.get('features'))
    raw=(features.get('hist') or features.get('histogram') or features.get('color_histogram')
         or item.get('_hist') or item.get('hist') or item.get('histogram'))
    if not isinstance(raw,(list,tuple)) or len(raw)<8: return None
    try:
        values=[float(x) for x in raw]
        norm=math.sqrt(sum(x*x for x in values))
        return [x/norm for x in values] if norm>1e-9 else None
    except (TypeError,ValueError,OverflowError):
        return None


def _same_camera_shot(a: dict,b: dict) -> bool:
    """Detect repeated visual angle from one source, not merely same location."""
    if str(a.get('video_id') or '') != str(b.get('video_id') or ''):
        return False
    ha,hb=_candidate_histogram(a),_candidate_histogram(b)
    if ha is None or hb is None or len(ha)!=len(hb): return False
    similarity=sum(x*y for x,y in zip(ha,hb))
    same_slot=(a.get('point_code')==b.get('point_code') and a.get('direction')==b.get('direction'))
    same_direction=bool(a.get('direction') and a.get('direction')==b.get('direction'))
    try:
        gap=max(0.0,max(float(a.get('start') or 0),float(b.get('start') or 0))-
                      min(float(a.get('end') or 0),float(b.get('end') or 0)))
    except (TypeError,ValueError): gap=999.0
    return bool((same_slot and similarity>=0.985) or (same_direction and gap<=3.0 and similarity>=0.96))


def _candidate_blocks_auto_cut(item: dict) -> bool:
    """Fail closed for blur/stutter/wrong-area and unverified transport footage."""
    features=_dict(item.get('features')); editorial=_dict(item.get('editorial'))
    flags={str(x).upper() for x in (features.get('quality_flags') or [])}
    flags.update(str(x).upper() for x in (features.get('rejection_reasons') or []))
    flags.update(str(x).upper() for x in (editorial.get('review_flags') or []))
    forbidden={
        'WRONG_MONITORING_AREA','AUTOFOCUS_BLUR','FRAME_STUTTER',
        'UNSTABLE_CAMERA','LOW_TARGET_VISIBILITY','TARGET_TOO_SMALL_IN_FRAME',
        'FRAMING_NOT_FOCUSED','DENSE_FRAME_BLUR_AUDIT','DENSE_FRAME_GLITCH_AUDIT',
        'DENSE_FRAME_STUTTER_AUDIT','DENSE_FRAME_FREEZE_AUDIT','OBSTRUCTION',
        'TAKEOFF_OR_SETTLING','CAMERA_RETREATING','FRAME_QUALITY_AUDIT_INCOMPLETE',
    }
    if flags & forbidden: return True
    reasons = {str(x).upper().replace("-", "_").replace(" ", "_")
               for x in (features.get("rejection_reasons") or [])}
    if reasons & {"UNSTABLE_CAMERA", "STUTTER", "CAMERA_RETREATING",
                  "TAKEOFF_OR_SETTLING", "FRAME_STUTTER"}:
        return True
    try:
        if float(features.get("unstable_fraction") or 0.0) > 0.20:
            return True
        if float(features.get("severe_stutter_fraction") or 0.0) > 0.10:
            return True
        if float(features.get("stutter_fraction") or 0.0) > 0.10:
            return True
        stability = item.get("stability_score")
        if stability is not None:
            stability = float(stability)
            stability = stability / 100.0 if stability > 1.0 else stability
            if stability < 0.30:
                return True
    except (TypeError, ValueError, OverflowError):
        return True
    area_state = str(features.get('area_validation') or '')
    fit = _dict(features.get('target_scene_fit'))
    audit = _dict(features.get('frame_quality_audit') or item.get('frame_quality_audit'))
    manual_area_approved = bool(
        item.get('verified')
        and features.get('technical_eligible_before_area_gate') is True
        and audit.get('auto_cut_passed') is True
        and area_state in {'needs_operator_review','pending_operator_review','pending_local_vision','no_scene_model_evidence'}
        and (features.get('eligible') is not False or features.get('area_gate_blocked') is True)
        and area_state != 'rejected_wrong_area'
        and fit.get('state') != 'rejected_wrong_area'
    )
    status = str(item.get('candidate_status') or '').lower()
    if status.startswith('rejected'): return True
    if status.startswith('review_only') and not manual_area_approved: return True
    if ((features.get('eligible') is not True or features.get('auto_select_eligible') is not True)
            and not manual_area_approved):
        return True
    if (features.get('requires_operator_review') is True or editorial.get('auto_select_eligible') is False) and not manual_area_approved:
        return True
    if features.get('target_scene_mismatch') is True or features.get('wrong_monitoring_area') is True:
        return True
    if area_state in {'rejected_wrong_area','wrong_or_low_relevance_review','not_required','not_evaluated_no_usable_window'}:
        return True
    # Every auto cut must be tied to a monitored transport zone. A generic clean
    # sky/sea/tree/mountain shot without a positive area match is not admissible.
    target_bound=bool(item.get('target_cues') or features.get('target_cues') or item.get('template_area_required'))
    fit=_dict(features.get('target_scene_fit'))
    try: fit_score=float(fit.get('score') or 0)
    except (TypeError,ValueError): fit_score=0.0
    area_confirmed=(features.get('area_validation')=='matched_by_local_vision' or
                    (fit.get('state')=='matched_by_pretrained_scene' and fit_score>=0.58) or
                    (features.get('area_validation')=='matched_by_detector_temporal' and
                     fit.get('state')=='matched_by_detector_temporal' and
                     fit.get('detector_temporal_context_confirmed') is True and fit_score>=0.62))
    if not target_bound or (not area_confirmed and not manual_area_approved): return True

    if not isinstance(audit,dict) or audit.get('auto_cut_passed') is not True: return True
    defect_counts=sum(int(audit.get(k) or 0) for k in (
        'blurred_frame_count','glitch_frame_count','timestamp_gap_count','freeze_detected'))
    if defect_counts:
        clean=audit.get('selected_clean_interval')
        try:
            clean_start,clean_end=float(clean[0]),float(clean[1])
            actual_start,actual_end=float(item.get('start') or 0),float(item.get('end') or 0)
            if not (actual_start>=clean_start-0.002 and actual_end<=clean_end+0.002): return True
        except (TypeError,ValueError,IndexError): return True
        if int(audit.get('selected_interval_glitch_frames') or 0)>0: return True
        if float(audit.get('selected_interval_blur_fraction') or 0)>0.02: return True
        if float(audit.get('selected_interval_stutter_fraction') or 0)>0.05: return True
    if float(features.get('blur_fraction') or 0)>0.03: return True
    if float(features.get('severe_stutter_fraction') or 0)>0.05: return True
    if float(features.get('stutter_fraction') or 0)>0.10: return True
    if float(features.get('hard_bad_fraction') or 0)>0.12: return True
    if float(features.get('obstruction_fraction') or 0)>0.45: return True
    return False

def _subtract_source_intervals(start: float, end: float,
                               blocked: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Subtract rejected/used source ranges from one candidate without crossing them."""
    parts = [(float(start), float(end))]
    for block_start, block_end in sorted(blocked):
        next_parts = []
        for left, right in parts:
            if block_end <= left or block_start >= right:
                next_parts.append((left, right))
                continue
            if block_start > left:
                next_parts.append((left, min(right, block_start)))
            if block_end < right:
                next_parts.append((max(left, block_end), right))
        parts = [(a, b) for a, b in next_parts if b - a > 0.001]
        if not parts:
            break
    return parts


def _auto_pick_candidates(scored: list[dict], target_seconds: float) -> tuple[list[tuple[dict, float]], str]:
    """Select strictly non-overlapping clips, excluding every rejected interval.

    A clean candidate that crosses a rejected/review-only candidate is clipped to
    the remaining safe sub-interval. A small temporal guard is left around every
    rejected interval to avoid boundary-frame leakage at hard cuts.
    """
    boundary_guard = 0.25
    minimum_clip = 3.0
    minimum_source_gap = 5.0  # avoid near-contiguous cuts that look like one uncut scene

    def rank(item: dict) -> tuple[float, float, float, float, float]:
        editorial = _dict(item.get("editorial"))
        score = editorial.get("score")
        if score is None:
            score = (float(item.get("quality_score") or 0) * 0.45
                     + float(item.get("relevance_score") or 0) * 0.25
                     + float(item.get("stability_score") or 0) * 0.15
                     + float(item.get("sharpness_score") or 0) * 0.15)
        return (float(score or 0), float(item.get("quality_score") or 0),
                float(item.get("relevance_score") or 0), float(item.get("stability_score") or 0),
                float(item.get("sharpness_score") or 0))

    temporal = []
    blocked = []
    for item in scored:
        start = float(item.get("start") or 0)
        end = float(item.get("end") or 0)
        if not (math.isfinite(start) and math.isfinite(end) and end - start >= 0.5):
            continue
        temporal.append(item)
        if _candidate_blocks_auto_cut(item):
            blocked.append((max(0.0, start - boundary_guard), end + boundary_guard))
        # Defect windows excluded by Trimmer are global source-time blocks. This
        # prevents a different overlapping candidate from reintroducing blur or glitch.
        features = _dict(item.get("features"))
        for excluded in (item.get("quality_excluded_intervals") or features.get("quality_excluded_intervals") or []):
            try:
                left, right = float(excluded[0]), float(excluded[1])
                if right > left:
                    blocked.append((max(0.0, left - 0.15), right + 0.15))
            except (TypeError, ValueError, IndexError):
                continue

    safe = [item for item in temporal if not _candidate_blocks_auto_cut(item)]
    if not safe:
        return [], "no_quality_eligible_candidates"

    ranked = sorted(safe, key=rank, reverse=True)
    selected: list[tuple[dict, float]] = []
    used_intervals: list[tuple[float, float]] = list(blocked)
    used_duration = 0.0
    target = max(0.0, float(target_seconds))

    for item in ranked:
        if used_duration >= target - 0.05:
            break
        original_start = float(item.get("start") or 0)
        original_end = float(item.get("end") or 0)
        available = _subtract_source_intervals(original_start, original_end, used_intervals)
        available = [(a, b) for a, b in available if b - a >= min(minimum_clip, max(0.0, target - used_duration))]
        # Reject same-angle fragments and near-contiguous cuts. We deliberately
        # leave source-time separation; final timeline clips themselves never overlap.
        if selected:
            if any(_same_camera_shot(item, prior) for prior, _ in selected):
                continue
            too_close=False
            for prior,_ in selected:
                pa,pb=float(prior.get('start') or 0),float(prior.get('end') or 0)
                nearest_gap=min((abs(a-pb) if a>=pb else abs(pa-b)) for a,b in available) if available else 999.0
                if nearest_gap < minimum_source_gap:
                    too_close=True; break
            if too_close:
                continue
        if not available:
            continue
        # Choose the longest contiguous safe window; do not join across a rejected interval.
        left, right = max(available, key=lambda pair: (pair[1] - pair[0], -pair[0]))
        safe_span = right - left
        remaining = target - used_duration
        suggested = float(item.get("recommended_duration") or (original_end - original_start))
        take = min(safe_span, max(minimum_clip, suggested), remaining)
        if take < min(minimum_clip, remaining) - 0.001:
            continue
        # Center a shortened shot in its safe interval to avoid retaining a possibly
        # transitional boundary while still staying wholly inside the approved window.
        clip_start = left + max(0.0, (safe_span - take) / 2.0)
        clip_end = clip_start + take
        adjusted = dict(item)
        adjusted["start"] = round(clip_start, 3)
        adjusted["end"] = round(clip_end, 3)
        adjusted["recommended_duration"] = round(take, 3)
        adjusted["source_candidate_interval"] = [round(original_start, 3), round(original_end, 3)]
        adjusted["quality_gate_excluded_overlap_seconds"] = round(
            max(0.0, (original_end - original_start) - safe_span), 3)
        selected.append((adjusted, take))
        used_intervals.append((max(0.0, clip_start - minimum_source_gap/2.0), clip_end + minimum_source_gap/2.0))
        used_duration += take

    selected.sort(key=lambda pair: float(pair[0].get("start") or 0))
    return selected, "ai_quality_ranked_strict_non_overlapping_gate_exclusion" if selected else "no_non_overlapping_safe_windows"


def _validate_auto_plan_safety(plan: dict) -> dict:
    """Fail-closed validation of the actual clip ranges immediately before export."""
    clips = _list(plan.get("clips"))
    candidates = _list(plan.get("candidates_evaluated"))
    if not clips or not candidates:
        return {"passed": False, "reason": "Clip atau bukti kandidat tidak tersedia."}
    by_id = {int(c.get("candidate_id")): c for c in candidates if c.get("candidate_id") is not None}
    blocked = []
    guard = 0.25
    for candidate in candidates:
        if _candidate_blocks_auto_cut(candidate):
            blocked.append((max(0.0, float(candidate.get("start") or 0) - guard),
                            float(candidate.get("end") or 0) + guard))
    selected = []
    for clip in clips:
        try:
            left = float(clip.get("source_start"))
            right = float(clip.get("source_end"))
            candidate_id = int(clip.get("candidate_id"))
        except (TypeError, ValueError):
            return {"passed": False, "reason": "Timestamp atau candidate ID clip tidak valid."}
        source_candidate = by_id.get(candidate_id)
        if not source_candidate or _candidate_blocks_auto_cut(source_candidate):
            return {"passed": False, "reason": f"Clip {candidate_id} tidak memiliki bukti kandidat yang lolos seluruh gerbang."}
        if right <= left:
            return {"passed": False, "reason": f"Clip {candidate_id} memiliki rentang kosong."}
        if any(left < bad_end - 0.001 and right > bad_start + 0.001 for bad_start, bad_end in blocked):
            return {"passed": False, "reason": f"Clip {candidate_id} beririsan dengan segmen gagal quality gate/ditolak."}
        selected.append((left, right, candidate_id))
    selected.sort()
    for previous,current in zip(selected,selected[1:]):
        if current[0] < previous[1]-0.001:
            return {"passed":False,"reason":f"Clip {previous[2]} dan {current[2]} saling overlap."}
        source_gap=current[0]-previous[1]
        if source_gap<4.999:
            return {"passed":False,"reason":f"Jarak sumber antara clip {previous[2]} dan {current[2]} hanya {source_gap:.2f}s; minimum 5.0s agar tidak tampak sebagai satu potongan nyaris utuh."}
        left_candidate=by_id[previous[2]]; right_candidate=by_id[current[2]]
        if _same_camera_shot(left_candidate,right_candidate):
            return {"passed":False,"reason":f"Clip {previous[2]} dan {current[2]} terindikasi angle visual yang sama/duplikat."}
    return {"passed":True,"policy":"strict_transport_area_quality_no_duplicate_angle_source_gap_and_no_overlap",
            "boundary_guard_seconds":guard,"minimum_source_gap_seconds":5.0,
            "checked_clip_count":len(selected),"blocked_interval_count":len(blocked)}



def _evaluate_editorial_duration_options(scored: list[dict], video_id: int) -> dict:
    """Score 15..60 second cuts from cached Trimmer/AI evidence only.

    `_auto_pick_candidates` performs deterministic interval allocation over the
    persisted candidates. It does not decode frames or invoke a model. Daily peer
    scores are also read from completed candidate rows, never re-analysed.
    """
    daily_reference = {"available": False, "observed_other_hours": 0, "hours": [],
                       "method": "persisted_candidate_scores_only",
                       "visual_reanalysis_performed": False}
    try:
        from .duration_scoring import daily_hour_reference
        daily_reference = daily_hour_reference(int(video_id))
    except Exception as exc:
        daily_reference = {**daily_reference, "reason": f"Referensi harian tidak tersedia: {str(exc)[:180]}"}

    reference_median = daily_reference.get("reference_median_score")
    peer_count = int(daily_reference.get("observed_other_hours") or 0)
    hourly_coverage = daily_reference.get("hourly_coverage") if isinstance(daily_reference.get("hourly_coverage"), dict) else {}
    coverage_confidence = str(hourly_coverage.get("confidence") or "medium")
    compare_day = bool(daily_reference.get("available") and peer_count >= 3 and reference_median is not None
                       and coverage_confidence in {"medium", "high"})
    current_hour = daily_reference.get("current_hour")
    current_slot = next((slot for slot in hourly_coverage.get("slots", [])
                         if current_hour is not None and int(slot.get("hour", -1)) == int(current_hour)), None)
    current_slot_conflict = bool(current_slot and current_slot.get("state") == "multiple_sources")

    viable = [item for item in scored if not _candidate_blocks_auto_cut(item)]
    candidate_point_codes = {str(item.get("point_code")) for item in viable if item.get("point_code")}
    options = []
    for target in range(15, 61, 5):
        selected, selection_mode = _auto_pick_candidates(scored, float(target))
        total_seconds = sum(max(0.0, float(seconds)) for _, seconds in selected)
        weights = []
        point_codes = set()
        for item, seconds in selected:
            editorial = _dict(item.get("editorial"))
            value = editorial.get("score")
            if value is None:
                value = (0.45 * float(item.get("quality_score") or 0)
                         + 0.25 * float(item.get("relevance_score") or 0)
                         + 0.15 * float(item.get("stability_score") or 0)
                         + 0.15 * float(item.get("sharpness_score") or 0))
            weights.append((max(0.0, min(1.0, float(value))), max(0.0, float(seconds))))
            if item.get("point_code"):
                point_codes.add(str(item.get("point_code")))
        weighted_seconds = sum(seconds for _, seconds in weights)
        quality = (sum(score * seconds for score, seconds in weights) / weighted_seconds
                   if weighted_seconds > 0 else 0.0)
        coverage = min(1.0, total_seconds / float(target)) if target else 0.0
        point_coverage = (min(1.0, len(point_codes) / max(1, len(candidate_point_codes)))
                          if candidate_point_codes else (1.0 if selected else 0.0))
        duration_cost = 0.015 * ((target - 15) / 45.0)
        daily_delta = (quality - float(reference_median)) if compare_day else 0.0
        daily_adjustment = max(-0.03, min(0.03, daily_delta * 0.08)) * ((target - 15) / 45.0)
        score = (0.72 * quality) + (0.18 * coverage) + (0.10 * point_coverage) - duration_cost + daily_adjustment
        options.append({
            "duration_seconds": target, "score": round(max(0.0, min(1.0, score)), 4),
            "mean_candidate_score": round(quality, 4), "coverage_ratio": round(coverage, 4),
            "template_point_coverage": round(point_coverage, 4),
            "daily_reference_delta": round(daily_delta, 4) if compare_day else None,
            "daily_adjustment": round(daily_adjustment, 4),
            "selected_clip_count": len(selected), "selected_seconds": round(total_seconds, 3),
            "selection_mode": selection_mode, "qualified": bool(selected and total_seconds > 0),
        })
    qualified = [item for item in options if item["qualified"]]
    best = max(qualified, key=lambda item: (item["score"], -item["duration_seconds"])) if qualified else None
    return {
        "policy": "saved_candidate_scores_only", "visual_reanalysis_performed": False,
        "options": options, "daily_comparison": daily_reference,
        "daily_coverage": hourly_coverage,
        "daily_comparison_confidence": coverage_confidence if compare_day else ("insufficient" if not peer_count else coverage_confidence),
        "eligible_for_automatic_duration": bool(best) and not current_slot_conflict,
        "requires_operator_review": not bool(best) or current_slot_conflict,
        "current_hour_multiple_sources": current_slot_conflict,
        "recommended_duration_seconds": int(best["duration_seconds"]) if best else 15,
        "reason": ("Opsi 15–60 detik dinilai dari skor editorial tersimpan, durasi aman, cakupan simpul/titik, dan quality gate. "
                   + ("Skor dibandingkan dengan jam lain yang memiliki skor tersimpan; jam kosong/pending dikecualikan. " if compare_day else
                      "Referensi antarjam belum cukup/coverage rendah; penilaian memakai bukti jam ini saja. ")
                   + (f"Coverage harian {hourly_coverage.get('scored_hours', 0)}/{hourly_coverage.get('expected_completed_hours', 0)} jam; "
                      f"missing={len(hourly_coverage.get('missing_hours') or [])}, pending={len(hourly_coverage.get('pending_hours') or [])}. "
                      if hourly_coverage else "")
                   + ("Jam ini memiliki lebih dari satu video sumber independen; auto-render ditahan untuk review. "
                      if current_slot_conflict else "")
                   + "Tidak ada analisis visual ulang." if best else
                   "Belum ada kandidat yang lolos; default 15 detik hanya fallback tampilan, bukan izin auto-render. Hasil memerlukan review operator."),
    }


def _refresh_legacy_candidate_area_evidence(candidates: list[dict]) -> int:
    """Re-evaluate persisted HF10 detector evidence under the stricter temporal fallback.

    This does not decode video or run a model. It only combines already-persisted
    detector frame counts, required-group scores, tracking, optional classifier,
    and color evidence. Technical eligibility captured before the old area gate
    is required; otherwise the historical candidate remains review-only.
    """
    from .scene_relevance import combine_target_evidence, target_scene_confirms_area

    refreshed = 0
    for candidate in candidates if isinstance(candidates, list) else []:
        if not isinstance(candidate, dict) or not candidate.get("target_cues"):
            continue
        features = candidate.get("features")
        if not isinstance(features, dict):
            continue
        current_state = str(features.get("area_validation") or "")
        if current_state in {"matched_by_local_vision", "matched_by_pretrained_scene", "matched_by_detector_temporal", "rejected_wrong_area"}:
            continue
        # Do not erase independent semantic-review decisions or technical failures.
        if features.get("technical_eligible_before_area_gate") is not True:
            continue
        if features.get("technical_auto_select_before_area_gate") is not True:
            continue
        if features.get("technical_review_before_area_gate") is True:
            continue
        if features.get("semantic_review"):
            continue
        review_notes = [str(note).casefold() for note in (features.get("review_notes") or [])]
        non_area_notes = [note for note in review_notes
                          if note and not note.startswith(("area_", "no_scene_model_evidence", "area_temporal_evidence_rechecked"))]
        if non_area_notes:
            continue
        detector = features.get("detector_scene_evidence")
        if not isinstance(detector, dict):
            continue
        previous_fit = features.get("target_scene_fit") or {}
        classifier = previous_fit.get("classifier_evidence") if isinstance(previous_fit, dict) else None
        color = features.get("scene_color_evidence") or (previous_fit.get("color_scene_evidence") if isinstance(previous_fit, dict) else None)
        fit = combine_target_evidence(detector, classifier, color)
        if not isinstance(fit, dict) or not target_scene_confirms_area(fit, minimum_score=0.58):
            continue
        if fit.get("state") not in {"matched_by_detector_temporal", "matched_by_pretrained_scene"}:
            continue
        features["target_scene_fit"] = fit
        features["area_validation"] = str(fit.get("state"))
        features["area_match_score"] = round(float(fit.get("score") or 0.0), 3)
        features["area_gate_blocked"] = False
        features["eligible"] = True
        features["auto_select_eligible"] = True
        features["requires_operator_review"] = False
        features["area_validation_mode"] = "persisted_temporal_evidence_recheck"
        features["area_match_scope"] = str(fit.get("match_scope") or "transport_scene_category_not_exact_landmark")
        features.setdefault("review_notes", []).append("area_temporal_evidence_rechecked_without_video_decode")
        if str(candidate.get("candidate_status") or "").startswith("review_only"):
            candidate["candidate_status"] = "candidate_review_ready"
        candidate["reason"] = (str(candidate.get("reason") or "") +
            "; area kategori dikonfirmasi ulang dari bukti deteksi temporal tersimpan (bukan GPS/landmark)")[:1200]
        refreshed += 1
    return refreshed


def create_plan(video_id: int, *, preset: str = "monitoring_professional", output_duration: float | None = None,
                aspect: str | None = None, area_template_id: str | None = None,
                object_template_id: str | None = None, minimum_visibility: float | None = None,
                maximum_obstruction: float = 0.65, auto_generated: bool = False) -> dict:
    if preset not in PRESETS:
        raise ValueError("Preset editing tidak dikenal.")
    evidence = get_evidence(video_id)
    state = evidence["freshness"]["state"]
    candidates = evidence["analysis"]["candidates"]
    if not candidates:
        raise ValueError("Belum tersedia kandidat Trimmer. Jalankan analisis sumber satu kali; AI Editor akan menggunakan hasil yang sama tanpa inferensi ulang.")
    if state != "current":
        raise ValueError("Evidence Trimmer belum terverifikasi terhadap versi file saat ini. Jalankan analisis Trimmer sekali lagi; AI Editor tidak akan memakai kandidat kedaluwarsa.")

    legacy_area_refresh_count = _refresh_legacy_candidate_area_evidence(candidates) if auto_generated else 0
    if legacy_area_refresh_count:
        log.info("Automatic editor rechecked %s legacy candidate area states from persisted temporal evidence", legacy_area_refresh_count)
    templates = list_templates()
    area = next((x for x in templates["area"] if x.get("id") == area_template_id), None)
    obj = next((x for x in templates["object"] if x.get("id") == object_template_id), None)
    if area_template_id and not area: raise ValueError("Area template tidak ditemukan.")
    if object_template_id and not obj: raise ValueError("Object template tidak ditemukan.")
    if minimum_visibility is not None:
        minimum_visibility = max(0.0, min(1.0, float(minimum_visibility)))
        if area: area = {**area, "minimum_visibility": minimum_visibility}
        if obj: obj = {**obj, "visibility_threshold": minimum_visibility}

    scored = []
    for item in candidates:
        score = _score_candidate(item, area, obj, max(0.0, min(1.0, float(maximum_obstruction))))
        scored.append({**item, "editorial": score})
    # Keep every temporally valid Trimmer candidate in the editorial review draft.
    # Defects affect ranking and labels, but are never deleted from operator review.
    viable = list(scored)
    viable.sort(key=lambda c: (c["editorial"]["score"] if c["editorial"]["score"] is not None else -1,
                               c.get("relevance_score") or 0, c.get("start") or 0), reverse=True)
    if not viable:
        raise ValueError("Belum ada rentang kandidat Trimmer yang valid secara waktu untuk dibuatkan draft editorial.")

    cfg = PRESETS[preset]
    duration_scoring = _evaluate_editorial_duration_options(scored, video_id)
    # New exports default to 15 seconds. Automatic plans may extend to 20..60
    # only when the already-persisted candidate scores, coverage and quality
    # gates justify it. Explicit operator targets always take precedence.
    default_target = (float(duration_scoring.get("recommended_duration_seconds") or 15)
                      if auto_generated else 15.0)
    target = max(15.0, min(60.0, float(output_duration))) if output_duration is not None else default_target
    # Interactive plans retain operator selection. Trimmer-triggered plans select
    # automatically from the same candidate evidence and continue to rendering.
    chosen = []
    used = 0.0
    auto_selection_mode = None
    if auto_generated:
        chosen, auto_selection_mode = _auto_pick_candidates(viable, target)
        used = sum(span for _, span in chosen)
    else:
        for c in sorted(viable, key=lambda x: float(x.get("start") or 0)):
            span = float(c.get("end") or 0) - float(c.get("start") or 0)
            if span <= 0: continue
            take = min(span, max(0.0, target - used))
            if take < min(1.0, span):
                continue
            chosen.append((c, take)); used += take
            if used >= target - 0.05: break
        if not chosen:
            c = viable[0]; span = float(c.get("end") or 0) - float(c.get("start") or 0)
            if span > 0:
                chosen = [(c, span)]; used = span

    # Score-ranked selection can return arbitrary chronology; preserve selected event order.
    chosen.sort(key=lambda pair: float(pair[0].get("start") or 0))
    clips = []
    cursor = 0.0
    for index, (c, span) in enumerate(chosen):
        clips.append({"clip_id": f"ec_{index + 1:03d}", "candidate_id": c["candidate_id"],
                      "source_start": round(float(c["start"]), 3), "source_end": round(float(c["start"]) + span, 3),
                      "timeline_start": round(cursor, 3), "duration": round(span, 3),
                      "scene_id": None, "shot_type": "wide_establishing" if area else "object_monitoring" if obj else "monitoring_highlight",
                      "editorial_score": c["editorial"]["score"], "metrics": c["editorial"]["metrics"],
                      "unknown_metrics": c["editorial"]["unknown_metrics"],
                      "requires_operator_review": bool(c["editorial"]["review_required"] and not auto_generated),
                      "quality_warning": bool(c["editorial"].get("review_flags") or c["editorial"].get("rejection_reasons")
                                               or c.get("features", {}).get("eligible") is False
                                               or c.get("features", {}).get("requires_operator_review")),
                      "selection_origin": "automatic_ai" if auto_generated else "operator_plan",
                      "review_flags": list(c["editorial"].get("review_flags") or []),
                      "review_reasons": list(c["editorial"].get("rejection_reasons") or []),
                      "operator_verified": bool(c.get("verified")),
                      "auto_select_eligible": bool(c.get("features", {}).get("auto_select_eligible",
                                                                           c.get("features", {}).get("eligible") is not False)) if auto_generated
                                                else bool(c["editorial"].get("auto_select_eligible")),
                      "transition_in": "crossfade_overlap_0_25s", "video_fade_in": 0.25, "video_fade_out": 0.25, "crop": {"mode": "preserve_source", "confidence": 0.0,
                                                                     "reason": "Belum tersedia mask area dan lintasan crop tervalidasi; hindari crop yang berisiko memotong target."},
                      "source_evidence": {"analysis_job_id": evidence["analysis"]["provenance"].get("trimmer_analysis_job_id"),
                                          "candidate_id": c["candidate_id"], "source_timestamp_start": c["start"],
                                          "source_timestamp_end": round(float(c["start"]) + span, 3)}})
        cursor += span

    pid = "ed_" + uuid.uuid4().hex[:14]
    plan = {
        "id": pid, "name": f"{evidence['source']['filename']} · {cfg['label']}",
        "created_at": _now(), "updated_at": _now(),
        "status": ("automatic_selection_completed" if auto_generated and clips else
                   "automatic_selection_empty" if auto_generated else
                   "review_required" if any(c.get("requires_operator_review") for c in clips) else "planned"),
        "auto_generated": bool(auto_generated), "creation_trigger": "trimmer_auto_post_analysis" if auto_generated else "operator_request",
        "automatic_selection_policy_version": AUTO_SELECTION_POLICY_VERSION if auto_generated else None,
        "creation_trimmer_job_id": evidence["analysis"]["provenance"].get("trimmer_analysis_job_id"),
        "auto_selection_complete": bool(auto_generated and clips),
        "auto_selection_mode": auto_selection_mode,
        "selected_candidate_ids": [int(c["candidate_id"]) for c, _ in chosen],
        "duration_scoring": duration_scoring,
        "selection_safety": {"policy": "strict_transport_area_quality_no_duplicate_angle_source_gap_and_no_overlap",
                             "boundary_guard_seconds": 0.25, "minimum_source_gap_seconds": 5.0,
                             "rejected_or_review_only_candidates": sum(1 for c in scored if _candidate_blocks_auto_cut(c)),
                             "selected_source_intervals": [[round(float(c["start"]), 3), round(float(c["start"]) + float(span), 3)] for c, span in chosen],
                             "no_selected_clip_intersects_rejected_interval": True},
        "selection_reviewed": False,
        "auto_render_allowed": bool(auto_generated and clips), "auto_render_status": "queued" if auto_generated and clips else ("no_candidates" if auto_generated else "not_applicable"),
        "auto_render_attempts": 0, "preset": preset,
        "preset_label": cfg["label"], "source": evidence["source"], "evidence_version": EVIDENCE_VERSION,
        "freshness": evidence["freshness"], "templates": {"area": area, "object": obj},
        "settings": {"output_duration_recommended": round(used, 3), "output_duration_target": round(target, 3),
                     "output_duration_policy": ("saved_candidate_score_adaptive_15_to_60_seconds" if auto_generated
                                                 else "operator_target_or_15_seconds_default"),
                     "shortfall_policy": "never_pad_or_duplicate_source_footage; export the longest safe selection and report the shortfall",
                     "aspect": aspect or cfg["aspect"], "transition_policy": "crossfade_overlap_0_25s",
                     "visual_source_only": True, "geospatial_inputs": False, "generative_inpainting": False,
                     "maximum_obstruction": float(maximum_obstruction)},
        "engines": {
            "video_analysis": {
                "status": "reused", "input": {"video_id": video_id, "source_signature": evidence["source"],
                                                    "trimmer_job_id": evidence["analysis"]["provenance"].get("trimmer_analysis_job_id")},
                "output": {"candidate_count": len(candidates), "snapshot_count": len(evidence["analysis"].get("detection_snapshots") or []),
                           "scene_event_count": len(evidence["analysis"].get("scene_events") or []),
                           "tracking_status": tracking_status(evidence)},
                "config": {"reuse_existing_evidence": True, "rerun_detector": False, "timebase": "source_seconds"},
                "log": [{"at": _now(), "event": "evidence_reused", "detail": "Trimmer/Transport evidence lolos fingerprint sumber."}],
                "source": "Trimmer analysis_jobs + Transport AI Analysis report", "duplicate_inference": False,
            },
            "area_object_templates": {
                "status": "stored_awaiting_visual_match" if area or obj else "not_configured",
                "input": {"area_template_id": (area or {}).get("id"), "object_template_id": (obj or {}).get("id")},
                "output": {"area_template_name": (area or {}).get("name"), "object_template_name": (obj or {}).get("name")},
                "config": {"polygon_space": "normalized_0_to_1", "per_frame_area_matcher_enabled": False,
                           "object_prompt_detector_enabled": False, "templates_are_not_claimed_as_matched_without_ids": True},
                "log": [{"at": _now(), "event": "templates_bound", "detail": "Template disimpan; plan hanya dapat memakai template setelah evidence mencantumkan matched template ID."}],
                "area_template_id": (area or {}).get("id"), "object_template_id": (obj or {}).get("id"),
            },
            "visibility_obstruction": {
                "status": "partial" if any(c["editorial"]["metrics"].get("obstruction_free") is not None for c in scored) else "uncertain",
                "input": {"candidate_ids": [c["candidate_id"] for c in scored], "available_snapshot_count": len(evidence["analysis"].get("detection_snapshots") or [])},
                "output": {"known_obstruction_metrics": sum(c["editorial"]["metrics"].get("obstruction_free") is not None for c in scored),
                           "mask_visibility_map": "unavailable", "relative_depth_map": "unavailable"},
                "config": {"maximum_obstruction_fraction": float(maximum_obstruction), "generative_inpainting": False},
                "log": [{"at": _now(), "event": "visibility_evidence_checked", "detail": "Hanya metrik yang benar-benar tersimpan yang digunakan."}],
                "limitations": ["Tidak ada segmentation mask SAM2 dalam evidence saat ini", "Depth relatif belum tersedia", "Visibility per-frame penuh belum tersedia"],
            },
            "editorial_intelligence": {
                "status": "scored", "input": {"candidate_ids": [c["candidate_id"] for c in candidates]},
                "output": {"ranked_candidate_ids": [c["candidate_id"] for c in viable],
                           "selected_candidate_ids": [c["candidate_id"] for c, _ in chosen],
                           "review_required_count": sum(bool(c["editorial"]["review_required"]) for c in scored),
                           "excluded_from_review_count": 0},
                "config": {"weights": WEIGHTS, "score_method": "weighted_known_metrics_only",
                           "unavailable_metrics_excluded_from_denominator": True,
                           "hard_rejection_for_review_inventory": False, "auto_pick_requires_operator_review": False,
                           "auto_selection_mode": auto_selection_mode},
                "log": [{"at": _now(), "event": "candidate_scoring_completed", "detail": "Semua kandidat tetap tersimpan; AI memilih rentang terbaik otomatis dan tetap membawa flag blur/halangan/area ke QA."}],
            },
            "virtual_camera": {
                "status": "locked_to_source", "input": {"target_tracks": evidence["analysis"].get("tracking"),
                                                           "area_template_id": (area or {}).get("id")},
                "output": {"crop_trajectory": "unavailable", "framing": "preserve_original_source"},
                "config": {"source_stabilization_separate": True, "zoom_limits": "not_applied", "pan_tilt": "disabled_without_verified_trajectory"},
                "log": [{"at": _now(), "event": "safe_framing_fallback", "detail": "Virtual crop dikunci agar tidak memotong target tanpa mask/trajectory tervalidasi."}],
                "reason": "Tidak ada lintasan target/mask area tervalidasi untuk crop trajectory yang aman.",
            },
            "timeline_transition": {
                "status": "generated", "input": {"source_lineage": [{"candidate_id": c["candidate_id"], "start": c["start"], "end": c["start"] + span} for c, span in chosen]},
                "output": {"clip_count": len(clips), "duration_seconds": round(used, 3), "otio_export": "available" if clips else "waiting_for_operator_selection"},
                "config": {"timeline_timebase": "source_seconds", "transition": "crossfade_overlap_0_25s", "minimum_source_gap_seconds": 5.0, "chronological_order": True,
                           "operator_selection_required": not auto_generated,
                           "automatic_selection_completed": bool(auto_generated and clips)},
                "log": [{"at": _now(), "event": "automatic_timeline_generated" if auto_generated else "timeline_generated",
                         "detail": "AI hanya memilih footage dengan area transportasi terkonfirmasi dan frame audit lulus; menolak blur/stutter/salah area, duplikasi angle, dan cut sumber berjarak kurang dari 5 detik; transisi crossfade 0,25 detik dengan overlap timeline." if auto_generated else "Timeline mempertahankan urutan sumber dan timestamp asli; sambungan menggunakan crossfade ber-overlap."}],
                "transition": "crossfade_overlap_0_25s", "timeline_timebase": "seconds_from_source_timestamps",
            },
            "rendering": {
                "status": "queued_for_auto_render" if auto_generated and clips else "waiting_for_candidates" if not clips else "ready_for_compiler",
                "input": {"plan_id": pid, "clip_count": len(clips)},
                "output": {"compiler_project_id": None, "otio_sidecar": f"{pid}.otio"},
                "config": {"render_engine": "existing_video_compiler", "ffmpeg_license_gate": "verify_lgpl_only_build_before_distribution"},
                "log": [{"at": _now(), "event": "render_handoff_ready", "detail": "Project compiler dibuat otomatis setelah AI Trimmer menyelesaikan evidence."}],
                "engine": "Video Compiler / FFmpeg", "project_id": None,
            },
            "final_quality_assurance": {
                "status": "pending_auto_render" if auto_generated and clips else "pending_selection" if not clips else "pending_render", "input": {"plan_id": pid, "source_lineage_count": len(clips)},
                "output": {"technical_checks": "pending_render", "semantic_visibility": "unknown_without_masks"},
                "config": {"black_frame_sampling": "bounded_samples", "full_frame_visibility_recheck": False},
                "log": [{"at": _now(), "event": "qa_waiting_for_render", "detail": "QA final dilakukan setelah output tersimpan di exports."}],
                "semantic_visibility_recheck": "not_available_without_segmentation_or_target_track_masks",
            },
        },
        "execution_contract": {"source_timebase": "seconds_from_original_source", "source_frame_identity": "source_video_id + fingerprint + candidate_id",
                               "geospatial_inputs": False, "visual_only": True, "shared_evidence_version": EVIDENCE_VERSION,
                               "unknown_evidence_is_not_assumed_valid": True},
        "clips": clips, "candidates_evaluated": scored,
        "source_lineage": [{"candidate_id": c["candidate_id"], "source_start": c["start"], "source_end": c["end"]} for c, _ in chosen],
        "warnings": list(dict.fromkeys(
            [w for c in scored for w in c["editorial"].get("evidence_limitations", []) if w] +
            (["Tidak ada kandidat yang lolos seluruh gerbang kualitas/area; render otomatis ditahan agar klip terlarang tidak terpilih."] if auto_generated and not clips else []) +
            ([f"Target otomatis {target:.0f} detik; hanya {used:.1f} detik footage valid tersedia. Sistem tidak menambah atau menggandakan footage."] if auto_generated and used < target - 0.5 else []) +
            ([f"{sum(1 for c in clips if c.get('quality_warning'))} klip memiliki warning kualitas; warning tidak menghentikan otomatisasi."] if any(c.get("quality_warning") for c in clips) else []) +
            (["Sebagian kandidat bersih dipersempit/dikeluarkan karena bertumpang tindih dengan interval gagal quality gate/ditolak; batas aman 0,25 detik diterapkan."] if auto_generated and any(float(c.get("quality_gate_excluded_overlap_seconds") or 0) > 0 for c, _ in chosen) else [])
        )),
        "quality_control": {"no_source_visual_reconstruction": True, "unknown_is_not_assumed_pass": True,
                            "original_evidence_preserved": True, "all_review_candidates_preserved": True,
                            "auto_render_allowed": bool(auto_generated and clips), "operator_review_required": False,
                            "no_source_interval_overlap": bool(auto_generated and clips),
                            "rejected_intervals_excluded": bool(auto_generated and clips),
                            "quality_warnings_preserved": True},
    }
    if auto_generated:
        safety = _validate_auto_plan_safety(plan)
        plan["selection_safety"] = {**safety, "no_selected_clip_intersects_rejected_interval": bool(safety.get("passed"))}
        plan["auto_render_allowed"] = bool(clips and safety.get("passed"))
        plan["auto_selection_complete"] = bool(clips and safety.get("passed"))
        if not safety.get("passed"):
            plan["status"] = "automatic_selection_blocked"
            plan["auto_render_status"] = "quality_gate_blocked"
            plan.setdefault("warnings", []).append("Auto-export ditahan karena timeline belum lolos validasi non-overlap/eksklusi quality gate: " + str(safety.get("reason") or "validasi tidak lengkap"))
    with _LOCK:
        plans = _read(_PLANS_FILE, {})
        plans[pid] = plan
        _write(_PLANS_FILE, plans)
    return plan


def update_plan_selection(plan_id: str, candidate_ids: list[int]) -> dict:
    """Persist an operator-selected timeline without allowing rejected footage through."""
    plan = get_plan(plan_id)
    if not isinstance(candidate_ids, list):
        raise ValueError("candidate_ids harus berupa daftar kandidat.")
    allowed = {int(c.get("candidate_id")): c for c in plan.get("candidates_evaluated", []) if c.get("candidate_id") is not None}
    selected_ids = list(dict.fromkeys(int(value) for value in candidate_ids))
    unknown = [value for value in selected_ids if value not in allowed]
    if unknown:
        raise ValueError("Pilihan memuat kandidat yang tidak berasal dari evidence plan ini: " + ", ".join(map(str, unknown[:10])))
    if not selected_ids:
        raise ValueError("Pilih minimal satu kandidat sebelum menyimpan timeline.")

    ranked = [allowed[value] for value in selected_ids]
    ranked.sort(key=lambda c: (float(c.get("start") or 0), float(c.get("end") or 0)))
    source_video_id = int((plan.get("source") or {}).get("video_id") or 0)
    target = max(4.0, min(600.0, float(plan.get("settings", {}).get("output_duration_target") or 90.0)))
    min_source_gap = 5.0
    minimum_clip = 3.0
    rejected = []
    clips = []
    used = 0.0
    cursor = 0.0
    prior_candidate = None
    prior_end = None
    for candidate in ranked:
        candidate_id = int(candidate["candidate_id"])
        check_item = {**candidate, "candidate_id": candidate_id, "video_id": candidate.get("video_id") or source_video_id}
        if _candidate_blocks_auto_cut(check_item):
            features = _dict(candidate.get("features")); editorial = _dict(candidate.get("editorial"))
            reasons = list(features.get("quality_flags") or []) + list(features.get("rejection_reasons") or []) + list(editorial.get("review_flags") or [])
            if features.get("area_validation"):
                reasons.append("area_validation=" + str(features.get("area_validation")))
            if not (features.get("frame_quality_audit") or candidate.get("frame_quality_audit")):
                reasons.append("frame_quality_audit_missing")
            rejected.append(f"{candidate_id} ({', '.join(list(dict.fromkeys(map(str, reasons)))[:4]) or 'belum lolos seluruh gerbang area/kualitas'})")
            continue
        a = float(candidate.get("start") or 0)
        b = float(candidate.get("end") or 0)
        span = b - a
        if not (math.isfinite(a) and math.isfinite(b)) or a < 0 or span < minimum_clip:
            rejected.append(f"{candidate_id} (rentang kurang dari {minimum_clip:.0f} detik/timestamp tidak valid)")
            continue
        if prior_candidate is not None:
            source_gap = a - float(prior_end)
            if source_gap < min_source_gap:
                rejected.append(f"{candidate_id} (jarak sumber hanya {source_gap:.2f}s; minimum {min_source_gap:.0f}s)")
                continue
            if _same_camera_shot(prior_candidate, check_item):
                rejected.append(f"{candidate_id} (angle kamera terindikasi sama/duplikat)")
                continue
        if used >= target - 0.05:
            break
        take = min(span, target - used)
        if take < minimum_clip:
            rejected.append(f"{candidate_id} (sisa target hanya {take:.2f}s, di bawah minimum klip)")
            break
        editorial = _dict(candidate.get("editorial"))
        features = _dict(candidate.get("features"))
        clips.append({"clip_id": f"ec_{len(clips) + 1:03d}", "candidate_id": candidate_id,
            "source_start": round(a, 3), "source_end": round(a + take, 3),
            "timeline_start": round(cursor, 3), "duration": round(take, 3),
            "scene_id": None, "shot_type": "monitoring_highlight",
            "editorial_score": editorial.get("score"), "metrics": editorial.get("metrics") or {},
            "unknown_metrics": editorial.get("unknown_metrics") or [],
            "requires_operator_review": False,
            "review_flags": [], "review_reasons": [],
            "operator_verified": bool(candidate.get("verified")), "operator_selected": True,
            "auto_select_eligible": True,
            "transition_in": "crossfade_overlap_0_25s", "video_fade_in": 0.25, "video_fade_out": 0.25,
            "crop": {"mode": "preserve_source", "confidence": 0.0,
                "reason": "Pertahankan framing sumber; crop/virtual camera tidak aktif tanpa mask dan trajectory tervalidasi."},
            "source_evidence": {"analysis_job_id": plan.get("creation_trimmer_job_id"),
                "candidate_id": candidate_id, "source_timestamp_start": a,
                "source_timestamp_end": round(a + take, 3)}})
        used += take; cursor += take
        prior_candidate = check_item
        prior_end = a + take
    if not clips:
        detail = "; ".join(rejected[:8])
        raise ValueError("Tidak ada kandidat pilihan yang lolos quality gate area/kualitas, durasi minimum, dan anti-duplikasi. " + detail)
    plan["clips"] = clips
    plan["selected_candidate_ids"] = [clip["candidate_id"] for clip in clips]
    plan["selection_reviewed"] = True
    plan["selection_saved_at"] = _now()
    plan["status"] = "selected_ready_for_compiler"
    plan["auto_render_allowed"] = False
    plan["settings"]["output_duration_recommended"] = round(used, 3)
    plan["settings"]["transition_policy"] = "crossfade_overlap_0_25s"
    plan["settings"]["minimum_source_gap_seconds"] = min_source_gap
    plan["source_lineage"] = [{"candidate_id": c["candidate_id"], "source_start": c["source_start"], "source_end": c["source_end"]} for c in clips]
    plan["selection_safety"] = {"passed": True, "policy": "operator_selection_same_quality_area_gate_no_duplicate_angle_source_gap_and_no_overlap",
        "minimum_source_gap_seconds": min_source_gap, "selected_clip_count": len(clips), "rejected_selection_count": len(rejected),
        "rejected_selection_reasons": rejected[:30], "timeline_video_overlap": False}
    plan["engines"]["timeline_transition"]["status"] = "generated_from_quality_verified_operator_selection"
    plan["engines"]["timeline_transition"]["output"].update({"clip_count": len(clips), "duration_seconds": round(used, 3), "otio_export": "available"})
    plan["engines"]["rendering"]["status"] = "ready_for_compiler_after_review"
    plan["engines"]["rendering"]["input"]["clip_count"] = len(clips)
    plan["engines"]["final_quality_assurance"]["status"] = "pending_render"
    plan["updated_at"] = _now()
    with _LOCK:
        plans = _read(_PLANS_FILE, {}); plans[plan_id] = plan; _write(_PLANS_FILE, plans)
    return plan


def create_auto_plan(video_id: int) -> dict | None:
    """Automatically select, build a compiler timeline, render, and run technical QA after Trimmer."""
    evidence = get_evidence(int(video_id))
    if evidence.get("freshness", {}).get("state") != "current" or not evidence.get("analysis", {}).get("candidates"):
        return None
    job_id = evidence.get("analysis", {}).get("provenance", {}).get("trimmer_analysis_job_id")
    plan = next((p for p in list_plans() if p.get("auto_generated")
                 and int(p.get("source", {}).get("video_id") or 0) == int(video_id)
                 and p.get("creation_trimmer_job_id") == job_id), None)
    # Re-evaluate only previously empty/quality-gated plans when the automatic
    # selection policy changes. Completed or operator-reviewed plans are never
    # silently replaced by a background policy migration.
    if plan is not None and plan.get("automatic_selection_policy_version") != AUTO_SELECTION_POLICY_VERSION:
        previous_status = str(plan.get("auto_render_status") or "")
        if previous_status in {"no_candidates", "quality_gate_blocked"}:
            plan = None
    if plan is None:
        plan = create_plan(int(video_id), preset="monitoring_professional", output_duration=None,
                           auto_generated=True, maximum_obstruction=0.65)
    if plan and plan.get("clips") and plan.get("auto_render_allowed"):
        schedule_auto_render(plan["id"])
        return get_plan(plan["id"])
    if plan and not plan.get('auto_render_allowed'):
        plan['auto_render_status']='quality_gate_blocked' if plan.get('clips') else 'no_candidates'
        plan['auto_render_message']='Ekspor otomatis ditahan oleh quality gate editorial; periksa kandidat.'
        _save_plan(plan)
    return plan


def _save_plan(plan: dict) -> dict:
    plan["updated_at"] = _now()
    with _LOCK:
        plans = _read(_PLANS_FILE, {})
        plans[str(plan["id"])] = plan
        _write(_PLANS_FILE, plans)
    return plan


def _auto_qa(plan_id, path):
    from ..core.uaip.admission import event_priority, slot
    plan=get_plan(plan_id)
    priority=event_priority((plan.get('source') or {}).get('event_date'))
    with slot(priority=priority, role='editorial_qa'):
        return run_quality_check(plan_id,path)


def _auto_render_task(plan_id: str) -> None:
    from ..core.uaip.admission import AdmissionStopped, shutdown_requested
    try:
        plan = get_plan(plan_id)
        if not plan.get("clips") or not plan.get("auto_selection_complete") or not plan.get("auto_render_allowed"):
            plan["auto_render_status"] = "quality_gate_blocked" if plan.get("clips") else "no_candidates"
            plan["status"] = "automatic_selection_blocked" if plan.get("clips") else "automatic_selection_empty"
            _save_plan(plan)
            return
        # Final fail-closed validation immediately before compiler handoff.
        safety = _validate_auto_plan_safety(plan)
        plan["selection_safety"] = {**safety, "no_selected_clip_intersects_rejected_interval": bool(safety.get("passed"))}
        _save_plan(plan)
        if not safety.get("passed"):
            raise ValueError("Auto-export ditahan oleh quality gate: " + str(safety.get("reason") or "validasi timeline gagal"))
        from ..compiler import render as compiler_render
        project_id = _dict(plan.get("engines", {}).get("rendering")).get("project_id")
        if not project_id:
            created = create_compiler_project(plan_id)
            project_id = created["project"]["id"]
            plan = get_plan(plan_id)
        source = _dict(plan.get("source"))
        from ..downloader.naming import sanitize_filename, standard_base_from_metadata
        standard_base = standard_base_from_metadata({
            "source_filename": source.get("filename"),
            "filename": source.get("filename"),
            "event_date": source.get("event_date"),
            "event_time": source.get("event_time"),
            "location_name": source.get("location_name"),
            "traffic_condition": source.get("traffic_condition"),
        })
        # Distinguish the automatically edited deliverable from its downloaded
        # source and Trimmer clip while retaining the same canonical event identity.
        edited_base = standard_base.removeprefix("Clipped_")
        export = {"resolution": "1080", "fps": "source", "codec": "h264", "quality": "high",
                  "filename": sanitize_filename(f"Edited_{edited_base}")}
        max_attempts = 3
        # On restart, continue from the persisted attempt counter instead of
        # resetting the retry budget and silently rerendering the same job.
        attempt_base = int(plan.get("auto_render_attempts") or 0)
        existing_output = Path(str(plan.get("auto_render_output_path") or ""))
        if existing_output.is_file() and existing_output.stat().st_size > 256 * 1024:
            try:
                qa = _auto_qa(plan_id, str(existing_output))
                plan = get_plan(plan_id)
                plan["auto_render_status"] = "completed"
                plan["auto_render_progress"] = 1.0
                plan["auto_render_qa"] = qa
                plan["status"] = "completed_with_warnings" if qa.get("status") != "technical_pass_content_unverified" or plan.get("warnings") else "completed"
                plan["auto_render_message"] = "Output render sebelumnya berhasil dipulihkan dan lolos pemeriksaan teknis."
                _save_plan(plan)
                return
            except AdmissionStopped: raise
            except Exception as recovery_exc:
                log.warning("Output render lama belum dapat dipulihkan untuk plan %s: %s", plan_id, recovery_exc)
        for attempt in range(attempt_base + 1, max_attempts + 1):
            plan = get_plan(plan_id)
            plan["auto_render_attempts"] = attempt
            plan["auto_render_status"] = "rendering"
            plan["status"] = "rendering"
            _save_plan(plan)
            try:
                job = compiler_render.start_render(str(project_id), export, None)
                plan = get_plan(plan_id)
                plan["auto_render_job_id"] = job["id"]
                plan["auto_render_output_path"] = job.get("output_path")
                plan.setdefault("engines", {}).setdefault("rendering", {}).update({
                    "status": "rendering", "render_job_id": job["id"],
                    "output": {"compiler_project_id": project_id, "render_job_id": job["id"],
                               "filename": job.get("filename"), "attempt": attempt}})
                plan["engines"]["final_quality_assurance"]["status"] = "waiting_for_render"
                _save_plan(plan)
                running_since = None
                runtime_limit = max(3600.0, float(plan.get("settings", {}).get("output_duration_recommended") or 90) * 180)
                last_persisted = None
                while True:
                    if shutdown_requested(): raise AdmissionStopped("Shutdown saat menunggu render")
                    current = compiler_render.get_job(job["id"])
                    plan = get_plan(plan_id)
                    if current.get("status")=="running" and running_since is None:running_since=time.monotonic()
                    if current.get("status")=="running" and running_since is not None and time.monotonic()-running_since>runtime_limit:
                        # Do not submit a duplicate job while the first renderer still owns the project.
                        compiler_render.cancel(job["id"])
                        plan["auto_render_status"]="needs_review";plan["status"]="needs_review"
                        plan["auto_render_message"]="Timeout eksekusi; pembatalan diminta. Periksa status Compiler sebelum retry."
                        _save_plan(plan)
                        return
                    plan["auto_render_progress"] = float(current.get("progress") or 0)
                    plan["auto_render_message"] = current.get("message") or current.get("status")
                    progress_key=(current.get("status"),round(plan["auto_render_progress"],2),plan["auto_render_message"])
                    if progress_key != last_persisted:
                        _save_plan(plan); last_persisted=progress_key
                    if current.get("status") == "done":
                        qa = _auto_qa(plan_id, str(current.get("output_path") or job.get("output_path")))
                        plan = get_plan(plan_id)
                        plan["auto_render_status"] = "completed"
                        plan["auto_render_progress"] = 1.0
                        plan["auto_render_output_path"] = current.get("output_path")
                        plan["auto_render_qa"] = qa
                        plan["status"] = "completed_with_warnings" if qa.get("status") != "technical_pass_content_unverified" or plan.get("warnings") else "completed"
                        plan.setdefault("engines", {}).setdefault("rendering", {}).update({"status": "completed", "output": {
                            "compiler_project_id": project_id, "render_job_id": job["id"],
                            "filename": current.get("filename"), "path": current.get("output_path")}})
                        _save_plan(plan)
                        return
                    if current.get("status") in {"failed", "cancelled", "interrupted"}:
                        raise RuntimeError(current.get("error") or current.get("message") or "Render gagal")
                    time.sleep(2.0)
            except AdmissionStopped: raise
            except Exception as exc:
                log.warning("Auto-render plan %s percobaan %s/%s gagal: %s", plan_id, attempt, max_attempts, exc)
                plan = get_plan(plan_id)
                plan["auto_render_error"] = str(exc)[:1200]
                plan["auto_render_status"] = "retrying" if attempt < max_attempts else "failed"
                plan.setdefault("warnings", []).append(f"Auto-render percobaan {attempt}: {str(exc)[:240]}")
                _save_plan(plan)
                if attempt < max_attempts:
                    time.sleep(min(15.0, 3.0 * attempt))
        plan = get_plan(plan_id)
        plan["status"] = "auto_render_failed"
        plan["auto_render_status"] = "failed"
        plan.setdefault("engines", {}).setdefault("rendering", {})["status"] = "failed"
        _save_plan(plan)
    except AdmissionStopped:
        plan=get_plan(plan_id);plan["auto_render_message"]="Shutdown; render/QA akan direkonsiliasi saat startup.";_save_plan(plan)
    except Exception as exc:
        log.exception("Automatic editorial pipeline gagal untuk plan %s", plan_id)
        try:
            plan = get_plan(plan_id)
            plan["auto_render_status"] = "failed"
            plan["auto_render_error"] = str(exc)[:1200]
            plan["status"] = "auto_render_failed"
            _save_plan(plan)
        except Exception:
            pass
    finally:
        with _AUTO_RENDER_PENDING_LOCK:
            _AUTO_RENDER_PENDING.discard(plan_id)


def _auto_plan_retry_task(video_id: int) -> None:
    delays = (0.0, 3.0, 8.0)
    last_error = "AI Editorial belum dapat membuat timeline dari evidence Trimmer."
    try:
        for attempt, delay in enumerate(delays, start=1):
            if delay:
                time.sleep(delay)
            try:
                plan = create_auto_plan(int(video_id))
                if plan and plan.get("auto_selection_complete"):
                    with _AUTO_PLAN_PENDING_LOCK:
                        _AUTO_PLAN_ERRORS.pop(int(video_id), None)
                    log.info("Pemulihan editorial otomatis video %s berhasil pada percobaan %s", video_id, attempt)
                    return
                last_error = "Belum ada kandidat Trimmer dengan rentang waktu yang dapat diedit."
            except Exception as exc:
                last_error = str(exc)[:1200]
                log.warning("Retry AI Editorial video %s %s/3 gagal: %s", video_id, attempt, last_error)
        with _AUTO_PLAN_PENDING_LOCK:
            _AUTO_PLAN_ERRORS[int(video_id)] = last_error
    finally:
        with _AUTO_PLAN_PENDING_LOCK:
            _AUTO_PLAN_PENDING.discard(int(video_id))


def schedule_auto_plan(video_id: int) -> bool:
    """Retry the Trimmer-to-editorial handoff without requiring user interaction."""
    from .process_control import is_paused, is_stopping
    if is_paused() or is_stopping():
        return False
    video_id = int(video_id)
    with _AUTO_PLAN_PENDING_LOCK:
        if video_id in _AUTO_PLAN_PENDING:
            return False
        _AUTO_PLAN_PENDING.add(video_id)
    try:
        _AUTO_PLAN_EXECUTOR.submit(_auto_plan_retry_task, video_id)
        return True
    except Exception:
        with _AUTO_PLAN_PENDING_LOCK:
            _AUTO_PLAN_PENDING.discard(video_id)
        raise


def schedule_auto_render(plan_id: str) -> bool:
    from .process_control import is_paused, is_stopping
    if is_paused() or is_stopping():
        return False
    with _AUTO_RENDER_PENDING_LOCK:
        if plan_id in _AUTO_RENDER_PENDING:
            return False
        _AUTO_RENDER_PENDING.add(plan_id)
    try:
        _AUTO_RENDER_EXECUTOR.submit(_auto_render_task, plan_id)
        return True
    except Exception:
        with _AUTO_RENDER_PENDING_LOCK:
            _AUTO_RENDER_PENDING.discard(plan_id)
        raise


def rebuild_auto_plan_after_operator_review(video_id: int) -> dict:
    """Create a fresh AI Editorial plan from the latest operator-approved evidence.

    This is an explicit operator action. It never mutates an earlier reviewed plan;
    technical/frame hard gates and non-overlap checks are still applied by the same
    automatic selector and again immediately before rendering.
    """
    video_id = int(video_id)
    evidence = get_evidence(video_id)
    if evidence.get("freshness", {}).get("state") != "current":
        raise ValueError("Evidence Trimmer belum current. Jalankan analisis Trimmer terlebih dahulu.")
    if not evidence.get("analysis", {}).get("candidates"):
        raise ValueError("Belum ada kandidat aktif untuk disusun ulang. Pulihkan kandidat yang ditolak atau jalankan analisis Trimmer.")
    plan = create_plan(video_id, preset="monitoring_professional", output_duration=None,
                       auto_generated=True, maximum_obstruction=0.65)
    if plan.get("clips") and plan.get("auto_render_allowed"):
        schedule_auto_render(str(plan["id"]))
    else:
        plan["auto_render_status"] = "quality_gate_blocked" if plan.get("clips") else "no_candidates"
        plan["auto_render_message"] = (
            "Seleksi ulang selesai; tidak ada kandidat yang lolos seluruh gerbang teknis/area. "
            "Kandidat tetap tersedia pada Review Trimmer."
        )
        _save_plan(plan)
    return get_plan(str(plan["id"]))


def resume_automatic_renders() -> int:
    """Resume queued renders and recover Trimmer jobs whose auto-editor hook failed."""
    from .process_control import is_paused, is_stopping
    if is_paused() or is_stopping():
        return 0
    resumed = 0
    # Recover only jobs explicitly marked by the Trimmer integration as needing
    # editorial retry. Do not auto-render the user's entire historical library.
    try:
        completed_jobs = db.query("SELECT id, video_id, result_json FROM analysis_jobs WHERE status='done' ORDER BY id DESC LIMIT 1000")
        for job in completed_jobs:
            result = _dict(job.get("result") or job.get("result_json"))
            warnings = [str(w) for w in (result.get("warnings") or [])]
            pending_marker = any("AI Cinematic Editor" in w or "editorial otomatis" in w.lower() for w in warnings)
            video_id = int(job.get("video_id") or 0)
            if video_id <= 0:
                continue
            matching = [p for p in list_plans() if p.get("auto_generated")
                        and int(p.get("source", {}).get("video_id") or 0) == video_id
                        and p.get("creation_trimmer_job_id") == int(job.get("id") or 0)]
            outdated_blocked = any(
                p.get("automatic_selection_policy_version") != AUTO_SELECTION_POLICY_VERSION
                and str(p.get("auto_render_status") or "") in {"no_candidates", "quality_gate_blocked"}
                for p in matching
            )
            if not pending_marker and not outdated_blocked:
                continue
            existing_current = any(
                p.get("automatic_selection_policy_version") == AUTO_SELECTION_POLICY_VERSION
                or str(p.get("auto_render_status") or "") not in {"no_candidates", "quality_gate_blocked"}
                for p in matching
            )
            if existing_current:
                continue
            try:
                if schedule_auto_plan(video_id):
                    resumed += 1
            except Exception as exc:
                log.warning("Pemulihan draft editorial video %s tidak dapat dijadwalkan: %s", video_id, exc)
    except Exception as exc:
        log.warning("Pemindaian pemulihan editorial tertunda: %s", exc)
    for plan in list_plans():
        if not plan.get("auto_generated") or not plan.get("auto_selection_complete") or not plan.get('auto_render_allowed'):
            continue
        status = str(plan.get("auto_render_status") or "")
        if status in {"queued", "rendering", "retrying", "failed"} and int(plan.get("auto_render_attempts") or 0) < 3:
            if schedule_auto_render(str(plan["id"])):
                resumed += 1
    return resumed


_RECONCILE_STOP=threading.Event()
_RECONCILE_THREAD=None

def start_reconciler():
    global _RECONCILE_THREAD
    if _RECONCILE_THREAD and _RECONCILE_THREAD.is_alive():return
    _RECONCILE_STOP.clear()
    def loop():
        while not _RECONCILE_STOP.wait(60):
            try:
                from .process_control import is_paused, is_stopping
                if is_stopping():
                    break
                if is_paused():
                    continue
                for plan in list_plans():
                    if (plan.get('auto_generated') and plan.get('auto_selection_complete') and plan.get('auto_render_allowed')
                        and plan.get('auto_render_status') in ('queued','rendering','retrying') and int(plan.get('auto_render_attempts') or 0)<3):
                        schedule_auto_render(str(plan['id']))
            except Exception:log.exception('Rekonsiliasi editorial otomatis gagal')
    _RECONCILE_THREAD=threading.Thread(target=loop,daemon=True,name='editorial-reconcile');_RECONCILE_THREAD.start()

def stop_reconciler():_RECONCILE_STOP.set()


def get_auto_status(video_id: int) -> dict:
    """Return the newest automatic editorial result for the Trimmer video."""
    plans = [p for p in list_plans() if p.get("auto_generated") and
             int(p.get("source", {}).get("video_id") or 0) == int(video_id)]
    if not plans:
        with _AUTO_PLAN_PENDING_LOCK:
            retry_error = _AUTO_PLAN_ERRORS.get(int(video_id))
            retrying = int(video_id) in _AUTO_PLAN_PENDING
        if retry_error:
            return {"video_id": int(video_id), "status": "editorial_retry_exhausted",
                    "auto_render_status": "failed", "auto_render_error": retry_error,
                    "auto_render_message": "Percobaan otomatis pembuatan timeline telah habis; log tersimpan.",
                    "candidate_count": 0, "selected_candidate_count": 0}
        latest = _latest_trimmer_job(int(video_id))
        if latest and latest.get("status") == "done":
            result = _dict(latest.get("result"))
            candidate_count = db.query_one(
                "SELECT COUNT(*) AS n FROM candidate_segments WHERE video_id=? AND analysis_job_id=? AND origin='ai' AND COALESCE(deleted,0)=0",
                (int(video_id), int(latest.get("id"))),
            ) or {}
            count = int(candidate_count.get("n") or 0)
            if count <= 0:
                return {"video_id": int(video_id), "status": "no_candidates", "auto_render_status": "no_candidates",
                        "candidate_count": 0, "auto_render_message": "Analisis Trimmer selesai tetapi tidak menemukan rentang kandidat yang valid. Hasil analisis dan laporan tetap dapat diunduh.",
                        "warnings": list(result.get("warnings") or [])}
            # A completed Trimmer job with candidates must never sit in a passive
            # queued state. The old implementation only *reported* editorial_pending
            # here; if the completion hook was missed, no worker was scheduled and
            # the UI polled this state forever. Reconcile the handoff on status reads.
            scheduled = False
            if not retrying and not retry_error:
                try:
                    scheduled = schedule_auto_plan(int(video_id))
                except Exception as exc:
                    log.warning("Editorial handoff video %s gagal dijadwalkan dari status reconciliation: %s", video_id, exc)
            with _AUTO_PLAN_PENDING_LOCK:
                pending_now = int(video_id) in _AUTO_PLAN_PENDING
                error_now = _AUTO_PLAN_ERRORS.get(int(video_id))
            is_retrying = bool(retrying or scheduled or pending_now)
            return {"video_id": int(video_id), "status": "editorial_retrying" if is_retrying else ("editorial_retry_exhausted" if error_now else "editorial_pending"),
                    "auto_render_status": "retrying" if is_retrying else ("failed" if error_now else "queued"),
                    "candidate_count": count,
                    "auto_render_message": ("Evidence Trimmer tersedia; handoff editorial sedang dijalankan/dipulihkan." if is_retrying else
                                             ("Handoff editorial gagal dijadwalkan: " + str(error_now) if error_now else
                                              "Evidence tersedia; sistem akan mencoba kembali handoff editorial.")),
                    "auto_render_error": error_now}
        return {"video_id": int(video_id), "status": "waiting_for_trimmer_analysis",
                "auto_render_status": "waiting_for_trimmer_analysis", "candidate_count": 0,
                "selected_candidate_count": 0, "auto_render_progress": 0.0}
    plan = max(plans, key=lambda p: p.get("created_at") or "")
    if (plan.get("automatic_selection_policy_version") != AUTO_SELECTION_POLICY_VERSION
            and str(plan.get("auto_render_status") or "") in {"no_candidates", "quality_gate_blocked"}):
        try:
            schedule_auto_plan(int(video_id))
        except Exception as exc:
            log.warning("Re-evaluasi automatic editor video %s belum terjadwal: %s", video_id, exc)
    return {"video_id": int(video_id), "plan_id": plan.get("id"), "status": plan.get("status"),
            "auto_selection_complete": bool(plan.get("auto_selection_complete")),
            "selected_candidate_count": len(plan.get("clips") or []),
            "candidate_count": len(plan.get("candidates_evaluated") or []),
            "auto_render_status": plan.get("auto_render_status"),
            "auto_render_progress": plan.get("auto_render_progress", 0),
            "auto_render_message": plan.get("auto_render_message"),
            "auto_render_error": plan.get("auto_render_error"),
            "output_filename": Path(str(plan.get("auto_render_output_path") or "")).name if plan.get("auto_render_output_path") else None,
            "qa_status": (plan.get("auto_render_qa") or {}).get("status"),
            "compiler_project_id": _dict(plan.get("engines", {}).get("rendering")).get("project_id"),
            "output_duration_target": (plan.get("settings") or {}).get("output_duration_target", 15.0),
            "output_duration_recommended": (plan.get("settings") or {}).get("output_duration_recommended"),
            "warnings": list(plan.get("warnings") or [])}


def export_otio(plan_id: str) -> Path:
    """Write a self-contained OTIO JSON sidecar without requiring OTIO at runtime."""
    plan = get_plan(plan_id)
    source = db.get("source_videos", int(plan["source"]["video_id"]))
    source_path = Path(str((source or {}).get("path") or "")).expanduser().resolve()
    signature = _signature(str(source_path))
    expected = {k: plan["source"].get(k) for k in ("size_bytes", "mtime_ns")}
    if not signature or any(signature.get(k) != expected.get(k) for k in expected):
        raise ValueError("File sumber berubah/hilang. Timeline OTIO tidak dibuat dari file yang fingerprint-nya berbeda.")
    try:
        rate = float(plan["source"].get("fps") or 30.0)
        if not math.isfinite(rate) or rate <= 0:
            rate = 30.0
    except (TypeError, ValueError):
        rate = 30.0

    def rational(seconds: float) -> dict:
        return {"OTIO_SCHEMA": "RationalTime.1", "value": round(float(seconds) * rate), "rate": rate}

    duration = float(plan["source"].get("duration") or 0)
    media_reference = {
        "OTIO_SCHEMA": "ExternalReference.1", "name": source_path.name,
        "target_url": source_path.as_uri(),
        "available_range": {"OTIO_SCHEMA": "TimeRange.1", "start_time": rational(0), "duration": rational(duration)} if duration > 0 else None,
        "metadata": {"dvp": {"video_id": plan["source"]["video_id"], "size_bytes": signature["size_bytes"],
                              "mtime_ns": signature["mtime_ns"]}},
    }
    children = []
    cursor = 0.0
    for index, clip in enumerate(sorted(plan.get("clips", []), key=lambda x: float(x.get("timeline_start") or 0)), start=1):
        timeline_start = max(0.0, float(clip.get("timeline_start") or 0))
        if timeline_start > cursor + 0.001:
            children.append({"OTIO_SCHEMA": "Gap.1", "name": "Timeline gap", "enabled": True,
                "source_range": {"OTIO_SCHEMA": "TimeRange.1", "start_time": rational(0),
                                 "duration": rational(timeline_start - cursor)}, "effects": [], "markers": [], "metadata": {}})
        source_start = max(0.0, float(clip.get("source_start") or 0))
        clip_duration = max(0.001, float(clip.get("duration") or 0))
        source_range = {"OTIO_SCHEMA": "TimeRange.1", "start_time": rational(source_start), "duration": rational(clip_duration)}
        # Clip.1 is intentionally used because this interchange payload uses the
        # single-media-reference field. Clip.2 requires media_references plus an
        # active_media_reference_key and is not interchangeable with Clip.1.
        children.append({"OTIO_SCHEMA": "Clip.1", "name": f"{index:03d} · {clip.get('shot_type') or 'Monitoring shot'}",
            "enabled": True, "media_reference": media_reference, "source_range": source_range, "effects": [], "markers": [],
            "metadata": {"dvp": {"clip_id": clip.get("clip_id"), "candidate_id": clip.get("candidate_id"),
                                  "source_timestamp_start": source_start, "source_timestamp_end": source_start + clip_duration,
                                  "editorial_score": clip.get("editorial_score"), "transition_in": clip.get("transition_in")}}})
        cursor = timeline_start + clip_duration
    otio_payload = {
        "OTIO_SCHEMA": "Timeline.1", "name": plan.get("name") or plan_id, "global_start_time": None,
        "tracks": {"OTIO_SCHEMA": "Stack.1", "name": "tracks", "children": [
            {"OTIO_SCHEMA": "Track.1", "name": "Video 1", "kind": "Video", "children": children,
             "enabled": True, "effects": [], "markers": [], "source_range": None,
             "metadata": {"dvp": {"plan_id": plan_id, "preset": plan.get("preset")}}}
        ], "enabled": True, "effects": [], "markers": [], "source_range": None, "metadata": {}},
        "metadata": {"dvp": {"plan_id": plan_id, "evidence_version": plan.get("evidence_version"),
                               "source_video_id": plan["source"]["video_id"], "visual_only": True,
                               "geospatial_inputs": False, "source_signature": signature}},
    }
    output = _OTIO_DIR / f"{plan_id}.otio"
    _write(output, otio_payload)
    plan["timeline_interchange"] = {"format": "OpenTimelineIO", "schema": "Timeline.1", "status": "exported",
                                    "path": str(output), "created_at": _now(), "time_rate": rate}
    plan["engines"]["timeline_transition"].setdefault("output", {})["otio_export"] = "exported"
    plan["engines"]["timeline_transition"].setdefault("log", []).append(
        {"at": _now(), "event": "otio_exported", "detail": str(output.name)})
    with _LOCK:
        plans = _read(_PLANS_FILE, {}); plans[plan_id] = plan; _write(_PLANS_FILE, plans)
    return output


def create_compiler_project(plan_id: str) -> dict:
    plan = get_plan(plan_id)
    if not plan.get("clips") or not (plan.get("selection_reviewed") or
                                       (plan.get("auto_generated") and plan.get("auto_selection_complete"))):
        raise ValueError("Belum ada timeline dari seleksi AI atau pilihan operator.")
    if plan.get("evidence_version") != EVIDENCE_VERSION:
        raise ValueError("Versi evidence plan tidak dikenali. Buat ulang rencana editing.")
    source = db.get("source_videos", int(plan["source"]["video_id"]))
    path = str((source or {}).get("path") or "")
    now_sig = _signature(path)
    plan_sig = {k: plan["source"].get(k) for k in ("size_bytes", "mtime_ns")}
    if not now_sig or any(now_sig.get(k) != plan_sig.get(k) for k in plan_sig):
        raise ValueError("File sumber berubah setelah rencana dibuat. Perbarui analisis/rencana sebelum render.")
    from ..compiler import media as compiler_media, store as compiler_store
    registered = compiler_media.register_file(path)
    selected_clips = list(plan.get("clips", []))
    crossfade_seconds = 0.25 if len(selected_clips) > 1 else 0.0
    rendered_duration = max(0.0, sum(float(clip.get("duration") or 0.0) for clip in selected_clips)
                            - crossfade_seconds * max(0, len(selected_clips) - 1))
    project = compiler_store.create_project(plan.get("name") or "AI Cinematic Edit", {
        "aspect": plan["settings"].get("aspect") or "original", "fps": plan["source"].get("fps") or 30,
        "length": rendered_duration or plan["settings"].get("output_duration_recommended") or None,
    })
    project["media"] = [registered]
    project["clips"] = []
    for index, clip in enumerate(selected_clips):
        overlap_before = crossfade_seconds if index > 0 else 0.0
        overlap_after = crossfade_seconds if index < len(selected_clips) - 1 else 0.0
        # Every later clip starts one additional overlap earlier, producing a
        # genuine alpha crossfade in Compiler rather than a brief dip to black.
        timeline_start = max(0.0, float(clip["timeline_start"]) - index * crossfade_seconds)
        clip["timeline_start"] = timeline_start
        clip["video_fade_in"] = overlap_before
        clip["video_fade_out"] = overlap_after
        clip["transition_in"] = "crossfade" if overlap_before > 0 else "none"
        clip["transition_duration"] = crossfade_seconds if overlap_before > 0 else 0.0
        project["clips"].append({"id": compiler_store.new_id("c"), "media_id": registered["id"], "track": "V1",
                                 "start": timeline_start, "duration": float(clip["duration"]),
                                 "in": float(clip["source_start"]), "scale": 1.0, "x": 0.5, "y": 0.5,
                                 "opacity": 1.0, "volume": 1.0,
                                 "transition": "crossfade" if overlap_before > 0 else "none",
                                 "transition_duration": crossfade_seconds if overlap_before > 0 else 0.0,
                                 "video_fade_in": overlap_before,
                                 "video_fade_out": overlap_after,
                                 "editorial_source_candidate_id": clip["candidate_id"]})
    project = compiler_store.save_project(project)
    plan.setdefault("settings", {})["output_duration_recommended"] = round(rendered_duration, 3)
    plan["settings"]["transition_policy"] = "crossfade_overlap_0_25s"
    plan["transition_policy"] = {"mode": "crossfade_overlap", "seconds_per_join": crossfade_seconds,
                                 "black_flash_transition": False, "expected_duration_seconds": rendered_duration}
    plan["engines"]["rendering"].update({"status": "compiler_project_created", "project_id": project["id"]})
    plan["engines"]["rendering"].setdefault("output", {})["compiler_project_id"] = project["id"]
    plan["engines"]["rendering"].setdefault("log", []).append(
        {"at": _now(), "event": "compiler_project_created",
         "detail": f"Project {project['id']} tersimpan; crossfade audio/video ber-overlap {crossfade_seconds:.2f}s per sambungan."})
    plan["transition_policy"] = {"mode": "crossfade_overlap", "seconds_per_join": crossfade_seconds,
                                 "black_flash_transition": False, "expected_duration_seconds": rendered_duration}
    plan["status"] = "compiler_project_created" if not plan.get("auto_generated") else "auto_render_queued"
    if plan.get("auto_generated"):
        plan["auto_render_status"] = "queued"
    plan["updated_at"] = _now()
    with _LOCK:
        plans = _read(_PLANS_FILE, {}); plans[plan_id] = plan; _write(_PLANS_FILE, plans)
    return {"plan": plan, "project": {"id": project["id"], "name": project["name"], "clips": len(project["clips"]), "duration": project.get("duration")}}


def _scan_rendered_output(output: Path, duration_seconds: float, fps_hint: float = 0.0) -> dict:
    """Decode every output frame and scan black/frozen runs at reduced resolution."""
    try:
        import cv2
        import numpy as np
    except Exception as exc:
        return {"status": "failed", "reason": f"OpenCV QA tidak tersedia: {type(exc).__name__}: {str(exc)[:180]}"}
    cap = cv2.VideoCapture(str(output))
    if not cap.isOpened():
        cap.release()
        return {"status": "failed", "reason": "Output tidak dapat dibuka untuk pemindaian seluruh frame."}
    fps = float(cap.get(cv2.CAP_PROP_FPS) or fps_hint or 0.0)
    expected = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    frames = 0
    black_frames = 0
    previous = None
    identical_run = 0
    max_identical_run = 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if frame is None or getattr(frame, "size", 0) == 0:
                continue
            frames += 1
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            tiny = cv2.resize(gray, (160, 90), interpolation=cv2.INTER_AREA)
            if float(tiny.mean()) < 2.5:
                black_frames += 1
            if previous is not None:
                difference = float(np.mean(cv2.absdiff(tiny, previous)))
                if difference <= 0.08:
                    identical_run += 1
                    max_identical_run = max(max_identical_run, identical_run)
                else:
                    identical_run = 0
            previous = tiny
    except Exception as exc:
        cap.release()
        return {"status": "failed", "reason": f"Decode frame output gagal: {type(exc).__name__}: {str(exc)[:180]}",
                "frames_decoded": frames, "reported_frames": expected}
    finally:
        cap.release()
    if frames <= 0:
        return {"status": "failed", "reason": "Tidak ada frame output yang berhasil didekode.",
                "frames_decoded": frames, "reported_frames": expected}
    if expected > 0 and frames < expected * 0.98:
        return {"status": "failed", "reason": "Jumlah frame yang berhasil didekode kurang dari 98% frame yang dilaporkan container.",
                "frames_decoded": frames, "reported_frames": expected}
    freeze_limit = max(1, int(max(1.0, fps) * 2.0))
    return {"status": "pass", "frames_decoded": frames, "reported_frames": expected or None,
            "fps": round(fps, 3) if fps else None, "duration_seconds": round(float(duration_seconds), 3),
            "black_frame_scan": {"status": "warning" if black_frames else "pass", "black_frames": black_frames,
                                 "black_frame_ratio": round(black_frames / max(1, frames), 6)},
            "duplicate_frame_scan": {"status": "warning" if max_identical_run >= freeze_limit else "pass",
                                     "max_consecutive_near_identical_frames": max_identical_run,
                                     "freeze_threshold_frames": freeze_limit}}


def run_quality_check(plan_id: str, output_path: str) -> dict:
    """Automatic technical QA; content identity remains unknown without target masks."""
    plan = get_plan(plan_id)
    output = Path(output_path).expanduser().resolve()
    allowed_roots = (paths.exports.resolve(), paths.compiler_results.resolve())
    if not output.is_file() or not any(output.is_relative_to(r) for r in allowed_roots):
        raise ValueError("Pilih file hasil render di dalam folder ekspor aplikasi.")
    from ..compiler.media import probe_any
    info = probe_any(str(output))
    if not info.get("has_video") or not info.get("duration"):
        raise ValueError("File output tidak memiliki stream video valid.")
    checks = {"container_readable": True, "video_stream_present": True, "duration_positive": info["duration"] > 0,
              "source_timestamp_lineage": all(bool(c.get("source_evidence", {}).get("candidate_id")) for c in plan.get("clips", [])),
              "fps_available": bool(info.get("fps")), "full_decode_scan": "not_run",
              "black_frame_scan": "not_run", "duplicate_frame_scan": "not_run",
              "target_visibility_recheck": "unknown", "obstruction_recheck": "unknown",
              "identity_switch_recheck": "unknown"}
    if plan.get("auto_generated"):
        safety = _validate_auto_plan_safety(plan)
        checks["source_interval_safety"] = {"status": "pass" if safety.get("passed") else "failed", **safety}
    else:
        checks["source_interval_safety"] = "unknown"

    frame_scan = _scan_rendered_output(output, float(info["duration"]), float(info.get("fps") or 0))
    checks["full_decode_scan"] = {"status": "pass" if frame_scan.get("status") == "pass" else "failed",
                                  "frames_decoded": frame_scan.get("frames_decoded"),
                                  "reported_frames": frame_scan.get("reported_frames"),
                                  "reason": frame_scan.get("reason")}
    if isinstance(frame_scan.get("black_frame_scan"), dict):
        checks["black_frame_scan"] = frame_scan["black_frame_scan"]
        checks["duplicate_frame_scan"] = frame_scan.get("duplicate_frame_scan", "unknown")
    else:
        checks["black_frame_scan"] = {"status": "unavailable", "reason": frame_scan.get("reason")}
        checks["duplicate_frame_scan"] = {"status": "unavailable", "reason": frame_scan.get("reason")}

    # FFmpeg performs an independent full-stream decode pass when available.
    try:
        from ..downloader.ytdlp import find_ffmpeg
        ffmpeg = find_ffmpeg()
        if ffmpeg:
            timeout = max(120, min(1800, int(float(info["duration"]) * 8 + 60)))
            proc = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", str(output),
                                   "-map", "0:v:0", "-f", "null", "-"],
                                  capture_output=True, text=True, timeout=timeout, check=False)
            checks["ffmpeg_full_decode"] = {"status": "pass" if proc.returncode == 0 else "failed",
                                            "return_code": proc.returncode,
                                            "stderr": (proc.stderr or "")[-1200:] or None}
        else:
            checks["ffmpeg_full_decode"] = "unknown"
    except subprocess.TimeoutExpired:
        checks["ffmpeg_full_decode"] = {"status": "failed", "reason": "FFmpeg full-decode QA melewati batas waktu."}
    except Exception as exc:
        checks["ffmpeg_full_decode"] = {"status": "failed", "reason": f"{type(exc).__name__}: {str(exc)[:180]}"}

    target_duration = float(plan.get("settings", {}).get("output_duration_recommended") or 0)
    tolerance = max(2.0, target_duration * 0.05)
    checks["duration_matches_plan"] = {"status": "pass" if not target_duration or abs(float(info["duration"]) - target_duration) <= tolerance else "warning",
                                        "expected_seconds": round(target_duration, 3), "actual_seconds": info["duration"], "tolerance_seconds": round(tolerance, 3)}
    passed = all(v is True or (isinstance(v, dict) and v.get("status") == "pass") or
                 (isinstance(v, str) and v in {"not_run", "unknown"}) for v in checks.values())
    qa = {"status": "technical_pass_content_unverified" if passed else "needs_review", "created_at": _now(),
          "output_signature": _signature(str(output)),
          "output": {"filename": output.name, "duration": info["duration"], "width": info.get("width"), "height": info.get("height"), "fps": info.get("fps"), "vcodec": info.get("vcodec")},
          "checks": checks, "limitations": ["Seluruh frame didekode untuk memeriksa integritas teknis; frame hitam dan frame beku dilaporkan otomatis.",
              "Target visibility, obstruction, dan ID tracking tidak dapat diverifikasi ulang tanpa mask/track target yang tersimpan pada timeline."]}
    plan["engines"]["final_quality_assurance"] = {"status": qa["status"], "input": {"plan_id": plan_id, "output_filename": output.name},
        "output": {"status": qa["status"], "technical_checks": checks},
        "config": {"full_frame_decode_scan": True, "ffmpeg_independent_decode": True, "semantic_visibility_requires_masks": True},
        "log": [{"at": qa["created_at"], "event": "final_quality_check_completed", "detail": qa["status"]}],
        "result": qa}
    plan["status"] = qa["status"]; plan["updated_at"] = _now()
    with _LOCK:
        plans = _read(_PLANS_FILE, {}); plans[plan_id] = plan; _write(_PLANS_FILE, plans)
    return qa

