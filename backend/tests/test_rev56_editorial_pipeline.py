from pathlib import Path

import pytest

from app.services import editorial_pipeline as ep


def test_editorial_score_only_uses_metrics_with_actual_evidence():
    candidate = {
        "candidate_id": 9, "sharpness_score": 0.8, "stability_score": 0.7,
        "features": {"eligible": True, "obstruction_fraction": 0.2},
    }
    scored = ep._score_candidate(candidate, None, None, 0.65)
    assert scored["score"] == pytest.approx((0.12 * 0.8 + 0.10 * 0.7 + 0.20 * 0.8) / 0.42, abs=1e-4)
    assert scored["metrics"]["target_visibility"] is None
    assert "target_visibility" in scored["unknown_metrics"]
    assert "safe_framing" in scored["unknown_metrics"]
    assert scored["known_weight_pct"] == 42.0


def test_editorial_preserves_trimmer_gate_and_obstruction_as_review_only():
    candidate = {"features": {"eligible": False, "obstruction_fraction": 0.9}}
    scored = ep._score_candidate(candidate, None, None, 0.65)
    assert scored["hard_rejected"] is False
    assert scored["review_required"] is True
    assert scored["auto_select_eligible"] is False
    assert "quality_gate_rejected_auto_pick_held" in scored["rejection_reasons"]
    assert "obstruction_above_editorial_threshold" in scored["rejection_reasons"]


def test_area_template_requires_normalized_polygon(monkeypatch, tmp_path):
    monkeypatch.setattr(ep, "_TEMPLATES_FILE", tmp_path / "templates.json")
    saved = ep.save_template("area", {"name": "Crossroad", "normalized_polygon": [[0, 0], [1, 0], [1, 1]]})
    assert saved["normalized_polygon"] == [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]]
    with pytest.raises(ValueError):
        ep.save_template("area", {"name": "Bad polygon", "normalized_polygon": [[-0.1, 0], [1, 0], [1, 1]]})


def test_source_fingerprint_matches_exact_file_revision(tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"test-video")
    sig1 = ep._signature(str(path))
    assert sig1 and sig1["size_bytes"] == len(b"test-video")
    path.write_bytes(b"replacement-video")
    sig2 = ep._signature(str(path))
    assert sig2 and sig2["size_bytes"] != sig1["size_bytes"]


def test_editorial_presets_keep_source_aspect_and_cut_default():
    assert len(ep.PRESETS) == 6
    assert all(p["aspect"] == "original" for p in ep.PRESETS.values())
    assert all(p["transition"] == "cut" for p in ep.PRESETS.values())


def test_safe_framing_score_is_unknown_without_explicit_metric():
    candidate = {
        "candidate_id": 10,
        "sharpness_score": 0.8,
        "stability_score": 0.7,
        "features": {"eligible": True, "obstruction_fraction": 0.2},
    }
    scored = ep._score_candidate(candidate, None, None, 0.65)
    assert scored["metrics"]["safe_framing"] is None
    assert "safe_framing" in scored["unknown_metrics"]


def test_otio_sidecar_contains_source_lineage_and_original_timebase(monkeypatch, tmp_path):
    import json

    source_path = tmp_path / "drone source.mp4"
    source_path.write_bytes(b"source-video-bytes")
    signature = ep._signature(str(source_path))
    plan = {
        "id": "ed_otio_test", "name": "Monitoring test", "preset": "monitoring_professional",
        "evidence_version": ep.EVIDENCE_VERSION,
        "source": {"video_id": 42, "filename": source_path.name, "duration": 20.0, "fps": 25.0, **signature},
        "clips": [{"clip_id": "ec_001", "candidate_id": 7, "source_start": 2.0, "source_end": 6.0,
                   "timeline_start": 0.0, "duration": 4.0, "shot_type": "wide_establishing",
                   "editorial_score": 0.82, "transition_in": "hard_cut"}],
        "engines": {"timeline_transition": {"output": {}, "log": []}},
    }
    monkeypatch.setattr(ep, "_PLANS_FILE", tmp_path / "plans.json")
    monkeypatch.setattr(ep, "_OTIO_DIR", tmp_path / "otio")
    monkeypatch.setattr(ep, "get_plan", lambda _plan_id: plan)
    monkeypatch.setattr(ep.db, "get", lambda table, _id: {"path": str(source_path)} if table == "source_videos" else None)

    out = ep.export_otio("ed_otio_test")
    payload = json.loads(out.read_text(encoding="utf-8"))
    track = payload["tracks"]["children"][0]
    clip = track["children"][0]

    assert payload["OTIO_SCHEMA"] == "Timeline.1"
    assert track["OTIO_SCHEMA"] == "Track.1"
    assert clip["OTIO_SCHEMA"] == "Clip.1"
    assert clip["enabled"] is True
    assert "media_reference" in clip and "media_references" not in clip
    assert clip["media_reference"]["OTIO_SCHEMA"] == "ExternalReference.1"
    assert clip["source_range"]["start_time"]["value"] == 50
    assert clip["source_range"]["duration"]["value"] == 100
    assert clip["media_reference"]["target_url"].startswith("file:")
    assert clip["metadata"]["dvp"]["candidate_id"] == 7
    assert plan["timeline_interchange"]["status"] == "exported"


def test_source_metadata_snapshot_is_persisted_before_download_drain(monkeypatch):
    from app.api import routes_sources

    writes = {}
    cfg = {"youtube": {"videos": [], "sources": []}}
    yt = cfg["youtube"]
    source = {"source_id": "source-a", "metadata_inventory_persisted_count": 0}
    accepted = {"video_id": "accepted12345", "source_id": "source-a", "title": "Simpang Merdeka"}
    existing = {"accepted12345": accepted}
    pending = {}
    queue = {("source-a", "accepted12345"): {**accepted, "queue_status": "queued"}}

    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: writes.update({name: value}))
    result = routes_sources._persist_youtube_metadata_snapshot(cfg, yt, source, existing, pending, queue)

    assert [row["video_id"] for row in writes["config.json"]["youtube"]["videos"]] == ["accepted12345"]
    assert writes["youtube_download_queue.json"][0]["video_id"] == "accepted12345"
    assert result == {"videos": 1, "pending": 0, "queued": 1}


def test_source_metadata_snapshot_call_precedes_download_queue_drain():
    import inspect
    from app.api import routes_sources

    source_text = inspect.getsource(routes_sources._run_youtube_source)
    assert source_text.index("_persist_youtube_metadata_snapshot(") < source_text.index("for queued in queue_candidates:")
    commits = [index for index in range(len(source_text))
               if source_text.startswith('_write_json("config.json", cfg)', index)]
    assert len(commits) >= 2
    related_schedule = source_text.index("_schedule_related_metadata_sources(yt, source_id, source)")
    assert commits[0] < related_schedule < commits[-1]
    assert "_schedule_source_identification_scan(" not in source_text


def test_area_template_requires_visual_match_identity_before_scoring():
    candidate = {"candidate_id": 11, "sharpness_score": 0.9, "stability_score": 0.8,
                 "features": {"eligible": True, "target_visibility": 0.9}}
    template = {"minimum_visibility": 0.65, "minimum_coverage": 0.7}
    scored = ep._score_candidate(candidate, template, None, 0.65)
    assert scored["hard_rejected"] is False
    assert scored["review_required"] is True
    assert scored["auto_select_eligible"] is True
    assert "area_template_visual_match_unavailable" in scored["rejection_reasons"]


def test_area_template_rejects_when_matched_coverage_metric_is_missing():
    candidate = {"candidate_id": 15, "sharpness_score": 0.9, "stability_score": 0.8,
                 "features": {"eligible": True, "target_visibility": 0.9,
                              "matched_area_template_ids": ["area-id"]}}
    template = {"id": "area-id", "minimum_visibility": 0.65, "minimum_coverage": 0.7}
    scored = ep._score_candidate(candidate, template, None, 0.65)
    assert scored["hard_rejected"] is False
    assert scored["review_required"] is True
    assert scored["auto_select_eligible"] is True
    assert "area_visibility_or_coverage_unavailable_for_template" in scored["rejection_reasons"]


def test_area_template_rejects_known_insufficient_area_coverage():
    candidate = {"candidate_id": 12, "sharpness_score": 0.9, "stability_score": 0.8,
                 "features": {"eligible": True, "target_visibility": 0.9, "target_coverage_fraction": 0.4,
                              "matched_area_template_ids": ["area-id"]}}
    template = {"id": "area-id", "minimum_visibility": 0.65, "minimum_coverage": 0.7}
    scored = ep._score_candidate(candidate, template, None, 0.65)
    assert scored["hard_rejected"] is False
    assert scored["review_required"] is True
    assert scored["auto_select_eligible"] is True
    assert "area_coverage_below_template_threshold" in scored["rejection_reasons"]


def test_area_template_metrics_require_exact_template_match_id():
    candidate = {"candidate_id": 13, "sharpness_score": 0.9, "stability_score": 0.8,
                 "features": {"eligible": True, "target_visibility": 0.9, "target_coverage_fraction": 0.9,
                              "matched_area_template_ids": ["different-template"]}}
    template = {"id": "area-expected", "minimum_visibility": 0.65, "minimum_coverage": 0.7}
    scored = ep._score_candidate(candidate, template, None, 0.65)
    assert scored["hard_rejected"] is False
    assert scored["review_required"] is True
    assert scored["auto_select_eligible"] is True
    assert "area_template_visual_match_unavailable" in scored["rejection_reasons"]


def test_object_template_requires_exact_visual_match_id():
    candidate = {"candidate_id": 14, "sharpness_score": 0.9, "stability_score": 0.8,
                 "features": {"eligible": True, "target_visibility": 0.9,
                              "matched_object_template_ids": ["other-object"]}}
    template = {"id": "object-expected", "visibility_threshold": 0.65}
    scored = ep._score_candidate(candidate, None, template, 0.65)
    assert scored["hard_rejected"] is False
    assert scored["review_required"] is True
    assert scored["auto_select_eligible"] is True
    assert "object_template_visual_match_unavailable" in scored["rejection_reasons"]


def test_mismatching_source_video_is_removed_from_all_active_queues():
    from app.api import routes_sources
    existing = {"mismatch12345": {"video_id": "mismatch12345", "source_id": "source-a"}}
    pending = {"mismatch12345": {"video_id": "mismatch12345", "source_id": "source-a"}}
    queue = {("source-a", "mismatch12345"): {"video_id": "mismatch12345", "source_id": "source-a"}}
    removed = routes_sources._remove_rejected_youtube_video(
        existing, pending, queue, "source-a", "mismatch12345", existing["mismatch12345"],
        "Tidak cocok dengan identitas sumber.")
    assert removed is True
    assert "mismatch12345" not in existing
    assert "mismatch12345" not in pending
    assert ("source-a", "mismatch12345") not in queue


def test_explicit_video_node_is_eligible_even_when_source_master_names_another_node():
    from app.api import routes_sources
    item = {"video_id": "mismatch12345", "title": "Pelabuhan Bakauheni | 17.30 WIB | Rabu, 18 Maret 2026 | Padat",
            "description": "", "channel_title": "Pantauan Harian"}
    source = {"scope": "streams", "location_label": "Pelabuhan Merak", "node_keywords": ["Pelabuhan Merak"]}
    item["metadata_screening"] = routes_sources._youtube_metadata_screening(item, source)
    eligible, details = routes_sources._youtube_pipeline_eligibility(item, source)
    assert eligible is True
    assert details["eligible"] is True
    assert item["metadata_screening"]["node_identity_accepted"] is True
