"""Local-only handoff queue between Python automation and the Premiere UXP panel."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..core.config import paths

router = APIRouter(prefix="/api/adobe", tags=["Adobe Premiere Bridge"])
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")


def dirs() -> dict[str, Path]:
    root = paths.data / "adobe" / "handoff"
    result = {name: root / name for name in ("queue", "processing", "done", "failed")}
    for folder in result.values():
        folder.mkdir(parents=True, exist_ok=True)
    return result


def _safe_id(job_id: str) -> str:
    if not ID_RE.fullmatch(job_id):
        raise HTTPException(400, "Job ID tidak valid")
    return job_id


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class JobStatusUpdate(BaseModel):
    status: str = Field(pattern="^(claimed|opened|imported|rendering|export_submitted|done|failed|cancelled)$")
    message: str | None = None
    error: str | None = None
    output_path: str | None = None


@router.get("/health")
def adobe_health():
    d = dirs()
    heartbeat = _read(d["processing"] / "plugin-heartbeat.json")
    seen = heartbeat.get("seen_at")
    online = False
    if seen:
        try:
            online = (datetime.now() - datetime.fromisoformat(seen)) <= timedelta(seconds=35)
        except (TypeError, ValueError):
            online = False
    return {"status": "ok", "queue": len(list(d["queue"].glob("*.json"))),
            "processing": len([p for p in d["processing"].glob("*.json") if p.name != "plugin-heartbeat.json"]),
            "premiere_plugin_online": online, "plugin_last_seen": seen}


@router.post("/heartbeat")
def plugin_heartbeat():
    d = dirs()
    payload = {"seen_at": datetime.now().isoformat(timespec="seconds"), "source": "premiere-uxp"}
    _write_atomic(d["processing"] / "plugin-heartbeat.json", payload)
    return {"ok": True, "seen_at": payload["seen_at"]}


@router.get("/next")
def next_job():
    """Claim one queued job atomically; intended for the local Premiere UXP panel."""
    d = dirs()
    for queued in sorted(d["queue"].glob("*.json"), key=lambda p: p.stat().st_mtime):
        target = d["processing"] / queued.name
        try:
            os.replace(queued, target)
        except OSError:
            continue
        job = _read(target)
        if not job:
            target.unlink(missing_ok=True)
            continue
        job["status"] = "claimed"
        job["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _write_atomic(target, job)
        return {"job": job}
    return {"job": None}


@router.post("/jobs/{job_id}/status")
def update_job_status(job_id: str, body: JobStatusUpdate):
    job_id = _safe_id(job_id)
    d = dirs()
    path = d["processing"] / f"{job_id}.json"
    if not path.exists():
        # An explicit failure may be posted before the claim file has been noticed on disk.
        for folder in (d["done"], d["failed"]):
            existing = folder / path.name
            if existing.exists():
                path = existing
                break
    if not path.exists():
        raise HTTPException(404, "Job Premiere tidak ditemukan")
    job = _read(path)
    # Terminal state is immutable; late callbacks cannot overwrite a finished result.
    if job.get("status") in {"done", "failed", "cancelled"}:
        return job
    job.update({"status": body.status, "updated_at": datetime.now().isoformat(timespec="seconds")})
    if body.message:
        job["message"] = body.message[:1000]
    if body.error:
        job["error"] = body.error[:3000]
    if body.output_path:
        job["output_path"] = body.output_path
    destination = d["done"] if body.status == "done" else d["failed"] if body.status in {"failed", "cancelled"} else d["processing"]
    new_path = destination / path.name
    _write_atomic(path, job)
    if destination != path.parent:
        os.replace(path, new_path)
    return job


@router.get("/jobs/{job_id}")
def get_job_status(job_id: str):
    job_id = _safe_id(job_id)
    d = dirs()
    for folder in (d["processing"], d["done"], d["failed"], d["queue"]):
        path = folder / f"{job_id}.json"
        if path.exists():
            return _read(path)
    raise HTTPException(404, "Job Premiere tidak ditemukan")
