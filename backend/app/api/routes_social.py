from __future__ import annotations

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field

from .routes_multipc import local_only
from ..services import telegram_file_delivery

router = APIRouter(prefix="/api/v2/social/telegram", tags=["Telegram File Delivery"])

class TelegramSendRequest(BaseModel):
    file_path: str = Field(min_length=1, max_length=3000)
    confirm_send: bool = False

@router.get("/status", dependencies=[Depends(local_only)])
def status():
    return telegram_file_delivery.status()

@router.get("/files", dependencies=[Depends(local_only)])
def files(limit: int = 50):
    return {"files": telegram_file_delivery.list_files(limit)}

@router.get("/jobs", dependencies=[Depends(local_only)])
def jobs(limit: int = 30):
    return {"jobs": telegram_file_delivery.list_jobs(limit)}

@router.post("/send", dependencies=[Depends(local_only)])
def send(payload: TelegramSendRequest):
    try:
        return telegram_file_delivery.send_file_to_group(payload.file_path, confirm_send=payload.confirm_send)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
