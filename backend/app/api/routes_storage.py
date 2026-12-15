"""Explicit, preview-first permanent cleanup for app-owned generated artifacts only."""
from __future__ import annotations
import os, shutil
from pathlib import Path
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from ..core.config import paths, ROOT_DIR
from ..core.storage_layout import resolve_storage_layout
from ..database import db

router = APIRouter(prefix="/api/storage", tags=["Storage cleanup"])


def _roots() -> dict[str, list[Path]]:
    return {
        "temporary": [paths.temporary],
        "cache": [paths.data / "cache", paths.models / ".cache", paths.models / "torch_cache"],
        "previews": [paths.data / "enhanced", paths.data / "previews", paths.data / "proxies"],
        "dataset_archives": [paths.dataset / "reference_bank" / "annotation_workspace" / "exports"],
        "export_archives": [paths.exports],
        "logs": [paths.logs],
        "training_runtime": [paths.models / "yolox_training_runtime"],
        # Old ZIPs imported from cloud/source-management workflows only; never
        # remove videos, documents, or source folders from these locations.
        "source_zip_archives": [paths.data / "cloud_sources", paths.data / "source_manager"],
        "runtime_temp": [resolve_storage_layout().temp],
    }


def _walk(root: Path, category: str) -> list[Path]:
    if not root.exists() or root.is_symlink():
        return []
    out = []
    if category in {"export_archives", "source_zip_archives"}:
        candidates = root.rglob("*.zip")
    elif category == "dataset_archives":
        candidates = list(root.glob("*.zip")) + list(root.glob(".build_*"))
    elif category == "python_cache":
        candidates = []
    else:
        candidates = root.iterdir()
    for item in candidates:
        try:
            if item.is_symlink():
                continue
            if category == "logs" and item.is_dir():
                continue
            out.append(item)
        except OSError:
            continue
    return out


def _python_cache_paths() -> list[Path]:
    excluded = {"node_modules", ".git", ".venv", "venv", "dist", "build", "data"}
    out = []
    for base, dirs, files in os.walk(ROOT_DIR):
        dirs[:] = [d for d in dirs if d not in excluded and not Path(base, d).is_symlink()]
        current = Path(base)
        if current.name in {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}:
            out.append(current)
            dirs[:] = []
            continue
        for filename in files:
            if filename.endswith((".pyc", ".pyo")):
                out.append(current / filename)
    return out


def _size(path: Path) -> int:
    try:
        if path.is_file(): return path.stat().st_size
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())
    except OSError:
        return 0


@router.get("/cleanup-preview")
def cleanup_preview():
    categories = {}
    for category, roots in _roots().items():
        files = []
        for root in roots:
            files.extend(_walk(root, category))
        categories[category] = {"count": len(files), "bytes": sum(_size(p) for p in files),
            "items": [{"name": p.name, "path": str(p), "bytes": _size(p), "is_directory": p.is_dir()}
                      for p in files[:200]]}
    pycache = _python_cache_paths()
    categories["python_cache"] = {"count": len(pycache), "bytes": sum(_size(p) for p in pycache),
        "items": [{"name": p.name, "path": str(p), "bytes": _size(p), "is_directory": p.is_dir()}
                  for p in pycache[:200]]}
    return {"categories": categories,
        "protected": ["database SQLite", "video asli/uploads", "dokumen sumber non-ZIP", "media library", "model ONNX/PyTorch terpasang",
                      "dataset dan anotasi", "hasil ekspor final non-ZIP"],
        "warning": "Hanya kategori yang dipilih dan ditampilkan pada pratinjau yang akan dihapus. Tindakan permanen tidak dapat dibatalkan."}


class CleanupRequest(BaseModel):
    categories: list[str] = Field(default_factory=list, max_length=10)
    confirmation: str = Field(..., min_length=1, max_length=40)


@router.post("/cleanup")
def cleanup(body: CleanupRequest):
    if body.confirmation != "HAPUS PERMANEN":
        raise HTTPException(400, 'Ketik persis "HAPUS PERMANEN" untuk melanjutkan.')
    allowed = set(_roots()) | {"python_cache"}
    selected = list(dict.fromkeys(body.categories))
    if not selected or any(category not in allowed for category in selected):
        raise HTTPException(400, "Pilih minimal satu kategori cleanup yang tersedia.")
    # Never remove temp/export artifacts while background jobs are actively using them.
    try:
        from ..workers import batch_worker
        if batch_worker.active_items() and ("temporary" in selected or "previews" in selected):
            raise HTTPException(409, "Ada proses Trimmer aktif. Jeda/selesaikan proses sebelum menghapus temporary atau preview.")
    except HTTPException:
        raise
    except Exception:
        pass
    if "export_archives" in selected:
        running = int(db.scalar("SELECT COUNT(*) FROM export_jobs WHERE status IN ('queued','running')") or 0)
        if running:
            raise HTTPException(409, "Ada proses ekspor berjalan. Tunggu sampai selesai sebelum menghapus arsip ekspor.")
    if "source_zip_archives" in selected:
        try:
            running_cloud = int(db.scalar("SELECT COUNT(*) FROM cloud_source_jobs WHERE status IN ('queued','running')") or 0)
        except Exception:
            running_cloud = 0
        if running_cloud:
            raise HTTPException(409, "Ada impor cloud berjalan. Tunggu sampai selesai sebelum menghapus ZIP sumber.")
    removed, skipped, errors = [], [], []
    category_roots = _roots()
    for category in selected:
        candidates = _python_cache_paths() if category == "python_cache" else [p for root in category_roots[category] for p in _walk(root, category)]
        for target in candidates:
            try:
                if target.is_symlink():
                    skipped.append({"path": str(target), "reason": "symlink dilindungi"}); continue
                resolved = target.resolve(strict=True)
                if category == "python_cache":
                    if not resolved.is_relative_to(ROOT_DIR.resolve()) or any(part in {"node_modules", "data", ".git", ".venv", "venv"} for part in resolved.parts):
                        skipped.append({"path": str(target), "reason": "di luar cakupan cache aplikasi"}); continue
                else:
                    roots = [r.resolve() for r in category_roots[category] if r.exists()]
                    if not any(resolved.is_relative_to(root) and resolved != root for root in roots):
                        skipped.append({"path": str(target), "reason": "path di luar root yang diizinkan"}); continue
                size = _size(resolved)
                if resolved.is_dir(): shutil.rmtree(resolved)
                else: resolved.unlink(missing_ok=True)
                removed.append({"path": str(resolved), "bytes": size, "category": category})
            except Exception as exc:
                errors.append({"path": str(target), "error": str(exc)[:240]})
    return {"deleted_count": len(removed), "freed_bytes": sum(x["bytes"] for x in removed),
            "removed": removed[:500], "skipped": skipped[:100], "errors": errors[:100],
            "message": "Pembersihan permanen selesai. Database, file asli, dataset, model aktif, dan ekspor non-ZIP tetap dilindungi."}
