from app.api.routes_sources import _title_gate_evidence, _youtube_metadata_screening, _youtube_pipeline_eligibility
from app.services.monitoring_intelligence import normalize_monitoring_title, extract_node_name_from_title


DEFAULT_SOURCE = {
    "node_keywords": ["Pelabuhan Merak"],
    "drone_keywords": ["drone", "uav", "aerial", "udara", "drone footage"],
    "metadata_screening_enabled": True,
}


def test_drone_keyword_in_title_is_sufficient_without_metadata_or_visual():
    item = {"title": "Drone Footage Pelabuhan Merak | 27 November 2026 | 08:30 WIB"}
    screening = _youtube_metadata_screening(item, DEFAULT_SOURCE)
    eligible, detail = _youtube_pipeline_eligibility({**item, "metadata_screening": screening}, DEFAULT_SOURCE)
    assert screening["title_drone_match"] is True
    assert eligible is True
    assert detail["accepted_by_title"] is True
    assert screening["visual_ai_deferred_to_identity_queue"] is False


def test_drone_keyword_in_public_metadata_is_sufficient_without_visual():
    item = {
        "title": "Live Traffic Camera Merak",
        "description": "Aerial monitoring with UAV drone footage of traffic.",
        "channel_title": "Transport Monitoring",
    }
    screening = _youtube_metadata_screening(item, DEFAULT_SOURCE)
    eligible, detail = _youtube_pipeline_eligibility({**item, "metadata_screening": screening}, DEFAULT_SOURCE)
    assert screening["metadata_drone_match"] is True
    assert eligible is True
    assert detail["accepted_by_metadata_drone_keyword"] is True
    assert screening["visual_required_for_identity"] is False


def test_bptd_upt_publisher_name_does_not_replace_transport_node():
    title = "BPTD Kelas II | Pelabuhan Merak | 27 November 2026 | 08:30 WIB"
    node, matched = extract_node_name_from_title(title, ["Pelabuhan Merak"])
    assert matched is True
    assert node == "Pelabuhan Merak"
    normalized = normalize_monitoring_title(title, node_keywords=["Pelabuhan Merak"])
    assert normalized["node_name"] == "Pelabuhan Merak"
    assert "BPTD" not in normalized["canonical_title"]


def test_agency_prefix_is_removed_when_location_follows_in_same_title_field():
    title = "BPTD Kelas II Pelabuhan Merak | 27 November 2026 | 08:30 WIB"
    normalized = normalize_monitoring_title(title)
    assert normalized["node_name"] == "Pelabuhan Merak"


def test_platform_canonical_title_uses_standard_four_fields_for_nonstandard_youtube_title():
    item = {"title": "Drone View - Pelabuhan Merak, 27/11/2026, 08.30 WIB"}
    screening = _youtube_metadata_screening(item, DEFAULT_SOURCE)
    assert screening["canonical_title"].startswith("Pelabuhan Merak | Jumat, 27 November 2026 | 08.30 WIB |")
    assert screening["canonical_title"].count("|") == 3


def test_title_node_keyword_is_sufficient_even_without_drone_keyword():
    item = {"title": "Pel. Merak | 27 November 2026 | 08:30 WIB"}
    screening = _youtube_metadata_screening(item, DEFAULT_SOURCE)
    eligible, detail = _youtube_pipeline_eligibility({**item, "metadata_screening": screening}, DEFAULT_SOURCE)
    assert eligible is True
    assert detail["accepted_by_title"] is True



def test_bptd_upt_publisher_field_is_skipped_before_actual_node_field():
    normalized = normalize_monitoring_title(
        "BPTD (UPT) Kelas II | Terminal Merak | 27 November 2026 | 08:30 WIB"
    )
    assert normalized["node_name"] == "Terminal Merak"
    assert "BPTD" not in normalized["canonical_title"]



def test_channel_and_live_urls_normalize_to_streams_container():
    from app.api.routes_sources import _youtube_source_kind, _youtube_channel_video_stream_urls
    samples = [
        "https://www.youtube.com/@pantauan-merak",
        "https://www.youtube.com/@pantauan-merak/videos",
        "https://www.youtube.com/@pantauan-merak/live",
        "https://www.youtube.com/@pantauan-merak/streams",
    ]
    for url in samples:
        scope, _token, locator = _youtube_source_kind(url, "auto")
        assert scope in {"channel", "streams"}
        canonical = _youtube_channel_video_stream_urls(locator or url)[1]
        assert canonical == "https://www.youtube.com/@pantauan-merak/streams"


def test_playlist_url_normalizes_to_canonical_playlist_container():
    from app.api.routes_sources import _youtube_source_kind
    scope, token, _locator = _youtube_source_kind(
        "https://www.youtube.com/playlist?list=PLabcdefghijk1234567890", "auto"
    )
    assert scope == "playlist"
    assert token == "PLabcdefghijk1234567890"


def test_platform_source_dashboard_exposes_drone_keyword_match_as_accepted():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[2] / "frontend/public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")
    assert "title_drone_match" in js
    assert "metadata_drone_match" in js
    assert "Kata kunci drone cocok dari judul" in js
