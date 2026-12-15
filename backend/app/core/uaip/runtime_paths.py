from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from ..storage_layout import resolve_storage_layout

_DLL_HANDLES: dict[str, Any] = {}


def runtime_root() -> Path:
    return resolve_storage_layout().ai_runtime


def activate_runtime(runtime_id: str) -> dict[str, Any]:
    """Expose one isolated runtime to the application process on demand.

    This keeps the main backend environment lean. On Windows, register native
    DLL directories before importing packages such as ONNX Runtime/OpenVINO.
    """
    runtime_id = str(runtime_id or "").strip().lower()
    if not runtime_id or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for ch in runtime_id):
        raise ValueError("runtime_id tidak valid")
    configured = os.environ.get(f"DVP_{runtime_id.upper()}_SITE")
    site = Path(configured).expanduser().resolve() if configured else runtime_root() / runtime_id / "Lib" / "site-packages"
    if not site.is_dir():
        return {"available": False, "runtime_id": runtime_id, "site_packages": str(site)}
    site_text = str(site)
    if site_text not in sys.path:
        sys.path.insert(0, site_text)
    dll_dirs: list[str] = []
    if os.name == "nt" and hasattr(os, "add_dll_directory"):
        candidates = [site]
        if runtime_id == "onnx":
            candidates.append(site / "onnxruntime" / "capi")
        elif runtime_id == "openvino":
            candidates.extend([site / "openvino" / "libs", site / "openvino" / "libs" / "tbb"])
        elif runtime_id == "paddle":
            candidates.extend([site / "paddle" / "libs", site / "paddle" / "base"])
        for candidate in candidates:
            if candidate.is_dir():
                try:
                    if str(candidate) not in _DLL_HANDLES:
                        _DLL_HANDLES[str(candidate)] = os.add_dll_directory(str(candidate))
                    dll_dirs.append(str(candidate))
                except OSError:
                    pass
    return {"available": True, "runtime_id": runtime_id, "site_packages": site_text, "dll_dirs": dll_dirs}
