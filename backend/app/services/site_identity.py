"""Canonical transport-site identity and compound-site grouping.

This module contains naming/ownership rules only. It performs no GIS, OSM,
coordinate lookup, network request, or spatial measurement.
"""
from __future__ import annotations
import re
from .node_naming import normalize_transport_node_name

# Explicit operator-configured monitoring identity. The generic title parser must
# continue rejecting institutional publisher labels; this single master-list entry
# is retained as a monitoring endpoint because the operator included it explicitly.
_REGISTRY_MONITORING_IDENTITIES = {
    "bptd kelas ii nusa tenggara barat": "bptd kelas ii nusa tenggara barat",
    "unit penyelenggara pelabuhan kelas ii nabire": "unit penyelenggara pelabuhan kelas ii nabire",
}

_ALIASES = {
    "pelabuhan gilimanuk bali": "pelabuhan gilimanuk",
    "pelabuhan penyeberangan gilimanuk": "pelabuhan gilimanuk",
    "pelabuhan bakauheni lampung": "pelabuhan bakauheni",
    "pelabuhan penyeberangan bakauheni": "pelabuhan bakauheni",
    "pelabuhan ketapang banyuwangi": "pelabuhan ketapang",
    "pelabuhan ketapang jawa timur": "pelabuhan ketapang",
    "pelabuhan penyeberangan ketapang": "pelabuhan ketapang",
    "pelabuhan tanjung wangi": "pelabuhan tanjungwangi",
    "pelabuhan tanjungwangi banyuwangi": "pelabuhan tanjungwangi",
    "pelabuhan merak banten": "pelabuhan merak",
    "pelabuhan merak cilegon": "pelabuhan merak",
    "pelabuhan penyeberangan merak": "pelabuhan merak",
    "pelabuhan indah kiat cilegon": "pelabuhan indah kiat",
    "pelabuhan wika beton lampung": "pelabuhan wika beton",
    "pelabuhan sumur makmur abadi": "pelabuhan sma",
    "pelabuhan bbj bojongnegara": "pelabuhan bbj bojonegara",
    "gerbang tol cikatama": "gt cikatama",
    "rest area km 57 tol jakarta cikampek": "rest area km 57",
}


def key(name) -> str:
    raw = " ".join(re.findall(r"[a-z0-9]+", str(name or "").casefold()))
    if raw in _REGISTRY_MONITORING_IDENTITIES:
        return _REGISTRY_MONITORING_IDENTITIES[raw]
    if raw.startswith("buffer zone "):
        return raw
    normalized = " ".join(re.findall(r"[a-z0-9]+", normalize_transport_node_name(name or "").casefold()))
    return _ALIASES.get(normalized, normalized)


_GROUPS = {
    key("Pel. Merak, Pel. Indah Kiat, Cikuasa Atas"): ("Pel. Merak", "Pel. Indah Kiat", "Cikuasa Atas"),
    key("Pel. Wika Beton & Pel. SMA"): ("Pel. Wika Beton", "Pel. SMA"),
    key("Pel. WIKA Beton dan PT. SMA"): ("Pel. Wika Beton", "Pel. SMA"),
}


def points(name):
    normalized = key(name)
    return list(_GROUPS.get(normalized, (name,))) if name and normalized else []


def compound_group(name):
    """Return the complete owner group for a compound project or one of its sites."""
    normalized = key(name)
    if not normalized:
        return ()
    for group_key, members in _GROUPS.items():
        member_keys = {key(member) for member in members}
        if normalized == group_key or normalized in member_keys:
            return members
    return ()
