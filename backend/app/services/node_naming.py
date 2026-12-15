"""Deterministic transport-node identity and naming normalization.

The module deliberately separates a transport node from its publisher/UPT label.
It uses only the individual video's title for node identity; channel/uploader,
organization, publication time, and traffic-analysis results are not node names.
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any

IDENTITY_THRESHOLD = 0.85

# Organization labels describe an owner/publisher, not the camera's transport node.
_AGENCY_PREFIX = re.compile(
    r"^(?:"
    r"unit\s+pelaksana\s+teknis|"
    r"balai\s+pengelola\s+transportasi\s+darat|"
    r"balai\s+pengelola\s+transportasi|"
    r"kementerian\s+perhubungan|kemenhub|"
    r"dinas\s+perhubungan|dishub|"
    r"direktorat\s+jenderal(?:\s+perhubungan)?|ditjen|"
    r"bptd|bptj|bpjt|uppkb|upt|blu|ksop|"
    r"kantor\s+kesyahbandaran(?:\s+dan\s+otoritas\s+pelabuhan)?"
    r")\b", re.I
)
_TRANSPORT_MARKER = re.compile(
    # Most markers are bounded words; compact "RestAreaKM57" needs its own
    # look-ahead because there is no word boundary between "Area" and "KM".
    r"(?:\b(?:pelab(?=\.|\b)|pel(?=\.|\b)|pelabuhan|sta(?=\.|\b)|stasiun|"
    r"jl(?=\.|\b)|jalan|ja(?=\.|\s)|jt(?=\.|\s)|ra(?=\.|\s*(?:km\s*)?\d)|"
    r"bandara|terminal|tta(?=\.|\s)|ttb(?=\.|\s)|ttc(?=\.|\s)|dermaga|"
    r"simpang|jembatan|ruas|gerbang\s+tol|gt|km|tol|halte|jalur)\b|"
    r"\brest\s*area(?=km|\s|\d|$))", re.I
)
_MARKER_CANONICAL = {
    "pel": "pelabuhan", "pelabuhan": "pelabuhan",
    "sta": "stasiun", "stasiun": "stasiun",
    "jl": "jalan", "jalan": "jalan", "ja": "jalan arteri", "jt": "jalan tol",
    "tta": "terminal tipe a", "ttb": "terminal tipe b", "ttc": "terminal tipe c",
    "ra": "rest area", "restarea": "rest area", "rest area": "rest area",
    "bandara": "bandara", "terminal": "terminal", "dermaga": "dermaga",
    "simpang": "simpang", "jembatan": "jembatan", "ruas": "ruas",
    "gerbang tol": "gerbang tol", "gt": "gt", "km": "km", "tol": "tol",
}
_SOURCE_CONTEXT = re.compile(
    r"\b(?:channel|kanal|pantauan|pemantauan|monitoring|live|stream|streaming|uploader|"
    r"youtube|official|cctv|kamera|kamera\s+pemantau|video|rekaman|drone|uav|uas|fpv)\b", re.I
)
_GENERIC_TOKENS = {
    "pel", "pelabuhan", "sta", "stasiun", "jl", "jalan", "ra", "rest", "area",
    "bandara", "terminal", "tta", "ttb", "ttc", "tipe", "dermaga", "simpang", "jembatan", "ruas", "gerbang",
    "tol", "gt", "km", "ja", "jt", "arteri", "halte", "jalur", "live", "pantauan", "pemantauan", "monitoring", "cctv",
    "kamera", "pemantau", "drone", "uav", "uas", "fpv", "aerial", "view", "footage",
    "rekaman", "udara", "di", "dari", "sekitar", "kondisi", "arus", "lalu", "lintas",
    "penyeberangan", "penyebrangan",
    "lalin", "hari", "ini", "dan", "menuju", "area",
}
_AGENCY_ONLY_WORDS = {
    "bptd", "bptj", "bpjt", "upt", "uppkb", "blu", "ksop", "kemenhub", "ditjen",
    "dishub", "balai", "pengelola", "transportasi", "darat", "kementerian", "perhubungan",
    "jawa", "timur", "barat", "tengah", "utara", "selatan", "jatim", "jateng", "jabar", "bali", "ntb", "ntt", "sumut", "sumbar",
    "sumsel", "sulsel", "sulut", "papua", "wilayah", "regional", "kelas", "tipe", "type",
    "provinsi", "prov", "i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x",
}
_EVENT_SUFFIX = re.compile(
    r"(?:\b(?:senin|selasa|rabu|kamis|jumat|jum['’]?at|junat|sabtu|minggu|tgl|tanggal)\b.*$|"
    r"\b\d{1,2}\s+(?:januari|jan|februari|feb|maret|mar|april|apr|mei|juni|jun|"
    r"juli|jul|agustus|agu|agt|september|sep|oktober|okt|november|nov|desember|des)\s+20\d{2}\b.*$|"
    r"\b\d{1,2}[./-]\d{1,2}[./-]20\d{2}\b.*$|"
    r"\b20\d{2}-\d{1,2}-\d{1,2}\b.*$|"
    # Short Indonesian weekday labels used by legacy project titles, e.g.
    # "Gerbang Tol Cikatama I Sel 24 Mar". Require a following day/month so
    # ordinary place words such as "Selatan" are never removed.
    r"\b(?:sen|sel|rab|kam|jum|sab|min)\.?\s+\d{1,2}\s+(?:januari|jan|februari|feb|maret|mar|april|apr|mei|juni|jun|"
    r"juli|jul|agustus|agu|agt|september|sep|oktober|okt|november|nov|desember|des)\b.*$|"
    r"\b(?:jam\s*)?\d{1,2}[.:]\d{2}(?:\s*(?:WIB|WITA|WIT))?\b.*$)", re.I
)
_TRAFFIC_SUFFIX = re.compile(
    # A traffic descriptor is removed only when an actual state follows it.
    # Do not strip "lalu lintas di Terminal X" as if it were an event suffix.
    r"(?:\s*[,:;|_-]+\s*|\s+)(?:kondisi\s*)?(?:lalin|lalu\s*lintas|traffic)"
    r"\s*[:=\-]?\s*(?:padat\s+merayap|ramai\s+lancar|normal\s+lancar|normal|tidak\s+teridentifikasi|"
    r"belum\s+teridentifikasi|macet|padat|ramai|lancar)(?:\s+\d{1,3})?\s*$|"
    r"(?:\s*[,:;|_-]+\s*|\s+)(?:padat\s+merayap|ramai\s+lancar|normal\s+lancar|normal|"
    r"tidak\s+teridentifikasi|belum\s+teridentifikasi|macet|padat|ramai|lancar)(?:\s+\d{1,3})?\s*$", re.I
)
_NON_LOCATION_SUFFIX = re.compile(
    r"(?:\s+|[_-]+)(?:cctv|kamera|kamera\s+pemantau|live|siaran\s+langsung|"
    r"pantauan|pemantauan|monitoring|drone|uav|uas|fpv|aerial|view|footage|video|"
    r"rekaman|rekaman\s+udara|laporan|stream|streaming)\s*$", re.I
)


def _fold(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("’", "'").replace("–", "-").replace("—", "-")
    text = text.replace("\u00a0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _has_transport_marker(value: str) -> bool:
    return bool(_TRANSPORT_MARKER.search(value or ""))


def has_transport_facility_marker(value: Any) -> bool:
    """Return whether text explicitly names a transport facility/type marker."""
    return _has_transport_marker(_fold(value))


def is_organization_label(value: Any) -> bool:
    """True for a publisher/UPT-only label that must never become a node."""
    text = _fold(value)
    if not text:
        return False
    # A title-like field can contain both the publisher and a real node. That is
    # not organization-only; the caller will extract the node suffix instead.
    if _has_transport_marker(text):
        return False
    compact = re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
    if _AGENCY_PREFIX.match(compact):
        remainder = _AGENCY_PREFIX.sub("", compact, count=1).strip(" -,:;|.")
        words = [word for word in remainder.split() if word]
        return not words or all(word in _AGENCY_ONLY_WORDS or word.isdigit() for word in words)
    words = [word for word in compact.split() if word]
    return bool(words) and all(word in _AGENCY_ONLY_WORDS or word.isdigit() for word in words)


def _strip_publisher_prefix(text: str) -> str:
    value = _fold(text)
    if not _AGENCY_PREFIX.match(value):
        return value
    # If the publisher segment also contains a node, retain the suffix beginning
    # at the first explicit transport facility marker (e.g. "UPT Terminal Purabaya").
    match = _TRANSPORT_MARKER.search(value)
    if match:
        return value[match.start():]
    return ""


def normalize_transport_node_name(value: Any) -> str:
    """Return one canonical Indonesian transport-node label or an empty string.

    This normalizer intentionally does not turn institutional names into nodes.
    It expands common facility abbreviations and stabilizes case/spacing.
    """
    text = _fold(value).strip(" \t\r\n\"'`[]{}()")
    if not text:
        return ""
    placeholder = re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
    compact_placeholder = re.sub(r"[^a-z0-9]+", "", text.casefold())
    # A facility class without a physical place name is not a unique node.
    if placeholder in {"pelabuhan domestik dan internasional", "pelabuhan domestik internasional",
                       "pelabuhan internasional dan domestik"}:
        return ""
    if placeholder in {"simpul belum teridentifikasi", "simpul tidak teridentifikasi",
                       "belum teridentifikasi", "tidak teridentifikasi", "lokasi belum teridentifikasi",
                       "tanpa lokasi", "unknown", "n a", "na", "none", "null"} or compact_placeholder in {
        "simpulbelumteridentifikasi", "simpultidakteridentifikasi", "lokasibelumteridentifikasi"
    }:
        return ""
    # A full canonical title is not a node name; use its node field only.
    if "|" in text:
        segments = [part.strip() for part in text.split("|") if part.strip()]
        marked = [part for part in segments if _has_transport_marker(part)]
        text = (marked[0] if marked else segments[0]) if segments else text
    # Remove filename extension and date/time/traffic information before naming.
    text = re.sub(r"\.(?:mp4|mov|mkv|avi|webm|m4v)$", "", text, flags=re.I)
    # Keep meaningful sub-location descriptors (e.g. Ekor Antrian, Buffer Zone)
    # as part of the node label while removing unmatched/paired parentheses.
    text = re.sub(r"\s*\(\s*([^)]+?)\s*\)?$", r" \1", text).strip()
    text = _EVENT_SUFFIX.sub("", text).strip(" -,:;|_")
    text = _TRAFFIC_SUFFIX.sub("", text).strip(" -,:;|_")
    # Status pipeline belongs to metadata, never a physical site identity.
    text = re.sub(r"[ _-]+menunggu[ _-]*analisis[ _-]*ai$", "", text, flags=re.I).strip(" -,:;|_")
    if _TRANSPORT_MARKER.search(text):
        # Remove a bare trailing traffic topic only after a physical facility
        # has already been named; keep leading context for later facility extraction.
        text = re.sub(r"\s+(?:kondisi\s+)?(?:lalin|lalu\s*lintas|traffic)$", "", text, flags=re.I).strip()
    text = _NON_LOCATION_SUFFIX.sub("", text).strip(" -,:;|_")
    text = re.sub(r"^(?:live|siaran\s+langsung|pantauan|pemantauan|monitoring|cctv|kamera\s+pemantau|"
                  r"drone\s+(?:view|footage)|aerial\s+(?:view|footage)|rekaman\s+udara|kamera\s+udara)\s*[:\-]?\s*",
                  "", text, flags=re.I)
    text = re.sub(r"^(?:di|dari)\s+", "", text, flags=re.I)
    # Publisher/camera context is not a physical node. When a facility marker
    # follows it, retain the facility phrase; without one, reject the label
    # instead of turning e.g. "Channel Pantauan Merak" into a node.
    if _SOURCE_CONTEXT.search(text):
        marker_match = _TRANSPORT_MARKER.search(text)
        if marker_match:
            text = text[marker_match.start():]
            text = _NON_LOCATION_SUFFIX.sub("", text).strip(" -,:;|_")
        else:
            return ""
    else:
        # Titles often prepend event context ("Antrean di", "Kondisi", etc.).
        # The first explicit facility marker is a stronger identity boundary.
        marker_match = _TRANSPORT_MARKER.search(text)
        if marker_match and marker_match.start() > 0:
            text = text[marker_match.start():]
    text = _strip_publisher_prefix(text).strip(" -,:;|_")
    if not text or is_organization_label(text):
        return ""

    # Expand common Indonesian transport abbreviations. RA is treated as Rest Area
    # only when followed by a numeric/KM identifier (or an explicit period), so a
    # proper-name prefix such as "RA Kartini" is not mistaken for a rest area.
    text = re.sub(r"\bRA\.?\s*(?=(?:KM\s*)?\d)", "Rest Area ", text, flags=re.I)
    text = re.sub(r"\bpenyebrangan\b", "Penyeberangan", text, flags=re.I)
    text = re.sub(r"\bPel\.(?=\s|$)", "Pelabuhan", text, flags=re.I)
    text = re.sub(r"\bPel\s+(?=[A-ZÀ-ÖØ-Þ])", "Pelabuhan ", text, flags=re.I)
    text = re.sub(r"\bPelab\.(?=\s|$)", "Pelabuhan", text, flags=re.I)
    text = re.sub(r"\bSta\.?(?=\s|$)", "Stasiun", text, flags=re.I)
    text = re.sub(r"\bJl\.(?=\s|$)", "Jalan", text, flags=re.I)
    text = re.sub(r"\bJA(?:\.|(?=\s))\s*", "Jalan Arteri ", text, flags=re.I)
    text = re.sub(r"\bJT(?:\.|(?=\s))\s*", "Jalan Tol ", text, flags=re.I)
    text = re.sub(r"\bGT(?:\.|(?=\s))\s*", "Gerbang Tol ", text, flags=re.I)
    text = re.sub(r"\bTTA(?:\.|(?=\s))\s*", "Terminal Tipe A ", text, flags=re.I)
    text = re.sub(r"\bTTB(?:\.|(?=\s))\s*", "Terminal Tipe B ", text, flags=re.I)
    text = re.sub(r"\bTTC(?:\.|(?=\s))\s*", "Terminal Tipe C ", text, flags=re.I)
    text = re.sub(r"\bRA\.(?=\s|$)", "Rest Area", text, flags=re.I)
    # Handles both spaced and compact public abbreviations such as
    # "RestAreaKM57", while not splitting unrelated words containing the phrase.
    text = re.sub(r"\brest\s*area(?=km|\s|\d|$)", "Rest Area ", text, flags=re.I)
    text = re.sub(r"\bkm\s*(\d+[a-z]?)\b", lambda m: f"KM {m.group(1).upper()}", text, flags=re.I)
    text = re.sub(r"\bgt\s*(\d+[a-z]?)\b", lambda m: f"GT {m.group(1).upper()}", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip(" -,:;|_\t\r\n.")
    if not text or is_organization_label(text):
        return ""

    output: list[str] = []
    for raw_word in text.split(" "):
        # Keep facility codes and transport abbreviations stable.
        word = raw_word.strip()
        low = word.casefold().rstrip(".")
        if low in {"km", "gt", "mrt", "krl", "ka", "ap", "tol", "ra", "uav", "uas", "fpv"}:
            output.append({"km": "KM", "gt": "GT", "mrt": "MRT", "krl": "KRL",
                           "ka": "KA", "ap": "AP", "tol": "Tol", "ra": "RA", "uav": "UAV",
                           "uas": "UAS", "fpv": "FPV"}[low])
        elif re.fullmatch(r"\d+[a-zA-Z]?", word):
            output.append(word.upper() if word[-1:].isalpha() else word)
        else:
            # Keep hyphenated proper names readable while applying title case.
            chunks = re.split(r"([/-])", word)
            output.append("".join(chunk if chunk in {"/", "-"} else
                                  (chunk[:1].upper() + chunk[1:].lower() if chunk else "")
                                  for chunk in chunks))
    normalized = re.sub(r"\s+", " ", " ".join(output)).strip()
    if is_organization_label(normalized):
        return ""
    # Verified spelling/abbreviation variants from the current transport-node
    # inventory. Keep sub-location descriptors such as Buffer Zone/Ekor Antrian.
    compact = re.sub(r"[^a-z0-9]+", " ", normalized.casefold()).strip()
    canonical_aliases = {
        "pelabuhan giimanuk": "Pelabuhan Gilimanuk",
        "pelabuhan gilimanuk": "Pelabuhan Gilimanuk",
        "pelabuhan gilimanuk i": "Pelabuhan Gilimanuk",
        "pelabuhan bbj bojonegara": "Pelabuhan BBJ Bojonegara",
        "pelabuhan bbj muarapilu": "Pelabuhan BBJ Muarapilu",
        "sta bekasi": "Stasiun Bekasi",
        "stasiun bekasi": "Stasiun Bekasi",
        "rest area km 57 cikampek": "Rest Area KM 57 Tol Jakarta-Cikampek",
        "rest area km 57 tol jakarta cikampek": "Rest Area KM 57 Tol Jakarta-Cikampek",
        "gerbang tol cikatama i": "Gerbang Tol Cikatama",
        "gerbang tol cikatama": "Gerbang Tol Cikatama",
        "pelabuhan penyeberangan pt sma pt wika beton": "Pelabuhan Wika Beton & Pelabuhan SMA",
        "pelabuhan penyeberangan pt wika beton pt sma": "Pelabuhan Wika Beton & Pelabuhan SMA",
        "pelabuhan wika beton pelabuhan sma": "Pelabuhan Wika Beton & Pelabuhan SMA",
        "pelabuhan sma pelabuhan wika beton": "Pelabuhan Wika Beton & Pelabuhan SMA",
    }
    return canonical_aliases.get(compact, normalized)


def _core_tokens(value: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", _fold(value).casefold())
    return [token for token in tokens if token not in _GENERIC_TOKENS]


def _marker(value: str) -> str | None:
    text = _fold(value).casefold()
    patterns = (
        (r"\b(?:pel\.?|pelabuhan)\b", "pelabuhan"),
        (r"\b(?:sta\.?|stasiun)\b", "stasiun"),
        (r"\b(?:jl\.?|jalan)\b", "jalan"),
        (r"\bra(?=\.|\s*(?:km\s*)?\d)|\brest\s*area(?=km|\s|\d|$)", "rest area"),
        (r"\bbandara\b", "bandara"), (r"\bterminal\b", "terminal"),
        (r"\bdermaga\b", "dermaga"), (r"\bsimpang\b", "simpang"),
        (r"\bjembatan\b", "jembatan"), (r"\bruas\b", "ruas"),
        (r"\bgerbang\s+tol\b", "gerbang tol"), (r"\bgt\b", "gt"),
        (r"\bkm\b", "km"), (r"\btol\b", "tol"),
    )
    for pattern, label in patterns:
        if re.search(pattern, text):
            return label
    return None


def _similarity(left: str, right: str) -> float:
    """Balanced token/phrase similarity; extra meaningful tokens reduce score."""
    a = _core_tokens(left)
    b = _core_tokens(right)
    if not a or not b:
        return 0.0
    marker_a, marker_b = _marker(left), _marker(right)
    if marker_a and marker_b and marker_a != marker_b:
        return 0.0

    # Greedy one-to-one token alignment prevents one short token from matching
    # several unrelated words and penalizes accidental trailing node tokens.
    pairs = sorted(
        ((SequenceMatcher(None, token_a, token_b).ratio(), i, j)
         for i, token_a in enumerate(a) for j, token_b in enumerate(b)),
        reverse=True,
    )
    used_a: set[int] = set()
    used_b: set[int] = set()
    matched_scores: list[float] = []
    for score, i, j in pairs:
        if i in used_a or j in used_b:
            continue
        if score < 0.72:
            continue
        used_a.add(i); used_b.add(j); matched_scores.append(score)
    recall = len(used_a) / max(1, len(a))
    precision = len(used_b) / max(1, len(b))
    f1 = (2 * precision * recall / (precision + recall)) if precision + recall else 0.0
    mean_score = sum(matched_scores) / max(1, len(matched_scores))
    phrase_score = SequenceMatcher(None, " ".join(a), " ".join(b)).ratio()
    score = 0.62 * f1 + 0.23 * mean_score + 0.15 * phrase_score
    if marker_a and marker_b and marker_a == marker_b:
        score += 0.015
    elif marker_a or marker_b:
        score *= 0.97
    return max(0.0, min(1.0, score))


def _candidate_segments(title: str) -> list[str]:
    raw = _fold(title)
    if not raw:
        return []
    if "|" in raw:
        parts = [part.strip() for part in raw.split("|") if part.strip()]
    else:
        # Only treat spaced dashes as separators; hyphens inside place names remain.
        parts = [part.strip() for part in re.split(r"\s+[–—-]\s+", raw) if part.strip()]
    if not parts:
        parts = [raw]
    cleaned = []
    for part in parts:
        value = normalize_transport_node_name(part)
        if value and value not in cleaned:
            cleaned.append(value)
    return cleaned


def identify_node_in_title(title: str, *, node_keywords: list[str] | None = None,
                           node_alias_map: dict | None = None,
                           canonical_node_name: str | None = None) -> dict:
    """Identify a transport node from the video title, with an auditable score.

    `confidence` is a deterministic name-match score, not an AI probability.
    A download may proceed as soon as it is >= 0.85; event time/date and traffic
    analysis are separate metadata/analysis stages.
    """
    raw = _fold(title)
    threshold = IDENTITY_THRESHOLD
    aliases: list[tuple[str, str, str]] = []  # (alias, canonical, source)

    def add(alias_value: Any, canonical_value: Any = None, source: str = "configured_node_keyword") -> None:
        alias_raw = _fold(alias_value)
        canonical_raw = _fold(canonical_value if canonical_value is not None else alias_value)
        alias = normalize_transport_node_name(alias_raw)
        canonical = normalize_transport_node_name(canonical_raw)
        if not alias or not canonical or is_organization_label(alias_raw) or is_organization_label(canonical_raw):
            return
        key = re.sub(r"[^a-z0-9]+", "", alias.casefold())
        if not key:
            return
        if not any(re.sub(r"[^a-z0-9]+", "", old.casefold()) == key and old_canon == canonical
                   for old, old_canon, _old_source in aliases):
            aliases.append((alias, canonical, source))

    for keyword in node_keywords or []:
        add(keyword, keyword, "configured_node_keyword")
    if isinstance(node_alias_map, dict):
        for alias, canonical in node_alias_map.items():
            add(alias, canonical, "explicit_alias_map")
            add(canonical, canonical, "canonical_node_master")
    if canonical_node_name:
        add(canonical_node_name, canonical_node_name, "canonical_node_master")

    segments = _candidate_segments(raw)
    ranked: list[tuple[float, str, str, str]] = []
    for alias, canonical, source in aliases:
        for segment in segments:
            compact_alias = re.sub(r"[^a-z0-9]+", "", alias.casefold())
            compact_segment = re.sub(r"[^a-z0-9]+", "", segment.casefold())
            if (alias.casefold() == segment.casefold() or
                    (compact_alias and compact_segment == compact_alias)):
                score = 1.0
                method = "exact_normalized_alias"
            else:
                score = _similarity(alias, segment)
                method = "fuzzy_alias_match"
                # Exact core-name token coverage after abbreviation expansion
                # is a very strong alias hit even if a generic type is omitted.
                if score >= 0.96:
                    method = "normalized_alias_match"
            if score >= threshold:
                ranked.append((score, canonical, alias, f"{method}:{source}"))

    if ranked:
        ranked.sort(key=lambda row: (row[0], len(row[1]), len(row[2])), reverse=True)
        best = ranked[0]
        competing = [row for row in ranked[1:]
                     if row[1].casefold() != best[1].casefold() and row[0] >= best[0] - 0.025]
        if competing:
            return {
                "identified": False, "confidence": round(min(best[0], 0.84), 3),
                "threshold": threshold, "node_name": None, "matched_alias": None,
                "method": "ambiguous_alias_match", "ambiguous": True,
                "candidates": list(dict.fromkeys([best[1]] + [row[1] for row in competing]))[:5],
                "source_field": "video_title",
                "reason": "Lebih dari satu nama simpul mempunyai skor yang hampir sama; sistem tidak memilih nama secara spekulatif.",
            }
        return {
            "identified": True, "confidence": round(best[0], 3), "threshold": threshold,
            "node_name": best[1], "matched_alias": best[2], "method": best[3],
            "ambiguous": False, "source_field": "video_title",
            "reason": f"Nama simpul cocok dengan alias terdaftar (skor {best[0] * 100:.1f}%).",
        }

    # No configured alias hit. Still parse a concrete facility named in the
    # title so normalization/UI can display the actual place (rather than an
    # UPT or source label). Source membership is decided separately by
    # _youtube_node_match_accepted: when a source master exists, this explicit
    # fallback has no matched_alias and therefore cannot trigger its download.
    for segment in segments:
        if not _has_transport_marker(segment):
            continue
        core = _core_tokens(segment)
        if not core or all(token in _AGENCY_ONLY_WORDS for token in core):
            continue
        # A concrete facility marker plus at least one identifying name/number is
        # sufficient for a provisional strong match. The marker is explicit title
        # evidence; no uploader/source label is consulted.
        confidence = 0.90 if len(core) >= 1 else 0.0
        return {
            "identified": confidence >= threshold, "confidence": confidence,
            "threshold": threshold, "node_name": segment, "matched_alias": None,
            "method": "explicit_transport_name_in_title", "ambiguous": False,
            "source_field": "video_title",
            "reason": "Nama fasilitas transportasi ditemukan langsung pada judul video; belum dipetakan ke master alias.",
        }

    return {
        "identified": False, "confidence": 0.0, "threshold": threshold,
        "node_name": None, "matched_alias": None, "method": "no_reliable_node_name",
        "ambiguous": False, "source_field": "video_title",
        "reason": "Nama simpul belum dapat diidentifikasi dari judul video; nama channel/UPT tidak digunakan sebagai pengganti.",
    }


__all__ = ["IDENTITY_THRESHOLD", "normalize_transport_node_name", "identify_node_in_title",
           "is_organization_label", "has_transport_facility_marker"]
