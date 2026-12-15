"""Isolated PyTorch/TorchVision probe for Drone Video Platform.

Run this as a fresh Python process. PyTorch deliberately cannot be re-imported
in a process after an unsuccessful initialization, so installation and runtime
checks must never share the long-lived FastAPI process with a failed import.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path

# Optional CPU wheels are stored outside the long project path on Windows.
_torch_site = os.environ.get("DVP_TORCH_SITE")
if _torch_site and Path(_torch_site).is_dir():
    sys.path.insert(0, _torch_site)


def probe(self_test: bool = False, cached_pretrained: bool = False, prepare_pretrained: bool = False) -> dict:
    result: dict = {
        "ok": False,
        "torch_version": None,
        "torchvision_version": None,
        "cuda_available": False,
        "cuda_version": None,
        "device": None,
        "weight_cache_present": False,
        "cuda_device_name": None,
        "cuda_memory_free_bytes": None,
        "cuda_memory_total_bytes": None,
        "self_test": "not_requested",
        "error": None,
    }
    try:
        import torch
        import torchvision
        from torchvision.models import MobileNet_V3_Small_Weights, mobilenet_v3_small

        result["torch_version"] = str(torch.__version__)
        result["torchvision_version"] = str(torchvision.__version__)
        result["cuda_available"] = bool(torch.cuda.is_available())
        result["cuda_version"] = getattr(torch.version, "cuda", None)
        if result["cuda_available"]:
            try:
                result["cuda_device_name"] = str(torch.cuda.get_device_name(0))
                free_bytes, total_bytes = torch.cuda.mem_get_info(0)
                result["cuda_memory_free_bytes"] = int(free_bytes)
                result["cuda_memory_total_bytes"] = int(total_bytes)
            except Exception as cuda_probe_exc:
                result["cuda_probe_warning"] = f"{type(cuda_probe_exc).__name__}: {str(cuda_probe_exc)[:300]}"
        cache = Path(torch.hub.get_dir()) / "checkpoints"
        result["weight_cache_present"] = any(cache.glob("mobilenet_v3_small-*.pth"))
        result["ok"] = True
        if self_test or cached_pretrained or prepare_pretrained:
            torch.set_num_threads(max(1, min(4, (os.cpu_count() or 4) // 2)))
            # Runtime self-test must not download ImageNet weights. The application
            # worker fetches the pretrained checkpoint separately after the wheel
            # installation has passed this isolated CPU tensor test.
            model = mobilenet_v3_small(weights=None).eval()
            if cached_pretrained or prepare_pretrained:
                import hashlib
                weights = MobileNet_V3_Small_Weights.DEFAULT
                filename = weights.url.rsplit("/", 1)[-1]
                cache.mkdir(parents=True, exist_ok=True)
                path = cache / filename
                expected = filename.rsplit("-", 1)[-1].split(".")[0]
                if prepare_pretrained and not path.is_file():
                    torch.hub.load_state_dict_from_url(
                        weights.url, model_dir=str(cache), map_location="cpu",
                        progress=True, check_hash=True, file_name=filename,
                    )
                if not path.is_file() or not hashlib.sha256(path.read_bytes()).hexdigest().startswith(expected):
                    raise RuntimeError("Official MobileNet checkpoint absent or SHA-256 prefix mismatch")
                model.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
            devices = [torch.device("cuda"), torch.device("cpu")] if result["cuda_available"] else [torch.device("cpu")]
            last_error = None
            for device in devices:
                try:
                    model.to(device)
                    sample = torch.zeros((1, 3, 224, 224), dtype=torch.float32, device=device)
                    with torch.inference_mode():
                        feature_map = model.features(sample)
                        pooled = model.avgpool(feature_map).flatten(1)
                        logits = model.classifier(pooled)
                    if pooled.ndim != 2 or pooled.shape[-1] < 128 or logits.ndim != 2 or logits.shape[-1] < 900:
                        raise RuntimeError("Bentuk tensor MobileNetV3 tidak sesuai.")
                    if not bool(torch.isfinite(pooled).all()) or not bool(torch.isfinite(logits).all()):
                        raise RuntimeError("Self-test menghasilkan NaN/Inf.")
                    result["device"] = str(device)
                    result["self_test"] = "passed"
                    result["weight_cache_present"] = any(cache.glob("mobilenet_v3_small-*.pth"))
                    break
                except Exception as exc:  # CUDA error falls back to CPU in the same fresh worker.
                    last_error = f"{type(exc).__name__}: {exc}"
                    if device.type == "cuda":
                        try:
                            torch.cuda.empty_cache()
                        except Exception:
                            pass
                        continue
                    raise
            else:
                raise RuntimeError(last_error or "Self-test GPU/CPU gagal.")
    except Exception as exc:  # report only; this worker exits after one failed import
        result["ok"] = False
        result["error"] = f"{type(exc).__name__}: {str(exc)[:1000]}"
        if os.environ.get("DVP_TORCH_PROBE_TRACEBACK") == "1":
            result["traceback"] = traceback.format_exc()[-5000:]
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true", help="Download official weights if missing and run CPU/CUDA self-test")
    parser.add_argument("--cached-pretrained", action="store_true", help="Validate cached official weights without network")
    parser.add_argument("--prepare-pretrained", action="store_true", help="Download official hashed MobileNet weights and run a forward test")
    args = parser.parse_args()
    result = probe(self_test=args.self_test, cached_pretrained=args.cached_pretrained,
                   prepare_pretrained=args.prepare_pretrained)
    print(json.dumps(result, ensure_ascii=False))
    required_test = args.self_test or args.cached_pretrained or args.prepare_pretrained
    return 0 if result["ok"] and (not required_test or result["self_test"] == "passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
