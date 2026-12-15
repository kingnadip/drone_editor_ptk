"""AI Cinematic Editor API backed by shared Trimmer / Transport AI evidence."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pathlib import Path
from ..core.config import paths
from pydantic import BaseModel, Field

from ..services import editorial_pipeline as EP

router = APIRouter(prefix="/api/editorial", tags=["ai-cinematic-editor"])


class TemplateBody(BaseModel):
    id: str | None = None
    name: str
    normalized_polygon: list[list[float]] | None = None
    target_priority: int = 1
    minimum_coverage: float | None = None
    minimum_visibility: float | None = None
    preferred_aspect_ratio: str | None = None
    framing_preference: str | None = None
    maximum_crop: float | None = None
    matching_confidence: float | None = None
    reference_frame: dict | None = None
    reference_image: str | None = None
    class_name: str | None = None
    natural_language_prompt: str | None = None
    detection_confidence: float | None = None
    visibility_threshold: float | None = None
    expected_scale: str | None = None
    reference_crop: str | None = None


class PlanBody(BaseModel):
    video_id: int
    preset: str = "monitoring_professional"
    output_duration: float | None = Field(default=None, ge=4, le=600)
    aspect: str | None = None
    area_template_id: str | None = None
    object_template_id: str | None = None
    minimum_visibility: float | None = Field(default=None, ge=0, le=1)
    maximum_obstruction: float = Field(default=0.65, ge=0, le=1)


class QualityBody(BaseModel):
    output_path: str


class PlanSelectionBody(BaseModel):
    candidate_ids: list[int] = Field(default_factory=list)


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'")) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/presets")
def presets():
    return {"presets": EP.PRESETS, "weights": EP.WEIGHTS, "evidence_version": EP.EVIDENCE_VERSION}


@router.get("/videos")
def videos(limit: int = 500):
    return {"items": EP.list_videos(limit)}


@router.get("/videos/{video_id}/evidence")
def evidence(video_id: int):
    return _run(EP.get_evidence, video_id)


@router.get("/videos/{video_id}/auto-status")
def automatic_status(video_id: int):
    return _run(EP.get_auto_status, video_id)


@router.post("/videos/{video_id}/retry-selection")
def retry_automatic_selection(video_id: int):
    """Explicitly rebuild AI Editorial from operator-approved Trimmer candidates."""
    return _run(EP.rebuild_auto_plan_after_operator_review, video_id)


@router.post("/videos/{video_id}/trimmer-export")
def direct_trimmer_export(video_id: int):
    """Explicitly export the normal Trimmer timeline without waiting for AI Editorial."""
    from ..services import trimmer_export
    try:
        return trimmer_export.request_export(video_id, allow_quality_fallback=False)
    except trimmer_export.TrimmerExportError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/videos/{video_id}/trimmer-export-status")
def direct_trimmer_export_status(video_id: int):
    from ..services import trimmer_export
    try:
        return trimmer_export.export_status(video_id)
    except trimmer_export.TrimmerExportError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/templates")
def templates():
    return EP.list_templates()


@router.post("/templates/{kind}")
def save_template(kind: str, body: TemplateBody):
    return _run(EP.save_template, kind, body.model_dump(exclude_none=True))


@router.delete("/templates/{kind}/{template_id}")
def remove_template(kind: str, template_id: str):
    return {"removed": _run(EP.delete_template, kind, template_id)}


@router.get("/plans")
def plans():
    return {"items": EP.list_plans()}


@router.post("/plans")
def create_plan(body: PlanBody):
    return _run(EP.create_plan, **body.model_dump())


@router.get("/plans/{plan_id}")
def plan(plan_id: str):
    return _run(EP.get_plan, plan_id)


@router.get("/plans/{plan_id}/download")
def automatic_render_download(plan_id: str):
    plan_data = _run(EP.get_plan, plan_id)
    output = Path(str(plan_data.get("auto_render_output_path") or "")).expanduser().resolve()
    if not output.is_file() or not output.is_relative_to(paths.exports.resolve()):
        raise HTTPException(404, "Hasil render otomatis belum tersedia.")
    return FileResponse(output, media_type="video/mp4", filename=output.name)


@router.post("/plans/{plan_id}/selection")
def plan_selection(plan_id: str, body: PlanSelectionBody):
    return _run(EP.update_plan_selection, plan_id, body.candidate_ids)


@router.post("/plans/{plan_id}/compiler-project")
def compiler_project(plan_id: str):
    return _run(EP.create_compiler_project, plan_id)


@router.get("/plans/{plan_id}/otio")
def export_otio(plan_id: str):
    path = _run(EP.export_otio, plan_id)
    return FileResponse(path, media_type="application/vnd.otio+json", filename=f"{plan_id}.otio")


@router.post("/plans/{plan_id}/quality-check")
def quality_check(plan_id: str, body: QualityBody):
    return _run(EP.run_quality_check, plan_id, body.output_path)
