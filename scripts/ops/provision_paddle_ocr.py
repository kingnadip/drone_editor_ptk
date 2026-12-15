from __future__ import annotations

import hashlib
import inspect
import json
import os
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = Path(os.environ.get("DVP_DATA_DIR") or os.environ.get("ADT_DATA_DIR") or ROOT / "data")


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def main() -> None:
    from paddleocr import PaddleOCR

    signature = inspect.signature(PaddleOCR)
    kwargs = {"lang": "en"}
    if "device" in signature.parameters:
        kwargs["device"] = "cpu"
    if "use_textline_orientation" in signature.parameters:
        kwargs["use_textline_orientation"] = False
    elif "use_angle_cls" in signature.parameters:
        kwargs["use_angle_cls"] = False
    if "show_log" in signature.parameters:
        kwargs["show_log"] = False

    # Construction triggers download of the default public English detection and
    # recognition checkpoints. The cache is redirected by the parent process to
    # a durable DVP_HOME/ai path so restarts reuse these files.
    engine = PaddleOCR(**kwargs)
    image = Image.new("RGB", (640, 160), "white")
    draw = ImageDraw.Draw(image)
    draw.text((28, 48), "UAIP LOCAL OCR 133", fill="black")
    array = np.asarray(image)
    if hasattr(engine, "predict"):
        result = engine.predict(array)
        api = "predict"
    else:
        result = engine.ocr(array, cls=False)
        api = "ocr"
    # Evaluate the call path itself; text recognition quality is dataset-dependent
    # and is not asserted from a synthetic image.
    if result is None:
        raise RuntimeError("PaddleOCR returned None during the model forward self-test")

    cache_candidates = [
        Path(os.environ.get("PADDLE_PDX_CACHE_HOME", "")),
        Path(os.environ.get("PADDLEOCR_HOME", "")),
        Path.home() / ".paddlex",
        Path.home() / ".paddleocr",
    ]
    model_files: list[dict[str, object]] = []
    seen: set[str] = set()
    for root in cache_candidates:
        if not str(root) or not root.exists():
            continue
        for path in root.rglob("*"):
            try:
                if path.is_file() and path.stat().st_size >= 1024 * 1024 and path.suffix.lower() in {".pdiparams", ".pdparams", ".onnx", ".pdmodel", ".safetensors", ".pth"}:
                    resolved = str(path.resolve())
                    if resolved not in seen:
                        seen.add(resolved)
                        model_files.append({"path": resolved, "size_bytes": path.stat().st_size, "sha256": digest(path)})
            except OSError:
                continue
    if not model_files:
        raise RuntimeError("OCR forward self-test passed but pretrained checkpoint files were not found in the persistent cache")

    payload = {
        "model_id": "paddleocr_english", "language": "en", "api": api,
        "self_test": "passed", "forward_call": True, "synthetic_text_quality_asserted": False,
        "pretrained_files": model_files, "model_manifest_sha256": hashlib.sha256(
            json.dumps(model_files, sort_keys=True).encode("utf-8")).hexdigest(),
        "validated_at": time.time(), "local_only_inference": True,
        "license_note": "Verify exact PaddleOCR model assets and upstream terms before distribution; local use is not a license grant.",
    }
    out = DATA_ROOT / "models" / "paddleocr" / "english" / "ready.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, out)
    print("UAIP_JSON:" + json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    main()
