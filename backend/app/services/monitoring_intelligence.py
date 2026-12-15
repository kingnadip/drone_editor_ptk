"""Lightweight Indonesian transport-monitoring title normalization.

No network, API key, model download, or visual inference is used here. Metadata
scores are completeness/match scores, never visual-AI probabilities.
"""
from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher
import unicodedata
from datetime import date
from typing import Any

MONTHS = {
    "januari": 1, "jan": 1, "februari": 2, "feb": 2, "maret": 3, "mar": 3,
    "april": 4, "apr": 4, "mei": 5, "juni": 6, "jun": 6,
    "juli": 7, "jul": 7, "agustus": 8, "agu": 8, "agt": 8,
    "september": 9, "sep": 9, "oktober": 10, "okt": 10,
    "november": 11, "nov": 11, "desember": 12, "des": 12,
}
WEEKDAYS = {
    "senin": "Senin", "selasa": "Selasa", "rabu": "Rabu", "kamis": "Kamis",
    "jumat": "Jumat", "jum'at": "Jumat", "jum’at": "Jumat", "sabtu": "Sabtu", "minggu": "Minggu",
}
WEEKDAY_BY_INDEX = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
TRAFFIC_CANONICAL = (
    "Tidak Teridentifikasi", "Padat Merayap", "Ramai Lancar", "Normal Lancar", "Normal", "Lancar", "Ramai", "Padat", "Macet",
)
TRAFFIC_ALIASES = (
    ("Tidak Teridentifikasi", ("tidak teridentifikasi", "belum teridentifikasi", "unknown", "tidak diketahui", "n/a", "menunggu analisis ai")),
    ("Padat Merayap", ("padat merayap", "merayap", "stop and go", "stop-go")),
    ("Ramai Lancar", ("ramai lancar", "ramai-lancar", "moderate flowing")),
    ("Normal Lancar", ("normal lancar", "lancar normal", "normal flow", "free flow", "lancar", "arus lancar")),
    ("Normal", ("normal",)),
    ("Macet", ("macet total", "kemacetan", "macet", "stuck", "gridlock")),
    ("Padat", ("sangat padat", "padat", "congested", "heavy traffic")),
    ("Ramai", ("ramai", "moderate traffic", "busy")),
)


def _fold(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("’", "'").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", text).strip()


def _node_similarity(left: str, right: str) -> float:
    """Fuzzy place-name similarity; tolerate prefixes, spelling variants and extra descriptors."""
    def tokens(value: str) -> list[str]:
        return [x for x in re.sub(r"[^a-z0-9]+", " ", _fold(value).casefold()).split()
                if x not in {"live", "dari", "di", "area", "pantauan", "monitoring", "simpul"}]
    a, b = tokens(left), tokens(right)
    if not a or not b:
        return 0.0
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    matched = 0
    for token in shorter:
        best = max((SequenceMatcher(None, token, other).ratio() for other in longer), default=0.0)
        if best >= 0.82:
            matched += 1
    token_coverage = matched / max(1, len(shorter))
    phrase = SequenceMatcher(None, " ".join(a), " ".join(b)).ratio()
    # Every meaningful token in the shorter name must be represented. This
    # accepts extra descriptors and small typos but prevents Merak -> Bakauheni
    # merely because both names contain the generic word "Pelabuhan".
    if token_coverage < 0.80:
        return 0.0
    return token_coverage * 0.86 + phrase * 0.14


def _normalize_node(value: str) -> str:
    """Canonicalize a transport-node name; never promote a publisher/UPT label."""
    from .node_naming import normalize_transport_node_name
    return normalize_transport_node_name(value)


def _parse_date(value: str) -> tuple[str | None, str | None, str | None]:
    text = _fold(value)
    weekday_match = re.search(r"\b(senin|selasa|rabu|kamis|jumat|jum['’]?at|sabtu|minggu)\b", text, re.I)
    weekday = WEEKDAYS.get(weekday_match.group(1).casefold().replace("’", "'")) if weekday_match else None
    candidates = [
        re.search(r"(?:(senin|selasa|rabu|kamis|jumat|jum['’]?at|sabtu|minggu)\s*,?\s*)?(\d{1,2})\s+([a-zA-ZÀ-ÿ]+)\s+(20\d{2})", text, re.I),
        re.search(r"(?:(senin|selasa|rabu|kamis|jumat|sabtu|minggu)\s*,?\s*)?(\d{1,2})[./-](\d{1,2})[./-](20\d{2})", text, re.I),
        re.search(r"(?<!\d)(20\d{2})-(\d{1,2})-(\d{1,2})(?!\d)", text),
    ]
    try:
        if candidates[0]:
            m = candidates[0]
            month = MONTHS.get(m.group(3).casefold())
            if not month:
                return None, weekday, "Nama bulan tidak dikenali."
            parsed = date(int(m.group(4)), month, int(m.group(2)))
            weekday = WEEKDAYS.get((m.group(1) or "").casefold().replace("’", "'"), weekday)
        elif candidates[1]:
            m = candidates[1]
            parsed = date(int(m.group(4)), int(m.group(3)), int(m.group(2)))
            weekday = WEEKDAYS.get((m.group(1) or "").casefold().replace("’", "'"), weekday)
        elif candidates[2]:
            m = candidates[2]
            parsed = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        else:
            return None, weekday, None
    except ValueError:
        return None, weekday, "Tanggal tidak valid."
    actual_weekday = WEEKDAY_BY_INDEX[parsed.weekday()]
    if weekday and weekday != actual_weekday:
        return parsed.isoformat(), weekday, f"Hari pada judul ({weekday}) tidak sesuai tanggal ({actual_weekday})."
    return parsed.isoformat(), actual_weekday, None


def _parse_time(value: str) -> tuple[str | None, str | None]:
    text = _fold(value)
    # Calendar dates such as 02.02.2025 are not clock times.
    text = re.sub(r"(?<!\d)(?:\d{1,2}[./-]\d{1,2}[./-]20\d{2}|20\d{2}-\d{1,2}-\d{1,2})(?!\d)", " ", text)
    match = re.search(r"(?<![\d.])(?:jam\s*)?(\d{1,2})\s*[:.]\s*(\d{2})(?:\s*(WIB|WITA|WIT))?\b(?![.\d])", text, re.I)
    if not match:
        return None, None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None, None
    zone = (match.group(3) or "").upper() or None
    return f"{hour:02d}.{minute:02d}", zone


def _parse_traffic(value: str) -> str | None:
    text = _fold(value).casefold()
    # Directional prose is context, not a traffic category. The condition itself
    # is recognized in the remaining phrase.
    text = re.sub(r"^(?:dari\s+)?(?:arah|jalur|lajur)\s+[^,;|]+?(?=\s+(?:normal|lancar|ramai|padat|macet))", "", text)
    for canonical, aliases in TRAFFIC_ALIASES:
        for alias in aliases:
            if re.search(rf"(?<![\w]){re.escape(alias)}(?![\w])", text):
                # Do not convert a negated term to a positive state.
                if re.search(rf"\b(?:tidak|belum|kurang|tidak terlalu)\s+{re.escape(alias)}\b", text):
                    continue
                return canonical
    return None


def _split_title(title: str) -> tuple[list[str], str]:
    text = _fold(title)
    if "|" in text:
        return [part.strip() for part in text.split("|")], "pipe"
    # Fallback for older titles using spaced hyphens; avoid splitting KM 57 or hyphenated place names.
    parts = [p.strip() for p in re.split(r"\s+-\s+", text) if p.strip()]
    return (parts, "dash") if len(parts) >= 3 else ([text] if text else [], "none")



def extract_node_name_from_title(title: str, node_keywords: list[str] | None = None) -> tuple[str, bool]:
    """Extract a transport node from the individual video title only.

    The optional keyword list is treated as an alias/master list. Channel,
    uploader, description, and UPT labels are intentionally excluded.
    """
    from .node_naming import identify_node_in_title
    result = identify_node_in_title(title, node_keywords=node_keywords or [])
    node = str(result.get("node_name") or "")
    method = str(result.get("method") or "")
    return node, bool(node and ("alias" in method or "canonical_node_master" in method))


def normalize_monitoring_title(title: str, *, node_keywords: list[str] | None = None,
                               node_alias_map: dict | None = None,
                               canonical_node_name: str | None = None,
                               source_timezone: str | None = None,
                               description: str = "", channel_title: str = "") -> dict:
    """Parse an Indonesian traffic-monitoring title and return a canonical 4-part title."""
    raw = _fold(title)
    parts, separator = _split_title(raw)
    combined = " ".join([raw, _fold(description), _fold(channel_title)])
    # Node identity comes exclusively from the per-video title. Descriptions,
    # channel titles and uploader names are not allowed to become node labels.
    from .node_naming import identify_node_in_title
    node_identity = identify_node_in_title(
        raw, node_keywords=node_keywords or [], node_alias_map=node_alias_map,
        canonical_node_name=canonical_node_name,
    )
    node = str(node_identity.get("node_name") or "")
    node_master_match = bool(node and ("alias" in str(node_identity.get("method") or "")
                                      or "canonical_node_master" in str(node_identity.get("method") or "")))
    time_value = zone = None
    date_value = weekday = None
    date_warning = None
    for part in parts or [raw]:
        tm, tz = _parse_time(part)
        if tm and not time_value:
            time_value, zone = tm, tz
        dt, day, warning = _parse_date(part)
        if dt and not date_value:
            date_value, weekday = dt, day
            date_warning = warning
        elif warning and not date_warning:
            date_warning = warning
    # Search whole title and descriptive metadata as fallback, never use published_at as event time.
    if not time_value:
        time_value, zone = _parse_time(combined)
    if not date_value:
        date_value, weekday, date_warning = _parse_date(combined)
    if not zone and source_timezone and str(source_timezone).upper() in {"WIB", "WITA", "WIT"}:
        zone = str(source_timezone).upper()
    traffic = None
    # Prefer final pipe field, then explicit condition field, then all metadata.
    for part in reversed(parts):
        traffic = _parse_traffic(part)
        if traffic:
            break
    if not traffic:
        traffic = _parse_traffic(combined)
    monitoring_terms = ("pantauan", "pemantauan", "monitoring", "cctv", "lalu lintas", "lalin", "traffic", "drone")
    transport_terms = ("km", "rest area", "gerbang tol", "jalan tol", "terminal", "stasiun", "pelabuhan", "dermaga", "bandara", "simpang", "jembatan", "jalan")
    has_monitoring_context = any(t in combined.casefold() for t in monitoring_terms) or (separator in {"pipe", "dash"} and len(parts) >= 3)
    has_transport_context = any(t in raw.casefold() for t in transport_terms) or node_master_match
    # The intake identity contract is node + calendar date/weekday + event time.
    # Traffic condition is an analysis output/optional metadata, not a title gate.
    fields_present = sum(bool(x) for x in (node, time_value, date_value))
    completeness_score = round(fields_present / 3 * 100)
    metadata_match_score = min(100, (25 if has_monitoring_context else 0) + (25 if has_transport_context else 0)
                               + (15 if node else 0) + (15 if date_value else 0) + (10 if time_value else 0)
                               + (10 if traffic else 0))
    warnings = []
    if date_warning:
        warnings.append(date_warning)
    if time_value and not zone:
        warnings.append("Zona waktu tidak tercantum; tidak diasumsikan WIB/WITA/WIT.")
    if not node:
        warnings.append("Nama simpul belum dapat diidentifikasi dari judul/metadata.")
    if not date_value:
        warnings.append("Tanggal kejadian belum ditemukan; tanggal publikasi tidak otomatis digunakan.")
    if not time_value:
        warnings.append("Jam kejadian belum ditemukan.")
    # The numeric calendar date is authoritative. A conflicting weekday label is
    # corrected in the canonical title and retained as an audit warning; it must
    # not reject an otherwise valid node/date/time identity.
    complete = bool(node and time_value and date_value)
    if complete:
        status = "identified"
    elif has_monitoring_context and has_transport_context:
        status = "needs_review"
    else:
        status = "not_identified"
    node_out = node or "Simpul Belum Teridentifikasi"
    time_out = f"{time_value} {zone}" if time_value and zone else (time_value if time_value else "Waktu Belum Teridentifikasi")
    if date_value:
        parsed_date = date.fromisoformat(date_value)
        # The calendar date is authoritative when a pasted weekday label conflicts.
        weekday = WEEKDAY_BY_INDEX[parsed_date.weekday()]
        date_out = (f"{weekday}, {parsed_date.day} "
                    f"{('Januari Februari Maret April Mei Juni Juli Agustus September Oktober November Desember'.split())[parsed_date.month-1]} "
                    f"{parsed_date.year}")
    else:
        date_out = "Tanggal Belum Teridentifikasi"
    condition_out = traffic or "Tidak Teridentifikasi"
    canonical_title = f"{node_out} | {date_out} | {time_out} | {condition_out}"
    normalized = {
        "source_title_raw": str(title or ""), "canonical_title": canonical_title,
        "canonical_title_complete": complete, "title_format_version": "monitoring-title-v3",
        "separator_detected": separator, "parts_detected": len(parts),
        "node_name": node or None, "node_master_match": node_master_match,
        "node_identity_confidence": float(node_identity.get("confidence") or 0.0),
        "node_identity_threshold": float(node_identity.get("threshold") or 0.85),
        "node_identity_accepted": bool(node_identity.get("identified")),
        "node_identity_method": node_identity.get("method"),
        "node_identity_matched_alias": node_identity.get("matched_alias"),
        "node_identity_ambiguous": bool(node_identity.get("ambiguous")),
        "node_identity_reason": node_identity.get("reason"),
        "event_time": time_value, "timezone": zone, "event_date": date_value,
        "weekday": weekday, "weekday_corrected_from_source": bool(date_warning and date_value),
        "traffic_condition": traffic,
        "recognition_status": status, "completeness_score": completeness_score,
        "metadata_match_score": metadata_match_score,
        "score_type": "metadata_completeness_and_context_match_not_visual_ai_probability",
        "warnings": warnings,
    }
    normalized["event_key"] = build_event_key(normalized) if date_value else None
    return normalized



def format_canonical_title(node_name: str | None, event_time: str | None, event_date: str | None,
                           traffic_condition: str | None, timezone_name: str | None = None) -> str:
    """Format one canonical display title shared by every module.

    Canonical title is metadata identity, not a media filename.
    Shape: Simpul | Hari, Tanggal | Jam [zona waktu] | Kondisi.
    Missing condition stays explicit as "Tidak Teridentifikasi"; AI analysis is not a traffic-data source.
    """
    raw_node = str(node_name or "").strip()
    placeholder_tokens = re.sub(r"[^a-z0-9]+", " ", raw_node.casefold()).strip()
    node = ("Simpul Belum Teridentifikasi" if placeholder_tokens in {
        "simpul belum teridentifikasi", "belum teridentifikasi", "tanpa lokasi", "unknown"
    } else (_normalize_node(raw_node) or "Simpul Belum Teridentifikasi"))
    time_value = None
    if event_time:
        parsed_time, parsed_zone = _parse_time(str(event_time))
        if parsed_time:
            time_value = parsed_time
        else:
            raw_time = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", str(event_time))
            if raw_time and int(raw_time.group(1)) < 24 and int(raw_time.group(2)) < 60:
                time_value = f"{int(raw_time.group(1)):02d}.{int(raw_time.group(2)):02d}"
    zone = str(timezone_name or "").upper()
    time_out = (f"{time_value} {zone}" if time_value and zone in {"WIB", "WITA", "WIT"}
                else time_value or "Waktu Belum Teridentifikasi")
    date_out = "Tanggal Belum Teridentifikasi"
    if event_date:
        try:
            parsed_date = date.fromisoformat(str(event_date))
            month_name = "Januari Februari Maret April Mei Juni Juli Agustus September Oktober November Desember".split()[parsed_date.month - 1]
            date_out = f"{WEEKDAY_BY_INDEX[parsed_date.weekday()]}, {parsed_date.day} {month_name} {parsed_date.year}"
        except ValueError:
            pass
    condition = str(traffic_condition or "").strip() or "Tidak Teridentifikasi"
    return f"{node} | {date_out} | {time_out} | {condition}"

def build_event_key(metadata: dict) -> str | None:
    node, event_date, event_time, zone = (metadata.get("node_name"), metadata.get("event_date"),
                                         metadata.get("event_time"), metadata.get("timezone"))
    if not all((node, event_date, event_time, zone)):
        return None
    raw = "|".join((re.sub(r"[^a-z0-9]+", "", str(node).casefold()), str(event_date), str(event_time), str(zone).upper()))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def compare_event_metadata(left: dict, right: dict, tolerance_minutes: int = 5) -> dict:
    """Conservative cross-channel event match; same node/date and close explicit local time."""
    from datetime import datetime
    if not all(left.get(k) and right.get(k) for k in ("node_name", "event_date", "event_time", "timezone")):
        return {"match": False, "level": "insufficient_metadata"}
    same_node = re.sub(r"[^a-z0-9]+", "", str(left["node_name"]).casefold()) == re.sub(r"[^a-z0-9]+", "", str(right["node_name"]).casefold())
    if not same_node or left["event_date"] != right["event_date"] or str(left["timezone"]).upper() != str(right["timezone"]).upper():
        return {"match": False, "level": "different_event_metadata"}
    try:
        a = datetime.strptime(str(left["event_time"]), "%H.%M")
        b = datetime.strptime(str(right["event_time"]), "%H.%M")
        delta = abs(int((a - b).total_seconds() / 60))
    except ValueError:
        return {"match": False, "level": "invalid_time"}
    if delta <= max(0, min(60, int(tolerance_minutes))):
        return {"match": True, "level": "event_candidate", "time_delta_minutes": delta,
                "auto_deduplicate": False, "note": "Kandidat kejadian lintas channel; operator perlu memastikan sudut kamera/rekaman."}
    return {"match": False, "level": "outside_time_tolerance", "time_delta_minutes": delta}
