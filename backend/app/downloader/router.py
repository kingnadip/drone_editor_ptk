"""Modul Drone Video Downloader — endpoint FastAPI di bawah ``/api/downloader``.

Sebelumnya modul ini adalah aplikasi terpisah (Batch YouTube Downloader). Sekarang
dipasang sebagai router di backend platform yang sama dengan Drone Video Trimmer,
sehingga riwayat unduhan (beserta hasil parsing laporan) dapat dibaca langsung oleh
Trimmer.
"""
from __future__ import annotations

import ipaddress
import logging
import uuid
from pathlib import Path
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.requests import HTTPConnection
from pydantic import BaseModel, ConfigDict, Field, field_validator
from ..core.calendar_bounds import validate_calendar_date

from . import __version__
from . import localfs
from .config import _DEFAULT_ORIGINS, Settings, settings as default_settings
from .jobs import BatchError, BatchManager, JobStatus
from .localfs import FolderError
from .manifest import remove_video
from .parser import ParsedEntry, _standardize_entry_metadata, apply_filenames, parse_report, validate_entry_fields
from .urls import check_youtube_url, classify_youtube_inventory_url
from .websocket import ConnectionManager
from .ytdlp import Downloader, YtDlpDownloader, find_ffmpeg, yt_dlp_version

log = logging.getLogger("app.downloader")

PREFIX = "/api/downloader"


# ---------------------------------------------------------------- schemas
class ParseRequest(BaseModel):
    text: str = Field(..., max_length=2_000_000)


class EntryIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: Optional[str] = None
    index: Optional[int] = None
    location: Optional[str] = None
    date: Optional[str] = None
    time: Optional[str] = None
    timezone: Optional[str] = None
    weather: Optional[str] = None
    wave_height: Optional[str] = None
    wave_direction: Optional[str] = None
    traffic: Optional[str] = None
    traffic_engineering: Optional[str] = None
    notes: list[str] = Field(default_factory=list)
    url_original: Optional[str] = None
    url: Optional[str] = None
    filename: Optional[str] = None
    filename_manual: bool = False
    raw_block: Optional[str] = None
    event_date_source: Optional[str] = None

    @field_validator('date')
    @classmethod
    def validate_entry_date_bounds(cls, value):
        if value is None or not str(value).strip():
            return value
        return validate_calendar_date(value, label='Tanggal video').isoformat()


class NamingPreviewRequest(BaseModel):
    entries: list[EntryIn] = Field(..., max_length=2000)


class BatchCreate(BaseModel):
    entries: list[EntryIn] = Field(..., min_length=1, max_length=2000)
    output_dir: str = Field(..., min_length=1, max_length=1000)
    create_dir: bool = False
    quality: int = 1080
    parallel: int = 3
    conflict_behavior: str = "rename"
    report_date: Optional[str] = None
    note: Optional[str] = None

    @field_validator('report_date')
    @classmethod
    def validate_batch_report_date(cls, value):
        if value is None or not str(value).strip():
            return value
        return validate_calendar_date(value, label='Tanggal laporan').isoformat()


class RetryRequest(BaseModel):
    job_ids: Optional[list[str]] = None


class DeleteDownloadedFilesRequest(BaseModel):
    job_ids: list[str] = Field(..., min_length=1, max_length=500)
    confirmation: str = Field(..., min_length=1, max_length=40)


class CreateFolderRequest(BaseModel):
    parent: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1, max_length=200)


class PickRequest(BaseModel):
    initial: Optional[str] = None


class PathRequest(BaseModel):
    path: str = Field(..., min_length=1)


# ---------------------------------------------------------------- helpers
def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host in {"localhost", "testclient"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def entry_from_input(e: EntryIn, index: int) -> ParsedEntry:
    raw_url = (e.url_original or e.url or "").strip()
    check = check_youtube_url(raw_url)
    entry = ParsedEntry(
        id=e.id or uuid.uuid4().hex[:12],
        index=index,
        location=(e.location or "").strip() or None,
        date=(e.date or "").strip() or None,
        time=(e.time or "").strip() or None,
        timezone=e.timezone,
        weather=e.weather,
        wave_height=e.wave_height,
        wave_direction=e.wave_direction,
        traffic=(e.traffic or "").strip() or None,
        traffic_engineering=e.traffic_engineering,
        notes=list(e.notes or []),
        url_original=raw_url,
        url=check.normalized,
        video_id=check.video_id,
        url_valid=check.valid,
        url_error=check.error,
        **{
            "youtube_source_valid": bool((source := classify_youtube_inventory_url(raw_url)).get("valid")),
            "youtube_source_kind": source.get("kind"),
            "youtube_source_url": source.get("normalized"),
            "youtube_playlist_id": source.get("playlist_id"),
            "youtube_source_error": source.get("error"),
        },
        filename=e.filename or "",
        filename_manual=bool(e.filename_manual and e.filename),
        raw_block=e.raw_block or "",
    )
    allowed_date_sources = {"block", "report_header", "operator_override", "operator_or_report_metadata"}
    supplied_date_source = (e.event_date_source or "").strip().lower()
    entry.event_date_source = (supplied_date_source if supplied_date_source in allowed_date_sources
                               else ("operator_override" if entry.date else None))
    _standardize_entry_metadata(entry, event_date_source=entry.event_date_source)
    entry.warnings = validate_entry_fields(entry)
    entry.warnings.extend(w for w in (entry.monitoring_recognition or {}).get("warnings", []) if w not in entry.warnings)
    return entry


def _folder_error(exc: FolderError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


# ---------------------------------------------------------------- modul
class DownloaderModule:
    """Router + manajer batch unduhan. ``startup()`` dipanggil dari lifespan aplikasi."""

    def __init__(self, settings: Settings | None = None, downloader: Downloader | None = None):
        self.settings = settings = settings or default_settings
        settings.ensure_dirs()
        # asal (origin) frontend platform selalu diizinkan, termasuk port 8000 (build produksi)
        self.allowed_origins = list(dict.fromkeys([*settings.allowed_origins, *_DEFAULT_ORIGINS]))
        self.ws = ConnectionManager()
        self.jobs = BatchManager(
            downloader or YtDlpDownloader(settings.ffmpeg_location),
            settings.history_dir,
            download_retries=settings.download_retries,
            max_parallel=settings.max_parallel,
            notifier=self.ws.broadcast,
        )
        self.router = self._build_router()

    def startup(self) -> None:
        n = self.jobs.load_history()
        log.info("Modul downloader siap. %d batch riwayat dimuat. Data: %s", n, self.settings.data_dir)
        if not find_ffmpeg(self.settings.ffmpeg_location):
            log.warning("FFmpeg tidak ditemukan — penggabungan audio/video unduhan akan gagal.")

    # ------------------------------------------------------------ router
    def _build_router(self) -> APIRouter:
        settings, jobs, ws_manager, origins = self.settings, self.jobs, self.ws, self.allowed_origins

        def local_only(conn: HTTPConnection) -> None:
            if conn.scope.get("type") == "websocket":
                return  # diperiksa di handler WebSocket
            client = conn.client.host if conn.client else None
            if not _is_loopback(client):
                raise HTTPException(403, "Hanya akses lokal yang diizinkan")
            origin = conn.headers.get("origin")
            if origin and origin not in origins:
                raise HTTPException(403, f"Origin {origin} tidak diizinkan")

        r = APIRouter(prefix=PREFIX, dependencies=[Depends(local_only)])

        # ------------------------------------------------------------ umum
        @r.get("/health", tags=["Downloader"])
        def health():
            ffmpeg = find_ffmpeg(settings.ffmpeg_location)
            return {
                "status": "ok",
                "version": __version__,
                "ffmpeg": bool(ffmpeg),
                "ffmpeg_path": ffmpeg,
                "yt_dlp_version": yt_dlp_version(),
                "max_parallel": settings.max_parallel,
                "default_quality": settings.default_quality,
                "default_output_dir": str(settings.default_output_dir),
                "log_dir": str(settings.log_dir),
            }

        @r.post("/parse", tags=["Downloader"])
        def parse(req: ParseRequest):
            return parse_report(req.text).to_dict()

        @r.post("/naming/preview", tags=["Downloader"])
        def naming_preview(req: NamingPreviewRequest):
            """Validasi ulang URL & hitung ulang nama file setelah metadata diedit."""
            entries = [entry_from_input(e, i) for i, e in enumerate(req.entries, start=1)]
            apply_filenames(entries)
            return {"entries": [e.to_dict() for e in entries]}

        @r.get("/validate-url", tags=["Downloader"])
        def validate_url(url: str):
            c = check_youtube_url(url)
            return {"valid": c.valid, "normalized": c.normalized, "video_id": c.video_id, "error": c.error}

        # ------------------------------------------------------------ folder lokal
        @r.get("/local/roots", tags=["Folder lokal"])
        def local_roots():
            """Pintasan (Video, Unduhan, Desktop, …) dan daftar drive."""
            return {"roots": localfs.list_roots(), "default": str(settings.default_output_dir)}

        @r.get("/local/folders", tags=["Folder lokal"])
        def local_folders(path: str):
            try:
                return localfs.list_folder(path)
            except FolderError as exc:
                raise _folder_error(exc)

        @r.post("/local/folders", tags=["Folder lokal"], status_code=201)
        def local_create_folder(req: CreateFolderRequest):
            try:
                return localfs.create_folder(req.parent, req.name)
            except FolderError as exc:
                raise _folder_error(exc)

        @r.post("/local/validate", tags=["Folder lokal"])
        def local_validate(req: PathRequest):
            try:
                p = localfs.validate_output_dir(req.path)
                return {"valid": True, "path": str(p), "free_bytes": localfs.free_space(p)}
            except FolderError as exc:
                return {"valid": False, "path": req.path, "error": str(exc)}

        @r.post("/local/pick", tags=["Folder lokal"])
        async def local_pick(req: PickRequest):
            """Membuka dialog 'Pilih Folder' bawaan Windows di komputer ini."""
            try:
                path = await run_in_threadpool(localfs.pick_folder_native, req.initial)
            except FolderError as exc:
                raise _folder_error(exc)
            return {"path": path}

        @r.post("/local/open", tags=["Folder lokal"])
        def local_open(req: PathRequest):
            try:
                localfs.open_in_explorer(req.path)
            except FolderError as exc:
                raise _folder_error(exc)
            return {"ok": True}

        # ------------------------------------------------------------ batch
        @r.post("/batches", tags=["Downloader"], status_code=201)
        async def create_batch(req: BatchCreate):
            entries = [entry_from_input(e, i) for i, e in enumerate(req.entries, start=1)]
            apply_filenames(entries)
            try:
                batch = jobs.create_batch(
                    [e.to_dict() for e in entries],
                    output_dir=req.output_dir,
                    create_dir=req.create_dir,
                    quality=req.quality,
                    parallel=req.parallel,
                    conflict_behavior=req.conflict_behavior,
                    report_date=req.report_date,
                    note=req.note,
                )
            except BatchError as exc:
                raise HTTPException(exc.status, str(exc))
            jobs.start(batch)
            return batch.to_dict()

        @r.get("/batches", tags=["Downloader"])
        def list_batches():
            return {"batches": [b.to_dict(include_jobs=False) for b in jobs.list()]}

        @r.get("/files", tags=["Riwayat Unduhan"])
        def list_downloaded_files(date_from: str | None = None, date_to: str | None = None,
                                  date_basis: str = "report", include_deleted: bool = False, q: str = ""):
            """Daftar file unduhan dengan filter tanggal laporan atau tanggal selesai diunduh."""
            from datetime import date as _date
            if date_basis not in ("report", "downloaded"):
                raise HTTPException(400, "date_basis harus report atau downloaded.")
            try:
                start_date = validate_calendar_date(date_from, label='Tanggal awal') if date_from else None
                end_date = validate_calendar_date(date_to, label='Tanggal akhir') if date_to else None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if start_date and end_date and start_date > end_date:
                raise HTTPException(400, "Tanggal awal tidak boleh melewati tanggal akhir.")
            query = (q or "").strip().casefold()
            rows = []
            for batch in jobs.list():
                for job in batch.jobs:
                    if not job.output_path and not getattr(job, "file_deleted", False):
                        continue
                    if getattr(job, "file_deleted", False) and not include_deleted:
                        continue
                    meta = job.metadata or {}
                    if date_basis == "report":
                        raw_date = meta.get("date") or batch.report_date or (job.finished_at or "")[:10]
                    else:
                        raw_date = (job.finished_at or job.updated_at or batch.created_at or "")[:10]
                    try:
                        actual_date = _date.fromisoformat(str(raw_date)[:10]) if raw_date else None
                    except ValueError:
                        actual_date = None
                    if start_date and (actual_date is None or actual_date < start_date):
                        continue
                    if end_date and (actual_date is None or actual_date > end_date):
                        continue
                    path = Path(job.output_path) if job.output_path else None
                    exists = bool(path and path.is_file())
                    filename = job.final_filename or (path.name if path else "(sudah dihapus)")
                    haystack = " ".join([filename, str(meta.get("location") or ""), str(meta.get("traffic") or ""), str(job.url or "")]).casefold()
                    if query and query not in haystack:
                        continue
                    rows.append({"batch_id": batch.id, "job_id": job.id, "filename": filename,
                                 "path": str(path) if path else None, "exists": exists,
                                 "file_deleted": bool(getattr(job, "file_deleted", False)),
                                 "can_delete": job.status == JobStatus.SUCCESS and not bool(getattr(job, "file_deleted", False)) and exists,
                                 "deleted_at": getattr(job, "deleted_at", None),
                                 "date": actual_date.isoformat() if actual_date else None,
                                 "date_basis": date_basis, "finished_at": job.finished_at,
                                 "location": meta.get("location"), "traffic": meta.get("traffic"),
                                 "url": job.url, "status": job.status.value,
                                 "size_bytes": path.stat().st_size if exists else (job.file_size or 0),
                                 "output_dir": batch.output_dir})
            rows.sort(key=lambda x: (x.get("date") or "", x.get("finished_at") or ""), reverse=True)
            return {"files": rows[:2000], "count": len(rows), "date_basis": date_basis,
                    "date_from": date_from, "date_to": date_to}

        @r.delete("/files", tags=["Riwayat Unduhan"])
        def permanently_delete_downloaded_files(req: DeleteDownloadedFilesRequest):
            """Hapus permanen hanya output Downloader yang tercatat dan berada dalam folder batch."""
            if req.confirmation != "HAPUS PERMANEN":
                raise HTTPException(400, "Konfirmasi harus persis: HAPUS PERMANEN")
            wanted = set(req.job_ids)
            deleted, skipped, errors, found = [], [], [], set()
            for batch in jobs.list():
                for job in batch.jobs:
                    if job.id not in wanted:
                        continue
                    found.add(job.id)
                    if job.status != JobStatus.SUCCESS:
                        skipped.append({"job_id": job.id, "reason": "Hanya file yang benar-benar diunduh oleh batch ini (status success) yang boleh dihapus; file skipped mungkin sudah ada sebelumnya."})
                        continue
                    if getattr(job, "file_deleted", False) or not job.output_path:
                        skipped.append({"job_id": job.id, "reason": "File sudah dihapus atau path kosong."})
                        continue
                    try:
                        root = Path(batch.output_dir).resolve(strict=True)
                        raw_target = Path(job.output_path)
                        if raw_target.is_symlink():
                            raise ValueError("File symlink ditolak demi keamanan.")
                        target = raw_target.resolve(strict=True)
                        if not target.is_file() or not target.is_relative_to(root):
                            raise ValueError("File bukan output Downloader di dalam folder batch.")
                        if target.suffix.lower() not in (".mp4", ".mkv", ".webm"):
                            raise ValueError("Ekstensi file bukan format video unduhan yang diizinkan.")
                        size = target.stat().st_size
                        target.unlink()
                        remove_video(target)
                        # Keep Source Manager's per-video status in sync with the
                        # physical deletion performed from Downloader history.
                        source_video_id = str((job.metadata or {}).get("source_video_id")
                                              or (job.metadata or {}).get("video_id") or "").strip()
                        if source_video_id:
                            try:
                                from ..api import routes_sources as source_routes
                                cfg = source_routes._config()
                                for video in cfg.get("youtube", {}).get("videos", []):
                                    if str(video.get("video_id") or "") == source_video_id:
                                        video.update({
                                            "download_status": "deleted_by_user",
                                            "downloaded_path": None,
                                            "downloaded_bytes": 0,
                                            "file_deleted": True,
                                            "deleted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                            "download_message": "File dihapus permanen melalui Riwayat Unduhan; item tetap tercatat dan tidak diunduh ulang otomatis.",
                                        })
                                source_routes._write_json("config.json", cfg)
                                source_routes._append_youtube_decision(
                                    source_video_id, "deleted_by_user",
                                    "File dihapus permanen melalui Riwayat Unduhan.",
                                    source_id=str((job.metadata or {}).get("source_manager_id") or ""),
                                    title=str((job.metadata or {}).get("title") or job.final_filename or ""),
                                    path=str(target),
                                )
                                queue_rows = source_routes._read_json("youtube_download_queue.json", [])
                                if isinstance(queue_rows, list):
                                    source_routes._write_json("youtube_download_queue.json", [
                                        row for row in queue_rows
                                        if not (isinstance(row, dict)
                                                and str(row.get("video_id") or "") == source_video_id)
                                    ])
                            except Exception as sync_exc:
                                log.warning("Status Source Manager setelah penghapusan %s belum sinkron: %s",
                                            source_video_id, sync_exc)
                        job.file_deleted = True
                        job.deleted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        job.note = f"File dihapus permanen oleh pengguna ({size} byte)."
                        job.output_path = None
                        job.file_size = 0
                        job.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        jobs.save(batch)
                        deleted.append({"job_id": job.id, "filename": target.name, "size_bytes": size})
                    except Exception as exc:  # noqa: BLE001
                        errors.append({"job_id": job.id, "error": str(exc)})
            not_found = sorted(wanted - found)
            return {"deleted": deleted, "skipped": skipped, "errors": errors, "not_found": not_found,
                    "deleted_count": len(deleted), "freed_bytes": sum(x["size_bytes"] for x in deleted)}

        @r.get("/batches/{batch_id}", tags=["Downloader"])
        def get_batch(batch_id: str):
            try:
                return jobs.get(batch_id).to_dict()
            except BatchError as exc:
                raise HTTPException(exc.status, str(exc))

        @r.post("/batches/{batch_id}/cancel", tags=["Downloader"])
        async def cancel_batch(batch_id: str):
            try:
                return (await jobs.cancel_batch(batch_id)).to_dict()
            except BatchError as exc:
                raise HTTPException(exc.status, str(exc))

        @r.post("/batches/{batch_id}/retry", tags=["Downloader"])
        async def retry_batch(batch_id: str, req: RetryRequest | None = None):
            try:
                retried = await jobs.retry(batch_id, req.job_ids if req else None)
                return {"retried": len(retried), "batch": jobs.get(batch_id).to_dict()}
            except BatchError as exc:
                raise HTTPException(exc.status, str(exc))

        @r.post("/batches/{batch_id}/jobs/{job_id}/cancel", tags=["Downloader"])
        async def cancel_job(batch_id: str, job_id: str):
            try:
                return (await jobs.cancel_job(batch_id, job_id)).to_dict()
            except BatchError as exc:
                raise HTTPException(exc.status, str(exc))

        @r.post("/batches/{batch_id}/jobs/{job_id}/retry", tags=["Downloader"])
        async def retry_job(batch_id: str, job_id: str):
            try:
                retried = await jobs.retry(batch_id, [job_id])
                return {"retried": len(retried), "batch": jobs.get(batch_id).to_dict()}
            except BatchError as exc:
                raise HTTPException(exc.status, str(exc))

        @r.websocket("/batches/{batch_id}/ws")
        async def batch_ws(websocket: WebSocket, batch_id: str):
            origin = websocket.headers.get("origin")
            client = websocket.client.host if websocket.client else None
            if (origin and origin not in origins) or not _is_loopback(client):
                await websocket.close(code=1008)
                return
            try:
                batch = jobs.get(batch_id)
            except BatchError:
                await websocket.close(code=4404)
                return
            await ws_manager.connect(batch_id, websocket)
            try:
                await websocket.send_json({"type": "snapshot", "batch": batch.to_dict()})
                while True:
                    msg = await websocket.receive_text()
                    if msg == "ping":
                        await websocket.send_text('{"type":"pong"}')
                    elif msg == "snapshot":
                        await websocket.send_json({"type": "snapshot", "batch": jobs.get(batch_id).to_dict()})
            except WebSocketDisconnect:
                pass
            finally:
                await ws_manager.disconnect(batch_id, websocket)

        return r


def create_app(settings: Settings | None = None, downloader: Downloader | None = None) -> FastAPI:
    """Aplikasi mandiri berisi modul downloader saja (dipakai pengujian)."""
    module = DownloaderModule(settings, downloader)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        module.startup()
        module.jobs.start_retry_supervisor(interval_seconds=15)
        module.jobs.resume_pending()
        try:
            yield
        finally:
            await module.jobs.stop_retry_supervisor()

    app = FastAPI(title="Drone Video Downloader", version=__version__, lifespan=lifespan)
    app.state.downloader = module
    app.include_router(module.router)
    return app
