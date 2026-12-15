from __future__ import annotations

import copy
import json
import pytest
from pathlib import Path


def test_master_is_exactly_92_and_priority_change_persists_and_ranks_compound_video(monkeypatch):
    from app.services import monitoring_dashboard as md

    base = md.config()
    assert len(base["nodes"]) == 92
    assert len({md.key(name) for name in base["nodes"]}) == 92
    saved = {}
    def read_config():
        return copy.deepcopy(saved if saved else base)
    def save(cfg, **kwargs):
        saved.clear()
        saved.update(copy.deepcopy(cfg))
    monkeypatch.setattr(md, "config", read_config)
    monkeypatch.setattr(md, "_save_node_config", save)
    result = md.set_node_priority("Pel. Bakauheni", True)
    assert saved["priority"] == ["Pel. Bakauheni"]
    assert any(row["name"] == "Pel. Bakauheni" and row["priority"] for row in result["nodes"])
    compound = "29.03_16.20_Pelabuhan Bakauheni, Bbj Muara Pilu, Pelabuhan Sma&pelabuhan Wika_Ramai.mp4"
    matched = md.registered_nodes_for_values(compound, cfg=saved)
    assert matched == ["Pel. Bakauheni", "Pel. BBJ Muarapilu", "Pel. Wika Beton & Pel. SMA"]
    assert md.priority_rank_for_values(compound, cfg=saved) == 1


def test_compound_source_resolves_all_three_nodes_and_only_prioritized_node_gets_rank_one():
    from app.services import monitoring_dashboard as md
    cfg = md.config()
    cfg["priority"] = ["Pel. Bakauheni"]
    compound = "29.03_16.20_Pelabuhan Bakauheni, Bbj Muara Pilu, Pelabuhan Sma&pelabuhan Wika_Ramai.mp4"
    assert md.registered_nodes_for_values(compound, cfg=cfg) == [
        "Pel. Bakauheni", "Pel. BBJ Muarapilu", "Pel. Wika Beton & Pel. SMA"]
    assert md.priority_rank_for_values(compound, cfg=cfg) == 1


def test_adjacent_same_angle_fragments_are_deduplicated_even_if_point_code_differs():
    from app.services.selection_service import is_duplicate
    left = {"video_id": 77, "start": 23.0, "end": 84.0, "point_code": "1",
            "direction": "outbound", "features": {"hist": [1.0, 0.0]}}
    right = {"video_id": 77, "start": 85.0, "end": 120.0, "point_code": "2",
             "direction": "outbound", "features": {"hist": [0.997, 0.077]}}
    different_angle = {**right, "features": {"hist": [0.0, 1.0]}}
    assert is_duplicate(left, right) is True
    assert is_duplicate(left, different_angle) is False


def test_dual_resolution_audit_keeps_detail_for_quality_and_small_view_for_motion():
    import numpy as np
    from app.services.ai_service import _quality_audit_views
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    quality, motion = _quality_audit_views(frame, quality_width=720, motion_width=384)
    assert quality.shape == (405, 720)
    assert motion.shape == (216, 384)


def test_detector_only_area_evidence_never_confirms_a_template_point():
    from app.services.scene_relevance import combine_target_evidence
    detector = {"score": 0.92, "target_coverage": 0.04}
    fit = combine_target_evidence(detector, None, {"green_fraction": 0.05, "blue_fraction": 0.04})
    assert fit["state"] == "needs_operator_review"
    assert fit["area_confirmation"] is False


def test_prioritized_node_endpoint_and_ui_expose_scheduler_capacity_result():
    root = Path(__file__).resolve().parents[2]
    api = (root / "backend/app/api/routes_multipc.py").read_text(encoding="utf-8")
    ui = (root / "frontend/src/trimmer/pages/MultiPcOperations.jsx").read_text(encoding="utf-8")
    assert "scheduler_effect" in api and "capacity_reason" in api
    assert "kandidat prioritas pada halaman antrean" in ui and "slot efektif" in ui
    assert "cluster_registry_sync" in api


def test_windows_bootstrap_uses_safe_logger_and_system_recovery_can_reopen_dashboard():
    root = Path(__file__).resolve().parents[2]
    scripts = root / "scripts/ops"
    browser = (scripts / "browser_launch.ps1").read_text(encoding="utf-8")
    managed = (scripts / "run_managed.ps1").read_text(encoding="utf-8")
    assert "Add-Content" not in browser
    assert "Write-DvpSafeLog" in browser
    assert "system_resume" in browser and "session_unlock" in browser
    assert "manualDashboardClose" in managed and "manualCloseMarker" in managed
    assert "Win32_ProcessStopTrace" in managed and "exit_status" in managed and "$chromeCount -eq 0" in managed
    assert "Dedicated Chrome exited cleanly (status 0)" in managed
    assert "Dedicated Chrome exited abnormally" in managed
    assert "DVP tab closed while managed Chrome is still running" in managed
    assert "LastBootUpTime" in managed, "stale manual tab-close state must not survive a Windows reboot"
    assert "browserLaunchRequestedAt" in managed, "browser request acceptance needs a render-start grace monitor"
    assert "Get-DvpManagedChromeMainProcessIds" in (scripts / "browser_launch.ps1").read_text(encoding="utf-8")
    assert "ProcessStopTrace" in managed and "DvpManagedChromeBrowserPids" in managed
    status = (scripts / "status_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "Dashboard manual-close latch" in status and "managed-chrome-exit-*.json" in status


def test_cluster_lease_reserves_every_node_in_compound_source(tmp_path):
    from app.services import analysis_slot_leases
    from app.core.uaip.admission import AdmissionDeferred
    cfg = {"mode": "folder", "folder": str(tmp_path), "epoch": "e1",
           "manifest": {"cluster_id": "compound-lease-test"},
           "self": {"id": "pc-a", "name": "PC A"}}
    with analysis_slot_leases.acquire(node_key=("bakauheni", "bbj-muarapilu", "wika-sma"),
                                      job_id=1, video_id=101, cfg=cfg) as lease:
        assert lease.valid
        rows = analysis_slot_leases.status(cfg)["slots"]
        active = next(row for row in rows if row["state"] == "active")
        assert set(active["node_keys"]) == {"bakauheni", "bbj-muarapilu", "wika-sma"}
        with pytest.raises(AdmissionDeferred, match="Simpul compound"):
            analysis_slot_leases.acquire(node_key=("bbj-muarapilu", "other-node"),
                                          job_id=2, video_id=102, wait_seconds=0.05, cfg=cfg)


def test_exact_institutional_master_nodes_remain_editable_as_priority_without_weakening_title_parser(monkeypatch):
    from app.services import monitoring_dashboard as md
    base = md.config()
    saved = {}
    def read_config():
        return copy.deepcopy(saved if saved else base)
    def save(cfg, **kwargs):
        saved.clear()
        saved.update(copy.deepcopy(cfg))
    monkeypatch.setattr(md, "config", read_config)
    monkeypatch.setattr(md, "_save_node_config", save)
    for name in ("BPTD Kelas II Nusa Tenggara Barat", "UNIT PENYELENGGARA PELABUHAN KELAS II NABIRE"):
        result = md.set_node_priority(name, True)
        assert name in saved["priority"]
        assert any(row["name"] == name and row["priority"] for row in result["nodes"])
    # Organization-only channel/title text must continue to be excluded by the parser.
    from app.services.node_naming import normalize_transport_node_name
    assert normalize_transport_node_name("BPTD Kelas II Nusa Tenggara Barat") == ""


def test_detector_only_high_score_cannot_release_transport_template_area_gate():
    from app.services.scene_relevance import combine_target_evidence, target_scene_confirms_area
    # This reproduces the dangerous case: a generic COCO car/boat box can have a
    # high scalar score while no independent target-area classifier is available.
    fit = combine_target_evidence(
        {"score": 0.96, "target_coverage": 0.02},
        None,
        {"green_fraction": 0.01, "blue_fraction": 0.01},
    )
    assert fit["score"] >= 0.58
    assert fit["area_confirmation"] is False
    assert fit["state"] == "needs_operator_review"
    assert target_scene_confirms_area(fit) is False
    # Strong independently confirmed evidence remains accepted.
    confirmed = {"state": "matched_by_pretrained_scene", "score": 0.72, "area_confirmation": True}
    assert target_scene_confirms_area(confirmed) is True
    local = {"state": "matched_by_local_vision", "score": 0.74, "area_confirmation": False}
    assert target_scene_confirms_area(local) is True


def test_scene_gate_implementation_uses_explicit_area_confirmation_not_scalar_score():
    root = Path(__file__).resolve().parents[2]
    source = (root / "backend/app/services/ai_service.py").read_text(encoding="utf-8")
    assert "target_scene_confirms_area(fit, minimum_score=0.58)" in source
    assert 'features["area_gate_blocked"] = True' in source
    assert 'features["auto_select_eligible"] = False' in source


def test_priority_dispatch_query_includes_compound_metadata_for_priority_and_reservations():
    root = Path(__file__).resolve().parents[2]
    source = (root / "backend/app/workers/batch_worker.py").read_text(encoding="utf-8")
    assert "v.source_meta_json,v.metadata_json,v.order_index" in source
    assert "row.get(\"metadata_json\")" in source
    assert "active_row.get(\"metadata_json\")" in source


def test_legacy_task_retirement_script_declares_parameters_before_executable_code():
    root = Path(__file__).resolve().parents[2]
    source = (root / "scripts/ops/retire_legacy_automation.ps1").read_text(encoding="utf-8")
    lines = [line.strip() for line in source.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert lines[0].startswith("param(")
    assert lines[1].startswith(". (Join-Path $PSScriptRoot 'resolve_storage.ps1')")


def test_startup_installer_invokes_legacy_retirement_before_registering_new_task():
    root = Path(__file__).resolve().parents[2]
    source = (root / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8")
    assert "retire_legacy_automation.ps1" in source
    assert source.index("retire_legacy_automation.ps1") < source.index("Register-ScheduledTask")
