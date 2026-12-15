"""Deterministic frontend source/build identity shared by launcher and API.

A modification-time check is not reliable after ZIP extraction or copying a
project over an existing installation. The build is current only when the
manifest fingerprint exactly matches the current frontend source tree.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Iterable

MANIFEST_NAME = "frontend-build-manifest.json"
REQUIRED_PAGES = (
    "index.html",
    "downloader/index.html",
    "analysis/index.html",
    "trimmer/index.html",
    "compiler/index.html",
)
_EXCLUDED_PARTS = {
    "node_modules", "dist", ".dist-staging", ".dist-previous", ".vite",
    ".git", "__pycache__", ".pytest_cache",
}
_EXPLICIT_FILES = (
    "package.json", "package-lock.json", "vite.config.ts", "tsconfig.json",
    "index.html", "downloader/index.html", "analysis/index.html",
    "trimmer/index.html", "compiler/index.html", "sources/index.html",
    "offline/index.html", "scripts_build_frontend.mjs", "scripts_write_build_manifest.mjs",
    "scripts_audit_local_assets.mjs", "scripts_test_backend_target.mjs",
    "scripts_test_rev1263_build_contract.mjs",
    "scripts_test_rev13510_compiler.mjs",
    "scripts_test_rev13515_compiler_layout.mjs",
    "scripts_test_rev13516_hourly_shape.mjs",
    "scripts_test_rev1270_ui_contract.mjs",
    "scripts_test_rev1272_color_contrast.mjs",
    "scripts_test_platform_motion.mjs",
    "scripts_test_rev13537_build_preflight.mjs",
    "scripts_test_rev1274_layout.mjs",
    "scripts_test_platform_framework.mjs",
    "scripts_test_rev133_uaip_contract.mjs",
    "scripts_test_rev13526_startup_contract.mjs",
    "scripts_test_rev13527_evaluation_lab.mjs",
    "scripts_test_rev13528_trimmer_export.mjs",
    "scripts_test_rev13536_runtime_diagnostics.mjs",
    "scripts_test_rev13533_startup_browser.mjs",
    "scripts_test_rev13564_launcher_hotfix.mjs",
    "scripts_test_rev13565_reconciliation_boot_recovery.mjs",
    "scripts_test_rev13544_efficiency.mjs",
    "scripts_test_rev13545_ai_setup_contract.mjs",
    "scripts_test_rev13548_contracts.mjs",
    "scripts_test_rev13559_refresh_parallel_dispatch.mjs",
    "scripts_test_rev13541_node_registry.mjs",
    "scripts_test_rev13560_compiler_runtime.mjs",
    "scripts_test_rev13557_rtdetrv4_training.mjs",
    "scripts_test_rev13559_network_resilient_build.mjs",
    "scripts_test_rev135746_hf8_release_ai_repair.mjs",
    "scripts_test_rev135747_hf9_startup_ai_contract.mjs",
)
_SOURCE_DIRS = ("src", "public", "scripts")


def iter_frontend_source_files(frontend_root: Path) -> list[Path]:
    root = Path(frontend_root).resolve()
    files: set[Path] = set()
    for relative in _EXPLICIT_FILES:
        candidate = root / relative
        if candidate.is_file():
            files.add(candidate)
    for dirname in _SOURCE_DIRS:
        folder = root / dirname
        if not folder.is_dir():
            continue
        for candidate in folder.rglob("*"):
            if not candidate.is_file() or any(part in _EXCLUDED_PARTS for part in candidate.parts):
                continue
            files.add(candidate.resolve())
    return sorted(files, key=lambda path: path.relative_to(root).as_posix().lower())


def frontend_source_fingerprint(frontend_root: Path) -> str:
    root = Path(frontend_root).resolve()
    digest = hashlib.sha256()
    for path in iter_frontend_source_files(root):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        content = path.read_bytes()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def installation_id(frontend_root: Path) -> str:
    """Opaque stable identifier for one extracted project directory."""
    project_root = Path(frontend_root).resolve().parent
    normalized = str(project_root).replace("\\", "/").casefold().encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()[:24]


def _bundle_references_resolve(dist: Path, relative_page: str) -> bool:
    page = dist / relative_page
    if not page.is_file() or page.stat().st_size < 100:
        return False
    try:
        html = page.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    refs = re.findall(r'(?:src|href)=["\']([^"\']+)["\']', html)
    local_asset_refs = [ref for ref in refs if "assets/" in ref and not ref.startswith(("http://", "https://", "data:"))]
    if not local_asset_refs:
        return False
    for ref in local_asset_refs:
        clean = ref.split("?", 1)[0].split("#", 1)[0]
        target = (dist / clean.lstrip("/")) if clean.startswith("/") else (page.parent / clean)
        try:
            target = target.resolve()
            target.relative_to(dist.resolve())
        except (OSError, ValueError):
            return False
        if not target.is_file() or target.stat().st_size <= 0:
            return False
    return True


def frontend_bundle_validation_errors(frontend_root: Path, dist_root: Path, expected_version: str) -> list[str]:
    """Return actionable reasons when a Vite bundle is not current/complete."""
    root = Path(frontend_root).resolve()
    dist = Path(dist_root).resolve()
    errors: list[str] = []
    assets = dist / "assets"
    if not assets.is_dir():
        errors.append("Direktori frontend/dist/assets tidak ditemukan")
    elif not any(item.is_file() and item.stat().st_size > 0 for item in assets.iterdir()):
        errors.append("Direktori frontend/dist/assets tidak memiliki file aset langsung yang valid")

    for relative_page in REQUIRED_PAGES:
        page = dist / relative_page
        if not page.is_file():
            errors.append(f"Halaman multi-entry tidak ditemukan: {relative_page}")
            continue
        if page.stat().st_size < 100:
            errors.append(f"Halaman multi-entry terlalu kecil/kosong: {relative_page}")
            continue
        try:
            html = page.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            errors.append(f"Halaman tidak dapat dibaca {relative_page}: {type(exc).__name__}: {exc}")
            continue
        refs = re.findall(r'(?:src|href)=["\']([^"\']+)["\']', html)
        local_refs = [ref for ref in refs if "assets/" in ref and not ref.startswith(("http://", "https://", "data:"))]
        if not local_refs:
            errors.append(f"Halaman tidak mereferensikan aset lokal assets/: {relative_page}")
            continue
        for ref in local_refs:
            clean = ref.split("?", 1)[0].split("#", 1)[0]
            target = (dist / clean.lstrip("/")) if clean.startswith("/") else (page.parent / clean)
            try:
                target = target.resolve()
                target.relative_to(dist)
            except (OSError, ValueError):
                errors.append(f"Referensi aset keluar dari frontend/dist: {relative_page} -> {ref}")
                continue
            if not target.is_file():
                errors.append(f"Aset yang dirujuk tidak ditemukan: {relative_page} -> {ref}")
            elif target.stat().st_size <= 0:
                errors.append(f"Aset yang dirujuk kosong: {relative_page} -> {ref}")

    manifest_path = dist / MANIFEST_NAME
    manifest_loaded = False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_loaded = True
    except FileNotFoundError:
        errors.append(f"Manifest tidak ditemukan: {MANIFEST_NAME}")
        manifest = None
    except (OSError, ValueError, TypeError) as exc:
        errors.append(f"Manifest tidak valid/tidak dapat dibaca: {type(exc).__name__}: {exc}")
        manifest = None

    if manifest_loaded:
        if not isinstance(manifest, dict):
            errors.append("Manifest harus berupa objek JSON")
        else:
            if manifest.get("schema_version") != 1:
                errors.append(f"Schema manifest berbeda: {manifest.get('schema_version')!r}, diharapkan 1")
            actual_version = str(manifest.get("version") or "")
            if actual_version != str(expected_version or ""):
                errors.append(f"Versi manifest berbeda: {actual_version!r}, diharapkan {expected_version!r}")
            try:
                source_files = iter_frontend_source_files(root)
                current = frontend_source_fingerprint(root)
            except OSError as exc:
                errors.append(f"Fingerprint source tidak dapat dihitung: {type(exc).__name__}: {exc}")
            else:
                declared_count = manifest.get("source_file_count")
                if declared_count is not None and declared_count != len(source_files):
                    errors.append(f"Jumlah file fingerprint berbeda: manifest={declared_count}, backend={len(source_files)}")
                actual_fingerprint = str(manifest.get("source_fingerprint") or "")
                if actual_fingerprint != current:
                    errors.append("SHA-256 source fingerprint berbeda: "
                                   f"manifest={actual_fingerprint[:16] or 'kosong'}…, backend={current[:16]}…")
    return errors


def frontend_bundle_is_current(frontend_root: Path, dist_root: Path, expected_version: str) -> bool:
    """Validate multi-entry pages, local assets, manifest version and source identity."""
    try:
        return not frontend_bundle_validation_errors(frontend_root, dist_root, expected_version)
    except OSError:
        return False
