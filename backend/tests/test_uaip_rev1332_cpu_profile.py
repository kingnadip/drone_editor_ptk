from __future__ import annotations

from app.core.uaip import resources
from app.core.uaip import orchestrator as orchestrator_module
from app.core.uaip import provisioning


def _target_snapshot():
    profile, label, policy = resources._classify_profile(
        cpu={
            "logical": 8,
            "physical": 8,
            "percent": 79.3,
            "identity": {
                "vendor": "GenuineIntel",
                "identifier": "Intel64 Family 6 Model 158 Stepping 9, GenuineIntel",
                "family": 6,
                "model": 158,
                "stepping": 9,
            },
        },
        memory={"total_bytes": int(15.8 * 1024**3), "available_bytes": int(5.2 * 1024**3)},
        gpu={"available": False, "provider": None, "devices": [], "cuda": False},
        os_name="nt",
    )
    return profile, label, policy


def test_target_hardware_selects_cpu_only_16gb_eight_core_profile():
    profile, label, policy = _target_snapshot()
    rec = policy["recommendations"]
    state = policy["state"]
    assert profile == "cpu_only_16gb_8core"
    assert "CPU-only" in label
    assert rec["inference_batch_size"] == 1
    assert rec["cpu_inference_threads"] == 1  # busy CPU / low available RAM: single-thread inference
    assert rec["max_cpu_workers"] == 1
    assert rec["max_ai_jobs"] == 1
    assert rec["max_io_workers"] == 1
    assert rec["max_training_workers"] == 0
    assert rec["max_active_neural_models"] == 1
    assert rec["detector_sampling_fps"] == 1.0
    assert rec["frame_sampling_fps"] == 2.0
    assert rec["tile_size"] == 800
    assert rec["max_tiles_per_frame"] == 24
    assert rec["max_frame_cache_mb"] == 64
    assert rec["openvino_cpu_candidate"] is True
    assert state["cpu_busy"] is True
    assert state["training_allowed"] is False
    assert state["heavy_model_installation_allowed"] is False


def test_target_profile_limits_global_orchestrator_pools(monkeypatch):
    profile, label, policy = _target_snapshot()
    snapshot = {
        "hardware_profile": {"id": profile, "label": label, "cpu_only": True},
        "recommendations": policy["recommendations"],
        "resource_state": policy["state"],
        "summary": {"available_ram_gb": 5.2, "cpu_load_percent": 79.3},
        "gpu": {"available": False},
    }
    monkeypatch.setattr(resources, "resource_snapshot", lambda **kwargs: snapshot)
    assert orchestrator_module._pool_limit("cpu") == 1
    assert orchestrator_module._pool_limit("gpu") == 0
    assert orchestrator_module._pool_limit("io") == 1
    assert orchestrator_module._pool_limit("training") == 0
    assert orchestrator_module._pool_limit("render") == 1


def test_provisioning_resource_gate_defers_heavy_models_and_allows_core_cpu_assets(monkeypatch):
    profile, label, policy = _target_snapshot()
    snapshot = {
        "storage": {"free_bytes": 20 * 1024**3},
        "cpu": {"percent": 79.3, "identity": {"vendor": "GenuineIntel"}},
        "memory": {"available_bytes": int(5.2 * 1024**3)},
        "summary": {"available_ram_gb": 5.2, "cpu_load_percent": 79.3},
        "resource_state": policy["state"],
        "hardware_profile": {"id": profile, "label": label, "cpu_only": True},
        "recommendations": policy["recommendations"],
    }
    monkeypatch.setattr(resources, "resource_snapshot", lambda **kwargs: snapshot)
    allowed, reason, _ = provisioning._resource_gate({"min_ram_gb": 2.0, "max_cpu_percent_before_start": 90})
    assert allowed is True
    assert reason is None
    allowed, reason, _ = provisioning._resource_gate({"min_ram_gb": 7.0, "max_cpu_percent_before_start": 55})
    assert allowed is False
    assert "RAM tersedia" in reason
    allowed, reason, _ = provisioning._resource_gate({"min_ram_gb": 3.0, "max_cpu_percent_before_start": 55})
    assert allowed is False
    assert "CPU sedang sibuk" in reason


def test_hardware_profile_manifest_documents_cpu_first_limits():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "config/uaip/hardware_profiles.json").read_text(encoding="utf-8"))
    profile = manifest["profiles"]["cpu_only_16gb_8core"]
    assert profile["execution"]["inference_batch_size"] == 1
    assert profile["execution"]["concurrent_ai_jobs"] == 1
    assert profile["execution"]["concurrent_installers"] == 1
    assert profile["background"]["process_priority"] == "below_normal"
    assert profile["models"]["production_detector"] == "libre_rtdetrv4_s_coco"


def test_profile_matches_eight_logical_threads_when_physical_core_count_is_lower():
    cpu = {
        "logical": 8,
        "physical": 4,
        "percent": 25,
        "identity": {"vendor": "GenuineIntel", "family": 6, "model": 158, "stepping": 9},
    }
    memory = {"total_bytes": int(15.8 * 1024**3), "available_bytes": int(8.5 * 1024**3)}
    gpu = {"available": False}
    profile, label, _ = resources._classify_profile(cpu, memory, gpu, "nt")
    assert profile == "cpu_only_16gb_8core"
    assert "8 logical threads" in label


def test_transient_network_failures_use_backoff_but_permanent_failures_do_not():
    settings = {
        "automatic_transient_failure_retries": True,
        "transient_failure_retry_seconds": 1800,
        "transient_failure_retry_max_seconds": 28800,
    }
    network_row = {"attempt": 1, "error": "URLError: <urlopen error timed out>",
                   "result": {"retryable": True}}
    assert provisioning._transient_failure_retry_delay(network_row, settings) == 1800
    network_row["attempt"] = 3
    assert provisioning._transient_failure_retry_delay(network_row, settings) == 7200
    permanent_row = {"attempt": 1, "error": "RuntimeError: SHA-256 tidak cocok",
                     "result": {"retryable": True}}
    assert provisioning._transient_failure_retry_delay(permanent_row, settings) is None


def test_shared_sampling_policy_uses_target_hardware_limits(monkeypatch):
    import psutil
    from app.services.shared_ai.policy import resolve_sampling_policy

    class Memory:
        available = int(5.2 * 1024**3)

    monkeypatch.setattr(psutil, "virtual_memory", lambda: Memory())
    monkeypatch.setattr(psutil, "cpu_percent", lambda interval=None: 79.3)
    monkeypatch.setattr("os.cpu_count", lambda: 8)
    monkeypatch.setenv("DVP_CPU_PROFILE", "auto")
    policy = resolve_sampling_policy(
        900, requested_feature_fps=5.0, requested_feature_width=640,
        requested_detector_fps=3.0, hardware_mode="cpu",
    )
    assert policy["feature_fps"] == 2.0
    assert policy["detector_fps"] == 1.0
    assert policy["feature_width"] == 512
    assert policy["adaptive_throttling"] is False
