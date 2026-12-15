"""Resolve editorial metadata without guessing year, location or statistics."""
import re
from datetime import date, time
from pathlib import Path
from .site_identity import key
from .node_naming import normalize_transport_node_name

_PATTERN=re.compile(r"^(?:Clipped_)?(\d{2})\.(\d{2})_(\d{2})\.(\d{2})_([^_]+)_([^_]+?)(?:_\d{1,4})?$",re.I)


def resolve(row, aliases):
    raw=str(row.get('location_name') or '').strip()
    cleaned=re.sub(r'[ _-]+menunggu[ _-]*analisis[ _-]*ai$', '',raw,flags=re.I)
    node=aliases.get(key(cleaned))
    d=row.get('event_date'); t=row.get('event_time'); traffic=row.get('traffic_condition')
    try:
        from .metadata_normalization import normalize_traffic_condition, resolve_traffic_from_database
        traffic=normalize_traffic_condition(traffic)
        # Strategi PostgreSQL is authoritative over legacy filename/local labels
        # when an exact node/date/time record is available in the SQLite cache.
        strategy_traffic=resolve_traffic_from_database(node or cleaned,d,t)
        if strategy_traffic:traffic=strategy_traffic
    except Exception:
        traffic=traffic or 'Tidak Teridentifikasi'
    filename=Path(str(row.get('filename') or row.get('path') or '')).stem
    m=_PATTERN.fullmatch(filename)
    if not m:return node,d,t,traffic,'database'
    dd,mm,hh,mi,loc,condition=m.groups()
    loc=aliases.get(key(normalize_transport_node_name(loc)))
    # Filename omits year; no inference from upload or current year.
    try:
        day=date.fromisoformat(str(d));clock=time(int(hh),int(mi))
        if (day.day,day.month)!=(int(dd),int(mm)):return node,d,t,traffic,'filename_conflict'
        if t and time.fromisoformat(str(t).replace('.',':')).strftime('%H:%M')!=clock.strftime('%H:%M'):
            return node,d,t,traffic,'filename_conflict'
    except (ValueError,TypeError):return node,d,t,traffic,'filename_unverified'
    if node and loc and node!=loc:return node,d,t,traffic,'filename_conflict'
    try:
        from .metadata_normalization import normalize_traffic_condition, resolve_traffic_from_database
        condition=normalize_traffic_condition(condition)
        strategy_traffic=resolve_traffic_from_database(node or loc or cleaned,d,t or clock.strftime('%H:%M'))
        if strategy_traffic:traffic=strategy_traffic
    except Exception:
        condition=condition or 'Tidak Teridentifikasi'
    return node or loc,d,t or clock.strftime('%H:%M'),(traffic if traffic!='Tidak Teridentifikasi' else condition),'canonical_filename' if loc else 'database'
