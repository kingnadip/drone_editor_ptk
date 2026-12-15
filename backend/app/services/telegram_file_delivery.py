"""Operator-confirmed delivery of finished DVP videos to a configured Telegram group."""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

from ..core.config import paths

MAX_FILE_BYTES = 1024 * 1024 * 1024

def _allowed_roots() -> list[Path]:
    return [Path(paths.exports).resolve(), Path(paths.compiler_results).resolve(), Path(paths.trimmer_results).resolve()]

def _safe_video_path(value: str | Path) -> Path:
    original = Path(value).expanduser()
    if original.is_symlink():
        raise ValueError("File hasil ekspor tidak boleh berupa symlink.")
    candidate = original.resolve(strict=True)
    if not candidate.is_file() or candidate.suffix.lower() not in {".mp4", ".mov"}:
        raise ValueError("Pilih video MP4/MOV yang sudah selesai diekspor.")
    if not any(candidate.is_relative_to(base) for base in _allowed_roots()):
        raise ValueError("File harus berasal dari folder hasil ekspor resmi Drone Video Platform.")
    if candidate.stat().st_size <= 0:
        raise ValueError("File video kosong.")
    return candidate

def _jobs_dir() -> Path:
    path = Path(paths.data) / "social" / "telegram" / "jobs"
    path.mkdir(parents=True, exist_ok=True)
    return path

def _job_path(job_id: str) -> Path:
    if not re.fullmatch(r"tg-[a-f0-9]{20}", str(job_id or "")):
        raise ValueError("Job ID Telegram tidak valid.")
    return _jobs_dir() / f"{job_id}.json"

def _write_job(job: dict) -> None:
    path = _job_path(str(job["job_id"]))
    temp = path.with_suffix(".partial")
    temp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)

def list_files(limit: int = 50) -> list[dict]:
    found = []
    seen = set()
    for base in _allowed_roots():
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            try:
                if path.suffix.lower() not in {".mp4", ".mov"} or path.is_symlink():
                    continue
                resolved = path.resolve(strict=True)
                if resolved in seen or not resolved.is_file() or resolved.stat().st_size <= 0:
                    continue
                seen.add(resolved)
                stat = resolved.stat()
                found.append({"path": str(resolved), "filename": resolved.name, "size_bytes": stat.st_size,
                              "modified_at": stat.st_mtime, "folder": resolved.parent.name})
            except OSError:
                continue
    found.sort(key=lambda row: row["modified_at"], reverse=True)
    return found[:max(1, min(200, int(limit)))]

def list_jobs(limit: int = 30) -> list[dict]:
    rows = []
    directory = _jobs_dir()
    for path in sorted(directory.glob("tg-*.json"), key=lambda item: item.stat().st_mtime, reverse=True)[:max(1, min(100, int(limit)))]:
        try:
            rows.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return rows

def status() -> dict:
    from . import telegram_alerts
    tele = telegram_alerts.status()
    return {"configured": bool(tele.get("configured")), "enabled": bool(tele.get("enabled")),
            "group_target_configured": bool(tele.get("group_target_configured")),
            "target_count": int(tele.get("target_count") or 0),
            "max_file_bytes": MAX_FILE_BYTES, "large_file_part_bytes": 40 * 1024 * 1024,
            "delivery_target": "configured_group_only"}

def send_file_to_group(file_path: str, *, confirm_send: bool) -> dict:
    if not confirm_send:
        raise ValueError("Konfirmasi operator wajib sebelum mengirim file ke grup Telegram.")
    path = _safe_video_path(file_path)
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError("Pengiriman Telegram dibatasi 1 GiB per file. Kompres atau ekspor ulang video lebih kecil.")
    from . import telegram_alerts, reporting_service
    tele = telegram_alerts.status()
    if not tele.get("enabled") or not tele.get("group_target_configured"):
        raise ValueError("Bot Telegram aktif dan tujuan grup wajib dikonfigurasi terlebih dahulu.")
    job_id = "tg-" + uuid.uuid4().hex[:20]
    job = {"job_id": job_id, "status": "sending", "stage": "Mengirim file ke grup Telegram",
           "filename": path.name, "file_path": str(path), "size_bytes": size,
           "created_at": time.time(), "updated_at": time.time(), "parts": max(1, (size + 40 * 1024 * 1024 - 1) // (40 * 1024 * 1024))}
    _write_job(job)
    ok, reason = reporting_service._send_bundle_telegram(
        str(path), f"DVP · HASIL EKSPOR · {path.name} · Job {job_id}", group_only=True)
    job.update({"status": "sent" if ok else "failed", "stage": "Terkirim ke grup Telegram" if ok else "Pengiriman Telegram gagal",
                "reason": reason, "sent_at": time.time() if ok else None, "updated_at": time.time()})
    _write_job(job)
    try:
        telegram_alerts.enqueue_message(
            f"DVP · FILE TELEGRAM {'BERHASIL' if ok else 'GAGAL'}\nFile: {path.name}\nUkuran: {size} byte\nBagian: {job['parts']}\nJob: {job_id}\nAlasan: {reason or '—'}",
            dedupe_key=f"telegram-file-delivery:{job_id}")
    except Exception:
        pass
    return {key: job.get(key) for key in ("job_id", "status", "stage", "filename", "size_bytes", "parts", "reason", "sent_at")}
