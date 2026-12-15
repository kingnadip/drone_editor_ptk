"""Official-source drone dataset downloader with a strict 10 GB per-dataset cap.

Downloads are resumable and are staged under the persistent DVP dataset root.
Only fixed, reviewed source definitions are accepted; arbitrary user URLs are
never fetched from the backend. Public Google Drive links use gdown without
browser cookies or account authentication.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from . import dataset_manager as manager

MAX_AUTO_DATASET_BYTES = 10_000_000_000
USER_AGENT = "DroneVideoPlatform-DatasetManager/1.0"
_RETRYABLE = {408, 425, 429, 500, 502, 503, 504}
_JOB_LOCK = threading.RLock()
_ACTIVE: dict[str, threading.Thread] = {}

# File sizes for public Google Drive assets are estimates used only for the
# preflight cap. Actual byte counts are recorded after download. Dataset rights
# default to unknown/permission_required and must be reviewed before training.
SOURCES: dict[str, dict[str, Any]] = {
    "au_air_ccby4": {
        "provider": "google_drive", "version": "1.0", "license": "CC BY 4.0",
        "category": "aerial_traffic", "license_status": "unknown",
        "files": [
            {"name": "AU_AIR_images.zip", "id": "1pJ3xfKtHiTdysX5G3dxqKTdGESOBYCxJ", "estimated_size": 2_200_000_000, "kind": "archive"},
            {"name": "AU_AIR_annotations.json", "id": "1boGF0L6olGe_Nu7rd1R8N7YmQErCb0xA", "estimated_size": 3_900_000, "kind": "file"},
        ],
        "notes": "Public author-linked files; image archive plus annotation JSON. Verify split and metadata after extraction.",
    },
    "mobdrone_ccby": {
        "provider": "zenodo", "record_id": "5996890", "version": "1.0.0",
        "license": "Creative Commons Attribution (CC BY)", "category": "object_detection",
        "license_status": "unknown", "include_names": [
            "MOBDrone_videos.zip", "annotations_5_custom_classes.json",
            "annotations_3_coco_classes.json", "annotations_person_coco_classes.json",
        ],
        "notes": "Downloads the 5.5 GB video archive and three annotation JSON files; excludes 243 GB images.zip.",
    },
    "uavdt_rights_pending": {
        "provider": "zenodo", "record_id": "14575517", "version": "1.0",
        "license": "CC BY 4.0 (Zenodo record 14575517)", "category": "object_tracking",
        "license_status": "unknown", "include_names": ["UAVDT.zip"],
        "notes": "Zenodo record 14575517 lists CC BY 4.0 and one UAVDT.zip 4.0 GB. Preserve attribution and record provenance in the manifest.",
    },
    "visdrone_release_rights_pending": {
        "provider": "google_drive", "version": "2019-det", "license": "Release-specific terms; commercial rights not established",
        "category": "object_detection", "license_status": "permission_required",
        "files": [
            {"name": "VisDrone_DET_train.zip", "id": "1a2oHjcEcwXP8oUF95qiwrqzACb2YlUhn", "estimated_size": 1_440_000_000, "kind": "archive"},
            {"name": "VisDrone_DET_val.zip", "id": "1bxK5zgLn0_L8x276eKkuYA_FzwCIjb59", "estimated_size": 70_000_000, "kind": "archive"},
            {"name": "VisDrone_DET_test-dev.zip", "id": "1PFdW_VFSCfZ_sTSZAGjQdifF_Xd5mf0V", "estimated_size": 280_000_000, "kind": "archive"},
        ],
        "notes": "Official VisDrone repository Google Drive files. Rights remain permission_required; download does not authorize commercial training.",
    },
    "m3ot_ccby4": {
        "provider": "figshare", "article_id": "28308887", "version": "2025",
        "license": "CC BY 4.0", "category": "multimodal", "license_status": "unknown",
        "notes": "File inventory and total size are resolved from the public Figshare API at download time; automatic download only if total <=10 GB.",
    },
    "songdo_traffic_ccby4": {
        "provider": "zenodo", "record_id": "17924857", "version": "2025-v2",
        "license": "CC BY 4.0", "category": "aerial_traffic", "license_status": "unknown",
        "manual_only": True,
        "manual_reason": "Paket lengkap Songdo Traffic sekitar 41 GB; gunakan impor manual untuk seluruh 80 arsip trajectory dan media.",
    },
    "songdo_traffic_sample_ccby4": {
        "provider": "zenodo", "record_id": "17924857", "version": "2025-v2-day-2022-10-04",
        "license": "CC BY 4.0", "category": "aerial_traffic", "license_status": "unknown",
        "include_regex": r"^(2022-10-04_[A-U]\.zip|orthophotos\.zip|master_frames\.zip|segmentations\.zip|LICENSE\.txt|README\.md)$",
        "notes": "One-day sample (2022-10-04) of 20 intersection trajectory archives plus orthophotos, master frames, segmentations, license and README. The full four-day record remains manual-only.",
    },
    "songdo_vision_2026_v2": {
        "provider": "zenodo", "record_id": "21728430", "version": "2026-v2",
        "license": "CC BY 4.0", "category": "object_detection", "license_status": "unknown",
        "include_names": ["train.zip", "test.zip"], "manual_only": True,
        "manual_reason": "Songdo Vision v2 sekitar 16.1 GB, melewati batas unduhan otomatis 10 GB.",
    },
    "dewil_rights_pending": {
        "provider": "zenodo", "record_id": "15736122", "version": "2024-v1",
        "license": "CC BY 4.0 (Zenodo record 15736122)", "category": "camera_motion",
        "license_status": "unknown", "include_regex": r".*\.zip$",
        "notes": "14 stabilized drone videos; Zenodo record lists CC BY 4.0. Operator confirms attribution and license review before training.",
    },
    "dronecrowd_research": {
        "provider": "google_drive", "version": "eccv2020-challenge", "license": "Ketentuan benchmark/research; konfirmasi lisensi sebelum penggunaan produksi",
        "category": "object_tracking", "license_status": "permission_required",
        "files": [
            {"name": "DroneCrowd_ECCV2020.zip", "id": "1HY3V4QObrVjzXUxL_J86oxn2bi7FMUgd", "estimated_size": 1_030_000_000, "kind": "archive"},
        ],
        "notes": "Challenge subset sekitar 1.03 GB; rights need review and training stays blocked by default.",
    },

}


def _dataset_rows() -> list[dict]:
    path = Path(__file__).resolve().parents[1] / "core" / "uaip" / "dataset_catalog.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    return rows if isinstance(rows, list) else rows.get("datasets", [])


def _catalog_row(dataset_id: str) -> dict:
    row = next((x for x in _dataset_rows() if x.get("dataset_id") == dataset_id), None)
    if not row:
        raise KeyError(f"Dataset {dataset_id} tidak ada dalam katalog resmi.")
    return row


def _job_root() -> Path:
    path = manager.root() / "download_jobs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _job_path(job_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", str(job_id or "")):
        raise ValueError("Download job ID tidak valid.")
    return _job_root() / f"{job_id}.json"


def _write_job(job: dict) -> dict:
    manager._atomic_json(_job_path(job["job_id"]), job)
    return job


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False


def list_download_jobs() -> list[dict]:
    rows = []
    now = time.time()
    host = socket.gethostname()
    for path in _job_root().glob("*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if row.get("status") in {"queued", "downloading", "verifying", "extracting"}:
                job_host = str(row.get("hostname") or "")
                age = max(0.0, now - float(row.get("updated_at") or 0))
                if job_host == host:
                    alive = _pid_alive(int(row.get("pid") or -1)) and age <= 90
                else:
                    # Cross-PC jobs heartbeat every 15s; stale after 90s means
                    # the other node/process probably stopped.
                    alive = age <= 90
                if not alive:
                    row.update({"status": "interrupted", "stage": "interrupted", "message": "Heartbeat download berhenti; file parsial dipertahankan. Tekan Resume."})
                    _write_job(row)
            rows.append(row)
        except Exception:
            continue
    return sorted(rows, key=lambda x: float(x.get("updated_at") or 0), reverse=True)


def get_download_job(job_id: str) -> dict:
    return json.loads(_job_path(job_id).read_text(encoding="utf-8"))


def _notify(message: str, key: str) -> None:
    try:
        from . import telegram_alerts
        telegram_alerts.enqueue_message(message[:3500], dedupe_key=key)
    except Exception:
        pass


def _http_json(url: str) -> dict:
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    last = None
    for attempt in range(4):
        try:
            with urlopen(req, timeout=45) as response:
                payload = response.read(32 * 1024 * 1024 + 1)
            if len(payload) > 32 * 1024 * 1024:
                raise RuntimeError("Metadata sumber terlalu besar; dibatasi 32 MiB.")
            value = json.loads(payload.decode("utf-8"))
            if not isinstance(value, dict):
                raise RuntimeError("Format metadata sumber tidak valid.")
            return value
        except HTTPError as exc:
            last = exc
            if exc.code not in _RETRYABLE or attempt == 3:
                raise RuntimeError(f"Metadata sumber HTTP {exc.code}.") from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            last = exc
            if attempt == 3:
                raise RuntimeError(f"Metadata sumber tidak dapat diakses: {type(exc).__name__}.") from exc
        time.sleep(min(8, 1.5 * (attempt + 1)))
    raise RuntimeError(f"Metadata sumber gagal: {last}")


def _resolve_zenodo(spec: dict) -> list[dict]:
    record_id = str(spec["record_id"])
    record = _http_json(f"https://zenodo.org/api/records/{record_id}")
    files = record.get("files") or []
    license_value = (record.get("metadata") or {}).get("license")
    if isinstance(license_value, dict):
        license_value = license_value.get("id") or license_value.get("title")
    if license_value:
        spec["resolved_license"] = str(license_value)[:300]
    selected_names = set(spec.get("include_names") or [])
    pattern = re.compile(spec["include_regex"]) if spec.get("include_regex") else None
    selected = []
    for item in files:
        name = str(item.get("key") or item.get("filename") or "")
        if selected_names and name not in selected_names:
            continue
        if pattern and not pattern.fullmatch(name):
            continue
        if not selected_names and not pattern:
            continue
        links = item.get("links") or {}
        url = links.get("content") or links.get("self")
        if not url:
            continue
        checksum = str(item.get("checksum") or "")
        md5 = checksum.split(":", 1)[1].lower() if checksum.lower().startswith("md5:") else None
        selected.append({"name": name, "url": url, "size_bytes": int(item.get("size") or 0),
                         "expected_md5": md5, "kind": "archive" if name.lower().endswith(manager.ALLOWED_ARCHIVE_SUFFIXES) else "file",
                         "provider": "zenodo"})
    if selected_names and selected_names - {x["name"] for x in selected}:
        missing = sorted(selected_names - {x["name"] for x in selected})
        raise RuntimeError("File katalog tidak ditemukan pada rekaman Zenodo: " + ", ".join(missing))
    if not selected:
        raise RuntimeError("Tidak ada file yang cocok dengan pilihan unduhan pada rekaman Zenodo.")
    return selected


def _resolve_figshare(spec: dict) -> list[dict]:
    article = _http_json(f"https://api.figshare.com/v2/articles/{quote(str(spec['article_id']))}")
    license_value = article.get("license")
    if isinstance(license_value, dict):
        license_value = license_value.get("name") or license_value.get("value") or license_value.get("url")
    if license_value:
        spec["resolved_license"] = str(license_value)[:300]
    selected = []
    for item in article.get("files") or []:
        name = str(item.get("name") or "")
        url = item.get("download_url")
        if not name or not url:
            continue
        selected.append({"name": name, "url": url, "size_bytes": int(item.get("size") or 0),
                         "expected_md5": str(item.get("supplied_md5") or "").lower() or None,
                         "kind": "archive" if name.lower().endswith(manager.ALLOWED_ARCHIVE_SUFFIXES) else "file",
                         "provider": "figshare"})
    if not selected:
        raise RuntimeError("Figshare API tidak mengembalikan file dataset.")
    return selected


def _resolve_assets(dataset_id: str) -> tuple[dict, list[dict]]:
    spec = SOURCES.get(dataset_id)
    if not spec:
        raise RuntimeError("Dataset ini belum memiliki konektor unduhan otomatis; gunakan sumber resmi dan unggah manual.")
    if spec.get("manual_only"):
        raise RuntimeError(str(spec.get("manual_reason") or "Dataset hanya tersedia melalui impor manual."))
    provider = spec.get("provider")
    if provider == "zenodo":
        assets = _resolve_zenodo(spec)
    elif provider == "figshare":
        assets = _resolve_figshare(spec)
    elif provider == "google_drive":
        assets = [dict(item, provider="google_drive", size_bytes=int(item.get("estimated_size") or 0), expected_md5=None)
                  for item in spec.get("files") or []]
    else:
        raise RuntimeError(f"Provider unduhan tidak didukung: {provider}")
    if not assets:
        raise RuntimeError("Katalog sumber tidak menghasilkan file unduhan.")
    total = sum(max(0, int(x.get("size_bytes") or 0)) for x in assets)
    if any(int(x.get("size_bytes") or 0) <= 0 for x in assets):
        raise RuntimeError("Ukuran file sumber tidak tersedia; unduhan otomatis ditahan sampai ukuran dapat diverifikasi.")
    if total >= MAX_AUTO_DATASET_BYTES:
        raise RuntimeError(f"Dataset berukuran {total / 1_000_000_000:.2f} GB, mencapai/melebihi batas otomatis 10 GB. Unduh manual lalu unggah melalui Dataset Manager.")
    return spec, assets


def _md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _download_http(asset: dict, target: Path, progress: Callable[[dict], None] | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    expected = int(asset.get("size_bytes") or 0)
    url = str(asset.get("url") or "")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    allowed_hosts = {"zenodo.org", "www.zenodo.org", "ndownloader.figshare.com", "figshare.com"}
    if parsed.scheme != "https" or host not in allowed_hosts:
        raise RuntimeError("Sumber file harus HTTPS dari host Zenodo/Figshare yang diizinkan.")
    for attempt in range(4):
        offset = part.stat().st_size if part.is_file() else 0
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        request = Request(url, headers=headers)
        try:
            with urlopen(request, timeout=90) as response:
                status = int(getattr(response, "status", response.getcode()) or 200)
                if offset and status == 206:
                    content_range = str(response.headers.get("Content-Range") or "")
                    match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)$", content_range, re.IGNORECASE)
                    if not match or int(match.group(1)) != offset:
                        raise RuntimeError(f"Server mengirim Content-Range yang tidak cocok untuk resume {asset['name']}; file parsial dipertahankan.")
                if offset and status != 206:
                    # Server ignored Range; restart safely rather than append a full response.
                    offset = 0
                mode = "ab" if offset and status == 206 else "wb"
                current = offset if mode == "ab" else 0
                with part.open(mode) as output:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        output.write(block)
                        current += len(block)
                        if current > expected:
                            raise RuntimeError(f"Sumber mengirim lebih dari ukuran terdaftar untuk {asset['name']}.")
                        if progress:
                            progress({"stage": "download", "file": asset["name"],
                                      "file_bytes": current, "file_total_bytes": expected,
                                      "initial_bytes": offset, "source_url": response.geturl(),
                                      "target_path": str(target)})
                    output.flush()
                    os.fsync(output.fileno())
            actual = part.stat().st_size
            if actual != expected:
                raise RuntimeError(f"Unduhan {asset['name']} belum lengkap: {actual}/{expected} byte. File parsial disimpan untuk resume.")
            os.replace(part, target)
            return
        except HTTPError as exc:
            if exc.code == 416 and part.is_file() and part.stat().st_size == expected:
                os.replace(part, target)
                return
            if exc.code not in _RETRYABLE or attempt == 3:
                raise RuntimeError(f"Unduhan {asset['name']} gagal: HTTP {exc.code}; file parsial dipertahankan.") from exc
        except (URLError, TimeoutError, OSError) as exc:
            if attempt == 3:
                raise RuntimeError(f"Unduhan {asset['name']} terputus: {type(exc).__name__}; file parsial dipertahankan untuk resume.") from exc
        time.sleep(min(10, 2 * (attempt + 1)))


def _download_gdrive(asset: dict, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        from .cloud_source_ingestion import _ensure_gdown
        gdown = _ensure_gdown()
    except Exception as exc:
        raise RuntimeError(f"Komponen Google Drive downloader tidak siap: {type(exc).__name__}: {str(exc)[:250]}") from exc
    result = gdown.download(id=str(asset["id"]), output=str(target), quiet=False,
                            use_cookies=False, resume=True)
    if not result or not target.is_file() or target.stat().st_size <= 0:
        raise RuntimeError(f"Google Drive gagal mengunduh {asset['name']}. Pastikan file sumber publik; file parsial dipertahankan bila tersedia.")
    estimated = int(asset.get("size_bytes") or 0)
    if estimated and target.stat().st_size > estimated * 1.25:
        quarantine = manager.root() / "quarantine" / target.parent.parent.parent.name / target.parent.parent.name
        quarantine.mkdir(parents=True, exist_ok=True)
        os.replace(target, quarantine / f"{target.name}.{uuid.uuid4().hex}.size-mismatch")
        raise RuntimeError(f"Ukuran aktual {asset['name']} jauh melebihi estimasi; file dipindahkan ke quarantine untuk review.")
    marker = target.with_name(target.name + ".dvp-complete.json")
    manager._atomic_json(marker, {"size_bytes": target.stat().st_size, "sha256": manager._sha256(target), "completed_at": time.time()})


def _send_progress(job: dict, update: dict) -> None:
    job.update(update)
    job["updated_at"] = time.time()
    _write_job(job)


def _download_dataset_impl(dataset_id: str, progress: Callable[[dict], None] | None = None) -> dict:
    """Download one reviewed source package, register, verify and extract it."""
    catalog_row = _catalog_row(dataset_id)
    spec, assets = _resolve_assets(dataset_id)
    total_bytes = sum(int(x.get("size_bytes") or 0) for x in assets)
    # Public Drive file sizes are catalogue estimates, so reserve a 25% margin.
    preflight_bytes = sum(int(x.get("size_bytes") or 0) * (1.25 if x.get("provider") == "google_drive" else 1.0) for x in assets)
    storage = manager.storage_status()
    if preflight_bytes > int(storage.get("available_after_reserve_bytes") or 0):
        raise RuntimeError(f"Storage tidak cukup. Estimasi kebutuhan dengan margin {preflight_bytes / 1_000_000_000:.2f} GB; tersedia setelah reserve {storage.get('available_after_reserve_bytes', 0) / 1_000_000_000:.2f} GB.")

    version = manager._safe_token(spec.get("version") or catalog_row.get("version") or "1.0", "Versi dataset", 80)
    dataset_root = manager.root() / "incoming" / dataset_id / version / "assets"
    dataset_root.mkdir(parents=True, exist_ok=True)
    completed_assets = []
    for index, asset in enumerate(assets, 1):
        name = Path(str(asset["name"])).name
        if not name or name in {".", ".."}:
            raise RuntimeError("Nama file dari sumber tidak valid.")
        target = dataset_root / name
        if target.is_symlink():
            raise RuntimeError(f"Target unduhan {name} adalah symlink; proses ditolak.")
        if target.is_file() and asset.get("provider") == "google_drive":
            marker = target.with_name(target.name + ".dvp-complete.json")
            complete = False
            marker_exists = marker.is_file()
            if marker_exists:
                try:
                    mark = json.loads(marker.read_text(encoding="utf-8"))
                    complete = (int(mark.get("size_bytes") or -1) == target.stat().st_size
                                and mark.get("sha256") == manager._sha256(target))
                except Exception:
                    complete = False
            if complete:
                if progress:
                    progress({"stage": "download", "file_index": index, "file_count": len(assets),
                              "file": name, "message": f"File Google Drive sudah lengkap, dilewati: {name}"})
            else:
                if marker_exists:
                    quarantine = manager.root() / "quarantine" / dataset_id / version
                    quarantine.mkdir(parents=True, exist_ok=True)
                    os.replace(target, quarantine / f"{target.name}.{uuid.uuid4().hex}.mismatch")
                    marker.unlink(missing_ok=True)
                if progress:
                    progress({"stage": "download", "file_index": index, "file_count": len(assets),
                              "file": name, "message": f"Melanjutkan file Google Drive: {name}"})
                _download_gdrive(asset, target)
        elif target.is_file():
            valid_existing = target.stat().st_size == int(asset.get("size_bytes") or target.stat().st_size)
            if valid_existing and asset.get("expected_md5"):
                valid_existing = _md5(target) == asset["expected_md5"]
            if valid_existing:
                if progress:
                    progress({"stage": "download", "file_index": index, "file_count": len(assets),
                              "file": name, "message": f"File sudah lengkap, dilewati: {name}"})
            else:
                quarantine = manager.root() / "quarantine" / dataset_id / version
                quarantine.mkdir(parents=True, exist_ok=True)
                os.replace(target, quarantine / f"{target.name}.{uuid.uuid4().hex}.mismatch")
                raise RuntimeError(f"File {name} tidak cocok dengan ukuran/checksum terdaftar dan dipindahkan ke quarantine.")
        else:
            if progress:
                progress({"stage": "download", "file_index": index, "file_count": len(assets),
                          "file": name, "message": f"Mengunduh {name}"})
            if asset.get("provider") == "google_drive":
                _download_gdrive(asset, target)
            else:
                _download_http(asset, target, progress)
        actual_size = target.stat().st_size
        md5 = _md5(target) if asset.get("expected_md5") else None
        if asset.get("expected_md5") and md5 != asset["expected_md5"]:
            quarantine = manager.root() / "quarantine" / dataset_id / version
            quarantine.mkdir(parents=True, exist_ok=True)
            os.replace(target, quarantine / f"{target.name}.{uuid.uuid4().hex}.md5-mismatch")
            raise RuntimeError(f"MD5 {name} tidak cocok; file dipindahkan ke quarantine. Ulangi Resume untuk mengunduh ulang.")
        completed_assets.append({"path": str(target.resolve()), "name": name,
                                  "size_bytes": actual_size, "expected_md5": asset.get("expected_md5"),
                                  "kind": asset.get("kind") or ("archive" if name.lower().endswith(manager.ALLOWED_ARCHIVE_SUFFIXES) else "file"),
                                  "source_url": asset.get("url") or f"https://drive.google.com/file/d/{asset.get('id')}/view"})
        if progress:
            progress({"stage": "download", "file_index": index, "file_count": len(assets),
                      "file": name, "file_bytes": actual_size, "file_total_bytes": actual_size,
                      "overall_bytes": sum(x["size_bytes"] for x in completed_assets),
                      "overall_total_bytes": total_bytes, "message": f"Selesai {name}"})

    actual_total = sum(int(x["size_bytes"]) for x in completed_assets)
    if actual_total >= MAX_AUTO_DATASET_BYTES:
        raise RuntimeError(f"Ukuran unduhan aktual mencapai/melebihi batas otomatis 10 GB ({actual_total / 1_000_000_000:.2f} GB); gunakan impor manual.")
    # All source assets have been downloaded. Register the bundle once; no giant
    # re-zip/copy operation is performed, so the dataset is not duplicated.
    metadata = {
        "dataset_id": dataset_id, "name": catalog_row.get("name") or dataset_id,
        "version": version, "license": spec.get("resolved_license") or spec.get("license") or catalog_row.get("license") or "Belum diverifikasi",
        "license_status": spec.get("license_status") or "unknown", "source_url": catalog_row.get("source_url"),
        "category": spec.get("category") or "general", "notes": spec.get("notes") or "Official source download",
        "rights_review_confirmed": False,
    }
    if progress: progress({"stage": "register", "message": "Mendaftarkan paket dataset"})
    row = manager.register_download_bundle(metadata, completed_assets)
    if progress: progress({"stage": "verify", "message": "Memeriksa checksum, arsip, dan kapasitas ekstraksi"})
    row = manager.verify_dataset(dataset_id, version)
    if progress: progress({"stage": "extract", "message": "Mengekstrak dataset ke storage persisten"})
    row = manager.extract_dataset(dataset_id, version)
    return row



@contextmanager
def _download_file_lock():
    """Cross-process lock; also coordinates separate DVP nodes on shared SMB storage."""
    lock_path = manager.root() / "download_manager.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stream = lock_path.open("a+b")
    stream.seek(0, os.SEEK_END)
    if stream.tell() == 0:
        stream.write(b"\0")
        stream.flush()
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError) as exc:
        stream.close()
        raise RuntimeError("Download dataset lain sedang berjalan pada proses/PC lain yang memakai storage ini. Tunggu selesai, lalu pilih Resume.") from exc
    try:
        yield
    finally:
        try:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        stream.close()


def download_dataset(dataset_id: str, progress: Callable[[dict], None] | None = None) -> dict:
    """Acquire the persistent cross-process lock and run the full install pipeline."""
    with _download_file_lock():
        return _download_dataset_impl(dataset_id, progress=progress)

def catalog_status() -> list[dict]:
    rows = _dataset_rows()
    installed = {(x.get("dataset_id"), x.get("version")): x for x in manager.list_datasets()}
    latest_jobs = {}
    for job in list_download_jobs():
        if job.get("dataset_id") not in latest_jobs:
            latest_jobs[job.get("dataset_id")] = job
    manual_required = {dataset_id: (job.get("error") or job.get("message"))
                       for dataset_id, job in latest_jobs.items() if job.get("status") == "manual_required"}
    result = []
    for row in rows:
        dataset_id = row.get("dataset_id")
        spec = SOURCES.get(dataset_id)
        version = manager._safe_token((spec or {}).get("version") or row.get("version") or "1.0", "Versi dataset", 80)
        record = dict(row)
        if spec and not spec.get("manual_only"):
            estimate = sum(int(x.get("estimated_size") or 0) for x in spec.get("files") or [])
            meta = row.get("metadata") or {}
            approx_gb = meta.get("download_size_gb_estimate") or meta.get("download_size_gb")
            if not estimate and approx_gb:
                estimate = int(float(approx_gb) * 1_000_000_000)
            record["download"] = {"supported": True, "provider": spec.get("provider"),
                                   "max_dataset_gb": 10, "estimated_size_bytes": estimate or None,
                                   "estimated_size_label": f"~{float(approx_gb):.2f} GB (cek aktual)" if approx_gb else (f"~{estimate / 1_000_000_000:.2f} GB" if estimate else "Diperiksa dari API sumber saat dipilih"),
                                   "rights_gate": spec.get("license_status") or "unknown"}
        else:
            reason = (spec or {}).get("manual_reason") or ("Dataset besar/ukuran tidak terverifikasi atau sumber memerlukan akses/persetujuan manual." if not spec else "")
            record["download"] = {"supported": False, "manual_reason": reason,
                                   "max_dataset_gb": 10}
        if dataset_id in manual_required:
            record["download"] = {"supported": False, "manual_reason": str(manual_required[dataset_id]),
                                   "max_dataset_gb": 10}
        row_installed = installed.get((dataset_id, version))
        if row_installed:
            record["installed"] = {"status": row_installed.get("status"),
                                   "training_ready": bool(row_installed.get("training_ready")),
                                   "extraction_path": row_installed.get("extraction_path")}
        result.append(record)
    return result


def _run_job(job: dict) -> None:
    job.update({"status": "downloading", "stage": "download", "pid": os.getpid(), "hostname": socket.gethostname(), "started_at": time.time(), "updated_at": time.time()})
    _write_job(job)
    heartbeat_stop = threading.Event()
    def heartbeat() -> None:
        while not heartbeat_stop.wait(15):
            job["updated_at"] = time.time()
            try: _write_job(job)
            except Exception: pass
    heartbeat_thread = threading.Thread(target=heartbeat, name=f"dvp-dataset-heartbeat-{job['job_id'][:8]}", daemon=True)
    heartbeat_thread.start()
    _notify(f"UAIP · DOWNLOAD DATASET DIMULAI\n{job['dataset_id']}\nBatas otomatis: 10 GB per dataset.", f"dataset-download-start:{job['job_id']}")
    try:
        def progress(update: dict) -> None:
            job.update(update)
            if update.get("stage"):
                job["stage"] = update["stage"]
            job["status"] = {"verify": "verifying", "extract": "extracting"}.get(job.get("stage"), "downloading")
            job["updated_at"] = time.time()
            _write_job(job)
        row = download_dataset(job["dataset_id"], progress=progress)
        job.update({"status": "completed", "stage": "completed", "dataset_version": row.get("version"),
                    "dataset_status": row.get("status"), "extraction_path": row.get("extraction_path"),
                    "completed_at": time.time(), "updated_at": time.time(), "message": "Download, verifikasi, ekstraksi dan registrasi selesai."})
        _write_job(job)
        _notify(f"UAIP · DATASET TERUNDUH DAN TERPASANG\n{row.get('name')} · {row.get('dataset_id')}:{row.get('version')}\nStatus: {row.get('status')}\nLisensi: {row.get('license')} · review: {row.get('license_status')}\nLokasi: {row.get('extraction_path')}",
                f"dataset-download-complete:{job['job_id']}")
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {str(exc)[:700]}"
        manual_required = any(token in error_text.lower() for token in ["mencapai/melebihi batas otomatis 10 gb", "ukuran file sumber tidak tersedia", "google drive gagal", "http 403", "http 404", "manual-only", "ukuran aktual", "arsip zip rusak", "crc zip gagal", "path traversal", "symlink", "rasio kompresi", "ukuran hasil ekstraksi mencapai/melebihi batas otomatis 10 gb", "ukuran unduhan aktual mencapai/melebihi batas otomatis 10 gb"])
        job.update({"status": "manual_required" if manual_required else "failed",
                    "stage": "manual_required" if manual_required else "failed", "error": error_text,
                    "updated_at": time.time(), "failed_at": time.time(),
                    "message": "Sumber/ukuran memerlukan impor manual." if manual_required else "Unduhan/proses gagal. File parsial dipertahankan bila tersedia; ulangi dengan Resume."})
        _write_job(job)
        _notify(f"UAIP · DOWNLOAD DATASET {'PERLU IMPOR MANUAL' if manual_required else 'GAGAL'}\n{job['dataset_id']}\n{job['error'][:700]}\nFile parsial dipertahankan untuk resume bila relevan.",
                f"dataset-download-failed:{job['job_id']}")
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=1.0)
        with _JOB_LOCK:
            _ACTIVE.pop(job["job_id"], None)


def start_download_job(dataset_id: str) -> dict:
    _catalog_row(dataset_id)
    spec = SOURCES.get(dataset_id)
    if not spec or spec.get("manual_only"):
        reason = (spec or {}).get("manual_reason") or "Dataset ini hanya tersedia melalui unduhan/impor manual."
        raise ValueError(reason)
    with _JOB_LOCK:
        for current in list_download_jobs():
            if current.get("status") in {"queued", "downloading", "verifying", "extracting"}:
                if current.get("dataset_id") == dataset_id:
                    return current
                raise RuntimeError(f"Unduhan dataset lain masih berjalan pada {current.get('hostname')}: {current.get('dataset_id')}. Tunggu selesai agar storage tidak overcommit.")
        for thread_id, thread in list(_ACTIVE.items()):
            if thread.is_alive():
                current = get_download_job(thread_id)
                if current.get("dataset_id") == dataset_id:
                    return current
                raise RuntimeError(f"Unduhan dataset lain masih berjalan: {current.get('dataset_id')}. Tunggu selesai agar storage tidak overcommit.")
        job_id = uuid.uuid4().hex
        job = {"job_id": job_id, "dataset_id": dataset_id, "status": "queued", "stage": "queued",
               "created_at": time.time(), "updated_at": time.time(), "pid": os.getpid(), "hostname": socket.gethostname(),
               "message": "Menunggu worker download lokal."}
        _write_job(job)
        thread = threading.Thread(target=_run_job, args=(job,), name=f"dvp-dataset-{dataset_id}", daemon=True)
        _ACTIVE[job_id] = thread
        thread.start()
        return job


def resume_download_job(job_id: str) -> dict:
    job = get_download_job(job_id)
    if job.get("status") not in {"failed", "interrupted", "cancelled"}:
        raise ValueError("Hanya unduhan gagal/terputus yang dapat di-resume.")
    resumed = start_download_job(job["dataset_id"])
    job.update({"status": "resumed", "stage": "resumed", "resumed_as": resumed.get("job_id"),
                "updated_at": time.time(), "message": f"Resume dijalankan pada job {resumed.get('job_id')}. File parsial tetap digunakan."})
    _write_job(job)
    return resumed
