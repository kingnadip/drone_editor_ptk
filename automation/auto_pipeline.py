from __future__ import annotations

import argparse
import importlib.util
import contextlib
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from adobe_workspace import ensure_workspace, output_path_for

ROOT = Path(__file__).resolve().parents[1]
CFG_PATH = Path(__file__).with_name("config.json")
TERMINAL_ITEM_STATES = {"review", "done", "failed", "cancelled"}
TERMINAL_EXPORT_STATES = {"done", "failed", "cancelled"}


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return default


def atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def resolve_path(value: str | Path) -> Path:
    p = Path(value)
    if p.is_absolute():
        return p
    parts=p.parts
    data_root=Path(os.environ.get("ADT_DATA_DIR") or os.environ.get("DVP_DATA_DIR") or (ROOT / "data"))
    log_root=Path(os.environ.get("DVP_LOG_DIR") or (data_root / "logs"))
    if parts and parts[0].casefold()=="data":
        if len(parts)>1 and parts[1].casefold()=="logs":
            return log_root.joinpath(*parts[2:])
        return data_root.joinpath(*parts[1:])
    if parts and parts[0].casefold()=="logs":
        return log_root.joinpath(*parts[1:])
    return ROOT / p


def load_config() -> dict:
    cfg = read_json(CFG_PATH, {}) or {}
    cfg.setdefault("api_base_url", "http://127.0.0.1:8000")
    cfg.setdefault("poll_seconds", 20)
    cfg.setdefault("max_batch_videos", 5)
    cfg.setdefault("processing_interval_minutes", 30)
    cfg.setdefault("max_source_minutes", 720)
    cfg.setdefault("export_retry_count", 3)
    cfg.setdefault("premiere_enabled", True)
    cfg.setdefault("adobe_workspace_root", "adobe/monitoring_projects")
    return cfg


def target_duration(cfg: dict) -> int:
    """Durasi final yang sah: 10–60 detik, kelipatan 5; aman kembali ke 30 jika config salah."""
    try:
        value = int(cfg.get("final_duration_seconds", 30))
    except (TypeError, ValueError):
        value = 30
    if value < 10 or value > 60 or value % 5:
        value = 30
    return value


def request_json(cfg: dict, method: str, endpoint: str, body: dict | None = None, timeout: int = 30):
    url = cfg["api_base_url"].rstrip("/") + endpoint
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else None
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:1500]
        raise RuntimeError(f"API {method} {endpoint} -> HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"API tidak terjangkau ({url}): {exc}") from exc


def ffprobe_path() -> str | None:
    candidates = [ROOT / "tools" / "ffmpeg" / "bin" / "ffprobe.exe", ROOT / "tools" / "ffmpeg" / "bin" / "ffprobe"]
    for p in candidates:
        if p.is_file():
            return str(p)
    return shutil.which("ffprobe")


def ffmpeg_path() -> str | None:
    candidates = [ROOT / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe", ROOT / "tools" / "ffmpeg" / "bin" / "ffmpeg"]
    for p in candidates:
        if p.is_file():
            return str(p)
    return shutil.which("ffmpeg")


def probe_duration(path: str) -> float | None:
    exe = ffprobe_path()
    if not exe:
        return None
    try:
        cp = subprocess.run(
            [exe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=45, check=False,
        )
        if cp.returncode == 0:
            return float(cp.stdout.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def make_logger(cfg: dict) -> logging.Logger:
    log_path = resolve_path(cfg.get("log_file", "data/logs/automation.log"))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("dvp.automation")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(fh)
        logger.addHandler(sh)
    return logger


def state_path(cfg: dict) -> Path:
    return resolve_path(cfg.get("state_file", "data/automation/state.json"))


def load_state(cfg: dict) -> dict:
    state = read_json(state_path(cfg), {}) or {}
    state.setdefault("processed_paths", [])
    state.setdefault("rejected", {})
    state.setdefault("active_batches", [])
    state.setdefault("last_scan", None)
    state.setdefault("last_video_processing_at", None)
    return state


def save_state(cfg: dict, state: dict) -> None:
    state["last_scan"] = datetime.now().isoformat(timespec="seconds")
    atomic_json(state_path(cfg), state)


def norm_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.expandvars(os.path.expanduser(path))))



def retry_failed_downloader_batches(cfg: dict, state: dict, logger: logging.Logger) -> int:
    """Retry failed/cancelled download jobs with capped exponential backoff."""
    try:
        response = request_json(cfg, "GET", "/api/downloader/batches") or {}
    except Exception:
        return 0
    summaries = response.get("batches", []) if isinstance(response, dict) else response
    retry_state = state.setdefault("downloader_retry", {})
    retried = 0
    from datetime import timedelta
    for summary in summaries or []:
        batch_id = str(summary.get("id") or "")
        if not batch_id:
            continue
        item = retry_state.get(batch_id, {})
        next_at = item.get("next_retry_at")
        if next_at:
            try:
                if datetime.fromisoformat(next_at) > datetime.now():
                    continue
            except ValueError:
                pass
        try:
            detail = request_json(cfg, "GET", f"/api/downloader/batches/{batch_id}") or {}
            jobs = detail.get("jobs") or []
            failed_ids = [j.get("id") for j in jobs if j.get("status") in ("failed", "cancelled") and j.get("id")]
            if not failed_ids:
                continue
            attempts = int(item.get("attempts", 0)) + 1
            max_cycles = int(cfg.get("downloader_retry_cycles", 8))
            if attempts > max_cycles:
                continue
            result = request_json(cfg, "POST", f"/api/downloader/batches/{batch_id}/retry", {"job_ids": failed_ids})
            retry_state[batch_id] = {"attempts": attempts,
                                     "next_retry_at": (datetime.now() + timedelta(seconds=min(60 * (2 ** min(attempts, 5)), 1800))).isoformat(timespec="seconds"),
                                     "last_retried": len(failed_ids)}
            retried += int(result.get("retried", 0))
            logger.warning("Downloader batch %s: %s job gagal dijadwalkan ulang (siklus %s/%s).",
                           batch_id, len(failed_ids), attempts, max_cycles)
        except Exception:
            logger.exception("Tidak dapat retry Downloader batch %s.", batch_id)
    return retried


def ensure_project(cfg: dict) -> int:
    project_id = cfg.get("project_id")
    projects = request_json(cfg, "GET", "/api/projects") or []
    if project_id and any(int(p["id"]) == int(project_id) for p in projects):
        return int(project_id)
    if projects:
        return int(projects[0]["id"])
    templates = request_json(cfg, "GET", "/api/templates") or []
    code = cfg.get("fallback_template_code")
    if not any(t.get("code") == code for t in templates):
        code = templates[0]["code"] if templates else None
    if not code:
        raise RuntimeError("Belum ada template lokasi di aplikasi; proyek otomatis tidak dapat dibuat.")
    project = request_json(cfg, "POST", "/api/projects", {
        "name": cfg.get("project_name", "Drone Video Automation"),
        "template_code": code,
        "description": "Proyek default untuk otomasi Downloader → Trimmer → Adobe Premiere.",
    })
    cfg["project_id"] = int(project["id"])
    atomic_json(CFG_PATH, cfg)
    return int(project["id"])


def existing_source_paths(cfg: dict) -> set[str]:
    """Only suppress a source if a finished, valid output already exists.

    An old Trimmer batch alone is not proof of completion: if Windows/Premiere
    stopped halfway, the worker must be allowed to recover that source.
    """
    paths: set[str] = set()
    target = target_duration(cfg)
    output_dirs = [resolve_path(cfg.get("output_subfolder", "adobe/output")),
                   resolve_path(cfg.get("fallback_subfolder", "adobe/fallback"))]
    workspace_root = resolve_path(cfg.get("adobe_workspace_root", "adobe/monitoring_projects"))
    for batch in request_json(cfg, "GET", "/api/batches") or []:
        try:
            items = request_json(cfg, "GET", f"/api/batches/{batch['id']}/items") or []
        except Exception:
            continue
        for item in items:
            src_path = item.get("path")
            if not src_path:
                continue
            completed = False
            final_id = item.get("final_video_id")
            if final_id:
                try:
                    final = request_json(cfg, "GET", f"/api/final-videos/{int(final_id)}")
                    name = final.get("output_filename")
                    candidates = [d / Path(name).name for d in output_dirs if name]
                    if name and workspace_root.is_dir():
                        candidates.extend(workspace_root.glob(f"*/00 Exports/{Path(name).name}"))
                    candidates.extend(Path(e.get("output_path", "")) for e in final.get("exports", [])
                                      if e.get("status") == "done" and e.get("output_path"))
                    for candidate in candidates:
                        duration = probe_duration(str(candidate)) if candidate.is_file() else None
                        if duration is not None and abs(duration - target) <= 0.6 and candidate.stat().st_size > 1024:
                            completed = True
                            break
                except Exception:
                    completed = False
            if completed:
                paths.add(norm_path(src_path))
    return paths


def fresh_downloads(cfg: dict, state: dict, logger: logging.Logger) -> list[dict]:
    known = set(state.get("processed_paths", [])) | existing_source_paths(cfg)
    known |= set((state.get("rejected") or {}).keys())
    fresh: list[dict] = []
    max_seconds = int(cfg.get("max_source_minutes", 720)) * 60
    for download_batch in request_json(cfg, "GET", "/api/integration/downloads") or []:
        for video in download_batch.get("videos") or []:
            path = video.get("path")
            if not video.get("exists") or not path:
                continue
            info = video.get("info") or {}
            # YouTube source-manager downloads are screened in the pending-media
            # loop below; do not mark them known here before local Vision runs.
            if info.get("source_manager_type") == "youtube":
                continue
            key = norm_path(path)
            if key in known or not Path(path).is_file():
                continue
            duration = probe_duration(path)
            if duration is None:
                state.setdefault("rejected", {})[key] = "Durasi tidak dapat dibaca oleh FFprobe; file tidak dikirim ke Trimmer."
                logger.error("Sumber ditolak karena metadata durasi tidak terbaca: %s", path)
                known.add(key)
                continue
            if max_seconds > 0 and duration > max_seconds:
                reason = f"Durasi sumber {duration / 60:.1f} menit melebihi batas {max_seconds / 60:.0f} menit."
                state.setdefault("rejected", {})[key] = reason
                logger.warning("Sumber ditolak: %s — %s", path, reason)
                known.add(key)
                continue
            fresh.append({"path": path, "info": video.get("info") or {}, "source_key": key,
                          "downloader_batch_id": download_batch.get("id"), "job_id": video.get("job_id")})
            known.add(key)
    # Media direct dari API instansi (hanya file yang telah lolos allowlist downloader).
    # File di bawah source_manager/authorized_downloads ikut masuk jalur Trimmer yang sama.
    try:
        for row in request_json(cfg, "GET", "/api/sources/institution/pending") or []:
            if row.get("status") != "downloaded_ready_for_trimmer":
                continue
            path = str(row.get("downloaded_path") or "").strip()
            if not path or not Path(path).is_file():
                continue
            key = norm_path(path)
            if key in known:
                continue
            duration = probe_duration(path)
            if duration is None:
                state.setdefault("rejected", {})[key] = "Durasi direct media tidak dapat dibaca oleh FFprobe."
                known.add(key)
                continue
            if max_seconds > 0 and duration > max_seconds:
                state.setdefault("rejected", {})[key] = f"Durasi {duration / 60:.1f} menit melebihi batas {max_seconds / 60:.0f} menit."
                known.add(key)
                continue
            info = {k: row.get(k) for k in ("location", "date", "time", "traffic", "description") if row.get(k) is not None}
            fresh.append({"path": path, "info": info, "source_key": key,
                          "source_manager": True, "institution_source": row.get("source")})
            known.add(key)
    except Exception as exc:
        logger.warning("Sumber API instansi belum dapat dibaca oleh worker: %s", exc)
    # YouTube discovery menghasilkan metadata; media masuk pipeline hanya setelah
    # unduhan yt-dlp yang diotorisasi atau direct-media mirror resmi berhasil.
    # Klasifikasi visual drone berjalan sebelum file diteruskan ke trimmer.
    try:
        pending_path = ROOT / "data" / "source_manager" / "youtube_media_pending.json"
        rows = read_json(pending_path, []) or []
        for row in rows:
            if row.get("status") != "downloaded_ready_for_trimmer" or not row.get("auto_process", True):
                continue
            path = str(row.get("downloaded_path") or "").strip()
            if not path or not Path(path).is_file():
                continue
            key = norm_path(path)
            if key in known:
                continue
            duration = probe_duration(path)
            if duration is None:
                state.setdefault("rejected", {})[key] = "Durasi media YouTube yang diunduh tidak dapat dibaca oleh FFprobe."
                known.add(key)
                continue
            if max_seconds > 0 and duration > max_seconds:
                state.setdefault("rejected", {})[key] = f"Durasi {duration / 60:.1f} menit melebihi batas {max_seconds / 60:.0f} menit."
                known.add(key)
                continue
            info = {k: row.get(k) for k in ("location", "date", "time", "traffic") if row.get(k) is not None}
            fresh.append({"path": path, "info": info, "source_key": key,
                          "source_manager": True, "youtube_source_id": row.get("source_id"),
                          "youtube_video_id": row.get("video_id")})
            known.add(key)
    except Exception as exc:
        logger.warning("Antrean mirror media YouTube belum dapat dibaca oleh worker: %s", exc)
    return fresh


def wait_batch_analysis(cfg: dict, batch_id: int, logger: logging.Logger) -> list[dict]:
    deadline = time.monotonic() + int(cfg.get("analysis_timeout_minutes", 240)) * 60
    while time.monotonic() < deadline:
        items = request_json(cfg, "GET", f"/api/batches/{batch_id}/items") or []
        active = [i for i in items if i.get("status") not in TERMINAL_ITEM_STATES]
        if not active:
            return items
        counts: dict[str, int] = {}
        for item in items:
            counts[item.get("status", "?")] = counts.get(item.get("status", "?"), 0) + 1
        logger.info("Batch Trimmer %s menunggu analisis: %s", batch_id, counts)
        time.sleep(max(5, int(cfg.get("poll_seconds", 20))))
    logger.warning("Batas tunggu analisis batch %s tercapai; sistem lanjut memproses sumber yang layak.", batch_id)
    return request_json(cfg, "GET", f"/api/batches/{batch_id}/items") or []


def create_core_export(cfg: dict, final_id: int, logger: logging.Logger) -> dict:
    max_tries = max(1, int(cfg.get("export_retry_count", 3)))
    for attempt in range(1, max_tries + 1):
        try:
            job = request_json(cfg, "POST", f"/api/final-videos/{final_id}/export", {"kind": "final"})
            export_id = int(job["id"])
            deadline = time.monotonic() + int(cfg.get("export_timeout_minutes", 90)) * 60
            while time.monotonic() < deadline:
                current = request_json(cfg, "GET", f"/api/exports/{export_id}")
                status = current.get("status")
                if status == "done" and current.get("output_path") and Path(current["output_path"]).is_file():
                    return current
                if status in TERMINAL_EXPORT_STATES:
                    raise RuntimeError(current.get("error") or f"Ekspor berhenti dengan status {status}")
                time.sleep(3)
            raise TimeoutError(f"Ekspor {export_id} melebihi batas waktu.")
        except Exception as exc:
            logger.exception("Ekspor Trimmer final_id=%s percobaan %s/%s gagal: %s", final_id, attempt, max_tries, exc)
            if attempt >= max_tries:
                raise
            time.sleep(min(15 * attempt, 60))
    raise RuntimeError("Ekspor gagal tanpa detail.")


def unique_output_path(directory: Path, filename: str, job_id: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(filename).name if filename else f"Clipped_{job_id}.mp4"
    candidate = directory / base
    if candidate.exists():
        candidate = directory / f"{candidate.stem}_{job_id[:6]}{candidate.suffix}"
    return candidate


def fallback_copy(source_path: str, output_path: Path, logger: logging.Logger, overlay_path: str | None = None) -> bool:
    """Use Trimmer export as a fallback, burning dynamic date/location text when available."""
    tmp = None
    try:
        src = Path(source_path)
        if not src.is_file() or src.stat().st_size < 1024:
            raise RuntimeError("File hasil Trimmer tidak ada atau ukurannya tidak wajar.")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = output_path.with_name(output_path.stem + ".fallback.partial.mp4")
        ffmpeg = ffmpeg_path()
        overlay = Path(overlay_path) if overlay_path else None
        if ffmpeg and overlay and overlay.is_file():
            duration = probe_duration(str(src))
            cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-loop", "1", "-i", str(overlay),
                   "-filter_complex", "[1:v][0:v]scale2ref=w=iw:h=ih[ov][base];[base][ov]overlay=0:0:eof_action=repeat,format=yuv420p[v]",
                   "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-c:a", "aac", "-b:a", "160k",
                   "-t", f"{duration:.3f}" if duration else "30", "-movflags", "+faststart", str(tmp)]
            cp = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, check=False)
            if cp.returncode != 0:
                logger.warning("Burn-in overlay fallback gagal; mencoba salin file hasil Trimmer: %s", (cp.stderr or "")[-1000:])
                tmp.unlink(missing_ok=True)
        else:
            cp = None
        if not tmp.is_file() or tmp.stat().st_size < 1024:
            shutil.copy2(src, tmp)
        if tmp.stat().st_size < 1024:
            raise RuntimeError("Salinan fallback kosong.")
        os.replace(tmp, output_path)
        logger.warning("Fallback aman: hasil Trimmer dipakai%s: %s", " dengan teks metadata" if overlay and overlay.is_file() else " tanpa komposisi template Premiere", output_path)
        return True
    except Exception:
        logger.exception("Fallback copy gagal untuk %s", source_path)
        try:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False



def direct_source_fallback(entry: dict, cfg: dict, logger: logging.Logger, output_path: Path | None = None) -> Path | None:
    """Emergency export hanya boleh memakai interval yang secara eksplisit dinyatakan aman oleh AI.

    Tidak ada lagi pemotongan tengah video secara buta: itu dapat mengambil fase lepas landas,
    view terhalang, blur atau frame patah setelah pipeline utama gagal.
    """
    source = Path(entry.get("path", ""))
    ffmpeg = ffmpeg_path()
    target = target_duration(cfg)
    intervals = entry.get("safe_intervals") or entry.get("approved_intervals") or []
    eligible = []
    for interval in intervals:
        try:
            a, b = float(interval[0]), float(interval[1])
        except (TypeError, ValueError, IndexError):
            continue
        if a >= 0 and b - a >= target:
            eligible.append((a, b))
    if not source.is_file() or not ffmpeg or not eligible:
        logger.error("Fallback sumber dibatalkan: tidak ada interval AI-approved berdurasi minimal %s dtk untuk %s.", target, source)
        return None
    start, end = max(eligible, key=lambda x: x[1] - x[0])
    if output_path is None:
        try:
            output_path = output_path_for(entry, "Clipped_" + source.stem + ".mp4")
        except Exception:
            output_path = unique_output_path(resolve_path(cfg.get("output_subfolder", "adobe/output")),
                                             "Clipped_" + source.stem + ".mp4", uuid.uuid4().hex[:8])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_path.with_name(output_path.stem + ".fallback.partial.mp4")
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-i", str(source),
           "-t", str(target), "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast",
           "-crf", "20", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(tmp)]
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=1200, check=False)
        actual = probe_duration(str(tmp)) if cp.returncode == 0 and tmp.is_file() else None
        if cp.returncode != 0 or not actual or abs(actual - target) > 0.6 or tmp.stat().st_size < 1024:
            logger.error("Fallback interval aman gagal/invalid: %s", (cp.stderr or "durasi/ukuran tidak valid")[-1200:])
            tmp.unlink(missing_ok=True)
            return None
        os.replace(tmp, output_path)
        atomic_json(output_path.with_suffix(".json"), {"source": str(source), "fallback": True,
                    "reason": "AI-approved interval only", "safe_interval": [start, end],
                    "duration_seconds": actual, "metadata": entry.get("info") or {},
                    "created_at": datetime.now().isoformat(timespec="seconds")})
        return output_path
    except (OSError, subprocess.SubprocessError) as exc:
        logger.exception("Fallback interval aman gagal untuk %s: %s", source, exc)
        tmp.unlink(missing_ok=True)
        return None


def enqueue_premiere_job(cfg: dict, final: dict, core_export: dict, output_path: Path, logger: logging.Logger,
                         matched_entry: dict | None = None) -> dict:
    job_id = f"dvp-{final['id']}-{uuid.uuid4().hex[:8]}"
    matched_entry = matched_entry or {}
    workspace = matched_entry.get("workspace") or {}
    template_path = Path(workspace.get("template_path") or resolve_path(cfg.get("premiere_template_path", "adobe/premiere_templates/MASTER_TEMPLATE.prproj")))
    project_copy = Path(workspace.get("project_copy_path") or "") if workspace.get("project_copy_path") else None
    preset_path = resolve_path(cfg.get("premiere_export_preset_path", "adobe/export_presets/H264_HIGH_QUALITY.epr"))
    text_manifest_path = workspace.get("text_manifest_path")
    text_manifest = read_json(Path(text_manifest_path), {}) if text_manifest_path else {}
    sequence_map = read_json(resolve_path("adobe/sequence_map.json"), {}) or {}
    metadata = final.get("metadata") or matched_entry.get("info") or {}
    if project_copy is None or not project_copy.is_file():
        project_dir = resolve_path("adobe/projects") / job_id
        project_dir.mkdir(parents=True, exist_ok=True)
        project_copy = project_dir / f"{job_id}.prproj"
        if template_path.is_file():
            shutil.copy2(template_path, project_copy)
    if cfg.get("require_premiere_template") and not template_path.is_file():
        raise RuntimeError(f"Template Premiere tidak ditemukan: {template_path}")
    payload = {
        "id": job_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "final_video_id": final.get("id"),
        "clip_path": str(Path(core_export["output_path"]).resolve()),
        "raw_paths": [matched_entry.get("path") or ""],
        "template_path": str(template_path.resolve()) if template_path.is_file() else None,
        "project_copy_path": str(project_copy.resolve()) if project_copy and project_copy.is_file() else None,
        "sequence_name": cfg.get("premiere_sequence_name", "DVP_MASTER"),
        "preset_path": str(preset_path.resolve()) if preset_path.is_file() else None,
        "output_path": str(output_path.resolve()),
        "duration_seconds": float(final.get("metadata", {}).get("durasi_final") or final.get("duration_status", {}).get("total") or final.get("target_duration") or target_duration(cfg)),
        "metadata": metadata,
        "text_manifest_path": text_manifest_path,
        "text_fields": (text_manifest or {}).get("fields", {}),
        "metadata_overlay_path": workspace.get("metadata_overlay_path"),
        "video_track_index": int(cfg.get("premiere_video_track_index", 0)),
        "audio_track_index": int(cfg.get("premiere_audio_track_index", 0)),
        "metadata_track_index": int(cfg.get("premiere_metadata_track_index", 2)),
        "mogrt_bindings": sequence_map.get("mogrt_bindings", []),
        "workspace_dir": workspace.get("workspace_dir"),
    }
    queue_dir = resolve_path("data/adobe/handoff/queue")
    queue_dir.mkdir(parents=True, exist_ok=True)
    payload_path = queue_dir / f"{job_id}.json"
    atomic_json(payload_path, payload)
    logger.info("Job Premiere %s masuk antrean: %s", job_id, output_path)
    return {"status": "queued", "payload": payload}

def wait_premiere_job(cfg: dict, job_id: str, output_path: Path, logger: logging.Logger) -> bool:
    processing = resolve_path(f"data/adobe/handoff/processing/{job_id}.json")
    done = resolve_path(f"data/adobe/handoff/done/{job_id}.json")
    failed = resolve_path(f"data/adobe/handoff/failed/{job_id}.json")
    claim_deadline = time.monotonic() + int(cfg.get("premiere_claim_timeout_seconds", 180))
    render_deadline = None
    while True:
        state = read_json(processing, {}) or read_json(done, {}) or read_json(failed, {}) or {}
        status = state.get("status", "queued")
        if status in ("claimed", "opened", "imported", "rendering", "export_submitted") and render_deadline is None:
            render_deadline = time.monotonic() + int(cfg.get("premiere_render_timeout_minutes", 120)) * 60
        if status == "done":
            if output_path.is_file() and output_path.stat().st_size > 1024:
                return True
            logger.error("Plugin melaporkan selesai, tetapi file output tidak ditemukan/invalid: %s", output_path)
            return False
        if status in ("failed", "cancelled"):
            logger.error("Premiere job %s gagal: %s", job_id, state.get("error"))
            return False
        if render_deadline is None and time.monotonic() > claim_deadline:
            logger.warning("Plugin Premiere tidak mengambil job %s dalam batas waktu.", job_id)
            return False
        if render_deadline is not None and time.monotonic() > render_deadline:
            logger.error("Render Premiere timeout untuk %s.", job_id)
            return False
        # Independent file check: output file is only accepted after it stops changing and FFprobe reads it.
        if output_path.is_file() and output_path.stat().st_size > 1024:
            size_a = output_path.stat().st_size
            time.sleep(3)
            if output_path.is_file() and output_path.stat().st_size == size_a and probe_duration(str(output_path)):
                try:
                    request_json(cfg, "POST", f"/api/adobe/jobs/{job_id}/status", {"status": "done", "message": "Output Premiere lulus pemeriksaan file dan FFprobe.", "output_path": str(output_path.resolve())})
                except Exception:
                    logger.exception("Tidak dapat mengubah status job Premiere %s menjadi done.", job_id)
                return True
        time.sleep(3)


def process_one_batch(cfg: dict, entries: list[dict], project_id: int, logger: logging.Logger) -> list[str]:
    # Create daily/location Adobe project folders automatically and put downloaded originals in 02 RAW.
    for entry in entries:
        original_path = entry["path"]
        try:
            workspace = ensure_workspace(entry.get("info") or {}, original_path, cfg)
            entry["original_path"] = original_path
            entry["workspace"] = workspace
            if workspace.get("raw_path") and Path(workspace["raw_path"]).is_file():
                entry["path"] = workspace["raw_path"]
            logger.info("Workspace Adobe siap: %s (RAW: %s)", workspace.get("workspace_dir"), workspace.get("raw_storage_mode"))
        except Exception:
            logger.exception("Pembuatan workspace Adobe gagal; video tetap diproses dari folder Downloader: %s", original_path)
    created = request_json(cfg, "POST", "/api/integration/batch-from-download", {
        "project_id": project_id,
        "items": [{"path": x["path"], "info": x.get("info") or {}} for x in entries],
        "name": "AUTO " + datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "final_duration": target_duration(cfg),
        "trip_mode": cfg.get("trip_mode", "round_trip"),
        "concurrency": int(cfg.get("concurrency", 1)),
        "start": True,
    })
    batch_id = int(created["id"])
    logger.info("Batch Trimmer %s dibuat untuk %s video.", batch_id, len(entries))
    atomic_json(resolve_path("data/automation/current_batch.json"), {"batch_id": batch_id, "created_at": datetime.now().isoformat()})
    items = wait_batch_analysis(cfg, batch_id, logger)
    failed = [i for i in items if i.get("status") == "failed"]
    if failed:
        logger.warning("Batch %s memiliki %s video dengan analisis gagal; final fallback tetap akan dicoba untuk sumber yang terbaca.", batch_id, len(failed))
    finals = request_json(cfg, "POST", f"/api/batches/{batch_id}/final-videos") or []
    if not finals:
        # Bila Trimmer tidak berhasil membentuk objek final, tetap buat MP4 darurat
        # dari sumber yang valid. Ini bukan hasil AI; alasan fallback dicatat di sidecar.
        logger.error("Batch %s tidak menghasilkan objek video final; mencoba fallback langsung per sumber.", batch_id)
        recovered = []
        for entry in entries:
            try:
                name = Path(entry["path"]).stem
                if not name.startswith("Clipped_"):
                    name = "Clipped_" + name
                out_path = output_path_for(entry, name + ".mp4")
            except Exception:
                out_path = None
            out = direct_source_fallback(entry, cfg, logger, out_path)
            if out and out.is_file():
                recovered.append(entry["source_key"])
        return recovered
    completed_keys: list[str] = []
    items_by_name = {Path(i.get("path", "")).name: i for i in items if i.get("path")}
    items_by_id = {int(i.get("video_id")): i for i in items if i.get("video_id") is not None}
    original_by_path = {norm_path(e.get("path", "")): e for e in entries if e.get("path")}
    original_by_name = {Path(e.get("path", "")).name: e for e in entries if e.get("path")}
    for final_stub in finals:
        final_id = int(final_stub["id"])
        final = request_json(cfg, "GET", f"/api/final-videos/{final_id}")
        source_video = final.get("source_video") or {}
        matched_entry = items_by_id.get(int(source_video["id"])) if source_video.get("id") is not None else None
        if not matched_entry:
            matched_entry = items_by_name.get(source_video.get("filename"))
        if matched_entry:
            original = original_by_path.get(norm_path(matched_entry.get("path", ""))) or original_by_name.get(Path(matched_entry.get("path", "")).name)
            if original:
                # Restore the per-project folder map and immutable source key lost by Trimmer serialization.
                for key in ("workspace", "source_key", "original_path", "downloader_batch_id", "job_id"):
                    if original.get(key) is not None:
                        matched_entry[key] = original[key]
                matched_entry["original_path"] = original.get("original_path") or original.get("path")
        src_path = matched_entry.get("path") if matched_entry else None
        core_export = None
        try:
            core_export = create_core_export(cfg, final_id, logger)
        except Exception as exc:
            logger.error("Core export final %s gagal setelah retry: %s", final_id, exc)
        if not core_export or not core_export.get("output_path") or not Path(core_export["output_path"]).is_file():
            logger.error("Output Trimmer untuk final %s tidak tersedia; cek sumber untuk fallback.", final_id)
            if src_path:
                recovery_name = final.get("output_filename") or f"Clipped_recovery_{final_id}.mp4"
                recovery_path = resolve_path("data/automation/recovery") / Path(recovery_name).name
                recovery_entry = dict(matched_entry or {})
                recovery_entry.update({"path": src_path, "info": (matched_entry or {}).get("info") or final.get("metadata") or {}})
                recovered = direct_source_fallback(recovery_entry, cfg, logger, recovery_path)
                if recovered:
                    core_export = {"output_path": str(recovered)}
            if not core_export:
                continue
        filename = final.get("output_filename") or Path(core_export["output_path"]).name
        adobe_out = output_path_for(matched_entry or {}, filename) if matched_entry else unique_output_path(resolve_path(cfg.get("output_subfolder", "adobe/output")), filename, f"{final_id:08d}")
        if cfg.get("premiere_enabled", True):
            try:
                plugin_health = request_json(cfg, "GET", "/api/adobe/health")
                if not plugin_health.get("premiere_plugin_online"):
                    logger.warning("Panel UXP Premiere tidak aktif; memakai hasil Trimmer sebagai fallback agar batch tetap menghasilkan MP4.")
                    fallback_copy(core_export["output_path"], adobe_out, logger, (matched_entry.get("workspace") or {}).get("metadata_overlay_path") if matched_entry else None)
                    enqueued = {"status": "plugin_offline"}
                else:
                    premiere_ok = False
                    tries = max(1, int(cfg.get("premiere_retry_attempts", 2)))
                    for attempt in range(1, tries + 1):
                        try:
                            enqueued = enqueue_premiere_job(cfg, final, core_export, adobe_out, logger, matched_entry)
                            if enqueued.get("status") == "queued" and wait_premiere_job(cfg, enqueued["payload"]["id"], adobe_out, logger):
                                premiere_ok = True
                                logger.info("Output Premiere berhasil pada percobaan %s/%s: %s", attempt, tries, adobe_out)
                                break
                        except Exception:
                            logger.exception("Percobaan Premiere %s/%s gagal untuk final %s.", attempt, tries, final_id)
                        if attempt < tries:
                            time.sleep(max(1, int(cfg.get("premiere_retry_delay_seconds", 8))))
                    if not premiere_ok:
                        logger.error("Premiere gagal setelah %s percobaan; memakai hasil Trimmer sebagai fallback.", tries)
                        fallback_copy(core_export["output_path"], adobe_out, logger, (matched_entry.get("workspace") or {}).get("metadata_overlay_path") if matched_entry else None)
            except Exception:
                logger.exception("Integrasi Premiere gagal untuk final_id=%s; menjalankan fallback.", final_id)
                fallback_copy(core_export["output_path"], adobe_out, logger, (matched_entry.get("workspace") or {}).get("metadata_overlay_path") if matched_entry else None)
        else:
            fallback_copy(core_export["output_path"], adobe_out, logger, (matched_entry.get("workspace") or {}).get("metadata_overlay_path") if matched_entry else None)
        if matched_entry and matched_entry.get("source_key"):
            # Validasi final, bukan sekadar keberadaan file. Jika timeline Trimmer
            # di bawah target, buat emergency clip terkontrol dari sumber asli.
            out_duration = probe_duration(str(adobe_out)) if adobe_out.is_file() else None
            expected_duration = target_duration(cfg)
            if out_duration is None or abs(out_duration - expected_duration) > 0.6:
                logger.error("Durasi output tidak sesuai target %s detik; mencoba fallback sumber: %s (durasi=%s)", expected_duration, adobe_out, out_duration)
                recovered = direct_source_fallback(matched_entry, cfg, logger, adobe_out)
                if recovered:
                    out_duration = probe_duration(str(recovered))
            if adobe_out.is_file() and adobe_out.stat().st_size > 1024 and out_duration is not None and abs(out_duration - expected_duration) <= 0.6:
                atomic_json(adobe_out.with_suffix(".json"), {
                    "source_path": matched_entry.get("path"),
                    "final_video_id": final_id,
                    "output_file": adobe_out.name,
                    "duration_seconds": out_duration,
                    "metadata": final.get("metadata") or matched_entry.get("info") or {},
                    "render_path": "premiere_or_trimmer_fallback",
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                })
                # Store a low-priority visual exemplar in a separate platform_outputs
                # bank. Manual uploads always take precedence during AI scoring.
                try:
                    info = matched_entry.get("info") or {}
                    metadata = final.get("metadata") or {}
                    location = str(info.get("location") or metadata.get("location") or metadata.get("location_name") or "").strip()
                    area = str(info.get("area") or metadata.get("area") or metadata.get("point_name") or "").strip()
                    if location:
                        request_json(cfg, "POST", "/api/training/examples/from-platform", {
                            "path": str(adobe_out.resolve()), "location": location, "area": area,
                            "notes": "Hasil final platform yang sudah lolos validasi durasi/file; bobot referensi otomatis 0.4."
                        }, timeout=180)
                except Exception as ref_exc:
                    logger.warning("Output final valid tetapi tidak dapat ditambahkan ke bank referensi platform: %s", ref_exc)
                completed_keys.append(matched_entry["source_key"])
            else:
                logger.error("Tidak ada MP4 valid untuk sumber ini; sumber akan masuk jalur fallback terakhir: %s", matched_entry.get("path"))
    # Satu sumber tetap satu output: tangani juga item yang tidak mendapat objek
    # final karena metadata Trimmer gagal dibaca atau final generation terlewat.
    completed_set = set(completed_keys)
    for entry in entries:
        if entry.get("source_key") in completed_set:
            continue
        logger.warning("Sumber belum mempunyai hasil valid setelah pipeline utama; mencoba fallback langsung: %s", entry.get("path"))
        try:
            fallback_name = Path(entry["path"]).stem
            if not fallback_name.startswith("Clipped_"):
                fallback_name = "Clipped_" + fallback_name
            fallback_output = output_path_for(entry, fallback_name + ".mp4")
        except Exception:
            fallback_output = None
        recovered = direct_source_fallback(entry, cfg, logger, fallback_output)
        if recovered and recovered.is_file() and probe_duration(str(recovered)) is not None:
            completed_keys.append(entry["source_key"])
            completed_set.add(entry["source_key"])
    return completed_keys


def run_once(cfg: dict, logger: logging.Logger) -> int:
    state = load_state(cfg)
    health = request_json(cfg, "GET", "/api/health")
    if not health or health.get("status") != "ok":
        raise RuntimeError("Backend belum siap.")
    retry_failed_downloader_batches(cfg, state, logger)
    # Poll every enabled YouTube source whose own interval has elapsed. This is
    # the missing bridge between Task Scheduler and the YouTube source manager:
    # it discovers new videos, performs authorized yt-dlp downloads, and writes
    # completed media into youtube_media_pending.json before fresh_downloads().
    try:
        source_result = request_json(cfg, "POST", "/api/sources/youtube/sources/run-due", timeout=3600) or {}
        if source_result.get("checked") or source_result.get("errors"):
            logger.info("YouTube source polling: %s sumber diperiksa; %s unduhan berhasil; %s error.",
                        source_result.get("checked", 0),
                        sum(int(x.get("downloaded", 0) or 0) for x in source_result.get("results", [])),
                        len(source_result.get("errors", [])))
            for error in source_result.get("errors", []):
                logger.warning("YouTube source %s: %s", error.get("source_id"), error.get("error"))
    except Exception as exc:
        # Keep the local Downloader/Trimmer pipeline running even when YouTube
        # temporary throttling, network failures, or unavailable metadata occur.
        logger.warning("Pemeriksaan sumber YouTube ditunda; pipeline media lokal tetap berjalan: %s", exc)
    fresh = fresh_downloads(cfg, state, logger)
    if not fresh:
        save_state(cfg, state)
        logger.info("Tidak ada video baru yang siap diproses.")
        return 0
    interval = max(0, min(1440, int(cfg.get("processing_interval_minutes", 60))))
    last_processing = state.get("last_video_processing_at")
    if interval and last_processing:
        try:
            elapsed = (datetime.now() - datetime.fromisoformat(last_processing)).total_seconds() / 60
            if elapsed < interval:
                logger.info("Ada %s video siap. Pipeline editing dijeda: %.0f menit tersisa dari interval %s menit.",
                            len(fresh), max(0, interval - elapsed), interval)
                save_state(cfg, state)
                return 0
        except ValueError:
            pass
    project_id = ensure_project(cfg)
    max_batch = min(5, max(1, int(cfg.get("max_batch_videos", 5))))
    chunk = fresh[:max_batch]
    processed = 0
    keys = process_one_batch(cfg, chunk, project_id, logger)
    state["processed_paths"] = sorted(set(state.get("processed_paths", [])) | set(keys))
    processed += len(keys)
    state["last_video_processing_at"] = datetime.now().isoformat(timespec="seconds")
    save_state(cfg, state)
    if len(fresh) > len(chunk):
        logger.info("%s video tetap menunggu giliran berikutnya; maksimum %s video per siklus.", len(fresh) - len(chunk), max_batch)
    return processed


def ensure_backend_running(cfg: dict, logger: logging.Logger) -> bool:
    """Start/restart the local FastAPI process if the worker detects a dead backend."""
    try:
        response = request_json(cfg, "GET", "/api/health", timeout=5)
        if response and response.get("status") == "ok":
            return True
    except Exception:
        pass

    runtime_env = Path(os.environ.get("DVP_PYTHON_ENV") or (Path(os.environ.get("DVP_HOME") or ROOT / ".dvp") / "runtime" / "backend-venv"))
    runtime_python = runtime_env / "Scripts" / "python.exe"
    legacy_local = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "DVP-Runtime" / "backend-venv" / "Scripts" / "python.exe"
    legacy_python = ROOT / "backend" / ".venv" / "Scripts" / "python.exe"
    python_exe = runtime_python if runtime_python.is_file() else legacy_local if legacy_local.is_file() else legacy_python
    if os.name != "nt" or not python_exe.is_file():
        python_exe = Path(sys.executable)
    backend_log = resolve_path("data/logs/backend-supervisor.log")
    backend_log.parent.mkdir(parents=True, exist_ok=True)
    command = [str(python_exe), "-m", "app.main", "--host", "127.0.0.1", "--port", "8000"]
    logger.warning("Backend API tidak merespons; mencoba memulai ulang: %s", " ".join(command))
    try:
        with backend_log.open("ab") as log_stream:
            kwargs = {"cwd": str(ROOT / "backend"), "stdin": subprocess.DEVNULL,
                      "stdout": log_stream, "stderr": subprocess.STDOUT, "close_fds": True}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            else:
                kwargs["start_new_session"] = True
            subprocess.Popen(command, **kwargs)
    except Exception:
        logger.exception("Tidak dapat membuat proses backend baru.")
        return False

    deadline = time.monotonic() + int(cfg.get("backend_start_timeout_seconds", 120))
    while time.monotonic() < deadline:
        try:
            response = request_json(cfg, "GET", "/api/health", timeout=5)
            if response and response.get("status") == "ok":
                logger.info("Backend berhasil hidup kembali.")
                return True
        except Exception:
            pass
        time.sleep(2)
    logger.error("Backend tidak sehat setelah batas tunggu %s detik. Akan dicoba lagi pada siklus worker berikutnya.",
                 cfg.get("backend_start_timeout_seconds", 120))
    return False


@contextlib.contextmanager
def worker_lock():
    """Cross-platform single-instance lock for Task Scheduler + manual launch."""
    lock_path = ROOT / "data" / "automation" / "worker.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            if handle.read(1) == b"":
                handle.seek(0)
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield True
    except (OSError, BlockingIOError):
        yield False
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def diagnose(cfg: dict) -> tuple[bool, list[str], list[str]]:
    """Check the runtime that actually executes automation; no network dependency except optional API health."""
    errors: list[str] = []
    warnings: list[str] = []
    if sys.version_info < (3, 10):
        errors.append(f"Python {sys.version.split()[0]} terdeteksi; butuh Python 3.10 atau lebih baru.")
    else:
        print(f"[OK] Python {sys.version.split()[0]}")

    required_modules = ["fastapi", "uvicorn", "numpy", "cv2", "PIL", "multipart"]
    for module in required_modules:
        try:
            available = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            available = False
        if available:
            print(f"[OK] Modul Python: {module}")
        else:
            errors.append(f"Modul Python belum terpasang: {module}. Jalankan start.bat.")

    for label, fn in (("FFmpeg", ffmpeg_path), ("FFprobe", ffprobe_path)):
        found = fn()
        if found:
            print(f"[OK] {label}: {found}")
        else:
            errors.append(f"{label} tidak ditemukan. Tambahkan ke PATH atau tools/ffmpeg/bin.")

    if not (ROOT / "frontend" / "public" / "sources-static" / "sources-dashboard.js").is_file():
        errors.append("Dashboard Sumber Video tidak ditemukan.")
    else:
        print("[OK] Dashboard statis Sumber Video ditemukan")

    try:
        if not isinstance(cfg, dict):
            raise ValueError("config root bukan object JSON")
        if int(cfg.get("max_batch_videos", 5)) < 1:
            raise ValueError("max_batch_videos harus >= 1")
        if int(cfg.get("processing_interval_minutes", 60)) < 0:
            raise ValueError("processing_interval_minutes tidak boleh negatif")
        if int(cfg.get("poll_seconds", 20)) < 10:
            raise ValueError("poll_seconds minimal 10 detik")
        target_duration(cfg)
        print("[OK] automation/config.json valid")
    except Exception as exc:
        errors.append(f"Konfigurasi otomasi tidak valid: {exc}")

    for rel in ("data/logs", "data/automation", "data/adobe/handoff/queue"):
        try:
            folder = resolve_path(rel)
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / ".dvp_write_test"
            probe.write_text("ok", encoding="ascii")
            probe.unlink(missing_ok=True)
            print(f"[OK] Folder dapat ditulis: {rel}")
        except OSError as exc:
            errors.append(f"Folder tidak dapat ditulis ({rel}): {exc}")

    api = cfg.get("api_base_url", "http://127.0.0.1:8000")
    try:
        result = request_json(cfg, "GET", "/api/health", timeout=3)
        if result and result.get("status") == "ok":
            print(f"[OK] Backend merespons: {api}")
        else:
            warnings.append("Backend belum aktif. Worker akan mencoba menyalakannya otomatis.")
    except Exception:
        warnings.append("Backend belum aktif. Ini normal sebelum worker dimulai; worker akan mencoba menyalakannya otomatis.")

    if os.name == "nt":
        runtime_env = Path(os.environ.get("DVP_PYTHON_ENV") or (Path(os.environ.get("DVP_HOME") or ROOT / ".dvp") / "runtime" / "backend-venv"))
        runtime_python = runtime_env / "Scripts" / "python.exe"
        legacy_local = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "DVP-Runtime" / "backend-venv" / "Scripts" / "python.exe"
        legacy_python = ROOT / "backend" / ".venv" / "Scripts" / "python.exe"
        venv_python = runtime_python if runtime_python.is_file() else legacy_local if legacy_local.is_file() else legacy_python
    else:
        venv_python = ROOT / "backend" / ".runtime" / "venv" / "bin" / "python"
    if venv_python.is_file():
        print(f"[OK] Backend virtualenv ditemukan: {venv_python}")
    else:
        warnings.append("Backend virtualenv belum ditemukan. Jalankan start.bat terlebih dahulu.")
    return not errors, errors, warnings


def main() -> int:
    ap = argparse.ArgumentParser(description="Drone Video Platform local automation worker")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="jalankan satu siklus dan keluar")
    mode.add_argument("--loop", action="store_true", help="jalankan worker terus-menerus (default)")
    ap.add_argument("--check", action="store_true", help="periksa Python, dependensi, FFmpeg, konfigurasi, dan folder")
    args = ap.parse_args()
    try:
        cfg = load_config()
    except Exception as exc:
        print(f"[GAGAL] Tidak dapat membaca automation/config.json: {exc}", file=sys.stderr)
        return 2

    if args.check:
        ok, errors, warnings = diagnose(cfg)
        for warning in warnings:
            print(f"[PERINGATAN] {warning}")
        for error in errors:
            print(f"[GAGAL] {error}")
        print("\nDIAGNOSTIK: " + ("SIAP" if ok else "PERLU PERBAIKAN"))
        return 0 if ok else 2

    logger = make_logger(cfg)
    with worker_lock() as acquired:
        if not acquired:
            logger.info("Worker lain sudah aktif; proses kedua dihentikan agar antrean tidak ganda.")
            return 0
        logger.info("Drone Video Platform automation started (AI lokal; scheduled yt-dlp public YouTube discovery + authorized yt-dlp/media mirror downloads).")
        once = bool(args.once)
        legacy_stop = Path(os.environ.get("DVP_LOG_DIR") or (ROOT / "data" / "logs")) / "legacy-automation-stop.request"
        explicit_stop = Path(os.environ.get("DVP_LOG_DIR") or (ROOT / "data" / "logs")) / "stop.request"
        while True:
            if legacy_stop.exists() or explicit_stop.exists():
                logger.info("Legacy automation worker berhenti kooperatif karena dialihkan ke supervisor Rev135.44 atau STOP operator.")
                return 0
            try:
                if ensure_backend_running(cfg, logger):
                    processed = run_once(cfg, logger)
                    logger.info("Siklus selesai; %s sumber berhasil ditandai selesai.", processed)
                else:
                    logger.error("Siklus ditunda karena backend belum pulih.")
                    if once:
                        return 2
            except KeyboardInterrupt:
                logger.info("Automation dihentikan oleh pengguna.")
                return 0
            except Exception as exc:
                logger.exception("Siklus otomasi gagal; status akan dipulihkan pada siklus berikutnya: %s", exc)
                if once:
                    return 1
            if once:
                return 0
            if legacy_stop.exists() or explicit_stop.exists():
                logger.info("Legacy automation worker menyelesaikan siklus aktif lalu berhenti kooperatif.")
                return 0
            time.sleep(max(10, int(cfg.get("poll_seconds", 20))))


if __name__ == "__main__":
    raise SystemExit(main())
