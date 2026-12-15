from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.services import maintenance_service as service


def test_retention_prunes_only_old_terminal_decisions(tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    recent = datetime.now(timezone.utc).isoformat()
    path = tmp_path / "decisions.json"
    path.write_text(json.dumps([
        {"video_id": "old-rejected", "status": "rejected_visual", "at": old},
        {"video_id": "old-pending", "status": "pending_identity_review", "at": old},
        {"video_id": "recent-rejected", "status": "rejected_visual", "at": recent},
    ]), encoding="utf-8")

    removed = service._prune_json_list(path, date_keys=("at",),
        statuses=service._TERMINAL_REJECTION_STATES, days=30)
    rows = json.loads(path.read_text(encoding="utf-8"))
    assert removed == 1
    assert {row["video_id"] for row in rows} == {"old-pending", "recent-rejected"}


def test_safe_remove_refuses_paths_outside_managed_root(tmp_path):
    root = tmp_path / "temporary"
    root.mkdir()
    outside = tmp_path / "important.mp4"
    outside.write_bytes(b"keep")
    assert service._safe_remove(outside, root) == 0
    assert outside.read_bytes() == b"keep"


def test_local_llm_event_metadata_is_normalized_and_weekday_is_recalculated(monkeypatch):
    from app.services import event_metadata_service
    from app.services import ai_connectors

    monkeypatch.setattr(ai_connectors, "get_config", lambda: {"ollama_enabled": True, "ollama_model": "qwen-local"})
    monkeypatch.setattr(ai_connectors, "ollama_status", lambda _cfg: {
        "available": True, "selected_model_available": True, "selected_model": "qwen-local", "base_url": "http://127.0.0.1:11434"
    })
    monkeypatch.setattr(ai_connectors, "_request_json", lambda *_a, **_k: {
        "message": {"content": json.dumps({
            "node_name": "Pel. Ketapang", "event_date": "2026-04-07", "weekday": "Minggu",
            "event_time": "8:30", "timezone": "WIB", "traffic": "padat",
            "evidence": ["tanggal tertulis pada judul"]
        })}
    })
    result = event_metadata_service._parse_local_llm({
        "original_youtube_title": "Pel. Ketapang | Selasa, 7 April 2026 | 08.30 WIB",
        "published_at": "2026-11-27T10:00:00Z",
    })
    assert result["node_name"] == "Pelabuhan Ketapang"
    assert result["event_date"] == "2026-04-07"
    assert result["weekday"] == "Selasa"
    assert result["event_time"] == "08:30"
    assert result["timezone"] == "WIB"
    assert result["traffic"] == "Padat"


def test_report_source_defaults_to_bounded_incremental_discovery():
    from app.api import routes_sources
    row = {"source_id": "report-stream", "scope": "playlist", "created_from_report": False,
           "known_video_ids": ["knownvideo01"], "max_scan": 100}
    parent = {"created_from_report": True, "metadata_full_backfill": False,
              "metadata_full_backfill_explicit": False, "rights_confirmed": True,
              "auto_download_youtube": True}
    routes_sources._apply_report_source_context(row, parent)
    assert row["metadata_full_backfill"] is False
    assert row["max_scan"] == 100
    # Known video IDs do not skip the staged historical backfill; only an
    # explicitly completed durable cursor switches the source to incremental mode.
    assert routes_sources._source_uses_incremental_discovery(row) is False
    row["metadata_backfill_complete"] = False
    row["metadata_history_complete"] = True
    assert routes_sources._source_uses_incremental_discovery(row) is False
    row["metadata_backfill_complete"] = True
    assert routes_sources._source_uses_incremental_discovery(row) is True


def test_parser_preview_updates_event_fields_before_full_ai_analysis():
    root = Path(__file__).resolve().parents[2]
    app_tsx = (root / "frontend/src/downloader/App.tsx").read_text(encoding="utf-8")
    assert "const identifiedEntry: Entry" in app_tsx
    assert "const analysis = matched.analysis_pipeline" in app_tsx
    assert "if (!analysis || analysis.status !== \"completed\") return identifiedEntry" in app_tsx
    assert "recognition?.node_name" in app_tsx and "recognition?.event_date" in app_tsx


def test_shared_visual_contract_keeps_icon_geometry_and_scrollbars_stable():
    root = Path(__file__).resolve().parents[2]
    shared = (root / "frontend/src/shared/platform-visual-contract.css").read_text(encoding="utf-8")
    static = (root / "frontend/public/sources-static/platform-visual-contract.css").read_text(encoding="utf-8")
    assert shared == static
    assert "stroke-width: 1.8 !important" in shared
    assert "stroke-width: 2.15" not in shared
    assert "::-webkit-scrollbar-thumb" in shared
    assert ".analysis-pagination, .yt-pagination" in shared
