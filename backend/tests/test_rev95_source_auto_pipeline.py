from pathlib import Path


def test_source_dashboard_selection_state_is_declared_before_use():
    root = Path(__file__).parents[2]
    js = (root / "frontend/public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")
    assert "const selectedYoutubeVideoKeys = new Set();" in js
    assert js.index("const selectedYoutubeVideoKeys = new Set();") < js.index("selectedYoutubeVideoKeys.has(key)")


def test_source_registration_forces_enabled_and_queues_per_video_discovery():
    root = Path(__file__).parents[2]
    source = (root / "backend/app/api/routes_sources.py").read_text(encoding="utf-8")
    assert 'settings["enabled"] = True' in source
    assert 'settings["auto_process"] = True' in source
    assert '"source_intake_policy" = "title_or_metadata_or_local_llm_or_positive_visual"' not in source
    assert 'settings["source_intake_policy"] = "title_node_or_title_drone_keyword_or_metadata_drone_keyword_or_name_or_local_llm_or_positive_visual"' in source
    assert 'public["source_saved"] = True' in source


def test_rev95_startup_reset_is_one_time_and_preserves_downloaded_media():
    root = Path(__file__).parents[2]
    source = (root / "backend/app/api/routes_sources.py").read_text(encoding="utf-8")
    training = (root / "backend/app/api/routes_training.py").read_text(encoding="utf-8")
    main = (root / "backend/app/main.py").read_text(encoding="utf-8")
    assert "reset_legacy_youtube_source_history_once" in source
    assert "downloaded_media_preserved" in source
    assert "reset_legacy_reference_import_history_once" in training
    assert "routes_sources.reset_legacy_youtube_source_history_once()" in main
    assert "routes_training.reset_legacy_reference_import_history_once()" in main


def test_source_only_export_provenance_and_hard_cut_policy_are_recorded():
    root = Path(__file__).parents[2]
    export = (root / "backend/app/services/export_service.py").read_text(encoding="utf-8")
    assert '"visual_enhancement_applied": False' in export
    assert '"crossfade_applied": bool(crossfade_report.get("joins"))' in export
    assert '"audio_crossfade_used": bool(crossfade_report.get("audio_crossfade_used"))' in export
    assert 'xfade=transition=fade' in export and 'acrossfade=' in export
    assert '"hard_concat"' in export
    assert "_concat_smooth" not in export
    assert '"frame_interpolation": False' in export
    assert '"object_manipulation": False' in export


def test_trimmer_bbox_overlay_uses_frame_synced_snapshots_and_guarded_interpolation():
    root = Path(__file__).parents[2]
    player = (root / "frontend/src/trimmer/components/VideoPlayer.jsx").read_text(encoding="utf-8")
    assert "function detectionAtTime(snapshots, time)" in player
    assert "requestVideoFrameCallback" in player
    assert "video.cancelVideoFrameCallback" in player
    assert "gap > 2.8" in player
    assert "distance > 0.22" in player
    assert "onLoadedMetadata" in player
    assert "onSeeking" in player and "onSeeked" in player
    assert "data-detection-count" in player
    # Old 4.5-second nearest-positive snapshots can leave stale boxes on screen.
    assert "distance <= 4.5" not in player


def test_transport_node_abbreviations_normalize_to_canonical_names():
    from app.services.monitoring_intelligence import _normalize_node
    assert _normalize_node("Pel. Merak") == "Pelabuhan Merak"
    assert _normalize_node("Sta. Gambir") == "Stasiun Gambir"
    assert _normalize_node("Jl. Tol Jakarta-Cikampek") == "Jalan Tol Jakarta-Cikampek"
    assert _normalize_node("RA. KM 57") == "Rest Area KM 57"


def test_source_cleanup_policy_is_terminal_only_and_does_not_delete_nonempty_sources():
    root = Path(__file__).parents[2]
    source = (root / "backend/app/api/routes_sources.py").read_text(encoding="utf-8")
    assert "removed_empty_after_all_videos_rejected_or_deleted" in source
    assert "def _maybe_remove_exhausted_source" in source
    assert 'source["seen_video_ids"]' in source
    assert "_maybe_remove_exhausted_source(cfg, source_id)" in source


def test_source_history_reset_clears_old_urls_once_and_preserves_new_entries(tmp_path, monkeypatch):
    import json
    from app.api import routes_sources

    config = {"youtube": {"sources": [{"source_id": "old"}], "videos": [{"video_id": "oldvideo"}],
                           "channels": [{"channel_id": "oldchannel"}], "node_keywords": ["Pel. Merak"]}}
    written = {}
    monkeypatch.setattr(routes_sources, "_root", lambda: tmp_path)
    monkeypatch.setattr(routes_sources, "_config", lambda: config)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: written.__setitem__(name, value))
    monkeypatch.setattr(routes_sources.db, "execute", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(routes_sources.db, "scalar", lambda *_args, **_kwargs: 0)
    result = routes_sources.reset_legacy_youtube_source_history_once()
    assert result["removed"]["sources"] == 1
    assert config["youtube"]["sources"] == []
    assert config["youtube"]["videos"] == []
    assert config["youtube"]["node_keywords"] == ["Pel. Merak"]
    assert result["downloaded_media_preserved"] is True
    config["youtube"]["sources"].append({"source_id": "new"})
    second = routes_sources.reset_legacy_youtube_source_history_once()
    assert second == result
    assert config["youtube"]["sources"] == [{"source_id": "new"}]


def test_source_save_persists_and_queues_new_playlist_even_if_form_enabled_is_false(monkeypatch):
    from app.api import routes_sources

    config = {"youtube": {"sources": [], "videos": [], "channels": [], "node_keywords": [],
                           "max_downloads_per_hour": 60}}
    writes = []
    monkeypatch.setattr(routes_sources, "_config", lambda: config)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: writes.append((name, value.copy())))
    monkeypatch.setattr(routes_sources, "_queue_source_initial_jobs",
                        lambda *_args, **_kwargs: {"metadata_queued": True, "identification_visual_queued": False})
    monkeypatch.setattr(routes_sources, "_source_public", lambda row: dict(row))
    monkeypatch.setattr(routes_sources, "_validate_media_mirror", lambda _body: (None, []))
    body = routes_sources.YouTubeSourceBody(
        source_url="https://www.youtube.com/playlist?list=PLRealExample98765",
        scope="playlist", enabled=False, auto_download_youtube=True, rights_confirmed=True,
    )
    result = routes_sources.save_youtube_source(body)
    assert result["source_saved"] is True
    assert result["metadata_queued_now"] is True
    assert result["enabled"] is True
    assert result["auto_process"] is True
    assert config["youtube"]["sources"][0]["metadata_status"] == "queued"


def test_optional_pretrained_models_require_explicit_operator_opt_in():
    root = Path(__file__).parents[2]
    main = (root / "backend/app/main.py").read_text(encoding="utf-8")
    block = main[main.index("def _start_optional_pretrained_models"):
                 main.index("def _reconcile_media_library")]
    assert 'DVP_ENABLE_OPTIONAL_NEURAL_BOOTSTRAP", "0"' in block
    assert "DVP_DISABLE_OPTIONAL_NEURAL" in block
    # The helper is kept for deliberate operator opt-in only; lifespan does not call it.
    assert main.count("_start_optional_pretrained_models(") == 1
    visual = (root / "backend/app/services/pretrained_visual_suite.py").read_text(encoding="utf-8")
    assert "def _optional_runtime_admission()" in visual
    assert "free_ram < 3.5" in visual and "cpu_load >= 75" in visual and "free_disk < 8.0" in visual


def test_trimmer_review_passes_live_detector_status_to_player_and_training_video_has_no_area_field():
    root = Path(__file__).parents[2]
    review = (root / "frontend/src/trimmer/pages/Review.jsx").read_text(encoding="utf-8")
    models = (root / "frontend/src/trimmer/pages/Models.jsx").read_text(encoding="utf-8")
    assert "detectionStatus={{ detector: res?.detector, available: Boolean(res?.detector_available) }}" in review
    assert 'label="Area / fokus (opsional)"' not in models
    assert 'label="Catatan video (opsional)"' in models
