"""Job queue batch: unduh (yt-dlp) → simpan ke folder tujuan lokal.

Mendukung retry otomatis & manual, pembatalan, progres real-time, penanganan
konflik nama file, dan riwayat lokal (JSON).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable

from .ytdlp import (
    DownloadCancelledError,
    DownloadFailedError,
    Downloader,
    ProgressInfo,
)
from .localfs import STAGING_DIRNAME, FolderError, validate_output_dir
from .manifest import record_video
from .naming import make_unique, sanitize_filename
from .urls import check_youtube_url

log = logging.getLogger("app.downloader.jobs")

VIDEO_EXTS = ("mp4", "mkv", "webm")


class JobStatus(str, Enum):
    PENDING = "pending"            # Menunggu
    DOWNLOADING = "downloading"    # Mengunduh
    PROCESSING = "processing"      # Memproses video (gabung audio+video / simpan)
    RETRY_WAIT = "retry_wait"      # Retry jaringan/cooldown terjadwal secara persisten
    SUCCESS = "success"            # Berhasil
    SKIPPED = "skipped"            # Dilewati (file sudah ada)
    FAILED = "failed"              # Gagal
    CANCELLED = "cancelled"        # Dibatalkan


FINAL_STATUSES = {JobStatus.SUCCESS, JobStatus.SKIPPED, JobStatus.FAILED, JobStatus.CANCELLED}
CONFLICT_BEHAVIORS = {"rename", "skip", "replace"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _register_shared_media(path: str | Path, metadata: dict | None, batch_id: str | None,
                           job_id: str | None, report_date: str | None) -> None:
    """Mirror each individually published download immediately; never await its batch siblings."""
    try:
        from ..services.media_library_service import register_download
        register_download(path, metadata or {}, batch_id=batch_id, job_id=job_id, report_date=report_date)
    except Exception as exc:  # downloader success must survive an optional index failure
        log.warning("Pustaka media terpadu belum dapat diperbarui untuk %s: %s", path, exc)


@dataclass
class Job:
    id: str
    batch_id: str
    index: int
    url: str
    base_name: str
    metadata: dict
    status: JobStatus = JobStatus.PENDING
    download_progress: float = 0.0
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    speed: float | None = None
    eta: float | None = None
    file_size: int | None = None
    ext: str | None = None
    output_path: str | None = None
    final_filename: str | None = None
    note: str | None = None
    error: str | None = None
    attempts: int = 0
    retry_at: float | None = None
    retry_reason: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    publish_intent: dict | None = None
    cancel_requested: bool = False
    file_deleted: bool = False
    deleted_at: str | None = None
    updated_at: str = field(default_factory=_now)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Job":
        d = dict(d)
        d["status"] = JobStatus(d.get("status", "pending"))
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Batch:
    id: str
    created_at: str
    quality: int
    parallel: int
    output_dir: str
    conflict_behavior: str
    jobs: list[Job]
    report_date: str | None = None
    note: str | None = None
    cancel_requested: bool = False

    def summary(self) -> dict:
        count = lambda st: sum(1 for j in self.jobs if j.status == st)  # noqa: E731
        s = {
            "total": len(self.jobs),
            "success": count(JobStatus.SUCCESS),
            "skipped": count(JobStatus.SKIPPED),
            "failed": count(JobStatus.FAILED),
            "cancelled": count(JobStatus.CANCELLED),
            "pending": count(JobStatus.PENDING),
            "retry_wait": count(JobStatus.RETRY_WAIT),
            "total_bytes": sum(j.file_size or 0 for j in self.jobs if j.status == JobStatus.SUCCESS),
        }
        s["in_progress"] = s["total"] - s["success"] - s["skipped"] - s["failed"] - s["cancelled"] - s["pending"]
        s["finished"] = s["in_progress"] == 0 and s["pending"] == 0
        return s

    @property
    def status(self) -> str:
        s = self.summary()
        if not s["finished"]:
            return "running"
        done = s["success"] + s["skipped"]
        if done == s["total"]:
            return "completed"
        if s["cancelled"] and not s["failed"] and not done:
            return "cancelled"
        if done == 0:
            return "failed"
        return "partial"

    def to_dict(self, include_jobs: bool = True) -> dict:
        d = {
            "id": self.id,
            "created_at": self.created_at,
            "quality": self.quality,
            "parallel": self.parallel,
            "output_dir": self.output_dir,
            "conflict_behavior": self.conflict_behavior,
            "report_date": self.report_date,
            "note": self.note,
            "cancel_requested": self.cancel_requested,
            "status": self.status,
            "summary": self.summary(),
        }
        if include_jobs:
            d["jobs"] = [j.to_dict() for j in self.jobs]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Batch":
        return cls(
            id=d["id"],
            created_at=d["created_at"],
            quality=d.get("quality", 1080),
            parallel=d.get("parallel", 3),
            output_dir=d.get("output_dir", ""),
            conflict_behavior=d.get("conflict_behavior", "rename"),
            jobs=[Job.from_dict(j) for j in d.get("jobs", [])],
            report_date=d.get("report_date"),
            note=d.get("note"),
            cancel_requested=d.get("cancel_requested", False),
        )


Notifier = Callable[[str, dict], Awaitable[None]]


class BatchError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def find_existing(folder: Path, base: str) -> Path | None:
    for ext in VIDEO_EXTS:
        p = folder / f"{base}.{ext}"
        if p.exists():
            return p
    return None


def resolve_final_path(folder: Path, base: str, ext: str, conflict: str) -> Path:
    """Menentukan path akhir. rename → tambah _2, _3 jika nama sudah dipakai."""
    target = folder / f"{base}.{ext}"
    if conflict == "replace" or not target.exists():
        return target
    n = 2
    while True:
        candidate = folder / f"{base}_{n}.{ext}"
        if not candidate.exists():
            return candidate
        n += 1


def _job_output_folder(batch: Batch, job: Job, metadata: dict | None = None) -> Path:
    """Return the standard node/day folder under the operator-selected root.

    The chosen output directory remains the batch root. A job's resolved target is
    persisted in metadata so restart recovery and retries use the same location.
    Unknown event dates/nodes get explicit neutral folder names; upload time is
    never substituted for event time.
    """
    meta = metadata if isinstance(metadata, dict) else (job.metadata or {})
    recognition = meta.get("monitoring_recognition") if isinstance(meta.get("monitoring_recognition"), dict) else {}
    report = meta.get("report_metadata") if isinstance(meta.get("report_metadata"), dict) else {}
    node = (meta.get("location_name") or meta.get("location") or meta.get("node_name") or
            meta.get("node_key") or recognition.get("node_name") or report.get("location_name") or
            report.get("location") or "SimpulBelumTeridentifikasi")
    event_date = (meta.get("event_date") or meta.get("recorded_date") or meta.get("date") or
                  report.get("event_date") or report.get("date") or batch.report_date)
    from ..services.artifact_layout import node_day_dir
    target = node_day_dir(batch.output_dir, node, event_date)
    job.metadata = dict(job.metadata or {})
    job.metadata["standard_output_dir"] = str(target)
    job.metadata["standard_output_layout"] = "node_dd-mm-yyyy"
    return target


class BatchManager:
    def __init__(
        self,
        downloader: Downloader,
        history_dir: Path,
        *,
        download_retries: int = 3,
        retry_base_delay: float = 5.0,
        max_parallel: int = 3,
        notifier: Notifier | None = None,
    ):
        self.downloader = downloader
        self.history_dir = Path(history_dir)
        self.download_retries = download_retries
        self.retry_base_delay = retry_base_delay
        self.max_parallel = max_parallel
        self.notifier = notifier
        self.batches: dict[str, Batch] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._tasks: dict[str, set[asyncio.Task]] = {}
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._save_lock: asyncio.Lock | None = None
        self._last_emit: dict[str, float] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._recovery_task: asyncio.Task | None = None
        self._retry_supervisor_task: asyncio.Task | None = None
        self.retry_poll_interval_seconds = 15
        self.retry_base_delay_seconds = 60
        self.retry_max_delay_seconds = 30 * 60
        self._external_lock = threading.RLock()
        self.history_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ util
    def _job_event(self, job: Job) -> threading.Event:
        ev = self._cancel_events.get(job.id)
        if ev is None:
            ev = threading.Event()
            self._cancel_events[job.id] = ev
        return ev

    def get(self, batch_id: str) -> Batch:
        batch = self.batches.get(batch_id)
        if batch is None:
            raise BatchError("Batch tidak ditemukan", 404)
        return batch

    def list(self) -> list[Batch]:
        return sorted(self.batches.values(), key=lambda b: b.created_at, reverse=True)

    def save(self, batch: Batch) -> None:
        path = self.history_dir / f"{batch.id}.json"
        tmp = path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(batch.to_dict(), stream, ensure_ascii=False, indent=2)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(tmp, path)

    def register_external_download(
        self,
        file_path: str | Path,
        *,
        url: str,
        metadata: dict[str, Any] | None = None,
        quality: int = 1080,
        note: str = "File berhasil diunduh oleh worker sumber eksternal.",
    ) -> tuple[Batch, Job, bool]:
        """Daftarkan file lokal yang sudah berhasil diunduh ke riwayat Downloader.

        File tidak disalin atau dipindahkan. Pendaftaran idempoten berdasarkan path
        absolut dan ``source_video_id`` sehingga worker yang mengulang request tidak
        membuat baris riwayat ganda.
        """
        path = Path(file_path).expanduser().resolve()
        if not path.is_file() or path.stat().st_size <= 0:
            raise BatchError("File eksternal tidak ditemukan atau kosong.", 400)
        meta = dict(metadata or {})
        source_video_id = str(meta.get("source_video_id") or meta.get("video_id") or "").strip()
        path_key = os.path.normcase(str(path))
        with self._external_lock:
            for existing_batch in self.batches.values():
                for existing_job in existing_batch.jobs:
                    old_path = existing_job.output_path
                    old_meta = existing_job.metadata or {}
                    same_path = bool(old_path and os.path.normcase(str(Path(old_path).expanduser().resolve())) == path_key)
                    same_source = bool(source_video_id and
                        str(old_meta.get("source_manager_type") or "") == str(meta.get("source_manager_type") or "") and
                        str(old_meta.get("source_video_id") or old_meta.get("video_id") or "") == source_video_id and
                        old_path and Path(old_path).is_file())
                    if same_path or same_source:
                        return existing_batch, existing_job, False

            now = _now()
            batch_id = f"source_{uuid.uuid4().hex[:20]}"
            ext = path.suffix.lower().lstrip(".") or "mp4"
            job = Job(
                id=f"external_{uuid.uuid4().hex[:20]}", batch_id=batch_id, index=1,
                url=str(url or meta.get("url_original") or ""), base_name=path.stem,
                metadata=meta, status=JobStatus.SUCCESS, download_progress=100.0,
                downloaded_bytes=path.stat().st_size, total_bytes=path.stat().st_size,
                file_size=path.stat().st_size, ext=ext, output_path=str(path),
                final_filename=path.name, note=note, attempts=1,
                started_at=now, finished_at=now,
            )
            batch = Batch(
                id=batch_id, created_at=now, quality=int(quality if quality is not None else 1080), parallel=1,
                output_dir=str(path.parent), conflict_behavior="rename", jobs=[job],
                report_date=str(meta.get("report_date") or meta.get("date") or "")[:10] or None,
                note=f"Sumber otomatis: {meta.get('source_label') or meta.get('source_manager_type') or 'media eksternal'}",
            )
            self.batches[batch.id] = batch
            self.save(batch)
            try:
                record_video(path, {**meta, "url_original": job.url}, batch_id=batch.id,
                             job_id=job.id, report_date=batch.report_date)
                _register_shared_media(path, {**meta, "url_original": job.url}, batch.id, job.id, batch.report_date)
            except Exception as exc:  # manifest tambahan; riwayat utama sudah tersimpan
                log.warning("Manifest eksternal gagal dicatat untuk %s: %s", path, exc)
            return batch, job, True

    @staticmethod
    def _file_identity(path: Path) -> dict:
        stat = path.stat()
        return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                "device": stat.st_dev, "inode": stat.st_ino}

    def _recover_publish(self, batch: Batch, job: Job) -> bool:
        """Reconcile an atomic same-filesystem move only with matching identity."""
        intent = job.publish_intent or {}
        if not intent:
            return False
        try:
            final = Path(intent["final"])
            staged = Path(intent["staged"])
            expected = intent["identity"]
            batch_root = Path(batch.output_dir).resolve()
            final_parent = final.parent.resolve()
            if not final_parent.is_relative_to(batch_root) or staged.parent.resolve() != self.staging_dir(batch).resolve():
                return False
            if not expected.get("inode"):
                return False
            if staged.is_file() and self._file_identity(staged) == expected:
                # Commit only to an absent destination. Never replace another file during recovery.
                if not final.exists():
                    try:
                        os.link(staged, final)
                    except OSError:
                        return False  # Unsupported filesystem: keep staging for diagnosis.
                if final.is_file() and self._file_identity(final) == expected:
                    staged.unlink()  # Only the identical staging link, not user media.
            if staged.exists() or not final.is_file() or self._file_identity(final) != expected:
                return False
            job.status = JobStatus.SUCCESS
            job.output_path, job.final_filename = str(final), final.name
            job.ext, job.file_size = final.suffix.lstrip("."), expected["size"]
            job.download_progress = 100.0
            job.finished_at = _now(); job.error = None
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    @staticmethod
    def _possible_legacy_output(batch: Batch, job: Job) -> bool:
        try:
            return any(p.is_file() and p.suffix.lower().lstrip(".") in VIDEO_EXTS
                       and (p.stem == job.base_name or p.stem.startswith(job.base_name + "_"))
                       for p in Path(batch.output_dir).iterdir())
        except OSError:
            return False

    def load_history(self) -> int:
        """Recover interrupted transfers while preserving persisted retry schedules."""
        count = 0
        for p in sorted(self.history_dir.glob("*.json")):
            try:
                batch = Batch.from_dict(json.loads(p.read_text(encoding="utf-8")))
            except Exception as exc:
                log.warning("Riwayat %s tidak dapat dibaca: %s", p.name, exc)
                continue
            changed = False
            for job in batch.jobs:
                if job.status in FINAL_STATUSES:
                    continue
                if self._recover_publish(batch, job):
                    record_video(job.output_path, job.metadata, batch_id=batch.id, job_id=job.id, report_date=batch.report_date)
                    _register_shared_media(job.output_path, job.metadata, batch.id, job.id, batch.report_date)
                elif batch.cancel_requested or job.cancel_requested:
                    job.status = JobStatus.CANCELLED; job.error = "Pembatalan pengguna dipertahankan."
                    job.retry_at = None; job.retry_reason = None
                elif job.status == JobStatus.RETRY_WAIT:
                    # A scheduled network/provider retry is durable. Keep its due
                    # timestamp across process restarts instead of resetting it.
                    if not job.retry_at:
                        job.retry_at = time.time() + self.retry_base_delay_seconds
                        job.retry_reason = job.retry_reason or "network_backoff"
                        changed = True
                elif job.publish_intent or (job.status in (JobStatus.DOWNLOADING, JobStatus.PROCESSING) and self._possible_legacy_output(batch, job)):
                    # A previous move may have completed without a matching proof. Never overwrite it automatically.
                    job.status = JobStatus.FAILED; job.error = "Pemulihan publikasi belum dapat diverifikasi; file dipertahankan."
                else:
                    job.status = JobStatus.PENDING; job.error = "Pemulihan otomatis dari antrean/unduhan parsial."
                    job.retry_at = None; job.retry_reason = None
                job.speed = job.eta = None
                if job.status != JobStatus.RETRY_WAIT:
                    changed = True
            self.batches[batch.id] = batch
            if changed:
                self.save(batch)
            count += 1
        return count

    def resume_pending(self) -> int:
        """One recovery dispatcher, sequential batches to limit startup pressure."""
        if self._recovery_task and not self._recovery_task.done():
            return 0
        ids = [b.id for b in self.batches.values() if not b.cancel_requested
               and any(j.status == JobStatus.PENDING and not j.cancel_requested for j in b.jobs)]
        if ids:
            self._recovery_task = asyncio.create_task(self._resume_batches(ids))
        return len(ids)

    def start_retry_supervisor(self, *, interval_seconds: int = 15) -> bool:
        """Start a lightweight backend-owned dispatcher for durable retry jobs."""
        self._loop = asyncio.get_running_loop()
        if self._retry_supervisor_task and not self._retry_supervisor_task.done():
            return False
        self.retry_poll_interval_seconds = max(5, min(60, int(interval_seconds)))
        self._retry_supervisor_task = asyncio.create_task(
            self._retry_supervisor_loop(), name="dvp-ytdlp-retry-supervisor")
        log.info("Supervisor retry yt-dlp aktif; pemeriksaan antrean setiap %ss.",
                 self.retry_poll_interval_seconds)
        return True

    async def stop_retry_supervisor(self) -> None:
        task = self._retry_supervisor_task
        self._retry_supervisor_task = None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _retry_supervisor_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.retry_poll_interval_seconds)
                try:
                    network_online = await asyncio.to_thread(self._network_ready_for_retry)
                    self._dispatch_due_retries(network_online=network_online)
                except Exception:
                    log.exception("Pemeriksaan antrean retry yt-dlp gagal; pemeriksaan berikutnya tetap dijadwalkan.")
        except asyncio.CancelledError:
            raise

    def _network_ready_for_retry(self) -> bool:
        """Read a fresh connectivity snapshot; probe only when the watchdog is stale."""
        if not any(job.status == JobStatus.RETRY_WAIT and job.retry_reason == "transient_network"
                   for batch in self.batches.values() for job in batch.jobs):
            return False
        try:
            from ..services import network_guard
            state = network_guard.status()
            checked_at = float(state.get("checked_at") or 0)
            if checked_at and time.time() - checked_at <= 90:
                return bool(state.get("online"))
            # Probe in a worker thread. The four endpoint checks are bounded and
            # must not stall the FastAPI event loop or local processing.
            fresh = network_guard.probe_once()
            return bool(fresh.get("online"))
        except Exception:
            return False

    def _dispatch_due_retries(self, *, network_online: bool = False) -> int:
        """Move due retry jobs back to pending and start them without blocking the supervisor."""
        now = time.time()
        dispatched = 0
        for batch in self.batches.values():
            if batch.cancel_requested:
                continue
            due = [job for job in batch.jobs
                   if job.status == JobStatus.RETRY_WAIT and not job.cancel_requested
                   and ((job.retry_at is not None and float(job.retry_at) <= now)
                        or (network_online and job.retry_reason == "transient_network"))]
            if not due:
                continue
            for job in due:
                job.status = JobStatus.PENDING
                job.retry_at = None
                job.retry_reason = None
                job.error = "Waktu retry tercapai; melanjutkan unduhan dan file parsial."
                job.updated_at = _now()
            self.save(batch)
            self.start(batch, due)
            dispatched += len(due)
        return dispatched

    def _retry_delay_seconds(self, job: Job, provider_delay: int | None = None) -> int:
        if provider_delay is not None:
            return max(15, min(self.retry_max_delay_seconds, int(provider_delay)))
        exponent = max(0, min(int(job.attempts or 1) - 1, 8))
        return min(self.retry_max_delay_seconds, self.retry_base_delay_seconds * (2 ** exponent))

    async def _schedule_retry(self, batch: Batch, job: Job, error: str,
                              provider_delay: int | None = None) -> None:
        delay = self._retry_delay_seconds(job, provider_delay)
        reason = "provider_cooldown" if provider_delay is not None else "transient_network"
        due_at = time.time() + delay
        message = (f"{error} — retry otomatis dijadwalkan dalam {delay // 60} menit "
                   f"({delay} detik). File .part dipertahankan.")
        await self._set_status(batch, job, JobStatus.RETRY_WAIT, error=message,
                               retry_at=due_at, retry_reason=reason, speed=None, eta=None)

    async def _resume_batches(self, ids: list[str]):
        for bid in ids:
            batch = self.batches.get(bid)
            if not batch or batch.cancel_requested or self._tasks.get(bid):
                continue
            selected = [j for j in batch.jobs if j.status == JobStatus.PENDING and not j.cancel_requested]
            if not selected:
                continue
            try:
                validate_output_dir(batch.output_dir)
            except FolderError as exc:
                log.warning("Pemulihan unduhan %s menunggu folder tujuan: %s", batch.id, exc)
                continue
            self.start(batch, selected)
            await self.wait(bid)

    async def _notify(self, batch: Batch, job: Job | None = None, kind: str = "job") -> None:
        if not self.notifier:
            return
        msg: dict[str, Any] = {"type": kind, "batch_id": batch.id, "summary": batch.summary(),
                               "status": batch.status}
        if job is not None:
            msg["job"] = job.to_dict()
        try:
            await self.notifier(batch.id, msg)
        except Exception as exc:  # pragma: no cover
            log.debug("Gagal mengirim notifikasi: %s", exc)

    async def _set_status(self, batch: Batch, job: Job, status: JobStatus, **fields) -> None:
        job.status = status
        for k, v in fields.items():
            setattr(job, k, v)
        job.updated_at = _now()
        if status in FINAL_STATUSES:
            job.finished_at = job.updated_at
            job.speed = None
            job.eta = None
            job.retry_at = None
            job.retry_reason = None
        else:
            job.finished_at = None
        self.save(batch)
        await self._notify(batch, job)
        if status == JobStatus.FAILED:
            # Persist a concise alert for Telegram's retrying outbox. Never send
            # from the downloader worker itself; a network outage must not block it.
            try:
                from ..services.reporting_service import enqueue_event
                await asyncio.to_thread(
                    enqueue_event, 'download_failed', 'Unduhan gagal',
                    f"Batch: {batch.id} · Video: {job.base_name[:160]} · Percobaan: {job.attempts}\nAlasan: {str(job.error or 'Tidak diketahui')[:900]}",
                    f"download:{batch.id}:{job.id}:failed")
            except Exception as exc:
                log.debug('Telegram failure event tidak dapat diantrikan: %s', type(exc).__name__)
        if batch.summary()["finished"]:
            self._cleanup_staging(batch)

    def _progress_threadsafe(self, batch: Batch, job: Job, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_emit.get(job.id, 0) < 0.3:
            return
        self._last_emit[job.id] = now
        job.updated_at = _now()
        if self._loop is not None and self.notifier is not None:
            asyncio.run_coroutine_threadsafe(self._notify(batch, job), self._loop)

    def staging_dir(self, batch: Batch) -> Path:
        # Folder sementara di dalam folder tujuan → pemindahan akhir cukup rename (cepat, satu drive).
        return Path(batch.output_dir) / STAGING_DIRNAME / batch.id

    def _cleanup_staging(self, batch: Batch) -> None:
        """Hapus folder sementara jika tidak ada lagi sisa unduhan (file .part disimpan untuk resume)."""
        staging = self.staging_dir(batch)
        try:
            if staging.exists() and not any(staging.iterdir()):
                staging.rmdir()
            parent = staging.parent
            if parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass

    # ------------------------------------------------------------ public API
    def create_batch(
        self,
        entries: list[dict],
        *,
        output_dir: str,
        quality: int = 1080,
        parallel: int = 3,
        conflict_behavior: str = "rename",
        report_date: str | None = None,
        note: str | None = None,
        create_dir: bool = False,
    ) -> Batch:
        if quality not in (0, 480, 720, 1080):
            raise BatchError("Kualitas harus Terbaik tersedia, 480, 720, atau 1080")
        parallel = max(1, min(int(parallel), self.max_parallel))
        if conflict_behavior not in CONFLICT_BEHAVIORS:
            raise BatchError("conflict_behavior harus rename, skip, atau replace")
        if not entries:
            raise BatchError("Tidak ada entri untuk diproses.")
        try:
            folder = validate_output_dir(output_dir, create=create_dir)
        except FolderError as exc:
            raise BatchError(f"Folder tujuan tidak valid: {exc}", exc.status) from exc

        prepared, errors = [], []
        for i, e in enumerate(entries, start=1):
            check = check_youtube_url(e.get("url") or e.get("url_original") or "")
            if not check.valid:
                errors.append(f"Entri {e.get('index', i)}: {check.error}")
                continue
            base = sanitize_filename(str(e.get("filename") or "").removesuffix(".mp4"))
            prepared.append((e, check.normalized, base))
        if errors:
            raise BatchError("URL tidak valid — " + "; ".join(errors[:10]), 422)

        batch_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        meta_keys = ["location", "date", "time", "timezone", "weather", "wave_height", "wave_direction",
                     "traffic", "traffic_engineering", "notes", "url_original", "video_id", "raw_block",
                     "canonical_title", "canonical_title_complete", "recognition_status",
                     "event_date_source", "monitoring_recognition", "original_youtube_title",
                     "channel_title", "description", "source_url", "node_keywords", "filename_manual"]
        jobs = [
            Job(id=uuid.uuid4().hex[:12], batch_id=batch_id, index=idx, url=url, base_name=base,
                metadata={k: e.get(k) for k in meta_keys})
            for idx, ((e, url, _), base) in enumerate(
                zip(prepared, make_unique([p[2] for p in prepared])), start=1)
        ]
        batch = Batch(
            id=batch_id, created_at=_now(), quality=quality, parallel=parallel, output_dir=str(folder),
            conflict_behavior=conflict_behavior, jobs=jobs, report_date=report_date, note=note,
        )
        self.batches[batch.id] = batch
        self.save(batch)
        log.info("Batch %s dibuat: %d video, %dp, paralel %d, tujuan %s",
                 batch.id, len(jobs), quality, parallel, folder)
        return batch

    def start(self, batch: Batch, jobs: list[Job] | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        batch.cancel_requested = False
        if batch.id not in self._sems:
            self._sems[batch.id] = asyncio.Semaphore(batch.parallel)
        if self._save_lock is None:
            self._save_lock = asyncio.Lock()
        tasks = self._tasks.setdefault(batch.id, set())
        for job in jobs if jobs is not None else batch.jobs:
            if job.status in FINAL_STATUSES:
                continue
            self._cancel_events[job.id] = threading.Event()
            t = asyncio.create_task(self._run_job(batch, job))
            tasks.add(t)
            t.add_done_callback(tasks.discard)

    async def wait(self, batch_id: str) -> None:
        """Menunggu semua task batch selesai (dipakai pada pengujian)."""
        while self._tasks.get(batch_id):
            await asyncio.gather(*list(self._tasks[batch_id]), return_exceptions=True)

    async def cancel_batch(self, batch_id: str) -> Batch:
        batch = self.get(batch_id)
        batch.cancel_requested = True
        for job in batch.jobs:
            if job.status in FINAL_STATUSES:
                continue
            job.cancel_requested = True
            self._job_event(job).set()
            self.save(batch)
            if job.status in (JobStatus.PENDING, JobStatus.RETRY_WAIT):
                await self._set_status(batch, job, JobStatus.CANCELLED, error="Dibatalkan oleh pengguna")
        self.save(batch)
        await self._notify(batch, kind="batch")
        log.info("Batch %s dibatalkan", batch_id)
        return batch

    async def cancel_job(self, batch_id: str, job_id: str) -> Job:
        batch = self.get(batch_id)
        job = self._find_job(batch, job_id)
        if job.status not in FINAL_STATUSES:
            job.cancel_requested = True
            self.save(batch)
            self._job_event(job).set()
            if job.status in (JobStatus.PENDING, JobStatus.RETRY_WAIT):
                await self._set_status(batch, job, JobStatus.CANCELLED, error="Dibatalkan oleh pengguna")
        return job

    async def retry(self, batch_id: str, job_ids: list[str] | None = None) -> list[Job]:
        batch = self.get(batch_id)
        try:
            validate_output_dir(batch.output_dir)
        except FolderError as exc:
            raise BatchError(f"Folder tujuan tidak tersedia: {exc}", exc.status) from exc
        selected = [j for j in batch.jobs if j.status in (JobStatus.FAILED, JobStatus.CANCELLED)
                    and (job_ids is None or j.id in job_ids)]
        for job in selected:
            job.status = JobStatus.PENDING
            job.cancel_requested = False
            job.publish_intent = None
            job.error = None
            job.note = None
            job.finished_at = None
            job.download_progress = 0.0
            job.retry_at = None
            job.retry_reason = None
            job.updated_at = _now()
        self.save(batch)
        self.start(batch, selected)
        await self._notify(batch, kind="batch")
        log.info("Batch %s: mengulang %d pekerjaan", batch_id, len(selected))
        return selected

    @staticmethod
    def _find_job(batch: Batch, job_id: str) -> Job:
        for j in batch.jobs:
            if j.id == job_id:
                return j
        raise BatchError("Pekerjaan tidak ditemukan", 404)

    # -------------------------------------------------------------- worker
    async def _run_job(self, batch: Batch, job: Job) -> None:
        try:
            await self._process(batch, job, self._job_event(job))
        except Exception as exc:  # pengaman: error satu job tidak menghentikan batch
            log.exception("[%s] #%d error tak terduga", batch.id, job.index)
            await self._set_status(batch, job, JobStatus.FAILED, error=f"Kesalahan internal: {exc}")

    async def _cancellable_sleep(self, seconds: float, ev: threading.Event) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if ev.is_set():
                return False
            await asyncio.sleep(min(0.25, max(0.0, end - time.monotonic())))
        return not ev.is_set()

    async def _process(self, batch: Batch, job: Job, cancel_ev: threading.Event) -> None:
        async with self._sems[batch.id]:
            if cancel_ev.is_set() or job.status == JobStatus.CANCELLED:
                if job.status != JobStatus.CANCELLED:
                    await self._set_status(batch, job, JobStatus.CANCELLED, error="Dibatalkan oleh pengguna")
                return

            from ..services import multipc
            if not multipc.allows(*(job.metadata.get(k) for k in ("location", "location_name", "node_key", "node_name"))):
                await self._set_status(batch, job, JobStatus.CANCELLED, error="Multi-PC: lokasi dimiliki PC lain; dapat diulang setelah perubahan assignment.")
                return

            folder = _job_output_folder(batch, job)
            if batch.conflict_behavior == "skip":
                existing = find_existing(folder, job.base_name)
                if existing is None:
                    # Read-only compatibility check for files published before the
                    # node/day layout was introduced. New files always use node/day.
                    existing = find_existing(Path(batch.output_dir), job.base_name)
                if existing is not None:
                    await self._set_status(
                        batch, job, JobStatus.SKIPPED, output_path=str(existing), final_filename=existing.name,
                        file_size=existing.stat().st_size, note="File dengan nama sama sudah ada; dilewati.",
                        error=None,
                    )
                    record_video(existing, job.metadata, batch_id=batch.id, job_id=job.id,
                                 report_date=batch.report_date)
                    _register_shared_media(existing, job.metadata, batch.id, job.id, batch.report_date)
                    log.info("[%s] #%d dilewati, sudah ada: %s", batch.id, job.index, existing.name)
                    return

            staging = self.staging_dir(batch)
            max_attempts = self.download_retries + 1
            for attempt in range(1, max_attempts + 1):
                job.attempts += 1
                job.retry_at = None
                job.retry_reason = None
                job.started_at = job.started_at or _now()
                await self._set_status(batch, job, JobStatus.DOWNLOADING, error=None)

                def on_progress(p: ProgressInfo, _job=job) -> None:
                    try:
                        from ..services.process_control import wait_if_resumed
                        if not wait_if_resumed(stop_event=cancel_ev):
                            return
                    except Exception:
                        pass
                    if p.stage == "processing":
                        if _job.status != JobStatus.PROCESSING:
                            _job.status = JobStatus.PROCESSING
                            _job.speed = _job.eta = None
                            self._progress_threadsafe(batch, _job, force=True)
                        return
                    _job.status = JobStatus.DOWNLOADING
                    if p.percent is not None:
                        _job.download_progress = round(p.percent, 1)
                    _job.downloaded_bytes = p.downloaded_bytes
                    _job.total_bytes = p.total_bytes
                    _job.speed = p.speed
                    _job.eta = p.eta
                    self._progress_threadsafe(batch, _job)

                log.info("[%s] #%d mulai unduh (percobaan %d): %s", batch.id, job.index, attempt, job.url)
                try:
                    def _download_with_global_admission():
                        from ..core.uaip.download_admission import slot as download_slot, DownloadAdmissionStopped
                        try:
                            from zoneinfo import ZoneInfo
                            event_date=str((job.metadata or {}).get("date") or batch.report_date or "")[:10]
                            today=datetime.now(ZoneInfo("Asia/Jakarta")).date().isoformat()
                            priority=90 if event_date==today else (35 if event_date and event_date<today else 55)
                            with download_slot(stop_event=cancel_ev, role="batch_download",priority=priority):
                                return self.downloader.download(job.url, staging, job.base_name, batch.quality,
                                                                on_progress, cancel_ev)
                        except DownloadAdmissionStopped as exc:
                            raise DownloadCancelledError(str(exc)) from exc
                    result = await asyncio.to_thread(_download_with_global_admission)
                except DownloadCancelledError:
                    await self._set_status(batch, job, JobStatus.CANCELLED, error="Dibatalkan oleh pengguna")
                    log.info("[%s] #%d dibatalkan", batch.id, job.index)
                    return
                except DownloadFailedError as exc:
                    log.warning("[%s] #%d gagal unduh: %s", batch.id, job.index, exc)
                    if exc.retryable:
                        await self._schedule_retry(batch, job, str(exc), exc.retry_after_seconds)
                        return
                    await self._set_status(batch, job, JobStatus.FAILED, error=str(exc))
                    return
                except Exception as exc:  # retry juga error runtime tak terduga selama fase download
                    log.exception("[%s] #%d error downloader tak terduga (percobaan %d)", batch.id, job.index, attempt)
                    from .ytdlp import translate_error, _youtube_retry_policy
                    message, retryable = translate_error(str(exc))
                    retryable, provider_delay = _youtube_retry_policy(str(exc), retryable)
                    if retryable and not cancel_ev.is_set():
                        await self._schedule_retry(batch, job, message, provider_delay)
                        return
                    await self._set_status(batch, job, JobStatus.FAILED, error=f"Kesalahan downloader: {exc}")
                    return

                # Persist authoritative metadata returned by yt-dlp for per-video recognition.
                # Keep the original YouTube title separate from the standardized local filename.
                downloaded_metadata = {
                    "original_youtube_title": result.title,
                    "channel_title": result.channel_title,
                    "description": result.description,
                    "source_url": result.source_url or job.url,
                }
                job.metadata.update({key: value for key, value in downloaded_metadata.items() if value})
                # One canonical metadata pass before the physical file is published.
                # The event condition is reconciled from SQLite when an exact node/date/time
                # report row exists; it is never left as a synthetic "waiting for AI" label.
                try:
                    from ..services.metadata_normalization import enrich_monitoring_metadata
                    from .naming import build_base_name
                    job.metadata = enrich_monitoring_metadata(job.metadata, lookup_database=True)
                    if not job.metadata.get("filename_manual"):
                        job.base_name = build_base_name(
                            job.metadata.get("event_date") or job.metadata.get("date"),
                            job.metadata.get("event_time") or job.metadata.get("time"),
                            job.metadata.get("location_name") or job.metadata.get("location"),
                            job.metadata.get("traffic_condition") or job.metadata.get("traffic"),
                        )
                    job.metadata["standard_filename"] = f"{job.base_name}.{str(result.ext or 'mp4').lstrip('.').lower()}"
                    job.metadata["standard_filename_status"] = "applied_before_publish"
                    job.metadata["standard_filename_schema"] = "rev13511_eventdate_eventtime_transportnode_traffic"
                    # Event date may only become reliable after yt-dlp metadata and
                    # the local reporting database have been reconciled.
                    folder = _job_output_folder(batch, job, job.metadata)
                except Exception as naming_exc:
                    log.warning("Normalisasi nama unduhan memakai nama aman sebelumnya (%s): %s", job.id, naming_exc)

                # Metadata event kadang baru dapat dipastikan setelah yt-dlp dan
                # reporting DB selesai direkonsiliasi. Untuk mode skip, lakukan
                # pemeriksaan kedua pada folder node/day final sebelum publikasi.
                if batch.conflict_behavior == "skip":
                    existing = find_existing(folder, job.base_name)
                    if existing is not None:
                        try:
                            Path(result.path).unlink(missing_ok=True)  # only this job's staging file
                        except OSError:
                            pass
                        await self._set_status(
                            batch, job, JobStatus.SKIPPED, output_path=str(existing),
                            final_filename=existing.name, file_size=existing.stat().st_size,
                            note="File dengan nama sama sudah ada di folder simpul/tanggal; unduhan duplikat dilewati.",
                            error=None,
                        )
                        record_video(existing, job.metadata, batch_id=batch.id, job_id=job.id,
                                     report_date=batch.report_date)
                        _register_shared_media(existing, job.metadata, batch.id, job.id, batch.report_date)
                        return

                # Pindahkan dari folder sementara ke folder tujuan dengan aturan konflik nama.
                job.status = JobStatus.PROCESSING
                assert self._save_lock is not None
                async with self._save_lock:
                    folder.mkdir(parents=True, exist_ok=True)
                    final = resolve_final_path(folder, job.base_name, result.ext, batch.conflict_behavior)
                    replaced = final.exists()
                    # Persist intent before publishing. A crash after rename is reconcilable
                    # without decoding or re-downloading the already completed file.
                    with Path(result.path).open("r+b") as completed_media:
                        os.fsync(completed_media.fileno())
                    job.publish_intent = {"final": str(final), "staged": str(result.path),
                                          "identity": self._file_identity(Path(result.path))}
                    self.save(batch)
                    try:
                        os.replace(result.path, final)
                    except OSError:
                        try:
                            shutil.move(str(result.path), str(final))
                        except OSError as exc:
                            await self._set_status(
                                batch, job, JobStatus.FAILED,
                                error=f"Video terunduh tetapi gagal disimpan ke folder tujuan: {exc}",
                            )
                            return
                note = None
                if final.stem != job.base_name:
                    note = f"Nama sudah dipakai, disimpan sebagai {final.name}"
                elif replaced:
                    note = "File lama dengan nama sama ditimpa."
                size = final.stat().st_size
                await self._set_status(
                    batch, job, JobStatus.SUCCESS, output_path=str(final), final_filename=final.name,
                    ext=result.ext, file_size=size, download_progress=100.0, downloaded_bytes=size,
                    total_bytes=size, note=note, error=None,
                )
                record_video(final, job.metadata, batch_id=batch.id, job_id=job.id, report_date=batch.report_date)
                _register_shared_media(final, job.metadata, batch.id, job.id, batch.report_date)
                log.info("[%s] #%d tersimpan: %s (%d byte)", batch.id, job.index, final, size)
                return
