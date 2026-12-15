from __future__ import annotations

from pathlib import Path

from app.downloader.parser import ParsedEntry, _standardize_entry_metadata


def test_downloader_builds_canonical_monitoring_title_from_explicit_event_fields():
    entry = ParsedEntry(
        id="rev34-test", index=1, location="REST AREA km 57", date="2026-11-24",
        time="08:45", timezone="WIB", traffic="MACET TOTAL",
    )
    _standardize_entry_metadata(entry, event_date_source="block")
    assert entry.canonical_title == "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Macet"
    assert entry.canonical_title_complete is True
    assert entry.recognition_status == "identified"
    assert entry.monitoring_recognition["event_key"]


def test_downloader_keeps_header_date_as_review_only_until_operator_override():
    entry = ParsedEntry(
        id="rev34-review", index=1, location="Rest Area KM 57", date="2026-11-24",
        time="08:45", timezone="WIB", traffic="Padat",
    )
    _standardize_entry_metadata(entry, event_date_source="report_header")
    assert entry.canonical_title_complete is False
    assert entry.recognition_status == "needs_review"
    assert entry.monitoring_recognition["event_key"] is None
    assert any("header laporan" in item.lower() for item in entry.monitoring_recognition["warnings"])

    _standardize_entry_metadata(entry, event_date_source="operator_override")
    assert entry.canonical_title_complete is True
    assert entry.recognition_status == "identified"
    assert entry.monitoring_recognition["event_key"]


def test_rev34_features_are_reachable_from_real_workflow_entry_points():
    root = Path(__file__).resolve().parents[2] / "frontend"
    home = (root / "src/menu/HomeDashboard.jsx").read_text(encoding="utf-8")
    source = (root / "public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")
    downloader = (root / "src/downloader/components/PreviewTable.tsx").read_text(encoding="utf-8")
    downloader_header = (root / "src/downloader/components/Header.tsx").read_text(encoding="utf-8")
    trimmer_app = (root / "src/trimmer/App.jsx").read_text(encoding="utf-8")
    intelligence = (root / "src/trimmer/pages/Intelligence.jsx").read_text(encoding="utf-8")

    assert 'href: "/trimmer/#/intelligence"' in home
    assert "AI Transport Intelligence" in home
    assert "yt-canonical-panel" in source
    assert "data-copy-canonical" in source
    assert 'href="/trimmer/#/intelligence"' in source
    assert "canonical_title" in downloader and "Judul standar valid" in downloader
    assert 'href="/trimmer/#/intelligence"' in downloader_header
    assert '<Intelligence query={route.query} />' in trimmer_app
    assert "Camera Calibration Workspace" in intelligence
    assert "Ambil / muat ulang frame" in intelligence
    assert "Tandai tepat empat sudut" in intelligence


def test_transport_intelligence_video_list_reads_decoded_source_meta_timezone(monkeypatch):
    from app.api import routes_intelligence

    monkeypatch.setattr(
        routes_intelligence.db,
        "query",
        lambda sql, params=(): [{
            "id": 31,
            "filename": "Clipped_24.11_08.45_RestAreaKM57_Padat.mp4",
            "duration": 60.0,
            "width": 1920,
            "height": 1080,
            "uploaded_at": "2026-11-24T09:00:00",
            "location_name": "Rest Area KM 57",
            "traffic_condition": "Padat",
            "event_date": "2026-11-24",
            "event_time": "08:45",
            # db.query() has already decoded `source_meta_json` into this key.
            "source_meta": {"timezone": "WIB"},
        }],
    )
    result = routes_intelligence.list_intelligence_videos(20)
    item = result["items"][0]
    assert item["canonical_title"] == "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Padat"
    assert item["canonical_title_complete"] is True
    assert item["event_timezone"] == "WIB"
    assert "source_meta" not in item


def test_source_manager_persists_monitoring_identity_into_downloader_manifest(tmp_path, monkeypatch):
    from app.api import routes_sources

    media = tmp_path / "source.mp4"
    media.write_bytes(b"video")
    captured = {}

    class FakeDownloadManager:
        def register_external_download(self, file_path, **kwargs):
            captured["file_path"] = str(file_path)
            captured.update(kwargs)
            return None

    monkeypatch.setattr(routes_sources, "_DOWNLOAD_MANAGER", FakeDownloadManager())
    # This test verifies source metadata sent to Downloader; avoid creating a
    # persistent media-library mirror from a temporary fixture file.
    from app.services import media_library_service
    monkeypatch.setattr(media_library_service, "register_download", lambda *args, **kwargs: None)
    routes_sources._register_youtube_download(
        str(media),
        {
            "video_id": "abcdefghijk",
            "title": "REST AREA KM 57 | 08:45 WIB | SELASA, 24 NOVEMBER 2026 | PADAT",
            "channel_title": "Pantauan Jalan",
            "watch_url": "https://www.youtube.com/watch?v=abcdefghijk",
            "published_at": "2026-11-25T02:00:00Z",
        },
        {"source_id": "src-1", "label": "Pantauan", "node_keywords": ["Rest Area KM 57"]},
        "video",
    )

    metadata = captured["metadata"]
    assert metadata["canonical_title"] == "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Padat"
    assert metadata["canonical_title_complete"] is True
    assert metadata["recognition_status"] == "identified"
    assert metadata["event_date_source"] == "youtube_title_or_metadata_fallback"
    assert metadata["event_date"] == "2026-11-24"
    # Publication timestamp remains separate from the event date.
    assert metadata["published_at"] == "2026-11-25T02:00:00Z"


def test_youtube_inventory_csv_exports_canonical_monitoring_title(monkeypatch):
    from app.api import routes_sources

    monitoring = {
        "canonical_title": "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB",
        "recognition_status": "identified",
        "canonical_title_complete": True,
        "completeness_score": 100,
        "event_key": "event-abc",
    }
    monkeypatch.setattr(routes_sources, "_config", lambda: {
        "youtube": {"videos": [{
            "video_id": "abcdefghijk", "title": "REST AREA km 57 | 08:45 WIB | SELASA, 24 NOVEMBER 2026 | PADAT",
            "channel_title": "Pantauan Jalan", "metadata_screening": {"monitoring_recognition": monitoring},
            "standard_filename": "Clipped_24.11_08.45_RestAreaKM57_Padat.mp4",
        }]}
    })
    response = routes_sources.export_youtube_inventory()
    text = response.body.decode("utf-8-sig")
    assert "canonical_title" in text
    assert "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB" in text
    assert "event-abc" in text
