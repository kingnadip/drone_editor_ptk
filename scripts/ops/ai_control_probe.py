from __future__ import annotations

"""Preflight the standalone AI provisioning interpreter without starting the app.

This probe intentionally imports only the UAIP control-plane and stdlib modules.
It must not import FastAPI, OpenCV, NumPy, PyTorch, or the backend venv.
"""

import json
import sys
import traceback
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-only", action="store_true", help="Validate interpreter and manifest without creating storage or ledger files.")
    args = parser.parse_args()
    try:
        if not ((3, 11) <= sys.version_info[:2] < (3, 13)):
            raise RuntimeError(
                f"AI control-plane mensyaratkan Python 3.11/3.12 x64; ditemukan {sys.version.split()[0]}"
            )
        if sys.maxsize <= 2**32:
            raise RuntimeError("AI control-plane memerlukan Python 64-bit.")

        from app.core.config import paths
        from app.core.uaip import provisioning, store

        manifest = provisioning.manifest()
        items = manifest.get("items") if isinstance(manifest, dict) else None
        if not isinstance(items, list) or not items:
            raise RuntimeError("Manifest provisioning UAIP tidak terbaca atau tidak memiliki item.")

        # This probe is deliberately read-only. It must never call Paths.ensure(),
        # because that method can create/pin the main application storage anchor.
        # Provisioning creates only its selected workspace after operator consent.
        result = {
            "marker": "DVP_AI_CONTROL_PYTHON_OK",
            "python": sys.version.split()[0],
            "executable": sys.executable,
            "root": str(ROOT),
            "backend": str(BACKEND),
            "data": str(paths.data),
            "provisioning_db": str(store.db_path()),
            "provisioning_db_exists": store.db_path().is_file(),
            "manifest_items": len(items),
            "read_only": True,
            "api_started": False,
            "backend_venv_touched": False,
            "main_storage_anchor_modified": False,
        }
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    except Exception as exc:
        print(f"DVP_AI_CONTROL_PYTHON_FAILED: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc(file=sys.stdout)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
