from __future__ import annotations

import os

from app.core.templates_config import all_templates
from app.services.scene_relevance import (
    combine_target_evidence,
    score_color_scene_evidence,
    score_detector_evidence,
    score_imagenet_evidence,
)
from app.services.selection_service import candidate_score
from app.services import pretrained_visual_suite


def _template_points():
    return {row["code"]: {point["code"]: point for point in row["points"]}
            for row in all_templates()}


def test_all_seven_monitoring_templates_have_target_profiles():
    templates = _template_points()
    assert len(templates) == 7
    for code, points in templates.items():
        for point_code, point in points.items():
            if point_code == "H":
                continue
            assert point["requires_scene_match"] is True
            profile = point["target_object_profile"]
            assert profile["weights"]
            assert profile["classifier_terms"]


def test_mobile_classifier_and_opencv_reject_mountain_forest_only_candidates():
    profile = _template_points()["pelabuhan"]["4"]["target_object_profile"]
    classifier = score_imagenet_evidence([
        {"label": "valley", "probability": 0.61},
        {"label": "mountain tent", "probability": 0.19},
    ], profile)
    fit = combine_target_evidence(None, classifier, {
        "green_fraction": 0.58, "blue_fraction": 0.14,
    })
    assert fit is not None
    assert fit["state"] == "rejected_wrong_area"
    assert "valley" in fit["scenic_categories"]


def test_opencv_color_fallback_marks_dominant_tree_canopy_as_uncertain_without_target():
    color = score_color_scene_evidence({"green_fraction": 0.62, "blue_fraction": 0.06})
    fit = combine_target_evidence(None, None, {
        "green_fraction": 0.62, "blue_fraction": 0.06,
    })
    assert color["landscape_probability"] >= 0.54
    assert fit["state"] == "needs_operator_review"


def test_vehicle_and_road_evidence_matches_toll_road_template():
    profile = _template_points()["jalan_tol"]["1"]["target_object_profile"]
    detector = score_detector_evidence([
        {"vehicle": 2, "person": 0},
        {"vehicle": 3, "person": 0},
        {"vehicle": 2, "person": 1},
        {"vehicle": 2, "person": 0},
    ], profile)
    classifier = score_imagenet_evidence([
        {"label": "passenger car", "probability": 0.55},
        {"label": "highway", "probability": 0.17},
    ], profile)
    fit = combine_target_evidence(detector, classifier, {
        "green_fraction": 0.08, "blue_fraction": 0.12,
    })
    assert detector["score"] > 0.8
    assert fit["state"] == "matched_by_pretrained_scene"
    assert fit["score"] >= 0.5


def test_port_dock_requires_boat_and_vehicle_or_person_evidence():
    profile = _template_points()["pelabuhan"]["4"]["target_object_profile"]
    boat_only = score_detector_evidence([
        {"boat": 1, "vehicle": 0, "person": 0},
        {"boat": 1, "vehicle": 0, "person": 0},
    ], profile)
    boat_plus_loading = score_detector_evidence([
        {"boat": 1, "vehicle": 2, "person": 1},
        {"boat": 1, "vehicle": 2, "person": 1},
    ], profile)
    assert boat_only["score"] < boat_plus_loading["score"]
    assert boat_plus_loading["score"] > 0.45


def test_selection_hard_rejects_wrong_scene_and_penalizes_no_evidence():
    scenic = {
        "quality_score": 0.98, "relevance_score": 0.8, "stability_score": 0.98,
        "motion_smoothness_score": 0.98, "temporal_continuity_score": 0.98,
        "confidence": 0.98, "target_cues": ["jalan akses pelabuhan"],
        "features": {"target_scene_fit": {"state": "rejected_wrong_area", "score": 0.0}},
    }
    assert candidate_score(scenic) == -1.0

    unverified = {
        "quality_score": 1.0, "relevance_score": 1.0, "stability_score": 1.0,
        "motion_smoothness_score": 1.0, "temporal_continuity_score": 1.0,
        "confidence": 1.0, "target_cues": ["jalan akses pelabuhan"],
        "features": {"target_scene_fit": {"state": "needs_operator_review", "score": 0.0}},
    }
    assert candidate_score(unverified) < 0.42


def test_mobilenet_auto_bootstrap_ignores_legacy_disable_flag(monkeypatch):
    class DeferredThread:
        def __init__(self, target, name=None, daemon=None): self.target = target; self.name = name; self.daemon = daemon
        def start(self): pass
        def is_alive(self): return True
    monkeypatch.setenv("DRONE_AI_AUTO_INSTALL_TORCH", "0")
    monkeypatch.setattr(pretrained_visual_suite.threading, "Thread", DeferredThread)
    monkeypatch.setattr(pretrained_visual_suite, "_MODEL", None)
    monkeypatch.setattr(pretrained_visual_suite, "_runtime_diagnostics", lambda **_kwargs: {"ok": False, "error": "missing"})
    monkeypatch.setattr(pretrained_visual_suite, "_optional_runtime_admission", lambda: (True, "admitted for deterministic unit test"))
    monkeypatch.setattr(pretrained_visual_suite, "_INSTALL_THREAD", None)
    monkeypatch.setattr(pretrained_visual_suite, "_INSTALL_STATE", "not_started")
    result = pretrained_visual_suite.start_auto_install()
    assert result["state"] == "queued"
    assert "sedang disiapkan sesuai permintaan operator" in result["message"]
    assert pretrained_visual_suite.suite_status()["torch_installed"] is False


def test_opencv_feature_sampling_records_green_blue_scene_cues_and_target_objects():
    import numpy as np
    from app.services.ai_service import Detector, extract_features

    class FakeDetector(Detector):
        name = "fake-coco"
        available = True
        class_names = {2: "car"}
        vehicle_class_ids = {2}
        person_class_ids = {0}

        def detect_regions(self, frame):
            return [{"class_id": 2, "confidence": 0.9, "label": "car",
                     "box": [0.2, 0.2, 0.4, 0.4]}]

    # BGR green canopy: color fallback should register strong vegetation evidence.
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    frame[:, :] = (40, 150, 35)
    frames = [(float(i), frame.copy()) for i in range(4)]
    samples = extract_features(frames, FakeDetector(), detector_every=0.5,
                               progress=None, duration=3.0, should_stop=None, analysis_width=160)
    assert len(samples.green_fraction) == len(samples.t) == 4
    assert sum(samples.green_fraction) / len(samples.green_fraction) > 0.8
    assert len(samples.obj_scene) == len(samples.obj_t)
    assert samples.obj_scene[0]["vehicle"] == 1
    assert samples.obj_scene[0]["target_coverage"] > 0


def test_mobilenet_bootstrap_worker_runs_runtime_probe_then_loads_model(monkeypatch):
    called = []
    monkeypatch.setattr(pretrained_visual_suite, "_install_best_runtime", lambda **kwargs: called.append("runtime"))
    monkeypatch.setattr(pretrained_visual_suite, "_load_model", lambda **kwargs: (object(), "cpu", ["class"], None))
    pretrained_visual_suite._bootstrap_worker()
    assert called == ["runtime"]
    assert pretrained_visual_suite._INSTALL_STATE == "installed"
    assert pretrained_visual_suite._INSTALL_ERROR is None


def test_scenic_frame_with_only_tiny_target_object_is_penalized_but_not_hard_rejected_without_classifier():
    profile = _template_points()["pelabuhan"]["3"]["target_object_profile"]
    detector = score_detector_evidence([
        {"vehicle": 2, "person": 0, "target_coverage": 0.0002},
        {"vehicle": 2, "person": 0, "target_coverage": 0.0001},
        {"vehicle": 1, "person": 0, "target_coverage": 0.0002},
    ], profile)
    fit = combine_target_evidence(detector, None, {
        "green_fraction": 0.50, "blue_fraction": 0.10,
    })
    assert fit["target_coverage"] < 0.0008
    assert fit["state"] != "rejected_wrong_area"


def test_target_object_coverage_can_override_green_background():
    profile = _template_points()["pelabuhan"]["3"]["target_object_profile"]
    detector = score_detector_evidence([
        {"vehicle": 4, "person": 1, "target_coverage": 0.025},
        {"vehicle": 5, "person": 1, "target_coverage": 0.030},
        {"vehicle": 3, "person": 1, "target_coverage": 0.020},
    ], profile)
    classifier = score_imagenet_evidence([
        {"label": "parking lot", "probability": 0.25},
        {"label": "car", "probability": 0.22},
        {"label": "tree", "probability": 0.12},
    ], profile)
    fit = combine_target_evidence(detector, classifier, {
        "green_fraction": 0.40, "blue_fraction": 0.08,
    })
    assert fit["state"] != "rejected_wrong_area"
    assert fit["target_coverage"] >= 0.02


def test_mobilenet_candidate_ranker_prioritizes_target_and_covers_each_point():
    from app.services.pretrained_visual_suite import _rank_candidate_windows

    scenic_1 = {
        "point_code": "1", "direction": "outbound", "start": 0, "end": 5,
        "quality_score": 0.99, "stability_score": 0.99, "relevance_score": 0.9,
        "features": {"scene_color_evidence": {"green_fraction": 0.70, "blue_fraction": 0.05}},
    }
    target_1 = {
        "point_code": "1", "direction": "outbound", "start": 5, "end": 10,
        "quality_score": 0.76, "stability_score": 0.80, "relevance_score": 0.78,
        "features": {"detector_scene_evidence": {"score": 0.88, "target_coverage": 0.02}},
    }
    scenic_2 = {
        "point_code": "2", "direction": "outbound", "start": 10, "end": 15,
        "quality_score": 0.96, "stability_score": 0.94, "relevance_score": 0.8,
        "features": {"scene_color_evidence": {"green_fraction": 0.68, "blue_fraction": 0.04}},
    }
    target_2 = {
        "point_code": "2", "direction": "outbound", "start": 15, "end": 20,
        "quality_score": 0.73, "stability_score": 0.78, "relevance_score": 0.72,
        "features": {"detector_scene_evidence": {"score": 0.82, "target_coverage": 0.018}},
    }
    ranked = _rank_candidate_windows([scenic_1, target_1, scenic_2, target_2], 4)
    # For each point, the target-supported window is tested before the sharp scenic one.
    assert ranked[0] is target_1
    assert ranked[1] is target_2
    assert {x["point_code"] for x in ranked[:2]} == {"1", "2"}


def test_mobilenet_preprocess_uses_shape_safe_official_224_crop():
    import numpy as np
    from app.services.pretrained_visual_suite import _prepare

    wide = np.zeros((720, 1280, 3), dtype=np.uint8)
    tall = np.zeros((1280, 720, 3), dtype=np.uint8)
    assert _prepare(wide).shape == (3, 224, 224)
    assert _prepare(tall).shape == (3, 224, 224)
    assert np.isfinite(_prepare(wide)).all()


def test_mobilenet_bootstrap_worker_installs_cpu_runtime_and_loads_weights(monkeypatch):
    calls = []
    monkeypatch.setattr(pretrained_visual_suite, "_install_best_runtime", lambda **kwargs: calls.append("install"))
    monkeypatch.setattr(pretrained_visual_suite, "_load_model", lambda **kwargs: (object(), "cpu", ["class"], None))
    monkeypatch.setattr(pretrained_visual_suite, "_INSTALL_STATE", "queued")
    monkeypatch.setattr(pretrained_visual_suite, "_INSTALL_ERROR", None)
    pretrained_visual_suite._bootstrap_worker()
    assert calls == ["install"]
    assert pretrained_visual_suite._INSTALL_STATE == "installed"


def test_weak_template_evidence_cannot_enter_auto_cut_without_review():
    uncertain = {
        "quality_score": 1.0, "relevance_score": 1.0, "stability_score": 1.0,
        "motion_smoothness_score": 1.0, "temporal_continuity_score": 1.0,
        "confidence": 1.0, "target_cues": ["area parkir kendaraan"],
        "features": {"area_validation": "needs_operator_review",
                     "frame_quality_audit": {"auto_cut_passed": True},
                     "target_scene_fit": {"state": "needs_operator_review", "score": 0.55}},
    }
    assert candidate_score(uncertain) < 0.42
    uncertain["verified"] = True
    assert candidate_score(uncertain) > -1.0


def test_template_importance_weights_match_user_monitoring_templates_exactly():
    templates = _template_points()
    expected = {
        "pelabuhan": {"H": 0.3, "1": 1.2, "2": 1.3, "3": 1.6, "4": 1.4},
        "terminal": {"H": 0.3, "1": 1.0, "2": 1.6, "3": 1.2},
        "stasiun": {"H": 0.3, "1": 1.0, "2": 1.6, "3": 1.2},
        "gerbang_tol": {"H": 0.3, "1": 1.0, "2": 1.6, "3": 1.2, "4": 1.0, "5": 1.0},
        "jalan_tol": {"H": 0.3, "1": 1.2, "2": 1.5},
        "jalan_arteri": {"H": 0.3, "1": 1.2, "2": 1.5},
        "rest_area": {"H": 0.3, "1": 1.1, "2": 1.6, "3": 1.1},
    }
    for template_code, point_weights in expected.items():
        assert {code: point["importance"] for code, point in templates[template_code].items()} == point_weights


def test_mountain_forest_scene_without_target_is_rejected_for_all_seven_templates():
    templates = _template_points()
    for template_code, points in templates.items():
        categories = [
            {"label": "mountain", "probability": 0.43},
            {"label": "forest", "probability": 0.31},
            {"label": "tree", "probability": 0.16},
        ]
        color = {"green_fraction": 0.64, "blue_fraction": 0.08}
        for point_code, point in points.items():
            if point_code == "H":
                continue
            classifier = score_imagenet_evidence(categories, point["target_object_profile"])
            fit = combine_target_evidence(None, classifier, color)
            assert fit["state"] == "rejected_wrong_area", (template_code, point_code, fit)


def test_port_loading_scene_with_boat_vehicle_and_people_is_not_rejected_as_ocean():
    profile = _template_points()["pelabuhan"]["4"]["target_object_profile"]
    detector = score_detector_evidence([
        {"boat": 2, "vehicle": 3, "person": 2, "target_coverage": 0.035},
        {"boat": 1, "vehicle": 2, "person": 2, "target_coverage": 0.029},
        {"boat": 2, "vehicle": 4, "person": 1, "target_coverage": 0.041},
    ], profile)
    classifier = score_imagenet_evidence([
        {"label": "container ship", "probability": 0.28},
        {"label": "dock", "probability": 0.18},
        {"label": "ocean", "probability": 0.16},
        {"label": "car", "probability": 0.12},
    ], profile)
    fit = combine_target_evidence(detector, classifier, {
        "green_fraction": 0.05, "blue_fraction": 0.62,
    })
    assert fit["state"] == "matched_by_pretrained_scene"
    assert fit["target_coverage"] > 0.02


def test_cuda_bootstrap_prefers_newest_official_channel_supported_by_nvidia_driver(monkeypatch):
    monkeypatch.setattr(pretrained_visual_suite, "_nvidia_smi_output",
                        lambda: "NVIDIA-SMI 580.00 Driver Version: 580.00 CUDA Version: 12.8")
    monkeypatch.setattr(pretrained_visual_suite, "_runtime_diagnostics",
                        lambda **kwargs: {"ok": False, "cuda_available": False, "cuda_version": None,
                                          "error": "torch not installed"})
    assert pretrained_visual_suite._cuda_channel_candidates() == ["cu126"]


def test_torch_installer_uses_cpu_wheels_and_does_not_guess_cuda(monkeypatch):
    from pathlib import Path
    from app.services import pretrained_visual_suite as visual
    source = Path(visual.__file__).read_text(encoding="utf-8")
    assert "https://download.pytorch.org/whl/cpu" in source
    assert "--target" in source
    assert "DVP_TORCH_SITE" in source
    assert "_cuda_channel_candidates()" not in source[source.index("def _install_best_runtime"):source.index("def _bootstrap_worker")]


def test_cpu_runtime_bootstrap_preserves_a_healthy_install(monkeypatch):
    from app.services import pretrained_visual_suite as visual
    calls = []
    monkeypatch.setattr(visual, "_runtime_diagnostics", lambda **kwargs: {"ok": True, "torch": "test"})
    monkeypatch.setattr(visual, "_install_runtime", lambda *args, **kwargs: calls.append(args))
    visual._install_best_runtime()
    assert calls == []


def test_mobilenet_cuda_inference_failure_can_switch_loaded_backbone_to_cpu(monkeypatch):
    class FakeDevice:
        def __init__(self, kind):
            self.type = kind
        def __str__(self):
            return self.type

    class FakeTorch:
        @staticmethod
        def device(kind):
            return FakeDevice(kind)
        class cuda:
            @staticmethod
            def empty_cache():
                return None

    class FakeModel:
        def __init__(self):
            self.devices = []
        def to(self, device):
            self.devices.append(device.type)
            return self

    model = FakeModel()
    monkeypatch.setattr(pretrained_visual_suite, "_MODEL", model)
    monkeypatch.setattr(pretrained_visual_suite, "_DEVICE", FakeDevice("cuda"))
    assert pretrained_visual_suite._move_backbone_to_cpu(FakeTorch) is True
    assert model.devices == ["cpu"]
    assert pretrained_visual_suite._DEVICE.type == "cpu"
