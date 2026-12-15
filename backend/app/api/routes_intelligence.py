"""Local Intelligent Monitoring Recognition + Traffic Queue Measurement API."""
from __future__ import annotations

from pathlib import Path
import json
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from typing import Literal

from ..database import db
from ..services import monitoring_intelligence, traffic_intelligence

def _local_only(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
        raise HTTPException(403, "Transport Intelligence hanya dapat digunakan dari komputer lokal.")


router = APIRouter(prefix="/api/intelligence", tags=["Transport Monitoring Intelligence"],
                   dependencies=[Depends(_local_only)])


def _video_source_record(video_id: int, catalog_type: str | None = None) -> dict | None:
    """Resolve an explicitly selected catalogue to avoid collisions between table IDs."""
    source = db.get("source_videos", video_id) if catalog_type in (None, "source_videos") else None
    if source:
        source["_catalog_type"] = "source_videos"
        if not isinstance(source.get("source_meta"), dict):
            try:
                raw = source.get("source_meta_json")
                source["source_meta"] = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                source["source_meta"] = {}
        return source
    media = db.get("media_library", video_id) if catalog_type in (None, "media_library") else None
    if not media:
        return None
    metadata = media.get("metadata") if isinstance(media.get("metadata"), dict) else None
    if metadata is None:
        try:
            raw_metadata = media.get("metadata_json") or "{}"
            metadata = json.loads(raw_metadata) if isinstance(raw_metadata, str) else dict(raw_metadata or {})
        except (TypeError, ValueError):
            metadata = {}
    return {
        "id": media.get("id"), "path": media.get("path"),
        "filename": media.get("filename"), "source_meta": metadata,
        "template_code": metadata.get("template_code"),
        "_catalog_type": "media_library",
    }


class MetadataNormalizeRequest(BaseModel):
    title: str = Field(default="", max_length=1000)
    description: str = Field(default="", max_length=10000)
    channel_title: str = Field(default="", max_length=300)
    node_keywords: list[str] = Field(default_factory=list, max_length=500)
    source_timezone: str | None = Field(default=None, pattern="^(WIB|WITA|WIT)$")


class MetadataCompareRequest(BaseModel):
    left: dict
    right: dict
    tolerance_minutes: int = Field(default=5, ge=0, le=60)

class EventDuplicateReviewRequest(BaseModel):
    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=1000)


class CalibrationRequest(BaseModel):
    node_key: str = Field(min_length=1, max_length=90)
    name: str = Field(default="", max_length=120)
    image_points: list[list[float]]
    world_points_m: list[list[float]]
    centerline_image_points: list[list[float]]
    lane_centerlines_image_points: list[list[list[float]]] = Field(default_factory=list)
    road_polygon_image: list[list[float]] = Field(default_factory=list)
    min_queue_vehicles: int = Field(default=3, ge=3, le=30)
    slow_speed_threshold_kmh: float = Field(default=5.0, ge=1, le=20)
    max_vehicle_gap_m: float = Field(default=28.0, ge=5, le=100)
    lane_buffer_m: float = Field(default=12.0, ge=2, le=30)
    counting_line_station_m: float | None = Field(default=None, ge=0, le=100000)
    direction_positive_label: str = Field(default="Menuju ekor centerline", max_length=80)
    direction_negative_label: str = Field(default="Menuju kepala centerline", max_length=80)
    queue_head_visible_confirmed: bool = False
    queue_tail_visible_confirmed: bool = False


@router.get("/health")
def get_intelligence_health():
    from ..services import ai_service
    status = ai_service.detector_health_snapshot()
    return {"module": "Transport Monitoring Intelligence",
            "api_ready": True, "detector_ready": bool(status.get("ready")),
            "fallback_ready": True, "fallback_mode": "motion_quality_only",
            "object_detection_available": bool(status.get("ready")),
            "message": (f"{status.get('model_name') or 'Detektor lokal'} aktif; deteksi objek tersedia." if status.get("ready") else
                        "API aktif. OpenCV fallback dapat menganalisis frame, gerak kamera dan kualitas visual; hitungan kendaraan menunggu model neural tervalidasi."),
            "detector": status}


@router.get("/ai-runtime")
def get_ai_runtime_status():
    from ..services import ai_service, video_temporal_suite, pretrained_visual_suite
    return {"detector": ai_service.detector_health_snapshot(),
            "fallback": {"available": True, "mode": "motion_quality_only",
                         "object_detection": False,
                         "note": "OpenCV temporal/motion/quality analysis remains available while RT-DETRv4-S and YOLOX-S fallback are unavailable."},
            "pretrained_visual": pretrained_visual_suite.suite_status(quick=True),
            "temporal_suite": video_temporal_suite.status(quick=True)}


@router.post("/ai-runtime/prepare")
def prepare_ai_runtime():
    from ..services.transport.detector_registry import bootstrap_primary
    return bootstrap_primary(force=True)


@router.post("/ai-runtime/prepare-yolox-evaluation")
def prepare_yolox_evaluation_runtime():
    return {"state": "removed_by_policy", "ready": False,
            "message": "YOLOX-Nano lama dinonaktifkan. RT-DETRv4-S Apache-2.0 menjadi model utama; YOLOX-S Apache-2.0 tetap fallback."}


class TrafficAnalyzeRequest(BaseModel):
    video_id: int = Field(ge=1)
    video_catalog: Literal["source_videos", "media_library"] = "source_videos"
    node_key: str = Field(min_length=1, max_length=90)
    scene_key: str = Field(default="scene_001", min_length=1, max_length=90)
    sample_fps: float = Field(default=5.0, ge=0.25, le=15.0)
    max_seconds: float = Field(default=0.0, ge=0, le=86400)


class RoadReferenceRequest(BaseModel):
    node_key: str = Field(min_length=1, max_length=90)
    scene_key: str = Field(default="scene_001", min_length=1, max_length=90)
    name: str = Field(default="", max_length=120)
    source_video_id: int | None = Field(default=None, ge=1)
    frame_size: dict = Field(default_factory=dict)
    road_polygon_image: list[list[float]] = Field(default_factory=list)
    detection_zone_polygon: list[list[float]] = Field(default_factory=list)
    lane_corridors: list[dict] = Field(default_factory=list)
    virtual_counting_line: list[list[float]] | None = None
    stop_line: list[list[float]] | None = None
    queue_corridors: list[list[list[float]]] = Field(default_factory=list)
    settings: dict = Field(default_factory=dict)


class DuplicateScanRequest(BaseModel):
    video_ids: list[int] = Field(min_length=1, max_length=10)
    library_limit: int = Field(default=100, ge=2, le=300)


class DuplicateQueueRequest(BaseModel):
    library_limit: int = Field(default=500, ge=1, le=500)


class MetadataQueueRequest(BaseModel):
    library_limit: int = Field(default=500, ge=1, le=500)


class OperatorFeedbackRequest(BaseModel):
    job_id: str = Field(min_length=1, max_length=40)
    verified_traffic_condition: str | None = Field(default=None, max_length=60)
    verified_weather_condition: str | None = Field(default=None, max_length=60)
    corrected_queue_length_m: float | None = Field(default=None, ge=0, le=100000)
    accepted_recommendations: bool | None = None
    note: str = Field(default="", max_length=2000)
    operator_label: str = Field(default="Operator", max_length=80)


@router.post("/metadata/normalize")
def normalize_metadata(body: MetadataNormalizeRequest):
    result = monitoring_intelligence.normalize_monitoring_title(
        body.title, node_keywords=body.node_keywords, source_timezone=body.source_timezone,
        description=body.description, channel_title=body.channel_title)
    return result


@router.post("/metadata/compare")
def compare_metadata(body: MetadataCompareRequest):
    return monitoring_intelligence.compare_event_metadata(body.left, body.right, body.tolerance_minutes)


@router.get("/transport/architecture")
def get_transport_architecture():
    from ..services.transport.pipeline import architecture_status
    from ..services import ai_service
    return architecture_status(ai_service.detector_health_snapshot())


@router.get("/road-references")
def list_road_references(node_key: str | None = None):
    from ..services.transport.road_reference import list_road_references as list_refs
    return {"items": list_refs(node_key)}


@router.post("/road-references")
def create_road_reference(body: RoadReferenceRequest):
    from ..services.transport.road_reference import save_road_reference
    try:
        return save_road_reference(body.model_dump())
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/road-references/{node_key}/{scene_key}")
def get_road_reference(node_key: str, scene_key: str = "scene_001"):
    from ..services.transport.road_reference import get_road_reference as get_ref
    try:
        result = get_ref(node_key, scene_key)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc
    if not result:
        raise HTTPException(404, "Road ROI/lane reference untuk scene tersebut belum dibuat.")
    return result


@router.delete("/road-references/{node_key}/{scene_key}")
def delete_road_reference(node_key: str, scene_key: str = "scene_001"):
    from ..services.transport.road_reference import delete_road_reference as delete_ref
    try:
        return {"deleted": delete_ref(node_key, scene_key), "node_key": node_key, "scene_key": scene_key}
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/calibrations")
def list_calibrations():
    return {"items": traffic_intelligence.list_calibrations()}


@router.post("/calibrations")
def save_calibration(body: CalibrationRequest):
    try:
        return traffic_intelligence.save_calibration(body.model_dump())
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/calibrations/{node_key}")
def get_calibration(node_key: str):
    try:
        result = traffic_intelligence.get_calibration(node_key)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not result:
        raise HTTPException(404, "Kalibrasi simpul/kamera belum ditemukan.")
    return result


@router.delete("/calibrations/{node_key}")
def delete_calibration(node_key: str):
    try:
        from ..services.traffic_intelligence import CALIBRATION_DIR, _safe_key
        target = CALIBRATION_DIR / f"{_safe_key(node_key)}.json"
        target.unlink(missing_ok=True)
        return {"deleted": True, "node_key": node_key}
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/videos")
def list_intelligence_videos(limit: int = 80, include_queue_status: bool = False,
                             sync_queues: bool = False):
    """Fast, read-only video catalogue; queue reconciliation is opt-in and worker-owned.

    The former GET handler enqueued two library-wide jobs and read per-video queue
    state for as many as 500 rows. That made opening the page a write-heavy task.
    """
    limit = max(1, min(150, int(limit)))
    if sync_queues:
        try:
            from ..services import duplicate_scan_queue, monitoring_recognition_queue
            duplicate_scan_queue.enqueue_library(library_limit=limit)
            monitoring_recognition_queue.enqueue_library(library_limit=limit)
        except Exception:
            pass  # catalogue remains readable when an optional queue store is unavailable
    rows = db.query(
        "SELECT id, filename, path, duration, width, height, uploaded_at, location_name, traffic_condition, event_date, event_time, source_meta_json "
        "FROM source_videos ORDER BY id DESC LIMIT ?", (limit,)
    )
    from ..services.node_naming import normalize_transport_node_name
    for row in rows:
        row["location_name"] = normalize_transport_node_name(row.get("location_name")) or None
        row["catalog_type"] = "source_videos"
    # Include Downloader files not yet imported into Trimmer. If a file exists
    # in both catalogues, prefer the richer Trimmer row and list it only once.
    try:
        # Let SQLite use the source_videos.path index instead of materializing
        # every historical path into Python on every page refresh.
        media_rows = db.query(
            "SELECT m.id, m.filename, m.path, m.size_bytes, m.metadata_json, m.created_at "
            "FROM media_library AS m WHERE m.status='available' "
            "AND NOT EXISTS (SELECT 1 FROM source_videos AS s WHERE s.path = m.path) "
            "ORDER BY m.id DESC LIMIT ?", (limit,)
        )
        known_paths = {
            str(Path(str(row.get("path") or "")).expanduser().resolve())
            for row in rows if row.get("path")
        }
        for media in media_rows:
            media_path = (str(Path(str(media.get("path") or "")).expanduser().resolve())
                          if media.get("path") else "")
            if not media_path or media_path in known_paths:
                continue
            meta = media.get("metadata") if isinstance(media.get("metadata"), dict) else {}
            recognition = meta.get("monitoring_recognition") if isinstance(meta.get("monitoring_recognition"), dict) else {}
            rows.append({
                "id": int(media["id"]), "filename": media.get("filename"),
                "duration": meta.get("duration"), "width": meta.get("width"),
                "height": meta.get("height"), "uploaded_at": media.get("created_at"),
                "location_name": normalize_transport_node_name(meta.get("location") or meta.get("location_name") or meta.get("location_label")) or None,
                "traffic_condition": meta.get("traffic_condition"),
                "event_date": meta.get("event_date") or meta.get("date"),
                "event_time": meta.get("event_time") or meta.get("time"),
                "monitoring_recognition": recognition, "catalog_type": "media_library",
                "source_meta": meta, "path": media.get("path"),
            })
            known_paths.add(media_path)
    except Exception:
        # Preserve Trimmer results during a database migration or a missing table.
        pass
    rows = sorted(rows, key=lambda row: str(row.get("uploaded_at") or ""), reverse=True)[:limit]
    for row in rows:
        try:
            # db.query() decodes *_json columns and exposes source_meta, not
            # source_meta_json. Support both shapes for compatibility.
            source_meta = row.get("source_meta") or row.get("source_meta_json") or {}
            if isinstance(source_meta, str):
                source_meta = json.loads(source_meta or "{}")
            if not isinstance(source_meta, dict):
                source_meta = {}
        except (TypeError, ValueError):
            source_meta = {}
        zone = (source_meta.get("timezone") or source_meta.get("recorded_timezone")
                or source_meta.get("source_timezone") or source_meta.get("event_timezone"))
        # When a video originated in Downloader, reuse its canonical recognition
        # record and provenance. Otherwise derive metadata from editable Trimmer fields.
        recognition = source_meta.get("monitoring_recognition")
        if not isinstance(recognition, dict) or not recognition.get("canonical_title"):
            original_title = (source_meta.get("original_youtube_title") or source_meta.get("title")
                              or source_meta.get("url_title") or "")
            clock = row.get("event_time") or ""
            if clock and zone:
                clock = f"{clock} {zone}"
            assembled = f"{row.get('location_name') or ''} | {clock} | {row.get('event_date') or ''} | {row.get('traffic_condition') or ''}"
            recognition = monitoring_intelligence.normalize_monitoring_title(
                original_title or assembled,
                node_keywords=list(source_meta.get("node_keywords") or []),
                source_timezone=zone if zone in {"WIB", "WITA", "WIT"} else None,
                description=str(source_meta.get("description") or ""),
                channel_title=str(source_meta.get("channel_title") or source_meta.get("uploader") or ""))
        row["monitoring_recognition"] = recognition
        if include_queue_status and row.get("catalog_type", "source_videos") == "source_videos":
            try:
                from ..services import monitoring_recognition_queue
                row["monitoring_recognition_queue"] = monitoring_recognition_queue.get_video_status(int(row["id"]))
            except Exception:
                row["monitoring_recognition_queue"] = None
        else:
            row["monitoring_recognition_queue"] = None
        row["source_title_raw"] = (source_meta.get("original_youtube_title")
                                   or source_meta.get("youtube_title")
                                   or source_meta.get("title")
                                   or source_meta.get("url_title") or "")
        row["source_title_source"] = ("youtube_metadata" if row["source_title_raw"] else
                                      source_meta.get("monitoring_recognition_source_title_source", "unavailable"))
        row["source_channel_title"] = (source_meta.get("channel_title")
                                       or source_meta.get("uploader") or "")
        row["source_description"] = str(source_meta.get("description") or "")
        row["source_timezone"] = zone or ""
        row["source_url"] = str(source_meta.get("source_url") or source_meta.get("url_original")
                                or source_meta.get("watch_url") or "")
        row["canonical_title"] = (source_meta.get("canonical_title")
                                   or recognition.get("canonical_title"))
        row["canonical_title_complete"] = bool(source_meta.get(
            "canonical_title_complete", recognition.get("canonical_title_complete", False)))
        row["recognition_status"] = (source_meta.get("recognition_status")
                                     or recognition.get("recognition_status"))
        row["metadata_completeness_score"] = recognition.get("completeness_score", 0)
        row["event_key"] = recognition.get("event_key")
        row["event_timezone"] = zone or recognition.get("timezone")
        row["event_date_source"] = source_meta.get("event_date_source")
        row.pop("source_meta_json", None)
        row.pop("source_meta", None)
        row.pop("path", None)
    return {"items": rows, "count": len(rows), "limit": limit}


@router.get("/videos/{video_id}/frame")
def get_intelligence_video_frame(video_id: int, time_s: float = 0.0,
                                 video_catalog: Literal["source_videos", "media_library"] = "source_videos"):
    """Return a sampled JPEG from the selected local video catalogue."""
    source = _video_source_record(video_id, video_catalog)
    if not source:
        raise HTTPException(404, "Video tidak ditemukan pada pustaka Trimmer maupun Downloader.")
    path = Path(str(source.get("path") or "")).expanduser().resolve()
    if not path.is_file():
        raise HTTPException(404, "File video sumber tidak ditemukan pada path terdaftar.")
    try:
        import cv2
        cap = cv2.VideoCapture(str(path))
        try:
            if not cap.isOpened():
                raise HTTPException(422, "Video tidak dapat dibaca oleh OpenCV.")
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            duration = total_frames / fps if fps > 0 else 0.0
            seconds = max(0.0, min(float(time_s), max(0.0, duration - 0.05)))
            if fps > 0:
                cap.set(cv2.CAP_PROP_POS_MSEC, seconds * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                raise HTTPException(422, "Frame pada waktu tersebut tidak dapat diekstrak.")
            encoded_ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
            if not encoded_ok:
                raise HTTPException(500, "Frame gagal dienkode menjadi JPEG.")
            return Response(content=encoded.tobytes(), media_type="image/jpeg",
                            headers={"Cache-Control": "no-store", "X-Video-Id": str(video_id),
                                     "X-Frame-Time": f"{seconds:.3f}"})
        finally:
            cap.release()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f"Gagal mengambil frame video: {str(exc)[:200]}") from exc


@router.post("/traffic/analyze")
def submit_traffic_analysis(body: TrafficAnalyzeRequest):
    source = _video_source_record(body.video_id, body.video_catalog)
    if not source:
        raise HTTPException(404, "Video tidak ditemukan pada pustaka Trimmer maupun Downloader.")
    path = Path(str(source.get("path") or "")).expanduser().resolve()
    if not path.is_file():
        raise HTTPException(404, "File video sumber tidak ditemukan pada path terdaftar.")
    calibration = traffic_intelligence.get_calibration(body.node_key)
    from ..services.transport.road_reference import get_road_reference
    try:
        road_reference = get_road_reference(body.node_key, body.scene_key)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc

    def detector_factory():
        from ..services import hardware_service
        from ..services.transport.detector_registry import load_shared_detector
        hw = hardware_service.detect()
        source_meta = source.get("source_meta") or {}
        if not isinstance(source_meta, dict):
            source_meta = {}
        template_code = str(source.get("template_code") or source_meta.get("template_code") or "")
        return load_shared_detector(
            use_cuda=hw.get("mode") == "cuda", video_path=None,
            template_code=template_code, wait_timeout=0,
        )

    job = traffic_intelligence.submit_job(
        path, detector_factory, calibration=calibration, road_reference=road_reference,
        sample_fps=body.sample_fps, max_seconds=body.max_seconds,
        video_id=body.video_id, node_key=body.node_key, scene_key=body.scene_key)
    return {**job, "video_id": body.video_id, "video_catalog": source.get("_catalog_type"),
            "node_key": body.node_key,
            "scene_key": body.scene_key,
            "calibration_available": bool(calibration),
            "road_reference_available": bool(road_reference),
            "measurement_mode": "calibrated_metric_plus_visual" if calibration else "image_space_visual_only",
            "analysis_engine": ("shared_ai_analysis_evidence_reuse" if job.get("reused_shared_evidence")
                                else "shared_detector_visual_transport_pipeline"),
            "reused_shared_evidence": bool(job.get("reused_shared_evidence")),
            "model_readiness_gate": True,
            "full_duration_scan": body.max_seconds <= 0,
            "sample_fps": body.sample_fps,
            "metric_policy": "km/h, meter and vehicles/km/lane are withheld unless scene calibration passes validation."}



@router.get("/traffic/autonomous/{job_id}/{kind}")
def autonomous_transport_export(job_id: str, kind: Literal["json", "csv", "xlsx"]):
    import re
    if not re.fullmatch(r"auto_[0-9a-f]{32}", job_id):
        raise HTTPException(404, "Invalid publication ID")
    base = traffic_intelligence.REPORT_DIR
    name = f"{job_id}.json" if kind == "json" else f"{job_id}_report.{kind}"
    target = base / name
    if not (base / f"{job_id}.published").is_file() or not target.is_file():
        raise HTTPException(404, "Publikasi belum selesai")
    return FileResponse(str(target), filename=name)


@router.get("/traffic/reports")
def list_traffic_reports(node_key: str | None = None, limit: int = 100):
    return {"items": traffic_intelligence.list_reports(node_key, limit)}


@router.get("/traffic/sessions")
def list_traffic_sessions(node_key: str | None = None, scene_key: str | None = None, limit: int = 100):
    limit = max(1, min(500, int(limit)))
    sql = "SELECT * FROM traffic_sessions"
    params = []
    clauses = []
    if node_key:
        clauses.append("node_key = ?")
        params.append(node_key)
    if scene_key:
        clauses.append("scene_key = ?")
        params.append(scene_key)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    try:
        return {"items": db.query(sql, params)}
    except Exception:
        return {"items": []}


@router.get("/traffic/sessions/{job_id}/windows")
def get_traffic_windows(job_id: str, limit: int = 2000):
    return {"items": db.query("SELECT * FROM traffic_metric_windows WHERE job_id = ? ORDER BY media_time_s LIMIT ?",
                               (job_id, max(1, min(10000, int(limit)))))}


@router.get("/traffic/sessions/{job_id}/events")
def get_traffic_events(job_id: str):
    return {"items": db.query("SELECT * FROM traffic_events WHERE job_id = ? ORDER BY start_s", (job_id,))}


def _report_with_snapshot_urls(job_id: str, report: dict) -> dict:
    result = dict(report)
    result["snapshots"] = [
        {**item, "url": f"/api/intelligence/traffic/jobs/{job_id}/snapshots/{item.get('filename')}"}
        for item in (report.get("snapshots") or []) if isinstance(item, dict)
    ]
    return result


@router.get("/traffic/jobs/{job_id}/status")
def get_traffic_job_status(job_id: str):
    result = traffic_intelligence.get_job_status(job_id)
    if not result:
        raise HTTPException(404, "Pekerjaan analisis lalu lintas tidak ditemukan atau belum tersedia.")
    return result


@router.get("/traffic/jobs/{job_id}/report")
def get_traffic_job_report(job_id: str):
    report = traffic_intelligence.get_job_report(job_id)
    if not report:
        raise HTTPException(404, "Laporan analisis belum selesai atau tidak ditemukan.")
    return _report_with_snapshot_urls(job_id, report)


@router.get("/traffic/jobs/{job_id}")
def get_traffic_job(job_id: str):
    if job_id.startswith("aiq_"):
        from ..services import ai_analysis_queue
        key = job_id[4:]
        state_item = next((row for row in ai_analysis_queue.queue_status(limit=1000)["items"]
                           if row.get("key") == key), None)
        if not state_item:
            raise HTTPException(404, "Pekerjaan analisis bersama tidak ditemukan.")
        report = ai_analysis_queue.get_report(key) if state_item.get("status") == "completed" else None
        return {"job_id": job_id, "status": state_item.get("status"), "report": report,
                "last_error": state_item.get("last_error"), "updated_at": state_item.get("updated_at"),
                "analysis_engine": "shared_persistent_ai_queue"}
    result = traffic_intelligence.get_job(job_id)
    if not result:
        raise HTTPException(404, "Pekerjaan analisis lalu lintas tidak ditemukan atau belum tersedia.")
    report = result.get("report") or {}
    if report:
        result["report"] = _report_with_snapshot_urls(job_id, report)
    return result


@router.get("/traffic/jobs/{job_id}/snapshots/{filename}")
def get_traffic_snapshot(job_id: str, filename: str):
    target = traffic_intelligence.snapshot_path(job_id, filename)
    if not target:
        raise HTTPException(404, "Bukti frame tidak ditemukan.")
    return FileResponse(str(target), media_type="image/jpeg", filename=target.name, headers={"Cache-Control": "private, max-age=86400"})


@router.get("/metadata/queue")
def get_monitoring_metadata_queue(limit: int = 200):
    from ..services import monitoring_recognition_queue
    return monitoring_recognition_queue.queue_status(limit)


@router.post("/metadata/queue")
def enqueue_monitoring_metadata_library(body: MetadataQueueRequest):
    from ..services import monitoring_recognition_queue
    summary = monitoring_recognition_queue.enqueue_library(library_limit=body.library_limit)
    return {"summary": summary, **monitoring_recognition_queue.queue_status()}


@router.post("/metadata/retry/{video_id}")
def retry_monitoring_metadata_video(video_id: int):
    from ..services import monitoring_recognition_queue
    try:
        item = monitoring_recognition_queue.retry_video(video_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"item": item, **monitoring_recognition_queue.queue_status()}


@router.post("/metadata/retry-failed")
def retry_failed_monitoring_metadata():
    from ..services import monitoring_recognition_queue
    result = monitoring_recognition_queue.retry_failed()
    return {**result, **monitoring_recognition_queue.queue_status()}


@router.get("/duplicates/strategy-review")
def get_strategy_duplicate_reviews(limit: int = 200):
    from ..services import strategy_postgres
    return strategy_postgres.list_duplicate_reviews(limit)


@router.post("/duplicates/strategy-review/{review_id}")
def decide_strategy_duplicate_review(review_id: int, body: EventDuplicateReviewRequest):
    from ..services import strategy_postgres
    try:
        return strategy_postgres.decide_duplicate_review(review_id, body.decision, body.note)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/duplicates/preanalysis-review")
def get_preanalysis_duplicate_reviews(limit: int = 200):
    from ..services import preanalysis_duplicate_gate
    return preanalysis_duplicate_gate.list_reviews(limit)


@router.post("/duplicates/preanalysis-review/{review_id}")
def decide_preanalysis_duplicate_review(review_id: int, body: EventDuplicateReviewRequest):
    from ..services import preanalysis_duplicate_gate
    try:
        return preanalysis_duplicate_gate.decide(review_id, body.decision, body.note)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/duplicates/queue")
def get_duplicate_queue(limit: int = 200):
    from ..services import duplicate_scan_queue
    return duplicate_scan_queue.queue_status(limit)


@router.post("/duplicates/queue")
def enqueue_duplicate_library(body: DuplicateQueueRequest):
    from ..services import duplicate_scan_queue
    summary = duplicate_scan_queue.enqueue_library(library_limit=body.library_limit)
    return {"summary": summary, **duplicate_scan_queue.queue_status()}


@router.get("/duplicates/reports")
def list_duplicate_reports(limit: int = 200):
    from ..services import duplicate_scan_queue
    return duplicate_scan_queue.list_reports(limit)


@router.get("/duplicates/reports/{video_id}")
def get_duplicate_report(video_id: int):
    from ..services import duplicate_scan_queue
    report = duplicate_scan_queue.get_report(video_id)
    if not report:
        status = duplicate_scan_queue.get_video_status(video_id)
        if not status:
            raise HTTPException(404, "Video belum masuk antrean fingerprint.")
        return {"video_id": video_id, "status": status.get("status"), "queue_item": status, "candidates": []}
    return report


@router.post("/duplicates/retry/{video_id}")
def retry_duplicate_video(video_id: int):
    from ..services import duplicate_scan_queue
    try:
        item = duplicate_scan_queue.retry_video(video_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"item": item, **duplicate_scan_queue.queue_status()}


@router.post("/duplicates/retry-failed")
def retry_failed_duplicate_scans():
    from ..services import duplicate_scan_queue
    result = duplicate_scan_queue.retry_failed()
    return {**result, **duplicate_scan_queue.queue_status()}


@router.post("/duplicates/fingerprint-scan")
def scan_visual_duplicates(body: DuplicateScanRequest):
    """Compatibility endpoint: enqueue selected videos instead of blocking an API request."""
    from ..services import duplicate_scan_queue
    try:
        summary = duplicate_scan_queue.enqueue_library(
            library_limit=body.library_limit, video_ids=list(dict.fromkeys(body.video_ids)))
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"summary": summary, **duplicate_scan_queue.queue_status(),
            "method": "offline_multi_frame_perceptual_hash_queue",
            "note": "Metadata dan identitas sumber diperiksa sebelum SHA-256 seluruh file serta fingerprint visual. Duplikat kuat dikonfirmasi dan memilih unggahan terbaru; kemiripan yang belum meyakinkan tetap perlu review. Tidak ada file yang dihapus."}


@router.post("/traffic/jobs/{job_id}/feedback")
def save_traffic_feedback(job_id: str, body: OperatorFeedbackRequest):
    if body.job_id != job_id:
        raise HTTPException(400, "job_id pada path dan body harus sama.")
    if not traffic_intelligence.get_job(job_id):
        raise HTTPException(404, "Pekerjaan analisis tidak ditemukan.")
    base = traffic_intelligence.BASE_DIR
    base.mkdir(parents=True, exist_ok=True)
    target = base / "operator_feedback.jsonl"
    row = {**body.model_dump(), "created_at": datetime.now().isoformat(timespec="seconds"),
           "source": "operator_review_not_ground_truth_until_verified"}
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {"saved": True, "record": row}


@router.get("/traffic/jobs/{job_id}/export.xlsx")
def export_traffic_report(job_id: str):
    if job_id.startswith("auto_"):
        return autonomous_transport_export(job_id, "xlsx")
    job = traffic_intelligence.get_job(job_id)
    if not job or not job.get("report"):
        raise HTTPException(404, "Laporan analisis belum selesai atau tidak ditemukan.")
    report = job["report"]
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
        out_dir = traffic_intelligence.REPORT_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / f"{job_id}_report.xlsx"
        wb = Workbook()
        ws = wb.active; ws.title = "Ringkasan"
        rows = [
            ("Item", "Nilai"), ("Video", report.get("video")), ("Video ID", report.get("video_id")),
            ("Simpul/Kamera", report.get("node_key")), ("Jumlah kendaraan unik", report.get("vehicle_count_unique")),
            ("Panjang antrean maksimum (m)", (report.get("queue_measurement") or {}).get("queue_length_max_m")),
            ("Rentang antrean terlihat maksimum (m)", (report.get("queue_measurement") or {}).get("visible_queue_span_max_m")),
            ("Panjang antrean penuh tersedia", (report.get("queue_measurement") or {}).get("full_queue_length_available")),
            ("Confidence pengukuran antrean (%)", (report.get("queue_measurement") or {}).get("confidence_index")),
            ("Panjang antrean median (m)", (report.get("queue_measurement") or {}).get("queue_length_median_m")),
            ("Kecepatan median (km/jam)", report.get("median_speed_kmh")),
            ("Saran kondisi lalu lintas", report.get("traffic_condition_suggestion")),
            ("Confidence index (%)", report.get("confidence_index")),
            ("Confidence type", report.get("confidence_type")),
            ("Arah positif (jumlah track)", (report.get("vehicle_directions") or {}).get("positive")),
            ("Arah negatif (jumlah track)", (report.get("vehicle_directions") or {}).get("negative")),
            ("Arus kendaraan (kendaraan/menit)", (report.get("flow_measurement") or {}).get("vehicles_per_minute")),
            ("Jumlah pelintasan garis hitung", (report.get("flow_measurement") or {}).get("crossings")),
            ("Okupansi bbox area jalan (%)", report.get("vehicle_bbox_occupancy_mean_pct")),
            ("Cuaca visual", (report.get("weather_visual_assessment") or {}).get("weather_condition")),
            ("Catatan cuaca", (report.get("weather_visual_assessment") or {}).get("qualification")),
        ]
        for row in rows: ws.append(row)
        ws2 = wb.create_sheet("Timeline")
        ws2.append(["Waktu (detik)", "Deteksi", "Okupansi bbox (%)", "Panjang penuh antrean (m)", "Rentang antrean terlihat (m)", "Kendaraan antre", "Kecepatan antrean (km/jam)", "Gerak kamera (px)"])
        for item in report.get("timeline") or []:
            q = item.get("queue") or {}
            ws2.append([item.get("time_s"), item.get("detections"), item.get("vehicle_bbox_occupancy_pct"),
                        q.get("queue_length_m"), q.get("visible_queue_span_m"), q.get("vehicle_count"),
                        q.get("mean_speed_kmh"), item.get("camera_motion_median_px")])
        ws3 = wb.create_sheet("Bukti & Rekomendasi")
        ws3.append(["Kategori", "Detail"])
        ws4 = wb.create_sheet("Kendaraan & Arus")
        ws4.append(["Kategori kendaraan", "Jumlah track unik"])
        for label, count in (report.get("vehicle_counts_by_class") or {}).items():
            ws4.append([label, count])
        ws4.append(["Arah positif", (report.get("vehicle_directions") or {}).get("positive")])
        ws4.append(["Arah negatif", (report.get("vehicle_directions") or {}).get("negative")])
        ws4.append(["Arah positif label", (report.get("vehicle_directions") or {}).get("positive_label")])
        ws4.append(["Arah negatif label", (report.get("vehicle_directions") or {}).get("negative_label")])
        ws4.append(["Arus kendaraan/menit", (report.get("flow_measurement") or {}).get("vehicles_per_minute")])
        ws4.append(["Crossing line", (report.get("flow_measurement") or {}).get("crossings")])
        for crossing in (report.get("flow_measurement") or {}).get("crossing_events") or []:
            ws4.append(["Crossing event", json.dumps(crossing, ensure_ascii=False)])
        for item in report.get("recommendations") or []:
            ws3.append([item.get("priority"), item.get("action") + " | " + str(item.get("basis"))])
        for item in report.get("anomalies") or []:
            ws3.append([item.get("type"), json.dumps(item, ensure_ascii=False)])
        for sheet in wb.worksheets:
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
            for cell in sheet[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="17365D")
                cell.alignment = Alignment(wrap_text=True)
            for col in sheet.columns:
                width = min(58, max(14, max((len(str(c.value or "")) for c in col), default=10) + 2))
                sheet.column_dimensions[get_column_letter(col[0].column)].width = width
        wb.save(target)
        return FileResponse(str(target), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            filename=target.name)
    except Exception as exc:
        raise HTTPException(500, f"Ekspor laporan Excel gagal: {str(exc)[:240]}") from exc
