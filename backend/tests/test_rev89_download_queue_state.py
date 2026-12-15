from __future__ import annotations

import json
from pathlib import Path


def test_queue_state_updates_existing_row_without_dropping_other_rows(tmp_path, monkeypatch):
    from app.api import routes_sources as rs
    monkeypatch.setattr(rs.paths, "data", tmp_path)
    rs._write_json("youtube_download_queue.json", [
        {"source_id": "s1", "video_id": "abcdefghijk", "queue_status": "queued"},
        {"source_id": "s2", "video_id": "zyxwvutsrqp", "queue_status": "queued"},
    ])
    rs._update_youtube_queue_state("s1", "abcdefghijk", {
        "queue_status": "downloading", "progress_percent": 37.5, "downloaded_bytes": 375,
    })
    rows = rs._read_json("youtube_download_queue.json", [])
    assert len(rows) == 2
    first = next(x for x in rows if x["video_id"] == "abcdefghijk")
    assert first["queue_status"] == "downloading"
    assert first["progress_percent"] == 37.5
    assert first["downloaded_bytes"] == 375


def test_decision_ledger_keeps_rejected_and_deleted_indicators(tmp_path, monkeypatch):
    from app.api import routes_sources as rs
    monkeypatch.setattr(rs.paths, "data", tmp_path)
    rs._append_youtube_decision("abcdefghijk", "rejected", "Tidak relevan", source_id="s1", title="Kandidat")
    rs._append_youtube_decision("abcdefghijk", "deleted_superseded", "Digantikan versi baru", source_id="s1", title="Kandidat")
    rows = rs._read_json("youtube_video_decisions.json", [])
    assert [row["status"] for row in rows] == ["rejected", "deleted_superseded"]
    assert all(row["video_id"] == "abcdefghijk" for row in rows)


def test_inventory_overlay_exposes_live_download_progress(tmp_path, monkeypatch):
    from app.api import routes_sources as rs
    monkeypatch.setattr(rs.paths, "data", tmp_path)
    monkeypatch.setattr(rs.db, "query", lambda *args, **kwargs: [])
    cfg = {"youtube": {"videos": [{"video_id": "abcdefghijk", "download_status": "queued_for_download"}]}}
    rs._write_json("youtube_download_queue.json", [{
        "source_id": "s1", "video_id": "abcdefghijk", "queue_status": "downloading",
        "progress_percent": 62.4, "downloaded_bytes": 624, "total_bytes": 1000,
        "speed": 10, "eta": 38, "updated_at": "2026-11-27T00:00:00+00:00",
    }])
    counts = rs._reconcile_youtube_inventory_download_state(cfg)
    row = cfg["youtube"]["videos"][0]
    assert row["download_status"] == "downloading"
    assert row["download_progress"] == 62.4
    assert row["downloaded_bytes"] == 624
    assert counts["downloading"] == 1


def test_rights_pending_candidates_are_durable_queue_entries():
    from pathlib import Path
    source = Path(__file__).parents[1] / "app" / "api" / "routes_sources.py"
    code = source.read_text(encoding="utf-8")
    assert '"queue_status": "awaiting_rights_confirmation"' in code
    assert '"download_status"] = "awaiting_rights_confirmation"' in code
    assert '"awaiting_rights"' in code


def test_download_progress_callback_is_wired_to_ytdlp():
    from pathlib import Path
    source = Path(__file__).parents[1] / "app" / "api" / "routes_sources.py"
    code = source.read_text(encoding="utf-8")
    assert '_download_youtube_authorized(row, source, _on_download_progress)' in code
    assert '"queue_status": "downloading"' in code
    assert '"progress_percent": float(progress.percent) if progress.percent is not None else None' in code
    assert '"queue_status": "preparing_download"' in code


def test_explicit_rights_confirmation_releases_existing_candidates(tmp_path, monkeypatch):
    from app.api import routes_sources as rs
    monkeypatch.setattr(rs.paths, "data", tmp_path)
    rs._write_json("config.json", {"youtube": {
        "sources": [{"source_id": "s1", "rights_confirmed": False, "auto_download_youtube": False}],
        "videos": [
            {"source_id": "s1", "video_id": "abcdefghijk", "title": "Kandidat", "download_status": "awaiting_rights_confirmation"},
            {"source_id": "s1", "video_id": "zyxwvutsrqp", "title": "Sudah ditolak", "download_status": "rejected_by_user"},
        ],
    }})
    endpoint = next(route.endpoint for route in rs.router.routes
                    if getattr(route, "path", "") == "/api/sources/youtube/sources/{source_id}/authorize-download")
    result = endpoint("s1")
    cfg = rs._read_json("config.json", {})
    queue = rs._read_json("youtube_download_queue.json", [])
    assert result["authorized"] is True
    assert result["queued"] == 1
    assert cfg["youtube"]["sources"][0]["rights_confirmed"] is True
    assert cfg["youtube"]["sources"][0]["auto_download_youtube"] is True
    assert [row["video_id"] for row in queue] == ["abcdefghijk"]
    assert cfg["youtube"]["videos"][0]["download_status"] == "queued_for_download"
