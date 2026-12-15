"""Explicit Trimmer-result export, independent of the AI Editorial render handoff.

This reuses the existing Trimmer candidate -> final timeline -> FFmpeg export pipeline.
It does not rerun AI inference and does not disable technical post-render QA.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from ..database import db
from . import export_service, naming_service, timeline_service


class TrimmerExportError(RuntimeError):
    pass


def _fallback_filename(final: dict, video: dict) -> str:
    """Build the standard Trimmer filename while keeping unknown event time explicit."""
    from ..downloader.naming import standard_base_from_metadata

    raw_meta = video.get("source_meta") or video.get("source_meta_json") or {}
    if isinstance(raw_meta, str):
        try:
            raw_meta = json.loads(raw_meta)
        except (TypeError, ValueError):
            raw_meta = {}
    meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    meta.update({
        "source_filename": video.get("filename"),
        "filename": video.get("filename"),
        "event_date": final.get("event_date") or video.get("event_date") or meta.get("event_date"),
        "event_time": final.get("event_time") or video.get("event_time") or meta.get("event_time"),
        "location_name": final.get("location_name") or video.get("location_name") or meta.get("location_name"),
        "traffic_condition": final.get("traffic_condition") or video.get("traffic_condition") or meta.get("traffic_condition"),
    })
    base = standard_base_from_metadata(meta, location_fallback=final.get("location_name"))
    return f"Clipped_{base.removeprefix('Clipped_')}.mp4"


def _latest_job(final_id: int) -> dict | None:
    return db.query_one(
        "SELECT * FROM export_jobs WHERE final_video_id=? AND kind='final' ORDER BY id DESC LIMIT 1",
        (int(final_id),),
    )


def _job_state(final: dict, job: dict | None) -> dict:
    if not job:
        return {"status": "ready", "final_video_id": int(final["id"]), "export_id": None,
                "progress": 0.0, "message": "Timeline Trimmer siap diekspor.",
                "output_directory": str(export_service.output_dir_for(final))}
    status = str(job.get("status") or "queued")
    output_path = str(job.get("output_path") or "")
    exists = bool(output_path and os.path.isfile(output_path))
    if status == "done" and not exists:
        status = "missing_output"
    report = final.get("selection_report_json") or final.get("selection_report") or {}
    if isinstance(report, str):
        try:
            report = json.loads(report)
        except (TypeError, ValueError):
            report = {}
    report = report if isinstance(report, dict) else {}
    return {
        "status": status, "final_video_id": int(final["id"]), "export_id": int(job["id"]),
        "progress": float(job.get("progress") or 0.0),
        "message": job.get("error") or job.get("wait_reason") or job.get("stage") or status,
        "stage": job.get("stage"), "wait_reason": job.get("wait_reason"),
        "output_filename": Path(output_path).name if output_path else final.get("output_filename"),
        "output_path": output_path if exists else None,
        "output_directory": str(Path(output_path).parent) if exists else str(export_service.output_dir_for(final)),
        "download_url": f"/api/exports/{int(job['id'])}/download" if status == "done" and exists else None,
        "error": job.get("error"),
        "direct_review_fallback": report.get("selection_mode") == "explicit_operator_direct_export_fallback",
        "quality_warning_count": len(report.get("candidate_quality_warnings") or []),
    }


def export_status(video_id: int) -> dict:
    video = db.get("source_videos", int(video_id))
    if not video:
        raise TrimmerExportError(f"Video sumber {video_id} tidak ditemukan.")
    row = db.query_one("SELECT id FROM final_videos WHERE source_video_id=? ORDER BY id DESC LIMIT 1", (int(video_id),))
    if not row:
        return {"status": "not_requested", "video_id": int(video_id),
                "message": "Ekspor langsung belum diminta. Jalur ini tidak menunggu AI Editorial."}
    final = timeline_service.get_final(int(row["id"]))
    job = _latest_job(int(row["id"]))
    return {"video_id": int(video_id), **_job_state(final, job)}


def _build_direct_review_timeline(video_id: int, final: dict, candidates: list[dict], target: int) -> tuple[dict, list[str]]:
    """Build a transparent operator-requested fallback when AI auto-selection is empty.

    Explicit operator action still cannot bypass the production evidence gates.
    Only candidates with confirmed template-area match, passed frame QA, stable
    framing, sharpness, and five-second source spacing are eligible. Rejected
    scenes remain reviewable but cannot be exported through this path.
    """
    final_id = int(final["id"])
    # Explicit export is not permission to bypass forbidden-scene, area, or quality gates.
    timeline = timeline_service.create_video_output(video_id, target=target, auto_select=False)
    source = db.get("source_videos", int(video_id)) or {}
    source_duration = float(source.get("duration") or 0.0)
    from .editorial_pipeline import _candidate_blocks_auto_cut, _same_camera_shot
    ordered = sorted((c for c in candidates if not _candidate_blocks_auto_cut({**c, "candidate_id": c.get("id")})),
                     key=lambda c: (float(c.get("start") or 0.0), int(c.get("id") or 0)))
    used = 0.0
    previous_end = 0.0
    included = []
    warnings = []
    for candidate in ordered:
        try:
            left = float(candidate.get("start"))
            right = float(candidate.get("end"))
            if not (left >= 0 and right > left and right - left >= 0.5):
                raise ValueError("rentang kosong/terlalu pendek")
            if source_duration > 0:
                if left >= source_duration:
                    raise ValueError("awal segmen melewati durasi sumber")
                right = min(right, source_duration)
            # Never bridge a rejected interval, cut near-contiguous fragments, or
            # re-use the same visual camera angle in the fallback path.
            previous_candidate = next((c for c in reversed(candidates) if int(c.get("id") or 0) == int(included[-1])), None) if included else None
            if previous_candidate:
                source_gap = left - float(previous_candidate.get("end") or 0)
                if source_gap < 5.0:
                    raise ValueError(f"jarak antar potongan hanya {source_gap:.2f}s; minimum 5.0s")
                if _same_camera_shot({**previous_candidate, "video_id": video_id}, {**candidate, "video_id": video_id}):
                    raise ValueError("angle kamera sama/duplikat")
            if left < previous_end:
                left = previous_end
            if right - left < 3.0:
                raise ValueError("rentang terlalu pendek setelah buffer transisi")
            remaining = max(0.0, float(target) - used)
            if remaining < 0.5:
                break
            right = min(right, left + remaining)
            if right - left < 0.5:
                continue
            timeline_service.add_segment(
                final_id, candidate_id=int(candidate["id"]), start=left, end=right,
                point_code=candidate.get("point_code"), direction=candidate.get("direction"),
            )
            used += right - left
            previous_end = right
            features = candidate.get("features") if isinstance(candidate.get("features"), dict) else {}
            flags = list(features.get("quality_flags") or []) + list(features.get("rejection_reasons") or [])
            if features.get("eligible") is False or (features.get("frame_quality_audit") or {}).get("auto_cut_passed") is False or flags:
                warnings.append({"candidate_id": candidate.get("id"), "quality_flags": flags,
                                 "eligible": features.get("eligible"),
                                 "frame_quality_audit": features.get("frame_quality_audit"),
                                 "included_by": "explicit_operator_direct_export"})
            included.append(int(candidate["id"]))
        except Exception as exc:
            warnings.append({"candidate_id": candidate.get("id"), "skipped": str(exc)[:240]})
    if not included:
        raise TrimmerExportError("Tidak ada kandidat yang lolos verifikasi area transportasi, audit frame, ketajaman/stabilitas, dan jarak potongan. Tidak ada fallback yang boleh memasukkan scene blur, patah, atau salah lokasi.")
    db.update("final_videos", final_id, {
        "warnings_json": ["Ekspor langsung fallback memakai kandidat yang tetap lolos seluruh gerbang kualitas dan verifikasi area; kandidat terlarang tidak disertakan."],
        "selection_report_json": {"selection_mode": "quality_verified_direct_export_fallback",
                                  "included_candidate_ids": included, "candidate_quality_warnings": warnings,
                                  "auto_editorial_gate_bypassed": False,
                                  "quality_area_and_source_spacing_validation": "passed"},
        "approved_duration_mismatch": 1,
        "updated_at": db.now_iso(),
    })
    return timeline_service.get_final(final_id), warnings


def request_export(video_id: int, target_duration: int | None = None, *, allow_quality_fallback: bool = False,
                   approve_duration_mismatch: bool = True) -> dict:
    """Create/refresh a Trimmer final and explicitly queue FFmpeg export.

    The operator's explicit export request acknowledges duration-over-target warnings.
    Technical validation, source interval validation, Multi-PC ownership, and post-render
    full-decode QA remain enforced by the existing export service.
    """
    video_id = int(video_id)
    video = db.get("source_videos", video_id)
    if not video:
        raise TrimmerExportError(f"Video sumber {video_id} tidak ditemukan.")
    latest_analysis = db.query_one(
        "SELECT id,status FROM analysis_jobs WHERE video_id=? ORDER BY COALESCE(finished_at,started_at) DESC,id DESC LIMIT 1",
        (video_id,),
    )
    if not latest_analysis or latest_analysis.get("status") != "done":
        return {"status": "waiting_for_analysis", "video_id": video_id,
                "message": "Analisis Trimmer belum selesai. Ekspor langsung akan tersedia setelah hasil analisis tersimpan.",
                "analysis_job_id": (latest_analysis or {}).get("id")}
    candidates = timeline_service.list_candidates(video_id, include_deleted=False)
    if not candidates:
        return {"status": "no_candidates", "video_id": video_id,
                "message": "Analisis selesai tetapi belum ada kandidat aktif. Tidak ada footage hasil yang dapat dirender."}

    batch = db.get("batch_jobs", video.get("batch_id")) if video.get("batch_id") else {}
    target = int(target_duration or (batch or {}).get("final_duration") or 15)
    target = max(15, min(60, int(round(target / 5) * 5)))
    existing_final = db.query_one(
        "SELECT id FROM final_videos WHERE source_video_id=? ORDER BY id DESC LIMIT 1", (video_id,)
    )
    if existing_final:
        # Never replace an operator-edited timeline as a side effect of downloading.
        final = timeline_service.get_final(int(existing_final["id"]))
        if not final.get("segments"):
            final = timeline_service.create_video_output(video_id, target=target, auto_select=True)
    else:
        final = timeline_service.create_video_output(video_id, target=target, auto_select=True)
    direct_fallback = False
    fallback_warnings = []
    if not final.get("segments") and allow_quality_fallback:
        final, fallback_warnings = _build_direct_review_timeline(video_id, final, candidates, target)
        direct_fallback = True
    if not final.get("segments"):
        return {"status": "no_valid_segments", "video_id": video_id,
                "final_video_id": int(final["id"]),
                "message": "Tidak ada timeline yang lolos seluruh quality gate dan verifikasi simpul transportasi. Tidak membuat fallback pemilihan operator untuk melewati gate. Kandidat blur, patah, duplikat angle, atau salah area dipertahankan hanya sebagai bahan review; tidak akan diekspor otomatis."}

    # The Trimmer's canonical filename is preferred. If event date/time metadata is
    # incomplete, use the established explicit-unknown naming tokens rather than
    # blocking the export or inventing an event timestamp.
    if not final.get("output_filename"):
        fallback = _fallback_filename(final, video)
        db.update("final_videos", int(final["id"]), {"custom_filename": fallback, "updated_at": db.now_iso()})
        final = timeline_service.get_final(int(final["id"]))

    # Only an explicit operator request can approve a duration-over-target warning.
    # Automatic per-video export must not silently turn that approval on.
    if (final.get("duration_status") or {}).get("state") == "over" and not final.get("approved_duration_mismatch"):
        if not approve_duration_mismatch:
            return {"status": "needs_duration_approval", "video_id": video_id,
                    "final_video_id": int(final["id"]),
                    "message": "Timeline terpilih melebihi durasi target. Periksa dan setujui durasinya di Review sebelum ekspor."}
        db.update("final_videos", int(final["id"]), {"approved_duration_mismatch": 1, "updated_at": db.now_iso()})
        final = timeline_service.get_final(int(final["id"]))

    job = _latest_job(int(final["id"]))
    if job and job.get("status") == "done" and job.get("output_path") and os.path.isfile(job["output_path"]):
        # If the operator changed the timeline after the previous export, queue a
        # fresh render rather than returning a stale MP4 as the current result.
        changed_after_export = False
        try:
            from datetime import datetime
            updated = datetime.fromisoformat(str(final.get("updated_at") or ""))
            exported = datetime.fromisoformat(str(job.get("finished_at") or job.get("created_at") or ""))
            changed_after_export = updated > exported
        except (TypeError, ValueError):
            changed_after_export = False
        if not changed_after_export:
            return {"video_id": video_id, **_job_state(final, job), "already_exported": True}
    if job and job.get("status") in {"queued", "running"}:
        return {"video_id": video_id, **_job_state(final, job), "already_scheduled": True}

    try:
        job = export_service.start_export(int(final["id"]), "final")
    except export_service.ExportError as exc:
        raise TrimmerExportError(str(exc)) from exc
    return {"video_id": video_id, **_job_state(final, job), "queued": True,
            "direct_review_fallback": direct_fallback,
            "quality_warning_count": len(fallback_warnings),
            "message": ("Auto-selection tidak menghasilkan timeline. Ekspor langsung hanya memakai kandidat yang lolos verifikasi area, audit frame, stabilitas, dan jarak sumber; kandidat gagal tetap tersedia untuk review." if direct_fallback else
                        "Ekspor langsung Trimmer masuk antrean FFmpeg. Jalur ini independen dari AI Editorial dan tetap menjalankan QA teknis.")}
