from __future__ import annotations
from pathlib import Path
import ipaddress
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from ..services import ai_analysis_queue

def _local_only(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host == "testclient" or host == "localhost":
        return
    try:
        address = ipaddress.ip_address(host)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if address.is_loopback:
            return
    except ValueError:
        pass
    raise HTTPException(403, "AI Analysis hanya dapat digunakan dari komputer lokal.")

router = APIRouter(prefix="/api/analysis", tags=["AI Analysis"], dependencies=[Depends(_local_only)])

@router.get("/health")
def get_health():
    from ..services import ai_service
    queue = ai_analysis_queue.queue_health_status()
    return {"module": "AI Analysis",
            "worker": {"running": queue.get("worker_running", False),
                       "worker_count": queue.get("worker_count", 0),
                       "active_jobs": queue.get("active_jobs", 0),
                       "counts": {}, "updated_at": queue.get("updated_at")},
            "detector": ai_service.detector_health_snapshot(),
            "opencv_fallback": {"available": True, "mode": "motion_quality_only",
                                "object_detection": False, "note": "Frame, temporal, camera-motion and quality analysis can run without NanoDet; object counts remain withheld."}}

@router.post("/worker/start")
def start_analysis_worker():
    return ai_analysis_queue.start_worker()

@router.get("/queue")
def get_queue(limit: int = 100):
    return ai_analysis_queue.queue_status(max(1, min(200, int(limit))))

@router.post("/scan")
def scan_library():
    """Schedule discovery; never hold the browser request while scanning media."""
    request = ai_analysis_queue.request_discovery()
    return {"summary": request, **ai_analysis_queue.queue_status(limit=80)}

@router.get("/reports/{key}")
def get_report(key: str):
    report = ai_analysis_queue.get_report(key)
    if not report: raise HTTPException(404, "Laporan analisis belum tersedia.")
    return report

@router.get("/previews/{filename}")
def get_preview(filename: str):
    path = ai_analysis_queue.get_preview(filename)
    if not path: raise HTTPException(404, "Preview analisis tidak ditemukan.")
    return FileResponse(str(path), media_type="image/jpeg", headers={"Cache-Control":"no-cache"})
