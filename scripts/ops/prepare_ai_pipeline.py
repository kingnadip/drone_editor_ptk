"""Prepare/check the production detector selected by the hardware profile."""
from __future__ import annotations
import argparse, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path: sys.path.insert(0, str(BACKEND))

def main() -> int:
    parser = argparse.ArgumentParser(description="RT-DETRv4-S primary / YOLOX-S fallback (free local ONNX runtime)")
    parser.add_argument("--strict", action="store_true", help="require OpenCV DNN support")
    args = parser.parse_args()
    print("=" * 68, flush=True)
    print("  DRONE VIDEO PLATFORM — PRODUCTION DETECTOR (OPEN SOURCE / NO LOGIN)", flush=True)
    try:
        import cv2
        if not hasattr(cv2, "dnn") or not hasattr(cv2.dnn, "readNetFromONNX"):
            raise RuntimeError("OpenCV cv2.dnn.readNetFromONNX tidak tersedia")
        print(f"[OK] OpenCV {cv2.__version__} · DNN ONNX CPU tersedia", flush=True)
    except Exception as exc:
        print(f"[ERROR] OpenCV belum siap: {type(exc).__name__}: {str(exc)[:220]}", flush=True)
        return 2
    try:
        from app.services.ai_service import detector_runtime_status, start_detector_bootstrap
        status = detector_runtime_status()
        policy = status.get("production_detector_policy") or {}
        selected = policy.get("selected")
        if status.get("ready") and selected:
            print(f"[OK] Detector sesuai profil: {status.get('model_name') or selected}", flush=True)
            print(f"[OK] Runtime: {status.get('active_runtime') or 'tervalidasi'} · SHA-256: {status.get('weights_sha256') or 'tidak tersedia'}", flush=True)
        elif status.get("ready"):
            print("[WARN] Runtime custom tersedia, tetapi detector utama profil belum siap.", flush=True)
        else:
            queued = start_detector_bootstrap(force=False)
            print("[INFO] Bootstrap detector dijadwalkan pada backend aktif; worker CLI ini tidak menahan proses instalasi.", flush=True)
            print(f"[INFO] Status: {queued.get('state')} · {queued.get('note') or queued.get('error') or 'retry otomatis aktif'}", flush=True)
            print("[INFO] RT-DETRv4-S menjadi detector utama profil CPU 16 GB; YOLOX-S tetap tersedia sebagai fallback otomatis bila checkpoint utama gagal.", flush=True)
    except Exception as exc:
        print(f"[WARN] Status detector belum dapat dibaca: {type(exc).__name__}: {str(exc)[:220]}", flush=True)
    print("[INFO] Profil CPU 16 GB memuat satu detector umum pada satu waktu. Model alternatif tidak dimuat bersamaan.", flush=True)
    print("[INFO] Forward self-test memvalidasi integritas/runtime, bukan presisi lapangan; evaluasi drone memerlukan ground-truth berlabel.", flush=True)
    print("[INFO] MobileNetV3/temporal Torch adalah evidence suite opsional, bukan detector produksi; provisioning ditunda saat RAM/CPU tidak memadai.", flush=True)
    print("[INFO] Checkpoint/dataset mengikuti lisensi masing-masing. Tidak diperlukan API key atau login.", flush=True)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
