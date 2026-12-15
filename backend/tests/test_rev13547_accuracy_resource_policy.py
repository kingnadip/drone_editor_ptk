from __future__ import annotations

import json
from pathlib import Path


def _cpu_snapshot(available_gb: float, *, cpu_percent: float = 35.0):
    from app.core.uaip import resources
    cpu = {
        "logical": 8,
        "physical": 4,
        "percent": cpu_percent,
        "identity": {"vendor": "GenuineIntel", "family": 6, "model": 158, "stepping": 9},
    }
    memory = {
        "total_bytes": int(15.8 * 1024**3),
        "available_bytes": int(available_gb * 1024**3),
    }
    gpu = {"available": False}
    return resources._classify_profile(cpu, memory, gpu, "nt")


def test_16gb_cpu_profile_uses_rtdetr_primary_and_yolox_fallback():
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "config/uaip/hardware_profiles.json").read_text(encoding="utf-8"))
    profile = manifest["profiles"]["cpu_only_16gb_8core"]
    # RT-DETRv4-S is the primary detector requested for production; YOLOX-S
    # remains available as a fallback rather than being removed or disabled.
    assert profile["models"]["production_detector"] == "libre_rtdetrv4_s_coco"
    assert profile["models"]["preferred_cpu_backend"] == "onnxruntime_cpu"
    assert profile["models"]["fallback_detectors"] == ["opencv_zoo_yolox_s"]
    assert profile["execution"]["max_loaded_neural_models"] == 1


def test_16gb_machine_with_2_394_gb_free_ram_can_admit_one_streaming_ai_job():
    from app.core.uaip import resources

    _profile, _label, policy = _cpu_snapshot(2.394, cpu_percent=35.0)
    rec = policy["recommendations"]
    assert rec["max_ai_jobs"] == 1
    assert rec["max_trimmer_concurrency"] == 1
    assert rec["max_cpu_workers"] == 1
    assert rec["max_active_neural_models"] == 1
    assert rec["trimmer_concurrency_reason"] == "conservative_single_worker"


def test_ai_admission_floor_is_consistent_and_blocks_below_two_gb(monkeypatch):
    from app.core.uaip import resources, admission

    _profile, _label, policy = _cpu_snapshot(1.95, cpu_percent=35.0)
    assert policy["recommendations"]["max_ai_jobs"] == 0
    snapshot = {
        "summary": {"available_ram_gb": 1.95, "cpu_load_percent": 35.0},
        "storage": {"free_bytes": 20 * 1024**3},
        "recommendations": policy["recommendations"],
    }
    monkeypatch.setattr(resources, "resource_snapshot", lambda **_kwargs: snapshot)
    assert admission.capacity_diagnostics(snapshot)["allowed"] is False

    _profile, _label, policy = _cpu_snapshot(2.394, cpu_percent=35.0)
    snapshot["summary"]["available_ram_gb"] = 2.394
    snapshot["recommendations"] = policy["recommendations"]
    assert admission.capacity_diagnostics(snapshot)["allowed"] is True
    assert admission.capacity_diagnostics(snapshot)["max_jobs"] == 1


def test_download_admission_allows_only_resource_governed_single_transfer_at_2_394_gb(monkeypatch):
    from app.core.uaip import resources
    from app.core.uaip import download_admission

    _profile, _label, policy = _cpu_snapshot(2.394, cpu_percent=35.0)
    snapshot = {
        "summary": {"available_ram_gb": 2.394, "cpu_load_percent": 35.0},
        "storage": {"free_bytes": 20 * 1024**3},
        "recommendations": {**policy["recommendations"], "max_concurrent_downloads": 1},
    }
    monkeypatch.setattr(download_admission, "resource_snapshot", lambda **_kwargs: snapshot)
    assert download_admission.capacity() == 1


def test_download_and_analysis_are_blocked_when_ram_drops_below_floor(monkeypatch):
    from app.core.uaip import resources, download_admission

    snapshot = {
        "summary": {"available_ram_gb": 1.75, "cpu_load_percent": 35.0},
        "storage": {"free_bytes": 20 * 1024**3},
        "recommendations": {"max_concurrent_downloads": 1, "max_ai_jobs": 0},
    }
    monkeypatch.setattr(download_admission, "resource_snapshot", lambda **_kwargs: snapshot)
    assert download_admission.capacity() == 0


def test_youtube_compound_video_download_priority_uses_best_registered_node(monkeypatch):
    from app.api import routes_sources
    from app.services import monitoring_dashboard, multipc

    seen = {}

    def fake_node_rank(*values, cfg=None):
        seen["values"] = values
        assert any("Pelabuhan Bakauheni" in str(value) for value in values)
        assert any("BBJ Muara Pilu" in str(value) for value in values)
        assert any("Wika" in str(value) for value in values)
        return 1  # P1 node wins over compound-title nonpriority nodes.

    monkeypatch.setattr(monitoring_dashboard, "priority_rank_for_values", fake_node_rank)
    monkeypatch.setattr(multipc, "priority_rank", lambda *values: 99)
    priority, trace = routes_sources._source_download_priority(
        {"date": "2026-12-04", "location": "Pel. Bakauheni"},
        {"title": "Pelabuhan Bakauheni, BBJ Muara Pilu, Pelabuhan SMA & Pelabuhan Wika"},
        {"name": "Drone Node Cluster"},
        "2026-12-05",
    )
    assert priority == 77
    assert trace["node_priority_rank"] == 1
    assert trace["node_priority_boost"] == 42
    assert "Pel. Bakauheni" in seen["values"]
