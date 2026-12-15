"""Validasi & normalisasi URL YouTube (allowlist domain untuk mencegah SSRF)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

ALLOWED_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

# Menangkap kandidat URL di dalam teks bebas (dengan atau tanpa skema).
URL_IN_TEXT_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/[^\s<>\"'*]+"
    r"|https?://[^\s<>\"'*]+",
    re.IGNORECASE,
)


@dataclass
class UrlCheck:
    original: str
    valid: bool
    normalized: str | None = None
    video_id: str | None = None
    kind: str | None = None  # watch | live | shorts | youtu.be | embed
    error: str | None = None


def find_urls(text: str) -> list[str]:
    """Mengambil seluruh kandidat URL dari sebuah teks, urut kemunculan."""
    found = []
    for m in URL_IN_TEXT_RE.finditer(text):
        # Catatan: '_' dan '-' tidak dibuang karena bisa menjadi bagian ID video.
        url = m.group(0).rstrip(".,;:)]}>~")
        found.append(url)
    return found



def classify_youtube_inventory_url(raw: str) -> dict:
    """Classify a pasted YouTube URL for source inventory (not only video downloads).

    Returns ``kind`` in video/playlist/channel/streams and preserves playlist identity
    when a watch URL also carries ``list=``. Strict host validation prevents arbitrary
    URLs from being registered as YouTube sources.
    """
    original = (raw or "").strip().strip("<>").rstrip(".,;:)]}>")
    if not original:
        return {"valid": False, "error": "URL kosong", "kind": None, "normalized": None, "video_id": None, "playlist_id": None}
    candidate = original if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", original) else "https://" + original
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return {"valid": False, "error": "Format URL tidak dapat dibaca", "kind": None, "normalized": None, "video_id": None, "playlist_id": None}
    host = (parts.hostname or "").lower().rstrip(".")
    try:
        port = parts.port
    except ValueError:
        port = -1
    if parts.scheme.lower() not in {"http", "https"} or parts.username or parts.password or host not in ALLOWED_HOSTS or port not in (None, 80, 443):
        return {"valid": False, "error": "URL bukan URL YouTube publik yang didukung", "kind": None, "normalized": None, "video_id": None, "playlist_id": None}
    segments = [segment for segment in (parts.path or "/").split("/") if segment]
    query = parse_qs(parts.query)
    playlist_id = (query.get("list") or [None])[0]
    if not playlist_id or not re.fullmatch(r"[A-Za-z0-9_-]{10,80}", str(playlist_id)):
        playlist_id = None
    video_id = None
    if host.endswith("youtu.be") and segments:
        video_id = segments[0]
    elif segments and segments[0] == "watch":
        video_id = (query.get("v") or [None])[0]
    elif len(segments) >= 2 and segments[0] in {"live", "shorts", "embed", "v"}:
        video_id = segments[1]
    if video_id and VIDEO_ID_RE.fullmatch(str(video_id)):
        normalized = f"https://www.youtube.com/watch?v={video_id}"
        if playlist_id:
            from urllib.parse import urlencode
            normalized += "&" + urlencode({"list": playlist_id})
        return {"valid": True, "kind": "video", "normalized": normalized, "video_id": video_id, "playlist_id": playlist_id, "error": None}
    if playlist_id and (not segments or segments[0] in {"playlist", "watch"}):
        return {"valid": True, "kind": "playlist", "normalized": f"https://www.youtube.com/playlist?list={playlist_id}", "video_id": None, "playlist_id": playlist_id, "error": None}
    channel_markers = {"channel", "user", "c"}
    is_channel = bool(segments and (segments[0].startswith("@") or segments[0] in channel_markers))
    if is_channel:
        scope = "streams" if segments[-1].lower() in {"streams", "live"} else "channel"
        path = "/" + "/".join(segments)
        return {"valid": True, "kind": scope, "normalized": f"https://www.youtube.com{path}", "video_id": None, "playlist_id": playlist_id, "error": None}
    return {"valid": False, "error": "URL YouTube dikenali domainnya, tetapi bukan URL video, playlist, atau channel yang didukung", "kind": None, "normalized": None, "video_id": None, "playlist_id": playlist_id}

def check_youtube_url(raw: str) -> UrlCheck:
    original = (raw or "").strip()
    if not original:
        return UrlCheck(original, False, error="URL kosong")
    candidate = original
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", candidate):
        candidate = "https://" + candidate
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return UrlCheck(original, False, error="Format URL tidak dapat dibaca")

    if parts.scheme.lower() not in {"http", "https"}:
        return UrlCheck(original, False, error="Hanya URL http/https yang diizinkan")
    if parts.username or parts.password:
        return UrlCheck(original, False, error="URL dengan kredensial tidak diizinkan")
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in ALLOWED_HOSTS:
        return UrlCheck(original, False, error=f"Domain '{host or '-'}' bukan domain YouTube yang diizinkan")
    try:
        port = parts.port
    except ValueError:
        return UrlCheck(original, False, error="Port URL tidak valid")
    if port not in (None, 80, 443):
        return UrlCheck(original, False, error="Port URL tidak diizinkan")

    path = parts.path or "/"
    segments = [s for s in path.split("/") if s]
    query = parse_qs(parts.query)
    video_id: str | None = None
    kind: str | None = None

    if host.endswith("youtu.be"):
        if segments:
            video_id, kind = segments[0], "youtu.be"
    elif segments[:1] == ["watch"]:
        video_id, kind = (query.get("v") or [None])[0], "watch"
    elif len(segments) >= 2 and segments[0] in {"live", "shorts", "embed", "v"}:
        video_id, kind = segments[1], segments[0]

    if not video_id:
        return UrlCheck(original, False, error="URL YouTube tidak berisi ID video (watch/live/shorts/youtu.be)")
    if not VIDEO_ID_RE.match(video_id):
        return UrlCheck(original, False, error=f"ID video '{video_id}' tidak valid")

    # Parameter pelacakan (si, feature, pp, dll.) dibuang; hanya ID yang dipertahankan.
    normalized = f"https://www.youtube.com/watch?v={video_id}"
    return UrlCheck(original, True, normalized=normalized, video_id=video_id, kind=kind)
