#!/usr/bin/env python3
"""Create a clean source release ZIP without bundling local runtime/user data.

Usage: python scripts/architecture/package_release.py [output.zip]
Only standard-library modules are used. The source tree is never modified.
"""
from __future__ import annotations

import argparse
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKIP_PARTS = {
    ".git", ".venv", "venv", "node_modules", "dist", "build", "__pycache__", ".dvp",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
}
SKIP_NAMES = {".env", ".env.local", ".env.production", ".DS_Store", "Thumbs.db",
              ".dvp-frontend-repair.lock"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".log", ".tmp", ".bak"}
DATA_ALLOWED_FILES = {".gitkeep", "README_DATA_DIR.txt"}


def version() -> str:
    text = (ROOT / "backend/app/core/config.py").read_text(encoding="utf-8")
    match = re.search(r'^APP_VERSION\s*=\s*["\']([^"\']+)', text, re.M)
    if not match:
        raise RuntimeError("APP_VERSION not found")
    return match.group(1)


def release_package_name() -> str:
    manifest = ROOT / "RELEASE_MANIFEST.md"
    if manifest.exists():
        match = re.search(r"^- Release package: `([^`]+\.zip)`", manifest.read_text(encoding="utf-8"), re.M)
        if match:
            return match.group(1)
    return f"DroneVideoPlatform_Source_v{version()}.zip"


def included(path: Path) -> bool:
    rel = path.relative_to(ROOT)
    if any(part in SKIP_PARTS for part in rel.parts):
        return False
    if path.name in SKIP_NAMES or path.suffix.lower() in SKIP_SUFFIXES:
        return False
    if rel.parts and rel.parts[0] == "data":
        return path.name in DATA_ALLOWED_FILES
    if rel.parts and rel.parts[0] == "backend" and len(rel.parts) > 1 and rel.parts[1] == ".env":
        return False
    return path.is_file()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", help="Destination ZIP; defaults beside the project root")
    args = parser.parse_args()
    ver = version()
    output = Path(args.output).expanduser().resolve() if args.output else ROOT.parent / release_package_name()
    output.parent.mkdir(parents=True, exist_ok=True)
    launchers = sorted(ROOT.glob("DroneVideoPlatform_Rev*.bat"))
    if len(launchers) != 1:
        raise RuntimeError(f"Exactly one release-numbered DroneVideoPlatform BAT is required; found {len(launchers)}")
    if not (ROOT / "DVP_PORTABLE_MODE.json").is_file():
        raise RuntimeError("DVP_PORTABLE_MODE.json is required for the portable release")
    files = sorted((path for path in ROOT.rglob("*") if included(path)), key=lambda item: item.relative_to(ROOT).as_posix())
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=8) as archive:
        for path in files:
            # Flat archive entries: extracting to D:\DroneVideoPlatform puts
            # start.bat and source folders directly there, never in a nested
            # same-name wrapper directory.
            archive.write(path, path.relative_to(ROOT).as_posix())
    print(f"Created: {output}")
    print(f"Version: {ver}; files: {len(files)}; size: {output.stat().st_size:,} bytes")
    print("Runtime databases, queue state, previews, downloads, model weights, datasets, logs and exports are excluded.")
    print("Archive entries are flat; extract directly into one stable folder such as D:\\DroneVideoPlatform.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
