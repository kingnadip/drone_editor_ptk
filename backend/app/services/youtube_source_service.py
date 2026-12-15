"""Public YouTube discovery using free, no-key metadata connectors.

Primary: yt-dlp (also used by the authorized downloader).
Fallbacks: public YouTube HTML metadata, scoped youtubei.js where supported, Invidious, then Atom/RSS.
Community relays are isolated by a circuit breaker and never treated as authoritative history.

The connectors only discover publicly retrievable metadata. They do not use account
cookies, credentials, DRM/paywall workarounds, member-only access, or anti-bot bypasses.
"""
from __future__ import annotations

import json
import ipaddress
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import unicodedata
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
                 "youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com"}

_MONTHS_ID = {
    "januari": 1, "jan": 1, "februari": 2, "feb": 2, "maret": 3, "mar": 3,
    "april": 4, "apr": 4, "mei": 5, "juni": 6, "jun": 6,
    "juli": 7, "jul": 7, "agustus": 8, "agu": 8, "agt": 8,
    "september": 9, "sep": 9, "oktober": 10, "okt": 10,
    "november": 11, "nov": 11, "desember": 12, "des": 12,
}
_WEEKDAYS_ID = {"senin": "Senin", "selasa": "Selasa", "rabu": "Rabu", "kamis": "Kamis",
                "jumat": "Jumat", "jum'at": "Jumat", "sabtu": "Sabtu", "minggu": "Minggu"}


# Community-operated public metadata relays. They are metadata-only fallbacks;
# media is always downloaded through the local yt-dlp pipeline after the
# application's rights-confirmation gate. Instance operators can change uptime
# or access rules at any time, so every request is best-effort and time-bounded.
INVIDIOUS_INSTANCES = (
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://invidious.tiekoetter.com",
    "https://yt.chocolatemoo53.com",
)
PIPED_INSTANCES = (
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.leptons.xyz",
    "https://pipedapi.nosebs.ru",
    "https://pipedapi-libre.kavin.rocks",
    "https://piped-api.privacy.com.de",
    "https://pipedapi.adminforge.de",
    "https://api.piped.yt",
)
PUBLIC_CONNECTOR_TIMEOUT = 3
PUBLIC_CONNECTOR_RESPONSE_LIMIT = 3 * 1024 * 1024
PUBLIC_CONNECTOR_MAX_PAGES = 20
YOUTUBE_HTML_TIMEOUT = 10
YOUTUBE_HTML_LIMIT = 8 * 1024 * 1024
RELAY_COOLDOWN_SECONDS = 1800
_RELAY_LOCK = threading.RLock()
_RELAY_FAILURES: dict[str, tuple[float, str]] = {}
_YOUTUBE_BRIDGE_INSTALL_LOCK = threading.RLock()
_YOUTUBE_BRIDGE_INSTALL_THREAD: threading.Thread | None = None
_YOUTUBE_BRIDGE_INSTALL_RETRY_AT = 0.0
_YOUTUBE_BRIDGE_INSTALL_ERROR: str | None = None
_LOG = logging.getLogger("app.youtube_sources")



class YouTubeSourceError(RuntimeError):
    pass


def _youtube_dl():
    try:
        import yt_dlp  # type: ignore
    except ImportError as exc:
        raise YouTubeSourceError("yt-dlp belum terpasang. Jalankan start.bat.") from exc
    return yt_dlp


_JS_RUNTIME_CACHE: dict[str, dict] | None = None
_JS_RUNTIME_CACHE_AT = 0.0
_JS_RUNTIME_CACHE_LOCK = threading.Lock()
_JS_RUNTIME_CACHE_TTL = 60.0


def _runtime_version(executable: str) -> tuple[int, int, int] | None:
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True,
                                timeout=1.5, check=False)
        output = (result.stdout or result.stderr or "").strip()
        match = re.search(r"v?(\d+)\.(\d+)(?:\.(\d+))?", output)
        if result.returncode != 0 or not match:
            return None
        return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)
    except (OSError, subprocess.SubprocessError):
        return None


def available_js_runtimes() -> dict:
    """Return cached yt-dlp JS runtime discovery; health probes never spawn repeated version processes."""
    global _JS_RUNTIME_CACHE, _JS_RUNTIME_CACHE_AT
    now = time.monotonic()
    cached = _JS_RUNTIME_CACHE
    if cached is not None and now - _JS_RUNTIME_CACHE_AT < _JS_RUNTIME_CACHE_TTL:
        return {key: dict(value) for key, value in cached.items()}
    if not _JS_RUNTIME_CACHE_LOCK.acquire(timeout=0.05):
        return {key: dict(value) for key, value in (cached or {}).items()}
    try:
        now = time.monotonic()
        if _JS_RUNTIME_CACHE is not None and now - _JS_RUNTIME_CACHE_AT < _JS_RUNTIME_CACHE_TTL:
            return {key: dict(value) for key, value in _JS_RUNTIME_CACHE.items()}
        runtimes: dict[str, dict] = {}
        for name, minimum in (("deno", (2, 3, 0)), ("node", (22, 0, 0))):
            executable = shutil.which(name)
            if executable:
                version = _runtime_version(executable)
                if version and version >= minimum:
                    runtimes[name] = {"path": executable}
        _JS_RUNTIME_CACHE = runtimes
        _JS_RUNTIME_CACHE_AT = time.monotonic()
        return {key: dict(value) for key, value in runtimes.items()}
    finally:
        _JS_RUNTIME_CACHE_LOCK.release()


_available_js_runtimes = available_js_runtimes


def _remote_components(runtimes: dict | None = None) -> list[str]:
    runtimes = runtimes if runtimes is not None else available_js_runtimes()
    # Deno supports EJS npm components; GitHub is the runtime-neutral fallback.
    values = ["ejs:github"]
    if "deno" in runtimes:
        values.insert(0, "ejs:npm")
    return values


def yt_dlp_runtime_options() -> dict:
    """Shared runtime options for discovery AND actual media downloads."""
    runtimes = available_js_runtimes()
    return {"js_runtimes": runtimes, "remote_components": _remote_components(runtimes)}


def _options(limit: int = 0, start_index: int = 1) -> dict:
    logger = _CaptureLogger()
    opts = {
        "quiet": True,
        "no_warnings": False,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "ignoreerrors": True,
        "socket_timeout": 25,
        "retries": 2,
        "extractor_retries": 2,
        "cachedir": False,
        "noprogress": True,
        "sleep_interval_requests": 0.7,
        "logger": logger,
        **yt_dlp_runtime_options(),
    }
    if int(limit or 0) > 0:
        start = max(1, int(start_index or 1))
        opts["playliststart"] = start
        opts["playlistend"] = start + max(1, int(limit)) - 1
    return opts


class _CaptureLogger:
    def __init__(self):
        self.messages: list[str] = []

    def debug(self, _msg):
        pass

    def warning(self, msg):
        text = str(msg).replace("WARNING: ", "").strip()
        if text and text not in self.messages:
            self.messages.append(text[:400])

    def error(self, msg):
        text = str(msg).replace("ERROR: ", "").strip()
        if text and text not in self.messages:
            self.messages.append(text[:400])


def normalize_youtube_url(raw_url: str) -> str:
    """Normalize common raw Chrome address-bar pastes without changing the source."""
    raw = (raw_url or "").strip().strip("<>").strip()
    if not raw:
        return ""
    # Support a user pasting a URL embedded within a sentence or copied with quotes.
    match = re.search(r"https?://[^\s<>\"']+|(?:www\.)?(?:youtube\.com|youtu\.be)/[^\s<>\"']+", raw, re.I)
    if match:
        raw = match.group(0).rstrip(".,;)")
    if raw.startswith("@") or CHANNEL_ID_RE.fullmatch(raw):
        return raw
    parsed = urllib.parse.urlparse(raw if "://" in raw else "https://" + raw)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in {h.removeprefix("www.") for h in YOUTUBE_HOSTS}:
        raise YouTubeSourceError("Tempel URL YouTube yang sah (youtube.com, m.youtube.com, youtu.be) atau handle @channel.")
    if parsed.scheme not in {"http", "https"}:
        raise YouTubeSourceError("Skema URL YouTube tidak didukung.")
    # Keep list/v/playlist identity and tab suffix; strip tracking-only query fields.
    keep = {}
    q = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    for key in ("v", "list", "index", "start", "t"):
        if key in q:
            keep[key] = q[key]
    return urllib.parse.urlunparse(("https", parsed.netloc.lower(), parsed.path.rstrip("/") or "/",
                                   "", urllib.parse.urlencode(keep, doseq=True), ""))


def classify_source(raw_url: str, requested: str = "auto") -> tuple[str, str | None, str | None]:
    # Search sources intentionally have no URL: the saved ytsearchall: marker is
    # an internal identifier, not a URL to normalize or fetch.
    if requested == "search":
        return "search", None, None
    raw = normalize_youtube_url(raw_url)
    if not raw:
        raise YouTubeSourceError("URL sumber YouTube wajib diisi.")
    if raw.startswith("@") or CHANNEL_ID_RE.fullmatch(raw):
        kind = "channel" if requested == "auto" else requested
        if kind not in {"channel", "streams"}:
            raise YouTubeSourceError("Handle/Channel ID hanya untuk mode channel atau Streams.")
        locator = f"https://www.youtube.com/channel/{raw}" if CHANNEL_ID_RE.fullmatch(raw) else raw
        return kind, None, locator

    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    parts = [p for p in parsed.path.split("/") if p]
    query = urllib.parse.parse_qs(parsed.query)
    video_id = ""
    if host == "youtu.be":
        video_id = parts[0] if parts else ""
    elif parsed.path.rstrip("/") == "/watch":
        video_id = (query.get("v") or [""])[0]
    elif len(parts) >= 2 and parts[0] in {"shorts", "live", "embed"}:
        video_id = parts[1]
    playlist_id = (query.get("list") or [None])[0]
    if video_id and not VIDEO_ID_RE.fullmatch(video_id):
        video_id = ""
    if requested == "auto":
        if video_id:
            requested = "video"
        elif playlist_id:
            requested = "playlist"
        elif parts and (parts[0].startswith("@") or parts[0] in {"channel", "user", "c"}):
            requested = "streams" if parts[-1].lower() in {"streams", "live"} else "channel"
        else:
            raise YouTubeSourceError("URL tidak dikenali. Masukkan URL video, playlist, channel, atau tab /streams.")
    if requested == "video":
        if not video_id:
            raise YouTubeSourceError("Mode video memerlukan URL watch, youtu.be, /shorts/, atau /live/.")
        return "video", video_id, None
    if requested == "playlist":
        if not playlist_id or not re.fullmatch(r"[A-Za-z0-9_-]{10,80}", playlist_id):
            raise YouTubeSourceError("Mode playlist memerlukan URL YouTube dengan parameter list=PLAYLIST_ID.")
        return "playlist", playlist_id, None
    if requested in {"channel", "streams"}:
        if not parts or not (parts[0].startswith("@") or parts[0] in {"channel", "user", "c"}):
            raise YouTubeSourceError("Mode channel/Streams memerlukan URL channel atau @handle.")
        return requested, None, raw
    raise YouTubeSourceError("Jenis sumber tidak didukung.")


def _channel_root_page(url: str) -> str:
    """Canonical public channel root; tab suffixes are not used for handle resolution."""
    parsed = urllib.parse.urlparse(url if "://" in url else "https://www.youtube.com/" + str(url).lstrip("/"))
    parts = [p for p in parsed.path.split("/") if p]
    tabs = {"videos", "streams", "live", "shorts", "playlists", "featured", "about", "community"}
    if parts and parts[-1].casefold() in tabs:
        parts = parts[:-1]
    return urllib.parse.urlunparse(("https", "www.youtube.com", "/" + "/".join(parts), "", "", ""))


def is_placeholder_playlist_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(normalize_youtube_url(url))
        playlist_id = (urllib.parse.parse_qs(parsed.query).get("list") or [""])[0].upper()
    except Exception:
        return False
    return bool(playlist_id and any(token in playlist_id for token in
        ("ATTACHED", "PLACEHOLDER", "EXAMPLE", "REPLACE", "TODO", "SAMPLE")))


def is_training_placeholder_playlist_url(url: str) -> bool:
    """Reject known demo playlist IDs only in the dedicated training intake."""
    try:
        parsed = urllib.parse.urlparse(normalize_youtube_url(url))
        playlist_id = (urllib.parse.parse_qs(parsed.query).get("list") or [""])[0].upper()
    except Exception:
        return False
    return playlist_id in {"PL1234567890", "PL0000000000", "PLXXXXXXXXXX"} or is_placeholder_playlist_url(url)


def _channel_page(url: str, scope: str) -> str:
    """Persistent channel discovery is always scoped to public Streams/live."""
    parsed = urllib.parse.urlparse(url if "://" in url else "https://www.youtube.com/" + url.lstrip("/"))
    parts = [p for p in parsed.path.split("/") if p]
    tabs = {"videos", "streams", "live", "shorts", "playlists", "featured"}
    if parts and parts[-1].lower() in tabs:
        parts[-1] = "streams"
    else:
        parts.append("streams")
    return urllib.parse.urlunparse(("https", "www.youtube.com", "/" + "/".join(parts), "", "", ""))


def _channel_playlists_page(url: str) -> str:
    """Return the public channel Playlists tab without changing it to Streams."""
    parsed = urllib.parse.urlparse(url if "://" in url else "https://www.youtube.com/" + url.lstrip("/"))
    host = (parsed.hostname or "").casefold().removeprefix("www.")
    if host not in {"youtube.com", "m.youtube.com"}:
        raise YouTubeSourceError("URL channel untuk tab Playlists bukan host YouTube.")
    parts = [part for part in parsed.path.split("/") if part]
    if not parts or not (parts[0].startswith("@") or parts[0] in {"channel", "user", "c"}):
        raise YouTubeSourceError("URL channel tidak dikenali untuk penemuan tab Playlists.")
    tabs = {"videos", "streams", "live", "shorts", "playlists", "featured", "about", "community"}
    if parts[-1].casefold() in tabs:
        parts[-1] = "playlists"
    else:
        parts.append("playlists")
    return urllib.parse.urlunparse(("https", "www.youtube.com", "/" + "/".join(parts), "", "", ""))


def discover_channel_playlists(source_url: str, max_scan: int = 1000) -> dict:
    """Discover public channel playlist IDs only; this never downloads media.

    The channel Videos/Streams inventory is not used as a proxy for the Playlists
    tab. The cap is configurable (default 1,000; hard safety ceiling 5,000) and
    each accepted playlist is later backfilled by the normal metadata worker.
    """
    page_url = _channel_playlists_page(source_url)
    cap = max(1, min(int(max_scan or 1000), 5000))
    warnings: list[str] = []
    rows: list[dict] = []
    seen: set[str] = set()

    def add_row(row: Any) -> None:
        if not isinstance(row, dict):
            return
        title = str(row.get("title") or row.get("playlist_title") or "Playlist channel").strip()
        urls = [row.get(key) for key in ("webpage_url", "original_url", "url", "watch_url")]
        playlist_id = ""
        for raw in urls:
            value = str(raw or "").strip()
            if not value:
                continue
            try:
                parsed_url = urllib.parse.urlparse(value if "://" in value else "https://www.youtube.com/" + value.lstrip("/"))
                candidate = (urllib.parse.parse_qs(parsed_url.query).get("list") or [""])[0]
            except Exception:
                candidate = ""
            if re.fullmatch(r"[A-Za-z0-9_-]{10,80}", candidate):
                playlist_id = candidate
                break
        raw_id = str(row.get("id") or row.get("playlist_id") or "").strip()
        if not playlist_id and re.fullmatch(r"[A-Za-z0-9_-]{10,80}", raw_id) and len(raw_id) != 11:
            playlist_id = raw_id
        if not playlist_id or playlist_id in seen:
            return
        seen.add(playlist_id)
        rows.append({"playlist_id": playlist_id,
                     "title": (title or "Playlist channel")[:180],
                     "url": f"https://www.youtube.com/playlist?list={playlist_id}"})

    # yt-dlp is the primary extractor and supports a distinct /playlists tab.
    try:
        yt_dlp = _youtube_dl()
        opts = _options(cap)
        with yt_dlp.YoutubeDL(opts) as ydl:
            result = ydl.extract_info(page_url, download=False)
        entries = result.get("entries") if isinstance(result, dict) else None
        for row in entries or []:
            add_row(row)
            if len(rows) >= cap:
                break
    except Exception as exc:
        warnings.append(f"yt-dlp tab Playlists belum berhasil: {str(exc)[:220]}")

    # Some yt-dlp versions return a channel-page object without playlist entries.
    # The public HTML fallback only reads IDs/titles from the channel's own page.
    if not rows:
        try:
            request = urllib.request.Request(page_url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
                "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
            })
            with urllib.request.urlopen(request, timeout=12) as response:
                html = response.read(4 * 1024 * 1024).decode("utf-8", "replace")
            for match in re.finditer(r'"playlistId"\s*:\s*"([A-Za-z0-9_-]{10,80})"', html):
                playlist_id = match.group(1)
                if playlist_id in seen:
                    continue
                context = html[max(0, match.start() - 1800):match.end() + 1800]
                title_match = re.search(r'"title"\s*:\s*\{\s*"runs"\s*:\s*\[\s*\{\s*"text"\s*:\s*"((?:\\.|[^"\\])*)"', context)
                title = "Playlist channel"
                if title_match:
                    try:
                        title = json.loads('"' + title_match.group(1) + '"')
                    except Exception:
                        title = title_match.group(1)
                add_row({"id": playlist_id, "title": title})
                if len(rows) >= cap:
                    break
        except Exception as exc:
            warnings.append(f"HTML tab Playlists belum dapat dibaca: {str(exc)[:220]}")

    return {"source_url": page_url, "items": rows[:cap], "found": len(rows[:cap]),
            "warnings": warnings, "metadata_only": True,
            "note": "Hanya ID dan judul playlist publik yang didaftarkan; riwayat video tiap playlist dipindai oleh worker metadata terpisah."}


def _normalized_tokens(value: str) -> list[str]:
    normalized = unicodedata.normalize("NFKD", str(value or "").casefold())
    normalized = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return re.findall(r"[a-z0-9]+", normalized)


def _node_keyword_matches(text: str, node: str) -> bool:
    """Match exact labels first, then tolerant token overlap for title variants."""
    text_norm = " ".join(_normalized_tokens(text))
    node_tokens = _normalized_tokens(node)
    if not node_tokens:
        return False
    phrase = " ".join(node_tokens)
    if phrase and phrase in text_norm:
        return True
    stop = {"area", "kawasan", "lokasi", "simpul", "dan", "di", "ke", "dari", "menuju", "sekitar", "jalan"}
    important = [token for token in node_tokens if token not in stop]
    if not important:
        important = node_tokens
    text_tokens = set(_normalized_tokens(text))
    overlap = sum(1 for token in important if token in text_tokens)
    # One-word labels must match exactly; multiword labels tolerate a missing
    # generic descriptor (e.g. "Pelabuhan Merak" matching "Pelabuhan Penyeberangan Merak").
    if len(important) == 1:
        return overlap == 1
    return overlap >= 2 and (overlap / len(important)) >= 0.66


def _parse_title_traffic(text: str) -> tuple[str, str]:
    """Extract an explicitly stated traffic condition from a YouTube title.

    Longest phrases are checked first. A negated condition ("tidak padat") is not
    guessed as its positive counterpart; it remains unclassified unless the title
    states a supported canonical condition explicitly.
    """
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    # Prefer an explicit Lalin/Kondisi Lalin field when the uploader provides one.
    explicit = re.search(r"(?:kondisi\s*)?(?:lalin|lalu\s*lintas)\s*[:=\-]\s*([^|,;]+)", raw, re.I)
    target = explicit.group(1).strip() if explicit else raw
    target = re.sub(r"\s+", " ", target).strip()
    patterns = [
        ("Padat Merayap", r"\bpadat\s+merayap\b"),
        ("Ramai Lancar", r"\bramai\s+lancar\b"),
        ("Tidak Teridentifikasi", r"\b(?:tidak|belum)\s+teridentifikasi\b"),
        ("Macet", r"\bmacet\b"),
        ("Padat", r"\bpadat\b"),
        ("Ramai", r"\bramai\b"),
        ("Lancar", r"\blancar\b"),
    ]
    for canonical, pattern in patterns:
        m = re.search(pattern, target, re.I)
        if not m:
            continue
        before = target[max(0, m.start() - 12):m.start()].casefold().strip()
        if re.search(r"\b(?:tidak|belum|kurang)\s*$", before):
            continue
        return canonical, (explicit.group(0) if explicit else m.group(0))
    return "", ""


def parse_title_metadata(title: str, node_keywords: list[str] | None = None) -> dict:
    """Parse title as the primary naming source; report/source metadata can fill gaps."""
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    parts = [p.strip() for p in re.split(r"\s*\|\s*", text) if p.strip()]
    weekday = ""
    found_date = ""
    found_time = ""
    timezone_name = ""
    date_source = ""
    time_source = ""
    date_re = re.compile(r"(?:(senin|selasa|rabu|kamis|jumat|jum'at|sabtu|minggu)\s*,?\s*)?(\d{1,2})\s+([A-Za-zÀ-ÿ]+)\s+(20\d{2})", re.I)
    numeric_dmy_re = re.compile(r"(?:(senin|selasa|rabu|kamis|jumat|jum'at|sabtu|minggu)\s*,?\s*)?(\d{1,2})[./-](\d{1,2})[./-](20\d{2})", re.I)
    iso_date_re = re.compile(r"(?<!\d)(20\d{2})-(\d{1,2})-(\d{1,2})(?!\d)")
    weekday_re = re.compile(r"\b(senin|selasa|rabu|kamis|jumat|jum'at|sabtu|minggu)\b", re.I)
    for part in parts or [text]:
        if not weekday:
            wm = weekday_re.search(part)
            if wm:
                weekday = _WEEKDAYS_ID.get(wm.group(1).casefold(), "")
        dm = date_re.search(part)
        ndm = numeric_dmy_re.search(part) if not dm else None
        idm = iso_date_re.search(part) if not dm and not ndm else None
        try:
            if dm:
                month = _MONTHS_ID.get(dm.group(3).casefold())
                if month:
                    found_date = date(int(dm.group(4)), month, int(dm.group(2))).isoformat()
                    weekday = _WEEKDAYS_ID.get((dm.group(1) or "").casefold(), weekday)
                    date_source = part
            elif ndm:
                found_date = date(int(ndm.group(4)), int(ndm.group(3)), int(ndm.group(2))).isoformat()
                weekday = _WEEKDAYS_ID.get((ndm.group(1) or "").casefold(), weekday)
                date_source = part
            elif idm:
                found_date = date(int(idm.group(1)), int(idm.group(2)), int(idm.group(3))).isoformat()
                date_source = part
        except ValueError:
            pass
        tm = re.search(r"(?:jam\s*)?(\d{1,2})[.:](\d{2})(?:\s*(WIB|WITA|WIT))?", part, re.I)
        if tm and 0 <= int(tm.group(1)) <= 23 and 0 <= int(tm.group(2)) <= 59:
            found_time = f"{int(tm.group(1)):02d}:{int(tm.group(2)):02d}"
            timezone_name = (tm.group(3) or "").upper()
            time_source = part
    parsed_location = ""
    for part in parts:
        # Recognise common Indonesian uploader title patterns; configured node
        # keywords below still take precedence for unambiguous exact locations.
        loc_match = re.match(
            r"^(?:live|siaran\s+langsung|pantauan|pemantauan|monitoring|cctv|kamera\s+pemantau)"
            r"\s+(?:(?:dari|di|area)\s+)?(.+)$", part, re.I
        )
        if loc_match:
            candidate = re.sub(r"\s+", " ", loc_match.group(1)).strip(" -,:;")
            if candidate.casefold() not in {"streaming", "live", "terkini", "hari ini", "online"}:
                # Drop trailing date/time/traffic labels when the title is not
                # pipe-separated cleanly; never treat them as part of location.
                candidate = re.split(
                    r"\b(?:kondisi\s*)?(?:lalin|lalu\s*lintas|jam)\b|"
                    r"\b(?:wib|wita|wit)\b|\b20\d{2}\b|\b\d{1,2}[.:]\d{2}\b",
                    candidate, maxsplit=1, flags=re.I
                )[0].strip(" -,:;")
                parsed_location = candidate
                break
    nodes = [str(x).strip() for x in (node_keywords or []) if str(x).strip()]
    low = text.casefold()
    node_hits = [node for node in nodes if _node_keyword_matches(low, node)]
    if node_hits:
        # Prefer the longest exact configured node label, avoiding parent/child double-match noise.
        node_hits.sort(key=len, reverse=True)
        parsed_location = node_hits[0]
    recorded_traffic, traffic_source = _parse_title_traffic(text)
    return {
        "parsed_weekday": weekday,
        "recorded_date": found_date,
        "recorded_time": found_time,
        "recorded_timezone": timezone_name,
        "parsed_location": parsed_location,
        "recorded_traffic": recorded_traffic,
        "title_traffic_segment": traffic_source,
        "matched_node_keywords": node_hits[:10],
        "title_date_segment": date_source,
        "title_time_segment": time_source,
        "title_separator_count": max(0, len(parts) - 1),
    }


def _iso_from_entry(entry: dict) -> str:
    stamp = entry.get("release_timestamp") or entry.get("timestamp") or entry.get("live_start_time")
    if stamp:
        try:
            return datetime.fromtimestamp(float(stamp), timezone.utc).isoformat(timespec="seconds")
        except (ValueError, TypeError, OSError, OverflowError):
            pass
    raw_iso = str(entry.get("published_at") or entry.get("published") or "").strip()
    if raw_iso:
        try:
            parsed = datetime.fromisoformat(raw_iso.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
        except ValueError:
            pass
    raw = str(entry.get("upload_date") or entry.get("release_date") or "")
    if re.fullmatch(r"\d{8}", raw):
        try:
            return datetime.strptime(raw, "%Y%m%d").replace(tzinfo=timezone.utc).isoformat(timespec="seconds")
        except ValueError:
            pass
    return ""


def _within_dates(entry: dict, date_from: str | None, date_to: str | None, title_meta: dict | None = None) -> tuple[bool, str]:
    stamp = _iso_from_entry(entry)
    if not stamp and title_meta and title_meta.get("recorded_date"):
        stamp = f"{title_meta['recorded_date']}T00:00:00+07:00"
    if not date_from and not date_to:
        return True, stamp
    if not stamp:
        return False, ""
    d = datetime.fromisoformat(stamp.replace("Z", "+00:00")).date()
    if date_from and d < date.fromisoformat(date_from):
        return False, stamp
    if date_to and d > date.fromisoformat(date_to):
        return False, stamp
    return True, stamp


def _entry_video_id(entry: dict) -> str:
    value = str(entry.get("id") or entry.get("video_id") or "").strip()
    if VIDEO_ID_RE.fullmatch(value):
        return value
    url = str(entry.get("url") or entry.get("webpage_url") or entry.get("watch_url") or "")
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host == "youtu.be":
        candidate = parsed.path.strip("/").split("/")[0]
    else:
        candidate = (urllib.parse.parse_qs(parsed.query).get("v") or [""])[0]
        if not candidate:
            bits = [x for x in parsed.path.split("/") if x]
            candidate = bits[1] if len(bits) > 1 and bits[0] in {"shorts", "live", "embed"} else ""
    return candidate if VIDEO_ID_RE.fullmatch(candidate) else ""


def _as_item(entry: dict, scope: str, channel_title: str = "", node_keywords: list[str] | None = None) -> dict | None:
    video_id = _entry_video_id(entry)
    if not video_id:
        return None
    live_status = str(entry.get("live_status") or "").lower()
    is_live = bool(entry.get("is_live")) or live_status == "is_live"
    is_upcoming = live_status == "is_upcoming"
    was_live = live_status in {"was_live", "post_live"} or (scope == "streams" and not is_live and not is_upcoming)
    title = str(entry.get("title") or entry.get("short_title") or "").strip()
    title_meta = parse_title_metadata(title, node_keywords)
    published = _iso_from_entry(entry)
    # upload_date is date-only metadata; _iso_from_entry represents it at midnight
    # for date filtering, but that synthetic timestamp must never become an event hour.
    raw_published = str(entry.get("published_at") or entry.get("published") or "").strip()
    published_has_clock = bool(re.search(r"(?:T|\s)\d{1,2}:\d{2}(?::\d{2})?", raw_published))
    published_at_exact = bool(
        entry.get("release_timestamp") or entry.get("timestamp") or entry.get("live_start_time")
        or published_has_clock
    )
    if not published and title_meta.get("recorded_date"):
        published = f"{title_meta['recorded_date']}T00:00:00+07:00"
    channel = str(entry.get("channel") or entry.get("uploader") or channel_title or "")
    channel_id = str(entry.get("channel_id") or entry.get("uploader_id") or "")
    channel_url = str(entry.get("channel_url") or entry.get("uploader_url") or "")
    description = str(entry.get("description") or "")
    return {
        "video_id": video_id, "title": title, "description": description[:1500],
        "channel_id": channel_id, "channel_title": channel, "channel_url": channel_url,
        "published_at": published, "published_at_exact": published_at_exact,
        "upload_date": str(entry.get("upload_date") or entry.get("release_date") or ""),
        "live_start": str(entry.get("release_timestamp") or "") if is_live else "",
        "duration_seconds": entry.get("duration"), "is_live_now": is_live, "is_upcoming": is_upcoming,
        "is_live_archive": was_live,
        "live_status": live_status or ("is_live" if is_live else "is_upcoming" if is_upcoming else "was_live" if was_live else "not_live"),
        "watch_url": f"https://www.youtube.com/watch?v={video_id}",
        "thumbnail_url": str(entry.get("thumbnail") or ""),
        "privacy_status": "public_or_publicly_retrievable", "metadata_fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "media_status": "metadata_only_requires_authorized_download", "source_scope": scope,
        **title_meta,
    }


def _youtube_text(value: Any) -> str:
    """Read YouTube's simpleText/runs text structures without assuming one renderer."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        if isinstance(value.get("simpleText"), str):
            return value["simpleText"].strip()
        runs = value.get("runs")
        if isinstance(runs, list):
            return "".join(str(row.get("text") or "") for row in runs if isinstance(row, dict)).strip()
        return str(value.get("text") or "").strip()
    return ""


def _extract_assigned_json(html: str, variable_names: tuple[str, ...] = ("ytInitialData",)) -> dict | None:
    """Safely decode a JSON object assigned inside a public YouTube HTML page."""
    decoder = json.JSONDecoder()
    for name in variable_names:
        patterns = (
            rf'(?:var|let|const)\s+{re.escape(name)}\s*=\s*',
            rf'[{re.escape(chr(34))}{re.escape(chr(39))}]{re.escape(name)}[{re.escape(chr(34))}{re.escape(chr(39))}]\s*:\s*',
            rf'\b{re.escape(name)}\s*=\s*',
        )
        for pattern in patterns:
            for match in re.finditer(pattern, html):
                start = html.find("{", match.end())
                if start < 0 or start - match.end() > 64:
                    continue
                try:
                    value, _end = decoder.raw_decode(html[start:])
                except (ValueError, json.JSONDecodeError):
                    continue
                if isinstance(value, dict):
                    return value
    return None


def _youtube_renderer_entries(data: dict, scope: str, limit: int, channel_id: str = "") -> tuple[list[dict], str, str]:
    """Extract public video renderer cards from ytInitialData, including Streams and playlist tabs."""
    rows: list[dict] = []
    seen: set[str] = set()
    channel_title = ""
    resolved_channel_id = channel_id
    stack: list[tuple[Any, int]] = [(data, 0)]
    while stack and len(rows) < max(1, limit):
        value, depth = stack.pop()
        if depth > 48:
            continue
        if isinstance(value, list):
            for child in reversed(value):
                stack.append((child, depth + 1))
            continue
        if not isinstance(value, dict):
            continue
        metadata = value.get("channelMetadataRenderer")
        if isinstance(metadata, dict):
            channel_title = channel_title or str(metadata.get("title") or "")
            candidate_id = str(metadata.get("externalId") or metadata.get("channelId") or "")
            if CHANNEL_ID_RE.fullmatch(candidate_id):
                resolved_channel_id = candidate_id

        video_id = str(value.get("videoId") or value.get("video_id") or "")
        title = _youtube_text(value.get("title") or value.get("headline"))
        if VIDEO_ID_RE.fullmatch(video_id) and title and video_id not in seen:
            seen.add(video_id)
            owner = (_youtube_text(value.get("ownerText")) or _youtube_text(value.get("shortBylineText"))
                     or _youtube_text(value.get("longBylineText")) or channel_title)
            owner_id = ""
            for owner_run in ((value.get("ownerText") or {}).get("runs", [])
                              if isinstance(value.get("ownerText"), dict) else []):
                endpoint = owner_run.get("navigationEndpoint", {}) if isinstance(owner_run, dict) else {}
                browse = endpoint.get("browseEndpoint", {}) if isinstance(endpoint, dict) else {}
                candidate = str(browse.get("browseId") or "") if isinstance(browse, dict) else ""
                if CHANNEL_ID_RE.fullmatch(candidate):
                    owner_id = candidate
                    resolved_channel_id = resolved_channel_id or candidate
                    break
            badges_text = json.dumps(value.get("badges") or [], ensure_ascii=False).casefold()
            overlay_text = json.dumps(value.get("thumbnailOverlays") or [], ensure_ascii=False).casefold()
            live_now = ('"style":"live"' in badges_text or '"style": "live"' in badges_text
                        or '"label":"live"' in badges_text or '"label": "live"' in badges_text or "badge_style_type_live_now" in badges_text
                        or '"style":"live"' in overlay_text or '"style": "live"' in overlay_text
                        or "badge_style_type_live_now" in overlay_text)
            upcoming = bool(value.get("upcomingEventData") or value.get("upcoming_event_data"))
            length = _youtube_text(value.get("lengthText") or value.get("thumbnailOverlays"))
            duration = None
            match = re.search(r"(?:(\d+):)?(\d{1,2}):(\d{2})$", length)
            if match:
                h, m, sec = match.groups()
                duration = int(h or 0) * 3600 + int(m) * 60 + int(sec)
            thumbs = value.get("thumbnail", {}).get("thumbnails", []) if isinstance(value.get("thumbnail"), dict) else []
            thumb = str(thumbs[-1].get("url") or "") if thumbs and isinstance(thumbs[-1], dict) else ""
            published_text = _youtube_text(value.get("publishedTimeText") or value.get("published_time_text"))
            description = _youtube_text(value.get("descriptionSnippet") or value.get("description"))
            item = {
                "id": video_id, "video_id": video_id, "title": title, "description": description[:1500],
                "channel": owner, "uploader": owner, "channel_id": owner_id or resolved_channel_id,
                "channel_url": f"https://www.youtube.com/channel/{owner_id or resolved_channel_id}" if (owner_id or resolved_channel_id) else "",
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
                "thumbnail": thumb, "thumbnail_url": thumb, "duration": duration,
                "duration_seconds": duration, "published_text": published_text,
                "is_live": live_now, "is_live_now": live_now, "is_upcoming": upcoming,
                "live_status": "is_live" if live_now else "is_upcoming" if upcoming else "was_live" if scope == "streams" else "not_live",
            }
            rows.append(item)
        for key, child in reversed(list(value.items())):
            # Limit traversal to data branches. Other renderer objects are still
            # traversed because the desired renderer may be wrapped in richItemRenderer.
            if isinstance(child, (dict, list)):
                stack.append((child, depth + 1))
    return rows, channel_title, resolved_channel_id


def _youtube_html_discover(source_url: str, scope: str, token: str | None, max_scan: int,
                           channel_id: str = "") -> dict:
    """Read public tab HTML; if tab route is unavailable, resolve the channel root."""
    if scope == "playlist":
        page_urls = [f"https://www.youtube.com/playlist?list={urllib.parse.quote(str(token or ''))}"]
    elif scope in {"channel", "streams"}:
        page_urls = [_channel_page(source_url, scope), _channel_root_page(source_url)]
    else:
        raise YouTubeSourceError(f"HTML fallback tidak mendukung scope {scope}.")
    cap = min(max(1, int(max_scan or 50000)), 50000)
    errors = []
    for page_url in list(dict.fromkeys(page_urls)):
        request = urllib.request.Request(page_url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
        })
        try:
            with urllib.request.urlopen(request, timeout=YOUTUBE_HTML_TIMEOUT) as response:
                raw = response.read(YOUTUBE_HTML_LIMIT + 1)
                status = getattr(response, "status", 200)
            if status != 200: raise YouTubeSourceError(f"Halaman publik YouTube HTTP {status}.")
            if len(raw) > YOUTUBE_HTML_LIMIT: raise YouTubeSourceError("Halaman publik YouTube melebihi batas 8 MB.")
            html = raw.decode("utf-8", "replace")
        except Exception as exc:
            errors.append(f"{urllib.parse.urlparse(page_url).path}: {str(exc)[:180]}")
            continue
        data = _extract_assigned_json(html)
        if not data:
            errors.append(f"{urllib.parse.urlparse(page_url).path}: ytInitialData tidak ditemukan")
            continue
        items, title, discovered_channel_id = _youtube_renderer_entries(data, scope, cap, channel_id)
        if items:
            return {"items": items, "channel_title": title, "channel_id": discovered_channel_id,
                    "scanned": len(items), "pages": 1, "engine": "YouTube public HTML (first page)",
                    "history_complete": False,
                    "warnings": ["HTML hanya memberi kartu metadata halaman pertama; continuation dilakukan extractor utama."]}
        # The channel root may expose channelMetadataRenderer without video cards.
        # That is enough to feed the stable channel ID into youtubei.js getLiveStreams().
        if scope in {"streams", "channel"} and discovered_channel_id:
            return {"items": [], "channel_title": title, "channel_id": discovered_channel_id,
                    "scanned": 0, "pages": 1, "engine": "YouTube public channel identity HTML",
                    "history_complete": False,
                    "warnings": ["Tab tidak memuat kartu pada HTML; ID channel berhasil di-resolve dari halaman utama dan diteruskan ke InnerTube."]}
        errors.append(f"{urllib.parse.urlparse(page_url).path}: tidak ada kartu video publik")
    raise YouTubeSourceError("Fallback HTML YouTube tidak tersedia: " + "; ".join(errors[:3]))


def _node_bridge_path() -> Path:
    return Path(__file__).resolve().parents[2] / "youtube_bridge" / "index.mjs"



def _hidden_subprocess_kwargs() -> dict:
    """Prevent child console flashes from background YouTube/npm workers on Windows."""
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0), "startupinfo": startupinfo}

def _schedule_youtube_bridge_install() -> str:
    """Install the pinned no-key bridge in the background once when Node/npm exist."""
    global _YOUTUBE_BRIDGE_INSTALL_THREAD, _YOUTUBE_BRIDGE_INSTALL_RETRY_AT, _YOUTUBE_BRIDGE_INSTALL_ERROR
    bridge = _node_bridge_path()
    marker = bridge.parent / "node_modules" / "youtubei.js" / "package.json"
    if marker.is_file():
        return "ready"
    with _YOUTUBE_BRIDGE_INSTALL_LOCK:
        if _YOUTUBE_BRIDGE_INSTALL_THREAD and _YOUTUBE_BRIDGE_INSTALL_THREAD.is_alive():
            return "running"
        if time.monotonic() < _YOUTUBE_BRIDGE_INSTALL_RETRY_AT:
            return "backoff"
        node = shutil.which("node")
        npm = shutil.which("npm") or shutil.which("npm.cmd")
        if not node or not npm:
            _YOUTUBE_BRIDGE_INSTALL_ERROR = "Node.js/npm belum tersedia pada PATH. Jalankan start.bat untuk menyiapkan runtime."
            return "unavailable"
        def worker():
            global _YOUTUBE_BRIDGE_INSTALL_RETRY_AT, _YOUTUBE_BRIDGE_INSTALL_ERROR
            args = [npm, "install", "--no-audit", "--no-fund", "--prefer-online", "--fetch-retries=2", "--fetch-timeout=45000"]
            command = (["cmd.exe", "/d", "/s", "/c", subprocess.list2cmdline(args)] if os.name == "nt" else args)
            try:
                result = subprocess.run(command, cwd=str(bridge.parent), capture_output=True, text=True,
                                        timeout=240, check=False, **_hidden_subprocess_kwargs())
                if result.returncode == 0 and marker.is_file():
                    with _YOUTUBE_BRIDGE_INSTALL_LOCK:
                        _YOUTUBE_BRIDGE_INSTALL_ERROR = None
                        _YOUTUBE_BRIDGE_INSTALL_RETRY_AT = 0.0
                    _LOG.info("Fallback youtubei.js berhasil dipasang saat discovery berjalan.")
                    return
                detail = (result.stderr or result.stdout or "npm install tidak menghasilkan youtubei.js/package.json")[-500:]
                _YOUTUBE_BRIDGE_INSTALL_ERROR = detail
                _LOG.warning("Pemasangan background youtubei.js gagal: %s", detail)
            except Exception as exc:
                _YOUTUBE_BRIDGE_INSTALL_ERROR = f"{type(exc).__name__}: {str(exc)[:300]}"
                _LOG.warning("Pemasangan background youtubei.js gagal: %s", _YOUTUBE_BRIDGE_INSTALL_ERROR)
            finally:
                if not marker.is_file():
                    with _YOUTUBE_BRIDGE_INSTALL_LOCK:
                        _YOUTUBE_BRIDGE_INSTALL_RETRY_AT = time.monotonic() + 1800
        _YOUTUBE_BRIDGE_INSTALL_THREAD = threading.Thread(target=worker, name="youtubei-bridge-install", daemon=True)
        _YOUTUBE_BRIDGE_INSTALL_THREAD.start()
        return "started"


def _youtubei_discover(source_url: str, kind: str, token: str | None, query: str | None,
                       max_scan: int, node_keywords: list[str] | None = None,
                       node_keyword_offset: int = 0, channel_id: str = "",
                       start_index: int = 1) -> dict:
    node = shutil.which("node")
    bridge = _node_bridge_path()
    package_marker = bridge.parent / "node_modules" / "youtubei.js" / "package.json"
    if not node or not bridge.exists():
        raise YouTubeSourceError("Fallback youtubei.js belum siap: Node.js atau bridge tidak tersedia. Jalankan start.bat untuk menyiapkan runtime.")
    if not package_marker.exists():
        install_state = _schedule_youtube_bridge_install()
        if install_state in {"started", "running"}:
            raise YouTubeSourceError("Fallback youtubei.js sedang dipasang otomatis di background; discovery akan mencoba lagi pada siklus berikutnya tanpa menunggu instalasi.")
        if install_state == "backoff":
            raise YouTubeSourceError("Pemasangan youtubei.js sebelumnya gagal; retry instalasi dibatasi 30 menit agar discovery tidak macet. Periksa koneksi/npm atau jalankan start.bat.")
        raise YouTubeSourceError(_YOUTUBE_BRIDGE_INSTALL_ERROR or "Node.js/npm belum tersedia; jalankan start.bat saat internet tersedia.")
    payload = {"source_url": source_url, "scope": kind, "token": token, "query": query,
               "channel_id": channel_id or "", "max_scan": max_scan,
               "start_index": max(1, int(start_index or 1)), "node_keywords": node_keywords or [],
               "node_keyword_offset": int(node_keyword_offset or 0)}
    try:
        timeout = max(30, min(int(os.environ.get("DVP_YOUTUBEI_TIMEOUT_SECONDS", "180") or 180), 300))
        result = subprocess.run([node, str(bridge)], input=json.dumps(payload, ensure_ascii=False),
                                capture_output=True, text=True, cwd=str(bridge.parent), timeout=timeout, check=False,
                                **_hidden_subprocess_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        raise YouTubeSourceError(f"Fallback youtubei.js tidak dapat dijalankan: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "Proses Node berakhir tanpa detail.").strip()[-900:]
        raise YouTubeSourceError(f"Fallback youtubei.js gagal: {detail}")
    try:
        data = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise YouTubeSourceError("Fallback youtubei.js memberi respons JSON yang tidak valid.") from exc
    if not isinstance(data, dict) or data.get("error"):
        raise YouTubeSourceError(str(data.get("error") if isinstance(data, dict) else "Respons kosong")[:700])
    if result.stderr and result.stderr.strip():
        data.setdefault("warnings", []).append(result.stderr.strip()[-500:])
    return data


def _resolve_channel_id_from_public_page(source_url: str) -> str:
    if not source_url:
        return ""
    match = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", source_url)
    if match:
        return match.group(1)
    parsed_source = urllib.parse.urlparse(source_url)
    parts = [part for part in parsed_source.path.split("/") if part]
    if parts and parts[-1].casefold() in {"videos", "streams", "live", "shorts", "playlists", "featured"}:
        parts = parts[:-1]
    page_url = urllib.parse.urlunparse(("https", parsed_source.netloc or "www.youtube.com",
                                        "/" + "/".join(parts), "", "", ""))
    request = urllib.request.Request(page_url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
        "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
    })
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            html = response.read(3 * 1024 * 1024).decode("utf-8", "replace")
    except Exception:
        return ""
    for pattern in (r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
                    r'"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
                    r'"browseId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
                    r'channel_id=(UC[A-Za-z0-9_-]{22})'):
        found = re.search(pattern, html)
        if found:
            return found.group(1)
    return ""



def _public_json(base: str, path: str, timeout: int = PUBLIC_CONNECTOR_TIMEOUT) -> Any:
    """Fetch a JSON metadata endpoint from a hard-coded public community instance."""
    parsed_base = urllib.parse.urlparse(base)
    host = (parsed_base.hostname or "").casefold()
    if parsed_base.scheme != "https" or not host or parsed_base.username or parsed_base.password:
        raise YouTubeSourceError("Host fallback komunitas tidak dikenali.")
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            raise YouTubeSourceError("Alamat fallback bukan host publik.")
    except ValueError:
        if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal")):
            raise YouTubeSourceError("Alamat fallback lokal tidak diizinkan.")
    request = urllib.request.Request(
        base.rstrip("/") + "/" + path.lstrip("/"),
        headers={
            "User-Agent": "DroneVideoPlatform/Rev14 (public metadata discovery)",
            "Accept": "application/json",
            "Accept-Language": "id-ID,id;q=0.8,en;q=0.6",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(PUBLIC_CONNECTOR_RESPONSE_LIMIT + 1)
    if len(raw) > PUBLIC_CONNECTOR_RESPONSE_LIMIT:
        raise YouTubeSourceError("Respons konektor publik melebihi batas 3 MB.")
    data = json.loads(raw.decode("utf-8-sig"))
    if isinstance(data, dict) and (data.get("error") or data.get("message") and data.get("status") == "error"):
        raise YouTubeSourceError(str(data.get("message") or data.get("error"))[:300])
    return data


def _normalize_public_entry(row: dict, scope: str, provider: str) -> dict | None:
    """Convert Invidious/Piped public metadata to the internal yt-dlp-like shape."""
    if not isinstance(row, dict):
        return None
    if provider == "invidious":
        video_id = str(row.get("videoId") or row.get("video_id") or "")
        title = str(row.get("title") or "")
        channel = str(row.get("author") or row.get("authorName") or "")
        channel_id = str(row.get("authorId") or row.get("author_id") or "")
        channel_url = str(row.get("authorUrl") or "")
        timestamp = row.get("published")
        duration = row.get("lengthSeconds")
        live = bool(row.get("liveNow") or row.get("live_now"))
        upcoming = bool(row.get("isUpcoming") or row.get("upcoming"))
        thumbs = row.get("videoThumbnails") or []
        thumbnail = (thumbs[0].get("url") if thumbs and isinstance(thumbs[0], dict) else "")
        description = str(row.get("description") or "")
        if channel_id and not channel_url:
            channel_url = f"https://www.youtube.com/channel/{channel_id}"
    else:
        raw_url = str(row.get("url") or row.get("watch_url") or "")
        video_id = str(row.get("videoId") or row.get("video_id") or "")
        if not video_id and raw_url:
            video_id = _entry_video_id({"url": raw_url})
        title = str(row.get("title") or "")
        channel = str(row.get("uploaderName") or row.get("uploader") or row.get("channel") or "")
        channel_url = str(row.get("uploaderUrl") or row.get("uploader_url") or "")
        channel_id_match = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", channel_url)
        channel_id = channel_id_match.group(1) if channel_id_match else ""
        timestamp = row.get("uploaded") or row.get("published")
        duration = row.get("duration")
        live = bool(row.get("liveNow") or row.get("isLive") or row.get("live_now"))
        upcoming = bool(row.get("isUpcoming") or row.get("upcoming"))
        thumbnail = str(row.get("thumbnail") or row.get("thumbnailUrl") or "")
        description = str(row.get("shortDescription") or row.get("description") or "")
    if not VIDEO_ID_RE.fullmatch(video_id):
        return None
    stamp = ""
    if timestamp not in (None, ""):
        try:
            numeric_timestamp = float(timestamp)
            # Some public relays serialize Unix time in milliseconds rather than seconds.
            if numeric_timestamp > 100_000_000_000:
                numeric_timestamp /= 1000.0
            stamp = datetime.fromtimestamp(numeric_timestamp, timezone.utc).isoformat(timespec="seconds")
        except (ValueError, TypeError, OSError, OverflowError):
            try:
                parsed = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                stamp = parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
            except ValueError:
                stamp = ""
    if scope == "streams" and not live and not upcoming:
        status = "was_live"
    elif live:
        status = "is_live"
    elif upcoming:
        status = "is_upcoming"
    else:
        status = "not_live"
    return {
        "id": video_id, "video_id": video_id, "title": title,
        "description": description[:1500], "channel": channel,
        "uploader": channel, "channel_id": channel_id,
        "channel_url": channel_url, "uploader_url": channel_url,
        "timestamp": timestamp if isinstance(timestamp, (int, float)) else None,
        "published_at": stamp, "duration": duration, "is_live": live,
        "is_upcoming": upcoming, "live_status": status,
        "thumbnail": thumbnail, "url": f"https://www.youtube.com/watch?v={video_id}",
        "provider": provider,
    }


def _instance_overrides(name: str, defaults: tuple[str, ...]) -> list[str]:
    raw = os.environ.get(name, "")
    extra = [x.strip().rstrip("/") for x in raw.split(",") if x.strip()]
    values = list(dict.fromkeys([*extra, *defaults]))
    # Do not let arbitrary URLs become SSRF targets; allow only public HTTPS hosts.
    accepted = []
    for value in values:
        parsed = urllib.parse.urlparse(value)
        if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
            if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
                accepted.append(value)
    return accepted[:12]


def _relay_is_cooling_down(base: str) -> bool:
    with _RELAY_LOCK:
        state = _RELAY_FAILURES.get(base)
        if not state:
            return False
        until, _reason = state
        if until <= time.monotonic():
            _RELAY_FAILURES.pop(base, None)
            return False
        return True


def _relay_mark_failure(base: str, reason: str) -> None:
    with _RELAY_LOCK:
        _RELAY_FAILURES[base] = (time.monotonic() + RELAY_COOLDOWN_SECONDS, str(reason)[:180])


def _relay_mark_success(base: str) -> None:
    with _RELAY_LOCK:
        _RELAY_FAILURES.pop(base, None)


def _invidious_discover(kind: str, source_url: str, token: str | None, query: str | None,
                         max_scan: int, node_keywords: list[str] | None = None,
                         node_keyword_offset: int = 0, start_index: int = 1) -> dict:
    """Best-effort Invidious metadata fallback with page/continuation support."""
    cap = min(max_scan if max_scan > 0 else 50000, 50000)
    instances = _instance_overrides("DVP_INVIDIOUS_INSTANCES", INVIDIOUS_INSTANCES)
    errors: list[str] = []
    attempted_instances = 0
    nodes = [str(x).strip() for x in (node_keywords or []) if str(x).strip()]
    queries = _search_queries(query or "", nodes, node_keyword_offset) if kind == "search" else []
    if kind == "search" and not queries:
        raise YouTubeSourceError("Fallback Invidious memerlukan kata kunci pencarian.")
    for base in instances:
        if _relay_is_cooling_down(base):
            errors.append(f"{urllib.parse.urlparse(base).hostname}: dilewati oleh circuit-breaker 30 menit")
            continue
        if attempted_instances >= 2:
            break
        attempted_instances += 1
        try:
            entries: list[dict] = []
            channel_title = ""
            pages = 0
            start_offset = max(0, int(start_index or 1) - 1)
            skipped = 0
            page_entries_seen = 0
            continuation_remains = False
            last_rows_count = 0
            source_total = None
            if kind in {"channel", "streams"}:
                channel_id = ""
                match = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", source_url)
                if match:
                    channel_id = match.group(1)
                if not CHANNEL_ID_RE.fullmatch(channel_id):
                    raise YouTubeSourceError("ID channel belum dapat di-resolve dari halaman publik; relay tidak diminta mengulang resolveurl yang tidak stabil.")
                channel_meta = _public_json(base, f"api/v1/channels/{channel_id}")
                channel_title = str(channel_meta.get("author") or "") if isinstance(channel_meta, dict) else ""
                endpoint = "streams" if kind == "streams" else "videos"
                continuation = None
                while pages < PUBLIC_CONNECTOR_MAX_PAGES and len(entries) < cap:
                    suffix = "?" + urllib.parse.urlencode({"continuation": continuation}) if continuation else ""
                    data = _public_json(base, f"api/v1/channels/{channel_id}/{endpoint}{suffix}")
                    pages += 1
                    rows = data if isinstance(data, list) else (data.get("videos") or data.get("items") or []) if isinstance(data, dict) else []
                    last_rows_count = len(rows)
                    for row in rows:
                        if skipped < start_offset:
                            skipped += 1
                            continue
                        page_entries_seen += 1
                        normalized = _normalize_public_entry(row, kind, "invidious")
                        if normalized:
                            entries.append(normalized)
                            channel_title = channel_title or str(row.get("author") or "")
                            if len(entries) >= cap:
                                break
                    continuation = data.get("continuation") if isinstance(data, dict) else None
                    continuation_remains = bool(continuation)
                    if not continuation or not rows:
                        break
            elif kind == "playlist":
                pid = token or ""
                if not pid:
                    raise YouTubeSourceError("Playlist ID kosong.")
                for page in range(1, PUBLIC_CONNECTOR_MAX_PAGES + 1):
                    data = _public_json(base, f"api/v1/playlists/{urllib.parse.quote(pid)}?page={page}")
                    pages += 1
                    rows = data.get("videos") or [] if isinstance(data, dict) else []
                    last_rows_count = len(rows)
                    if isinstance(data, dict):
                        try:
                            total_value = data.get("videoCount") or data.get("video_count") or data.get("playlistCount")
                            source_total = int(total_value) if total_value is not None else source_total
                        except (TypeError, ValueError):
                            pass
                    for row in rows:
                        if skipped < start_offset:
                            skipped += 1
                            continue
                        page_entries_seen += 1
                        normalized = _normalize_public_entry(row, kind, "invidious")
                        if normalized:
                            entries.append(normalized)
                            if len(entries) >= cap:
                                break
                    if len(entries) >= cap or not rows or len(rows) < 10:
                        break
                continuation_remains = pages >= PUBLIC_CONNECTOR_MAX_PAGES and last_rows_count >= 10
            elif kind == "video":
                video_id = token or ""
                data = _public_json(base, f"api/v1/videos/{urllib.parse.quote(video_id)}")
                pages = 1
                normalized = _normalize_public_entry(data, kind, "invidious") if isinstance(data, dict) else None
                if normalized:
                    entries.append(normalized)
            elif kind == "search":
                # Keep public-relay request volume modest: up to 20 pages total,
                # shared across query variants. yt-dlp/InnerTube remain full-history engines.
                budget_pages = min(PUBLIC_CONNECTOR_MAX_PAGES, max(1, (cap + 99) // 100), 20)
                per_query_pages = max(1, budget_pages // max(1, min(queries.__len__(), 10)))
                for q in queries[:10]:
                    for page in range(1, per_query_pages + 1):
                        data = _public_json(base, "api/v1/search?" + urllib.parse.urlencode({"q": q, "type": "video", "page": page, "region": "ID"}))
                        pages += 1
                        rows = data if isinstance(data, list) else data.get("items", []) if isinstance(data, dict) else []
                        for row in rows:
                            if not isinstance(row, dict) or row.get("type", "video") != "video":
                                continue
                            normalized = _normalize_public_entry(row, kind, "invidious")
                            if normalized:
                                entries.append(normalized)
                                if len(entries) >= cap:
                                    break
                        if len(entries) >= cap or not rows or len(rows) < 10:
                            break
                    if len(entries) >= cap:
                        break
            if entries or (kind in {"channel", "streams", "playlist"} and pages > 0):
                _relay_mark_success(base)
                page_has_more = bool(continuation_remains)
                if kind == "playlist" and source_total is not None:
                    page_has_more = (start_index + page_entries_seen - 1) < source_total
                elif kind == "playlist" and len(entries) >= cap:
                    page_has_more = True
                return {"items": entries[:cap], "channel_title": channel_title,
                        "scanned": len(entries), "page_entries_seen": page_entries_seen,
                        "pages": pages, "source_total": source_total,
                        "next_start_index": start_index + page_entries_seen,
                        "engine": "Invidious public API (best-effort)", "instance": base,
                        "warnings": ["Metadata diperoleh dari instance komunitas Invidious; pagination bertahap bersifat best-effort dan mengikuti API instance."],
                        "page_has_more": page_has_more,
                        "pagination_supported": kind in {"channel", "streams", "playlist"}}
            errors.append(f"{urllib.parse.urlparse(base).hostname}: tidak ada item")
        except Exception as exc:
            _relay_mark_failure(base, str(exc))
            errors.append(f"{urllib.parse.urlparse(base).hostname}: {str(exc)[:180]}")
    raise YouTubeSourceError("Semua instance Invidious yang dicoba tidak memberi hasil: " + "; ".join(errors[:4]))


def _piped_discover(kind: str, source_url: str, token: str | None, query: str | None,
                    max_scan: int, node_keywords: list[str] | None = None,
                    node_keyword_offset: int = 0) -> dict:
    """Best-effort Piped metadata fallback for video search and public channels."""
    cap = min(max_scan if max_scan > 0 else 50000, 50000)
    instances = _instance_overrides("DVP_PIPED_INSTANCES", PIPED_INSTANCES)
    attempted_instances = 0
    nodes = [str(x).strip() for x in (node_keywords or []) if str(x).strip()]
    queries = _search_queries(query or "", nodes, node_keyword_offset) if kind == "search" else []
    errors: list[str] = []
    if kind in {"streams", "playlist"}:
        raise YouTubeSourceError("Piped dilewati: API publiknya tidak menyediakan endpoint Streams historis atau playlist anonim yang stabil.")
    for base in instances:
        if _relay_is_cooling_down(base):
            errors.append(f"{urllib.parse.urlparse(base).hostname}: dilewati oleh circuit-breaker 30 menit")
            continue
        if attempted_instances >= 2:
            break
        attempted_instances += 1
        try:
            entries: list[dict] = []
            pages = 0
            channel_title = ""
            if kind == "search":
                # Search endpoint explicitly supports page tokens. Limit to 20 total
                # pages per instance to avoid hammering a volunteer-operated service.
                page_budget = min(PUBLIC_CONNECTOR_MAX_PAGES, max(1, (cap + 29) // 30), 20)
                per_query_pages = max(1, page_budget // max(1, min(len(queries), 10)))
                for q in queries[:10]:
                    data = _public_json(base, "search?" + urllib.parse.urlencode({"q": q, "filter": "videos"}))
                    pages += 1
                    for row in data.get("items", []) if isinstance(data, dict) else []:
                        normalized = _normalize_public_entry(row, kind, "piped")
                        if normalized:
                            entries.append(normalized)
                    nextpage = data.get("nextpage") if isinstance(data, dict) else None
                    page_num = 1
                    while nextpage and page_num < per_query_pages and len(entries) < cap:
                        path = "nextpage/search?" + urllib.parse.urlencode({"nextpage": nextpage, "q": q, "filter": "videos"})
                        data = _public_json(base, path)
                        pages += 1; page_num += 1
                        for row in data.get("items", []) if isinstance(data, dict) else []:
                            normalized = _normalize_public_entry(row, kind, "piped")
                            if normalized:
                                entries.append(normalized)
                        nextpage = data.get("nextpage") if isinstance(data, dict) else None
                    if len(entries) >= cap or pages >= page_budget:
                        break
            elif kind in {"channel", "streams"}:
                if kind == "streams":
                    raise YouTubeSourceError("Piped API publik tidak menyediakan endpoint tab Streams historis yang terpisah. Gunakan yt-dlp, youtubei.js, atau Invidious untuk tab ini.")
                match = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", source_url)
                channel_id = match.group(1) if match else ""
                parsed = urllib.parse.urlparse(source_url)
                parts = [x for x in parsed.path.split("/") if x]
                if channel_id:
                    first_path = f"channel/{channel_id}"
                elif len(parts) >= 2 and parts[0] in {"c", "user"}:
                    first_path = f"{parts[0]}/{urllib.parse.quote(parts[1])}"
                else:
                    raise YouTubeSourceError("Piped fallback membutuhkan URL /channel/UC..., /c/name, atau /user/name; @handle dicoba lewat Invidious/InnerTube.")
                data = _public_json(base, first_path)
                pages += 1
                channel_title = str(data.get("name") or "") if isinstance(data, dict) else ""
                for row in data.get("relatedStreams", []) if isinstance(data, dict) else []:
                    normalized = _normalize_public_entry(row, kind, "piped")
                    if normalized:
                        entries.append(normalized)
                nextpage = data.get("nextpage") if isinstance(data, dict) else None
                while nextpage and pages < PUBLIC_CONNECTOR_MAX_PAGES and len(entries) < cap and channel_id:
                    path = f"nextpage/channel/{channel_id}?" + urllib.parse.urlencode({"nextpage": nextpage})
                    data = _public_json(base, path)
                    pages += 1
                    for row in data.get("relatedStreams", []) if isinstance(data, dict) else []:
                        normalized = _normalize_public_entry(row, kind, "piped")
                        if normalized:
                            entries.append(normalized)
                    nextpage = data.get("nextpage") if isinstance(data, dict) else None
            elif kind == "playlist":
                raise YouTubeSourceError("Piped API publik saat ini tidak menyediakan endpoint playlist anonim yang stabil; fallback playlist ditangani Invidious/youtubei.js/yt-dlp.")
            elif kind == "video":
                data = _public_json(base, f"streams/{urllib.parse.quote(token or '')}")
                pages = 1
                if isinstance(data, dict):
                    data.setdefault("videoId", token or "")
                normalized = _normalize_public_entry(data, kind, "piped") if isinstance(data, dict) else None
                if normalized:
                    entries.append(normalized)
            if entries:
                _relay_mark_success(base)
                # Piped's channel stream list is not always a dedicated Streams tab;
                # the flag is a hint only and final live status is verified by yt-dlp.
                return {"items": entries[:cap], "channel_title": channel_title,
                        "scanned": len(entries), "pages": pages,
                        "engine": "Piped public API (best-effort)", "instance": base,
                        "warnings": ["Metadata berasal dari instance komunitas Piped; tab Streams dan arsip historis dapat berbeda antar-instance."]}
            errors.append(f"{urllib.parse.urlparse(base).hostname}: tidak ada item")
        except Exception as exc:
            _relay_mark_failure(base, str(exc))
            errors.append(f"{urllib.parse.urlparse(base).hostname}: {str(exc)[:180]}")
    raise YouTubeSourceError("Semua instance Piped yang dicoba tidak memberi hasil: " + "; ".join(errors[:4]))

def _rss_feed_url(kind: str, source_url: str, channel_id: str | None = None, token: str | None = None) -> str | None:
    if kind == "video":
        return None
    if kind == "playlist":
        pid = token or ""
        return f"https://www.youtube.com/feeds/videos.xml?playlist_id={urllib.parse.quote(pid)}" if pid else None
    if not channel_id:
        match = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", source_url)
        if match:
            channel_id = match.group(1)
    if channel_id and CHANNEL_ID_RE.fullmatch(channel_id):
        if kind == "streams":
            synthetic_id = "UULV" + channel_id[2:]
            return f"https://www.youtube.com/feeds/videos.xml?playlist_id={synthetic_id}"
        if kind == "channel":
            return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    return None


def _rss_discover(feed_url: str, scope: str, node_keywords: list[str] | None = None) -> dict:
    request = urllib.request.Request(feed_url, headers={"User-Agent": "Mozilla/5.0 DroneVideoPlatform/Rev14", "Accept": "application/atom+xml,application/xml,text/xml"})
    try:
        with urllib.request.urlopen(request, timeout=18) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise YouTubeSourceError("RSS YouTube melebihi batas ukuran 2 MB.")
        root = ET.fromstring(raw)
    except Exception as exc:
        raise YouTubeSourceError(f"Fallback RSS YouTube tidak dapat dibaca: {exc}") from exc
    ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    items = []
    for entry in root.findall("atom:entry", ns):
        video_id = (entry.findtext("yt:videoId", default="", namespaces=ns) or "").strip()
        if not VIDEO_ID_RE.fullmatch(video_id):
            continue
        title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
        author = entry.find("atom:author/atom:name", ns)
        published = (entry.findtext("atom:published", default="", namespaces=ns) or "").strip()
        meta = parse_title_metadata(title, node_keywords)
        if not published and meta.get("recorded_date"):
            published = f"{meta['recorded_date']}T00:00:00+07:00"
        items.append({"video_id": video_id, "title": title, "description": "",
                      "channel_title": author.text.strip() if author is not None and author.text else "",
                      "channel_id": "", "channel_url": "", "published_at": published,
                      "duration_seconds": None, "is_live_now": False, "is_upcoming": False,
                      "is_live_archive": scope == "streams", "live_status": "was_live" if scope == "streams" else "not_live",
                      "watch_url": f"https://www.youtube.com/watch?v={video_id}", "thumbnail_url": "",
                      "privacy_status": "public_or_publicly_retrievable", "metadata_fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "media_status": "metadata_only_requires_authorized_download", "source_scope": scope,
                      **meta})
    return {"items": items, "channel_title": "", "scanned": len(items), "found": len(items),
            "engine": "YouTube Atom/RSS (maksimal umumnya 15 entri terbaru)", "warnings": []}


def _within_node_filter(item: dict, node_keywords: list[str], require_node_match: bool) -> bool:
    if not require_node_match or not node_keywords:
        return True
    title_desc = f"{item.get('title', '')} {item.get('description', '')}"
    return any(_node_keyword_matches(title_desc, k) for k in node_keywords if k.strip())


def _within_drone_filter(item: dict, keywords: list[str], only: bool) -> bool:
    text = f"{item.get('title', '')} {item.get('description', '')}".casefold()
    hits = [k for k in keywords if k and k.casefold() in text]
    item["drone_keyword_match"] = bool(hits)
    item["drone_keywords_hit"] = hits[:10]
    return not (only and keywords and not hits)


def _search_queries(search_query: str, node_keywords: list[str], node_offset: int = 0) -> list[str]:
    """Build one main query plus a round-robin batch of up to 20 monitoring nodes."""
    q = re.sub(r"\s+", " ", str(search_query or "")).strip()
    nodes = [re.sub(r"\s+", " ", str(node)).strip() for node in node_keywords if str(node).strip()]
    queries: list[str] = [q] if q else []
    if nodes:
        offset = max(0, int(node_offset or 0)) % len(nodes)
        selected = [nodes[(offset + i) % len(nodes)] for i in range(min(20, len(nodes)))]
        for node in selected:
            queries.extend([f"drone {node}", f"live {node}"])
    return list(dict.fromkeys(queries))[:41]


def _apply_date_filter(entry: dict, item: dict, date_from: str | None, date_to: str | None) -> tuple[bool, str]:
    allowed, stamp = _within_dates(entry, date_from, date_to, item)
    return allowed, stamp


def discover_training_reference(source_url: str, *, max_scan: int = 0,
                                 location: str = "", area: str = "") -> dict:
    """Discover videos for the isolated training-reference intake only.

    This deliberately shares low-level YouTube parsing/extraction code, but it
    never reads or mutates Source Management schedules, Downloader jobs, or the
    production monitoring inventory. The caller persists results in the
    training_reference_* tables and the reference_bank/url_imports directory.
    """
    normalized = normalize_youtube_url(source_url)
    if is_training_placeholder_playlist_url(normalized):
        raise YouTubeSourceError("URL playlist merupakan ID contoh/placeholder (PL1234567890), bukan sumber YouTube yang valid. Masukkan URL playlist publik yang sebenarnya.")
    kind, _token, _locator = classify_source(normalized, "auto")
    if kind not in {"video", "playlist", "channel", "streams"}:
        raise YouTubeSourceError("Sumber training hanya menerima video, playlist, channel, atau Streams/live yang sudah menjadi rekaman.")
    return discover(
        source_url=normalized, scope=kind, max_scan=max(0, min(int(max_scan or 0), 50000)),
        include_current_live=False, metadata_drone_only=False,
        node_keywords=[str(value).strip() for value in (location, area) if str(value).strip()],
    )


def discover(source_url: str, scope: str = "auto", date_from: str | None = None,
             date_to: str | None = None, max_scan: int = 0,
             include_current_live: bool = True, metadata_drone_only: bool = False,
             drone_keywords: list[str] | None = None, search_query: str | None = None,
             node_keywords: list[str] | None = None, require_node_match: bool = False,
             node_keyword_offset: int = 0,
             known_video_ids: list[str] | None = None, incremental: bool = False,
             refresh_video_ids: list[str] | None = None,
             start_index: int = 1) -> dict:
    yt_dlp_error: Exception | None = None
    try:
        yt_dlp = _youtube_dl()
    except YouTubeSourceError as exc:
        # Do not block InnerTube/Invidious/Piped/RSS discovery merely because
        # the local media extractor package is missing or being repaired.
        yt_dlp = None
        yt_dlp_error = exc
    source_url = normalize_youtube_url(source_url) if source_url and not str(source_url).startswith("ytsearch") else str(source_url or "")
    kind, token, channel_locator = classify_source(source_url, scope)
    if kind == "channel":
        kind = "streams"
    resolved_channel_id = ""
    if kind in {"channel", "streams"}:
        channel_match = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", channel_locator or source_url)
        resolved_channel_id = channel_match.group(1) if channel_match else ""
    relay_source_url = (f"https://www.youtube.com/channel/{resolved_channel_id}/streams"
                        if resolved_channel_id and kind in {"channel", "streams"} else source_url)
    limit = max(0, min(int(max_scan or 0), 50000))
    start_index = max(1, int(start_index or 1))
    nodes = [str(x).strip() for x in (node_keywords or []) if str(x).strip()][:100]
    keywords = [str(x).casefold().strip() for x in (drone_keywords or []) if str(x).strip()]
    known = set(known_video_ids or []) if incremental else set()
    refresh_ids = set(refresh_video_ids or [])
    refresh_ids_requested = set(refresh_ids)

    if kind == "video":
        targets = [f"https://www.youtube.com/watch?v={token}"]
    elif kind == "search":
        source_query = source_url.split(":", 1)[1] if source_url.startswith("ytsearchall:") else source_url
        queries = _search_queries(search_query or source_query, nodes, node_keyword_offset)
        if not queries:
            raise YouTubeSourceError("Masukkan kata kunci pencarian minimal dua karakter atau daftarkan nama simpul.")
        # If several node queries are rotated this cycle, bound each independent
        # search to a generous 5,000 candidates so the first generic query cannot
        # consume the entire 50k safety budget before location-specific queries run.
        if len(queries) == 1 and not limit:
            per_query_prefix = "ytsearchall:"
        else:
            search_budget = limit or 50000
            per_query_limit = max(1, min(5000, search_budget // max(1, len(queries))))
            per_query_prefix = f"ytsearch{per_query_limit}:"
        targets = [per_query_prefix + q for q in queries]
    elif kind == "playlist":
        targets = [source_url]
    else:
        targets = [_channel_page(channel_locator or "", kind)]

    raw_entries: list[dict] = []
    warnings: list[str] = [str(yt_dlp_error)] if yt_dlp_error else []
    engines: list[str] = []
    scanned = 0
    scanned_video_ids: list[str] = []
    scanned_video_id_set: set[str] = set()
    channel_title = ""
    logger_messages: list[str] = []
    last_error: Exception | None = yt_dlp_error
    pagination_supported = False
    page_has_more = False
    pagination_end_confirmed = False
    source_total: int | None = None
    page_entries_seen = 0

    # Primary extraction. Multiple search queries are merged and deduplicated.
    for target in targets:
        if yt_dlp is None:
            break
        remaining_cap = (limit - scanned) if limit else (50000 - scanned)
        if remaining_cap <= 0:
            break
        # Persistent-source callers pass a 100-row batch and a durable start_index.
        # playliststart/playlistend make the next worker cycle resume after the
        # previous page instead of repeatedly rediscovering the first 100 videos.
        opts = _options(remaining_cap if limit else 0, start_index=start_index if limit else 1)
        logger = opts.get("logger")
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                result = ydl.extract_info(target, download=False)
            if not result:
                continue
            engines.append("yt-dlp (tanpa YouTube Data API)")
            channel_title = channel_title or str(result.get("channel") or result.get("uploader") or "")
            entries = result.get("entries") if isinstance(result, dict) else None
            candidates = entries if entries is not None else [result]
            if not isinstance(candidates, list):
                candidates = list(candidates or [])
            if kind in {"channel", "streams", "playlist"} and entries is not None:
                # Count extractor positions, including unavailable/removed slots;
                # this is the durable cursor unit, not only valid video IDs.
                page_entries_seen += len(candidates)
                pagination_supported = True
                if start_index > 1 and not candidates:
                    pagination_end_confirmed = True
                try:
                    count_value = result.get("playlist_count")
                    if count_value is None:
                        count_value = result.get("n_entries")
                    source_total = int(count_value) if count_value is not None else None
                    if source_total == 0:
                        pagination_end_confirmed = True
                except (TypeError, ValueError):
                    source_total = None
            for entry in candidates:
                if not isinstance(entry, dict):
                    continue
                vid = _entry_video_id(entry)
                if vid and vid not in scanned_video_id_set:
                    scanned_video_id_set.add(vid)
                    scanned_video_ids.append(vid)
                # Waiting live/upcoming IDs are explicitly refreshed even though
                # they are already known; a normal known ID ends this incremental page.
                if incremental and kind in {"channel", "streams"} and vid in known:
                    if vid in refresh_ids:
                        raw_entries.append(entry)
                        scanned += 1
                        refresh_ids.discard(vid)
                        continue
                    break
                raw_entries.append(entry)
                scanned += 1
                if scanned >= (limit if limit else 50000):
                    break
            if kind in {"channel", "streams", "playlist"} and limit:
                if source_total is not None:
                    page_has_more = start_index + page_entries_seen - 1 < source_total
                else:
                    page_has_more = page_entries_seen >= limit
                if start_index > 1 and page_entries_seen == 0:
                    pagination_end_confirmed = True
            if logger and getattr(logger, "messages", None):
                logger_messages.extend(logger.messages)
        except Exception as exc:
            last_error = exc
            if logger and getattr(logger, "messages", None):
                logger_messages.extend(logger.messages)
            if kind != "search":
                break
        if scanned >= (limit if limit else 50000):
            break
        if kind == "search":
            # Gentle pauses between independent public search requests.
            import time
            time.sleep(0.6)

    # A channel continuation may stop at the first known ID, while a known live
    # stream waiting for its archive can be much older in the Streams tab. Refresh
    # those IDs directly so their live_status is checked even when they are not on
    # the first page. This is metadata-only and capped to 100 IDs per poll cycle.
    if incremental and kind in {"channel", "streams"} and refresh_ids_requested:
        missing_refresh = [vid for vid in refresh_ids_requested if vid not in scanned_video_id_set][:100]
        for vid in missing_refresh:
            try:
                opts = _options(1)
                with yt_dlp.YoutubeDL(opts) as ydl:
                    refreshed = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
                if isinstance(refreshed, dict):
                    raw_entries.append(refreshed)
                    if vid not in scanned_video_id_set:
                        scanned_video_id_set.add(vid)
                        scanned_video_ids.append(vid)
                    scanned += 1
            except Exception as exc:
                warnings.append(f"Refresh status live {vid} belum berhasil: {str(exc)[:220]}")

    # No new rows on an incremental run is a normal condition, not an extraction
    # failure. Do not fall through to InnerTube/RSS and rescan the whole history.
    if not raw_entries and incremental and scanned_video_ids:
        warnings.append("Tidak ada video baru pada pemeriksaan ini; antrean unduhan yang tersimpan tetap diproses worker.")
        return {
            "source_url": source_url, "search_query": search_query if kind == "search" else None,
            "scope": kind, "channel_title": channel_title, "scanned": scanned,
            "found": 0, "max_scan": limit, "all_results": False, "history_complete": False, "items": [],
            "warnings": list(dict.fromkeys(warnings))[:100],
            "discovery_engine": " + ".join(dict.fromkeys(engines)) or "yt-dlp",
            "scanned_video_ids": list(dict.fromkeys(scanned_video_ids)),
            "page_start_index": start_index, "next_start_index": start_index,
            "page_has_more": False, "pagination_supported": True,
            "note": "Tidak ada metadata baru pada pemeriksaan inkremental; antrean unduhan tetap diproses.",
        }

    # Fallback 1: public HTML cards for channel Streams and playlists. This uses
    # the visible public page and avoids youtubei.js resolve_url, which currently
    # returns HTTP 404 on some anonymous channel-navigation paths.
    if not raw_entries and kind in {"streams", "playlist"} and start_index == 1:
        try:
            html_result = _youtube_html_discover(channel_locator or source_url, kind, token, limit,
                                                 channel_id=resolved_channel_id)
            raw_entries = html_result.get("items") or []
            channel_title = html_result.get("channel_title") or channel_title
            resolved_channel_id = resolved_channel_id or str(html_result.get("channel_id") or "")
            relay_source_url = (f"https://www.youtube.com/channel/{resolved_channel_id}/streams"
                                if resolved_channel_id and kind == "streams" else source_url)
            scanned = len(raw_entries)
            engines.append(html_result.get("engine", "YouTube public HTML"))
            warnings.extend(html_result.get("warnings") or [])
            for row in raw_entries:
                vid = _entry_video_id(row) if isinstance(row, dict) else ""
                if vid and vid not in scanned_video_id_set:
                    scanned_video_id_set.add(vid); scanned_video_ids.append(vid)
        except YouTubeSourceError as exc:
            warnings.append(str(exc))

    # youtubei.js is an enabled fallback for EVERY public scope, including
    # persistent Streams and playlists. For those long-lived sources, HTML is
    # only a first-page seed: keep it, then ask InnerTube for continuation pages
    # whenever the requested history may be incomplete. The bridge resolves
    # handles through the public channel page and never calls navigation/resolve_url.
    html_seed_present = any("YouTube public HTML" in engine for engine in engines)
    inner_tube_reached_end = False
    inner_tube_needed = (not raw_entries or
                         (kind in {"streams", "playlist"} and not pagination_supported))
    if inner_tube_needed:
        try:
            bridge_query = search_query
            if kind == "search" and (not bridge_query or not str(bridge_query).strip()):
                bridge_query = " ".join(nodes[:5]) or "drone aerial"
            bridge_source_url = channel_locator or source_url
            if kind in {"streams", "channel"}:
                bridge_source_url = _channel_root_page(bridge_source_url)
            bridge = _youtubei_discover(bridge_source_url, kind, token, bridge_query, limit, nodes,
                                        node_keyword_offset, channel_id=resolved_channel_id,
                                        start_index=start_index)
            bridge_entries = bridge.get("items") or []
            inner_tube_reached_end = bool(bridge.get("reached_end"))
            existing_ids = {_entry_video_id(row) for row in raw_entries if isinstance(row, dict)}
            raw_entries.extend(row for row in bridge_entries
                               if isinstance(row, dict) and _entry_video_id(row) not in existing_ids)
            channel_title = bridge.get("channel_title") or channel_title
            scanned = len({ _entry_video_id(row) for row in raw_entries if isinstance(row, dict) and _entry_video_id(row) })
            if kind in {"streams", "playlist"} and not pagination_supported:
                pagination_supported = bool(bridge.get("pagination_supported", True))
                page_has_more = not inner_tube_reached_end
                page_entries_seen = max(page_entries_seen, int(bridge.get("page_entries_seen") or len(bridge_entries)))
                if not bridge_entries and inner_tube_reached_end and start_index > 1 and not raw_entries:
                    pagination_end_confirmed = True
            for row in bridge_entries:
                vid = _entry_video_id(row) if isinstance(row, dict) else ""
                if vid and vid not in scanned_video_id_set:
                    scanned_video_id_set.add(vid); scanned_video_ids.append(vid)
            if bridge_entries:
                engines.append("youtubei.js/InnerTube")
                warnings.extend(str(value) for value in (bridge.get("warnings") or []) if value)
                warnings.append("Discovery memakai youtubei.js/InnerTube untuk melanjutkan metadata publik; hasil mengikuti paginasi dan indeks YouTube.")
            elif not raw_entries:
                warnings.append("youtubei.js/InnerTube berjalan tetapi tidak mengembalikan entri publik untuk scope ini.")
        except YouTubeSourceError as exc:
            warnings.append(str(exc))

    # Fallback 2: community-operated, unauthenticated JSON metadata relays.
    # Invidious covers search, video, channel Videos/Streams and playlists; Piped
    # is attempted only for search/video/channel endpoints that its public API supports.
    # These relays are never used to fetch media and are attempted only if the
    # local yt-dlp and local InnerTube engines returned no metadata.
    if kind == "streams" and not resolved_channel_id:
        resolved_channel_id = _resolve_channel_id_from_public_page(channel_locator or source_url)
        if resolved_channel_id:
            relay_source_url = f"https://www.youtube.com/channel/{resolved_channel_id}/streams"

    try_invidious = (not raw_entries or (kind in {"streams", "playlist"}
                       and not inner_tube_reached_end
                       and (limit == 0 or len(raw_entries) < limit)))
    if try_invidious:
        try:
            public_result = _invidious_discover(kind, relay_source_url, token,
                search_query or (source_url.split(":", 1)[1] if source_url.startswith("ytsearchall:") else None),
                limit, nodes, node_keyword_offset, start_index=start_index)
            public_items = public_result.get("items") or []
            if raw_entries:
                existing_public_ids = {_entry_video_id(row) for row in raw_entries if isinstance(row, dict)}
                raw_entries.extend(row for row in public_items
                                   if isinstance(row, dict) and _entry_video_id(row) not in existing_public_ids)
            else:
                raw_entries = public_items
            channel_title = public_result.get("channel_title") or channel_title
            scanned = len({ _entry_video_id(row) for row in raw_entries if isinstance(row, dict) and _entry_video_id(row) })
            if kind in {"streams", "playlist"} and not pagination_supported:
                pagination_supported = bool(public_result.get("pagination_supported"))
                page_has_more = bool(public_result.get("page_has_more"))
                page_entries_seen = max(page_entries_seen, int(public_result.get("page_entries_seen") or len(public_items)))
                if not public_items and pagination_supported and not page_has_more and start_index > 1:
                    pagination_end_confirmed = True
            engines.append(public_result.get("engine", "Invidious"))
            warnings.extend(public_result.get("warnings") or [])
            warnings.append(f"Fallback metadata menggunakan {public_result.get('instance', 'instance Invidious')}.")
            for row in raw_entries:
                vid = _entry_video_id(row) if isinstance(row, dict) else ""
                if vid and vid not in scanned_video_id_set:
                    scanned_video_id_set.add(vid); scanned_video_ids.append(vid)
        except YouTubeSourceError as exc:
            warnings.append(str(exc))

    if not raw_entries and kind not in {"streams", "playlist"}:
        try:
            public_result = _piped_discover(kind, relay_source_url, token,
                search_query or (source_url.split(":", 1)[1] if source_url.startswith("ytsearchall:") else None),
                limit, nodes, node_keyword_offset)
            raw_entries = public_result.get("items") or []
            channel_title = public_result.get("channel_title") or channel_title
            scanned = len(raw_entries)
            engines.append(public_result.get("engine", "Piped"))
            warnings.extend(public_result.get("warnings") or [])
            warnings.append(f"Fallback metadata menggunakan {public_result.get('instance', 'instance Piped')}.")
            for row in raw_entries:
                vid = _entry_video_id(row) if isinstance(row, dict) else ""
                if vid and vid not in scanned_video_id_set:
                    scanned_video_id_set.add(vid); scanned_video_ids.append(vid)
        except YouTubeSourceError as exc:
            warnings.append(str(exc))

    # Fallback 4: native YouTube Atom/RSS endpoint for channels / Streams / playlist.
    if not raw_entries and kind in {"channel", "streams", "playlist"} and start_index == 1:
        # Reuse the channel ID obtained from the HTML tab resolver/earlier fallback.
        channel_id = resolved_channel_id
        rss_url = _rss_feed_url(kind, source_url, channel_id=channel_id, token=token)
        if rss_url:
            try:
                rss = _rss_discover(rss_url, kind, nodes)
                raw_entries = rss["items"]
                scanned = len(raw_entries)
                for row in raw_entries:
                    vid = _entry_video_id(row) if isinstance(row, dict) else ""
                    if vid and vid not in scanned_video_id_set:
                        scanned_video_id_set.add(vid); scanned_video_ids.append(vid)
                engines.append("YouTube Atom/RSS")
                warnings.append("Fallback RSS hanya memberi sekitar 15 item terbaru; bukan pengganti histori penuh.")
            except YouTubeSourceError as exc:
                warnings.append(str(exc))

    # A page can contain only unavailable/deleted/private slots. Those positions
    # still count toward the durable source cursor even when no valid video row is
    # returned. Treat it as a successful empty page so the worker can advance rather
    # than retrying the same 100 positions forever.
    if not raw_entries and limit and pagination_supported and page_entries_seen > 0:
        history_complete = not page_has_more
        return {
            "source_url": source_url, "search_query": search_query if kind == "search" else None,
            "scope": kind, "channel_title": channel_title, "scanned": 0, "found": 0,
            "max_scan": limit, "all_results": history_complete, "history_complete": history_complete,
            "items": [], "page_start_index": start_index,
            "next_start_index": start_index + page_entries_seen,
            "page_entries_seen": page_entries_seen, "page_has_more": bool(page_has_more),
            "pagination_supported": True, "source_total": source_total,
            "warnings": list(dict.fromkeys(warnings + [
                f"Halaman #{start_index:,}–{start_index + page_entries_seen - 1:,} berisi slot yang tidak dapat diakses; cursor tetap dilanjutkan."
            ]))[:100],
            "discovery_engine": " + ".join(dict.fromkeys(engines)) or "yt-dlp",
            "scanned_video_ids": list(dict.fromkeys(scanned_video_ids)),
            "note": "Posisi indeks publik diproses walau tidak semua slot memiliki metadata video yang dapat diakses."
        }

    if not raw_entries and pagination_end_confirmed:
        return {
            "source_url": source_url, "search_query": search_query if kind == "search" else None,
            "scope": kind, "channel_title": channel_title, "scanned": 0, "found": 0,
            "max_scan": limit, "all_results": True, "history_complete": True, "items": [],
            "page_start_index": start_index, "next_start_index": start_index,
            "page_entries_seen": 0, "page_has_more": False, "pagination_supported": True, "source_total": source_total,
            "warnings": list(dict.fromkeys(warnings))[:100],
            "discovery_engine": " + ".join(dict.fromkeys(engines)) or "youtubei.js/InnerTube",
            "scanned_video_ids": [],
            "note": "Continuation kosong; indeks histori publik yang dapat diakses telah selesai ditelusuri.",
        }

    if not raw_entries and last_error:
        message = str(last_error).replace("ERROR: ", "").strip()
        if any(k in message.casefold() for k in ("javascript runtime", "ejs", "js runtime")):
            message += " | yt-dlp membutuhkan Deno >= 2.3 atau Node.js >= 22 dan komponen EJS. Jalankan start.bat."
        elif "po token" in message.casefold():
            message += " | Extractor meminta PO Token. Aplikasi tidak melakukan bypass; coba lagi setelah pembaruan yt-dlp atau sumber lain."
        raise YouTubeSourceError(f"Semua mesin discovery gagal. yt-dlp: {message[:600]} | {'; '.join(warnings[-2:])}") from last_error

    if not raw_entries:
        # Preserve per-engine diagnostics in the API response. The old generic
        # message hid whether yt-dlp, InnerTube, relays, or RSS actually failed.
        diagnostic = " | ".join(dict.fromkeys(str(value).strip() for value in warnings if str(value).strip()))
        if logger_messages:
            diagnostic = " | ".join(filter(None, [diagnostic, "yt-dlp: " + "; ".join(logger_messages[-4:])]))
        if not diagnostic:
            diagnostic = "Semua konektor mengembalikan daftar kosong tanpa detail tambahan."
        raise YouTubeSourceError(
            "Discovery tidak menghasilkan metadata. Periksa status sumber dan konektor. "
            + diagnostic[:1400]
        )

    items: list[dict] = []
    seen: set[str] = set()
    old_seen_count = 0
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        item = _as_item(entry, kind, channel_title, nodes)
        if not item:
            continue
        vid = item["video_id"]
        if vid in seen:
            continue
        seen.add(vid)
        if incremental and vid in known and vid not in refresh_ids_requested:
            old_seen_count += 1
            # Continue processing but do not return old entries to downloader,
            # except a known live/upcoming ID explicitly requested for recheck.
            continue
        allowed, stamp = _apply_date_filter(entry, item, date_from, date_to)
        if not allowed:
            if not stamp:
                warnings.append(f"Tanggal unggah tidak tersedia untuk {vid}; dilewati karena rentang tanggal aktif.")
            continue
        if stamp:
            item["published_at"] = stamp
        if item["is_live_now"] and not include_current_live:
            continue
        if not _within_drone_filter(item, keywords, metadata_drone_only):
            continue
        if not _within_node_filter(item, nodes, require_node_match):
            continue
        items.append(item)
    items.sort(key=lambda x: x.get("published_at") or "", reverse=True)
    if limit and scanned >= limit:
        warnings.append(f"Ukuran batch discovery per siklus terpenuhi: {limit} posisi sumber; cursor historis dilanjutkan otomatis pada siklus berikutnya.")
    elif not limit and scanned >= 50000:
        warnings.append("Batas pengaman satu permintaan discovery tercapai; inventaris historis persisten tetap dilanjutkan melalui cursor pada siklus terjadwal berikutnya.")
    if logger_messages:
        warnings.extend(f"yt-dlp: {m}" for m in list(dict.fromkeys(logger_messages))[:12])
    if incremental and old_seen_count:
        warnings.append(f"Refresh inkremental: {old_seen_count} ID lama dikenali dan dilewati.")
    if kind == "streams":
        warnings.append("Tab Streams mencakup siaran aktif, terjadwal, dan arsip publik sesuai metadata yang diberikan YouTube; beberapa arsip dapat tidak tersedia atau disembunyikan.")
    # A small RSS feed or a community relay must not be reported as a full
    # history backfill merely because it returned fewer than 50k entries.
    # yt-dlp is the primary extractor whose continuation is relied on for the
    # exhaustive initial pass; other connectors remain explicitly best-effort.
    history_complete = bool(kind in {"streams", "playlist"} and limit and pagination_supported and not page_has_more)
    if not limit:
        history_complete = bool(scanned < 50000 and engines and str(engines[0]).casefold().startswith("yt-dlp"))
    return {
        "source_url": source_url, "search_query": search_query if kind == "search" else None,
        "scope": kind, "channel_title": channel_title, "scanned": scanned, "found": len(items),
        "max_scan": limit, "all_results": history_complete, "history_complete": history_complete,
        "items": items if not limit else items[:limit],
        "page_start_index": start_index,
        "next_start_index": (start_index + page_entries_seen) if limit else start_index,
        "page_entries_seen": page_entries_seen,
        "page_has_more": bool(page_has_more),
        "pagination_supported": bool(pagination_supported),
        "source_total": source_total,
        "warnings": list(dict.fromkeys(warnings))[:100],
        "discovery_engine": " + ".join(dict.fromkeys(engines)) or "yt-dlp",
        "scanned_video_ids": list(dict.fromkeys(scanned_video_ids)),
        "note": "Discovery sumber persisten memakai batch 100 kandidat per siklus dengan indeks halaman tersimpan. Total video historis tidak dibatasi oleh batch; kelengkapan tetap mengikuti indeks publik dan pagination YouTube/extractor. Arsip privat, dihapus, tersembunyi, atau tidak terindeks tidak dapat ditemukan.",
    }


def resolve_channel_name(name: str, max_results: int = 10) -> dict:
    query = (name or "").strip()
    if len(query) < 2:
        raise YouTubeSourceError("Nama channel minimal dua karakter.")
    limit = max(1, min(int(max_results), 20))
    local_error: Exception | None = None
    result = None
    try:
        yt_dlp = _youtube_dl()
        opts = _options(limit * 3)
        with yt_dlp.YoutubeDL(opts) as ydl:
            result = ydl.extract_info(f"ytsearch{limit * 3}:{query}", download=False)
    except Exception as exc:
        local_error = exc
    if not result:
        # Try independent no-key public metadata connectors in sequence.
        for engine in (
            lambda: _youtubei_discover("", "search", None, query, limit * 3),
            lambda: _invidious_discover("search", "", None, query, limit * 3),
            lambda: _piped_discover("search", "", None, query, limit * 3),
        ):
            try:
                data = engine()
                result = {"entries": data.get("items", [])}
                if result["entries"]:
                    break
            except Exception:
                continue
    if not result:
        raise YouTubeSourceError(f"Pencarian kandidat channel dengan konektor gratis tidak berhasil. {str(local_error or 'Tidak ada hasil publik.')[:400]}")
    grouped: dict[str, dict] = {}
    for entry in (result or {}).get("entries") or []:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("channel") or entry.get("uploader") or entry.get("channel_title") or "").strip()
        channel_url = str(entry.get("channel_url") or entry.get("uploader_url") or "").strip()
        channel_id = str(entry.get("channel_id") or entry.get("uploader_id") or "").strip()
        if not channel_url and CHANNEL_ID_RE.fullmatch(channel_id):
            channel_url = f"https://www.youtube.com/channel/{channel_id}"
        if not title or not channel_url:
            continue
        key = channel_id or channel_url.casefold()
        row = grouped.setdefault(key, {"channel_id": channel_id, "title": title, "description": "",
            "thumbnail_url": str(entry.get("channel_thumbnail") or ""), "channel_url": channel_url,
            "match_count": 0, "sample_video_title": str(entry.get("title") or "")})
        row["match_count"] += 1
    choices = list(grouped.values())
    q = re.sub(r"\s+", " ", query).strip().casefold()
    choices.sort(key=lambda x: (x["title"].casefold() != q, -x["match_count"], x["title"].casefold()))
    return {"query": query, "choices": choices[:limit], "search_engine": "yt-dlp public video search",
            "exact_channel_search": False,
            "note": "Kandidat channel diperoleh dari uploader video publik, bukan direktori channel resmi. Cocokkan nama, handle, dan video sampel sebelum menyimpan."}
