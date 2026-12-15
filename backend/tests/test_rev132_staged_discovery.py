from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import youtube_source_service as service
from app.api import routes_sources


CHANNEL_ID = "UC" + "a" * 22
SOURCE_URL = f"https://www.youtube.com/channel/{CHANNEL_ID}/streams"


def _entry(index: int) -> dict:
    # Eleven-character IDs satisfy YouTube's public video ID shape.
    return {"id": f"{index:011d}", "title": f"Arsip Streams {index}"}


def test_yt_dlp_uses_a_durable_100_position_window(monkeypatch):
    calls = []

    class FakeYoutubeDL:
        def __init__(self, opts):
            calls.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            assert download is False
            return {"channel": "Demo Channel", "playlist_count": 250,
                    "entries": [_entry(i) for i in range(101, 201)]}

    monkeypatch.setattr(service, "_youtube_dl", lambda: SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    result = service.discover(SOURCE_URL, "streams", max_scan=100, start_index=101,
                              metadata_drone_only=False)

    assert calls[0]["playliststart"] == 101
    assert calls[0]["playlistend"] == 200
    assert result["page_start_index"] == 101
    assert result["page_entries_seen"] == 100
    assert result["next_start_index"] == 201
    assert result["page_has_more"] is True
    assert result["pagination_supported"] is True
    assert result["found"] == 100


def test_final_short_page_confirms_public_history_end(monkeypatch):
    class FakeYoutubeDL:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            assert download is False
            return {"channel": "Demo Channel", "playlist_count": 250,
                    "entries": [_entry(i) for i in range(201, 251)]}

    monkeypatch.setattr(service, "_youtube_dl", lambda: SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    result = service.discover(SOURCE_URL, "streams", max_scan=100, start_index=201,
                              metadata_drone_only=False)

    assert result["page_entries_seen"] == 50
    assert result["page_has_more"] is False
    assert result["history_complete"] is True
    assert result["next_start_index"] == 251
    assert result["found"] == 50


def test_unavailable_slots_still_advance_cursor_instead_of_repeating_page(monkeypatch):
    class FakeYoutubeDL:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            assert download is False
            return {"channel": "Demo Channel", "playlist_count": 250,
                    "entries": [None] * 100}

    monkeypatch.setattr(service, "_youtube_dl", lambda: SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    monkeypatch.setattr(service, "_youtubei_discover", lambda *_a, **_k: (_ for _ in ()).throw(
        service.YouTubeSourceError("bridge unavailable")))
    monkeypatch.setattr(service, "_invidious_discover", lambda *_a, **_k: (_ for _ in ()).throw(
        service.YouTubeSourceError("public relay unavailable")))

    result = service.discover(SOURCE_URL, "streams", max_scan=100, start_index=101,
                              metadata_drone_only=False)
    assert result["found"] == 0
    assert result["page_entries_seen"] == 100
    assert result["next_start_index"] == 201
    assert result["page_has_more"] is True
    assert result["pagination_supported"] is True
    assert "slot yang tidak dapat diakses" in " ".join(result["warnings"])


def test_no_total_video_ceiling_and_incremental_mode_only_after_staged_backfill():
    incomplete = {"scope": "streams", "known_video_ids": ["newestvideo01"],
                  "metadata_backfill_complete": False, "metadata_history_complete": True}
    assert routes_sources._source_uses_incremental_discovery(incomplete) is False
    complete = {**incomplete, "metadata_backfill_complete": True, "metadata_history_complete": True}
    assert routes_sources._source_uses_incremental_discovery(complete) is True
    # The batch size is a per-cycle page window, never a cumulative inventory cap.
    assert routes_sources.YouTubeSourceBody.model_fields["max_scan"].default == 100
    assert routes_sources.YouTubeSourceBody.model_fields["poll_interval_minutes"].default == 10
    assert any(getattr(rule, "le", None) == 100 for rule in routes_sources.YouTubeSourceBody.model_fields["max_scan"].metadata)
    assert any(getattr(rule, "ge", None) == 1 for rule in routes_sources.YouTubeSourceBody.model_fields["poll_interval_minutes"].metadata)
    # The persistent-source save/config paths enforce >=10 minutes; one-shot
    # single-video jobs are not recurring discovery cycles and retain their own cadence.


def test_legacy_history_complete_flag_does_not_skip_first_staged_page(monkeypatch):
    import copy

    config = {
        "youtube": {
            "sources": [{
                "source_id": "legacy-playlist", "scope": "playlist",
                "source_url": "https://www.youtube.com/playlist?list=PL1234567890",
                "metadata_history_complete": True, "max_scan": 100,
            }],
            "videos": [], "node_keywords": [],
        },
        "institution": {}, "folder": {},
    }
    monkeypatch.setattr(routes_sources, "_read_json", lambda _name, _default=None: copy.deepcopy(config))
    monkeypatch.setattr(routes_sources, "_write_json", lambda *_args, **_kwargs: None)

    migrated = routes_sources._config()["youtube"]["sources"][0]
    assert migrated["metadata_backfill_complete"] is False
    assert migrated["metadata_history_complete"] is False
    assert migrated["metadata_backfill_next_index"] == 1
    assert migrated["max_scan"] == 100
    assert migrated["poll_interval_minutes"] >= 10


def test_empty_public_playlist_with_confirmed_zero_count_finishes_backfill(monkeypatch):
    class FakeYoutubeDL:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            assert download is False
            return {"channel": "Empty Playlist", "playlist_count": 0, "entries": []}

    monkeypatch.setattr(service, "_youtube_dl", lambda: SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    monkeypatch.setattr(service, "_youtubei_discover", lambda *_a, **_k: (_ for _ in ()).throw(
        service.YouTubeSourceError("bridge unavailable")))
    monkeypatch.setattr(service, "_invidious_discover", lambda *_a, **_k: (_ for _ in ()).throw(
        service.YouTubeSourceError("public relay unavailable")))

    result = service.discover("https://www.youtube.com/playlist?list=PL1234567890", "playlist",
                              max_scan=100, start_index=1, metadata_drone_only=False)
    assert result["history_complete"] is True
    assert result["page_has_more"] is False
    assert result["page_entries_seen"] == 0


def test_old_source_with_intermediate_cursor_but_no_completion_marker_restarts_safely(monkeypatch):
    import copy

    config = {
        "youtube": {
            "sources": [{
                "source_id": "legacy-intermediate", "scope": "streams",
                "source_url": SOURCE_URL, "metadata_history_complete": True,
                "metadata_backfill_next_index": 101, "metadata_backfill_scanned_total": 100,
                "metadata_backfill_cycle": 1, "max_scan": 100,
            }],
            "videos": [], "node_keywords": [],
        },
        "institution": {}, "folder": {},
    }
    monkeypatch.setattr(routes_sources, "_read_json", lambda _name, _default=None: copy.deepcopy(config))
    monkeypatch.setattr(routes_sources, "_write_json", lambda *_args, **_kwargs: None)
    migrated = routes_sources._config()["youtube"]["sources"][0]
    assert migrated["metadata_backfill_complete"] is False
    assert migrated["metadata_backfill_next_index"] == 1
    assert migrated["metadata_backfill_scanned_total"] == 0
    assert migrated["metadata_backfill_cycle"] == 0
    assert migrated["metadata_history_complete"] is False


def test_discovery_source_api_rejects_zero_as_an_unbounded_scan_request():
    field = routes_sources.YouTubeSourceBody.model_fields["max_scan"]
    assert field.default == 100
    assert any(getattr(rule, "ge", None) == 1 for rule in field.metadata)
    assert any(getattr(rule, "le", None) == 100 for rule in field.metadata)


def test_batch_limit_warning_explains_automatic_continuation_not_total_cap(monkeypatch):
    class FakeYoutubeDL:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            assert download is False
            return {"channel": "Demo Channel", "playlist_count": 500,
                    "entries": [_entry(i) for i in range(1, 101)]}

    monkeypatch.setattr(service, "_youtube_dl", lambda: SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    result = service.discover(SOURCE_URL, "streams", max_scan=100, start_index=1,
                              metadata_drone_only=False)

    warning_text = " ".join(result["warnings"]).casefold()
    assert "batch discovery per siklus" in warning_text
    assert "dilanjutkan otomatis" in warning_text
    assert "batas discovery yang dipilih pengguna" not in warning_text
    assert result["next_start_index"] == 101
    assert result["page_has_more"] is True
