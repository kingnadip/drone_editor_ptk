from types import SimpleNamespace


def _cpu_16gb_snapshot_values():
    return (
        {
            "logical": 8,
            "physical": 4,
            "percent": 22,
            "identity": {"vendor": "GenuineIntel", "family": 6, "model": 158, "stepping": 9},
        },
        {"total_bytes": int(15.8 * 1024**3), "available_bytes": int(8.0 * 1024**3)},
        {"available": False},
    )


def test_16gb_cpu_profile_uses_accuracy_first_rtdetr_primary_and_yolox_fallback():
    from app.core.uaip import resources

    cpu, memory, gpu = _cpu_16gb_snapshot_values()
    profile, _label, policy = resources._classify_profile(cpu, memory, gpu, "nt")
    assert profile == "cpu_only_16gb_8core"
    assert policy["recommendations"]["production_detector"] == "libre_rtdetrv4_s_coco"
    assert policy["recommendations"]["preferred_detection_runtime"] == "onnxruntime-cpu"
    assert policy["recommendations"]["detector_fallback_order"] == ["opencv_zoo_yolox_s"]


def test_compact_cpu_profile_inherits_accuracy_first_rtdetr_model_policy():
    from app.core.uaip.resources import _manifest_profile_models

    models = _manifest_profile_models("cpu_only_compact")
    assert models["production_detector"] == "libre_rtdetrv4_s_coco"
    assert models["preferred_cpu_backend"] == "onnxruntime_cpu"


def test_explicit_detector_override_is_limited_to_validated_models(monkeypatch):
    from app.core.uaip import resources

    cpu, memory, gpu = _cpu_16gb_snapshot_values()
    monkeypatch.setenv("DVP_PRODUCTION_DETECTOR", "libre_rtdetrv4_s_coco")
    _profile, _label, policy = resources._classify_profile(cpu, memory, gpu, "nt")
    assert policy["recommendations"]["production_detector"] == "libre_rtdetrv4_s_coco"
    monkeypatch.setenv("DVP_PRODUCTION_DETECTOR", "unverified_custom_model")
    _profile, _label, policy = resources._classify_profile(cpu, memory, gpu, "nt")
    assert policy["recommendations"]["production_detector"] == "libre_rtdetrv4_s_coco"


def test_loader_uses_rtdetrv4_when_hardware_profile_selects_it(monkeypatch):
    from app.services import ai_service
    from app.database import db

    chosen = SimpleNamespace(available=True, name="RT-DETRv4-S accuracy-first primary")
    monkeypatch.setattr(ai_service, "_preferred_production_detector_id", lambda: "libre_rtdetrv4_s_coco")
    monkeypatch.setattr(ai_service, "load_primary_detector", lambda **_kwargs: ai_service.Detector())
    monkeypatch.setattr(ai_service, "load_rtdetrv4_detector", lambda: chosen)
    monkeypatch.setattr(ai_service, "load_yolox_s_detector", lambda: (_ for _ in ()).throw(AssertionError("must not load fallback while primary is ready")))
    monkeypatch.setattr(db, "query", lambda *_args, **_kwargs: [])

    result = ai_service.load_ensemble_detector()
    assert result is chosen
    assert result.production_detector_id == "libre_rtdetrv4_s_coco"
    assert result.production_selection_reason == "selected_by_hardware_profile"


def test_loader_uses_yolox_as_fallback_when_profile_rtdetr_is_unavailable(monkeypatch):
    from app.services import ai_service
    from app.database import db

    chosen = SimpleNamespace(available=True, name="RT-DETRv4 fallback")
    monkeypatch.setattr(ai_service, "_preferred_production_detector_id", lambda: "libre_rtdetrv4_s_coco")
    monkeypatch.setattr(ai_service, "load_primary_detector", lambda **_kwargs: ai_service.Detector())
    monkeypatch.setattr(ai_service, "load_rtdetrv4_detector", lambda: None)
    monkeypatch.setattr(ai_service, "load_yolox_s_detector", lambda: chosen)
    monkeypatch.setattr(db, "query", lambda *_args, **_kwargs: [])

    result = ai_service.load_ensemble_detector()
    assert result is chosen
    assert result.production_detector_id == "opencv_zoo_yolox_s"
    assert result.production_selection_reason == "fallback_after_profile_detector_unavailable"


def test_runtime_status_reports_actual_profile_selected_detector(monkeypatch, tmp_path):
    from app.services import ai_service
    from app.database import db

    rtdetr_path = tmp_path / "rtdetr.onnx"
    rtdetr_path.write_bytes(b"verified fixture")
    monkeypatch.setattr(ai_service, "_preferred_production_detector_id", lambda: "libre_rtdetrv4_s_coco")
    monkeypatch.setattr(ai_service, "_RTDETRV4_STATE", {
        "ready": True, "state": "ready", "model_path": str(rtdetr_path),
        "weights_sha256": "d" * 64, "runtime": "onnxruntime-cpu",
    })
    monkeypatch.setattr(ai_service, "_YOLOX_S_STATE", {
        "ready": True, "state": "ready", "model_path": str(tmp_path / "yolox.onnx"),
        "weights_sha256": "c" * 64, "runtime": "opencv-dnn-cpu",
    })
    monkeypatch.setattr(ai_service, "_DETECTOR_BOOTSTRAP_STATE", {"state": "ready", "ready": True})
    monkeypatch.setattr(ai_service, "_DETECTOR_RUNTIME_STATUS_CACHE", None)
    monkeypatch.setattr(ai_service, "_DETECTOR_RUNTIME_STATUS_CACHE_AT", 0)
    monkeypatch.setattr(ai_service, "_nanodet_diagnostic_enabled", lambda: False)
    monkeypatch.setattr(db, "query", lambda *_args, **_kwargs: [])

    status = ai_service.detector_runtime_status()
    assert status["model_path"] == str(rtdetr_path)
    assert status["active_model"] == "rtdetrv4-s-coco"
    assert status["production_detector_policy"]["preferred"] == "libre_rtdetrv4_s_coco"
    assert status["production_detector_policy"]["selected"] == "libre_rtdetrv4_s_coco"
