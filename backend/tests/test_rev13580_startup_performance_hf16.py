from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace


def test_hf17_uses_standalone_non_agpl_worker_profile():
    root = Path(__file__).resolve().parents[2]
    config = json.loads((root / "config/uaip/provisioning.json").read_text(encoding="utf-8"))
    assert config["automatic_provisioning"] is True
    assert config["execution_mode"] == "standalone_worker"
    assert config["auto_start_profile"] == "all_safe"
    assert config["allow_agpl_models"] is True  # available only through explicit operator acknowledgement


def test_standalone_mode_does_not_create_api_owned_provisioning_dag(monkeypatch):
    from app.core.uaip import provisioning

    monkeypatch.setattr(provisioning, "config", lambda: {"execution_mode": "standalone_worker", "automatic_provisioning": True})
    assert provisioning.ensure_provisioning_job(object(), retry_failed=True) is None


def test_standalone_worker_launcher_is_detached_and_uses_control_python(monkeypatch, tmp_path):
    from app.core import config as app_config
    from app.core.uaip import provisioning

    worker = tmp_path / "scripts" / "ops" / "ai_provision_worker.py"
    worker.parent.mkdir(parents=True)
    worker.write_text("# worker", encoding="utf-8")
    logs = tmp_path / "logs"
    monkeypatch.setattr(provisioning, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(app_config, "paths", SimpleNamespace(logs=logs))
    monkeypatch.setenv("DVP_CONTROL_PYTHON", "/control/python.exe")
    captured = {}

    class FakeProcess:
        pid = 4242

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return FakeProcess()

    monkeypatch.setattr(provisioning.subprocess, "Popen", fake_popen)
    result = provisioning.launch_standalone_worker()
    assert result["state"] == "requested"
    assert result["pid"] == 4242
    assert captured["command"][0] == "/control/python.exe"
    assert captured["command"][1] == str(worker)
    assert captured["kwargs"]["stdin"] is not None


def test_fast_models_route_does_not_load_detector_or_run_runtime_self_test(monkeypatch, tmp_path):
    from app.api import routes_core

    monkeypatch.setattr(routes_core.db, "query", lambda *_a, **_k: [])
    monkeypatch.setattr(routes_core.db, "scalar", lambda *_a, **_k: 0)
    monkeypatch.setattr(routes_core, "paths", SimpleNamespace(models=tmp_path, dataset=tmp_path))
    from app.services import ai_service, pretrained_visual_suite, video_temporal_suite
    monkeypatch.setattr(ai_service, "detector_health_snapshot", lambda: {
        "ready": True, "model_name": "RT-DETRv4-S COCO", "active_runtime": "onnxruntime-cpu",
        "production_detector_policy": {"selected": "libre_rtdetrv4_s_coco"},
        "rtdetrv4_s": {"ready": True}, "yolox_s": {"ready": True},
    })
    monkeypatch.setattr(ai_service, "detector_runtime_status", lambda: (_ for _ in ()).throw(AssertionError("heavy runtime test called")))
    monkeypatch.setattr(pretrained_visual_suite, "suite_status", lambda **_k: {"state": "runtime_probe_pending", "model_available": False})
    monkeypatch.setattr(video_temporal_suite, "status", lambda **_k: {"state": "runtime_probe_pending", "available": False})
    monkeypatch.setattr("app.services.ai_connectors.connector_status", lambda **_k: {"ollama": {"available": False}})

    result = routes_core.models()
    assert result["active_detector"]["available"] is True
    assert result["model_suite"]["pretrained_visual"]["state"] == "runtime_probe_pending"


def test_quick_connector_status_does_not_repair_config(monkeypatch):
    from app.services import ai_connectors

    monkeypatch.setattr(ai_connectors, "get_config", lambda: {"mode": "auto", "ollama_enabled": False,
                                                               "ollama_base_url": "http://127.0.0.1:11434", "ollama_model": "moondream:latest"})
    monkeypatch.setattr(ai_connectors, "ollama_status", lambda *_a, **_k: {"available": False, "vision_models": []})
    monkeypatch.setattr(ai_connectors, "repair_ollama_config", lambda **_k: (_ for _ in ()).throw(AssertionError("GET must not mutate config")))
    monkeypatch.setattr(ai_connectors, "paths", SimpleNamespace(models=Path("/tmp")))
    monkeypatch.setattr(ai_connectors, "_QUICK_STATUS_CACHE", None)
    result = ai_connectors.connector_status(quick=True)
    assert result["probe_mode"] == "quick"


def test_quick_torch_status_returns_without_waiting_for_subprocess(monkeypatch):
    from app.services import pretrained_visual_suite

    monkeypatch.setattr(pretrained_visual_suite, "_RUNTIME_DIAGNOSTICS_CACHE", None)
    scheduled = []
    monkeypatch.setattr(pretrained_visual_suite, "_schedule_runtime_diagnostics", lambda: scheduled.append(True))
    result = pretrained_visual_suite.runtime_diagnostics_snapshot(quick=True)
    assert result["probe_pending"] is True
    assert scheduled == [True]


def test_worker_retry_policy_keeps_resource_gate_and_skips_permanent_license_blocks():
    from scripts.ops import ai_provision_worker

    class FakeProvisioning:
        def config(self):
            return {"deferred_resource_retry_seconds": 300}
        def _resource_retry_delay(self, _row):
            return 75
        def _transient_failure_retry_delay(self, _row, _settings):
            return None

    status = {"items": [
        {"item_id": "torch_mobile_s3d", "state": "pending"},
        {"item_id": "ollama_moondream_vision", "state": "deferred_resource"},
        {"item_id": "yolo11n_agpl", "state": "blocked_license"},
        {"item_id": "ready_model", "state": "ready"},
    ]}
    delay, retryable = ai_provision_worker._retry_delay(FakeProvisioning(), status,
                                                        {"torch_mobile_s3d", "ollama_moondream_vision", "yolo11n_agpl", "ready_model"})
    assert delay == 60
    assert retryable == ["ollama_moondream_vision", "torch_mobile_s3d"]


def test_frontend_and_ai_worker_start_before_backend_runtime_repair():
    root = Path(__file__).resolve().parents[2]
    source = (root / "scripts/ops/startup.py").read_text(encoding="utf-8")
    portable = source.index("if portable_mode and not data_ready")
    frontend = source.index("start_frontend_repair_in_background(launcher)", portable)
    worker = source.index("start_ai_provisioning_worker(launcher)", frontend)
    runtime = source.index("python = create_or_repair_venv(launcher, env)", worker)
    assert portable < frontend < worker < runtime


def test_navigation_pages_use_partial_refresh_and_bounded_timeouts():
    root = Path(__file__).resolve().parents[2]
    uaip = (root / "frontend/src/trimmer/pages/UAIPControlPlane.jsx").read_text(encoding="utf-8")
    multipc = (root / "frontend/src/trimmer/pages/MultiPcOperations.jsx").read_text(encoding="utf-8")
    models = (root / "frontend/src/trimmer/pages/Models.jsx").read_text(encoding="utf-8")
    app = (root / "frontend/src/trimmer/App.jsx").read_text(encoding="utf-8")
    assert "timeoutMs = 8000" in uaip and "AbortSignal.timeout(timeoutMs)" in uaip
    assert "Promise.allSettled" in uaip and "30000" in uaip
    assert "timeoutMs = body === undefined ? 8000 : 120000" in multipc
    assert "AbortSignal.timeout(timeoutMs)" in multipc
    assert "Promise.allSettled" in multipc
    assert "activeAISection === \"ai-references\"" in models
    assert "requestIdleCallback" in app


def test_fingerprinted_frontend_assets_are_immutable_cached():
    root = Path(__file__).resolve().parents[2]
    source = (root / "backend/app/main.py").read_text(encoding="utf-8")
    assert "max-age=31536000, immutable" in source
    assert "class CacheableFrontendStaticFiles" in source
