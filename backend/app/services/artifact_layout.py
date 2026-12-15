"""Shared node/day folder policy for Trimmer and Compiler artifacts.

New outputs use ``<root>/<Nama Simpul>/<DD-MM-YYYY>/``. Existing folders and
artifacts are deliberately left in place for backward compatibility.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .hourly_slot import day_folder


def _safe_component(value: Any, fallback: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    try:
        from ..downloader import naming
        cleaned = naming.clean_component(raw)
        cleaned = naming.sanitize_filename(cleaned)
    except Exception:
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", raw)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
    return cleaned[:90].rstrip(" .") or fallback


def canonical_node_folder(value: Any) -> str:
    try:
        from .node_naming import normalize_transport_node_name
        from .site_identity import key as site_key
        normalized = normalize_transport_node_name(value)
        if normalized:
            # Use the already persisted operator master/alias map so historical
            # variants such as "Gerbang Tol Cikatama I" do not create a second
            # output directory beside their canonical node.
            try:
                from .monitoring_dashboard import config as node_config, lookup
                _, canonical_lookup = lookup(node_config())
                normalized = canonical_lookup.get(site_key(normalized), normalized)
                normalized = normalize_transport_node_name(normalized) or normalized
            except Exception:
                pass
    except Exception:
        normalized = ""
    # When the ontology intentionally cannot classify a project-specific label,
    # preserve its operator-provided name as a separate folder. Only a truly blank
    # identity falls back to the unknown bucket; this avoids merging valid projects
    # such as specialised port areas into one generic directory.
    return _safe_component(normalized or value, "SimpulBelumTeridentifikasi")


def node_day_dir(root: str | Path, node_name: Any, event_date: Any) -> Path:
    target = Path(root) / canonical_node_folder(node_name) / day_folder(event_date)
    target.mkdir(parents=True, exist_ok=True)
    return target
