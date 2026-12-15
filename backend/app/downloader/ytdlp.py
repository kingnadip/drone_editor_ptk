"""Modul pengunduhan YouTube berbasis yt-dlp + FFmpeg.

Tidak ada bypass DRM / pembatasan akses: video privat, dihapus, dibatasi usia,
khusus member, atau siaran yang masih berlangsung akan gagal dengan pesan jelas.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Protocol

log = logging.getLogger("app.downloader.ytdlp")

MAX_VIDEO_FILE_BYTES = 20 * 1024 * 1024 * 1024
DISK_RESERVE_BYTES = 10 * 1024**3

def ensure_download_headroom(folder: Path, additional_bytes: int = 0):
    """Pause new/continuing downloads; never delete media to make room."""
    try: free=shutil.disk_usage(folder).free
    except OSError as exc:
        raise DownloadFailedError("Ruang disk tujuan belum dapat diperiksa; retry aman.", True, 300) from exc
    if free < DISK_RESERVE_BYTES + max(0,additional_bytes):
        raise DownloadFailedError("Ruang disk tujuan tidak cukup; unduhan ditunda, file parsial dipertahankan.", True, 900)



class DownloadCancelledError(Exception):
    """Pengunduhan dibatalkan oleh pengguna."""


class DownloadFailedError(Exception):
    def __init__(self, message: str, retryable: bool = False, retry_after_seconds: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after_seconds = max(0, int(retry_after_seconds or 0)) or None


@dataclass
class ProgressInfo:
    stage: str  # "downloading" | "processing"
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    percent: float | None = None
    speed: float | None = None  # byte/detik
    eta: float | None = None  # detik


@dataclass
class DownloadResult:
    path: Path
    size: int
    ext: str
    height: int | None = None
    title: str | None = None
    channel_title: str | None = None
    description: str | None = None
    source_url: str | None = None


ProgressCallback = Callable[[ProgressInfo], None]


class Downloader(Protocol):
    def download_preview(self, url: str, out_dir: Path, duration_seconds: int = 20,
                         max_height: int = 480) -> Path: ...

    def download(
        self,
        url: str,
        out_dir: Path,
        base_name: str,
        quality: int,
        on_progress: ProgressCallback,
        cancel_event: threading.Event,
    ) -> DownloadResult: ...


def build_format_selector(quality: int | None = 0) -> str:
    """Select the highest available video stream without ever exceeding 1080p.

    0/None means "best available" within the platform-wide 1080p ceiling.
    Explicit 480p/720p preferences remain lower ceilings, never quality floors.
    yt-dlp's height filter selects 1080 first and automatically falls back to the
    next-highest available stream below the cap.
    """
    requested = int(quality or 0)
    height = 1080 if requested <= 0 else min(requested, 1080)
    return (
        f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height<={height}]+ba/"
        f"b[height<={height}]/"
        f"bv*[height<={height}]"
    )


# Pemetaan pesan error yt-dlp → pesan bahasa Indonesia. (kata kunci, pesan, retryable)
ERROR_MAP: list[tuple[tuple[str, ...], str, bool]] = [
    (("max-filesize", "melebihi batas maksimum 20 gb", "file is larger than"),
     "Ukuran video melebihi batas maksimum 20 GB per file.", False),
    (("private video",), "Video bersifat privat dan tidak dapat diakses.", False),
    (("video unavailable", "this video is not available", "no longer available"),
     "Video tidak tersedia (dihapus atau tidak dapat diakses).", False),
    (("has been removed", "account associated with this video has been terminated"),
     "Video telah dihapus dari YouTube.", False),
    (("sign in to confirm your age", "age-restricted", "inappropriate for some users"),
     "Video dibatasi usia dan memerlukan login YouTube; tidak diunduh.", False),
    (("members-only", "join this channel"), "Video khusus member channel; tidak dapat diunduh.", False),
    (("not available in your country", "geo restrict", "blocked it in your country"),
     "Video dibatasi wilayah (geo-restricted).", False),
    (("drm",), "Video dilindungi DRM dan tidak dapat diunduh.", False),
    (("this live event will begin", "premieres in", "is_upcoming"),
     "Siaran langsung belum dimulai.", False),
    (("sign in to confirm you", "sign in to confirm you're not a bot", "not a bot", "confirm you're not a bot", "confirm you’re not a bot", "unusual traffic", "captcha"),
     "YouTube sedang menolak permintaan otomatis (verifikasi anti-bot). Jangan ulangi unduhan beruntun. Tunggu 30–60 menit; bila tetap gagal, konfigurasi sesi browser milik Anda melalui YTDLP_COOKIES_FROM_BROWSER atau file cookies yang Anda ekspor sendiri. Ini bukan bypass akses; akun harus memiliki hak menonton video.", False),
    (("http error 429", "too many requests"), "YouTube membatasi permintaan (HTTP 429). Unduhan dijeda sementara; coba lagi setelah cooldown.", True),
    (("http error 403", "http error 401", "forbidden"), "YouTube menolak akses stream (HTTP 401/403). Periksa sesi browser/cookies yang sah dan dukungan PO Token yt-dlp; retry otomatis dihentikan sampai akses diperbaiki.", False),
    (("timed out", "timeout", "connection reset", "connection aborted", "connection refused",
      "actively refused", "winerror 10061", "urlopen error", "temporary failure",
      "network is unreachable", "getaddrinfo", "remote end closed", "incomplete read",
      "unable to download webpage", "http error 5"),
     "Koneksi terputus atau jaringan bermasalah.", True),
    (("ffmpeg", "ffprobe"), "FFmpeg tidak ditemukan atau gagal memproses video.", False),
]


def _is_youtube_verification_error(message: str) -> bool:
    low = (message or "").casefold()
    return any(token in low for token in (
        "sign in to confirm", "not a bot", "confirm you're not a bot", "confirm you’re not a bot",
        "unusual traffic", "captcha", "automated queries"))


def _youtube_cooldown_seconds(message: str) -> int | None:
    low = (message or "").casefold()
    if _is_youtube_verification_error(low):
        return 1800
    if any(token in low for token in ("http error 429", "too many requests", "http error 403", "http error 401")):
        return 900
    return None


def _youtube_retry_policy(message: str, retryable: bool) -> tuple[bool, int | None]:
    """Separate temporary network/cooldown failures from access challenges.

    HTTP 429 is retried only after the provider cooldown. HTTP 401/403 and
    anti-bot challenges are not scheduled automatically because access/session
    repair is required first.
    """
    low = (message or "").casefold()
    if _is_youtube_verification_error(low):
        return False, None
    if any(token in low for token in ("http error 401", "http error 403", "forbidden")):
        return False, None
    if any(token in low for token in ("http error 429", "too many requests")):
        return True, 900
    return bool(retryable), None


def translate_error(message: str) -> tuple[str, bool]:
    low = (message or "").lower()
    for keys, text, retryable in ERROR_MAP:
        if any(k in low for k in keys):
            return text, retryable
    short = (message or "Kesalahan tidak diketahui").replace("ERROR: ", "").strip()
    return f"Gagal mengunduh: {short[:300]}", False


def find_ffmpeg(configured: str | None = None) -> str | None:
    """Resolve FFmpeg from an explicit path, PATH, or the bundled pip wheel.

    imageio-ffmpeg ships a platform-specific executable inside its wheel, so a
    fresh Windows installation no longer needs a separate manual FFmpeg download.
    """
    if configured:
        p = Path(configured)
        if p.is_dir():
            for name in ("ffmpeg.exe", "ffmpeg"):
                if (p / name).is_file():
                    return str(p / name)
        elif p.is_file():
            return str(p)
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg
        bundled = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if bundled.is_file():
            return str(bundled)
    except Exception as exc:
        log.debug("FFmpeg bundled imageio-ffmpeg belum tersedia: %s", exc)
    return None


def yt_dlp_version() -> str | None:
    try:
        from yt_dlp.version import __version__  # type: ignore

        return __version__
    except Exception:
        return None


_SUPPORTED_COOKIE_BROWSERS = {"brave", "chrome", "chromium", "edge", "firefox", "opera", "safari", "vivaldi", "whale"}


def youtube_cookie_options(environ=None) -> dict:
    """Optional user-authorized YouTube session for media downloads only.

    Configure either YTDLP_COOKIES_FILE (Netscape cookie export) OR
    YTDLP_COOKIES_FROM_BROWSER (e.g. chrome, chrome:Default, edge:Profile 1).
    No cookie is read, exported, or enabled unless the operator opts in.
    """
    env = os.environ if environ is None else environ
    cookie_file = str(env.get("YTDLP_COOKIES_FILE") or "").strip().strip('"')
    browser_spec = str(env.get("YTDLP_COOKIES_FROM_BROWSER") or "").strip()
    if cookie_file and browser_spec:
        raise DownloadFailedError(
            "Konfigurasi YouTube ambigu: isi hanya salah satu YTDLP_COOKIES_FILE atau YTDLP_COOKIES_FROM_BROWSER.")
    if cookie_file:
        path = Path(os.path.expandvars(os.path.expanduser(cookie_file)))
        if not path.is_absolute():
            path = Path(__file__).resolve().parents[3] / path
        if not path.is_file():
            raise DownloadFailedError(f"File cookies YouTube tidak ditemukan: {path}")
        return {"cookiefile": str(path)}
    if browser_spec:
        parts = browser_spec.split(":", 1)
        browser = parts[0].strip().lower()
        profile = parts[1].strip() if len(parts) > 1 else None
        if browser not in _SUPPORTED_COOKIE_BROWSERS:
            raise DownloadFailedError(
                "Browser cookies tidak dikenal. Gunakan chrome, edge, firefox, brave, chromium, opera, safari, vivaldi, atau whale.")
        # yt-dlp API expects (browser, profile, keyring, container).
        return {"cookiesfrombrowser": (browser, profile or None, None, None)}
    return {}


def youtube_auth_configuration(environ=None) -> dict:
    """Safe diagnostic: report configuration state without exposing credentials or paths."""
    env = os.environ if environ is None else environ
    cookie_file = str(env.get("YTDLP_COOKIES_FILE") or "").strip().strip('"')
    browser_spec = str(env.get("YTDLP_COOKIES_FROM_BROWSER") or "").strip()
    if cookie_file and browser_spec:
        return {"mode": "invalid", "configured": True, "ready": False,
               "message": "Pilih salah satu sumber cookies, jangan keduanya."}
    if cookie_file:
        path = Path(os.path.expandvars(os.path.expanduser(cookie_file)))
        if not path.is_absolute():
            path = Path(__file__).resolve().parents[3] / path
        return {"mode": "cookie_file", "configured": True, "ready": path.is_file(),
                "message": "Cookie file ditemukan." if path.is_file() else "Cookie file tidak ditemukan."}
    if browser_spec:
        browser = browser_spec.split(":", 1)[0].strip().lower()
        return {"mode": "browser", "configured": True,
                "ready": browser in _SUPPORTED_COOKIE_BROWSERS,
                "browser": browser,
                "message": "Browser session akan dibaca saat unduhan berjalan; browser sebaiknya ditutup bila database terkunci."}
    return {"mode": "anonymous", "configured": False, "ready": True,
            "message": "Unduhan berjalan tanpa sesi browser; sebagian permintaan YouTube dapat meminta verifikasi."}


class YtDlpDownloader:
    def __init__(self, ffmpeg_location: str | None = None, socket_timeout: int = 30):
        self.ffmpeg_location = ffmpeg_location
        self.socket_timeout = socket_timeout

    def _base_opts(self, quality: int) -> dict:
        # Discovery and media download must use the same JavaScript runtime/EJS
        # configuration. Earlier builds enabled Node for metadata only, while
        # the downloader silently used yt-dlp defaults and failed on Windows.
        try:
            from ..services.youtube_source_service import yt_dlp_runtime_options
            runtime_opts = yt_dlp_runtime_options()
        except Exception:
            runtime_opts = {}
        opts: dict = {
            "format": build_format_selector(quality),
            "merge_output_format": "mp4",  # keluaran konsisten; validasi stream dilakukan setelah post-processing
            "noplaylist": True,
            "quiet": True,
            "no_warnings": False,
            "noprogress": True,
            **runtime_opts,
            **youtube_cookie_options(),
            "windowsfilenames": True,
            "restrictfilenames": False,
            "socket_timeout": self.socket_timeout,
            "retries": 4,
            "extractor_retries": 3,
            "file_access_retries": 3,
            "fragment_retries": 6,
            "continuedl": True,
            "overwrites": False,
            "nopart": False,
            "logger": _YtLogger(),
        }
        ffmpeg = find_ffmpeg(self.ffmpeg_location)
        if ffmpeg:
            opts["ffmpeg_location"] = ffmpeg
        return opts

    def download_preview(self, url: str, out_dir: Path, duration_seconds: int = 20,
                         max_height: int = 480) -> Path:
        """Download only a short leading video segment for local AI screening.

        yt-dlp/FFmpeg may include a small keyframe-aligned margin around the requested
        range. The preview contains no full-resolution/full-length media and is stored
        in a temporary directory which the caller must remove after inspection.
        """
        try:
            import yt_dlp  # type: ignore
            from yt_dlp.utils import download_range_func, DownloadError  # type: ignore
        except ImportError as exc:  # pragma: no cover
            raise DownloadFailedError("yt-dlp belum terpasang untuk pemeriksaan sampel.") from exc

        ffmpeg = find_ffmpeg(self.ffmpeg_location)
        if not ffmpeg:
            raise DownloadFailedError("FFmpeg tidak ditemukan; pemeriksaan sampel video dilewati.")
        out_dir.mkdir(parents=True, exist_ok=True)
        for old in out_dir.glob("dvp_ai_sample_*"):
            try:
                if old.is_file(): old.unlink()
            except OSError:
                pass
        max_height = max(240, min(720, int(max_height)))
        duration_seconds = max(8, min(45, int(duration_seconds)))
        opts = self._base_opts(max_height)
        opts.update({
            # Visual-only low resolution: audio is unnecessary for this classifier.
            "format": f"bv*[height<={max_height}]/b[height<={max_height}]",
            # The absolute output template already owns the destination path.
            # Do not pass a redundant `paths` option to yt-dlp.
            "outtmpl": str(out_dir / "dvp_ai_sample_%(id)s.%(ext)s"),
            "noplaylist": True,
            "download_ranges": download_range_func(None, [(0, duration_seconds)]),
            "force_keyframes_at_cuts": False,
            "merge_output_format": "mp4",
            "continuedl": False,
            "overwrites": True,
            "nopart": False,
            "quiet": True,
            "noprogress": True,
        })
        before = {p.resolve() for p in out_dir.glob("dvp_ai_sample_*") if p.is_file()}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except DownloadError as exc:
            msg, retryable = translate_error(str(exc))
            retryable, cooldown = _youtube_retry_policy(str(exc), retryable)
            raise DownloadFailedError(f"Gagal mengambil sampel AI: {msg}", retryable, cooldown) from exc
        except Exception as exc:
            msg, retryable = translate_error(str(exc))
            retryable, cooldown = _youtube_retry_policy(str(exc), retryable)
            raise DownloadFailedError(f"Gagal mengambil sampel AI: {msg}", retryable, cooldown) from exc

        candidates = [p for p in out_dir.glob("dvp_ai_sample_*")
                      if p.is_file() and p.resolve() not in before and p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}]
        if not candidates:
            # Some yt-dlp postprocessors return a resolved filename but do not keep
            # the original template naming in the info dictionary.
            for entry in (info.get("requested_downloads") or []) if isinstance(info, dict) else []:
                fp = entry.get("filepath") or entry.get("_filename")
                if fp and Path(fp).is_file():
                    candidates.append(Path(fp))
            fp = info.get("filepath") or info.get("_filename") if isinstance(info, dict) else None
            if fp and Path(fp).is_file():
                candidates.append(Path(fp))
        if not candidates:
            raise DownloadFailedError("Berkas sampel video tidak ditemukan setelah yt-dlp selesai.")
        return max(candidates, key=lambda item: item.stat().st_mtime)

    def download(
        self,
        url: str,
        out_dir: Path,
        base_name: str,
        quality: int,
        on_progress: ProgressCallback,
        cancel_event: threading.Event,
        archive_file: Path | None = None,
    ) -> DownloadResult:
        try:
            import yt_dlp  # type: ignore
            from yt_dlp.utils import DownloadCancelled, DownloadError  # type: ignore
        except ImportError as exc:  # pragma: no cover
            raise DownloadFailedError("yt-dlp belum terpasang. Jalankan: pip install -r requirements.txt") from exc

        if not find_ffmpeg(self.ffmpeg_location):
            raise DownloadFailedError(
                "FFmpeg tidak ditemukan. Pasang FFmpeg dan tambahkan ke PATH atau isi FFMPEG_LOCATION di .env."
            )

        out_dir.mkdir(parents=True, exist_ok=True)
        ensure_download_headroom(out_dir)
        safe_base = base_name.replace("%", "%%")
        opts = self._base_opts(quality)
        if archive_file is not None:
            archive_file.parent.mkdir(parents=True, exist_ok=True)
            opts["download_archive"] = str(archive_file)
        # The output template is already absolute and includes its destination
        # directory. Supplying yt-dlp `paths` as well is redundant and emits
        # "--paths is ignored" warnings; keep one authoritative output path.
        opts["outtmpl"] = {"default": str(out_dir / f"{safe_base}.%(ext)s")}
        # A single source video may be as large as 20 GiB; yt-dlp also enforces
        # the cap during format selection when upstream size metadata is available.
        opts["max_filesize"] = MAX_VIDEO_FILE_BYTES

        state = {"expected_total": None, "finished_bytes": 0, "current_file": None, "last": 0.0, "last_disk_check": 0.0}

        def progress_hook(d: dict) -> None:
            if cancel_event.is_set():
                raise DownloadCancelled("Dibatalkan oleh pengguna")
            status = d.get("status")
            filename = d.get("filename")
            if status == "downloading":
                if state["current_file"] != filename:
                    state["current_file"] = filename
                downloaded = d.get("downloaded_bytes") or 0
                part_total = d.get("total_bytes") or d.get("total_bytes_estimate")
                if downloaded <= 0:
                    on_progress(ProgressInfo(stage="preparing_stream", downloaded_bytes=0,
                                             total_bytes=int(part_total) if part_total else None,
                                             percent=None))
                    return
                expected = state["expected_total"]
                done = state["finished_bytes"] + downloaded
                if done > MAX_VIDEO_FILE_BYTES:
                    raise DownloadError("Video melebihi batas maksimum 20 GB per file.")
                if expected:
                    total = max(expected, done)
                elif part_total:
                    total = state["finished_bytes"] + part_total
                else:
                    total = None
                percent = min(99.5, done / total * 100) if total else None
                now = time.monotonic()
                if now-state["last_disk_check"]>=5:
                    state["last_disk_check"]=now
                    ensure_download_headroom(out_dir)
                if now - state["last"] < 0.25:
                    return
                state["last"] = now
                on_progress(ProgressInfo(
                    stage="downloading",
                    downloaded_bytes=done,
                    total_bytes=int(total) if total else None,
                    percent=percent,
                    speed=d.get("speed"),
                    eta=d.get("eta"),
                ))
            elif status == "finished":
                state["finished_bytes"] += d.get("total_bytes") or d.get("downloaded_bytes") or 0
                state["current_file"] = None

        def pp_hook(d: dict) -> None:
            if cancel_event.is_set():
                raise DownloadCancelled("Dibatalkan oleh pengguna")
            if d.get("status") == "started":
                on_progress(ProgressInfo(stage="processing"))

        opts["progress_hooks"] = [progress_hook]
        opts["postprocessor_hooks"] = [pp_hook]

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info is None:
                    raise DownloadFailedError("Informasi video tidak dapat dibaca.")
                live_status = info.get("live_status")
                if info.get("is_live") or live_status == "is_live":
                    raise DownloadFailedError(
                        "Siaran langsung masih berlangsung. Unduh setelah siaran selesai (rekaman tersedia).",
                        retryable=False,
                    )
                if live_status == "is_upcoming":
                    raise DownloadFailedError("Siaran langsung belum dimulai.", retryable=False)
                if live_status == "post_live":
                    raise DownloadFailedError(
                        "Siaran baru selesai dan rekaman masih diproses YouTube. Coba lagi nanti.",
                        retryable=True,
                    )
                requested = info.get("requested_formats") or [info]
                sizes = [f.get("filesize") or f.get("filesize_approx") for f in requested]
                if sizes and all(sizes):
                    state["expected_total"] = int(sum(sizes))
                    if state["expected_total"] > MAX_VIDEO_FILE_BYTES:
                        raise DownloadFailedError("Ukuran video melebihi batas maksimum 20 GB per file.", retryable=False)
                    # Separate streams can coexist with a merged output. Reserve conservatively.
                    ensure_download_headroom(out_dir, state["expected_total"]*(2 if len(requested)>1 else 1))
                # Metadata/format resolution can take a while before the first media
                # byte arrives. Keep this phase distinct from an active transfer so the
                # UI never claims "0 MB/s · transfer aktif" while yt-dlp is still resolving.
                on_progress(ProgressInfo(
                    stage="preparing_stream", downloaded_bytes=0,
                    total_bytes=state["expected_total"], percent=None,
                ))
                result_info = ydl.process_ie_result(info, download=True)
        except DownloadCancelled as exc:
            raise DownloadCancelledError(str(exc)) from exc
        except DownloadFailedError:
            raise
        except DownloadError as exc:
            if cancel_event.is_set():
                raise DownloadCancelledError("Dibatalkan oleh pengguna") from exc
            msg, retryable = translate_error(str(exc))
            retryable, cooldown = _youtube_retry_policy(str(exc), retryable)
            # A 429 is eligible only after the provider cooldown. Authentication
            # and anti-bot challenges are terminal until the operator repairs access.
            raise DownloadFailedError(msg, retryable, retry_after_seconds=cooldown) from exc
        except Exception as exc:  # error jaringan tak terduga, dsb.
            if cancel_event.is_set():
                raise DownloadCancelledError("Dibatalkan oleh pengguna") from exc
            msg, retryable = translate_error(str(exc))
            retryable, cooldown = _youtube_retry_policy(str(exc), retryable)
            raise DownloadFailedError(msg, retryable, retry_after_seconds=cooldown) from exc

        path = _resolve_output_path(result_info, out_dir, base_name)
        if path is None or not path.is_file():
            raise DownloadFailedError("File hasil unduhan tidak ditemukan setelah proses selesai.", retryable=True)
        file_size = path.stat().st_size
        if file_size < 64 * 1024:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise DownloadFailedError(
                f"File hasil unduhan tidak valid atau terlalu kecil ({file_size} byte); file parsial dibuang.",
                retryable=True,
            )
        if not _validate_video_file(path, self.ffmpeg_location):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise DownloadFailedError(
                "Unduhan selesai tetapi berkas tidak memiliki stream video yang dapat dibaca FFmpeg; file rusak dibuang.",
                retryable=True,
            )
        return DownloadResult(
            path=path,
            size=file_size,
            ext=path.suffix.lstrip(".").lower(),
            height=result_info.get("height") or info.get("height"),
            title=result_info.get("title") or info.get("title"),
            channel_title=(result_info.get("channel") or result_info.get("uploader")
                           or info.get("channel") or info.get("uploader")),
            description=result_info.get("description") or info.get("description"),
            source_url=result_info.get("webpage_url") or info.get("webpage_url") or url,
        )


def _validate_video_file(path: Path, configured_ffmpeg: str | None = None) -> bool:
    """Reject empty/corrupt outputs before they enter the media library."""
    ffmpeg = find_ffmpeg(configured_ffmpeg)
    if not ffmpeg or not path.is_file() or path.stat().st_size < 64 * 1024:
        return False
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            probe = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=codec_type,width,height",
                 "-of", "json", str(path)],
                capture_output=True, text=True, timeout=25, check=False,
            )
            if probe.returncode == 0:
                import json
                payload = json.loads(probe.stdout or "{}")
                streams = payload.get("streams") or []
                return bool(streams and int(streams[0].get("width") or 0) > 0
                            and int(streams[0].get("height") or 0) > 0)
        except Exception:
            return False
    # ffprobe may not be bundled separately on some Windows installations.
    try:
        check = subprocess.run(
            [ffmpeg, "-v", "error", "-i", str(path), "-map", "0:v:0",
             "-frames:v", "1", "-f", "null", "-"],
            capture_output=True, text=True, timeout=35, check=False,
        )
        return check.returncode == 0
    except Exception:
        return False


def _resolve_output_path(info: dict, out_dir: Path, base_name: str) -> Optional[Path]:
    for d in info.get("requested_downloads") or []:
        fp = d.get("filepath") or d.get("_filename")
        if fp and Path(fp).exists():
            return Path(fp)
    fp = info.get("filepath") or info.get("_filename")
    if fp and Path(fp).exists():
        return Path(fp)
    for ext in ("mp4", "mkv", "webm"):
        p = out_dir / f"{base_name}.{ext}"
        if p.exists():
            return p
    return None


class _YtLogger:
    def debug(self, msg: str) -> None:
        if not msg.startswith("[debug] "):
            log.debug(msg)

    def info(self, msg: str) -> None:
        log.debug(msg)

    def warning(self, msg: str) -> None:
        log.warning(msg)

    def error(self, msg: str) -> None:
        log.error(msg)
