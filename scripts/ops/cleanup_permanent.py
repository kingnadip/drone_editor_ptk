"""Standalone, preview-first permanent cleanup for the Windows launcher.

Uses only the Python standard library so cleanup remains available even if the
application backend/venv is damaged. It never follows symlinks or removes roots.
"""
from __future__ import annotations

import os
import shutil
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.core.storage_layout import resolve_storage_layout
_LAYOUT = resolve_storage_layout(app_root=ROOT)
DATA = _LAYOUT.data
RUNTIME = _LAYOUT.runtime

ROOTS = {
    "temporary": [DATA / "temporary"],
    "cache": [DATA / "cache", DATA / "models" / ".cache", DATA / "models" / "torch_cache"],
    "previews": [DATA / "enhanced", DATA / "previews", DATA / "proxies"],
    "dataset_archives": [DATA / "models" / "dataset" / "reference_bank" / "annotation_workspace" / "exports"],
    "export_archives": [DATA / "exports"],
    "logs": [_LAYOUT.logs],
    "training_runtime": [DATA / "models" / "yolox_training_runtime"],
    "source_zip_archives": [DATA / "cloud_sources", DATA / "source_manager"],
    "runtime_temp": [_LAYOUT.temp],
}
LABELS = {
    "temporary": "File sementara aplikasi",
    "cache": "Cache aplikasi/model",
    "previews": "Preview, enhanced, dan proxy",
    "dataset_archives": "ZIP/build sementara anotasi dataset",
    "export_archives": "ZIP pada folder ekspor",
    "logs": "Log aplikasi",
    "training_runtime": "Runtime training YOLOX sementara",
    "source_zip_archives": "ZIP bekas impor Manajemen Sumber/cloud",
    "runtime_temp": "Temporary runtime Python/npm",
    "python_cache": "__pycache__, .pyc, pytest/mypy/ruff cache",
}
EXCLUDED = {"node_modules", ".git", ".venv", "venv", "dist", "build", "data"}


def size(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())
    except OSError:
        return 0


def candidates(category: str) -> list[Path]:
    found: list[Path] = []
    if category == "python_cache":
        for base, dirs, files in os.walk(ROOT):
            current = Path(base)
            dirs[:] = [d for d in dirs if d not in EXCLUDED and not (current / d).is_symlink()]
            if current.name in {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}:
                found.append(current)
                dirs[:] = []
                continue
            found.extend(current / name for name in files if name.endswith((".pyc", ".pyo")))
        return found
    for root in ROOTS.get(category, []):
        if not root.exists() or root.is_symlink():
            continue
        if category in {"export_archives", "source_zip_archives"}:
            found.extend(p for p in root.rglob("*.zip") if p.is_file() and not p.is_symlink())
        elif category == "dataset_archives":
            found.extend(p for p in root.glob("*.zip") if p.is_file() and not p.is_symlink())
            found.extend(p for p in root.glob(".build_*") if not p.is_symlink())
        else:
            found.extend(p for p in root.iterdir() if not p.is_symlink() and not (category == "logs" and p.is_dir()))
    return sorted(set(found), key=lambda p: str(p).casefold())


def safe_delete(path: Path, category: str) -> tuple[bool, str, int]:
    try:
        if path.is_symlink():
            return False, "symlink dilindungi", 0
        target = path.resolve(strict=True)
        roots = ROOTS.get(category, [])
        if category == "python_cache":
            if not target.is_relative_to(ROOT.resolve()) or any(part in EXCLUDED for part in target.parts):
                return False, "di luar cakupan cache aplikasi", 0
        else:
            allowed = False
            for root in roots:
                if root.exists() and target.is_relative_to(root.resolve()) and target != root.resolve():
                    allowed = True
                    break
            if not allowed:
                return False, "path di luar root yang diizinkan", 0
        if category in {"export_archives", "source_zip_archives"} and target.suffix.casefold() != ".zip":
            return False, "hanya ZIP yang boleh dihapus pada kategori ini", 0
        amount = size(target)
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)
        return True, "dihapus permanen", amount
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:220], 0


def main() -> int:
    for port in range(8000, 8011):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.5):
                print(f"[DITAHAN] Backend Drone Video Platform masih aktif pada port {port}. Tutup aplikasi sebelum membersihkan file.")
                return 3
        except Exception:
            pass
    print("\nPembersihan permanen — pratinjau terlebih dahulu")
    print(f"Project : {ROOT}")
    print(f"Data    : {DATA}")
    print(f"Runtime : {RUNTIME}")
    print("\nKategori:")
    snapshot: dict[str, list[Path]] = {}
    for index, category in enumerate([*ROOTS, "python_cache"], 1):
        rows = candidates(category)
        snapshot[category] = rows
        total = sum(size(p) for p in rows)
        print(f" {index:>2}. {category:<22} {len(rows):>5} item · {total / 1048576:>9.1f} MB · {LABELS[category]}")
    print("\nData yang dilindungi: database SQLite, video asli, upload, Media Library, dataset/anotasi, model aktif, dan ekspor final non-ZIP.")
    print("ZIP lama di Manajemen Sumber hanya dihapus jika kategori source_zip_archives dipilih.")
    raw = input("Pilih nomor dipisahkan koma, A=semua kategori, Enter=batal: ").strip().casefold()
    if not raw:
        print("Dibatalkan; tidak ada file yang dihapus.")
        return 0
    categories = list(snapshot)
    if raw in {"a", "all", "semua"}:
        selected = categories
    else:
        try:
            numbers = sorted({int(x.strip()) for x in raw.split(",") if x.strip()})
            if any(n < 1 or n > len(categories) for n in numbers):
                raise ValueError
            selected = [categories[n - 1] for n in numbers]
        except ValueError:
            print("Pilihan tidak valid; tidak ada file yang dihapus.")
            return 2
    targets = [(category, path) for category in selected for path in snapshot[category]]
    total = sum(size(path) for _, path in targets)
    print(f"\nAkan menghapus {len(targets)} item ({total / 1048576:.1f} MB).")
    confirm = input('Ketik persis "HAPUS PERMANEN" untuk melanjutkan: ').strip()
    if confirm != "HAPUS PERMANEN":
        print("Konfirmasi tidak cocok; tidak ada file yang dihapus.")
        return 0
    removed = skipped = freed = 0
    errors = []
    for category, path in targets:
        ok, reason, amount = safe_delete(path, category)
        if ok:
            removed += 1
            freed += amount
        else:
            skipped += 1
            errors.append((str(path), reason))
    print(f"\nSelesai: {removed} item dihapus · {skipped} dilewati · {freed / 1048576:.1f} MB dibebaskan.")
    for path, reason in errors[:20]:
        print(f"[LEWATI] {path}: {reason}")
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
