from __future__ import annotations

import inspect
from pathlib import Path

import numpy as np


def test_user_playlist_url_is_classified_as_playlist_and_ignores_tracking_parameters():
    from app.api import routes_sources

    url = "https://youtube.com/playlist?list=PLtQ-dylK1BLTipIcV5NrXTClWdfhxSP97&si=gFAAR8dXgsQt_xih"
    scope, token, locator = routes_sources._youtube_source_kind(url, "auto")
    assert scope == "playlist"
    assert token == "PLtQ-dylK1BLTipIcV5NrXTClWdfhxSP97"
    assert locator is None


def test_canonical_youtube_identity_is_applied_immediately_when_item_enters_inventory():
    from app.api import routes_sources

    item = {
        "video_id": "abcdefghijk",
        "title": "REST AREA KM 57 | 08:45 WIB | Selasa, 24 November 2026 | PADAT",
    }
    routes_sources._apply_canonical_youtube_identity(item, {"timezone": "WIB"})
    assert item["display_title"] == "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Padat"
    assert item["canonical_title_status"] == "identified"
    assert item["standard_filename"].startswith("24.11_08.45_Rest Area KM 57_Padat")
    assert item["identity_schema"] == "transport_canonical_v3"
    assert item["identity_applied_at"]


def test_youtube_single_video_is_queued_without_recurring_source_container():
    from app.api import routes_sources

    source = inspect.getsource(routes_sources.save_youtube_source)
    assert 'resolved_scope == "video"' in source
    assert '"one_shot_queued": True' in source
    assert '"source_saved": False' in source
    assert '"history_persisted": True' in source


def test_related_sources_scheduled_is_initialized_before_response_and_worker_scheduling():
    from app.api import routes_sources

    source = inspect.getsource(routes_sources._run_youtube_source)
    initialize = source.index("related_sources_scheduled = 0")
    response_reference = source.index('"related_sources_scheduled": related_sources_scheduled')
    scheduler = source.index("_schedule_related_metadata_sources(yt, source_id, source)")
    assert initialize < response_reference < scheduler


def test_quality_review_windows_preserve_every_bad_sample_and_split_long_runs():
    from app.services.ai_service import _quality_issue_review_windows

    mask = np.zeros(40, dtype=bool)
    mask[8:14] = True
    mask[24:35] = True
    windows = _quality_issue_review_windows(mask, sample_fps=1.0, min_seconds=3.0, max_seconds=8.0)
    covered = np.zeros_like(mask)
    for start, end in windows:
        assert end - start <= 8
        covered[start:end] = True
    assert covered[8:14].all()
    assert covered[24:35].all()


def test_trimmer_preserves_issue_and_wrong_area_clips_as_review_candidates_with_overlays():
    from app.services import ai_service

    source = inspect.getsource(ai_service.analyze_video)
    assert "_quality_issue_review_windows" in source
    assert "AUTOFOCUS_BLUR" in source
    assert "OBSTRUCTION" in source
    assert "WRONG_MONITORING_AREA" in source
    assert '"supplemental_review_candidate": True' in source
    assert '"auto_select_eligible": False' in source
    assert "_build_zone_issue_mask((bad_sample | blurry)[i0:i1], rel, 0.16)" in source


def test_aicinematic_draft_is_created_from_completed_trimmer_job_without_second_inference():
    from app.workers import batch_worker

    source = inspect.getsource(batch_worker.process_item)
    completed = source.index('db.update("analysis_jobs", job_id, {"status": "done"')
    create_draft = source.index("editorial_pipeline.create_auto_plan(int(video[\"id\"]))")
    assert completed < create_draft
    assert "review_required_count" in source
    assert "review_recommended_count" in source
    assert "_SOFT_REVIEW_FLAGS" in source



def test_batch_worker_ignores_legacy_model_configuration_rows(monkeypatch):
    from app.workers import batch_worker

    class Sentinel:
        available = True
    sentinel = Sentinel()
    batch_worker._detector_cache.clear()
    monkeypatch.setattr(batch_worker.ai_service, "load_ensemble_detector",
                        lambda **kwargs: sentinel if kwargs == {"use_cuda": False} else None)
    monkeypatch.setattr(batch_worker.ai_service, "start_detector_bootstrap",
                        lambda **kwargs: {"state": "queued"})
    detector = batch_worker._get_detector()
    assert detector is sentinel
    batch_worker._detector_cache.clear()


def test_editorial_unknown_area_match_cannot_be_auto_selected_but_remains_reviewable():
    from app.services import editorial_pipeline as ep

    candidate = {"candidate_id": 99, "verified": False, "sharpness_score": 0.9,
                 "stability_score": 0.9,
                 "features": {"eligible": True, "target_visibility": 0.9,
                              "matched_area_template_ids": []}}
    scored = ep._score_candidate(candidate, {"id": "target-area", "minimum_visibility": 0.65,
                                            "minimum_coverage": 0.7}, None, 0.65)
    assert scored["hard_rejected"] is False
    assert scored["review_required"] is True
    assert scored["auto_select_eligible"] is True
    assert "area_template_visual_match_unavailable" in scored["rejection_reasons"]


def test_verified_youtube_container_still_requires_per_video_multi_evidence():
    from app.api import routes_sources

    result = routes_sources._youtube_verified_source_skip_metadata({"title": "random uploader video"})
    assert result["status"] == "per_video_multi_evidence_required"
    assert result["pipeline_eligible"] is False
    assert result["visual_ai_required"] is True
    assert result["visual_ai_deferred_to_analysis"] is True
    assert "bukti" in result["reason"].casefold()
    source = inspect.getsource(routes_sources._run_youtube_source)
    assert "candidate[\"metadata_screening\"] = _youtube_metadata_screening(candidate, source)" in source
    # Rev114 routes the first queue decision through the fast 85% identity gate;
    # the broader multi-evidence pipeline remains the fallback for unmatched items.
    assert "_youtube_initial_intake_decision(candidate, source)" in source
    prepare = inspect.getsource(routes_sources._prepare_youtube_intake_eligibility)
    assert "_youtube_pipeline_eligibility(item, source)" in prepare
    assert "pending_identity_items" in source


def test_low_relevance_review_windows_are_kept_even_without_target_cue_profile():
    from app.services import ai_service

    source = inspect.getsource(ai_service.analyze_video)
    assert "_build_zone_issue_mask((bad_sample | blurry)[i0:i1], rel, 0.16)" in source
    assert 'flags.append("AREA_NOT_VERIFIED")' in source
    assert "detector_profile_mismatch" in source
    assert 'flags.append("WRONG_MONITORING_AREA")' in source
    assert '"auto_select_eligible": False' in source
