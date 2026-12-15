from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest


def test_public_html_assignment_parser_reads_yt_initial_data():
    from app.services import youtube_source_service as service

    data = {
        "metadata": {"channelMetadataRenderer": {
            "title": "Pelabuhan Merak Live",
            "externalId": "UC" + "a" * 22,
        }},
        "contents": {"videoRenderer": {
            "videoId": "abcdefghijk",
            "title": {"runs": [{"text": "LIVE Pelabuhan Merak"}]},
            "ownerText": {"runs": [{"text": "Kanal Pantauan"}]},
            "publishedTimeText": {"simpleText": "2 days ago"},
            "thumbnail": {"thumbnails": [{"url": "https://i.ytimg.com/vi/abcdefghijk/default.jpg"}]},
            "badges": [{"metadataBadgeRenderer": {"label": "LIVE", "style": "BADGE_STYLE_TYPE_LIVE_NOW"}}],
        }},
    }
    html = "<script>var ytInitialData = " + json.dumps(data) + ";</script>"
    parsed = service._extract_assigned_json(html)
    assert parsed == data
    items, title, channel_id = service._youtube_renderer_entries(parsed, "streams", 10)
    assert title == "Pelabuhan Merak Live"
    assert channel_id == "UC" + "a" * 22
    assert len(items) == 1
    assert items[0]["video_id"] == "abcdefghijk"
    assert items[0]["title"] == "LIVE Pelabuhan Merak"
    assert items[0]["channel"] == "Kanal Pantauan"
    assert items[0]["channel_id"] == "UC" + "a" * 22


def test_public_html_parser_supports_playlist_video_renderers():
    from app.services import youtube_source_service as service

    data = {"contents": {"playlistVideoRenderer": {
        "videoId": "zyxwvutsrqp",
        "title": {"simpleText": "Video playlist"},
        "lengthText": {"simpleText": "1:23"},
    }}}
    items, _title, _channel_id = service._youtube_renderer_entries(data, "playlist", 5)
    assert len(items) == 1
    assert items[0]["title"] == "Video playlist"
    assert items[0]["duration_seconds"] == 83


@pytest.mark.parametrize("scope,source_url", [
    ("streams", "https://www.youtube.com/channel/UC" + "b" * 22 + "/streams"),
    ("playlist", "https://www.youtube.com/playlist?list=PL123456789012345"),
])
def test_persistent_streams_and_playlists_use_youtubei_after_partial_html(scope, source_url, monkeypatch):
    from app.services import youtube_source_service as service

    monkeypatch.setattr(service, "_youtube_dl", lambda: (_ for _ in ()).throw(
        service.YouTubeSourceError("mock yt-dlp unavailable")))
    monkeypatch.setattr(service, "_youtube_html_discover", lambda *a, **k: {
        "items": [{"id": "abcdefghijk", "video_id": "abcdefghijk", "title": "HTML first page"}],
        "channel_title": "Kanal Pantauan", "channel_id": "UC" + "b" * 22,
        "scanned": 1, "engine": "YouTube public HTML (first page)",
        "warnings": ["first page only"],
    })
    calls = []
    def inner_tube(url, kind, token, query, limit, nodes=None, offset=0, channel_id="", start_index=1):
        calls.append((url, kind, limit))
        return {"items": [
            {"id": "abcdefghijk", "video_id": "abcdefghijk", "title": "InnerTube duplicate"},
            {"id": "zyxwvutsrqp", "video_id": "zyxwvutsrqp", "title": "InnerTube continuation"},
        ], "channel_title": "Kanal Pantauan", "warnings": ["mock continuation"]}
    monkeypatch.setattr(service, "_youtubei_discover", inner_tube)
    monkeypatch.setattr(service, "_invidious_discover", lambda *a, **k: (_ for _ in ()).throw(
        service.YouTubeSourceError("mock relay unavailable")))
    monkeypatch.setattr(service, "_rss_feed_url", lambda *a, **k: None)

    result = service.discover(source_url, scope=scope, max_scan=20,
                              include_current_live=True, metadata_drone_only=False)
    assert calls and calls[0][1] == scope
    assert result["found"] == 2
    assert {item["video_id"] for item in result["items"]} == {"abcdefghijk", "zyxwvutsrqp"}
    assert "youtubei.js/InnerTube" in result["discovery_engine"]
    assert any("mock continuation" in warning for warning in result["warnings"])


def test_inner_tube_failure_keeps_html_metadata_instead_of_blocking_discovery(monkeypatch):
    from app.services import youtube_source_service as service

    source_url = "https://www.youtube.com/channel/UC" + "c" * 22 + "/streams"
    monkeypatch.setattr(service, "_youtube_dl", lambda: (_ for _ in ()).throw(
        service.YouTubeSourceError("mock yt-dlp unavailable")))
    monkeypatch.setattr(service, "_youtube_html_discover", lambda *a, **k: {
        "items": [{"id": "abcdefghijk", "video_id": "abcdefghijk", "title": "HTML fallback"}],
        "channel_title": "Kanal", "channel_id": "UC" + "c" * 22,
        "scanned": 1, "engine": "YouTube public HTML (first page)", "warnings": [],
    })
    monkeypatch.setattr(service, "_youtubei_discover", lambda *a, **k: (_ for _ in ()).throw(
        service.YouTubeSourceError("InnerTube temporary 404")))
    monkeypatch.setattr(service, "_invidious_discover", lambda *a, **k: (_ for _ in ()).throw(
        service.YouTubeSourceError("relay unavailable")))
    monkeypatch.setattr(service, "_rss_feed_url", lambda *a, **k: None)
    result = service.discover(source_url, scope="streams", max_scan=20,
                              include_current_live=True, metadata_drone_only=False)
    assert result["found"] == 1
    assert result["items"][0]["video_id"] == "abcdefghijk"
    assert any("InnerTube temporary 404" in warning for warning in result["warnings"])


def test_relay_circuit_breaker_cools_failed_public_instances(monkeypatch):
    from app.services import youtube_source_service as service

    base = "https://relay.example"
    service._RELAY_FAILURES.pop(base, None)
    service._relay_mark_failure(base, "HTTP 500")
    assert service._relay_is_cooling_down(base) is True
    service._relay_mark_success(base)
    assert service._relay_is_cooling_down(base) is False


def test_legacy_nanodet_flag_alone_cannot_start_incompatible_optional_model(monkeypatch):
    from app.services import ai_service

    monkeypatch.setenv("DVP_ENABLE_NANODET", "1")
    monkeypatch.delenv("DVP_NANODET_DIAGNOSTIC_OPT_IN", raising=False)
    monkeypatch.setattr(ai_service, "start_yolox_s_bootstrap", lambda **kwargs: {
        "state": "ready", "ready": True, "progress_percent": 100, "error": None,
    })
    monkeypatch.setitem(ai_service._YOLOX_S_STATE, "ready", True)
    monkeypatch.setattr(ai_service, "ensure_pretrained_nanodet", lambda **kwargs: (_ for _ in ()).throw(
        AssertionError("NanoDet must not bootstrap with the legacy single flag")))
    status = ai_service.start_detector_bootstrap()
    assert status["active_model"] == "yolox-s-coco"
    assert ai_service._nanodet_diagnostic_enabled() is False


def test_source_discovery_alerts_are_throttled_per_source():
    from app.api.routes_sources import _source_discovery_alert_due

    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    assert _source_discovery_alert_due({}, now=now) is True
    source = {"metadata_alert_last_sent_at": (now - timedelta(minutes=10)).isoformat()}
    assert _source_discovery_alert_due(source, now=now) is False
    source["metadata_alert_last_sent_at"] = (now - timedelta(minutes=31)).isoformat()
    assert _source_discovery_alert_due(source, now=now) is True


def test_report_intake_does_not_bypass_source_retry_backoff():
    from pathlib import Path
    from app.api import routes_sources

    source = Path(routes_sources.__file__).read_text(encoding="utf-8")
    assert 'if not force and source.get("metadata_next_retry_at"):' in source
    assert 'if not force and not from_report_intake and source.get("metadata_next_retry_at"):' not in source
    intake = source.split("def _run_report_intake_job", 1)[1].split("def _retry_due_report_metadata", 1)[0]
    assert "_run_youtube_source(source_id, False, True)" in intake
    assert 'if force_initial:' in intake
    assert '_run_youtube_source(source_id, True, True)' in intake
    assert '_run_youtube_source(source_id, False, True)' in intake
    assert 'source.get("source_origin") == "source_manager"' in intake



def test_streams_discovery_merges_public_html_and_inner_tube(monkeypatch):
    from app.services import youtube_source_service as service

    channel_id = "UC" + "b" * 22
    source_url = f"https://www.youtube.com/channel/{channel_id}/streams"
    monkeypatch.setattr(service, "_youtube_dl", lambda: (_ for _ in ()).throw(
        service.YouTubeSourceError("mock yt-dlp unavailable")))
    monkeypatch.setattr(service, "_youtube_html_discover", lambda *a, **k: {
        "items": [{"id": "abcdefghijk", "video_id": "abcdefghijk", "title": "LIVE Pelabuhan Merak",
                   "channel": "Kanal Pantauan", "channel_id": channel_id}],
        "channel_title": "Kanal Pantauan", "channel_id": channel_id,
        "scanned": 1, "engine": "YouTube public HTML (first page)",
        "warnings": ["first page only"],
    })
    monkeypatch.setattr(service, "_youtubei_discover", lambda *a, **k: {
        "items": [{"id": "zyxwvutsrqp", "video_id": "zyxwvutsrqp", "title": "InnerTube archive"}],
        "channel_title": "Kanal Pantauan", "warnings": [],
    })
    monkeypatch.setattr(service, "_invidious_discover", lambda *a, **k: (_ for _ in ()).throw(
        service.YouTubeSourceError("mock relay unavailable")))
    monkeypatch.setattr(service, "_rss_feed_url", lambda *a, **k: None)

    result = service.discover(source_url, scope="streams", max_scan=20,
                              include_current_live=True, metadata_drone_only=False)
    assert result["found"] == 2
    assert {item["video_id"] for item in result["items"]} == {"abcdefghijk", "zyxwvutsrqp"}
    assert result["history_complete"] is False
    assert "YouTube public HTML" in result["discovery_engine"]
    assert "youtubei.js/InnerTube" in result["discovery_engine"]


def test_invidious_attempts_two_healthy_hosts_and_skips_cooled_hosts(monkeypatch):
    from app.services import youtube_source_service as service

    hosts = ("https://a.example", "https://b.example", "https://c.example")
    monkeypatch.setattr(service, "_instance_overrides", lambda *_: list(hosts))
    service._RELAY_FAILURES.clear()
    service._relay_mark_failure(hosts[0], "old failure")
    calls = []
    monkeypatch.setattr(service, "_public_json", lambda base, path, timeout=0: calls.append(base) or [])
    with pytest.raises(service.YouTubeSourceError, match="Invidious"):
        service._invidious_discover("search", "", None, "traffic", 5)
    assert set(calls) == {hosts[1], hosts[2]}
    service._RELAY_FAILURES.clear()
