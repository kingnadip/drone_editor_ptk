"""Penamaan standar sumber dan hasil Trimmer.

Downloader: DD.MM_HH.MM_Lokasi_Lalin.<ext>
Trimmer:   Clipped_DD.MM_HH.MM_Lokasi_Lalin.<ext>
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable

ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f%#]')
WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
MAX_BASENAME_LEN = 150  # menyisakan ruang untuk path folder (batas 260 karakter Windows)


def clean_component(value: str | None, *, drop_dots: bool = True) -> str:
    """Membersihkan satu komponen nama file agar aman untuk Windows."""
    if not value:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    text = text.replace("*", "").replace("_", " ")
    text = ILLEGAL_CHARS_RE.sub(" ", text)
    if drop_dots:
        text = text.replace(".", " ")
    text = re.sub(r"\s+", " ", text).strip(" .-")
    return text


def sanitize_filename(name: str) -> str:
    """Membersihkan nama file utuh (tanpa ekstensi) yang mungkin diedit manual."""
    text = unicodedata.normalize("NFKC", name or "")
    text = ILLEGAL_CHARS_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if text.upper() in WINDOWS_RESERVED or text.split(".")[0].upper() in WINDOWS_RESERVED:
        text = f"_{text}"
    if len(text) > MAX_BASENAME_LEN:
        text = text[:MAX_BASENAME_LEN].rstrip(" .")
    return text or "video"


def build_base_name(
    date_iso: str | None,
    time_hhmm: str | None,
    location: str | None,
    traffic: str | None,
) -> str:
    """Menyusun nama dasar (tanpa ekstensi).

    date_iso: 'YYYY-MM-DD'; time_hhmm: 'HH:MM'.
    """
    date_part = "TanggalBelumTeridentifikasi"
    if date_iso and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date_iso).strip()):
        try:
            from datetime import date as _date
            parsed = _date.fromisoformat(str(date_iso).strip())
            date_part = f"{parsed.day:02d}.{parsed.month:02d}"
        except ValueError:
            pass
    time_part = "WaktuBelumTeridentifikasi"
    if time_hhmm and re.fullmatch(r"\d{1,2}[:.]\d{2}", str(time_hhmm).strip()):
        hh, mi = re.split(r"[:.]", str(time_hhmm).strip())
        if 0 <= int(hh) <= 23 and 0 <= int(mi) <= 59:
            time_part = f"{int(hh):02d}.{int(mi):02d}"
    # Normalize only real transport-node labels. Publisher/UPT names are not
    # valid locations and must never leak into standard filenames.
    try:
        from ..services.metadata_normalization import normalize_location_name, normalize_traffic_condition
        normalized_location = normalize_location_name(location)
        normalized_traffic = normalize_traffic_condition(traffic)
    except Exception:
        try:
            from ..services.node_naming import normalize_transport_node_name
            normalized_location = normalize_transport_node_name(location)
        except Exception:
            normalized_location = ""
        normalized_traffic = "Tidak Teridentifikasi"
    loc = clean_component(normalized_location) or "SimpulBelumTeridentifikasi"
    lalin = clean_component(normalized_traffic) or "TidakTeridentifikasi"
    return sanitize_filename(f"{date_part}_{time_part}_{loc}_{lalin}")


def make_unique(names: Iterable[str]) -> list[str]:
    """Menambahkan nomor urut pada nama duplikat (case-insensitive seperti Windows)."""
    result: list[str] = []
    used: set[str] = set()
    for name in names:
        candidate = name
        n = 2
        while candidate.lower() in used:
            candidate = f"{name}_{n}"
            n += 1
        used.add(candidate.lower())
        result.append(candidate)
    return result


def with_extension(base: str, ext: str | None) -> str:
    ext = (ext or "mp4").lstrip(".").lower()
    return f"{base}.{ext}"


def _title_location(meta: dict) -> str:
    """Resolve the canonical node using title -> metadata -> content evidence."""
    try:
        from ..services.media_library_service import _resolve_node_name
        return _resolve_node_name(meta)
    except Exception:
        try:
            from ..services.media_library_service import _location_candidate_from_text
            for key in ("source_filename", "filename", "original_filename", "title", "video_title"):
                candidate = _location_candidate_from_text(str(meta.get(key) or ""))
                if candidate:
                    return candidate
        except Exception:
            pass
    return ""

def standard_base_from_metadata(metadata: dict | None, *, location_fallback: str | None = None) -> str:
    """Build canonical Clipped_DD.MM_HH.MM_<location>_<traffic> filename.

    Location evidence order is title/filename -> structured metadata -> content/OCR
    evidence -> neutral fallback. Publication/upload/import timestamps are never
    substituted for the actual event date/time.
    """
    meta = metadata if isinstance(metadata, dict) else {}
    try:
        from ..services.metadata_normalization import enrich_monitoring_metadata
        meta = enrich_monitoring_metadata(meta, lookup_database=not bool(meta.get("_skip_traffic_db_lookup")))
    except Exception:
        meta = dict(meta)
    report = meta.get("report_metadata") if isinstance(meta.get("report_metadata"), dict) else {}
    recognition = meta.get("monitoring_recognition") if isinstance(meta.get("monitoring_recognition"), dict) else {}
    location = _title_location(meta)
    if not location:
        candidates = (meta.get("location_name"), meta.get("location"), meta.get("parsed_location"),
                      meta.get("location_label"), report.get("location"), report.get("location_name"),
                      recognition.get("node_name"), location_fallback)
        try:
            from ..services.node_naming import normalize_transport_node_name
            for candidate in candidates:
                normalized_candidate = normalize_transport_node_name(candidate)
                if normalized_candidate:
                    location = normalized_candidate
                    break
        except Exception:
            location = ""
    location = location or "SimpulBelumTeridentifikasi"
    event_date = (meta.get("event_date") or meta.get("recorded_date") or meta.get("date")
                  or report.get("event_date") or report.get("date"))
    event_time = (meta.get("event_time") or meta.get("recorded_time") or meta.get("time")
                  or report.get("event_time") or report.get("time"))
    # A date/time explicitly embedded in the original title is valid evidence.
    title_text = " ".join(str(meta.get(k) or "") for k in ("source_filename", "filename", "original_filename", "title", "video_title"))
    if not event_date:
        match = re.search(r"(?<!\d)(20\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)", title_text)
        if match:
            event_date = f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    if not event_time:
        match = re.search(r"(?<!\d)([01]?\d|2[0-3])[.:]([0-5]\d)(?!\d)", title_text)
        if match:
            event_time = f"{int(match.group(1)):02d}:{match.group(2)}"
    traffic = (meta.get("traffic_condition") or meta.get("traffic") or meta.get("recorded_traffic")
               or report.get("traffic") or "Tidak Teridentifikasi")
    return "Clipped_" + build_base_name(
        str(event_date).strip() if event_date else None,
        str(event_time).strip() if event_time else None,
        str(location).strip() if location else "SimpulBelumTeridentifikasi",
        str(traffic).strip() if traffic else "Tidak Teridentifikasi",
    )
