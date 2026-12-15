from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

from app.api import routes_sources
from app.downloader import ytdlp


def test_youtube_network_transfer_does_not_hold_global_download_lock(monkeypatch, tmp_path):
    state = {"youtube_download_rate.json": {"timestamps": [], "reservations": []}}
    archive = tmp_path / "youtube_download_archive.txt"
    archive.write_text("", encoding="utf-8")
    acquired_during_transfer = threading.Event()

    class FakeDownloader:
        def download(self, *args, **kwargs):
            def acquire_from_other_thread():
                ok = routes_sources._YOUTUBE_DOWNLOAD_LOCK.acquire(timeout=0.5)
                if ok:
                    acquired_during_transfer.set()
                    routes_sources._YOUTUBE_DOWNLOAD_LOCK.release()

            probe = threading.Thread(target=acquire_from_other_thread)
            probe.start()
            probe.join(timeout=1)
            out = tmp_path / "result.mp4"
            out.write_bytes(b"valid-video")
            return SimpleNamespace(path=out, size=out.stat().st_size, height=720, title="sample")

    monkeypatch.setattr(ytdlp, "YtDlpDownloader", FakeDownloader)
    monkeypatch.setattr(routes_sources, "_youtube_node_day_folder", lambda *args: tmp_path)
    monkeypatch.setattr(routes_sources, "_youtube_download_base_name", lambda *args: "Pelabuhan_Merak")
    monkeypatch.setattr(routes_sources, "_unique_youtube_download_base_name", lambda _dir, base: base)
    monkeypatch.setattr(routes_sources, "_download_archive_path", lambda: archive)
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"max_downloads_per_hour": 30}})
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default=None: state.get(name, default))
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: state.__setitem__(name, value))

    result = routes_sources._download_youtube_authorized(
        {"video_id": "abcdefghijk", "watch_url": "https://www.youtube.com/watch?v=abcdefghijk"},
        {"download_quality": 720, "download_delay_seconds": 8},
    )

    assert result["status"] == "downloaded"
    assert acquired_during_transfer.is_set(), "global lock must be free while network transfer is running"
    rate = state["youtube_download_rate.json"]
    assert rate["reservations"] == []
    assert len(rate["timestamps"]) == 1
    assert "youtube abcdefghijk" in archive.read_text(encoding="utf-8")
