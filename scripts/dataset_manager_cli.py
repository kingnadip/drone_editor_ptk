#!/usr/bin/env python3
"""Standalone dataset download/import and training preparation CLI.

Menu 4 downloads supported public drone datasets (10 GB maximum per dataset),
resumes partial files, verifies, extracts and registers them. Large/restricted
records remain manual-import only. Menu 5 prepares and optionally trains a
validated YOLO dataset with the supported RT-DETRv4-S adapter.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.core.config import paths  # noqa: E402
from app.core.console_progress import ConsoleDownloadProgress  # noqa: E402
from app.services import dataset_manager as manager  # noqa: E402
from app.services import dataset_downloader as downloader  # noqa: E402

_DOWNLOAD_PROGRESS: dict[str, ConsoleDownloadProgress] = {}


def notify_telegram(message: str) -> None:
    try:
        try:
            from dotenv import load_dotenv
            load_dotenv(BACKEND / ".env", override=False)
        except Exception:
            pass
        from app.services import telegram_alerts
        state = telegram_alerts.status()
        if state.get("enabled") and state.get("configured") and state.get("group_target_configured"):
            telegram_alerts.send(message[:3500])
    except Exception:
        pass


def ask(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or default


def yes(label: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    value = input(f"{label} [{hint}]: ").strip().lower()
    return default if not value else value in {"y", "yes", "ya", "1"}


def _print_progress(update: dict) -> None:
    stage = str(update.get("stage") or "download")
    message = str(update.get("message") or update.get("file") or stage)
    filename = str(update.get("file") or "")
    if stage == "download" and filename and message.startswith("Selesai "):
        current = _DOWNLOAD_PROGRESS.pop(filename, None)
        if current:
            current.finish(message=f"[TRANSFER COMPLETE] {filename} · melanjutkan verifikasi")
        else:
            print(f"[OK] {message}", flush=True)
        return
    if stage == "download" and filename and update.get("file_bytes") is not None:
        current = _DOWNLOAD_PROGRESS.get(filename)
        if current is None:
            current = ConsoleDownloadProgress(
                update.get("source_url"), str(update.get("target_path") or filename),
                update.get("file_total_bytes"), initial_bytes=int(update.get("initial_bytes") or 0),
                label=filename)
            _DOWNLOAD_PROGRESS[filename] = current
            current.start()
        current.update(int(update.get("file_bytes") or 0), update.get("file_total_bytes"))
        return
    print(f"[{stage.upper()}] {message}", flush=True)


def _download_one(dataset_id: str) -> bool:
    try:
        print(f"\n[DATASET] Memulai download resmi: {dataset_id}")
        row = downloader.download_dataset(dataset_id, progress=_print_progress)
        print(f"[OK] Dataset terunduh, diverifikasi, diekstrak dan diregistrasikan.")
        print(f"     {row.get('name')} · {row.get('dataset_id')}:{row.get('version')}")
        print(f"     Status: {row.get('status')} · lisensi: {row.get('license')} · hak: {row.get('license_status')}")
        print(f"     Folder: {row.get('extraction_path')}")
        notify_telegram(f"UAIP · DATASET TERUNDUH DAN TERPASANG VIA CMD\n{row.get('name')} · {row.get('dataset_id')}:{row.get('version')}\nStatus: {row.get('status')}\nFolder: {row.get('extraction_path')}")
        return True
    except Exception as exc:
        print(f"[ERROR] {dataset_id}: {type(exc).__name__}: {exc}")
        print("[RESUME] File .part dan file lengkap yang sudah berhasil dipertahankan. Pilih dataset yang sama lagi untuk melanjutkan.")
        notify_telegram(f"UAIP · DOWNLOAD DATASET GAGAL VIA CMD\n{dataset_id}\n{type(exc).__name__}: {str(exc)[:600]}\nFile parsial dipertahankan untuk resume.")
        return False


def _show_catalog() -> list[dict]:
    rows = downloader.catalog_status()
    print("\nKATALOG DATASET DRONE")
    print("Batas otomatis: maksimal 10 GB per dataset. Dataset besar/akses terbatas harus diunduh manual.")
    for index, row in enumerate(rows, 1):
        dl = row.get("download") or {}
        installed = row.get("installed") or {}
        if installed:
            state = f"INSTALLED:{installed.get('status')}"
        elif dl.get("supported"):
            state = "AUTO-DOWNLOAD"
        else:
            state = "MANUAL"
        size = dl.get("estimated_size_label") or (f"~{row.get('metadata', {}).get('download_size_gb', '?')} GB" if row.get('metadata', {}).get('download_size_gb') else "ukuran belum dipastikan")
        print(f" {index:2}. {row.get('name')} | {size} | {state} | {row.get('dataset_id')}")
        if not dl.get("supported") and dl.get("manual_reason"):
            print(f"     {dl['manual_reason']}")
    return rows


def _import_local_inbox() -> int:
    state = manager.storage_status()
    inbox = Path(state["inbox_path"])
    inbox.mkdir(parents=True, exist_ok=True)
    archives = [p for p in inbox.iterdir() if p.is_file() and p.name.lower().endswith(manager.ALLOWED_ARCHIVE_SUFFIXES)]
    if not archives:
        print(f"[INFO] Inbox kosong: {inbox}")
        print("Letakkan arsip di folder tersebut atau unggah melalui frontend Dataset Manager.")
        return 0
    for index, path in enumerate(archives, 1):
        print(f" {index}. {path.name} · {path.stat().st_size / 1024**3:.2f} GiB")
    try:
        selected = int(ask("Pilih arsip untuk registrasi")) - 1
    except ValueError:
        return 1
    if not 0 <= selected < len(archives):
        return 1
    archive = archives[selected]
    stem = archive.name
    for suffix in manager.ALLOWED_ARCHIVE_SUFFIXES:
        if stem.lower().endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    dataset_id = ask("Dataset ID", manager._safe_token(stem, "Dataset ID")[:80])
    name = ask("Nama dataset", stem.replace("_", " ").replace("-", " ").title())
    version = ask("Versi", "1.0")
    license_text = ask("Lisensi / terms", "Belum diverifikasi")
    rights = ask("Status hak (unknown/research_only/commercial_allowed/permission_required)", "unknown").lower()
    rights_review_confirmed = yes("Saya sudah memeriksa lisensi dan menyetujui status hak tersebut") if rights in {"research_only", "commercial_allowed"} else False
    source_url = ask("URL sumber resmi (opsional)")
    try:
        row = manager.import_local_archive(archive, {"dataset_id": dataset_id, "name": name,
            "version": version, "license": license_text, "license_status": rights,
            "rights_review_confirmed": rights_review_confirmed,
            "source_url": source_url, "category": "manual_import"})
        print(f"[OK] Arsip masuk katalog · SHA-256 {row['archive_sha256']}")
        row = manager.verify_dataset(row["dataset_id"], row["version"])
        row = manager.extract_dataset(row["dataset_id"], row["version"])
        print(f"[OK] Verifikasi dan ekstraksi selesai · {row.get('extraction_path')}")
        notify_telegram(f"UAIP · DATASET IMPOR MANUAL VIA CMD\n{name} · {dataset_id}:{version}\nStatus: {row.get('status')}\nSHA-256: {row.get('archive_sha256')}")
        return 0
    except Exception as exc:
        print(f"[ERROR] Import gagal: {type(exc).__name__}: {exc}")
        return 2


def action_4() -> int:
    state = manager.storage_status()
    Path(state["inbox_path"]).mkdir(parents=True, exist_ok=True)
    print("\n[4] DOWNLOAD / RESUME / VERIFY / EXTRACT / REGISTER / CATALOG / STORAGE")
    print(f"Persistent data root : {state['storage_root']}")
    print(f"Folder impor manual  : {state['inbox_path']}")
    print(f"Folder upload web    : {state['incoming_path']}")
    print(f"Storage bebas        : {state['free_bytes'] / 1024**3:.2f} GiB")
    print(f"Storage setelah reserve: {state['available_after_reserve_bytes'] / 1024**3:.2f} GiB")
    rows = _show_catalog()
    print("\nPilih dataset berdasarkan nomor katalog, A = semua yang mendukung auto-download, I = impor arsip manual, R = ulangi semua unduhan gagal/terputus, S = storage/katalog saja, 0 = kembali.")
    choice = ask("Pilihan [nomor/A/I/R/S/0]", "S").upper()
    if choice == "0":
        return 0
    if choice == "S":
        print(json.dumps(manager.storage_status(), ensure_ascii=False, indent=2))
        print(f"Dataset terpasang: {len(manager.list_datasets())}")
        return 0
    if choice == "I":
        return _import_local_inbox()
    if choice == "R":
        jobs = downloader.list_download_jobs()
        pending = [j for j in jobs if j.get("status") in {"failed", "interrupted"}]
        if not pending:
            print("Tidak ada unduhan gagal/terputus yang perlu di-resume.")
            return 0
        failed = 0
        for job in pending:
            print(f"[RESUME] {job.get('dataset_id')} · job {job.get('job_id')}")
            if not _download_one(job.get("dataset_id")):
                failed += 1
        return 2 if failed else 0
    selected_ids = []
    if choice == "A":
        eligible = [r for r in rows if (r.get("download") or {}).get("supported") and not (r.get("installed") or {}).get("status") in {"extracted", "prepared", "prepared_with_blockers"}]
        if not eligible:
            print("Tidak ada dataset auto-download yang belum terpasang.")
            return 0
        print("\nDataset yang akan diproses:")
        for row in eligible:
            print(f" - {row.get('name')} ({row.get('download', {}).get('estimated_size_label')})")
        aggregate = sum(int((r.get("download") or {}).get("estimated_size_bytes") or 0) for r in eligible)
        if aggregate:
            print(f"Total gabungan estimasi: sekitar {aggregate / 1_000_000_000:.2f} GB. Batas 10 GB berlaku per dataset, bukan total seluruh pilihan.")
        if not yes("Lanjutkan unduhan satu per satu? File setiap dataset dibatasi maksimal 10 GB; periksa total gabungan di atas", False):
            return 0
        selected_ids = [r["dataset_id"] for r in eligible]
    else:
        try:
            index = int(choice) - 1
            if index < 0 or index >= len(rows):
                raise ValueError()
        except ValueError:
            print("Pilihan katalog tidak valid.")
            return 1
        row = rows[index]
        if not (row.get("download") or {}).get("supported"):
            print("[MANUAL] " + str((row.get("download") or {}).get("manual_reason") or "Unduhan otomatis tidak tersedia."))
            print("Unduh dari sumber resmi, lalu gunakan pilihan I atau unggah melalui frontend Dataset Manager.")
            return 2
        selected_ids = [row["dataset_id"]]
    failed = 0
    for dataset_id in selected_ids:
        if not _download_one(dataset_id):
            failed += 1
    print("\n[STORAGE]", json.dumps(manager.storage_status(), ensure_ascii=False, indent=2))
    print(f"[CATALOG] {len(manager.list_datasets())} dataset terdaftar; {failed} unduhan gagal/tertunda.")
    return 2 if failed else 0


def choose_dataset() -> dict | None:
    rows = manager.list_datasets()
    if not rows:
        print("Belum ada dataset terdaftar. Jalankan menu 4 terlebih dahulu.")
        return None
    print("\nDataset tersimpan:")
    for index, row in enumerate(rows, 1):
        print(f" {index}. {row.get('name')} · {row.get('dataset_id')}:{row.get('version')} · {row.get('status')} · rights={row.get('license_status')}")
    selected = ask("Nomor dataset")
    try:
        index = int(selected) - 1
        return rows[index] if 0 <= index < len(rows) else None
    except (ValueError, IndexError):
        return None


def action_5() -> int:
    print("\n[5] ANALISIS / PERSIAPAN DATASET / TRAINING")
    row = choose_dataset()
    if not row:
        return 1
    if not row.get("extraction_path"):
        print("Dataset belum diverifikasi dan diekstrak. Jalankan menu 4 terlebih dahulu.")
        return 2
    try:
        print("Konfirmasi ini adalah attestation operator; pastikan frame dari video/sesi sumber yang sama tidak tersebar lintas split.")
        grouped = yes("Train/val/test sudah dipisah berdasarkan video/sesi sumber?")
        try:
            groups = int(ask("Jumlah grup sumber independen (minimal 3)", "3"))
        except ValueError:
            groups = 0
        row = manager.prepare_dataset(row["dataset_id"], row["version"],
                                      source_grouping_confirmed=grouped, source_group_count=groups)
        prep = row.get("preparation") or {}
        notify_telegram(f"UAIP · ANALISIS DATASET VIA CMD\n{row.get('name')} · {row.get('dataset_id')}:{row.get('version')}\nTraining ready: {row.get('training_ready')}\nBlocker: {'; '.join(prep.get('training_blockers') or [])[:500] or 'tidak ada'}")
        print(json.dumps({"file_counts": prep.get("file_counts"), "coco": prep.get("coco"),
                          "yolo": prep.get("yolo"), "tracking_annotations_found": prep.get("tracking_annotations_found"),
                          "detected_tasks": prep.get("detected_tasks"), "dataset_adapter": prep.get("dataset_adapter"),
                          "training_ready": row.get("training_ready"),
                          "training_blockers": prep.get("training_blockers"),
                          "training_package_path": row.get("training_package_path")}, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(f"[ERROR] Persiapan dataset gagal: {type(exc).__name__}: {exc}")
        return 2
    if not row.get("training_ready"):
        print("[BLOCKED] Dataset belum memenuhi syarat training. Perbaiki blocker dan review lisensi, lalu ulangi menu 5.")
        return 2
    if not yes("Mulai fine-tuning RT-DETRv4-S sekarang?", False):
        print("[OK] Dataset siap training; training belum dijalankan.")
        return 0
    try:
        epochs = max(5, min(300, int(ask("Epoch", "58"))))
        batch = max(1, min(8, int(ask("Batch size", "2"))))
        workers = max(0, min(8, int(ask("Workers", "2"))))
    except ValueError:
        print("Parameter training tidak valid.")
        return 2
    job_id = f"rtdetrv4-ext-cli-{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    job_dir = Path(paths.models) / "rtdetrv4_training_jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    log_path = job_dir / "training.log"
    script = ROOT / "training" / "rtdetrv4" / "train_local.py"
    command = [sys.executable, str(script), "--dataset-dir", str(row["training_package_path"]),
               "--job-dir", str(job_dir), "--runtime-dir", str(Path(paths.models) / "rtdetrv4_training_runtime"),
               "--epochs", str(epochs), "--batch-size", str(batch), "--workers", str(workers)]
    print(f"[TRAINING] Job {job_id}; log: {log_path}")
    with log_path.open("a", encoding="utf-8", errors="replace") as log:
        process = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        last_stage = ""
        while process.poll() is None:
            status_path = job_dir / "status.json"
            try:
                status = json.loads(status_path.read_text(encoding="utf-8"))
                stage = str(status.get("stage") or status.get("status") or "running")
                if stage != last_stage:
                    print(f"[TRAINING] {stage} · epoch {status.get('epoch', '?')}/{epochs}")
                    last_stage = stage
            except Exception:
                pass
            time.sleep(5)
        code = int(process.returncode or 0)
    if code == 0:
        print("[OK] Training selesai. Model dan checkpoint tersimpan; tidak otomatis dipromosikan ke produksi.")
        notify_telegram(f"UAIP · TRAINING DATASET SELESAI\n{row.get('name')}\nJob: {job_id}\nLog: {log_path}")
    else:
        print(f"[ERROR] Training berhenti dengan kode {code}. Checkpoint/log dipertahankan untuk diagnosis.")
        notify_telegram(f"UAIP · TRAINING DATASET GAGAL\n{row.get('name')}\nJob: {job_id}\nExit: {code}")
    return code


if __name__ == "__main__":
    os.environ["DVP_CLI_PROGRESS"] = "1"
    os.environ.setdefault("PIP_PROGRESS_BAR", "on")
    if len(sys.argv) < 2 or sys.argv[1] not in {"4", "5"}:
        print("Usage: python dataset_manager_cli.py [4|5]")
        raise SystemExit(2)
    raise SystemExit(action_4() if sys.argv[1] == "4" else action_5())
