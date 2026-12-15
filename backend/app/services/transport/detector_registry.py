"""Single approved detector entry point for the visual transport pipeline."""
from __future__ import annotations


def runtime_status() -> dict:
    from .. import ai_service
    return ai_service.detector_runtime_status()


def bootstrap_primary(*, force: bool = False) -> dict:
    from .. import ai_service
    return ai_service.start_detector_bootstrap(force=force)


def bootstrap_yolox_evaluation(*, force: bool = False) -> dict:
    from .. import ai_service
    return ai_service.start_yolox_evaluation_bootstrap(force=force)


def load_shared_detector(*, use_cuda: bool = False, video_path: str | None = None,
                         template_code: str = "", wait_timeout: float = 1800.0):
    """Load the profile-selected shared detector: RT-DETRv4-S primary on CPU 16 GB, YOLOX-S fallback; NanoDet is diagnostic-only."""
    from .. import ai_service
    return ai_service.load_traffic_detector(
        use_cuda, video_path=video_path, template_code=template_code, wait_timeout=wait_timeout)
