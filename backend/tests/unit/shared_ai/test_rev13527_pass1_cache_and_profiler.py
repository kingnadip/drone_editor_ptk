from __future__ import annotations

import os
import time

import numpy as np

from app.services.ai_service import Samples, _samples_from_cache_payload, _samples_to_cache_payload, _build_bounded_quality_audit_plan
from app.services.shared_ai.pass1_feature_cache import Pass1FeatureCache, make_cache_key
from app.services.shared_ai.performance_profiler import TrimmerStageProfiler


def test_pass1_feature_cache_roundtrip_and_lru_metadata(tmp_path):
    store = Pass1FeatureCache(db_path=tmp_path / "pass1.sqlite3", max_rows=8, max_bytes=8 * 1024 * 1024)
    samples = Samples(t=[0.0, 0.5], sharp=[10.0, 12.0], bright=[0.4, 0.5],
                      contrast=[1.0, 1.1], edge=[0.1, 0.2], dx=[0.0, 0.1], dy=[0.0, 0.1],
                      resp=[0.0, 0.1], resid=[0.0, 0.1],
                      hist=[np.array([0.2, 0.8]), np.array([0.3, 0.7])],
                      green_fraction=[0.1, 0.2], blue_fraction=[0.2, 0.3])
    payload = {"samples": _samples_to_cache_payload(samples), "sample_count": 2}
    result = store.put("cache-key", {"size_bytes": 10}, payload)
    assert result["stored"] is True
    restored = store.get("cache-key")
    assert restored["sample_count"] == 2
    decoded = _samples_from_cache_payload(restored["samples"])
    assert decoded.t == [0.0, 0.5]
    np.testing.assert_allclose(decoded.hist[0], np.array([0.2, 0.8], dtype=np.float32))
    assert store.stats()["entries"] == 1


def test_pass1_cache_key_changes_with_detector_or_sampling_contract(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video-content" * 100)
    base = dict(detector_available=True, sample_fps=2.0, detector_fps=1.0,
                analysis_width=512, preserve_source_resolution=True,
                duration_seconds=30.0, cv2_version="4.10", feature_revision="pass1-v2")
    key_a, _ = make_cache_key(source, detector_fingerprint="model-a", **base)
    key_b, _ = make_cache_key(source, detector_fingerprint="model-b", **base)
    key_c, _ = make_cache_key(source, detector_fingerprint="model-a", **{**base, "sample_fps": 1.0})
    assert key_a != key_b
    assert key_a != key_c


def test_samples_cache_restore_fails_closed_for_incomplete_payload():
    try:
        _samples_from_cache_payload({"t": [0.0], "sharp": [1.0]})
    except ValueError:
        pass
    else:
        raise AssertionError("Incomplete cached samples must be rejected")


def test_profiler_reports_each_pass_without_changing_pipeline_order():
    profiler = TrimmerStageProfiler()
    profiler.mark("PASS 1/8 · scan")
    time.sleep(0.002)
    profiler.mark("PASS 2/8 · focused")
    time.sleep(0.002)
    profiler.mark("PASS 3/8 · semantic")
    profile = profiler.finish()
    assert profile["schema"] == "dvp.trimmer.performance.v1"
    assert profile["passes"][0]["seconds"] > 0
    assert profile["passes"][1]["seconds"] > 0
    assert profile["passes"][2]["seconds"] >= 0


def test_risk_based_audit_adds_bounded_samples_without_removing_baseline_coverage():
    low_candidate = {"start": 0.0, "end": 10.0}
    high_candidate = {"start": 10.0, "end": 20.0}
    ranges = [(0, 300, low_candidate), (300, 600, high_candidate)]
    risk_times = np.arange(0, 20, 0.1)
    risk_scores = np.zeros_like(risk_times)
    risk_scores[120:125] = 0.9
    risk_scores[150:155] = 0.8
    planned, unique = _build_bounded_quality_audit_plan(
        ranges, 30.0, sample_fps=2.0, risk_times=risk_times, risk_scores=risk_scores)
    assert len(planned) == 2
    low_plan, high_plan = planned
    assert low_candidate["pass5_risk_audit"]["level"] == "low"
    assert high_candidate["pass5_risk_audit"]["level"] == "high"
    assert len(high_plan[3]) >= len(low_plan[3])
    assert len(unique) == len(set(unique))
    assert high_candidate["pass5_risk_audit"]["selected_peaks"] <= 4


def test_pass1_cache_recovers_if_cache_database_is_deleted_while_process_is_alive(tmp_path):
    path = tmp_path / "pass1.sqlite3"
    store = Pass1FeatureCache(db_path=path)
    store.put("one", {}, {"samples": {"ok": True}})
    path.unlink()
    assert store.get("one") is None
    assert store.stats()["entries"] == 0
