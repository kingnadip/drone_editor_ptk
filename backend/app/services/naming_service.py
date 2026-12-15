"""Standar nama output Trimmer: Clipped_DD.MM_HH.MM_Lokasi_Lalin.mp4."""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from ..core.config import DEFAULT_TRAFFIC, TRAFFIC_CONDITIONS

PREFIX = "Clipped"
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
             *(f"LPT{i}" for i in range(1, 10))}
_PATTERN = re.compile(r"^Clipped_(\d{2})\.(\d{2})_(\d{2})\.(\d{2})_(.+)_([^_]+?)(?:_(\d{2}))?\.mp4$", re.IGNORECASE)


def to_token(text: str | None, fallback: str) -> str:
    """Ubah teks menjadi token PascalCase tanpa spasi/karakter tidak valid.

    "Terminal Pulo Gebang" -> "TerminalPuloGebang", "GT Cikampek" -> "GTCikampek",
    "Padat Merayap" -> "PadatMerayap", "Rest Area KM 57" -> "RestAreaKM57".
    """
    if not text:
        return fallback
    t = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    t = _INVALID.sub(" ", t)
    t = re.sub(r"[^A-Za-z0-9]+", " ", t)
    words = [w for w in t.split() if w]
    tok = "".join(w if w.isupper() or w[0].isupper() else w[0].upper() + w[1:] for w in words)
    tok = tok[:60]
    if not tok or tok.upper() in _RESERVED:
        return fallback
    return tok


def traffic_token(cond: str | None) -> str:
    if not cond:
        cond = DEFAULT_TRAFFIC
    return to_token(cond, "TidakTeridentifikasi")


def resolve_event_datetime(event_date: str | None, event_time: str | None,
                           metadata_iso: str | None, metadata_is_utc: bool = True,
                           utc_offset_hours: float = 7, offset_seconds: float = 0.0
                           ) -> tuple[datetime | None, str]:
    """Tentukan waktu kejadian.

    Prioritas: input operator (bila diisi) > metadata waktu video > tidak diketahui.
    Waktu ekspor TIDAK pernah dipakai sebagai waktu kejadian.
    """
    if event_date and event_time:
        d = date.fromisoformat(event_date)
        hh, mm = [int(x) for x in event_time.split(":")[:2]]
        return datetime.combine(d, time(hh, mm)), "operator"
    if metadata_iso:
        dt = datetime.fromisoformat(metadata_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc if metadata_is_utc else timezone(timedelta(hours=utc_offset_hours)))
        local = dt.astimezone(timezone(timedelta(hours=utc_offset_hours))) if metadata_is_utc else dt
        local = local + timedelta(seconds=offset_seconds)
        return local.replace(tzinfo=None), "metadata"
    if event_date or event_time:
        return None, "incomplete"
    return None, "unknown"


def build_filename(event_dt: datetime | None, location: str | None, traffic: str | None,
                   suffix: str = "") -> str:
    """Build the canonical Trimmer name `Clipped_DD.MM_HH.MM_Lokasi_Lalin.mp4`.

    The calendar year is intentionally retained in DB metadata/batch folder, not
    duplicated in the filename pattern requested for Downloader and Trimmer.
    """
    if event_dt is None:
        raise ValueError("Tanggal dan waktu kejadian belum tersedia. Isi tanggal/waktu secara manual.")
    from ..downloader.naming import build_base_name
    base = build_base_name(event_dt.date().isoformat(), event_dt.strftime("%H:%M"),
                           location or "LokasiBelumTeridentifikasi", traffic or "Tidak Teridentifikasi")
    suffix_value = re.sub(r"[^A-Za-z0-9_-]+", "", str(suffix or ""))
    return f"{PREFIX}_{base}{suffix_value}.mp4"


def sanitize_custom(name: str) -> str:
    """Sanitize a custom name but enforce the same canonical date/time/location schema."""
    from ..downloader.naming import clean_component, sanitize_filename
    raw = str(name or "").strip()
    if raw.lower().endswith(".mp4"):
        raw = raw[:-4]
    raw = sanitize_filename(raw)
    match = _PATTERN.fullmatch(raw + ".mp4")
    if not match:
        raise ValueError("Format harus Clipped_DD.MM_HH.MM_Lokasi_Lalin.mp4")
    day, month, hour, minute, location, traffic, suffix = match.groups()
    day_i, month_i, hour_i, minute_i = map(int, (day, month, hour, minute))
    if not (1 <= month_i <= 12 and 1 <= day_i <= 31 and 0 <= hour_i <= 23 and 0 <= minute_i <= 59):
        raise ValueError("Tanggal atau jam pada nama file tidak valid.")
    # Validate the day/month combination without imposing a particular year.
    if month_i in {4, 6, 9, 11} and day_i > 30:
        raise ValueError("Tanggal pada nama file tidak valid untuk bulan tersebut.")
    if month_i == 2 and day_i > 29:
        raise ValueError("Tanggal Februari tidak valid.")
    loc = clean_component(location)
    traffic_value = clean_component(traffic)
    if not loc or not traffic_value:
        raise ValueError("Nama lokasi dan kondisi lalu lintas harus diisi.")
    suffix_text = f"_{suffix}" if suffix else ""
    return f"Clipped_{day_i:02d}.{month_i:02d}_{hour_i:02d}.{minute_i:02d}_{loc}_{traffic_value}{suffix_text}.mp4"


def is_valid_standard(name: str) -> bool:
    """True only for the current Rev69 Trimmer filename schema."""
    value = str(name or "")
    match = _PATTERN.fullmatch(Path(value).name)
    if not match:
        return False
    day, month, hour, minute, location, traffic, _suffix = match.groups()
    day_i, month_i, hour_i, minute_i = map(int, (day, month, hour, minute))
    if not location.strip(" ._") or not traffic.strip(" ._"):
        return False
    return (1 <= month_i <= 12 and 1 <= day_i <= (29 if month_i == 2 else 30 if month_i in {4, 6, 9, 11} else 31)
            and 0 <= hour_i <= 23 and 0 <= minute_i <= 59)


def unique_path(directory: Path, filename: str, reserved: set[str] | None = None) -> Path:
    """Hindari menimpa file: tambahkan _01, _02, ... bila nama sudah dipakai."""
    directory.mkdir(parents=True, exist_ok=True)
    reserved = {r.lower() for r in (reserved or set())}
    stem = filename[:-4] if filename.lower().endswith(".mp4") else filename
    stem = re.sub(r"_\d{2}$", "", stem) if re.search(r"_[^_]+_[^_]+_\d{2}$", stem) else stem
    cand = directory / f"{stem}.mp4"
    i = 1
    while cand.exists() or cand.name.lower() in reserved:
        cand = directory / f"{stem}_{i:02d}.mp4"
        i += 1
    return cand


def segment_filename(final_name: str, index: int, point_code: str, direction: str) -> str:
    stem = final_name[:-4] if final_name.lower().endswith(".mp4") else final_name
    d = "Pergi" if direction == "outbound" else "Kembali"
    p = "H" if point_code == "H" else f"T{point_code}"
    return f"{stem}_Seg{index:02d}_{p}{d}.mp4"


__all__ = ["to_token", "traffic_token", "build_filename", "unique_path", "sanitize_custom",
           "resolve_event_datetime", "segment_filename", "TRAFFIC_CONDITIONS", "is_valid_standard"]
