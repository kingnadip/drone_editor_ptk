from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = Path(os.environ.get("DVP_DATA_DIR") or os.environ.get("ADT_DATA_DIR") or ROOT / "data")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> None:
    import numpy as np
    import torch
    import ultralytics
    from ultralytics import YOLO

    target = DATA_ROOT / "models" / "yolo11" / "yolo11n.pt"
    target.parent.mkdir(parents=True, exist_ok=True)
    # Ultralytics downloads the official public release asset to this exact path
    # when it is absent. No Hub token, cookies, account, or API key are supplied.
    model = YOLO(str(target))
    image = np.zeros((320, 320, 3), dtype=np.uint8)
    outputs = model.predict(source=image, imgsz=320, device="cpu", verbose=False, save=False)
    if not outputs or outputs[0].boxes is None:
        raise RuntimeError("YOLO11 inference self-test did not return a boxes container")
    boxes = outputs[0].boxes
    if boxes.xyxy.ndim != 2 or boxes.xyxy.shape[-1] != 4:
        raise RuntimeError("YOLO11 returned an invalid bounding-box tensor")
    if not bool(torch.isfinite(boxes.xyxy).all()):
        raise RuntimeError("YOLO11 returned non-finite coordinates")

    payload = {
        "model_id": "yolo11",
        "architecture": "YOLO11n",
        "weights_path": str(target),
        "weights_size_bytes": target.stat().st_size,
        "weights_sha256": sha256(target),
        "ultralytics_version": ultralytics.__version__,
        "torch_version": torch.__version__,
        "self_test": "passed",
        "test_input": "synthetic_320x320_cpu",
        "output_boxes_shape": list(boxes.xyxy.shape),
        "code_license": "AGPL-3.0",
        "checkpoint_license": "AGPL-3.0 official YOLO11 asset",
        "license_profile": "agpl_compatible",
        "anonymous_download": True,
        "validated_at": time.time(),
    }
    ready = target.parent / "ready.json"
    temp = ready.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, ready)
    print("UAIP_JSON:" + json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    main()
