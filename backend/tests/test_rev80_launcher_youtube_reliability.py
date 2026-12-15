from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_whatsapp_parser_starts_blank_and_does_not_persist_report_text():
    app = (ROOT / "frontend/src/downloader/App.tsx").read_text(encoding="utf-8")
    component = (ROOT / "frontend/src/downloader/components/ReportInput.tsx").read_text(encoding="utf-8")
    assert 'const [text, setText] = useState("")' in app
    assert "save({ text })" not in app
    assert "URL channel/Streams atau playlist dikelola sebagai sumber pada Manajemen Sumber" in component
    assert "youtube.com/live" not in component


def test_launcher_exposes_permanent_cleanup_menu_and_safe_confirmation():
    launcher = (ROOT / "start.bat").read_text(encoding="utf-8")
    cleanup_bat = (ROOT / "scripts/ops/CLEANUP_PERMANENT.bat").read_text(encoding="utf-8")
    cleanup_py = (ROOT / "scripts/ops/cleanup_permanent.py").read_text(encoding="utf-8")
    menu = (ROOT / "start.bat").read_text(encoding="utf-8")
    assert "DRONE VIDEO PLATFORM" in launcher and "start.bat" in launcher
    assert "6. Hapus permanen" in menu
    assert "CLEANUP_PERMANENT.bat" in menu
    assert 'HAPUS PERMANEN' in cleanup_py
    assert "source_zip_archives" in cleanup_py
    assert "127.0.0.1:{port}/api/health" in cleanup_py
    assert "pause" in cleanup_bat


def test_cleanup_preview_includes_only_zip_archives_from_source_manager(tmp_path, monkeypatch):
    from app.api import routes_storage
    from app.core.config import paths

    monkeypatch.setattr(paths, "data", tmp_path)
    monkeypatch.setattr(paths, "temporary", tmp_path / "temporary")
    monkeypatch.setattr(paths, "exports", tmp_path / "exports")
    monkeypatch.setattr(paths, "models", tmp_path / "models")
    monkeypatch.setattr(paths, "dataset", tmp_path / "models" / "dataset")
    monkeypatch.setattr(paths, "logs", tmp_path / "logs")
    folder = tmp_path / "cloud_sources" / "old-import"
    folder.mkdir(parents=True)
    archive = folder / "old_source.zip"
    archive.write_bytes(b"old zip")
    original = folder / "source.mp4"
    original.write_bytes(b"keep video")

    preview = routes_storage.cleanup_preview()
    assert preview["categories"]["source_zip_archives"]["count"] == 1
    result = routes_storage.cleanup(routes_storage.CleanupRequest(
        categories=["source_zip_archives"], confirmation="HAPUS PERMANEN"))
    assert result["deleted_count"] == 1
    assert not archive.exists()
    assert original.exists()


def test_youtubei_bridge_does_not_call_removed_resolve_url_endpoint():
    bridge = (ROOT / "backend/youtube_bridge/index.mjs").read_text(encoding="utf-8")
    assert "yt.resolveURL(" not in bridge
    assert "navigation/resolve_url" not in bridge
    assert "const response = await fetch(rootUrl" in bridge
    assert "input.channel_id" in bridge


def test_piped_fallback_is_skipped_for_streams_and_playlist():
    from app.services.youtube_source_service import YouTubeSourceError, _piped_discover

    with pytest.raises(YouTubeSourceError, match="Piped dilewati"):
        _piped_discover("streams", "https://www.youtube.com/channel/UC" + "a" * 22 + "/streams", None, None, 10)
    with pytest.raises(YouTubeSourceError, match="Piped dilewati"):
        _piped_discover("playlist", "https://www.youtube.com/playlist?list=PL1234567890", "PL1234567890", None, 10)


def test_channel_page_resolver_strips_tab_path_and_uses_public_page(monkeypatch):
    from app.services import youtube_source_service as service

    captured = {}
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, _limit): return b'{"externalId":"UC1234567890123456789012"}'
    def fake_open(request, timeout=0):
        captured["url"] = request.full_url
        return Response()
    monkeypatch.setattr(service.urllib.request, "urlopen", fake_open)
    result = service._resolve_channel_id_from_public_page("https://www.youtube.com/@sample/streams")
    assert result == "UC1234567890123456789012"
    assert captured["url"] == "https://www.youtube.com/@sample"


def test_detector_bootstrap_uses_rtdetrv4_by_default_and_does_not_retry_incompatible_nanodet(monkeypatch):
    from app.services import ai_service

    monkeypatch.delenv("DVP_ENABLE_NANODET", raising=False)
    monkeypatch.setattr(ai_service, "start_rtdetrv4_bootstrap", lambda **kwargs: {
        "state": "ready", "ready": True, "progress_percent": 100, "error": None,
    })
    monkeypatch.setitem(ai_service._RTDETRV4_STATE, "ready", True)
    monkeypatch.setattr(ai_service, "ensure_pretrained_nanodet", lambda **kwargs: (_ for _ in ()).throw(
        AssertionError("NanoDet must not be downloaded by default")))
    status = ai_service.start_detector_bootstrap()
    assert status["ready"] is True
    assert status["active_model"] == "rtdetrv4-s-coco"


def test_startup_repairs_outdated_ytdlp_even_when_other_imports_are_healthy():
    startup = (ROOT / "scripts/ops/startup.py").read_text(encoding="utf-8")
    requirements = (ROOT / "backend/requirements.txt").read_text(encoding="utf-8")
    assert "Version(__version__) >= Version('2026.11.23')" in startup
    assert "yt-dlp[default]>=2026.11.23" in requirements


def test_persistent_youtube_sources_have_capped_exponential_backoff():
    routes = (ROOT / "backend/app/api/routes_sources.py").read_text(encoding="utf-8")
    assert "skipped_backoff" in routes
    assert "metadata_next_retry_at" in routes
    assert "min(360, 5 * (2 ** min(retry_count - 1, 6)))" in routes
