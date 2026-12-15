"""Parser laporan pemantauan (format WhatsApp) berbasis blok.

Setiap blok diawali oleh baris nama lokasi (mis. ``*Pel. Ketapang*``), diikuti
baris tanggal/waktu, metadata (Cuaca, Lalin, Rekayasa Lalin) dan URL YouTube.
Metadata hanya berlaku di dalam bloknya sendiri sehingga dua lokasi tidak
pernah tercampur.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date

from .naming import build_base_name, make_unique, sanitize_filename
from .urls import check_youtube_url, classify_youtube_inventory_url, find_urls

MONTHS = {
    "jan": 1, "januari": 1, "january": 1,
    "feb": 2, "februari": 2, "pebruari": 2, "february": 2,
    "mar": 3, "maret": 3, "march": 3,
    "apr": 4, "april": 4,
    "mei": 5, "may": 5,
    "jun": 6, "juni": 6, "june": 6,
    "jul": 7, "juli": 7, "july": 7,
    "agu": 8, "agt": 8, "ags": 8, "agus": 8, "agustus": 8, "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10, "oct": 10, "october": 10,
    "nov": 11, "nopember": 11, "november": 11,
    "des": 12, "desember": 12, "dec": 12, "december": 12,
}
DAY_NAMES = r"(?:senin|selasa|rabu|kamis|jum'?at|sabtu|minggu|ahad|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
TZ_RE = r"(WIB|WITA|WIT)"

TEXT_DATE_RE = re.compile(
    rf"(?:{DAY_NAMES}\s*,?\s*)?(\d{{1,2}})\s+([A-Za-z]+)\.?\s+(\d{{4}})",
    re.IGNORECASE,
)
NUM_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b")
TIME_RE = re.compile(rf"(?<![\d.])(\d{{1,2}})[:.](\d{{2}})(?![\d.])\s*{TZ_RE}?", re.IGNORECASE)

KV_RE = re.compile(r"^\s*([A-Za-z][A-Za-z /.]{1,40}?)\s*:\s*(.*)$")
WEATHER_RE = re.compile(r"cuaca\s*:\s*([^,\n]+)", re.IGNORECASE)
WAVE_RE = re.compile(r"tinggi\s*gelombang\s*:\s*([^\n(,]+?)\s*(?:\(([^)]*)\))?\s*(?:,|$)", re.IGNORECASE)
TRAFFIC_RE = re.compile(r"^\s*(?:lalin|lalu\s*lintas|kondisi\s*lalin)\s*:\s*(.*)$", re.IGNORECASE)
ENGINEERING_RE = re.compile(r"^\s*rekayasa\s*(?:lalin|lalu\s*lintas)\s*:\s*(.*)$", re.IGNORECASE)
HEADER_DATE_RE = re.compile(r"^\s*hari\s*/?\s*tanggal\s*:\s*(.*)$", re.IGNORECASE)
TIME_ONLY_RE = re.compile(
    r"^(?:jam|pukul|waktu|pkl\.?)?\s*:?\s*\d{1,2}[:.]\d{2}\s*(?:WIB|WITA|WIT)?$", re.IGNORECASE
)
HEADER_HOURS_RE = re.compile(r"^\s*jam\s*laporan\s*:\s*(.*)$", re.IGNORECASE)

KNOWN_KEYS = {
    "cuaca", "lalin", "lalu lintas", "kondisi lalin", "rekayasa lalin",
    "rekayasa lalu lintas", "hari/tanggal", "hari / tanggal", "tanggal",
    "jam laporan", "tinggi gelombang", "keterangan", "catatan",
}


def _strip_markup(line: str) -> str:
    """Menghapus penanda format WhatsApp (*tebal*, _miring_, ~coret~)."""
    text = line.replace("‎", "").replace("‏", "").replace("\xa0", " ")
    text = re.sub(r"(?<!\w)[*_~]+|[*_~]+(?!\w)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _clean_value(value: str | None) -> str | None:
    if value is None:
        return None
    v = _strip_markup(value).strip(" ,;")
    return v or None


def parse_date(text: str) -> date | None:
    m = TEXT_DATE_RE.search(text)
    if m:
        month = MONTHS.get(m.group(2).lower().rstrip("."))
        if month:
            try:
                return date(int(m.group(3)), month, int(m.group(1)))
            except ValueError:
                return None
    m = NUM_DATE_RE.search(text)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    return None


def parse_time(text: str) -> tuple[str, str | None] | None:
    for m in TIME_RE.finditer(text):
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            tz = m.group(3).upper() if m.group(3) else None
            return f"{hh:02d}:{mm:02d}", tz
    return None


def _is_datetime_line(text: str) -> bool:
    return parse_date(text) is not None and parse_time(text) is not None


@dataclass
class ParsedEntry:
    id: str
    index: int
    location: str | None = None
    date: str | None = None  # YYYY-MM-DD
    time: str | None = None  # HH:MM
    timezone: str | None = None
    weather: str | None = None
    wave_height: str | None = None
    wave_direction: str | None = None
    traffic: str | None = None
    traffic_engineering: str | None = None
    notes: list[str] = field(default_factory=list)
    url_original: str = ""
    url: str | None = None
    video_id: str | None = None
    url_valid: bool = False
    url_error: str | None = None
    youtube_source_valid: bool = False
    youtube_source_kind: str | None = None
    youtube_source_url: str | None = None
    youtube_playlist_id: str | None = None
    youtube_source_error: str | None = None
    filename: str = ""
    filename_manual: bool = False
    warnings: list[str] = field(default_factory=list)
    raw_block: str = ""
    canonical_title: str | None = None
    canonical_title_complete: bool = False
    monitoring_recognition: dict = field(default_factory=dict)
    recognition_status: str = "not_identified"
    event_date_source: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class _Block:
    location: str | None = None
    location_bold: bool = False
    date: date | None = None
    time: str | None = None
    timezone: str | None = None
    weather: str | None = None
    wave_height: str | None = None
    wave_direction: str | None = None
    traffic: str | None = None
    traffic_engineering: str | None = None
    notes: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)

    def has_content(self) -> bool:
        return bool(
            self.location or self.date or self.time or self.weather or self.traffic
            or self.traffic_engineering or self.urls
        )


@dataclass
class ParseResult:
    entries: list[ParsedEntry]
    warnings: list[str]
    report_date: str | None
    report_hours: str | None

    def to_dict(self) -> dict:
        valid = sum(1 for e in self.entries if e.url_valid)
        inventory = sum(1 for e in self.entries if e.youtube_source_valid)
        return {
            "entries": [e.to_dict() for e in self.entries],
            "warnings": self.warnings,
            "report_date": self.report_date,
            "report_hours": self.report_hours,
            "summary": {
                "total_urls": len(self.entries),
                "valid_urls": valid,
                "invalid_urls": len(self.entries) - inventory,
                "inventory_urls": inventory,
                "downloadable_video_urls": valid,
                "entries_with_warnings": sum(1 for e in self.entries if e.warnings),
            },
        }


def _apply_metadata_line(block: _Block, clean: str) -> bool:
    """Mengisi metadata dari satu baris. True jika baris dikenali sebagai metadata."""
    handled = False
    m = ENGINEERING_RE.match(clean)
    if m:
        block.traffic_engineering = _clean_value(m.group(1))
        return True
    m = TRAFFIC_RE.match(clean)
    if m:
        block.traffic = _clean_value(m.group(1))
        return True
    m = WEATHER_RE.search(clean)
    if m:
        block.weather = _clean_value(m.group(1))
        handled = True
    m = WAVE_RE.search(clean)
    if m:
        block.wave_height = _clean_value(m.group(1))
        block.wave_direction = _clean_value(m.group(2))
        handled = True
    return handled


def parse_report(text: str) -> ParseResult:
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    global_warnings: list[str] = []
    report_date: date | None = None
    report_hours: str | None = None

    blocks: list[_Block] = []
    current = _Block()

    def close_current() -> None:
        nonlocal current
        if current.has_content():
            blocks.append(current)
        current = _Block()

    # Pre-compute baris non-kosong berikutnya untuk deteksi judul lokasi.
    cleaned = [_strip_markup(line) for line in lines]
    next_nonempty: list[str | None] = [None] * len(lines)
    upcoming: str | None = None
    for i in range(len(lines) - 1, -1, -1):
        next_nonempty[i] = upcoming
        if cleaned[i]:
            upcoming = cleaned[i]

    for i, raw in enumerate(lines):
        clean = cleaned[i]
        if not clean:
            continue

        # --- Header laporan (berlaku global, bukan bagian dari blok) ---
        m = HEADER_DATE_RE.match(clean)
        if m:
            report_date = parse_date(m.group(1)) or report_date
            continue
        m = HEADER_HOURS_RE.match(clean)
        if m:
            report_hours = _clean_value(m.group(1))
            continue

        # --- URL ---
        urls = find_urls(raw)
        if urls:
            current.urls.extend(urls)
            current.lines.append(raw)
            # Teks lain di baris yang sama (jarang) diabaikan.
            continue

        # --- Tanggal & waktu pengamatan ---
        # Complete WhatsApp live titles frequently contain both a place and a
        # date/time separated by pipes. Keep those lines as the block title so
        # _entry_from_block can normalize location + event metadata together.
        combined_monitoring_title = False
        if "|" in clean:
            try:
                from ..services.monitoring_intelligence import normalize_monitoring_title
                title_hint = normalize_monitoring_title(clean)
                combined_monitoring_title = bool(
                    title_hint.get("node_name")
                    and (title_hint.get("event_date") or title_hint.get("event_time"))
                )
            except Exception:
                combined_monitoring_title = False
        if (_is_datetime_line(clean) and not combined_monitoring_title
                and not KV_RE.match(clean.split(",")[0])):
            if current.urls:  # tanggal baru setelah URL → blok baru tanpa judul
                close_current()
            d = parse_date(clean)
            t = parse_time(clean)
            current.date = d
            if t:
                current.time, current.timezone = t
            current.lines.append(raw)
            continue

        # --- Waktu saja (tanpa tanggal), mis. "Pukul 09:30 WIB" ---
        if TIME_ONLY_RE.match(clean) and current.time is None:
            t = parse_time(clean)
            if t:
                current.time, current.timezone = t
                current.lines.append(raw)
                continue

        # --- Metadata kunci : nilai ---
        if _apply_metadata_line(current, clean):
            current.lines.append(raw)
            continue

        kv = KV_RE.match(clean)
        if kv and kv.group(1).strip().lower() not in KNOWN_KEYS and not re.match(r"^\s*pel\.", clean, re.I):
            current.notes.append(clean)
            current.lines.append(raw)
            continue

        # --- Kandidat judul lokasi ---
        is_bold = raw.strip().startswith("*") and raw.strip().rstrip().endswith("*")
        next_is_dt = bool(next_nonempty[i] and _is_datetime_line(next_nonempty[i]))
        if current.urls or current.date or current.weather or current.traffic:
            if current.urls or is_bold or next_is_dt or current.location is None:
                close_current()
                current.location = clean
                current.location_bold = is_bold
                current.lines.append(raw)
            else:
                current.notes.append(clean)
                current.lines.append(raw)
        elif current.location is None:
            current.location = clean
            current.location_bold = is_bold
            current.lines.append(raw)
        elif is_bold or next_is_dt:
            # Judul sebelumnya tidak memiliki data apa pun (mis. judul laporan) → ganti.
            current = _Block(location=clean, location_bold=is_bold, lines=[raw])
        else:
            current.notes.append(clean)
            current.lines.append(raw)

    close_current()

    entries: list[ParsedEntry] = []
    for block in blocks:
        if not block.urls:
            if block.date or block.traffic or block.weather:
                global_warnings.append(
                    f"Blok '{block.location or 'tanpa nama'}' tidak memiliki URL YouTube dan dilewati."
                )
            continue
        for url_raw in block.urls:
            entries.append(_entry_from_block(block, url_raw, len(entries) + 1, report_date))

    if not entries:
        global_warnings.append("Tidak ada URL YouTube yang terdeteksi pada laporan.")

    apply_filenames(entries)

    # Duplikasi URL di dalam satu laporan.
    seen: dict[str, int] = {}
    for e in entries:
        if e.video_id:
            if e.video_id in seen:
                e.warnings.append(f"URL sama dengan entri No. {seen[e.video_id]}")
            else:
                seen[e.video_id] = e.index

    return ParseResult(
        entries=entries,
        warnings=global_warnings,
        report_date=report_date.isoformat() if report_date else None,
        report_hours=report_hours,
    )


def _standardize_entry_metadata(entry: ParsedEntry, *, event_date_source: str | None = None) -> None:
    """Build the canonical four-part transport-monitoring title from report fields.

    A WhatsApp/report date is useful context but is not silently promoted to an
    independently verified event timestamp; its provenance is kept and the
    recognition status is downgraded for operator review.
    """
    from ..services.monitoring_intelligence import normalize_monitoring_title

    location = entry.location or ""
    clock = entry.time or ""
    if clock:
        clock = clock.replace(":", ".")
        if entry.timezone:
            clock = f"{clock} {entry.timezone.upper()}"
    event_date = entry.date or ""
    condition = entry.traffic or ""
    assembled = f"{location} | {clock} | {event_date} | {condition}"
    recognition = normalize_monitoring_title(
        assembled,
        source_timezone=entry.timezone,
        description=" ".join(entry.notes or []),
    )
    if event_date_source == "report_header":
        recognition["warnings"] = list(recognition.get("warnings") or [])
        recognition["warnings"].append("Tanggal berasal dari header laporan, bukan tanggal yang dicantumkan pada blok simpul; perlu verifikasi operator.")
        recognition["recognition_status"] = "needs_review"
        recognition["event_key"] = None
        recognition["canonical_title_complete"] = False
    entry.canonical_title = recognition.get("canonical_title")
    entry.canonical_title_complete = bool(recognition.get("canonical_title_complete"))
    entry.monitoring_recognition = recognition
    entry.recognition_status = str(recognition.get("recognition_status") or "not_identified")
    entry.event_date_source = event_date_source


def _entry_from_block(block: _Block, url_raw: str, index: int, report_date: date | None) -> ParsedEntry:
    check = check_youtube_url(url_raw)
    source = classify_youtube_inventory_url(url_raw)
    # A WhatsApp paste often puts the complete live title on one line and the
    # YouTube URL on the next. Parse that title before falling back to the
    # block/header fields so the preview is populated automatically.
    title_recognition = {}
    try:
        from ..services.monitoring_intelligence import normalize_monitoring_title
        title_recognition = normalize_monitoring_title(str(block.location or ""))
    except Exception:
        title_recognition = {}
    parsed_date = title_recognition.get("event_date")
    try:
        title_date = date.fromisoformat(str(parsed_date)) if parsed_date else None
    except ValueError:
        title_date = None
    d = block.date or title_date or report_date
    location_value = block.location
    parsed_location = title_recognition.get("node_name")
    if parsed_location and (not location_value or parsed_location.casefold() != location_value.casefold()):
        location_value = parsed_location
    parsed_time = title_recognition.get("event_time")
    parsed_timezone = title_recognition.get("timezone")
    parsed_traffic = title_recognition.get("traffic_condition")
    entry = ParsedEntry(
        id=uuid.uuid4().hex[:12],
        index=index,
        location=location_value,
        date=d.isoformat() if d else None,
        time=block.time or (str(parsed_time).replace(".", ":") if parsed_time else None),
        timezone=block.timezone or parsed_timezone,
        weather=block.weather,
        wave_height=block.wave_height,
        wave_direction=block.wave_direction,
        traffic=block.traffic or parsed_traffic,
        traffic_engineering=block.traffic_engineering,
        notes=list(block.notes),
        url_original=url_raw,
        url=check.normalized,
        video_id=check.video_id,
        url_valid=check.valid,
        url_error=check.error,
        youtube_source_valid=bool(source.get("valid")),
        youtube_source_kind=source.get("kind"),
        youtube_source_url=source.get("normalized"),
        youtube_playlist_id=source.get("playlist_id"),
        youtube_source_error=source.get("error"),
        raw_block="\n".join(block.lines),
    )
    if len(block.urls) > 1:
        entry.warnings.append("Blok ini berisi lebih dari satu URL; metadata yang sama dipakai untuk semua URL.")
    event_date_source = ("block" if block.date is not None else "title" if title_date is not None
                         else "report_header" if report_date is not None else None)
    if block.date is None and report_date is not None:
        entry.warnings.append("Tanggal pengamatan tidak ditemukan; memakai tanggal laporan untuk konteks dan perlu diverifikasi.")
    _standardize_entry_metadata(entry, event_date_source=event_date_source)
    for warning in title_recognition.get("warnings", []) if isinstance(title_recognition, dict) else []:
        if warning not in entry.warnings:
            entry.warnings.append(str(warning))
    entry.warnings.extend(validate_entry_fields(entry))
    entry.warnings.extend(w for w in (entry.monitoring_recognition or {}).get("warnings", []) if w not in entry.warnings)
    return entry


def validate_entry_fields(entry: ParsedEntry) -> list[str]:
    warnings = []
    if not entry.location:
        warnings.append("Nama lokasi tidak ditemukan.")
    if not entry.date:
        warnings.append("Tanggal tidak ditemukan.")
    if not entry.time:
        warnings.append("Waktu pengamatan tidak ditemukan.")
    if not entry.traffic:
        warnings.append("Kondisi lalu lintas (Lalin) tidak ditemukan.")
    if not entry.youtube_source_valid:
        warnings.append(f"URL sumber YouTube tidak valid: {entry.youtube_source_error or entry.url_error or 'format tidak didukung'}")
    elif not entry.url_valid:
        warnings.append(f"URL ini adalah sumber inventaris {entry.youtube_source_kind}, bukan URL video langsung untuk unduhan batch.")
    return warnings


def apply_filenames(entries: list[ParsedEntry]) -> None:
    """Menghitung ulang nama file dan metadata kanonis setelah field diedit."""
    bases = []
    for e in entries:
        # The date supplied by the block remains explicit; a report-header date
        # remains review-only even when filenames are refreshed.
        _standardize_entry_metadata(e, event_date_source=e.event_date_source or ("block" if e.date else None))
        if e.filename_manual and e.filename:
            bases.append(sanitize_filename(re.sub(r"\.(mp4|mkv|webm)$", "", e.filename, flags=re.I)))
        else:
            bases.append(build_base_name(e.date, e.time, e.location, e.traffic))
    for e, name in zip(entries, make_unique(bases)):
        e.filename = name
