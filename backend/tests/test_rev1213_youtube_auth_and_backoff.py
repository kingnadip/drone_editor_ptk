from pathlib import Path

import pytest

from app.downloader.ytdlp import (
    DownloadFailedError,
    _is_youtube_verification_error,
    _youtube_cooldown_seconds,
    translate_error,
    youtube_auth_configuration,
    youtube_cookie_options,
)


def test_youtube_bot_challenge_is_not_immediately_retryable():
    message, retryable = translate_error("ERROR: [youtube] Sign in to confirm you're not a bot")
    assert "verifikasi anti-bot" in message
    assert retryable is False
    assert _is_youtube_verification_error("Sign in to confirm you're not a bot")
    assert _youtube_cooldown_seconds("Sign in to confirm you're not a bot") == 1800
    assert _youtube_cooldown_seconds("HTTP Error 429: Too Many Requests") == 900
    assert _youtube_cooldown_seconds("socket timed out") is None


def test_http_429_is_transient_and_actionable():
    message, retryable = translate_error("HTTP Error 429: Too Many Requests")
    assert "HTTP 429" in message
    assert retryable is True


def test_cookie_file_configuration_is_explicit_and_validated(tmp_path):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    options = youtube_cookie_options({"YTDLP_COOKIES_FILE": str(cookie_file)})
    assert options == {"cookiefile": str(cookie_file)}
    status = youtube_auth_configuration({"YTDLP_COOKIES_FILE": str(cookie_file)})
    assert status["mode"] == "cookie_file" and status["ready"] is True


def test_browser_cookie_configuration_supports_profiles():
    options = youtube_cookie_options({"YTDLP_COOKIES_FROM_BROWSER": "chrome:Default"})
    assert options["cookiesfrombrowser"] == ("chrome", "Default", None, None)
    status = youtube_auth_configuration({"YTDLP_COOKIES_FROM_BROWSER": "edge:Profile 1"})
    assert status["mode"] == "browser" and status["browser"] == "edge"


def test_cookie_configuration_rejects_ambiguous_or_missing_sources(tmp_path):
    with pytest.raises(DownloadFailedError, match="Konfigurasi YouTube ambigu"):
        youtube_cookie_options({"YTDLP_COOKIES_FILE": "cookies.txt", "YTDLP_COOKIES_FROM_BROWSER": "chrome"})
    with pytest.raises(DownloadFailedError, match="tidak ditemukan"):
        youtube_cookie_options({"YTDLP_COOKIES_FILE": str(tmp_path / "missing.txt")})
    with pytest.raises(DownloadFailedError, match="Browser cookies tidak dikenal"):
        youtube_cookie_options({"YTDLP_COOKIES_FROM_BROWSER": "unknown-browser"})


def test_cookie_health_never_exposes_cookie_file_path(tmp_path):
    cookie_file = tmp_path / "private-cookies.txt"
    cookie_file.write_text("secret", encoding="utf-8")
    status = youtube_auth_configuration({"YTDLP_COOKIES_FILE": str(cookie_file)})
    assert str(cookie_file) not in repr(status)


def test_downloader_base_options_apply_opted_in_browser_cookies(monkeypatch):
    from app.downloader.ytdlp import YtDlpDownloader
    monkeypatch.setenv("YTDLP_COOKIES_FROM_BROWSER", "chrome:Default")
    monkeypatch.delenv("YTDLP_COOKIES_FILE", raising=False)
    opts = YtDlpDownloader()._base_opts(1080)
    assert opts["cookiesfrombrowser"] == ("chrome", "Default", None, None)


def test_source_download_propagates_verification_cooldown_and_releases_reservation(monkeypatch, tmp_path):
    from app.api import routes_sources
    from app.downloader import ytdlp

    state = {"youtube_download_rate.json": {"timestamps": [], "reservations": []}}
    archive = tmp_path / "archive.txt"
    archive.write_text("", encoding="utf-8")

    class FakeDownloader:
        def download(self, *args, **kwargs):
            raise DownloadFailedError("YouTube sedang menolak permintaan otomatis (verifikasi anti-bot).", False, 1800)

    monkeypatch.setattr(ytdlp, "YtDlpDownloader", FakeDownloader)
    monkeypatch.setattr(routes_sources, "_youtube_node_day_folder", lambda *args: tmp_path)
    monkeypatch.setattr(routes_sources, "_youtube_download_base_name", lambda *args: "TestVideo")
    monkeypatch.setattr(routes_sources, "_unique_youtube_download_base_name", lambda _dir, base: base)
    monkeypatch.setattr(routes_sources, "_download_archive_path", lambda: archive)
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"max_downloads_per_hour": 30}})
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default=None: state.get(name, default))
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: state.__setitem__(name, value))

    result = routes_sources._download_youtube_authorized(
        {"video_id": "abcdefghijk", "watch_url": "https://www.youtube.com/watch?v=abcdefghijk"},
        {"download_quality": 720, "download_delay_seconds": 8},
    )
    assert result["status"] == "failed"
    assert result["retry_after_seconds"] == 1800
    assert state["youtube_download_rate.json"]["reservations"] == []


def test_youtube_health_exposes_auth_state_without_secrets(monkeypatch):
    from app.api import routes_sources
    monkeypatch.setenv("YTDLP_COOKIES_FROM_BROWSER", "chrome")
    monkeypatch.delenv("YTDLP_COOKIES_FILE", raising=False)
    health = routes_sources.youtube_connector_health()
    assert health["download_auth"]["mode"] == "browser"
    assert health["download_auth"]["browser"] == "chrome"
    assert "cookie" not in repr(health["download_auth"]).casefold() or "cookie_file" not in repr(health["download_auth"])
