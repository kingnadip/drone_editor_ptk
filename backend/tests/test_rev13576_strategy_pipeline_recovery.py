from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging


def test_scheduled_live_archive_keeps_retrying_past_four_attempts():
    from app.api.routes_sources import _live_archive_retry_update

    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    result = _live_archive_retry_update(
        {"live_archive_attempts": 12, "live_archive_expires_at": (now + timedelta(days=10)).isoformat()},
        now=now,
    )
    assert result["status"] == "waiting_live_archive"
    assert result["live_archive_attempts"] == 13
    assert datetime.fromisoformat(result["next_attempt_at"]) == now + timedelta(minutes=15)
    assert "setiap 15 menit" in result["message"]
    assert result["refresh_live_metadata"] is True


def test_scheduled_live_archive_moves_to_manual_review_only_after_long_expiry():
    from app.api.routes_sources import _live_archive_retry_update

    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    result = _live_archive_retry_update(
        {"live_archive_attempts": 25, "live_archive_expires_at": (now - timedelta(seconds=1)).isoformat()},
        now=now,
    )
    assert result["status"] == "needs_review"
    assert result["next_attempt_at"] is None


def test_source_monitor_recovers_one_shot_jobs_even_with_youtube_sources_enabled(monkeypatch):
    from app.workers import source_monitor
    from app.api import routes_sources

    calls = []
    monkeypatch.setattr(routes_sources, "_config", lambda: {
        "youtube": {"sources": [{"enabled": True}]}, "institution": {"enabled": False},
    })
    monkeypatch.setattr(source_monitor, "_read_state", lambda: {"youtube": {}, "institution": {}})
    monkeypatch.setattr(source_monitor, "_write_state", lambda _state: None)
    monkeypatch.setattr(routes_sources, "_retry_due_report_video_jobs", lambda: calls.append("one-shot") or 2)
    monkeypatch.setattr(routes_sources, "run_due_youtube_sources", lambda: calls.append("youtube") or {
        "checked": 1, "skipped": 0, "errors": [],
    })

    source_monitor._run_once()
    assert calls == ["one-shot", "youtube"]


def test_media_reconciliation_has_a_defined_module_logger():
    from app.services import media_library_service
    assert isinstance(media_library_service.log, logging.Logger)


def test_priority_prefetch_includes_critical_tier_and_source_metadata_fields():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "workers" / "batch_worker.py").read_text(encoding="utf-8")
    assert "cfg.get(\"critical\")" in source
    assert "critical_values=[value.casefold() for value in critical_names]" in source
    assert "]))[:150]" in source
    assert "v.filename" in source
    assert "v.source_meta_json" in source
    assert "v.metadata_json" in source


def test_strategy_status_exposes_postgres_cursor_and_job_status_counts():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "services" / "strategy_postgres.py").read_text(encoding="utf-8")
    assert "'job_status_counts':job_status_counts" in source
    assert "'cursor':cursor_public" in source
    assert "'rejected_metadata_reasons'" in source


def test_ytdlp_uses_one_authoritative_absolute_output_template():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "downloader" / "ytdlp.py").read_text(encoding="utf-8")
    downloader = source[source.index("class YtDlpDownloader"):source.index("class _YtLogger")]
    assert 'opts["outtmpl"]' in downloader
    assert 'opts["paths"]' not in downloader
    assert '"paths":' not in downloader


def test_waiting_live_job_refreshes_youtube_metadata_instead_of_reusing_upcoming_snapshot():
    from app.api.routes_sources import _one_shot_cached_metadata
    cached={"title":"Scheduled stream","is_upcoming":True}
    assert _one_shot_cached_metadata({"status":"waiting_live_archive","source_metadata_item":cached}) is None
    assert _one_shot_cached_metadata({"status":"queued_retry","refresh_live_metadata":True,"source_metadata_item":cached}) is None
    assert _one_shot_cached_metadata({"status":"queued_retry","source_metadata_item":cached})==cached
