"""Install/validate the optional pretrained visual stack using the short CPU wheel target."""
from __future__ import annotations
import sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path: sys.path.insert(0, str(BACKEND))

def main() -> int:
    try:
        import cv2, numpy
    except ImportError as exc:
        print(f"[ERROR] Runtime inti belum sehat: {exc}. Jalankan start.bat.", flush=True)
        return 2
    from app.services import pretrained_visual_suite
    queued = pretrained_visual_suite.start_auto_install()
    print("[INFO]", queued.get("message", queued.get("state")), flush=True)
    deadline = time.time() + 1800
    while time.time() < deadline:
        status = pretrained_visual_suite.suite_status()
        state = status.get("state")
        print(f"[AI] {state}: {status.get('message')}", flush=True)
        if state == "installed":
            print(f"[OK] MobileNetV3 siap · Torch {status.get('torch_version')} · TorchVision {status.get('torchvision_version')} · CPU", flush=True)
            return 0
        if state == "failed_fallback_active":
            print("[WARN] Fallback OpenCV/NanoDet tetap tersedia: " + str(status.get("backbone_error")), flush=True)
            return 2
        time.sleep(5)
    print("[WARN] Batas 30 menit tercapai; aplikasi utama tetap dapat berjalan dengan OpenCV/NanoDet.", flush=True)
    return 2

if __name__ == "__main__": raise SystemExit(main())
