"""Persistent dataset intake, official-download bundle registration and validation.

Official-source fetching is isolated in dataset_downloader.py. This service owns
persistent manifests, manual upload/import, per-asset integrity checks, safe
multi-asset extraction, preparation and the shared dataset repository.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import tarfile
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from ..core.config import paths

DEFAULT_CHUNK_BYTES = 8 * 1024 * 1024
MAX_CHUNK_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 500_000
MAX_SCAN_FILES = 500_000
ALLOWED_ARCHIVE_SUFFIXES = (".zip", ".tar", ".tar.gz", ".tgz")
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".mts", ".ts"}
LICENSE_STATES = {"unknown", "commercial_allowed", "research_only", "permission_required"}


def root() -> Path:
    base = Path(paths.data).expanduser().resolve()
    target = base / "datasets"
    target.mkdir(parents=True, exist_ok=True)
    for name in ("inbox", "uploads", "incoming", "staging", "raw", "processed", "manifests", "quarantine", "logs"):
        (target / name).mkdir(parents=True, exist_ok=True)
    return target


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".partial")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def _safe_token(value: str, field: str, max_len: int = 100) -> str:
    text = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(value or "").strip()).strip("_-").lower()
    if not text or len(text) > max_len:
        raise ValueError(f"{field} tidak valid; gunakan huruf, angka, garis bawah, atau tanda hubung.")
    return text


def _manifest_path(dataset_id: str, version: str) -> Path:
    ident = _safe_token(dataset_id, "Dataset ID")
    ver = _safe_token(version, "Versi dataset", 80)
    return root() / "manifests" / ident / f"{ver}.json"


def _read_manifest(dataset_id: str, version: str) -> dict:
    path = _manifest_path(dataset_id, version)
    if not path.is_file():
        raise KeyError(f"Dataset {dataset_id}:{version} tidak ditemukan di Dataset Manager.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("Manifest dataset rusak dan perlu dipulihkan dari backup.") from exc
    if not isinstance(value, dict):
        raise ValueError("Format manifest dataset tidak valid.")
    return value


def _write_manifest(value: dict) -> dict:
    path = _manifest_path(value["dataset_id"], value["version"])
    value["updated_at"] = time.time()
    _atomic_json(path, value)
    return value


def _archive_suffix(filename: str) -> str:
    name = Path(str(filename)).name
    lower = name.lower()
    suffix = next((x for x in ALLOWED_ARCHIVE_SUFFIXES if lower.endswith(x)), "")
    if not suffix:
        raise ValueError("Format arsip belum didukung. Gunakan ZIP, TAR, TAR.GZ, atau TGZ.")
    return suffix


def _upload_session_path(upload_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", str(upload_id or "")):
        raise ValueError("Upload ID tidak valid.")
    return root() / "uploads" / upload_id / "session.json"


def _read_session(upload_id: str) -> dict:
    path = _upload_session_path(upload_id)
    if not path.is_file():
        raise KeyError("Sesi upload tidak ditemukan atau sudah kedaluwarsa.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("Status sesi upload rusak.") from exc
    if not isinstance(value, dict):
        raise ValueError("Status sesi upload tidak valid.")
    return value


def storage_status() -> dict:
    base = root()
    usage = shutil.disk_usage(base)
    try:
        max_gb = float(os.environ.get("DVP_DATASET_MAX_UPLOAD_GB", "100"))
    except (TypeError, ValueError):
        max_gb = 100.0
    try:
        reserve_gb = float(os.environ.get("DVP_DATASET_DISK_RESERVE_GB", "1"))
    except (TypeError, ValueError):
        reserve_gb = 1.0
    max_bytes = max(1, int(max_gb * 1024**3))
    reserve_bytes = max(0, int(reserve_gb * 1024**3))
    pending_reserved = 0
    for session_path in (base / "uploads").glob("*/session.json"):
        try:
            session = json.loads(session_path.read_text(encoding="utf-8"))
            if session.get("status") != "uploading": continue
            size = max(0, int(session.get("size_bytes") or 0))
            chunk_dir = session_path.parent / "chunks"
            received = sum(p.stat().st_size for p in chunk_dir.glob("*.part") if p.is_file()) if chunk_dir.is_dir() else 0
            pending_reserved += max(0, size - received)
        except Exception:
            continue
    available = max(0, usage.free - reserve_bytes - pending_reserved)
    return {
        "storage_root": str(base),
        "inbox_path": str(base / "inbox"),
        "incoming_path": str(base / "incoming"),
        "downloads_path": str(base / "download_jobs"),
        "raw_path": str(base / "raw"),
        "processed_path": str(base / "processed"),
        "manifests_path": str(base / "manifests"),
        "total_bytes": usage.total,
        "free_bytes": usage.free,
        "available_after_reserve_bytes": available,
        "disk_reserve_bytes": reserve_bytes,
        "reserved_pending_upload_bytes": pending_reserved,
        "configured_max_upload_bytes": max_bytes,
        "effective_max_upload_bytes": min(max_bytes, available),
        "chunk_size_bytes": DEFAULT_CHUNK_BYTES,
        "automatic_dataset_download": True,
        "automatic_dataset_download_limit_bytes": 10_000_000_000,
        "supported_archives": list(ALLOWED_ARCHIVE_SUFFIXES),
    }


def init_upload(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Metadata upload tidak valid.")
    dataset_id = _safe_token(payload.get("dataset_id"), "Dataset ID")
    version = _safe_token(payload.get("version") or "1.0", "Versi dataset", 80)
    name = str(payload.get("name") or "").strip()[:200]
    if len(name) < 2:
        raise ValueError("Nama dataset minimal dua karakter.")
    filename = Path(str(payload.get("filename") or "")).name
    suffix = _archive_suffix(filename)
    size = int(payload.get("size_bytes") or 0)
    if size <= 0:
        raise ValueError("File dataset kosong atau ukuran tidak valid.")
    storage = storage_status()
    if size > int(storage["effective_max_upload_bytes"]):
        raise ValueError(f"Ukuran file melewati batas upload yang tersedia ({storage['effective_max_upload_bytes']} byte setelah cadangan disk). Periksa storage atau ubah DVP_DATASET_MAX_UPLOAD_GB.")
    expected_sha = str(payload.get("sha256") or "").strip().lower()
    if expected_sha and not re.fullmatch(r"[a-f0-9]{64}", expected_sha):
        raise ValueError("SHA-256 harus 64 karakter heksadesimal.")
    fingerprint = str(payload.get("fingerprint") or "").strip().lower()
    if fingerprint and not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
        raise ValueError("Fingerprint file harus 64 karakter heksadesimal.")
    license_status = str(payload.get("license_status") or "unknown").strip().lower()
    if license_status not in LICENSE_STATES:
        raise ValueError("Status hak penggunaan dataset tidak dikenal.")
    rights_review_confirmed = bool(payload.get("rights_review_confirmed"))
    if license_status in {"commercial_allowed", "research_only"} and not rights_review_confirmed:
        raise ValueError("Konfirmasi review lisensi wajib untuk memilih komersial atau riset/nonkomersial.")
    manifest_path = _manifest_path(dataset_id, version)
    if manifest_path.is_file():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        if existing.get("archive_path") or existing.get("upload_state") == "uploading":
            raise ValueError("Dataset ID dan versi ini sudah memiliki arsip atau upload aktif. Gunakan versi berbeda atau selesaikan sesi sebelumnya.")
    upload_id = uuid.uuid4().hex
    chunk_size = min(MAX_CHUNK_BYTES, max(DEFAULT_CHUNK_BYTES, int(payload.get("chunk_size_bytes") or DEFAULT_CHUNK_BYTES)))
    chunk_count = int(math.ceil(size / chunk_size))
    session_dir = root() / "uploads" / upload_id
    (session_dir / "chunks").mkdir(parents=True, exist_ok=True)
    session = {
        "upload_id": upload_id, "dataset_id": dataset_id, "version": version, "name": name,
        "filename": filename, "suffix": suffix, "size_bytes": size,
        "expected_sha256": expected_sha or None, "upload_fingerprint": fingerprint or None,
        "chunk_size_bytes": chunk_size,
        "chunk_count": chunk_count, "received_chunks": [], "status": "uploading",
        "license": str(payload.get("license") or "Belum diverifikasi")[:300],
        "license_status": license_status,
        "source_url": str(payload.get("source_url") or "").strip()[:1000] or None,
        "category": str(payload.get("category") or "general")[:80],
        "notes": str(payload.get("notes") or "")[:1000],
        "rights_review_confirmed": rights_review_confirmed,
        "created_at": time.time(), "updated_at": time.time(),
    }
    _atomic_json(session_dir / "session.json", session)
    return {k: session[k] for k in ("upload_id", "dataset_id", "version", "filename", "size_bytes", "chunk_size_bytes", "chunk_count", "status")}


def upload_status(upload_id: str) -> dict:
    session = _read_session(upload_id)
    chunk_dir = _upload_session_path(upload_id).parent / "chunks"
    received = []
    for index in range(int(session["chunk_count"])):
        part = chunk_dir / f"{index:06d}.part"
        if part.is_file():
            expected = min(int(session["chunk_size_bytes"]), int(session["size_bytes"]) - index * int(session["chunk_size_bytes"]))
            if part.stat().st_size == expected:
                received.append(index)
    session["received_chunks"] = received
    missing = [i for i in range(int(session["chunk_count"])) if i not in set(received)]
    return {"upload_id": upload_id, "status": session.get("status"), "filename": session.get("filename"),
            "size_bytes": session.get("size_bytes"), "chunk_size_bytes": session.get("chunk_size_bytes"),
            "chunk_count": session.get("chunk_count"), "upload_fingerprint": session.get("upload_fingerprint"), "received_chunks": received,
            "missing_chunks": missing, "progress_percent": round(100 * len(received) / max(1, int(session["chunk_count"])), 2)}


def list_uploads() -> list[dict]:
    result = []
    base = root() / "uploads"
    for path in base.iterdir():
        session_path = path / "session.json"
        if not path.is_dir() or not session_path.is_file():
            continue
        try:
            session = json.loads(session_path.read_text(encoding="utf-8"))
            if session.get("status") != "completed":
                state = upload_status(path.name)
                result.append({"upload_id": path.name, "dataset_id": session.get("dataset_id"),
                               "version": session.get("version"), "filename": session.get("filename"),
                               "size_bytes": session.get("size_bytes"), "status": session.get("status"),
                               "progress_percent": state.get("progress_percent"),
                               "missing_chunks": len(state.get("missing_chunks") or [])})
        except Exception:
            continue
    return sorted(result, key=lambda x: x.get("filename") or "")


def write_chunk(upload_id: str, index: int, data: bytes) -> dict:
    session = _read_session(upload_id)
    if session.get("status") != "uploading":
        raise ValueError("Sesi upload sudah ditutup.")
    index = int(index)
    if index < 0 or index >= int(session["chunk_count"]):
        raise ValueError("Nomor chunk di luar rentang.")
    expected = min(int(session["chunk_size_bytes"]), int(session["size_bytes"]) - index * int(session["chunk_size_bytes"]))
    if not data or len(data) != expected or len(data) > MAX_CHUNK_BYTES:
        raise ValueError(f"Ukuran chunk {index} tidak cocok; diharapkan {expected} byte.")
    chunk_dir = _upload_session_path(upload_id).parent / "chunks"
    target = chunk_dir / f"{index:06d}.part"
    digest = hashlib.sha256(data).hexdigest()
    if target.is_file():
        if target.stat().st_size == expected and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            return {"upload_id": upload_id, "chunk": index, "accepted": True, "duplicate": True}
        raise ValueError("Chunk sudah ada dengan isi berbeda. Batalkan sesi dan mulai ulang agar tidak terjadi korupsi.")
    temp = target.with_suffix(".partial")
    with temp.open("wb") as handle:
        handle.write(data); handle.flush(); os.fsync(handle.fileno())
    os.replace(temp, target)
    return {"upload_id": upload_id, "chunk": index, "accepted": True, "duplicate": False}


def complete_upload(upload_id: str) -> dict:
    session = _read_session(upload_id)
    if session.get("status") == "completed":
        return _read_manifest(session["dataset_id"], session["version"])
    state = upload_status(upload_id)
    if state["missing_chunks"]:
        raise ValueError(f"Upload belum lengkap; {len(state['missing_chunks'])} chunk masih hilang.")
    session_dir = _upload_session_path(upload_id).parent
    dest_dir = root() / "incoming" / session["dataset_id"] / session["version"]
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / session["filename"]
    if dest.exists():
        raise ValueError("Arsip tujuan sudah ada. File tidak ditimpa otomatis.")
    temp = dest.with_name(dest.name + ".partial")
    digest = hashlib.sha256(); total = 0
    try:
        with temp.open("wb") as output:
            for index in range(int(session["chunk_count"])):
                part = session_dir / "chunks" / f"{index:06d}.part"
                with part.open("rb") as source:
                    while True:
                        block = source.read(1024 * 1024)
                        if not block: break
                        total += len(block); digest.update(block); output.write(block)
            output.flush(); os.fsync(output.fileno())
        sha = digest.hexdigest()
        if total != int(session["size_bytes"]):
            raise ValueError("Ukuran hasil penggabungan tidak cocok dengan ukuran upload.")
        if session.get("expected_sha256") and sha != session["expected_sha256"]:
            raise ValueError("SHA-256 hasil upload tidak cocok dengan hash yang diberikan. Chunk tetap disimpan agar bisa diperiksa.")
        os.replace(temp, dest)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    manifest = {
        "dataset_id": session["dataset_id"], "name": session["name"], "version": session["version"],
        "license": session["license"], "license_status": session["license_status"],
        "rights_review_confirmed": bool(session.get("rights_review_confirmed")),
        "source_url": session.get("source_url"), "category": session.get("category"),
        "notes": session.get("notes"), "status": "uploaded", "upload_state": "completed",
        "archive_path": str(dest.resolve()), "archive_filename": dest.name,
        "archive_size_bytes": total, "archive_sha256": sha,
        "created_at": session.get("created_at"), "updated_at": time.time(),
        "verification": None, "extraction_path": None, "preparation": None,
        "training_ready": False,
    }
    _write_manifest(manifest)
    session.update({"status": "completed", "received_chunks": list(range(int(session["chunk_count"]))), "completed_at": time.time()})
    _atomic_json(session_dir / "session.json", session)
    shutil.rmtree(session_dir / "chunks", ignore_errors=True)
    return manifest


def import_local_archive(archive_path: str | Path, metadata: dict) -> dict:
    """Register a manually downloaded archive from the local inbox (CLI workflow)."""
    source_raw = Path(archive_path).expanduser()
    if source_raw.is_symlink():
        raise ValueError("Sumber harus berupa file arsip reguler, bukan symlink.")
    source = source_raw.resolve(strict=True)
    if not source.is_file():
        raise ValueError("Sumber harus berupa file arsip reguler, bukan symlink.")
    suffix = _archive_suffix(source.name)
    dataset_id = _safe_token(metadata.get("dataset_id"), "Dataset ID")
    version = _safe_token(metadata.get("version") or "1.0", "Versi dataset", 80)
    name = str(metadata.get("name") or source.stem).strip()[:200]
    license_status = str(metadata.get("license_status") or "unknown").lower()
    if license_status not in LICENSE_STATES: raise ValueError("Status lisensi tidak valid.")
    rights_review_confirmed = bool(metadata.get("rights_review_confirmed"))
    if license_status in {"commercial_allowed", "research_only"} and not rights_review_confirmed:
        raise ValueError("Konfirmasi review lisensi wajib untuk memilih komersial atau riset/nonkomersial.")
    dest_dir = root() / "incoming" / dataset_id / version
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / source.name
    if dest.exists(): raise ValueError("Arsip dataset tujuan sudah ada; gunakan versi berbeda.")
    inbox_root = (root() / "inbox").resolve()
    if source.is_relative_to(inbox_root):
        # Inbox and incoming share the same persistent volume: move the archive
        # atomically to avoid doubling disk use for multi-gigabyte datasets.
        os.replace(source, dest)
    else:
        free = storage_status()["available_after_reserve_bytes"]
        if source.stat().st_size > free: raise ValueError("Ruang disk tidak cukup setelah cadangan storage.")
        temp = dest.with_name(dest.name + ".partial")
        shutil.copy2(source, temp); os.replace(temp, dest)
    sha = _sha256(dest)
    manifest = {"dataset_id": dataset_id, "name": name, "version": version,
        "license": str(metadata.get("license") or "Belum diverifikasi")[:300],
        "license_status": license_status, "source_url": str(metadata.get("source_url") or "")[:1000] or None,
        "category": str(metadata.get("category") or "general")[:80], "notes": str(metadata.get("notes") or "")[:1000],
        "rights_review_confirmed": rights_review_confirmed,
        "status": "uploaded", "upload_state": "local_import", "archive_path": str(dest.resolve()),
        "archive_filename": dest.name, "archive_size_bytes": dest.stat().st_size,
        "archive_sha256": sha, "created_at": time.time(), "updated_at": time.time(),
        "verification": None, "extraction_path": None, "preparation": None, "training_ready": False}
    return _write_manifest(manifest)



def register_download_bundle(metadata: dict, assets: list[dict]) -> dict:
    """Register a multi-file official download without re-zipping/copying assets."""
    if not isinstance(metadata, dict) or not isinstance(assets, list) or not assets:
        raise ValueError("Metadata atau daftar file unduhan tidak valid.")
    dataset_id = _safe_token(metadata.get("dataset_id"), "Dataset ID")
    version = _safe_token(metadata.get("version") or "1.0", "Versi dataset", 80)
    name = str(metadata.get("name") or dataset_id).strip()[:200]
    license_status = str(metadata.get("license_status") or "unknown").strip().lower()
    if license_status not in LICENSE_STATES:
        raise ValueError("Status lisensi dataset tidak valid.")
    bundle_root = (root() / "incoming" / dataset_id / version).resolve()
    bundle_root.mkdir(parents=True, exist_ok=True)
    rows = []
    total_size = 0
    for asset in assets:
        path_raw = Path(str(asset.get("path") or "")).expanduser()
        if path_raw.is_symlink():
            raise ValueError("File unduhan tidak boleh berupa symlink.")
        path = path_raw.resolve(strict=True)
        if not path.is_file() or not path.is_relative_to(bundle_root):
            raise ValueError("Semua aset unduhan harus berupa file reguler di folder incoming dataset yang sesuai.")
        size = path.stat().st_size
        if size <= 0:
            raise ValueError(f"File unduhan kosong: {path.name}")
        kind = str(asset.get("kind") or ("archive" if path.name.lower().endswith(ALLOWED_ARCHIVE_SUFFIXES) else "file"))
        if kind not in {"archive", "file"}:
            raise ValueError("Jenis aset unduhan tidak dikenal.")
        rows.append({"relative_path": path.relative_to(bundle_root).as_posix(), "name": path.name,
                     "size_bytes": size, "sha256": _sha256(path),
                     "expected_md5": str(asset.get("expected_md5") or "").lower() or None,
                     "kind": kind, "source_url": str(asset.get("source_url") or "")[:1200] or None})
        total_size += size
    manifest_path = _manifest_path(dataset_id, version)
    if manifest_path.is_file():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        existing_assets = existing.get("download_assets") or []
        if existing_assets and existing.get("status") in {"downloaded", "integrity_verified", "extracted", "prepared", "prepared_with_blockers"}:
            if [(x.get("name"), x.get("size_bytes")) for x in existing_assets] == [(x.get("name"), x.get("size_bytes")) for x in rows]:
                return existing
        if existing.get("archive_path") or existing_assets:
            raise ValueError("Dataset ID dan versi sudah terdaftar. Gunakan versi berbeda atau periksa manifest yang ada.")
    primary = next((x for x in rows if x["kind"] == "archive"), None)
    manifest = {"dataset_id": dataset_id, "name": name, "version": version,
        "license": str(metadata.get("license") or "Belum diverifikasi")[:300],
        "license_status": license_status, "source_url": str(metadata.get("source_url") or "")[:1200] or None,
        "category": str(metadata.get("category") or "general")[:80], "notes": str(metadata.get("notes") or "")[:1500],
        "rights_review_confirmed": False, "status": "downloaded", "upload_state": "official_source_download",
        "archive_path": str((bundle_root / primary["relative_path"]).resolve()) if primary else None,
        "archive_filename": primary["name"] if primary else None,
        "archive_size_bytes": total_size, "archive_sha256": primary["sha256"] if primary else None,
        "download_assets": rows, "created_at": time.time(), "updated_at": time.time(),
        "verification": None, "extraction_path": None, "preparation": None, "training_ready": False}
    return _write_manifest(manifest)


def _inspect_archive_file(archive: Path) -> dict:
    suffix = _archive_suffix(archive.name)
    entries = 0
    uncompressed = 0
    suspicious = []
    if suffix == ".zip":
        try:
            with zipfile.ZipFile(archive, "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ARCHIVE_ENTRIES:
                    raise ValueError("Jumlah entri ZIP melebihi batas keamanan.")
                entries = len(infos)
                for info in infos:
                    if info.is_dir():
                        continue
                    _safe_archive_name(info.filename)
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == 0o120000:
                        raise ValueError("Arsip ZIP mengandung symlink; ekstraksi ditolak.")
                    if info.flag_bits & 0x1:
                        raise ValueError("ZIP terenkripsi tidak didukung.")
                    uncompressed += int(info.file_size)
                    if info.file_size > 0 and info.compress_size == 0:
                        raise ValueError("Rasio kompresi ZIP tidak valid.")
                    if info.compress_size > 0 and info.file_size / info.compress_size > 500:
                        suspicious.append(info.filename[:160])
                bad = zf.testzip()
                if bad:
                    raise ValueError(f"CRC ZIP gagal pada file {bad[:160]}.")
        except zipfile.BadZipFile as exc:
            raise ValueError("Arsip ZIP rusak atau bukan ZIP valid.") from exc
    else:
        mode = "r:gz" if suffix in (".tar.gz", ".tgz") else "r:"
        try:
            with tarfile.open(archive, mode) as tf:
                members = tf.getmembers()
                if len(members) > MAX_ARCHIVE_ENTRIES:
                    raise ValueError("Jumlah entri TAR melebihi batas keamanan.")
                entries = len(members)
                for member in members:
                    if member.isdir():
                        continue
                    _safe_archive_name(member.name)
                    if not member.isfile():
                        raise ValueError("TAR berisi symlink, hardlink, device, atau entri khusus.")
                    uncompressed += int(member.size)
        except tarfile.TarError as exc:
            raise ValueError("Arsip TAR rusak atau tidak valid.") from exc
    if suspicious:
        raise ValueError("Arsip memiliki rasio kompresi ekstrem: " + ", ".join(suspicious[:5]))
    return {"entry_count": entries, "uncompressed_bytes": uncompressed}


def _extract_archive_to(archive: Path, destination: Path, max_bytes: int) -> tuple[int, int]:
    destination.mkdir(parents=True, exist_ok=True)
    total = 0
    count = 0
    suffix = _archive_suffix(archive.name)
    if suffix == ".zip":
        with zipfile.ZipFile(archive, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = _safe_archive_name(info.filename)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise ValueError("Symlink ditemukan saat ekstraksi.")
                target = (destination / rel).resolve()
                if not target.is_relative_to(destination.resolve()):
                    raise ValueError("Path traversal terdeteksi saat ekstraksi.")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as source, target.open("xb") as output:
                    while True:
                        block = source.read(1024 * 1024)
                        if not block:
                            break
                        total += len(block)
                        if total > max_bytes:
                            raise ValueError("Ukuran ekstraksi melebihi hasil verifikasi.")
                        output.write(block)
                count += 1
    else:
        mode = "r:gz" if suffix in (".tar.gz", ".tgz") else "r:"
        with tarfile.open(archive, mode) as tf:
            for member in tf.getmembers():
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError("Entri TAR khusus tidak diizinkan.")
                rel = _safe_archive_name(member.name)
                target = (destination / rel).resolve()
                if not target.is_relative_to(destination.resolve()):
                    raise ValueError("Path traversal terdeteksi saat ekstraksi.")
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tf.extractfile(member)
                if source is None:
                    raise ValueError("Isi file TAR tidak dapat dibaca.")
                with source, target.open("xb") as output:
                    while True:
                        block = source.read(1024 * 1024)
                        if not block:
                            break
                        total += len(block)
                        if total > max_bytes:
                            raise ValueError("Ukuran ekstraksi melebihi hasil verifikasi.")
                        output.write(block)
                count += 1
    return count, total

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_archive_name(name: str) -> str:
    normalized = str(name or "").replace("\\", "/")
    path = PurePosixPath(normalized)
    if not normalized or path.is_absolute() or re.match(r"^[a-zA-Z]:", normalized):
        raise ValueError(f"Path arsip absolut tidak diizinkan: {name[:160]}")
    if any(part in ("..", "") for part in path.parts):
        raise ValueError(f"Path traversal pada arsip: {name[:160]}")
    if any(":" in part for part in path.parts):
        raise ValueError(f"Path arsip mengandung karakter drive/ADS yang tidak diizinkan: {name[:160]}")
    return path.as_posix()


def verify_dataset(dataset_id: str, version: str) -> dict:
    manifest = _read_manifest(dataset_id, version)
    bundle_assets = manifest.get("download_assets") or []
    if bundle_assets:
        incoming = (root() / "incoming").resolve()
        bundle_root = (root() / "incoming" / manifest["dataset_id"] / manifest["version"]).resolve()
        total_entries = 0
        total_uncompressed = 0
        verified_assets = []
        for asset in bundle_assets:
            relative = _safe_archive_name(asset.get("relative_path") or asset.get("name") or "")
            candidate = bundle_root / relative
            if candidate.is_symlink():
                raise ValueError("Aset unduhan tidak boleh berupa symlink.")
            path = candidate.resolve(strict=True)
            if not path.is_file() or not path.is_relative_to(incoming) or not path.is_relative_to(bundle_root):
                raise ValueError("Aset unduhan hilang atau berada di luar folder dataset yang diizinkan.")
            actual_size = path.stat().st_size
            if actual_size != int(asset.get("size_bytes") or -1):
                raise ValueError(f"Ukuran aset {path.name} berubah setelah download.")
            digest = _sha256(path)
            if asset.get("sha256") and digest != asset["sha256"]:
                raise ValueError(f"SHA-256 aset {path.name} berubah setelah download.")
            if asset.get("expected_md5"):
                md5 = _md5(path)
                if md5 != str(asset["expected_md5"]).lower():
                    raise ValueError(f"MD5 aset {path.name} tidak cocok.")
            if asset.get("kind") == "archive":
                inspection = _inspect_archive_file(path)
                total_entries += inspection["entry_count"]
                expanded = inspection["uncompressed_bytes"]
            else:
                expanded = actual_size
            total_uncompressed += expanded
            verified_assets.append({"name": path.name, "size_bytes": actual_size, "sha256": digest,
                                    "kind": asset.get("kind"), "uncompressed_bytes": expanded})
        if total_uncompressed >= 10_000_000_000:
            raise ValueError("Ukuran hasil ekstraksi mencapai/melebihi batas otomatis 10 GB; arsip dipertahankan dan dataset harus diimpor manual.")
        storage = storage_status()
        if total_uncompressed > int(storage["available_after_reserve_bytes"]):
            raise ValueError("Ruang disk tidak cukup untuk mengekstrak seluruh aset dataset setelah cadangan storage.")
        verification = {"ok": True, "entry_count": total_entries, "uncompressed_bytes": total_uncompressed,
                        "archive_size_bytes": sum(int(x.get("size_bytes") or 0) for x in verified_assets),
                        "assets": verified_assets, "verified_at": time.time(),
                        "checks": ["sha256_per_asset", "md5_when_published", "archive_crc", "path_traversal", "symlink", "disk_preflight"]}
        manifest.update({"status": "integrity_verified", "verification": verification})
        return _write_manifest(manifest)
    archive_raw = Path(str(manifest.get("archive_path") or "")).expanduser()
    if archive_raw.is_symlink():
        manifest.update({"status": "quarantined", "verification": {"ok": False, "reason": "archive_symlink"}})
        _write_manifest(manifest)
        raise ValueError("Arsip dataset tidak boleh berupa symlink; dataset dikarantina.")
    archive = archive_raw.resolve(strict=True)
    incoming = (root() / "incoming").resolve()
    if not archive.is_file() or not archive.is_relative_to(incoming):
        raise ValueError("Arsip dataset tidak ditemukan di area incoming atau berada di luar storage dataset.")
    digest = _sha256(archive)
    if manifest.get("archive_sha256") and digest != manifest["archive_sha256"]:
        manifest.update({"status": "quarantined", "verification": {"ok": False, "reason": "sha256_mismatch", "actual_sha256": digest}})
        _write_manifest(manifest)
        raise ValueError("SHA-256 arsip berubah setelah upload; dataset dikarantina.")
    suffix = _archive_suffix(archive.name)
    entries = 0; uncompressed = 0; suspicious = []
    try:
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(archive, "r") as zf:
                    infos = zf.infolist()
                    if len(infos) > MAX_ARCHIVE_ENTRIES: raise ValueError("Jumlah entri ZIP melebihi batas keamanan.")
                    entries = len(infos)
                    for info in infos:
                        if info.is_dir(): continue
                        _safe_archive_name(info.filename)
                        mode = (info.external_attr >> 16) & 0o170000
                        if mode == 0o120000: raise ValueError("Arsip ZIP mengandung symlink; ekstraksi ditolak.")
                        if info.flag_bits & 0x1: raise ValueError("ZIP terenkripsi tidak didukung; ekstrak sendiri lalu buat ZIP tanpa enkripsi.")
                        uncompressed += int(info.file_size)
                        if info.file_size > 0 and info.compress_size == 0: raise ValueError("Rasio kompresi ZIP tidak valid.")
                        if info.compress_size > 0 and info.file_size / info.compress_size > 500:
                            suspicious.append(info.filename[:160])
                    bad = zf.testzip()
                    if bad: raise ValueError(f"CRC ZIP gagal pada file {bad[:160]}.")
            except zipfile.BadZipFile as exc:
                raise ValueError("Arsip ZIP rusak atau bukan ZIP yang valid.") from exc
        else:
            mode = "r:gz" if suffix in (".tar.gz", ".tgz") else "r:"
            try:
                with tarfile.open(archive, mode) as tf:
                    members = tf.getmembers()
                    if len(members) > MAX_ARCHIVE_ENTRIES: raise ValueError("Jumlah entri TAR melebihi batas keamanan.")
                    entries = len(members)
                    for member in members:
                        if member.isdir(): continue
                        _safe_archive_name(member.name)
                        if not member.isfile(): raise ValueError("TAR berisi symlink, hardlink, device, atau entri khusus; ekstraksi ditolak.")
                        uncompressed += int(member.size)
            except tarfile.TarError as exc:
                raise ValueError("Arsip TAR rusak atau tidak valid.") from exc
    except (ValueError, zipfile.BadZipFile, tarfile.TarError) as exc:
        manifest.update({"status": "quarantined", "verification": {"ok": False,
            "reason": "archive_validation_failed", "error": f"{type(exc).__name__}: {str(exc)[:400]}",
            "failed_at": time.time()}})
        _write_manifest(manifest)
        raise
    if suspicious:
        manifest.update({"status": "quarantined", "verification": {"ok": False,
            "reason": "extreme_compression_ratio", "files": suspicious[:10], "failed_at": time.time()}})
        _write_manifest(manifest)
        raise ValueError("Arsip memiliki rasio kompresi ekstrem dan ditahan untuk pemeriksaan manual: " + ", ".join(suspicious[:5]))
    storage = storage_status()
    if uncompressed > int(storage["available_after_reserve_bytes"]):
        raise ValueError("Ruang disk tidak cukup untuk mengekstrak dataset setelah cadangan storage.")
    result = {"ok": True, "archive_sha256": digest, "archive_size_bytes": archive.stat().st_size,
              "entry_count": entries, "uncompressed_bytes": uncompressed,
              "format": suffix.lstrip("."), "verified_at": time.time(), "checks": ["sha256", "archive_integrity", "path_traversal", "symlink", "disk_preflight"]}
    manifest.update({"status": "integrity_verified", "verification": result})
    _write_manifest(manifest)
    return manifest


def extract_dataset(dataset_id: str, version: str) -> dict:
    manifest = _read_manifest(dataset_id, version)
    if manifest.get("status") not in {"integrity_verified", "extracted", "prepared", "prepared_with_blockers"}:
        raise ValueError("Verifikasi integritas harus berhasil sebelum ekstraksi.")
    if manifest.get("extraction_path") and Path(manifest["extraction_path"]).is_dir():
        return manifest
    bundle_assets = manifest.get("download_assets") or []
    if bundle_assets:
        destination = root() / "raw" / manifest["dataset_id"] / manifest["version"]
        if destination.exists():
            raise ValueError("Folder hasil ekstraksi sudah ada; file tidak ditimpa otomatis.")
        staging = root() / "staging" / f"extract-{manifest['dataset_id']}-{manifest['version']}-{uuid.uuid4().hex}"
        staging.mkdir(parents=True, exist_ok=False)
        bundle_root = (root() / "incoming" / manifest["dataset_id"] / manifest["version"]).resolve()
        archives = [x for x in bundle_assets if x.get("kind") == "archive"]
        sidecars = [x for x in bundle_assets if x.get("kind") != "archive"]
        expected_total = int((manifest.get("verification") or {}).get("uncompressed_bytes") or 0)
        count = 0
        total = 0
        try:
            for index, asset in enumerate(archives):
                rel = _safe_archive_name(asset.get("relative_path") or asset.get("name") or "")
                archive = (bundle_root / rel).resolve(strict=True)
                if archive.is_symlink() or not archive.is_relative_to(bundle_root) or not archive.is_file():
                    raise ValueError("Aset arsip tidak aman atau tidak ditemukan.")
                out_dir = staging if len(archives) == 1 else staging / _safe_token(Path(archive.name).stem, "Nama arsip", 120)
                remaining = max(0, expected_total - total)
                files_count, bytes_count = _extract_archive_to(archive, out_dir, remaining)
                count += files_count
                total += bytes_count
            metadata_dir = staging / "metadata"
            for asset in sidecars:
                rel = _safe_archive_name(asset.get("relative_path") or asset.get("name") or "")
                source = (bundle_root / rel).resolve(strict=True)
                if source.is_symlink() or not source.is_relative_to(bundle_root) or not source.is_file():
                    raise ValueError("Aset metadata tidak aman atau tidak ditemukan.")
                target = (metadata_dir / Path(rel).name).resolve()
                if not target.is_relative_to(metadata_dir.resolve()):
                    raise ValueError("Path metadata tidak aman.")
                metadata_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                count += 1
                total += target.stat().st_size
            if total != expected_total:
                raise ValueError(f"Ukuran hasil ekstraksi bundle tidak sesuai: {total}/{expected_total} byte.")
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging, destination)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        manifest.update({"status": "extracted", "extraction_path": str(destination.resolve()),
                         "extracted_files": count, "extracted_bytes": total, "extracted_at": time.time()})
        return _write_manifest(manifest)
    archive_raw = Path(str(manifest.get("archive_path") or "")).expanduser()
    if archive_raw.is_symlink(): raise ValueError("Arsip dataset tidak boleh berupa symlink.")
    archive = archive_raw.resolve(strict=True)
    incoming = (root() / "incoming").resolve()
    if not archive.is_relative_to(incoming): raise ValueError("Arsip berada di luar incoming dataset.")
    destination = root() / "raw" / manifest["dataset_id"] / manifest["version"]
    if destination.exists(): raise ValueError("Folder hasil ekstraksi sudah ada; file tidak ditimpa otomatis.")
    staging = root() / "staging" / f"extract-{manifest['dataset_id']}-{manifest['version']}-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=False)
    total = 0; count = 0
    try:
        suffix = _archive_suffix(archive.name)
        if suffix == ".zip":
            with zipfile.ZipFile(archive, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir(): continue
                    rel = _safe_archive_name(info.filename)
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == 0o120000: raise ValueError("Symlink ditemukan saat ekstraksi; proses dihentikan.")
                    target = (staging / rel).resolve()
                    if not target.is_relative_to(staging.resolve()): raise ValueError("Path traversal terdeteksi saat ekstraksi.")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as source, target.open("xb") as output:
                        while True:
                            block = source.read(1024 * 1024)
                            if not block: break
                            total += len(block)
                            if total > int((manifest.get("verification") or {}).get("uncompressed_bytes") or 0):
                                raise ValueError("Ukuran ekstraksi melebihi hasil verifikasi.")
                            output.write(block)
                    count += 1
        else:
            mode = "r:gz" if suffix in (".tar.gz", ".tgz") else "r:"
            with tarfile.open(archive, mode) as tf:
                for member in tf.getmembers():
                    if member.isdir(): continue
                    if not member.isfile(): raise ValueError("Entri TAR khusus tidak diizinkan.")
                    rel = _safe_archive_name(member.name)
                    target = (staging / rel).resolve()
                    if not target.is_relative_to(staging.resolve()): raise ValueError("Path traversal terdeteksi saat ekstraksi.")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = tf.extractfile(member)
                    if source is None: raise ValueError("Isi file TAR tidak dapat dibaca.")
                    with source, target.open("xb") as output:
                        while True:
                            block = source.read(1024 * 1024)
                            if not block: break
                            total += len(block)
                            if total > int((manifest.get("verification") or {}).get("uncompressed_bytes") or 0):
                                raise ValueError("Ukuran ekstraksi melebihi hasil verifikasi.")
                            output.write(block)
                    count += 1
        if total != int((manifest.get("verification") or {}).get("uncompressed_bytes") or 0):
            raise ValueError("Ukuran hasil ekstraksi tidak sesuai hasil verifikasi.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    manifest.update({"status": "extracted", "extraction_path": str(destination.resolve()),
                     "extracted_files": count, "extracted_bytes": total, "extracted_at": time.time()})
    return _write_manifest(manifest)


def _parse_data_yaml(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        import yaml  # optional parser; no mandatory new dependency
        data = yaml.safe_load(text)
        if isinstance(data, dict): return data
    except Exception:
        pass
    data: dict[str, Any] = {}
    lines = text.splitlines()
    current = None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"): continue
        match = re.match(r"^(path|train|val|test|nc|names)\s*:\s*(.*)$", line)
        if match:
            key, value = match.groups(); current = key
            if value.strip():
                raw = value.strip()
                if key == "names":
                    try: data[key] = json.loads(raw.replace("'", '"'))
                    except Exception: data[key] = [x.strip().strip("'\" ") for x in raw.strip("[]").split(",") if x.strip()]
                elif key == "nc":
                    try: data[key] = int(raw)
                    except ValueError: data[key] = raw
                else: data[key] = raw.strip("'\" ")
            else:
                data[key] = [] if key == "names" else None
            continue
        if current == "names" and re.match(r"^\s+-\s+", line):
            data.setdefault("names", []).append(stripped[2:].strip("'\" "))
    return data


def _resolve_split(root_path: Path, yaml_path: Path, data: dict, key: str) -> list[Path]:
    value = data.get(key)
    if not value: return []
    values = value if isinstance(value, list) else [value]
    base_value = data.get("path")
    base = Path(str(base_value)).expanduser() if base_value else yaml_path.parent
    if not base.is_absolute(): base = (yaml_path.parent / base).resolve()
    result = []
    for item in values:
        candidate = Path(str(item)).expanduser()
        if not candidate.is_absolute(): candidate = (base / candidate).resolve()
        else: candidate = candidate.resolve()
        if not candidate.is_relative_to(root_path.resolve()):
            raise ValueError(f"Path split {key} keluar dari folder dataset; ditolak.")
        result.append(candidate)
    return result


def _image_files(paths_list: list[Path]) -> list[Path]:
    result = []
    for base in paths_list:
        if base.is_file() and base.suffix.lower() in IMAGE_EXTS: result.append(base)
        elif base.is_dir():
            for path in base.rglob("*"):
                if path.is_file() and path.suffix.lower() in IMAGE_EXTS:
                    result.append(path)
                    if len(result) > MAX_SCAN_FILES: raise ValueError("Jumlah gambar melebihi batas pemindaian aman.")
    return result


def _label_for_image(image: Path, split_roots: list[Path], dataset_root: Path) -> Path:
    try: rel = image.relative_to(dataset_root)
    except ValueError: rel = Path(image.name)
    parts = list(rel.parts)
    for i, part in enumerate(parts):
        if part.lower() == "images":
            parts[i] = "labels"
            return dataset_root.joinpath(*parts).with_suffix(".txt")
    # Common YOLO fallback: labels/<split>/<filename>.txt
    for split in split_roots:
        if image.is_relative_to(split):
            relative = image.relative_to(split)
            return dataset_root / "labels" / split.name / relative.with_suffix(".txt")
    return dataset_root / "labels" / image.with_suffix(".txt").name




def _read_image_dimensions(path: Path) -> tuple[int, int]:
    try:
        from PIL import Image
        with Image.open(path) as image:
            return int(image.width), int(image.height)
    except ImportError:
        pass
    import struct
    with path.open("rb") as handle:
        header = handle.read(24)
        if len(header) >= 24 and header[:8] == b"\x89PNG\r\n\x1a\n":
            width, height = struct.unpack(">II", header[16:24])
            return int(width), int(height)
        if len(header) < 2 or header[:2] != b"\xff\xd8":
            raise ValueError(f"Format gambar tidak didukung tanpa Pillow: {path.name}")
        handle.seek(2)
        sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
        while True:
            prefix = handle.read(1)
            if not prefix:
                break
            if prefix != b"\xff":
                continue
            marker_byte = handle.read(1)
            while marker_byte == b"\xff":
                marker_byte = handle.read(1)
            if not marker_byte or marker_byte in {b"\xd8", b"\xd9", b"\xda"}:
                continue
            length_raw = handle.read(2)
            if len(length_raw) != 2:
                break
            length = struct.unpack(">H", length_raw)[0]
            if length < 2:
                break
            code = marker_byte[0]
            if code in sof_markers:
                payload = handle.read(5)
                if len(payload) != 5:
                    break
                height, width = struct.unpack(">HH", payload[1:5])
                return int(width), int(height)
            handle.seek(length - 2, os.SEEK_CUR)
    raise ValueError(f"Dimensi gambar JPEG tidak dapat dibaca: {path.name}")

def _adapt_visdrone_det_to_yolo(extraction: Path) -> dict:
    """Convert official VisDrone-DET CSV-like bbox TXT annotations to YOLO labels.

    Source images and original annotation TXT files remain untouched. Derived
    labels are written beside each split's images under a sibling labels folder.
    """
    split_dirs: dict[str, tuple[Path, Path]] = {}
    for images_dir in extraction.rglob("images"):
        if not images_dir.is_dir() or images_dir.is_symlink():
            continue
        parent_name = images_dir.parent.name.lower()
        if "train" in parent_name:
            split = "train"
        elif "val" in parent_name or "valid" in parent_name:
            split = "val"
        elif "test-dev" in parent_name or "test_dev" in parent_name or "testdev" in parent_name:
            split = "test"
        else:
            continue
        annotations_dir = images_dir.parent / "annotations"
        if annotations_dir.is_dir() and not annotations_dir.is_symlink():
            split_dirs[split] = (images_dir, annotations_dir)
    if set(split_dirs) != {"train", "val", "test"}:
        raise ValueError("VisDrone DET adapter memerlukan tiga split resmi train, val dan test-dev dengan folder images/annotations.")

    names = ["pedestrian", "people", "bicycle", "car", "van", "truck", "tricycle", "awning-tricycle", "bus", "motor"]
    totals = {}
    for split, (images_dir, annotations_dir) in split_dirs.items():
        images = sorted(p for p in images_dir.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS and not p.is_symlink())
        if not images:
            raise ValueError(f"VisDrone DET split {split} tidak memiliki gambar.")
        annotation_files = {p.stem: p for p in annotations_dir.rglob("*.txt") if p.is_file() and not p.is_symlink()}
        if len(annotation_files) < len(images):
            raise ValueError(f"VisDrone DET split {split}: anotasi {len(annotation_files)} kurang dari gambar {len(images)}; konversi ditahan.")
        labels_dir = images_dir.parent / "labels"
        labels_dir.mkdir(parents=True, exist_ok=True)
        converted = 0
        boxes = 0
        for image_path in images:
            annotation_path = annotation_files.get(image_path.stem)
            if annotation_path is None:
                raise ValueError(f"Anotasi tidak ditemukan untuk {image_path.name}.")
            width, height = _read_image_dimensions(image_path)
            if width <= 0 or height <= 0:
                raise ValueError(f"Dimensi gambar tidak valid: {image_path.name}")
            rows = []
            for raw_line in annotation_path.read_text(encoding="utf-8", errors="replace").splitlines():
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                values = [x.strip() for x in raw_line.split(",")]
                if len(values) < 6:
                    values = raw_line.split()
                if len(values) < 6:
                    raise ValueError(f"Baris anotasi tidak valid pada {annotation_path.name}.")
                try:
                    left, top, box_width, box_height = [float(x) for x in values[:4]]
                    score = int(float(values[4]))
                    category = int(float(values[5]))
                except (ValueError, OverflowError) as exc:
                    raise ValueError(f"Nilai anotasi tidak valid pada {annotation_path.name}.") from exc
                # Category 0/11 and score 0 are ignored/uncertain regions in VisDrone.
                if score != 1 or category < 1 or category > 10:
                    continue
                x1 = max(0.0, min(float(width), left))
                y1 = max(0.0, min(float(height), top))
                x2 = max(0.0, min(float(width), left + box_width))
                y2 = max(0.0, min(float(height), top + box_height))
                bw, bh = x2 - x1, y2 - y1
                if bw <= 0 or bh <= 0:
                    continue
                cx = ((x1 + x2) / 2.0) / width
                cy = ((y1 + y2) / 2.0) / height
                nw, nh = bw / width, bh / height
                rows.append(f"{category - 1} {cx:.8f} {cy:.8f} {nw:.8f} {nh:.8f}")
            label_path = labels_dir / f"{image_path.stem}.txt"
            partial = label_path.with_name(label_path.name + ".partial")
            partial.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")
            os.replace(partial, label_path)
            converted += 1
            boxes += len(rows)
        totals[split] = {"images": len(images), "labels": converted, "boxes": boxes,
                         "images_dir": str(images_dir.relative_to(extraction)),
                         "annotations_dir": str(annotations_dir.relative_to(extraction)),
                         "labels_dir": str(labels_dir.relative_to(extraction))}

    yaml_lines = ["path: .", f"train: {totals['train']['images_dir']}",
                  f"val: {totals['val']['images_dir']}", f"test: {totals['test']['images_dir']}", "names:"]
    yaml_lines.extend(f"  - {name}" for name in names)
    yaml_path = extraction / "data.yaml"
    partial_yaml = extraction / "data.yaml.partial"
    partial_yaml.write_text("\n".join(yaml_lines) + "\n", encoding="utf-8")
    os.replace(partial_yaml, yaml_path)
    return {"adapter": "visdrone_det_txt_to_yolo", "source_annotations_preserved": True,
            "class_names": names, "splits": totals, "generated_data_yaml": str(yaml_path)}

def prepare_dataset(dataset_id: str, version: str, *, source_grouping_confirmed: bool = False,
                    source_group_count: int = 0) -> dict:
    manifest = _read_manifest(dataset_id, version)
    extraction = Path(str(manifest.get("extraction_path") or "")).resolve(strict=True)
    raw_root = (root() / "raw").resolve()
    if not extraction.is_dir() or not extraction.is_relative_to(raw_root):
        raise ValueError("Dataset harus berhasil diekstrak ke folder raw sebelum persiapan.")
    adapter_info = None
    if dataset_id == "visdrone_release_rights_pending" and not any(p.is_file() and p.name.lower() in {"data.yaml", "data.yml"} for p in extraction.rglob("*")):
        try:
            adapter_info = _adapt_visdrone_det_to_yolo(extraction)
        except Exception as exc:
            adapter_info = {"adapter": "visdrone_det_txt_to_yolo", "ok": False,
                            "error": f"{type(exc).__name__}: {str(exc)[:400]}"}
    counts = {"files": 0, "images": 0, "videos": 0, "json": 0, "csv": 0, "yaml": 0, "masks": 0,
              "rgb": 0, "thermal_or_ir": 0, "depth": 0, "imu_or_gps": 0}
    data_yaml_paths = []; annotation_paths = []; tracking_paths = []
    for base, dirs, files in os.walk(extraction, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(base) / d).is_symlink()]
        for filename in files:
            path = Path(base) / filename
            if path.is_symlink(): continue
            counts["files"] += 1
            if counts["files"] > MAX_SCAN_FILES: raise ValueError("Jumlah file dataset melewati batas scan aman.")
            suffix = path.suffix.lower()
            if suffix in IMAGE_EXTS:
                counts["images"] += 1
                if any(k in str(path).lower() for k in ("mask", "label", "seg")): counts["masks"] += 1
            elif suffix in VIDEO_EXTS: counts["videos"] += 1
            elif suffix == ".json": counts["json"] += 1; annotation_paths.append(path)
            elif suffix == ".csv": counts["csv"] += 1
            elif suffix in {".yaml", ".yml"}: counts["yaml"] += 1; data_yaml_paths.append(path)
            low = str(path).lower()
            if "thermal" in low or "infrared" in low or "/ir/" in low or "\\ir\\" in low: counts["thermal_or_ir"] += 1
            if "depth" in low: counts["depth"] += 1
            if any(k in low for k in ("imu", "gps", "gnss", "attitude")): counts["imu_or_gps"] += 1
            if path.name.lower() == "gt.txt" or path.name.lower() == "seqinfo.ini": tracking_paths.append(path)
    coco = {"files": 0, "images": 0, "annotations": 0, "categories": 0, "valid": False}
    for path in annotation_paths[:100]:
        if path.stat().st_size > 256 * 1024 * 1024: continue
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if all(k in value for k in ("images", "annotations", "categories")):
                coco.update({"files": coco["files"] + 1, "images": coco["images"] + len(value.get("images") or []),
                             "annotations": coco["annotations"] + len(value.get("annotations") or []),
                             "categories": max(coco["categories"], len(value.get("categories") or [])), "valid": True})
        except Exception: continue
    yolo = {"found": False, "valid": False, "class_names": [], "splits": {}, "missing_labels": 0,
            "invalid_label_rows": 0, "duplicate_images_across_splits": 0, "error": None}
    training_data_root = None
    yaml_path = next((p for p in data_yaml_paths if p.name.lower() in {"data.yaml", "data.yml"}), None)
    if yaml_path:
        yolo["found"] = True
        try:
            config = _parse_data_yaml(yaml_path)
            base_value = config.get("path")
            training_data_root = Path(str(base_value)).expanduser() if base_value else yaml_path.parent
            if not training_data_root.is_absolute(): training_data_root = (yaml_path.parent / training_data_root).resolve()
            else: training_data_root = training_data_root.resolve()
            if not training_data_root.is_relative_to(extraction.resolve()):
                raise ValueError("Root path pada data.yaml keluar dari folder dataset; ditolak.")
            names = config.get("names") or []
            if isinstance(names, dict): names = [names[k] for k in sorted(names, key=lambda x: (0, int(x)) if str(x).isdigit() else (1, str(x)))]
            if not isinstance(names, list): names = []
            class_names = [str(x).strip() for x in names if str(x).strip()]
            split_roots = {key: _resolve_split(extraction, yaml_path, config, key) for key in ("train", "val", "test")}
            split_info = {}
            seen_hashes = {}
            duplicates = set()
            missing_labels = 0
            invalid_label_rows = 0
            for split, split_paths in split_roots.items():
                images = _image_files(split_paths)
                if not images: raise ValueError(f"Split {split} tidak memiliki gambar.")
                labels_found = 0
                for image in images:
                    label = _label_for_image(image, split_paths, extraction)
                    if label.is_file():
                        labels_found += 1
                        try:
                            if label.stat().st_size > 4 * 1024 * 1024:
                                invalid_label_rows += 1
                            else:
                                for line in label.read_text(encoding="utf-8", errors="replace").splitlines():
                                    values = line.strip().split()
                                    if not values: continue  # empty label file is a valid negative image
                                    try:
                                        if len(values) != 5: raise ValueError()
                                        class_id = int(values[0])
                                        coords = [float(x) for x in values[1:]]
                                        if class_id < 0 or class_id >= len(class_names) or any(not (0.0 <= x <= 1.0) for x in coords) or coords[2] <= 0 or coords[3] <= 0:
                                            raise ValueError()
                                    except (ValueError, OverflowError): invalid_label_rows += 1
                        except OSError:
                            invalid_label_rows += 1
                    else:
                        missing_labels += 1
                    # Content hash across splits catches exact duplicate frame leakage.
                    digest = _sha256(image)
                    previous = seen_hashes.get(digest)
                    if previous and previous != split: duplicates.add(digest)
                    else: seen_hashes[digest] = split
                split_info[split] = {"images": len(images), "labels": labels_found,
                                     "paths": [str(x.relative_to(extraction)) for x in split_paths]}
            yolo.update({"class_names": class_names, "splits": split_info,
                         "missing_labels": missing_labels, "invalid_label_rows": invalid_label_rows,
                         "duplicate_images_across_splits": len(duplicates)})
            yolo["valid"] = bool(class_names and all(split_info.get(k, {}).get("images", 0) > 0 for k in ("train", "val", "test"))
                                  and missing_labels == 0 and invalid_label_rows == 0 and not duplicates)
            if not yolo["valid"]:
                yolo["error"] = "Diperlukan names, split train/val/test, label bbox YOLO valid, dan tanpa gambar duplikat lintas split."
        except Exception as exc:
            yolo["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    # Keep the original data.yaml untouched; training script uses this manifest and creates a job-local copy.
    declared_groups = max(0, min(1_000_000, int(source_group_count or 0)))
    grouping_ok = bool(source_grouping_confirmed and declared_groups >= 3)
    training_ready = bool(yolo["valid"] and grouping_ok and manifest.get("license_status") in {"commercial_allowed", "research_only"})
    blockers = []
    if not yolo["found"]: blockers.append("Format YOLO data.yaml belum ditemukan; COCO/MOT/video-only masih memerlukan adapter format.")
    elif not yolo["valid"]: blockers.append(yolo.get("error") or "Validasi format YOLO belum lulus.")
    if not grouping_ok: blockers.append("Konfirmasi pemisahan berdasarkan sumber/video dan jumlah minimal 3 grup independen diperlukan.")
    if manifest.get("license_status") not in {"commercial_allowed", "research_only"}: blockers.append("Status hak penggunaan belum disetujui untuk training.")
    result = {
        "file_counts": counts, "coco": coco, "yolo": yolo,
        "tracking_annotations_found": len(tracking_paths),
        "modalities": {"rgb": counts["images"], "thermal_or_ir": counts["thermal_or_ir"],
                       "depth": counts["depth"], "imu_or_gps": counts["imu_or_gps"]},
        "detected_tasks": [task for task, yes in (("object_detection", yolo["valid"] or coco["valid"]),
            ("object_tracking", bool(tracking_paths)), ("temporal_video", counts["videos"] > 0),
            ("camera_motion_or_vio", counts["imu_or_gps"] > 0), ("multimodal", counts["thermal_or_ir"] > 0 or counts["depth"] > 0)) if yes],
        "training_adapter": ("RT-DETRv4-S via validated YOLO data.yaml" if yolo["valid"] else "Belum ada adapter training langsung untuk format yang terdeteksi."),
        "dataset_adapter": adapter_info,
        "training_data_root": str(training_data_root) if training_data_root else None,
        "training_ready": training_ready,
        "training_blockers": blockers,
        "source_grouping_confirmed": bool(source_grouping_confirmed),
        "source_group_count_declared": declared_groups,
        "split_protocol": "operator_attested_source_grouped_train_val_test" if grouping_ok else "unverified",
        "prepared_at": time.time(),
    }
    training_package_path = None
    if yolo.get("valid") and yaml_path and training_data_root:
        package = root() / "processed" / manifest["dataset_id"] / manifest["version"]
        package.mkdir(parents=True, exist_ok=True)
        yaml_text = yaml_path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^\s*path\s*:", yaml_text, flags=re.MULTILINE):
            yaml_text = re.sub(r"^\s*path\s*:.*$", f'path: "{training_data_root.as_posix()}"', yaml_text,
                               count=1, flags=re.MULTILINE)
        else:
            yaml_text = f'path: "{training_data_root.as_posix()}"\n' + yaml_text
        yaml_tmp = package / "data.yaml.partial"
        yaml_tmp.write_text(yaml_text, encoding="utf-8")
        os.replace(yaml_tmp, package / "data.yaml")
        training_manifest = {
            "dataset_id": manifest["dataset_id"], "version": manifest["version"],
            "dataset_kind": "external_yolo", "training_ready": training_ready,
            "training_block_reason": None if training_ready else "Dataset belum memenuhi seluruh persyaratan training.",
            "source_video_groups": declared_groups, "source_grouping_confirmed": bool(source_grouping_confirmed),
            "split_protocol": "operator_attested_source_grouped_train_val_test" if grouping_ok else "unverified",
            "class_names": yolo.get("class_names") or [], "dataset_license": manifest.get("license"),
            "license_status": manifest.get("license_status"), "training_data_root": str(training_data_root),
            "split_counts": {k: int((yolo.get("splits") or {}).get(k, {}).get("images") or 0) for k in ("train", "val", "test")},
            "preparation": result,
        }
        _atomic_json(package / "manifest.json", training_manifest)
        training_package_path = str(package.resolve())
    manifest.update({"status": "prepared" if not blockers else "prepared_with_blockers",
                     "preparation": result, "training_ready": training_ready,
                     "source_video_groups": declared_groups, "class_names": yolo.get("class_names") or [],
                     "dataset_kind": "external_yolo" if yolo.get("valid") else "external_mixed",
                     "training_package_path": training_package_path})
    _write_manifest(manifest)
    return manifest


def update_license(dataset_id: str, version: str, *, license_text: str, license_status: str,
                   source_url: str | None = None, rights_review_confirmed: bool = False) -> dict:
    manifest = _read_manifest(dataset_id, version)
    status = str(license_status or "unknown").strip().lower()
    if status not in LICENSE_STATES:
        raise ValueError("Status lisensi tidak valid.")
    if status in {"commercial_allowed", "research_only"} and not rights_review_confirmed:
        raise ValueError("Konfirmasi review hak penggunaan wajib untuk menyetujui training.")
    manifest["license"] = str(license_text or "Belum diverifikasi")[:300]
    manifest["license_status"] = status
    if source_url is not None:
        manifest["source_url"] = str(source_url or "").strip()[:1000] or None
    manifest["license_reviewed_at"] = time.time()
    manifest["license_review_confirmed"] = bool(rights_review_confirmed)
    # A license change invalidates the prior training gate/package. Keep the raw
    # source and annotations untouched; require an explicit new preparation pass.
    if manifest.get("preparation"):
        package_path = Path(str(manifest.get("training_package_path") or ""))
        processed_root = (root() / "processed").resolve()
        if package_path.exists() and package_path.resolve().is_relative_to(processed_root):
            shutil.rmtree(package_path, ignore_errors=True)
        manifest.update({"status": "extracted", "preparation": None, "training_ready": False,
                         "training_package_path": None, "source_video_groups": 0, "class_names": []})
    return _write_manifest(manifest)


def get_dataset(dataset_id: str, version: str) -> dict:
    return _read_manifest(dataset_id, version)


def list_datasets() -> list[dict]:
    base = root() / "manifests"
    result = []
    for path in base.glob("*/*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(row, dict):
                row["manifest_path"] = str(path)
                result.append(row)
        except Exception: continue
    return sorted(result, key=lambda x: (str(x.get("name") or "").casefold(), str(x.get("version") or "")))


def manager_status() -> dict:
    datasets = list_datasets()
    return {"storage": storage_status(), "datasets": [{k: v for k, v in item.items() if k not in {"manifest_path"}}
            for item in datasets], "pending_uploads": list_uploads(),
            "summary": {"total": len(datasets), "uploaded": sum(x.get("status") == "uploaded" for x in datasets),
                        "downloaded": sum(x.get("status") == "downloaded" for x in datasets),
                        "verified": sum(x.get("status") == "integrity_verified" for x in datasets),
                        "extracted": sum(x.get("status") in {"extracted", "prepared", "prepared_with_blockers"} for x in datasets),
                        "training_ready": sum(bool(x.get("training_ready")) for x in datasets)}}
