from __future__ import annotations

import json
from pathlib import Path

from app.api import routes_sources


def test_title_name_match_is_sufficient_and_short_circuits_visual_gate():
    item = {"title": "LIVE Pelabuhan Ketapang", "channel_title": "Kanal Pantauan"}
    source = {"location_label": "Pelabuhan Ketapang", "node_keywords": ["Pelabuhan Ketapang"]}
    item["metadata_screening"] = routes_sources._youtube_metadata_screening(item, source)
    accepted, evidence = routes_sources._youtube_pipeline_eligibility(item, source)
    assert accepted is True
    assert evidence["accepted_by_title"] is True
    assert evidence["basis"] == "title_node_name_match"
    assert evidence["accepted_by_visual"] is False


def test_metadata_name_match_is_an_independent_or_gate():
    item = {
        "title": "LIVE STREAM HARI INI",
        "channel_title": "Pantauan Pelabuhan Ketapang",
        "description": "Pantauan arus kendaraan Pelabuhan Ketapang",
    }
    source = {"location_label": "Pelabuhan Ketapang", "node_keywords": ["Pelabuhan Ketapang"]}
    item["metadata_screening"] = routes_sources._youtube_metadata_screening(item, source)
    accepted, evidence = routes_sources._youtube_pipeline_eligibility(item, source)
    assert accepted is True
    assert evidence["accepted_by_metadata"] is True
    assert evidence["accepted_by_visual"] is False


def test_suppression_purges_source_queue_archive_and_downloader_history(tmp_path, monkeypatch):
    monkeypatch.setattr(routes_sources.paths, "data", tmp_path)
    history_dir = tmp_path / "history"
    history_dir.mkdir()

    class Job:
        metadata = {"source_video_id": "abcdefghijk", "source_manager_type": "youtube"}
        output_path = str(tmp_path / "missing.mp4")

    class Batch:
        jobs = [Job()]

    class Manager:
        def __init__(self):
            self.batches = {"source_test": Batch()}
            self.history_dir = history_dir
        def save(self, batch):
            raise AssertionError("empty batch must be deleted, not saved")

    manager = Manager()
    monkeypatch.setattr(routes_sources, "_DOWNLOAD_MANAGER", manager)
    routes_sources._write_json("config.json", {
        "youtube": {
            "enabled": True,
            "sources": [{"source_id": "s1", "known_video_ids": ["abcdefghijk", "lmnopqrstuv"]}],
            "videos": [{"video_id": "abcdefghijk"}, {"video_id": "lmnopqrstuv"}],
        }
    })
    routes_sources._write_json("youtube_download_queue.json", [
        {"source_id": "s1", "video_id": "abcdefghijk"},
        {"source_id": "s1", "video_id": "lmnopqrstuv"},
    ])
    archive = routes_sources._download_archive_path()
    archive.write_text("youtube https://example.invalid abcdefghijk\nyoutube https://example.invalid lmnopqrstuv\n", encoding="utf-8")

    routes_sources._suppress_youtube_video_id("abcdefghijk", "Operator rejected")

    suppressed = json.loads((tmp_path / "source_manager" / "suppressed_video_ids.json").read_text(encoding="utf-8"))
    config = json.loads((tmp_path / "source_manager" / "config.json").read_text(encoding="utf-8"))
    queue = json.loads((tmp_path / "source_manager" / "youtube_download_queue.json").read_text(encoding="utf-8"))
    assert "abcdefghijk" in suppressed
    assert [row["video_id"] for row in config["youtube"]["videos"]] == ["lmnopqrstuv"]
    assert config["youtube"]["sources"][0]["known_video_ids"] == ["lmnopqrstuv"]
    assert [row["video_id"] for row in queue] == ["lmnopqrstuv"]
    assert "abcdefghijk" not in archive.read_text(encoding="utf-8")
    assert "source_test" not in manager.batches
