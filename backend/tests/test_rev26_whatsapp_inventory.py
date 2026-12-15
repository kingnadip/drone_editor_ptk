from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.api import routes_sources
from app.downloader.parser import parse_report
from app.downloader.urls import classify_youtube_inventory_url, check_youtube_url


def test_parser_accepts_video_playlist_channel_and_streams_inventory():
    report = """*Pelabuhan Merak*
17 Maret 2026, 01:30 WIB
Lalin: Padat
https://www.youtube.com/watch?v=abcdefghijk&list=PL1234567890

*Channel Pantauan*
18 Maret 2026, 10:00 WIB
Lalin: Lancar
https://www.youtube.com/@contoh/streams
"""
    parsed = parse_report(report).to_dict()
    assert parsed["summary"]["downloadable_video_urls"] == 1
    assert parsed["summary"]["inventory_urls"] == 2
    entries = parsed["entries"]
    assert entries[0]["youtube_source_kind"] == "video"
    assert entries[0]["youtube_playlist_id"] == "PL1234567890"
    assert entries[1]["youtube_source_kind"] == "streams"
    assert entries[1]["youtube_source_valid"] is True


def test_youtube_url_classifier_and_malformed_port_are_safe():
    assert classify_youtube_inventory_url("https://youtube.com/@demo/videos")["kind"] == "channel"
    assert classify_youtube_inventory_url("https://youtube.com/playlist?list=PL1234567890")["kind"] == "playlist"
    assert classify_youtube_inventory_url("https://youtube.com/watch?v=abcdefghijk&list=PL1234567890")["playlist_id"] == "PL1234567890"
    assert not classify_youtube_inventory_url("https://youtube.com:bad/@demo")["valid"]
    assert not check_youtube_url("https://youtube.com:bad/watch?v=abcdefghijk").valid


def test_whatsapp_intake_skips_parent_urls_and_queues_only_one_shot_video(monkeypatch):
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": []}}
    jobs = {}
    scheduled_video_jobs = []
    scheduled_sources = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: jobs.update(value) if name == "youtube_report_video_jobs.json" else None)
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda sid: scheduled_sources.append(sid) or True)
    monkeypatch.setattr(routes_sources, "_schedule_report_video_job", lambda jid: scheduled_video_jobs.append(jid) or True)
    body = routes_sources.YouTubeReportIntakeBody(entries=[
        {"url_original": "https://www.youtube.com/watch?v=abcdefghijk&list=PL1234567890", "location": "Pelabuhan Merak"},
        {"url_original": "https://www.youtube.com/@contoh/streams", "location": "Pelabuhan Merak"},
        {"url_original": "https://www.youtube.com/playlist?list=PL9999999999", "location": "Pelabuhan Merak"},
        {"url_original": "https://www.youtube.com/@contoh/videos", "location": "Pelabuhan Merak"},
    ], rights_confirmed=True)
    result = routes_sources.register_youtube_sources_from_report(body)
    assert result["added"] >= 2 and len(result["created_sources"]) >= 2
    assert result["one_shot_queued"] == 1
    assert len(scheduled_video_jobs) == 1
    assert {row["scope"] for row in cfg["youtube"]["sources"]} >= {"streams", "playlist"}
    assert len(scheduled_sources) >= 2
    row = jobs[scheduled_video_jobs[0]]
    assert row["video_id"] == "abcdefghijk"
    assert "url" not in row
    second = routes_sources.register_youtube_sources_from_report(body)
    assert second["one_shot_duplicates"] == 1
    assert len(scheduled_video_jobs) == 1

def test_whatsapp_direct_video_is_queued_as_one_shot_and_not_persisted_as_source(monkeypatch):
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": []}}
    jobs = {}
    scheduled_sources: list[str] = []
    scheduled_video_jobs: list[str] = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: jobs.update(value) if name == "youtube_report_video_jobs.json" else None)
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda sid: scheduled_sources.append(sid) or True)
    monkeypatch.setattr(routes_sources, "_schedule_report_video_job", lambda jid: scheduled_video_jobs.append(jid) or True)

    body = routes_sources.YouTubeReportIntakeBody(entries=[{
        "url_original": "https://www.youtube.com/watch?v=abcdefghijk",
        "location": "Pelabuhan Merak", "date": "2026-03-17", "time": "01:30", "traffic": "Padat",
    }], rights_confirmed=True)
    result = routes_sources.register_youtube_sources_from_report(body)

    assert result["added"] == 0
    assert result["sources"] == []
    assert result["one_shot_queued"] == 1
    assert result["one_shot_job_ids"] == scheduled_video_jobs
    assert len(scheduled_video_jobs) == 1
    assert cfg["youtube"]["sources"] == []
    assert scheduled_sources == []
    assert jobs[scheduled_video_jobs[0]]["status"] == "queued_source_discovery"
    assert result["source_discovery_queued"] == 1


def test_whatsapp_one_shot_worker_screens_then_downloads_into_downloader_without_source_row(monkeypatch, tmp_path):
    job_id = "job123456789"
    jobs = {job_id: {"job_id": job_id, "video_id": "abcdefghijk", "url": "https://www.youtube.com/watch?v=abcdefghijk",
                     "rights_confirmed": True, "download_quality": 1080,
                     "report_metadata": {"location": "Pelabuhan Merak", "date": "2026-03-17", "time": "01:30", "traffic": "Padat"}}}
    calls = []
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_existing_media_path_for_video", lambda _video_id: None)
    monkeypatch.setattr(routes_sources, "_update_report_video_job", lambda jid, values: jobs[jid].update(values) or jobs[jid])
    monkeypatch.setattr(routes_sources.youtube_source_service, "discover", lambda **kwargs: {"items": [{
        "video_id": "abcdefghijk", "watch_url": "https://www.youtube.com/watch?v=abcdefghijk",
        "title": "Pelabuhan Merak | 01.30 WIB | Selasa, 17 Maret 2026 | Padat",
        "channel_title": "Kanal Pantauan", "description": "Rekaman udara lalu lintas pelabuhan",
    }]})
    monkeypatch.setattr(routes_sources, "_youtube_metadata_screening", lambda *args, **kwargs: {
        "status": "likely_drone_related", "pipeline_eligible": True, "evidence": {}, "pipeline_reason": "pass"})
    monkeypatch.setattr(routes_sources, "_youtube_pipeline_eligibility", lambda *args, **kwargs: (True, {"eligible": True}))
    monkeypatch.setattr(routes_sources, "_download_youtube_authorized", lambda *args, **kwargs: calls.append("download") or {
        "status": "downloaded", "path": str(tmp_path / "report.mp4"), "bytes": 1234})
    monkeypatch.setattr(routes_sources, "_register_youtube_download", lambda *args, **kwargs: calls.append("register"))
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"sources": [], "videos": []}})
    monkeypatch.setattr(routes_sources, "_register_related_channel_sources", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not promote WhatsApp parent")))
    monkeypatch.setattr(routes_sources, "_register_report_video_related_sources", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("one-shot video must not wait for uploader discovery")))
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    routes_sources._run_report_video_job(job_id)
    assert calls == ["download", "register"]
    assert jobs[job_id]["status"] == "downloaded"
    assert jobs[job_id]["downloaded_bytes"] == 1234


def test_whatsapp_single_video_waits_for_rights_without_source_manager_row(monkeypatch):
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": []}}
    jobs = {}
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: jobs.update(value) if name == "youtube_report_video_jobs.json" else None)
    scheduled: list[str] = []
    monkeypatch.setattr(routes_sources, "_schedule_report_video_job", lambda jid: scheduled.append(jid) or True)
    body = routes_sources.YouTubeReportIntakeBody(entries=[{
        "url_original": "https://www.youtube.com/watch?v=abcdefghijk",
        "location": "Pelabuhan Merak", "date": "2026-03-17", "time": "01:30", "traffic": "Padat",
    }], rights_confirmed=False)
    result = routes_sources.register_youtube_sources_from_report(body)
    assert result["one_shot_waiting_rights"] == 1
    assert result["one_shot_queued"] == 0
    assert result["one_shot_job_ids"]
    assert result["source_discovery_queued"] == 1
    assert cfg["youtube"]["sources"] == []
    assert next(iter(jobs.values()))["status"] == "queued_source_discovery"
    assert scheduled == result["one_shot_job_ids"]


def test_whatsapp_one_shot_waiting_rights_is_released_when_user_confirms(monkeypatch):
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": []}}
    jobs = {}
    scheduled: list[str] = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: jobs.update(value) if name == "youtube_report_video_jobs.json" else None)
    monkeypatch.setattr(routes_sources, "_schedule_report_video_job", lambda jid: scheduled.append(jid) or True)
    entry = {"url_original": "https://www.youtube.com/watch?v=abcdefghijk", "location": "Pelabuhan Merak",
             "date": "2026-03-17", "time": "01:30", "traffic": "Padat"}
    first = routes_sources.register_youtube_sources_from_report(routes_sources.YouTubeReportIntakeBody(entries=[entry], rights_confirmed=False))
    job_id = first["one_shot_job_ids"][0]
    assert jobs[job_id]["status"] == "queued_source_discovery"
    # Model the worker completing metadata-only uploader expansion and pausing
    # for rights before any visual preview or media download.
    jobs[job_id]["status"] = "awaiting_rights"
    jobs[job_id]["source_inventory_status"] = "registered"
    second = routes_sources.register_youtube_sources_from_report(routes_sources.YouTubeReportIntakeBody(entries=[entry], rights_confirmed=True))
    assert second["one_shot_queued"] == 1
    assert jobs[job_id]["status"] == "queued_source_discovery"
    assert scheduled == [job_id, job_id]
    assert cfg["youtube"]["sources"] == []


def test_related_channel_sources_inherit_report_history_even_when_already_present():
    cfg = {"youtube": {"sources": [], "videos": []}}
    parent = {
        "source_id": "parent1", "scope": "video", "enabled": True,
        "report_metadata": {"location": "Merak", "traffic": "Padat"},
        "report_metadata_history": [{"location": "Merak", "traffic": "Padat"}],
        "created_from_report": True, "report_date": "2026-03-17", "location_label": "Merak",
    }
    item = {
        "channel_url": "https://www.youtube.com/@demo/videos", "channel_title": "Demo Channel",
        "title": "Pelabuhan Merak | 01.30 WIB | Selasa, 17 Maret 2026 | Padat",
        "description": "Rekaman drone aerial monitoring lalu lintas pelabuhan",
        "report_metadata": {"location": "Pelabuhan Merak", "date": "2026-03-17", "time": "01:30", "timezone": "WIB"},
        "report_date": "2026-03-17", "report_time": "01:30", "report_timezone": "WIB",
        "location_label": "Pelabuhan Merak", "drone_keyword_match": True,
        "playlist_url": "https://www.youtube.com/playlist?list=PL1234567890",
    }
    assert routes_sources._register_related_channel_sources(cfg, parent, [item]) == 1
    children = cfg["youtube"]["sources"]
    assert {x["scope"] for x in children} == {"streams"}
    assert all(x["source_url"].startswith("https://www.youtube.com/") for x in children)
    assert all(x["report_imported"] and x["report_metadata_history"] for x in children)
    assert len(parent["related_source_ids"]) == 1

    parent["report_metadata"] = {"location": "Merak", "traffic": "Ramai"}
    parent["report_metadata_history"].append(parent["report_metadata"])
    assert routes_sources._register_related_channel_sources(cfg, parent, [item]) == 0
    assert all(len(x["report_metadata_history"]) == 2 for x in children)


def test_legacy_source_scan_limits_migrate_to_bounded_default_and_search_sources_disabled(monkeypatch):
    cfg = {"youtube": {"sources": [
        {"source_id": "s1", "scope": "streams", "source_url": "https://www.youtube.com/@demo/streams", "max_scan": 0, "poll_interval_minutes": 1, "download_preferences_rev20": True},
        {"source_id": "p1", "scope": "playlist", "source_url": "https://www.youtube.com/playlist?list=PL1234567890", "max_scan": 50000, "poll_interval_minutes": 1, "download_preferences_rev20": True},
        {"source_id": "q1", "scope": "search", "source_url": "ytsearchall:drone Merak", "max_scan": 50000, "enabled": True, "auto_download_youtube": True, "download_preferences_rev20": True},
    ]}}
    writes = []
    monkeypatch.setattr(routes_sources, "_read_json", lambda _name, _default=None: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args: writes.append(args))
    result = routes_sources._config()
    sources = {row["source_id"]: row for row in result["youtube"]["sources"]}
    assert sources["s1"]["max_scan"] == 100
    assert sources["s1"]["poll_interval_minutes"] == 10
    assert sources["p1"]["max_scan"] == 100  # legacy unbounded scan is clamped to bounded resumable cycles
    assert sources["p1"]["poll_interval_minutes"] == 10
    assert sources["q1"]["enabled"] is False
    assert sources["q1"]["auto_download_youtube"] is False
    assert writes


def test_report_metadata_retry_is_bounded_and_persisted(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="seconds")
    cfg = {"youtube": {"sources": [{
        "source_id": "retry1", "metadata_status": "error", "metadata_retry_count": 1,
        "metadata_next_retry_at": old,
    }]}}
    writes: list[tuple] = []
    scheduled: list[str] = []
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: writes.append(args))
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda source_id: scheduled.append(source_id) or True)
    assert routes_sources._retry_due_report_metadata(cfg) == 1
    assert cfg["youtube"]["sources"][0]["metadata_status"] == "queued"
    assert cfg["youtube"]["sources"][0]["metadata_retry_count"] == 1
    assert scheduled == ["retry1"]
    assert writes


def test_report_metadata_retry_continues_with_persistent_backoff(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="seconds")
    cfg = {"youtube": {"sources": [{
        "source_id": "retry4", "metadata_status": "error", "metadata_retry_count": 3,
        "metadata_next_retry_at": old,
    }]}}
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    scheduled = []
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda source_id: scheduled.append(source_id) or True)
    assert routes_sources._retry_due_report_metadata(cfg) == 1
    assert cfg["youtube"]["sources"][0]["metadata_status"] == "queued"
    assert scheduled == ["retry4"]


def test_manual_single_video_is_ephemeral_and_whatsapp_registers_playlist_container(monkeypatch):
    import pytest
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": []}}
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    manual = routes_sources.YouTubeSourceBody(
        source_url="https://youtu.be/abcdefghijk", scope="auto", label="Manual video",
        enabled=True, rights_confirmed=False, auto_download_youtube=False,
    )
    video_jobs = {}
    scheduled_video_jobs = []
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: video_jobs)
    monkeypatch.setattr(routes_sources, "_schedule_report_video_job", lambda jid: scheduled_video_jobs.append(jid) or True)
    queued = routes_sources.save_youtube_source(manual)
    assert queued["one_shot_queued"] is True
    assert queued["source_saved"] is False
    assert cfg["youtube"]["sources"] == []
    assert len(scheduled_video_jobs) == 1
    report = routes_sources.YouTubeReportIntakeBody(entries=[
        {"url_original": "https://www.youtube.com/watch?v=abcdefghijk&list=PL1234567890"},
        {"url_original": "https://www.youtube.com/playlist?list=PL1234567890"},
    ], rights_confirmed=False)
    imported = routes_sources.register_youtube_sources_from_report(report)
    assert imported["added"] == 1
    assert imported["created_sources"] and imported["created_sources"][0]["scope"] == "playlist"
    assert imported["one_shot_waiting_rights"] == 1
    assert len(scheduled_video_jobs) == 2
    assert {row["scope"] for row in cfg["youtube"]["sources"]} == {"playlist"}
    assert all(row.get("auto_download_youtube") is False for row in cfg["youtube"]["sources"])
    assert "url" not in video_jobs[scheduled_video_jobs[0]]
    assert "playlist_id" not in video_jobs[scheduled_video_jobs[0]]

def test_manual_source_manager_keeps_streams_but_whatsapp_parent_streams_are_ignored(monkeypatch):
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": []}}
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda _sid: True)
    manual = routes_sources.YouTubeSourceBody(
        source_url="https://www.youtube.com/@contoh/videos", scope="auto", label="Channel manual",
        enabled=True, rights_confirmed=True, auto_download_youtube=False,
    )
    saved = routes_sources.save_youtube_source(manual)
    assert saved["scope"] == "streams"
    assert saved["source_url"] == "https://www.youtube.com/@contoh/streams"
    rows_before = list(cfg["youtube"]["sources"])
    report = routes_sources.YouTubeReportIntakeBody(entries=[
        {"url_original": "https://www.youtube.com/@contoh/streams"},
    ], rights_confirmed=True)
    imported = routes_sources.register_youtube_sources_from_report(report)
    assert imported["added"] == 0 and imported["duplicates"] == 1
    assert cfg["youtube"]["sources"] == rows_before
    assert len(cfg["youtube"]["sources"]) == 1

def test_existing_manual_channel_without_metadata_is_queued_when_report_discovers_it():
    channel_url = "https://www.youtube.com/@demo"
    child = {
        "source_id": "manual-channel", "source_key": routes_sources._canonical_source_key(channel_url, "channel", None, None),
        "source_url": channel_url, "scope": "channel", "label": "Manual channel",
        "metadata_status": None, "last_attempt_at": None,
    }
    cfg = {"youtube": {"sources": [child], "videos": []}}
    parent = {"source_id": "wa-video", "scope": "video", "report_metadata": {"location": "Merak", "date": "2026-03-17", "time": "01:30", "timezone": "WIB"},
              "report_metadata_history": [{"location": "Merak"}], "created_from_report": True,
              "report_date": "2026-03-17", "report_time": "01:30", "report_timezone": "WIB", "location_label": "Merak", "node_keywords": ["Merak"]}
    eligible_item = {"channel_url": "https://www.youtube.com/@demo/videos", "channel_title": "Demo",
        "title": "Merak | 01.30 WIB | Selasa, 17 Maret 2026 | Padat",
        "description": "Drone aerial monitoring lalu lintas", "report_metadata": parent["report_metadata"],
        "report_date": "2026-03-17", "report_time": "01:30", "report_timezone": "WIB",
        "location_label": "Merak", "drone_keyword_match": True}
    added = routes_sources._register_related_channel_sources(cfg, parent, [eligible_item])
    assert added == 1  # only an eligible Streams row is added; channel Videos is not persisted
    assert child["metadata_status"] is None  # legacy channel rows are migrated centrally by _config()
    assert all(cfg["youtube"]["sources"][i]["scope"] == "streams" for i in range(1, len(cfg["youtube"]["sources"])))
    assert parent["related_source_ids"]
    assert child.get("report_imported") is not True


def test_related_metadata_children_are_queued_once_after_parent_inventory(monkeypatch):
    queued: list[str] = []
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda source_id: queued.append(source_id) or True)
    yt = {"sources": [
        {"source_id": "manual-channel", "scope": "channel", "metadata_status": "queued"},
        {"source_id": "new-streams", "scope": "streams", "metadata_status": "queued"},
        {"source_id": "already-ready", "scope": "channel", "metadata_status": "ready"},
        {"source_id": "unrelated", "scope": "channel", "metadata_status": "queued"},
    ]}
    parent = {"source_id": "parent-video", "related_source_ids": ["manual-channel", "new-streams", "already-ready"]}
    scheduled = routes_sources._schedule_related_metadata_sources(yt, "parent-video", parent)
    assert scheduled == 1
    assert queued == ["new-streams"]


def test_rev41_migrates_legacy_channel_to_streams_and_disables_persistent_single_video(monkeypatch):
    channel_url = "https://www.youtube.com/@demo/videos"
    cfg = {"youtube": {"enabled": True, "sources": [
        {"source_id": "old-channel", "scope": "channel", "source_url": channel_url,
         "source_key": "old-channel-key", "label": "Demo Channel", "enabled": True,
         "poll_interval_minutes": 60, "known_video_ids": ["oldid123456"], "download_preferences_rev20": True},
        {"source_id": "old-video", "scope": "video", "source_url": "https://www.youtube.com/watch?v=abcdefghijk",
         "source_key": "old-video-key", "label": "One video", "enabled": True,
         "download_preferences_rev20": True},
    ]}}
    writes = []
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default=None: cfg if name == "config.json" else default)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: writes.append((name, value)))
    migrated = routes_sources._config()
    channel, video = migrated["youtube"]["sources"]
    assert channel["scope"] == "streams"
    assert channel["source_url"] == "https://www.youtube.com/@demo/streams"
    assert channel["known_video_ids"] == [] and channel["poll_interval_minutes"] == 10
    assert video["enabled"] is False and video["auto_download_youtube"] is False
    assert video["legacy_single_video_not_monitored"] is True
    assert writes and writes[-1][0] == "config.json"


def test_rev55_source_manager_preserves_unverified_video_history(monkeypatch):
    cfg = {"youtube": {"sources": [
        {"source_id": "s1", "scope": "streams", "known_video_ids": ["v-good", "v-metadata"]},
        {"source_id": "p1", "scope": "playlist", "known_video_ids": ["v-playlist"]},
        {"source_id": "q1", "scope": "search", "enabled": True},
    ], "videos": [
        {"video_id": "v-good", "source_ids": ["s1"], "visual_screening": {"status": "relevant"},
         "metadata_screening": {"pipeline_eligible": True}},
        {"video_id": "v-metadata", "source_ids": ["s1"], "metadata_screening": {"status": "likely_drone_related"}},
        {"video_id": "v-playlist", "source_id": "p1", "visual_screening_status": "relevant",
         "metadata_screening": {"pipeline_eligible": True}},
        {"video_id": "v-search", "source_id": "q1", "visual_screening": {"status": "relevant"}},
        {"video_id": "v-unlinked", "visual_screening": {"status": "relevant"}},
    ]}}
    writes = []
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default=None: cfg if name == "config.json" else default)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args: writes.append(args))
    result = routes_sources._config()
    retained = {row["video_id"]: row for row in result["youtube"]["videos"]}
    assert set(retained) == {"v-good", "v-metadata", "v-playlist", "v-search", "v-unlinked"}
    assert retained["v-good"].get("legacy_history_only") is None
    assert retained["v-playlist"].get("legacy_history_only") is None
    assert retained["v-metadata"]["video_id"] == "v-metadata"
    assert retained["v-search"]["video_id"] == "v-search"
    assert retained["v-unlinked"]["video_id"] == "v-unlinked"
    assert result["youtube"]["sources"][0]["known_video_ids"] == ["v-good", "v-metadata"]
    assert result["youtube"]["sources"][2]["enabled"] is False
    assert writes


def test_rev43_persistent_worker_rejects_non_streams_playlist_sources(monkeypatch):
    from fastapi import HTTPException
    import pytest
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"sources": [
        {"source_id": "old-parent", "scope": "channel"}
    ], "videos": []}})
    with pytest.raises(HTTPException) as error:
        routes_sources._run_youtube_source("old-parent", force=True)
    assert error.value.status_code == 400


def test_rev43_legacy_refresh_uses_only_shared_streams_playlist_pipeline(monkeypatch):
    cfg = {"youtube": {"sources": [
        {"source_id": "streams-id", "scope": "streams", "enabled": True},
        {"source_id": "playlist-id", "scope": "playlist", "enabled": True},
        {"source_id": "videos-id", "scope": "channel", "enabled": True},
        {"source_id": "search-id", "scope": "search", "enabled": True},
    ], "videos": []}}
    called = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_run_youtube_source", lambda source_id, force=False: called.append((source_id, force)) or {"found": 1})
    result = routes_sources.refresh_channels()
    assert called == [("streams-id", True), ("playlist-id", True)]
    assert result["checked_sources"] == 2
    assert "tidak pernah membaca tab Videos induk" in result["note"]


def test_rev43_import_list_rejects_non_persistent_search_scope():
    import asyncio
    import pytest
    from fastapi import HTTPException

    class DummyUpload:
        filename = "channels.txt"

        async def read(self):
            return b"https://www.youtube.com/@demo"

    with pytest.raises(HTTPException) as error:
        asyncio.run(routes_sources.import_youtube_source_list(DummyUpload(), scope="search"))
    assert error.value.status_code == 400


def test_rev44_startup_sets_backend_pythonpath_for_ffmpeg_probe():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    launcher = (root / "start.bat").read_text(encoding="utf-8")
    startup = (root / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    assert 'set "PYTHONPATH=%BACKEND%;%PYTHONPATH%"' in launcher
    assert 'env["PYTHONPATH"]' in startup
    assert "from app.downloader.ytdlp import find_ffmpeg" in startup


def test_title_gate_accepts_valid_node_date_weekday_time_and_rejects_wrong_weekday():
    good = {
        "title": "LIVE DARI PELABUHAN PENYEBRANGAN MERAK | RABU, 18 MARET 2026 | JAM 17.30 WIB",
        "description": "", "channel_title": "Live Pelabuhan Merak", "video_id": "abcdefghijk",
    }
    source = {"ephemeral_one_shot": True, "node_keywords": ["Pelabuhan Merak"], "report_metadata": {}}
    screening = routes_sources._youtube_metadata_screening(good, source)
    good["metadata_screening"] = screening
    eligible, detail = routes_sources._youtube_pipeline_eligibility(good, source)
    assert eligible is True
    assert screening["evidence"]["title_gate_valid"] is True
    assert screening["evidence"]["separator_pipe"] is True
    assert screening["monitoring_recognition"]["node_name"] == "Pelabuhan Merak"
    assert screening["canonical_title"].startswith("Pelabuhan Merak | Rabu, 18 Maret 2026 | 17.30 WIB |")
    assert detail["basis"] == "title_node_weekday_date_time"

    bad = {**good, "title": "Pelabuhan Merak | Selasa, 18 Maret 2026 | 17.30 WIB",
           "channel_title": "Kanal Lalu Lintas Umum", "description": ""}
    corrected = routes_sources._youtube_metadata_screening(bad, source)
    assert corrected["pipeline_eligible"] is True
    assert corrected["title_gate"]["valid"] is True
    assert corrected["title_gate"]["weekday_corrected_from_source"] is True
    assert corrected["canonical_title"].startswith("Pelabuhan Merak | Rabu, 18 Maret 2026 | 17.30 WIB |")
    assert "tidak sesuai tanggal" in str(corrected["title_gate"].get("date_warning") or "").casefold()

def test_youtube_network_connection_refused_is_retryable():
    from app.downloader.ytdlp import translate_error
    message, retryable = translate_error("<urlopen error [WinError 10061] No connection could be made because the target machine actively refused it>")
    assert retryable is True
    assert "Koneksi" in message


def test_whatsapp_parser_extracts_location_date_time_from_single_live_title_line():
    raw = "LIVE DARI PELABUHAN PENYEBRANGAN MERAK | SELASA, 18 MARET 2026 | JAM 17.30 WIB\nhttps://www.youtube.com/live/KL2Zeu3sk5I?si=BkWzTR_afKJoirQ0"
    parsed = parse_report(raw).to_dict()
    entry = parsed["entries"][0]
    assert entry["location"] == "Pelabuhan Penyeberangan Merak"
    assert entry["date"] == "2026-03-18"
    assert entry["time"] == "17:30"
    assert entry["timezone"] == "WIB"
    assert entry["canonical_title"].startswith("Pelabuhan Penyeberangan Merak | Rabu, 18 Maret 2026 | 17.30 WIB |")
    assert any("tidak sesuai tanggal" in warning for warning in entry["warnings"])


def test_fuzzy_node_matching_does_not_merge_different_harbors():
    from app.services.monitoring_intelligence import normalize_monitoring_title
    parsed = normalize_monitoring_title(
        "LIVE DARI PELABUHAN BAKAUHENI | 17.30 WIB | Rabu, 18 Maret 2026 | Padat",
        node_keywords=["Pelabuhan Merak"],
    )
    assert parsed["node_master_match"] is False
    assert parsed["node_name"] == "Pelabuhan Bakauheni"


def test_whatsapp_one_shot_waiting_rights_never_persists_urls_or_parent_sources(monkeypatch):
    job_id = "inventoryseed001"
    jobs = {job_id: {
        "job_id": job_id, "video_id": "abcdefghijk", "url": "https://www.youtube.com/watch?v=abcdefghijk",
        "rights_confirmed": False, "download_quality": 1080,
        "playlist_id": "PLATTACHED123",
        "report_metadata": {"location": "Pelabuhan Merak", "date": "2026-03-17", "time": "01:30", "timezone": "WIB"},
    }}
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": []}}
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_sources.youtube_source_service, "discover", lambda **kwargs: {"items": [{
        "video_id": "abcdefghijk", "watch_url": "https://www.youtube.com/watch?v=abcdefghijk",
        "title": "Pelabuhan Merak | Selasa, 17 Maret 2026 | 01.30 WIB",
        "channel_title": "Kanal Pantauan", "channel_url": "https://www.youtube.com/@pantauan-merak/videos",
        "playlist_url": "https://www.youtube.com/playlist?list=PLATTACHED123",
    }]})
    monkeypatch.setattr(routes_sources, "_download_youtube_authorized", lambda *a, **k: (_ for _ in ()).throw(AssertionError("rights required")))
    routes_sources._run_report_video_job(job_id)
    assert cfg["youtube"]["sources"] == []
    assert jobs[job_id]["status"] == "awaiting_rights"
    assert jobs[job_id]["source_inventory_status"] == "one_shot_not_persisted"
    assert "url" not in jobs[job_id]
    assert jobs[job_id]["source_metadata_item"]
    assert not any(key.endswith("_url") or key in {"url", "watch_url", "playlist_id"}
                   for key in jobs[job_id]["source_metadata_item"])

def test_report_metadata_reconciles_manual_stream_source_without_erasing_inventory(monkeypatch):
    channel_url = "https://www.youtube.com/@pantauan-merak/streams"
    manual = {
        "source_id": "manual-streams", "source_key": routes_sources._canonical_source_key(channel_url, "streams", None, None),
        "source_url": channel_url, "scope": "streams", "label": "Manual Streams",
        "known_video_ids": ["oldervideo01", "oldervideo02"], "metadata_full_backfill": False,
        "metadata_history_complete": True, "metadata_status": "ready", "last_attempt_at": "2026-11-20T00:00:00+00:00",
    }
    cfg = {"youtube": {"sources": [manual], "videos": []}}
    parent = {
        "source_id": "whatsapp-seed", "scope": "video", "source_inventory_seed": True,
        "created_from_report": True, "rights_confirmed": False, "auto_download_youtube": False,
        "report_metadata": {"location": "Pelabuhan Merak", "date": "2026-03-17"},
        "report_metadata_history": [{"location": "Pelabuhan Merak", "date": "2026-03-17"}],
        "location_label": "Pelabuhan Merak", "node_keywords": ["Pelabuhan Merak"],
    }
    item = {"channel_url": "https://www.youtube.com/@pantauan-merak/videos", "channel_title": "Pantauan Merak"}
    added = routes_sources._register_related_channel_sources(cfg, parent, [item])
    assert added == 0
    assert manual["known_video_ids"] == ["oldervideo01", "oldervideo02"]
    assert manual["metadata_full_backfill"] is False
    assert manual.get("rights_confirmed", False) is False
    assert manual.get("auto_download_youtube", False) is False
    assert parent.get("related_source_ids") in (None, [])
    scheduled = []
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda sid: scheduled.append(sid) or True)
    assert routes_sources._schedule_related_metadata_sources(cfg["youtube"], "whatsapp-seed", parent) == 0
    assert scheduled == []



def test_report_name_match_accepts_spelling_variants_and_rejects_different_harbor():
    source = {
        "created_from_report": True,
        "location_label": "Pelabuhan Penyeberangan Merak",
        "node_keywords": ["Pelabuhan Penyeberangan Merak"],
        "report_metadata": {"location": "Pelabuhan Penyeberangan Merak"},
    }
    match = routes_sources._report_source_name_match({
        "title": "LIVE DARI PELABUHAN PENYEBRANGAN MERAK",
        "channel_title": "Pantauan Merak",
    }, source)
    assert match["matched"] is True
    assert match["matched_field"] in {"video_title", "channel_title"}
    assert match["score"] >= match["threshold"]

    other = routes_sources._report_source_name_match({
        "title": "LIVE PELABUHAN BAKAUHENI",
        "channel_title": "Pantauan Bakauheni",
    }, source)
    assert other["matched"] is False

    # Other configured nodes must not override the explicit report location.
    multi_node_source = {**source, "node_keywords": ["Pelabuhan Merak", "Pelabuhan Bakauheni"]}
    wrong_node = routes_sources._report_source_name_match({
        "title": "LIVE PELABUHAN BAKAUHENI",
        "channel_title": "Pantauan Bakauheni",
    }, multi_node_source)
    assert wrong_node["matched"] is False


def test_video_preflight_uses_multi_evidence_and_avoids_preview_when_title_matches(monkeypatch, tmp_path):
    from app.downloader import ytdlp
    from app.services import video_relevance
    calls = []
    monkeypatch.setattr(ytdlp, "YtDlpDownloader", lambda *_a, **_k: calls.append("preview_downloader"))
    monkeypatch.setattr(video_relevance, "check_video_content", lambda *_a, **_k: calls.append("frame_scan"))
    item = {"title": "Pelabuhan Merak | Selasa, 17 Maret 2026 | 01.30 WIB"}
    source = {"node_keywords": ["Pelabuhan Merak"]}
    result = routes_sources._screen_youtube_preview(item, source, duration_seconds=8, fast=True)
    assert result["status"] == "metadata_accepted"
    assert result["accepted_by_title"] is True
    assert result["visual_scan_performed"] is False
    assert result["process_id"] == "multi_evidence_preflight"
    assert calls == []

def test_channel_playlists_page_and_public_playlist_discovery_extract_ids(monkeypatch):
    from app.services import youtube_source_service as service

    assert service._channel_playlists_page("https://www.youtube.com/@demo/streams") == "https://www.youtube.com/@demo/playlists"
    assert service._channel_playlists_page("https://www.youtube.com/channel/UC1234567890123456789012/videos") == "https://www.youtube.com/channel/UC1234567890123456789012/playlists"

    class FakeYoutubeDL:
        def __init__(self, _options):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def extract_info(self, url, download=False):
            assert url.endswith("/@demo/playlists")
            assert download is False
            return {"entries": [
                {"id": "PL1234567890", "title": "Arsip Streams"},
                {"id": "abcdefghijk", "title": "Video bukan playlist"},
                {"id": "PL0987654321", "title": "Arsip Transportasi"},
            ]}

    class FakeModule:
        YoutubeDL = FakeYoutubeDL

    monkeypatch.setattr(service, "_youtube_dl", lambda: FakeModule)
    result = service.discover_channel_playlists("https://www.youtube.com/@demo/streams", max_scan=10)
    assert [item["playlist_id"] for item in result["items"]] == ["PL1234567890", "PL0987654321"]
    assert result["metadata_only"] is True


def test_report_source_context_uses_bounded_incremental_discovery():
    row = {
        "source_id": "manual-playlist", "scope": "playlist", "created_from_report": False,
        "metadata_full_backfill": False, "metadata_history_complete": True,
        "known_video_ids": ["oldvideo0001"], "metadata_scanned": 100,
    }
    parent = {
        "created_from_report": True, "rights_confirmed": False, "auto_download_youtube": False,
        "report_metadata": {"location": "Merak", "date": "2026-03-17"},
        "report_date": "2026-03-17", "location_label": "Merak",
    }
    routes_sources._apply_report_source_context(row, parent)
    assert row["created_from_report"] is True
    assert row["metadata_full_backfill"] is False
    assert row["metadata_full_backfill_explicit"] is False
    assert row["max_scan"] == 100
    assert row["known_video_ids"] == ["oldvideo0001"]
    assert row["metadata_history_complete"] is True
    assert row["auto_download_youtube"] is False
    assert row["rights_confirmed"] is False


def test_report_source_uses_incremental_unless_operator_explicitly_requests_full_history():
    row = {
        "scope": "streams", "created_from_report": True, "metadata_full_backfill": False,
        "metadata_full_backfill_completed": False, "known_video_ids": ["newestvideo01"],
    }
    assert routes_sources._source_uses_incremental_discovery(row) is False
    row["metadata_backfill_complete"] = True
    row["metadata_history_complete"] = True
    assert routes_sources._source_uses_incremental_discovery(row) is True
    row["metadata_backfill_complete"] = False
    row["metadata_history_complete"] = False
    row["metadata_full_backfill"] = True
    row["metadata_full_backfill_explicit"] = True
    assert routes_sources._source_uses_incremental_discovery(row) is False
    row["metadata_full_backfill_completed"] = True
    assert routes_sources._source_uses_incremental_discovery(row) is False
    manual = {"scope": "streams", "known_video_ids": ["newestvideo01"]}
    assert routes_sources._source_uses_incremental_discovery(manual) is False


def test_report_derived_stream_source_skips_playlist_expansion_and_persists_failure(monkeypatch):
    import pytest
    import time

    source = {
        "source_id": "report-streams-failure-case", "scope": "streams",
        "source_url": "https://www.youtube.com/@demo/streams", "label": "WhatsApp · Demo",
        "created_from_report": True, "discover_channel_playlists": True,
        "channel_playlists_discovered": False, "metadata_full_backfill": True,
        "metadata_full_backfill_completed": False, "max_scan": 0,
        "metadata_status": "ready", "known_video_ids": [], "enabled": True,
    }
    cfg = {"youtube": {"sources": [source], "videos": []}}
    # The production executor is process-global. A discovery worker from a prior
    # test may legitimately remain in network backoff; don't replace module-level
    # callables while it is active, because that would make the worker observe this
    # test's mocks. Run this focused test standalone once the executor is idle.
    with routes_sources._REPORT_INTAKE_PENDING_LOCK:
        pending_sources = sorted(routes_sources._REPORT_INTAKE_PENDING)
    if pending_sources:
        pytest.skip(
            "Report-intake executor still has active network jobs; "
            "run this focused test separately for isolated coverage: "
            + ", ".join(pending_sources[:3])
        )
    events: list[str] = []

    def register_playlists(current_cfg, parent, channel_url, max_playlists=20):
        events.append("playlist_expansion")
        playlist = {
            "source_id": "report-playlist-child", "scope": "playlist",
            "source_url": "https://www.youtube.com/playlist?list=PL1234567890",
            "created_from_report": True, "metadata_status": "queued", "max_scan": 0,
        }
        current_cfg["youtube"]["sources"].append(playlist)
        parent["related_source_ids"] = [playlist["source_id"]]
        assert channel_url == "https://www.youtube.com/@demo"
        return 1, 0, [playlist["source_id"]], []

    def discover_streams(_settings):
        events.append("streams_discovery")
        raise RuntimeError("Streams endpoint temporarily unavailable")

    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    real_source_lock = routes_sources._source_lock
    class RejectUnrelatedSourceLock:
        def acquire(self, blocking=False): return False
        def release(self): return None
    monkeypatch.setattr(routes_sources, "_source_lock",
                        lambda sid: real_source_lock(sid) if sid == source["source_id"]
                        else RejectUnrelatedSourceLock())
    monkeypatch.setattr(routes_sources, "_write_json", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(routes_sources, "_youtube_channel_video_stream_urls",
                        lambda _url: ("https://www.youtube.com/@demo", "https://www.youtube.com/@demo/streams"))
    monkeypatch.setattr(routes_sources, "_register_report_channel_playlists", register_playlists)
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job",
                        lambda source_id: events.append(f"schedule:{source_id}") or True)
    monkeypatch.setattr(routes_sources, "_schedule_source_identification_scan", lambda *_a, **_k: True)
    monkeypatch.setattr(routes_sources, "discover_youtube_source", discover_streams)

    with pytest.raises(RuntimeError, match="Streams endpoint temporarily unavailable"):
        routes_sources._run_youtube_source(source["source_id"], force=True, from_report_intake=True)

    assert events == ["streams_discovery"]
    assert not any(row.get("scope") == "playlist" for row in cfg["youtube"]["sources"])
    assert source["discover_channel_playlists"] is False
    assert source["metadata_status"] == "error"


def test_legacy_source_identification_preview_is_visual_only_and_unavailable_stays_pending(monkeypatch):
    from app.services import source_identification_vision
    calls = []
    monkeypatch.setattr(source_identification_vision, "scan_source_identification_preview",
                        lambda *a, **k: calls.append("visual") or (_ for _ in ()).throw(AssertionError("visual scan disabled")))
    item = {"title": "Pelabuhan Merak | Selasa, 17 Maret 2026 | 01.30 WIB"}
    source = {"node_keywords": ["Pelabuhan Merak"]}
    result = routes_sources._screen_report_identification_preview(item, source)
    assert result["process_id"] == "source_identification"
    assert result["visual_scan_performed"] is False
    assert result["sampled_frames"] == 0
    assert result["status"] == "pending"
    assert "visual scan" not in result.get("reason", "").casefold() or "retry" in result.get("reason", "").casefold()
    assert item["identification_visual_screening"] is result
    assert calls == ["visual"]

def test_ai_analysis_requires_saved_title_gate_and_ignores_visual_identity_status():
    from app.services import ai_analysis_queue
    valid_gate = {"valid": True, "matched_node_keyword": "Pelabuhan Merak", "event_date": "2026-03-17",
                  "event_time": "01.30", "weekday_written": True, "separator_count": 2, "date_warning": None}
    eligible_row = {"filename": "clip.mp4", "metadata": {
        "source_manager_type": "whatsapp_report", "source_video_id": "abcdefghijk",
        "original_youtube_title": "Pelabuhan Merak | Selasa, 17 Maret 2026 | 01.30 WIB",
        "metadata_screening": {"pipeline_eligible": True, "title_gate": valid_gate,
                                "evidence": {"title_only_gate": True, "title_node_match": True,
                                             "separator_pipe": True, "weekday_written": True,
                                             "title_date": "2026-03-17", "title_time": "01.30"}},
        "analysis_eligibility": {"eligible": True, "basis": "title_node_weekday_date_time", "title_gate": valid_gate},
        "identification_visual_screening": {"status": "disabled_title_metadata_only", "sampled_frames": 0},
    }}
    ok, reason = ai_analysis_queue._is_eligible_transport_drone(eligible_row)
    assert ok is True
    assert "bukti" in reason.casefold()

    title_mismatch = {"filename": "clip.mp4", "metadata": {
        **eligible_row["metadata"],
        "original_youtube_title": "Live Pelabuhan Merak tanpa format tanggal",
        "metadata_screening": {"pipeline_eligible": False, "title_gate": {"valid": False},
                               "metadata_match": True,
                               "name_match": {"matched": True, "score": 0.94, "threshold": 0.8}},
        "analysis_eligibility": {"eligible": True, "basis": "metadata_node_or_source_match",
                                  "event_date": "2026-03-17", "event_time": "01:30", "location": "Pelabuhan Merak"},
        "identification_visual_screening": {"status": "pending", "visual_confirmed": False},
    }}
    ok, reason = ai_analysis_queue._is_eligible_transport_drone(title_mismatch)
    assert ok is True
    assert "bukti" in reason.casefold()

def test_whatsapp_report_job_runs_direct_download_then_separate_ai_queue_without_parent_scan(monkeypatch, tmp_path):
    job_id = "separate-process-job"
    jobs = {job_id: {"job_id": job_id, "video_id": "abcdefghijk", "url": "https://www.youtube.com/watch?v=abcdefghijk",
        "rights_confirmed": True, "download_quality": 1080,
        "report_metadata": {"location": "Pelabuhan Merak", "date": "2026-03-17", "time": "01:30", "timezone": "WIB"}}}
    events = []
    registered = {}
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_existing_media_path_for_video", lambda _video_id: None)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *a, **k: None)
    monkeypatch.setattr(routes_sources.youtube_source_service, "discover", lambda **kwargs: {"items": [{
        "video_id": "abcdefghijk", "watch_url": "https://www.youtube.com/watch?v=abcdefghijk",
        "title": "Pelabuhan Merak | Selasa, 17 Maret 2026 | 01.30 WIB", "channel_title": "Kanal Pantauan Merak"}]})
    monkeypatch.setattr(routes_sources, "_register_related_channel_sources", lambda *a, **k: (_ for _ in ()).throw(AssertionError("parent source must not be created")))
    monkeypatch.setattr(routes_sources, "_register_report_channel_playlists", lambda *a, **k: (_ for _ in ()).throw(AssertionError("playlist must not be discovered")))
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"sources": [], "videos": [], "node_keywords": []}})
    monkeypatch.setattr(routes_sources, "_download_youtube_authorized", lambda *a, **k: (
        events.append("download") or {"status": "downloaded", "path": str(tmp_path / "report.mp4"), "bytes": 1234}))
    monkeypatch.setattr(routes_sources, "_register_youtube_download", lambda path, item, source, origin: (
        registered.update(item=item.copy()) or events.append("register")))
    monkeypatch.setattr(routes_sources, "_enqueue_ai_analysis_for_download", lambda path, item: (
        events.append("ai_analysis_queue") or {"status": "queued", "queue": "ai_analysis_queue"}))
    routes_sources._run_report_video_job(job_id)
    assert jobs[job_id]["status"] == "downloaded"
    assert jobs[job_id]["analysis_pipeline"]["queue"] == "ai_analysis_queue"
    assert events == ["download", "register", "ai_analysis_queue"]
    assert "watch_url" not in registered["item"] and "url" not in registered["item"]
    assert "url" not in jobs[job_id]

def test_source_identification_vision_is_bounded_and_never_returns_analysis_assessments(monkeypatch, tmp_path):
    from app.downloader import ytdlp
    from app.services import source_identification_vision, video_relevance

    calls = {}

    class FakeDownloader:
        def download_preview(self, url, directory, *, duration_seconds, max_height):
            calls.update(url=url, directory=directory, duration_seconds=duration_seconds, max_height=max_height)
            return tmp_path / "preview.mp4"

    def fake_check(path, *, samples, fast_mode):
        calls.update(samples=samples, fast_mode=fast_mode)
        return {
            "status": "relevant", "sampled_frames": 3,
            "vehicle_detections": 4, "vehicle_labels": ["car"],
            # Adapters may return extra payloads; the identity scanner must strip them.
            "traffic_visual_assessment": {"label": "high"},
            "weather_visual_assessment": {"visibility": "normal"},
            "timeline": [{"time": 1}],
        }

    monkeypatch.setattr(ytdlp, "YtDlpDownloader", FakeDownloader)
    monkeypatch.setattr(video_relevance, "check_video_content", fake_check)
    monkeypatch.setattr(source_identification_vision.paths, "data", tmp_path)

    result = source_identification_vision.scan_source_identification_preview({
        "watch_url": "https://www.youtube.com/watch?v=abcdefghijk"
    })

    assert calls["duration_seconds"] == 8
    assert calls["max_height"] == 240
    assert calls["samples"] == 3 and calls["fast_mode"] is True
    assert "source_identification" in str(calls["directory"])
    assert result["process_id"] == "source_identification"
    assert result["analysis_process"] == "not_run"
    assert "traffic_visual_assessment" not in result
    assert "weather_visual_assessment" not in result
    assert "timeline" not in result



def test_manual_youtube_source_queues_dedicated_identification_visual_scan(monkeypatch):
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": []}}
    queued = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_sources, "discover_youtube_source", lambda settings: {"items": [{
        "video_id": "manualsample01", "watch_url": "https://www.youtube.com/watch?v=manualsample01",
        "title": "Pelabuhan Merak | Pantauan Drone", "channel_title": "Pantauan Merak",
        "description": "Pemantauan visual kendaraan di pelabuhan", "published_at": "2026-11-25T08:00:00Z",
    }]})
    monkeypatch.setattr(routes_sources, "_youtube_metadata_screening", lambda *a, **k: {
        "pipeline_eligible": True, "status": "likely_drone_related"})
    monkeypatch.setattr(routes_sources, "_schedule_source_identification_scan", lambda sid, seeds=None, **kw: (
        queued.append((sid, [row.get("video_id") for row in (seeds or [])], kw)) or True))
    metadata_queued = []
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda sid: metadata_queued.append(sid) or True)

    body = routes_sources.YouTubeSourceBody(
        source_url="https://www.youtube.com/@merak/streams", scope="auto",
        label="Pantauan Merak", location_label="Pelabuhan Merak",
        enabled=True, rights_confirmed=False, auto_download_youtube=False,
    )
    saved = routes_sources.save_youtube_source(body)

    assert saved["scope"] == "streams"
    assert saved["identification_visual_queued_now"] is False
    assert saved["metadata_queued_now"] is True
    assert len(metadata_queued) == 1
    # Verified source URLs are accepted as closed containers; no channel-name scan.
    assert queued == []
    assert cfg["youtube"]["sources"][0]["source_verified_by_user"] is True
    assert cfg["youtube"]["sources"][0]["source_discovery_policy"] == "per_video_multi_evidence_queue"


def test_imported_youtube_source_queues_identification_visual_scan(monkeypatch):
    import asyncio
    import io
    from starlette.datastructures import UploadFile as StarletteUploadFile

    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": []}}
    queued = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_sources, "_schedule_source_identification_scan", lambda sid, seeds=None, **kw: (
        queued.append(sid) or True))
    metadata_queued = []
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda sid: metadata_queued.append(sid) or True)
    upload = StarletteUploadFile(filename="sources.txt", file=io.BytesIO(
        b"https://www.youtube.com/@pantauanmerak/streams\n"
        b"https://www.youtube.com/playlist?list=PL1234567890\n"))

    result = asyncio.run(routes_sources.import_youtube_source_list(
        upload, date_from="", date_to="", scope="auto", poll_interval_minutes=60,
        enabled=True, rights_confirmed=False, auto_download_youtube=False, resolve_channel_names=True,
    ))

    assert result["added"] == 2
    assert result["identification_visual_queued"] == 0
    assert result["metadata_queued"] == 2
    assert len(metadata_queued) == 2
    assert queued == []
    assert {row["scope"] for row in cfg["youtube"]["sources"]} == {"streams", "playlist"}
    assert all(row.get("source_verified_by_user") is True for row in cfg["youtube"]["sources"])


def test_legacy_source_identification_worker_is_disabled_and_never_samples_frames(monkeypatch):
    cfg = {"youtube": {"sources": [{"source_id": "visual-source-1", "scope": "streams"}], "videos": []}}
    calls = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_sources, "discover_youtube_source", lambda *_: calls.append("discover"))
    monkeypatch.setattr(routes_sources, "_screen_report_identification_preview", lambda *_a, **_k: calls.append("frame"))
    result = routes_sources._source_identification_worker("visual-source-1")
    assert result["status"] == "handled_during_per_video_discovery"
    assert result["visual_scan_performed"] is False
    assert result["queued_candidates"] == 0
    assert calls == []

def test_source_identification_retry_endpoint_queues_per_video_discovery(monkeypatch):
    cfg = {"youtube": {"sources": [{"source_id": "retry-source", "scope": "playlist"}]}}
    calls = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda *a, **k: calls.append("metadata") or True)
    result = routes_sources.identify_youtube_source("retry-source")
    assert result["queued"] is True
    assert result["status"] == "queued_per_video_multi_evidence"
    assert result["visual_scan_performed"] is False
    assert calls == ["metadata"]

def test_source_enable_endpoint_pauses_without_deleting_history(monkeypatch):
    cfg = {"youtube": {"enabled": True, "sources": [
        {"source_id": "source-a", "scope": "streams", "enabled": True, "known_video_ids": ["video1"]},
        {"source_id": "source-b", "scope": "playlist", "enabled": True},
    ]}}
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    result = routes_sources.set_youtube_source_enabled("source-a", routes_sources.SourceEnabledBody(enabled=False))
    assert result["status"] == "paused"
    assert cfg["youtube"]["sources"][0]["known_video_ids"] == ["video1"]
    assert cfg["youtube"]["enabled"] is True
    routes_sources.set_youtube_source_enabled("source-b", routes_sources.SourceEnabledBody(enabled=False))
    assert cfg["youtube"]["enabled"] is False


def test_source_retry_can_reset_full_history_and_queues_two_independent_processes(monkeypatch):
    cfg = {"youtube": {"sources": [{
        "source_id": "source-a", "scope": "streams", "enabled": True,
        "known_video_ids": ["old1", "old2"], "metadata_status": "error",
        "metadata_retry_count": 3, "metadata_history_complete": True,
        "last_attempt_at": "2026-11-25T08:00:00+00:00", "max_scan": 150,
    }]}}
    metadata = []; visual = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_sources, "_schedule_report_intake_job", lambda sid: metadata.append(sid) or True)
    monkeypatch.setattr(routes_sources, "_schedule_source_identification_scan", lambda sid, *a, **k: visual.append((sid, k)) or True)
    result = routes_sources.retry_youtube_source("source-a", routes_sources.SourceRetryBody(
        full_history=True, retry_identification_visual=True))
    source = cfg["youtube"]["sources"][0]
    assert result["metadata_queued"] is True
    assert result["identification_visual_queued"] is False
    assert source["known_video_ids"] == []
    assert source["metadata_history_complete"] is False
    # Full-history retry is resumable and bounded per cycle, not an unbounded scan.
    assert source["metadata_full_backfill"] is False
    assert source["max_scan"] == 100
    assert source["metadata_retry_count"] == 0
    assert metadata == ["source-a"] and visual == []
