"""Check the OpenCV DNN + NanoDet baseline without installing dependencies."""
from __future__ import annotations
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path: sys.path.insert(0, str(BACKEND))
def main() -> int:
    print("=" * 66); print("  PEMERIKSAAN AI LOKAL — REV60"); print("=" * 66)
    try:
        import cv2
        ok = hasattr(cv2, "dnn") and hasattr(cv2.dnn, "readNetFromONNX")
        print(f"[{'OK' if ok else 'GAGAL'}] OpenCV {cv2.__version__} · DNN ONNX CPU {'tersedia' if ok else 'tidak tersedia'}")
    except Exception as exc:
        print(f"[GAGAL] OpenCV tidak dapat dimuat: {type(exc).__name__}: {str(exc)[:180]}"); return 1
    try:
        from app.services.ai_service import detector_runtime_status
        status = detector_runtime_status()
        if status.get("ready"):
            print("[OK] NanoDet-Plus COCO tersedia · Apache-2.0 · cache SHA-256 dan forward-test valid")
        else:
            print(f"[INFO] NanoDet menunggu: {status.get('error') or status.get('note') or status.get('state')}")
            print("       Backend mengulang unduhan otomatis; internet hanya diperlukan untuk unduhan pertama.")
        print("[INFO] Bobot 3,800,954 byte · tanpa login/API key/PyTorch/ONNX Runtime wajib.")
        print("[INFO] COCO umum, bukan model khusus drone atau pengenal lokasi.")
    except Exception as exc: print(f"[WARN] Status NanoDet tidak dapat dibaca: {type(exc).__name__}: {str(exc)[:180]}")
    try:
        from app.services import pretrained_visual_suite, video_temporal_suite
        visual = pretrained_visual_suite.suite_status()
        temporal = video_temporal_suite.status()
        print(f"[INFO] MobileNetV3: {visual.get('state')} · Torch {visual.get('torch_version') or 'belum siap'}")
        print(f"[INFO] S3D temporal: {temporal.get('state')} · {temporal.get('model_id') or 'menunggu'}")
    except Exception as exc:
        print(f"[WARN] Status model pretrained belum dapat dibaca: {type(exc).__name__}: {str(exc)[:180]}")
    print("[INFO] Runtime Torch optional memakai CPU wheels di folder LocalAppData berjalur pendek; CUDA tidak dipaksakan.")
    print("[INFO] Dataset geospasial/aerial khusus tidak dipasang; pipeline produksi memakai detektor video lokal yang tervalidasi.")
    print("=" * 66); return 0
if __name__ == "__main__": raise SystemExit(main())
