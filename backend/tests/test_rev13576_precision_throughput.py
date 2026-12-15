from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path

import numpy as np
import pytest


def test_detector_only_high_scalar_without_temporal_support_stays_review_only():
    from app.services.scene_relevance import combine_target_evidence, target_scene_confirms_area

    fit = combine_target_evidence(
        {"score": 0.96, "target_coverage": 0.02},
        None,
        {"green_fraction": 0.01, "blue_fraction": 0.01},
    )
    assert fit["state"] == "needs_operator_review"
    assert fit["area_confirmation"] is False
    assert target_scene_confirms_area(fit) is False


def test_repeated_target_object_groups_and_tracking_can_confirm_transport_scene_without_semantic_model():
    from app.core.templates_config import all_templates
    from app.services.scene_relevance import score_detector_evidence, combine_target_evidence, target_scene_confirms_area

    templates = all_templates()
    port = next(row for row in templates if row.get("code") == "pelabuhan")
    profile = next(point for point in port["points"] if str(point.get("code")) == "4")["target_object_profile"]
    signals = [
        {"boat": 2, "vehicle": 3, "person": 1, "target_coverage": 0.004,
         "tracking_available": True, "tracked_vehicle_count": 3,
         "stationary_vehicle_fraction": 0.25, "moving_vehicle_fraction": 0.75}
        for _ in range(4)
    ]
    detector = score_detector_evidence(signals, profile)
    fit = combine_target_evidence(detector, None, {"green_fraction": 0.03, "blue_fraction": 0.06})

    assert detector["frames_with_detector"] == 4
    assert detector["frames_with_target_objects"] == 4
    assert fit["state"] == "matched_by_detector_temporal"
    assert fit["detector_temporal_context_confirmed"] is True
    assert fit["match_scope"] == "transport_scene_category_not_exact_landmark"
    assert fit["is_exact_landmark_detection"] is False
    assert target_scene_confirms_area(fit) is True


def test_detector_temporal_fallback_requires_each_required_object_group():
    from app.core.templates_config import all_templates
    from app.services.scene_relevance import score_detector_evidence, combine_target_evidence

    port = next(row for row in all_templates() if row.get("code") == "pelabuhan")
    profile = next(point for point in port["points"] if str(point.get("code")) == "4")["target_object_profile"]
    boat_only = score_detector_evidence([
        {"boat": 2, "vehicle": 0, "person": 0, "target_coverage": 0.004,
         "tracking_available": True}
        for _ in range(4)
    ], profile)
    fit = combine_target_evidence(boat_only, None, {"green_fraction": 0.02, "blue_fraction": 0.04})
    assert fit["state"] == "needs_operator_review"
    assert fit["area_confirmation"] is False


def test_editorial_auto_cut_accepts_verified_temporal_area_but_not_stale_area_flag_alone():
    from app.services.editorial_pipeline import _candidate_blocks_auto_cut

    candidate = {
        "candidate_status": "candidate_review_ready",
        "target_cues": ["area operasi pelabuhan"],
        "template_area_required": True,
        "features": {
            "eligible": True,
            "auto_select_eligible": True,
            "requires_operator_review": False,
            "area_validation": "matched_by_detector_temporal",
            "quality_flags": ["AREA_NOT_VERIFIED"],
            "target_scene_fit": {
                "state": "matched_by_detector_temporal",
                "score": 0.74,
                "area_confirmation": True,
                "detector_temporal_context_confirmed": True,
            },
            "frame_quality_audit": {"auto_cut_passed": True},
            "blur_fraction": 0.0,
            "severe_stutter_fraction": 0.0,
            "stutter_fraction": 0.0,
            "hard_bad_fraction": 0.0,
            "obstruction_fraction": 0.0,
        },
    }
    assert _candidate_blocks_auto_cut(candidate) is False

    wrong_area = {**candidate, "features": {**candidate["features"], "area_validation": "rejected_wrong_area"}}
    assert _candidate_blocks_auto_cut(wrong_area) is True


def test_coarse_global_detector_caps_tiles_but_keeps_full_coverage():
    from app.services.opencv_zoo_yolox import OpenCVZooYoloXDetector

    detector = object.__new__(OpenCVZooYoloXDetector)
    detector.tile_size = 800
    detector.max_tiles = 24
    detector.nms = 0.5
    calls = []
    detector._infer_tile = lambda patch, x, y, w, h: calls.append((x, y, patch.shape[:2])) or []

    frame_1080 = np.zeros((1080, 1920, 3), dtype=np.uint8)
    detector.detect_regions_coarse(frame_1080)
    assert 1 <= len(calls) <= 4
    assert min(x for x, _, _ in calls) == 0
    assert min(y for _, y, _ in calls) == 0
    calls.clear()

    frame_4k = np.zeros((2160, 3840, 3), dtype=np.uint8)
    detector.detect_regions_coarse(frame_4k)
    assert 1 <= len(calls) <= 8
    assert min(x for x, _, _ in calls) == 0
    assert min(y for _, y, _ in calls) == 0


def test_shared_detection_cache_separates_coarse_and_full_inference_modes():
    from app.services.shared_ai.detection import _key

    class Detector:
        available = True
        name = "test"
        def detect_regions(self, frame): return []

    frame = np.zeros((24, 32, 3), dtype=np.uint8)
    detector = Detector()
    coarse = _key(None, 1000, frame, detector, inference_mode="coarse")
    full = _key(None, 1000, frame, detector, inference_mode="full")
    assert coarse != full


def test_duration_aware_global_detector_policy_keeps_full_focus_pass():
    from app.services.shared_ai.policy import trimmer_detector_policy

    short = trimmer_detector_policy(201.5, 0.70, "reference", "cpu")
    medium = trimmer_detector_policy(420, 0.70, "reference", "cpu")
    long = trimmer_detector_policy(1200, 0.50, "reference", "cpu")
    gpu = trimmer_detector_policy(420, 0.70, "reference", "cuda")

    assert short["detector_fps"] == 0.22
    assert medium["detector_fps"] == 0.22
    assert long["detector_fps"] == 0.12
    assert gpu["detector_fps"] == 0.55
    assert medium["global_detection_mode"] == "coarse_full_coverage_tiles"
    assert medium["focused_detection_mode"] == "full_tile_coverage"
    assert medium["focused_samples_per_candidate"] == 3
    assert medium["quality_audit_unchanged"] is True


def test_three_registered_pcs_get_nine_cluster_leases(tmp_path):
    from app.services import analysis_slot_leases
    from app.core.uaip.admission import AdmissionDeferred

    members = {f"pc-{i}": f"PC {i}" for i in range(1, 4)}
    base = {
        "mode": "folder", "folder": str(tmp_path), "epoch": "e1",
        "manifest": {"cluster_id": "three-pc-nine-slot", "members": members},
    }
    assert analysis_slot_leases.status({**base, "self": {"id": "pc-1"}})["capacity"] == 9
    assert analysis_slot_leases.status({**base, "self": {"id": "pc-1"}})["free_slots"] == 9

    with ExitStack() as stack:
        for index in range(9):
            pc_id = f"pc-{(index // 3) + 1}"
            cfg = {**base, "self": {"id": pc_id, "name": members[pc_id]}}
            lease = analysis_slot_leases.acquire(
                node_key=f"unique-node-{index + 1}", job_id=index + 1,
                video_id=index + 100, wait_seconds=0.1, cfg=cfg,
            )
            stack.enter_context(lease)
            assert lease.valid
        status = analysis_slot_leases.status({**base, "self": {"id": "pc-1"}})
        assert status["registered_pcs"] == 3
        assert status["slots_per_pc"] == 3
        assert status["capacity"] == 9
        assert status["active_slots"] == 9
        assert status["free_slots"] == 0
        assert len(status["slots"]) == 9
        with pytest.raises(AdmissionDeferred, match="9 slot analisis cluster"):
            analysis_slot_leases.acquire(
                node_key="unique-node-10", job_id=10, video_id=110,
                wait_seconds=0.02, cfg={**base, "self": {"id": "pc-1"}},
            )


def test_responsive_16gb_pc_admits_three_bounded_lanes_when_idle(monkeypatch):
    from app.core.uaip.resources import _classify_profile

    monkeypatch.setenv("DVP_PERFORMANCE_PROFILE", "responsive")
    cpu = {"logical": 8, "physical": 4, "percent": 20,
           "identity": {"vendor": "GenuineIntel", "family": 6, "model": 158}}
    gpu = {"available": False}
    total = 16 * 1024**3

    _, _, three = _classify_profile(cpu, {"total_bytes": total, "available_bytes": int(5.0 * 1024**3)}, gpu, "nt")
    _, _, two = _classify_profile(cpu, {"total_bytes": total, "available_bytes": int(3.5 * 1024**3)}, gpu, "nt")
    _, _, one = _classify_profile(cpu, {"total_bytes": total, "available_bytes": int(2.4 * 1024**3)}, gpu, "nt")

    assert three["recommendations"]["max_ai_jobs"] == 3
    assert two["recommendations"]["max_ai_jobs"] == 2
    assert one["recommendations"]["max_ai_jobs"] == 1


def test_unattended_runner_allows_three_analysis_workers_and_tolerates_transient_health_misses():
    root = Path(__file__).resolve().parents[2]
    backend_runner = (root / "scripts/ops/run_backend_managed.ps1").read_text(encoding="utf-8-sig")
    interactive_runner = (root / "scripts/ops/run_managed.ps1").read_text(encoding="utf-8-sig")
    assert "$env:DRONE_VIDEO_ANALYSIS_WORKERS = '3'" in backend_runner
    assert "$backendHealthFailures -ge 12" in backend_runner
    assert "$backendHealthFailures -ge 12" in interactive_runner
    assert "12 probe berurutan (~4 menit)" in backend_runner


def test_old_empty_compiler_plan_can_recheck_saved_temporal_evidence_without_decoding_video():
    from app.core.templates_config import all_templates
    from app.services.scene_relevance import score_detector_evidence
    from app.services.editorial_pipeline import _refresh_legacy_candidate_area_evidence

    port = next(row for row in all_templates() if row.get("code") == "pelabuhan")
    profile = next(point for point in port["points"] if str(point.get("code")) == "4")["target_object_profile"]
    detector = score_detector_evidence([
        {"boat": 2, "vehicle": 3, "person": 1, "target_coverage": 0.004,
         "tracking_available": True, "tracked_vehicle_count": 2}
        for _ in range(4)
    ], profile)
    candidate = {
        "point_code": "4", "target_cues": ["pelabuhan", "kapal", "kendaraan"],
        "candidate_status": "review_only_quality_flags",
        "reason": "Area belum terverifikasi",
        "features": {
            "area_validation": "pending_operator_review",
            "area_gate_blocked": True,
            "eligible": False,
            "auto_select_eligible": False,
            "requires_operator_review": True,
            "technical_eligible_before_area_gate": True,
            "technical_auto_select_before_area_gate": True,
            "technical_review_before_area_gate": False,
            "quality_flags": ["AREA_NOT_VERIFIED"],
            "detector_scene_evidence": detector,
            "scene_color_evidence": {"green_fraction": 0.03, "blue_fraction": 0.06},
        },
    }
    refreshed = _refresh_legacy_candidate_area_evidence([candidate])
    assert refreshed == 1
    assert candidate["features"]["area_validation"] == "matched_by_detector_temporal"
    assert candidate["features"]["eligible"] is True
    assert candidate["features"]["auto_select_eligible"] is True
    assert candidate["features"]["requires_operator_review"] is False
    assert candidate["candidate_status"] == "candidate_review_ready"


def test_rtdetr_coarse_discovery_uses_bounded_tiles_without_loading_model_weights():
    from app.services.rtdetrv4_detector import RTDETRv4OnnxDetector

    detector = object.__new__(RTDETRv4OnnxDetector)
    detector.tile_size = 800
    calls = []
    detector._decode_tile = lambda tile, x, y, w, h: calls.append((x, y, tile.shape[:2])) or []
    detector.detect_regions_coarse(np.zeros((1080, 1920, 3), dtype=np.uint8))
    assert 1 <= len(calls) <= 4
    calls.clear()
    detector.detect_regions_coarse(np.zeros((2160, 3840, 3), dtype=np.uint8))
    assert 1 <= len(calls) <= 8
