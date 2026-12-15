"""Verify and repair the minimal Python runtime required by OpenCV/MobileNet.

This script deliberately probes imports in a fresh subprocess. It is safe to run
before importing the application services and can repair missing NumPy/OpenCV
packages in the selected virtual environment.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS = ROOT / "backend" / "requirements.txt"
PROBE_CODE = r'''import json, sys
try:
    import cv2, numpy
    print(json.dumps({"ok": True, "opencv": cv2.__version__, "numpy": numpy.__version__,
                      "opencv_dnn_onnx": bool(hasattr(cv2, "dnn") and hasattr(cv2.dnn, "readNetFromONNX"))}))
except Exception as exc:
    print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:900]}"}))
    raise SystemExit(1)'''


def _probe() -> tuple[bool, dict, str]:
    try:
        result = subprocess.run(
            [sys.executable, "-c", PROBE_CODE],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, {}, f"Probe Python terpisah gagal: {type(exc).__name__}: {exc}"

    payload: dict = {}
    for line in reversed((result.stdout or "").splitlines()):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict) and "ok" in candidate:
            payload = candidate
            break
    if result.returncode == 0 and payload.get("ok") and payload.get("opencv_dnn_onnx"):
        return True, payload, ""
    detail = str(payload.get("error") or result.stderr or result.stdout or "Import cv2/numpy gagal tanpa detail.")[-1200:]
    return False, payload, detail


def _ensure_pip() -> None:
    check = subprocess.run(
        [sys.executable, "-m", "pip", "--version"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if check.returncode == 0:
        return
    result = subprocess.run(
        [sys.executable, "-m", "ensurepip", "--upgrade"],
        capture_output=True, text=True, timeout=180, check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "ensurepip gagal")[-900:]
        raise RuntimeError(detail)


def _repair() -> None:
    _ensure_pip()
    if not REQUIREMENTS.is_file():
        raise RuntimeError(f"File requirements tidak ditemukan: {REQUIREMENTS}")
    print("[INFO] Memulihkan NumPy/OpenCV inti terlebih dahulu …", flush=True)
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
         "--retries", "5", "--timeout", "45", "--prefer-binary", "numpy>=1.26", "opencv-python>=4.10"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=1500, check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "pip gagal tanpa pesan")[-1800:]
        raise RuntimeError(detail)

    ok, _, detail = _probe()
    if not ok:
        # Recover a partially deleted/corrupted cv2 package whose metadata still
        # tells pip that the requirement is satisfied. This runs before backend.
        print("[WARN] Paket OpenCV masih gagal diimpor; mencoba memasang ulang wheel OpenCV resmi…", flush=True)
        repair = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--force-reinstall",
             "--no-cache-dir", "--no-deps", "--retries", "5", "--timeout", "45",
            "opencv-python>=4.10"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=1200, check=False,
        )
        if repair.returncode != 0:
            detail = (repair.stderr or repair.stdout or detail or "Pemasangan ulang OpenCV gagal")[-1800:]
            raise RuntimeError(detail)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repair", action="store_true", help="Perbaiki dependensi dari backend/requirements.txt jika import gagal.")
    args = parser.parse_args()

    ok, payload, detail = _probe()
    if not ok and args.repair:
        print("[WARN] Runtime visual belum siap (NumPy/OpenCV).", flush=True)
        try:
            _repair()
        except Exception as exc:  # noqa: BLE001 - CLI must report, not traceback
            print("[GAGAL] Perbaikan dependensi visual tidak berhasil.", flush=True)
            print(f"[DETAIL] {type(exc).__name__}: {str(exc)[:1800]}", flush=True)
            print("[TINDAKAN] Periksa koneksi internet/izin folder, lalu jalankan start.bat kembali.", flush=True)
            return 1
        ok, payload, detail = _probe()

    if not ok:
        print("[GAGAL] NumPy/OpenCV belum dapat diimpor oleh Python virtual environment aplikasi.")
        print(f"[DETAIL] {detail[:1800]}")
        print("[TINDAKAN] Jalankan start.bat agar dependensi backend diperbaiki, atau cek %DVP_PYTHON_ENV%.")
        return 1

    print(f"[OK] NumPy {payload.get('numpy')} · OpenCV {payload.get('opencv')}")
    print(f"[OK] OpenCV DNN ONNX: {'tersedia' if payload.get('opencv_dnn_onnx') else 'tidak tersedia'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
