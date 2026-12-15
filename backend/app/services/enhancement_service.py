"""Natural, non-destructive video enhancement previews.

The original source is never overwritten. A generated MP4 is stored as a derivative;
operators explicitly choose Original or Enhanced before analysis starts.
"""
from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from ..core.config import paths
from ..database import db
from . import video_service
from .timeline_service import NotFound, ValidationError

_PREVIEW_ID = re.compile(r"^[a-f0-9]{24}$")
PROFILE = "natural-v2"
TARGET_HEIGHT = 720


def _preview_root() -> Path:
    p = paths.temporary / "enhancement_previews"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _manifest_path(preview_id: str) -> Path:
    if not _PREVIEW_ID.fullmatch(str(preview_id or "")):
        raise NotFound("Preview enhancement tidak ditemukan.")
    return _preview_root() / f"{preview_id}.json"


def _load_manifest(preview_id: str) -> dict[str, Any]:
    p = _manifest_path(preview_id)
    if not p.is_file():
        raise NotFound("Preview enhancement tidak ditemukan atau cache telah dibersihkan.")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NotFound("Metadata preview enhancement tidak valid.") from exc
    if data.get("preview_id") != preview_id:
        raise NotFound("Identitas preview tidak cocok.")
    return data


def _item_status(video_id: int) -> str | None:
    row = db.query_one("SELECT status FROM batch_items WHERE video_id=? ORDER BY id DESC LIMIT 1", (video_id,))
    return row.get("status") if row else None


def _ensure_editable(video: dict) -> None:
    batch = db.get("batches", int(video["batch_id"]))
    if not batch:
        raise NotFound("Batch video tidak ditemukan.")
    if batch.get("status") in ("queued", "running"):
        raise ValidationError("Jeda batch terlebih dahulu sebelum membuat atau memilih enhancement.")
    status = _item_status(int(video["id"]))
    if status in ("analyzing", "processing"):
        raise ValidationError("Video sedang dianalisis/diproses. Tunggu hingga proses selesai.")
    count = db.scalar("SELECT COUNT(*) FROM candidate_segments WHERE video_id=? AND deleted=0", (video["id"],)) or 0
    if count:
        raise ValidationError("Video ini sudah memiliki kandidat analisis. Gunakan video sumber yang belum dianalisis untuk memilih enhancement, agar hasil analisis lama tidak tertukar.")


def _original_source(video: dict) -> str:
    meta = video.get("metadata") or {}
    enhancement = meta.get("enhancement") if isinstance(meta, dict) else None
    candidate = enhancement.get("original_path") if isinstance(enhancement, dict) else None
    path = str(candidate or video.get("path") or "")
    if not path or not os.path.isfile(path):
        raise ValidationError("File video asli tidak ditemukan. Periksa kembali lokasi sumber.")
    return path


def create_preview(video_id: int) -> dict[str, Any]:
    video = db.get("source_videos", int(video_id))
    if not video:
        raise NotFound("Video tidak ditemukan.")
    _ensure_editable(video)
    source = _original_source(video)
    source_info = video_service.probe(source)
    height = int(source_info.get("height") or 0)
    if height < 2:
        raise ValidationError("Resolusi video tidak dapat dibaca; preview enhancement dibatalkan.")

    preview_id = secrets.token_hex(12)
    out_dir = paths.data / "enhanced" / f"batch_{int(video['batch_id']):04d}"
    out_dir.mkdir(parents=True, exist_ok=True)
    output = out_dir / f"video_{int(video_id)}_{preview_id}_natural.mp4"
    temp_output = output.with_suffix(".part.mp4")

    filters: list[str] = []
    # Only scale low-resolution derivatives up to 720p; never downscale a source.
    if height < TARGET_HEIGHT:
        filters.append(f"scale=-2:{TARGET_HEIGHT}:flags=lanczos")
    # Very light denoising. Keep texture and original colour; no generative fill,
    # face/object synthesis, heavy grading, or invented detail.
    if height < 480:
        filters.append("hqdn3d=0.35:0.35:0.50:0.50")
    elif height < 1080:
        filters.append("hqdn3d=0.22:0.22:0.32:0.32")
    else:
        filters.append("hqdn3d=0.12:0.12:0.20:0.20")
    # Apply only a subtle unsharp mask to mildly soft footage. Strong blur is
    # not recoverable by sharpening; in that case preserve the source without halos.
    cap = cv2.VideoCapture(source)
    sharpness_samples = []
    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        for fraction in (0.15, 0.50, 0.85):
            if total_frames > 0:
                cap.set(cv2.CAP_PROP_POS_FRAMES, min(total_frames - 1, int(total_frames * fraction)))
            ok, frame = cap.read()
            if ok and frame is not None:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                sharpness_samples.append(float(cv2.Laplacian(gray, cv2.CV_64F).var()))
    finally:
        cap.release()
    median_sharpness = float(np.median(sharpness_samples)) if sharpness_samples else None
    sharpen_applied = median_sharpness is not None and 35.0 <= median_sharpness < 160.0
    if sharpen_applied:
        filters.append("unsharp=5:5:0.18:3:3:0.0")
    vf = ",".join(filters) if filters else "null"

    cmd = [video_service.ffmpeg_exe(), "-y", "-hide_banner", "-v", "error", "-i", source,
           "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-vf", vf,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(temp_output)]
    try:
        result = video_service.run_cmd(cmd, timeout=1800)
        if result.returncode != 0 or not temp_output.is_file() or temp_output.stat().st_size < 1024:
            detail = (result.stderr or "FFmpeg tidak menghasilkan file preview.").strip()[:700]
            raise RuntimeError(detail)
        os.replace(temp_output, output)
        enhanced_info = video_service.probe(str(output))
    except Exception as exc:  # noqa: BLE001
        try:
            temp_output.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            output.unlink(missing_ok=True)
        except OSError:
            pass
        raise ValidationError(f"Pembuatan preview enhancement gagal: {exc}") from exc

    manifest = {
        "preview_id": preview_id,
        "video_id": int(video_id),
        "batch_id": int(video["batch_id"]),
        "original_path": source,
        "enhanced_path": str(output.resolve()),
        "source_mtime": os.path.getmtime(source),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "profile": PROFILE,
        "filters": vf,
        "sharpness_laplacian_median": median_sharpness,
        "sharpen_applied": sharpen_applied,
        "original_info": source_info,
        "enhanced_info": enhanced_info,
    }
    _manifest_path(preview_id).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "preview_id": preview_id,
        "video_id": int(video_id),
        "profile": PROFILE,
        "note": "Enhancement natural: upscaling terukur untuk sumber rendah dan denoise sangat ringan. Tidak ada generative fill atau detail sintetis.",
        "original_url": f"/api/enhancement/previews/{preview_id}/original",
        "enhanced_url": f"/api/enhancement/previews/{preview_id}/enhanced",
        "original": {k: source_info.get(k) for k in ("width", "height", "fps", "duration", "size_bytes")},
        "enhanced": {k: enhanced_info.get(k) for k in ("width", "height", "fps", "duration", "size_bytes")},
        "filters": vf,
        "quality_assessment": {"laplacian_variance_median": median_sharpness,
                               "mild_sharpen_applied": sharpen_applied,
                               "note": "Severe blur tidak dipertajam agresif; detail yang tidak terekam tidak dapat dipulihkan."},
    }


def preview_path(preview_id: str, kind: str) -> str:
    manifest = _load_manifest(preview_id)
    if kind == "original":
        path = manifest.get("original_path")
    elif kind == "enhanced":
        path = manifest.get("enhanced_path")
    else:
        raise NotFound("Varian preview tidak dikenal.")
    if not path or not os.path.isfile(path):
        raise NotFound("File preview tidak tersedia.")
    return str(path)


def select_preview(video_id: int, preview_id: str, use_enhanced: bool) -> dict:
    video = db.get("source_videos", int(video_id))
    if not video:
        raise NotFound("Video tidak ditemukan.")
    _ensure_editable(video)
    manifest = _load_manifest(preview_id)
    if int(manifest.get("video_id", -1)) != int(video_id):
        raise ValidationError("Preview bukan milik video ini.")
    original_path = str(manifest.get("original_path") or "")
    enhanced_path = str(manifest.get("enhanced_path") or "")
    if not os.path.isfile(original_path):
        raise ValidationError("File asli tidak lagi tersedia; perubahan tidak diterapkan.")
    if use_enhanced and not os.path.isfile(enhanced_path):
        raise ValidationError("File hasil enhancement tidak ditemukan.")
    # Avoid accepting a preview based on another source file after a relink/replace.
    if os.path.getmtime(original_path) != float(manifest.get("source_mtime") or -1):
        raise ValidationError("File sumber berubah setelah preview dibuat. Buat preview baru terlebih dahulu.")

    current_meta = video.get("metadata") or {}
    if not isinstance(current_meta, dict):
        current_meta = {}
    original_info = manifest.get("original_info") or {}
    enhanced_info = manifest.get("enhanced_info") or {}
    chosen_path = enhanced_path if use_enhanced else original_path
    chosen_info = enhanced_info if use_enhanced else original_info
    enhancement_meta = {
        "profile": manifest.get("profile", PROFILE),
        "original_path": original_path,
        "enhanced_path": enhanced_path,
        "selected": "enhanced" if use_enhanced else "original",
        "created_at": manifest.get("created_at"),
        "selected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "filters": manifest.get("filters"),
        "synthetic_detail": False,
    }
    current_meta["enhancement"] = enhancement_meta
    db.update("source_videos", int(video_id), {
        "path": chosen_path,
        "size_bytes": chosen_info.get("size_bytes") or os.path.getsize(chosen_path),
        "duration": chosen_info.get("duration"),
        "width": chosen_info.get("width"),
        "height": chosen_info.get("height"),
        "fps": chosen_info.get("fps"),
        "codec": chosen_info.get("codec"),
        "audio_codec": chosen_info.get("audio_codec"),
        "metadata_json": current_meta,
    })
    db.execute("UPDATE batch_items SET status='waiting', progress=0, stage=?, candidate_count=0, error=NULL WHERE video_id=?",
               ("Enhanced natural dipilih" if use_enhanced else "File original dipilih", int(video_id)))
    return {
        "video": db.get("source_videos", int(video_id)),
        "selected": enhancement_meta["selected"],
        "filename": video.get("filename"),
        "path": chosen_path,
        "original_path": original_path,
        "enhanced_path": enhanced_path,
        "notice": "File asli tetap dipertahankan; versi terpilih digunakan untuk analisis berikutnya.",
    }
