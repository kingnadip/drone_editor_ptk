from __future__ import annotations

import json
import zipfile
import tarfile
from fastapi import APIRouter, HTTPException, Request, Depends
from starlette.concurrency import run_in_threadpool

from .routes_multipc import local_only
from ..services import dataset_manager as manager
from ..services import dataset_downloader as downloader

router = APIRouter(prefix="/api/v2/dataset-manager", tags=["Dataset Manager"], dependencies=[Depends(local_only)])


async def _json_body(request: Request, limit: int = 256 * 1024) -> dict:
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
        raise HTTPException(415, "Gunakan application/json.")
    raw = await request.body()
    if len(raw) > limit:
        raise HTTPException(413, "Metadata request terlalu besar.")
    try:
        value = json.loads(raw or b"{}")
        if not isinstance(value, dict): raise ValueError()
        return value
    except (ValueError, TypeError):
        raise HTTPException(400, "JSON tidak valid.")




def _telegram_notice(text: str, key: str) -> None:
    try:
        from ..services import telegram_alerts
        telegram_alerts.enqueue_message(text, dedupe_key=key)
    except Exception:
        pass

def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'")) from exc
    except (ValueError, zipfile.BadZipFile, tarfile.TarError) as exc:
        raise HTTPException(409, str(exc) or "Arsip dataset tidak valid.") from exc
    except OSError as exc:
        raise HTTPException(507, f"Operasi storage gagal: {type(exc).__name__}") from exc


@router.get("")
def status():
    return manager.manager_status()


@router.get("/uploads")
def uploads():
    return {"uploads": manager.list_uploads()}


@router.post("/uploads/init")
async def upload_init(request: Request):
    payload = await _json_body(request)
    return _call(manager.init_upload, payload)


@router.get("/uploads/{upload_id}")
def upload_status(upload_id: str):
    return _call(manager.upload_status, upload_id)


@router.put("/uploads/{upload_id}/chunks/{index}")
async def upload_chunk(upload_id: str, index: int, request: Request):
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/octet-stream":
        raise HTTPException(415, "Chunk harus dikirim sebagai application/octet-stream.")
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > manager.MAX_CHUNK_BYTES:
                raise HTTPException(413, "Chunk melebihi batas 32 MiB.")
        except ValueError:
            raise HTTPException(400, "Content-Length tidak valid.")
    raw = bytearray()
    async for block in request.stream():
        raw.extend(block)
        if len(raw) > manager.MAX_CHUNK_BYTES:
            raise HTTPException(413, "Chunk melebihi batas 32 MiB.")
    return await run_in_threadpool(_call, manager.write_chunk, upload_id, index, bytes(raw))


@router.post("/uploads/{upload_id}/complete")
def upload_complete(upload_id: str):
    result = _call(manager.complete_upload, upload_id)
    _telegram_notice(f"UAIP · DATASET DIUNGGAH\n{result.get('name')} · {result.get('dataset_id')}:{result.get('version')}\nUkuran: {result.get('archive_size_bytes')} byte\nStatus: uploaded · menunggu verifikasi integritas.",
                     f"dataset-uploaded:{result.get('dataset_id')}:{result.get('version')}:{result.get('archive_sha256')}")
    return result


@router.get("/datasets/{dataset_id}/{version}")
def dataset_detail(dataset_id: str, version: str):
    return _call(manager.get_dataset, dataset_id, version)


@router.post("/datasets/{dataset_id}/{version}/verify")
def dataset_verify(dataset_id: str, version: str):
    try:
        result = _call(manager.verify_dataset, dataset_id, version)
        _telegram_notice(f"UAIP · VERIFIKASI DATASET LULUS\n{result.get('name')} · {dataset_id}:{version}\nSHA-256: {result.get('archive_sha256')}\nEntri arsip: {result.get('verification', {}).get('entry_count')}",
                         f"dataset-verified:{dataset_id}:{version}:{result.get('archive_sha256')}")
        return result
    except Exception as exc:
        _telegram_notice(f"UAIP · PERINGATAN DATASET\nVerifikasi gagal: {dataset_id}:{version}\n{type(exc).__name__}: {str(exc)[:300]}",
                         f"dataset-verify-failed:{dataset_id}:{version}")
        raise


@router.post("/datasets/{dataset_id}/{version}/extract")
def dataset_extract(dataset_id: str, version: str):
    try:
        result = _call(manager.extract_dataset, dataset_id, version)
        _telegram_notice(f"UAIP · EKSTRAKSI DATASET SELESAI\n{result.get('name')} · {dataset_id}:{version}\nFile: {result.get('extracted_files')} · Ukuran: {result.get('extracted_bytes')} byte", 
                         f"dataset-extracted:{dataset_id}:{version}:{result.get('archive_sha256')}")
        return result
    except Exception as exc:
        _telegram_notice(f"UAIP · PERINGATAN DATASET\nEkstraksi gagal: {dataset_id}:{version}\n{type(exc).__name__}: {str(exc)[:300]}",
                         f"dataset-extract-failed:{dataset_id}:{version}")
        raise


@router.post("/datasets/{dataset_id}/{version}/license")
async def dataset_license(dataset_id: str, version: str, request: Request):
    payload = await _json_body(request)
    result = await run_in_threadpool(_call, manager.update_license, dataset_id, version,
                    license_text=payload.get("license") or "Belum diverifikasi",
                    license_status=payload.get("license_status") or "unknown",
                    source_url=payload.get("source_url"),
                    rights_review_confirmed=bool(payload.get("rights_review_confirmed")))
    _telegram_notice(f"UAIP · REVIEW LISENSI DATASET\n{result.get('name')} · {dataset_id}:{version}\nStatus hak: {result.get('license_status')}\nTraining gate perlu dipersiapkan ulang jika status berubah.",
                     f"dataset-license:{dataset_id}:{version}:{result.get('license_status')}")
    return result


@router.post("/datasets/{dataset_id}/{version}/prepare")
async def dataset_prepare(dataset_id: str, version: str, request: Request):
    payload = await _json_body(request)
    result = await run_in_threadpool(_call, manager.prepare_dataset, dataset_id, version,
                   source_grouping_confirmed=bool(payload.get("source_grouping_confirmed")),
                   source_group_count=payload.get("source_group_count", 0))
    prep = result.get("preparation") or {}
    blockers = prep.get("training_blockers") or []
    _telegram_notice(f"UAIP · ANALISIS DATASET SELESAI\n{result.get('name')} · {dataset_id}:{version}\nStatus: {'TRAINING READY' if result.get('training_ready') else 'BLOCKED'}\nTasks: {', '.join(prep.get('detected_tasks') or []) or 'belum terdeteksi'}\nBlocker: {'; '.join(blockers[:3]) or 'tidak ada'}",
                     f"dataset-prepared:{dataset_id}:{version}:{int(result.get('updated_at') or 0)}")
    return result


@router.get("/catalog")
def dataset_download_catalog():
    return {"datasets": downloader.catalog_status(), "max_auto_download_gb": 10}


@router.get("/download-jobs")
def dataset_download_jobs():
    return {"jobs": downloader.list_download_jobs()}


@router.get("/download-jobs/{job_id}")
def dataset_download_job(job_id: str):
    try:
        return downloader.get_download_job(job_id)
    except (KeyError, ValueError, FileNotFoundError) as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/catalog/{dataset_id}/download")
def dataset_download_start(dataset_id: str):
    try:
        job = downloader.start_download_job(dataset_id)
        return job
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/download-jobs/{job_id}/resume")
def dataset_download_resume(job_id: str):
    try:
        job = downloader.resume_download_job(job_id)
        return job
    except (KeyError, FileNotFoundError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc
