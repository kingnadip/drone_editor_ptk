"""Manifest informasi video hasil unduhan.

Setiap video yang berhasil diunduh dicatat di file ``_info_video_drone.json`` pada
folder tujuan. Isinya adalah hasil parsing laporan WhatsApp (lokasi, tanggal,
waktu, kondisi lalin, cuaca, dst.) sehingga Drone Video Trimmer dapat membaca
informasi video secara otomatis, juga ketika folder diimpor di kemudian hari.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("app.downloader.manifest")

MANIFEST_NAME = "_info_video_drone.json"
_lock = threading.Lock()

# Rev41: Clipped_NamaSimpul_YYYY-MM-DD_HH.MM_KondisiLalin(_NN).ext
# Retain legacy parsing for files created by earlier revisions.
_NAME_RE = re.compile(r"^(?:Clipped_)?(\d{2})\.(\d{2})_(\d{2})\.(\d{2})_([^_]+)_(.+?)(?:_(\d{2}))?$")
_NAME_RE_REV41 = re.compile(r"^(?:Clipped_)?(.+?)_(20\d{2}-\d{2}-\d{2})_(\d{2})\.(\d{2})_(.+?)(?:_(\d{2}))?$")


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("videos"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "generator": "Drone Video Downloader", "videos": {}}


def read_manifest(folder: str | Path) -> dict[str, dict]:
    """Kembalikan {nama_file: info} dari manifest di folder (kosong bila tidak ada)."""
    path = Path(folder) / MANIFEST_NAME
    if not path.is_file():
        return {}
    return _read(path)["videos"]


def record_video(output_path: str | Path, metadata: dict[str, Any], *, batch_id: str | None = None,
                 job_id: str | None = None, report_date: str | None = None) -> None:
    """Tambahkan/perbarui satu video di manifest folder tujuannya. Tidak pernah melempar error."""
    try:
        p = Path(output_path)
        manifest = p.parent / MANIFEST_NAME
        info = {k: metadata.get(k) for k in ("location", "date", "time", "timezone", "weather",
                                              "wave_height", "wave_direction", "traffic",
                                              "traffic_engineering", "notes", "url_original", "video_id",
                                              "original_youtube_title", "channel_title", "description",
                                              "source_url", "node_keywords", "canonical_title",
                                              "canonical_title_complete", "recognition_status",
                                              "monitoring_recognition", "event_date_source")}
        info.update({"filename": p.name, "batch_id": batch_id, "job_id": job_id, "report_date": report_date,
                     "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        with _lock:
            data = _read(manifest)
            data["videos"][p.name] = info
            tmp = manifest.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, manifest)
    except Exception as exc:  # noqa: BLE001 - manifest hanya pelengkap
        log.warning("Gagal menulis manifest untuk %s: %s", output_path, exc)


def guess_from_filename(filename: str, year: int | None = None) -> dict[str, Any]:
    """Tebak informasi dari nama file standar downloader (bila manifest tidak tersedia).

    Rev41: ``Clipped_PelabuhanMerak_2026-11-25_14.00_Padat.mp4``.
    Format lama tetap dibaca untuk mendukung file arsip dari revisi sebelumnya.
    """
    stem = Path(filename).stem
    m41 = _NAME_RE_REV41.match(stem)
    if m41:
        loc, iso_date, hh, mi, traffic, _n = m41.groups()
        out: dict[str, Any] = {"location": loc.strip() or None, "traffic": traffic.strip() or None,
                                "date": iso_date, "filename_standard": True, "guessed": True}
        if int(hh) < 24 and int(mi) < 60:
            out["time"] = f"{int(hh):02d}:{int(mi):02d}"
        return out
    m = _NAME_RE.match(stem)
    if not m:
        return {}
    dd, mo, hh, mi, loc, traffic, _n = m.groups()
    out = {"location": loc.strip() or None, "traffic": traffic.strip() or None,
           "filename_standard": True}
    try:
        out["date"] = date(year or date.today().year, int(mo), int(dd)).isoformat()
    except ValueError:
        pass
    if int(hh) < 24 and int(mi) < 60:
        out["time"] = f"{int(hh):02d}:{int(mi):02d}"
    out["guessed"] = True
    return out



def remove_video(output_path: str | Path) -> bool:
    """Remove one entry from a folder manifest after its downloaded file is deleted."""
    try:
        p = Path(output_path)
        manifest = p.parent / MANIFEST_NAME
        if not manifest.is_file():
            return False
        with _lock:
            data = _read(manifest)
            videos = data.get("videos", {})
            existed = p.name in videos
            videos.pop(p.name, None)
            data["videos"] = videos
            tmp = manifest.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, manifest)
        return existed
    except Exception as exc:  # noqa: BLE001
        log.warning("Gagal memperbarui manifest setelah penghapusan %s: %s", output_path, exc)
        return False
