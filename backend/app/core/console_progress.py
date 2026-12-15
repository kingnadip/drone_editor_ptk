from __future__ import annotations

"""Small, dependency-free CMD download progress renderer for foreground installers."""

import os
import sys
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_SECRET_QUERY_KEYS = {
    "token", "access_token", "refresh_token", "api_key", "apikey", "key",
    "signature", "sig", "password", "passwd", "authorization", "auth",
    "x-amz-signature", "x-amz-credential", "x-goog-signature",
}


def _safe_url(value: str | None) -> str:
    raw = str(value or "unknown")
    try:
        parts = urlsplit(raw)
        if not parts.scheme or not parts.netloc:
            return raw[:500]
        query = []
        for key, val in parse_qsl(parts.query, keep_blank_values=True):
            query.append((key, "[REDACTED]" if key.casefold() in _SECRET_QUERY_KEYS else val))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))[:700]
    except Exception:
        return raw[:500]


def format_bytes(value: int | float | None) -> str:
    if value is None:
        return "?"
    amount = max(0.0, float(value))
    units = ((1024**3, "G"), (1024**2, "M"), (1024, "K"))
    for factor, suffix in units:
        if amount >= factor:
            number = amount / factor
            if number < 10:
                return f"{number:.2f}{suffix}"
            return f"{number:.0f}{suffix}" if number >= 100 else f"{number:.1f}{suffix}"
    return f"{int(amount)}B"


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds != seconds or seconds < 0 or seconds == float("inf"):
        return "?"
    value = int(seconds)
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class ConsoleDownloadProgress:
    """Render a tqdm-like single-line progress bar when explicitly enabled."""

    def __init__(self, source: str | None, target: str, total_bytes: int | None,
                 *, initial_bytes: int = 0, label: str | None = None,
                 enabled: bool | None = None, width: int = 32):
        if enabled is None:
            enabled = os.environ.get("DVP_CLI_PROGRESS", "0") == "1" or bool(getattr(sys.stdout, "isatty", lambda: False)())
        self.enabled = bool(enabled)
        self.source = _safe_url(source)
        self.target = str(target)
        self.total = int(total_bytes) if total_bytes and int(total_bytes) > 0 else None
        self.initial = max(0, int(initial_bytes or 0))
        self.width = max(12, min(48, int(width)))
        self.label = str(label or "download")
        self.started = time.monotonic()
        self.last_emit = 0.0
        self.last_width = 0
        self.current_bytes = self.initial
        self.finished = False

    def start(self) -> None:
        if not self.enabled:
            return
        print(f"From (redirected): {self.source}", flush=True)
        print(f"To: {self.target}", flush=True)
        if self.initial:
            print(f"[RESUME] Melanjutkan dari {format_bytes(self.initial)}", flush=True)
        self.update(self.initial, self.total, force=True)

    def update(self, downloaded_bytes: int, total_bytes: int | None = None, *, force: bool = False) -> None:
        if not self.enabled or self.finished:
            return
        downloaded = max(0, int(downloaded_bytes or 0))
        self.current_bytes = downloaded
        total = int(total_bytes) if total_bytes and int(total_bytes) > 0 else self.total
        if total:
            self.total = total
        now = time.monotonic()
        if not force and now - self.last_emit < 0.45:
            return
        if total:
            ratio = max(0.0, min(1.0, downloaded / total))
            percent = int(ratio * 100)
            filled = min(self.width, int(ratio * self.width))
            bar = "█" * filled + " " * (self.width - filled)
            pct_text = f"{percent:3d}%"
            total_text = format_bytes(total)
            remaining = max(0, total - downloaded)
        else:
            # Unknown content length: use an honest indeterminate bar, not a fake percent.
            phase = int(now * 3) % self.width
            bar = " " * phase + "█" + " " * max(0, self.width - phase - 1)
            pct_text = "  ?%"
            total_text = "?"
            remaining = None
        elapsed = max(0.001, now - self.started)
        transferred = max(0, downloaded - self.initial)
        speed = transferred / elapsed
        eta = (remaining / speed) if remaining is not None and speed > 0 else None
        speed_text = f"{speed / 1024**2:.1f}MB/s" if speed >= 1024**2 else f"{speed / 1024:.0f}KB/s"
        line = (f"{pct_text}|{bar}| {format_bytes(downloaded)}/{total_text} "
                f"[{format_duration(elapsed)}<{format_duration(eta)}, {speed_text}]")
        padding = " " * max(0, self.last_width - len(line))
        try:
            sys.stdout.write("\r" + line + padding)
            sys.stdout.flush()
        except UnicodeEncodeError:
            ascii_bar = "#" * (len(bar.rstrip()) if bar.strip() else 1) + " " * max(0, self.width - len(bar.rstrip()))
            fallback = (f"{pct_text}|{ascii_bar}| {format_bytes(downloaded)}/{total_text} "
                        f"[{format_duration(elapsed)}<{format_duration(eta)}, {speed_text}]")
            sys.stdout.write("\r" + fallback + " " * max(0, self.last_width - len(fallback)))
            sys.stdout.flush()
            line = fallback
        self.last_width = len(line)
        self.last_emit = now

    def finish(self, *, message: str | None = None) -> None:
        if not self.enabled or self.finished:
            return
        self.update(self.current_bytes, self.total, force=True)
        sys.stdout.write("\n")
        sys.stdout.flush()
        self.finished = True
        if message:
            print(message, flush=True)

    def close(self) -> None:
        if self.enabled and not self.finished:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.finished = True
