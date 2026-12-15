from __future__ import annotations

from app.api import routes_sources


def test_youtube_metadata_screening_is_lightweight_and_does_not_claim_visual_analysis():
    item = {
        "video_id": "abcdefghijk",
        "title": "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Padat",
        "description": "Rekaman drone udara pemantauan kondisi lalu lintas.",
        "channel_title": "Pantauan Transportasi",
        "duration": 180,
        "tags": ["drone", "jalan tol"],
    }
    result = routes_sources._youtube_metadata_screening(item, {"node_keywords": ["Rest Area KM 57"]})
    assert result["status"] == "title_match"
    assert result["method"] == "title_node_or_drone_keyword_or_metadata_drone_keyword_or_name_v2"
    assert result["video_content_analyzed"] is False
    assert result["visual_ai_deferred_to_identity_queue"] is False
    assert result["pipeline_eligible"] is True
    assert result["evidence"]["title_gate_valid"] is True
    assert result["title_gate"]["separator_count"] == 3


def test_standard_filename_identity_only_auto_deduplicates_explicit_event_fields():
    base = {
        "recorded_date": "2026-11-24",
        "recorded_time": "08:45",
        "recorded_timezone": "WIB",
        "parsed_location": "Rest Area KM 57",
        "recorded_traffic": "Padat",
    }
    a = {**base, "video_id": "abcdefghijk", "title": "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB"}
    b = {**base, "video_id": "lmnopqrstuv", "title": "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB"}
    assert routes_sources._youtube_download_base_name(a, {}) + ".mp4" == "24.11_08.45_Rest Area KM 57_Padat.mp4"
    assert routes_sources._youtube_standard_identity_key(a, {}) == routes_sources._youtube_standard_identity_key(b, {})
    # A matching node/date/hour is not sufficient proof of a revision: cameras may differ.
    assert routes_sources._same_standard_identity_duplicate_map([a], [b]) == {}
    assert routes_sources._youtube_standard_identity_key(
        {"video_id": "zyxwvutsrqp", "title": "Drone Pantauan KM 57", "published_at": "2026-11-24T01:45:00Z"}, {}
    ) is None


def test_fuzzy_title_duration_matches_are_review_only_not_automatic_duplicates():
    a = {"video_id": "abcdefghijk", "title": "Pantauan Drone Lalu Lintas Jalan Tol KM 57 Hari Ini", "duration": 120}
    b = {"video_id": "lmnopqrstuv", "title": "Pantauan Drone Lalu Lintas Jalan Tol KM 57 Hari Ini", "duration": 121}
    matches = routes_sources._youtube_possible_duplicate_map([a], [b])
    assert matches["abcdefghijk"]
    assert routes_sources._same_standard_identity_duplicate_map([a], [b]) == {}


def test_source_inventory_dialog_and_pipeline_contracts():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    src = (root / "frontend/public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")
    shared = (root / "frontend/src/shared/PlatformDialog.tsx").read_text(encoding="utf-8")
    settings = (root / "frontend/src/downloader/components/SettingsPanel.tsx").read_text(encoding="utf-8")
    export = (root / "frontend/src/compiler/components/ExportDialog.jsx").read_text(encoding="utf-8")
    review = (root / "frontend/src/trimmer/pages/Review.jsx").read_text(encoding="utf-8")
    player = (root / "frontend/src/trimmer/components/VideoPlayer.jsx").read_text(encoding="utf-8")
    assert "metadata_screening_enabled" in src and "Penapisan metadata" in src
    assert 'from "./Modal"' in shared and "<Modal" in shared
    assert 'from "../../shared/Modal"' in settings
    assert 'from "../../shared/Modal.tsx"' in export
    ai_service = (root / "backend/app/services/ai_service.py").read_text(encoding="utf-8")
    assert "recommended_output_duration" in review
    assert "detectionSnapshots" in player and "player-detection-overlay" in player
    assert '"number": 4' in ai_service and "PASS 4/8" in ai_service


def test_metadata_gate_uses_title_structure_not_drone_or_description_keywords():
    non_drone = routes_sources._youtube_metadata_screening({
        "title": "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Padat",
        "description": "Video perjalanan wisata biasa, bukan rekaman drone.",
        "channel_title": "Travel Vlog",
    }, {"node_keywords": ["Rest Area KM 57"]})
    malformed = routes_sources._youtube_metadata_screening({
        "title": "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Drone Pantauan | Padat",
        "description": "Rekaman drone pemantauan jalan tol.",
    }, {"node_keywords": ["Rest Area KM 57"]})
    # Drone classification is no longer an intake condition: the title gate
    # only checks configured node + weekday/date + event time.
    assert non_drone["pipeline_eligible"] is True
    assert non_drone["evidence"]["title_gate_valid"] is True
    # A confident node-name match is sufficient under the requested OR gate;
    # malformed date/time fields remain provisional for automatic naming.
    assert malformed["pipeline_eligible"] is True
    assert malformed["status"] == "title_match"
