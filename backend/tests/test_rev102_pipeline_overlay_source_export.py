from pathlib import Path
import json


def test_source_manager_export_is_downloadable_and_redacts_credentials(monkeypatch):
    from app.api import routes_sources

    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {
        "sources": [{"source_id": "s1", "name": "Pantauan", "token": "secret-token"}],
        "channels": [{"channel_id": "c1"}], "videos": [{"video_id": "abcdefghijk"}],
        "api_key": "secret-key", "max_downloads_per_hour": 25,
    }})
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default: {
        "youtube_video_decisions.json": [{"video_id": "abcdefghijk", "status": "rejected"}],
        "youtube_download_queue.json": [{"video_id": "abcdefghijk", "queue_status": "queued"}],
        "youtube_media_pending.json": [],
    }.get(name, default))
    response = routes_sources.export_youtube_source_manager()
    payload = json.loads(response.body.decode("utf-8"))
    assert response.media_type.startswith("application/json")
    assert "attachment" in response.headers["content-disposition"]
    assert payload["youtube"]["sources"][0]["token"] == "[REDACTED]"
    assert payload["youtube"]["settings"]["api_key"] == "[REDACTED]"
    assert payload["youtube"]["videos"][0]["video_id"] == "abcdefghijk"
    assert payload["download_queue"][0]["queue_status"] == "queued"


def test_rejected_segment_reason_overlay_is_kept_in_review_player():
    root = Path(__file__).resolve().parents[2]
    review = (root / "frontend/src/trimmer/pages/Review.jsx").read_text(encoding="utf-8")
    player = (root / "frontend/src/trimmer/components/VideoPlayer.jsx").read_text(encoding="utf-8")
    css = (root / "frontend/src/trimmer/styles/app.css").read_text(encoding="utf-8")
    assert "frame_quality_audit" in review and "rejected" in review and "reasons" in review
    assert "SEGMEN DITOLAK AI" in player and "activeQualityFlags" in player
    assert ".mk-rejected" in css and ".player-quality-tag.is-rejected" in css


def test_all_eight_analysis_passes_emit_progress_and_pass8_checks_timeline():
    root = Path(__file__).resolve().parents[2]
    service = (root / "backend/app/services/ai_service.py").read_text(encoding="utf-8")
    for number in range(1, 9):
        assert f"PASS {number}/8" in service
    assert 'prog(0.81, "PASS 5/8' in service
    assert 'prog(0.90, "PASS 6/8' in service
    assert 'prog(0.94, "PASS 7/8' in service
    assert 'prog(0.98, "PASS 8/8' in service
    assert '"status": pass8_status' in service
