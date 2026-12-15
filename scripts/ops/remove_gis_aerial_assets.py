#!/usr/bin/env python3
"""Remove retired GIS/OSM/Aerial Takeout code-data caches by explicit whitelist.

Dry-run is the default. User video, projects, exports, SQLite databases,
backups, custom training data, and the core Trimmer detector/runtime are kept.
"""
from __future__ import annotations
import argparse
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.core.storage_layout import resolve_storage_layout

# Dataset directories are operator assets, not GIS runtime caches. Never include
# VisDrone/UAVDT/DroneVehicle/DOTA/UAVid or local datasets in automatic cleanup.
RETIRED_DATASET_IDS: tuple[str, ...] = ()


def data_root() -> Path:
    return resolve_storage_layout(app_root=ROOT).data


def local_appdata() -> Path:
    # Retained only for diagnostics/legacy cleanup references; active cache roots
    # come from DVP_HOME through the central storage resolver.
    return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")).expanduser().resolve()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Delete only the explicitly listed retired GIS/OSM/Aerial folders and model caches.")
    parser.add_argument("--once", action="store_true", help="Use a revision-specific marker so startup cleanup runs only once.")
    args = parser.parse_args()

    data = data_root()
    marker = data / ".rev13310_geo_aerial_cleanup.done"
    if args.once and marker.is_file():
        print("Rev133.10 geospatial/aerial takeout cleanup already completed; nothing to do.")
        return 0

    layout = resolve_storage_layout(app_root=ROOT)
    cache = Path(os.environ.get("DVP_AI_CACHE_ROOT") or layout.ai_cache).expanduser().resolve()
    runtimes = Path(os.environ.get("DVP_AI_RUNTIME_ROOT") or layout.ai_runtime).expanduser().resolve()
    local = local_appdata()

    targets = [
        # Dedicated geospatial, OSM and aerial-takeout data.
        data / "gis", data / "osm", data / "openstreetmap", data / "open_aerial_map",
        data / "aerial", data / "aerial_photo", data / "aerial_photos", data / "orthophotos",
        data / "photogrammetry", data / "geospatial", data / "intelligence" / "aerial",
        # Dedicated model folders; core YOLOX/RT-DETR and custom user models are not targeted.
        data / "models" / "aerial", data / "models" / "gis", data / "models" / "osm",
        data / "models" / "photogrammetry", data / "models" / "orthophotos",
        data / "models" / "colmap", data / "models" / "opendronemap", data / "models" / "alicevision",
        data / "models" / "rfdetr", data / "models" / "dinov2", data / "models" / "depth_anything_v2",
        data / "models" / "places365", data / "models" / "pidnet", data / "models" / "ddrnet",
        # Dedicated cache and optional runtime folders only.
        cache / "gis", cache / "osm", cache / "openstreetmap", cache / "open_aerial_map",
        cache / "aerial", cache / "photogrammetry", cache / "orthophotos", cache / "geospatial",
        cache / "colmap", cache / "opendronemap", cache / "alicevision", cache / "rfdetr",
        runtimes / "geo", runtimes / "gis", runtimes / "osm_index", runtimes / "photogrammetry",
        runtimes / "colmap", runtimes / "opendronemap", runtimes / "alicevision", runtimes / "openmvs",
        runtimes / "gdal", runtimes / "rasterio", runtimes / "geospatial",
        # Explicit legacy LocalAppData paths; never target the DVP-AI root itself.
        local / "DVP-AI" / "environments" / "photogrammetry",
        local / "DVP-AI" / "environments" / "geospatial",
        local / "DVP-AI" / "environments" / "colmap",
        local / "DVP-AI" / "environments" / "alicevision",
        local / "DVP-AI" / "environments" / "openmvs",
    ]
    checkpoint_dirs = (cache / "hub" / "checkpoints", cache / "torch" / "hub" / "checkpoints",
                       local / "DVP-AI" / "cache" / "hub" / "checkpoints",
                       local / "DVP-AI" / "cache" / "torch" / "hub" / "checkpoints")
    checkpoint_patterns = (
        "dinov2*", "depth_anything*", "rfdetr*", "places365*", "pidnet*", "ddrnet*",
    )
    for checkpoint_dir in checkpoint_dirs:
        if checkpoint_dir.is_dir():
            for pattern in checkpoint_patterns:
                targets.extend(checkpoint_dir.glob(pattern))

    hf_hub = cache / "huggingface" / "hub"
    hf_patterns = (
        "models--depth-anything--Depth-Anything-V2-*", "models--facebook--dinov2-*",
        "models--roboflow--rfdetr-*",
    )
    if hf_hub.is_dir():
        for pattern in hf_patterns:
            targets.extend(hf_hub.glob(pattern))

    unique = []
    seen = set()
    protected = {data.resolve(), (data / "models").resolve(), (data / "models" / "dataset").resolve(),
                 cache.resolve(), local.resolve(), runtimes.resolve()}
    for item in targets:
        try:
            resolved = item.resolve()
            if resolved in seen or resolved in protected:
                continue
            seen.add(resolved)
            if item.exists() or item.is_symlink():
                unique.append(item)
        except OSError:
            continue

    print("GIS/OSM/Aerial Takeout cleanup targets:")
    if not unique:
        print("  (none found)")
    for item in unique:
        print(f"  - {item}")
    print("\nPreserved: YOLOX-S, RT-DETRv4-S, ONNX Runtime, OpenVINO, custom detector registry, shared AI evidence, source videos, projects, exports, SQLite databases, backups, VisDrone/UAVDT/DroneVehicle/DOTA/UAVid, and all operator-created datasets.")
    if not args.apply:
        print("\nDRY RUN ONLY. Re-run with --apply to delete the listed targets.")
        return 0

    failures = []
    for item in unique:
        try:
            if item.is_symlink() or item.is_file():
                item.unlink()
            elif item.is_dir():
                shutil.rmtree(item)
            print(f"REMOVED {item}")
        except OSError as exc:
            failures.append((str(item), str(exc)))
    if failures:
        for path, error in failures:
            print(f"FAILED {path}: {error}")
        return 2
    if args.once:
        data.mkdir(parents=True, exist_ok=True)
        marker.write_text("Rev133.10 GIS/OSM/Aerial Takeout cleanup completed.\n", encoding="utf-8")
    print("\nCleanup completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
