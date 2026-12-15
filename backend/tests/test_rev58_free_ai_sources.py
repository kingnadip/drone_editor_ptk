from __future__ import annotations

import inspect
import json
from pathlib import Path


def test_verified_source_initial_jobs_skip_source_level_visual_identification(monkeypatch):
    from app.api import routes_sources

    cfg = {"youtube": {"sources": []}}
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda _sid: True)
    called = []
    monkeypatch.setattr(routes_sources, "_schedule_source_identification_scan",
                        lambda *_args, **_kwargs: called.append(True) or True)
    source = {"source_id": "trusted-1", "scope": "playlist", "source_verified_by_user": True,
              "metadata_status": "ready", "last_attempt_at": "already-started"}
    result = routes_sources._queue_source_initial_jobs(source)
    assert result["identification_visual_queued"] is False
    assert called == []


def test_verified_source_is_closed_container_and_does_not_fan_out_related_channels():
    source = inspect.getsource(__import__("app.api.routes_sources", fromlist=["_run_youtube_source"])._run_youtube_source)
    assert "related_sources_added = 0" in source
    assert "_register_related_channel_sources(cfg, source, accepted_source_items)" not in source


def test_single_video_route_is_queued_without_persistent_source_container():
    from app.api import routes_sources
    source = inspect.getsource(routes_sources.save_youtube_source)
    assert 'resolved_scope == "video"' in source
    assert '"one_shot_queued": True' in source
    assert '"source_saved": False' in source
    assert '"history_persisted": True' in source


def test_whatsapp_related_sources_register_streams_only():
    from app.api import routes_sources
    report_related = inspect.getsource(routes_sources._register_report_video_related_sources)
    assert 'scope="streams"' in report_related
    assert '"discover_channel_playlists": False' in report_related
    assert '"max_downloads_per_run": 25' in report_related
    assert "playlist URL present in the video metadata is intentionally ignored" in report_related


def test_hourly_download_target_is_not_a_hard_cap_and_per_run_queue_remains_bounded():
    from app.api import routes_sources
    fields = routes_sources.YouTubeSourceBody.model_fields
    assert fields["max_downloads_per_run"].default == 25
    assert fields["max_downloads_per_hour"].default == 0
    assert fields["target_downloads_per_hour"].default == 25
    assert any(getattr(rule, "ge", None) == 0 for rule in fields["max_downloads_per_hour"].metadata)
    assert any(getattr(rule, "ge", None) == 25 for rule in fields["target_downloads_per_hour"].metadata)
    assert any(getattr(rule, "ge", None) == 1 for rule in fields["max_downloads_per_run"].metadata)
    assert any(getattr(rule, "le", None) == 100 for rule in fields["max_downloads_per_run"].metadata)
    assert any(getattr(rule, "ge", None) == 5 for rule in fields["download_delay_seconds"].metadata)
    source = inspect.getsource(routes_sources._run_youtube_source)
    admission = inspect.getsource(routes_sources._download_youtube_authorized)
    assert "max(1, min(100, int(source.get(\"max_downloads_per_run\", 25))))" in source
    assert "min_gap = min(configured_gap, 5)" in admission
    assert "if cap > 0" in admission


def test_alert_service_persists_and_deduplicates_repeated_failures(tmp_path, monkeypatch):
    from app.services import alert_service
    monkeypatch.setattr(alert_service, "_ALERT_FILE", tmp_path / "alerts.json")
    first = alert_service.push_alert("download", "Download failed", "connection refused", dedupe_key="same")
    second = alert_service.push_alert("download", "Download still failed", "retry later", dedupe_key="same")
    rows = alert_service.list_alerts()
    assert first["id"] == second["id"]
    assert len(rows) == 1
    assert rows[0]["repeat_count"] == 2
    assert rows[0]["message"] == "retry later"


def test_analysis_queue_uses_bounded_default_retry():
    from app.services import ai_analysis_queue
    assert ai_analysis_queue._max_attempts() == 3


def test_rev58_model_manifest_has_no_gated_or_pytorch_default():
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "config" / "ai_model_manifest.json").read_text(encoding="utf-8"))
    assert manifest["policy"]["login_or_gated_model_required"] is False
    assert manifest["policy"]["no_pytorch_or_torchvision_bootstrap"] is False
    assert manifest["policy"]["pytorch_torchvision_optional_only"] is True
    assert manifest["policy"]["pretrained_runtime_auto_install_on_backend_start"] is False
    assert manifest["policy"]["pretrained_runtime_requires_login"] is False
    assert manifest["policy"]["pretrained_runtime_paid"] is False
    assert manifest["optional_pretrained_engines"][0]["id"] == "mobilenet_v3_small_imagenet1k"
    assert len(manifest["models"]) == 3
    assert manifest["models"][0]["id"] == "libre_rtdetrv4_s_coco"
    model = next(row for row in manifest["models"] if row["id"] == "nanodet_plus_coco_opencv_dnn")
    assert model["requires_login"] is False
    assert model["requires_api_key"] is False
    assert model["size_bytes"] == 3_800_954
    yolox = next(row for row in manifest["models"] if row["id"] == "opencv_zoo_yolox_s_coco_opencv_dnn")
    assert yolox["requires_login"] is False and yolox["requires_api_key"] is False
    assert yolox["checkpoint_license"].startswith("Apache-2.0")


def test_pretrained_torch_installer_is_auto_bootstrapped_to_short_path_runtime():
    root = Path(__file__).resolve().parents[2]
    legacy = (root / "scripts" / "ops" / "install_pretrained_vision.py").read_text(encoding="utf-8")
    assert "pretrained_visual_suite.start_auto_install()" in legacy
    assert "suite_status()" in legacy
    source = (root / "backend" / "app" / "services" / "pretrained_visual_suite.py").read_text(encoding="utf-8")
    assert "DVP_TORCH_SITE" in source
    assert "https://download.pytorch.org/whl/cpu" in source


def test_backend_source_paths_do_not_call_legacy_ai_installers():
    root = Path(__file__).resolve().parents[1]
    batch = (root / "app" / "workers" / "batch_worker.py").read_text(encoding="utf-8")
    assert "aerial_ai_suite.start_install" not in batch
    assert "places365_scene.analyze_candidates" not in batch
    assert "scene_waypoint_model" not in batch
    relevance = (root / "app" / "services" / "video_relevance.py").read_text(encoding="utf-8")
    assert "places365_scene" not in relevance
    assert "if False" not in relevance


def test_verified_youtube_source_enables_per_video_keyword_metadata_screening(monkeypatch):
    from app.api import routes_sources
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": ["Merak"]}}
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda _sid: True)
    monkeypatch.setattr(routes_sources, "_schedule_source_identification_scan", lambda *_a, **_k: True)
    monkeypatch.setattr(routes_sources, "_validate_media_mirror", lambda _body: ("", []))
    monkeypatch.setattr(routes_sources, "discover_youtube_source", lambda _settings: {"items": []})
    body = routes_sources.YouTubeSourceBody(
        source_url="https://www.youtube.com/playlist?list=PL1234567890", scope="auto",
        enabled=True, rights_confirmed=False, auto_download_youtube=False,
    )
    saved = routes_sources.save_youtube_source(body)
    assert saved["scope"] == "playlist"
    assert cfg["youtube"]["sources"][0]["source_verified_by_user"] is True
    # The source container itself is trusted; relevance is evaluated separately for every item.
    assert cfg["youtube"]["sources"][0]["metadata_screening_enabled"] is True
    assert cfg["youtube"]["sources"][0]["metadata_drone_only"] is False


def test_legacy_manual_youtube_sources_migrate_to_per_video_keyword_screening(monkeypatch):
    from app.api import routes_sources

    legacy_source = {
        "source_id": "legacy-manual", "scope": "streams",
        "source_url": "https://www.youtube.com/@example/streams",
        "metadata_screening_enabled": True, "metadata_drone_only": True,
        "require_node_match": True,
    }
    cfg = {"youtube": {"sources": [legacy_source], "videos": [], "max_downloads_per_hour": 20},
           "institution": {}, "folder": {}}
    writes = []
    monkeypatch.setattr(routes_sources, "_read_json", lambda _name, _default: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: writes.append((name, value)))
    migrated = routes_sources._config()
    row = migrated["youtube"]["sources"][0]
    assert row["source_verified_by_user"] is True
    assert row["metadata_drone_only"] is False
    assert row["require_node_match"] is False
    assert row["metadata_screening_enabled"] is True
    assert writes and writes[0][0] == "config.json"


def test_due_download_retry_bypasses_normal_source_discovery_interval(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app.api import routes_sources

    now = datetime.now(timezone.utc)
    due = (now - timedelta(seconds=1)).isoformat(timespec="seconds")
    future = (now + timedelta(minutes=5)).isoformat(timespec="seconds")
    queue = [
        {"source_id": "playlist-a", "queue_status": "retry_wait", "next_attempt_at": due},
        {"source_id": "playlist-b", "queue_status": "retry_wait", "next_attempt_at": due},
        {"source_id": "playlist-a", "queue_status": "download_preflight_retry", "next_attempt_at": future},
    ]
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default: queue if name == "youtube_download_queue.json" else default)
    assert routes_sources._source_has_due_youtube_retry("playlist-a", now) is True
    assert routes_sources._source_has_due_youtube_retry("playlist-b", now) is True
    assert routes_sources._source_has_due_youtube_retry("playlist-c", now) is False
    source = inspect.getsource(routes_sources._run_youtube_source)
    assert "_source_has_due_download_queue(source_id, now)" in source
    assert "skip_discovery = True" in source
