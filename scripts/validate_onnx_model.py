"""Validate an ONNX file against the Drone Video Platform OpenCV YOLO parser.

This checks that OpenCV can load the graph and run one 640x640 inference, and
that the output resembles raw YOLO detection output. It does not certify accuracy.
"""
from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: validate_onnx_model.py <model.onnx>", file=sys.stderr)
        return 2
    path = Path(sys.argv[1])
    if not path.is_file() or path.suffix.lower() != ".onnx":
        print("ERROR: ONNX file tidak ditemukan.", file=sys.stderr)
        return 2
    try:
        net = cv2.dnn.readNetFromONNX(str(path))
        net.setInput(cv2.dnn.blobFromImage(np.zeros((640, 640, 3), dtype=np.uint8), 1 / 255.0,
                                            (640, 640), swapRB=True))
        raw = net.forward()
        output = np.squeeze(np.asarray(raw))
        if output.ndim != 2:
            raise ValueError(f"Output harus berupa matriks 2D setelah squeeze, diterima {output.shape}")
        if min(output.shape) > 256:
            raise ValueError(f"Tidak tampak dimensi kelas/fitur YOLO pada output {output.shape}")
        if max(output.shape) < 512:
            raise ValueError(f"Jumlah kandidat terlalu kecil untuk parser YOLO generik: {output.shape}")
        feature_count = min(output.shape)
        if feature_count <= 4:
            raise ValueError(f"Output tidak berisi koordinat + skor kelas: {output.shape}")
        print(f"OK: OpenCV dapat memuat dan menjalankan model. Output={tuple(output.shape)}; fitur={feature_count}.")
        print("CATATAN: hasil ini hanya memeriksa kompatibilitas parser awal; uji akurasi tetap diperlukan.")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: model tidak kompatibel dengan parser aplikasi: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
