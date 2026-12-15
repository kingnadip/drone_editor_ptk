"""API preview dan pemilihan enhancement video yang non-destruktif."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ..services import enhancement_service
from ..services.timeline_service import NotFound, ValidationError
from .media import stream_file

router = APIRouter(prefix="/api/enhancement", tags=["enhancement"])


class SelectionBody(BaseModel):
    preview_id: str
    use_enhanced: bool


@router.post("/videos/{video_id}/preview")
def create_preview(video_id: int):
    try:
        return enhancement_service.create_preview(video_id)
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValidationError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/previews/{preview_id}/{kind}")
def stream_preview(preview_id: str, kind: str, request: Request):
    try:
        path = enhancement_service.preview_path(preview_id, kind)
        return stream_file(path, request)
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/videos/{video_id}/selection")
def select_preview(video_id: int, body: SelectionBody):
    try:
        return enhancement_service.select_preview(video_id, body.preview_id, body.use_enhanced)
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(400, str(exc)) from exc
