"""Event-driven invalidation for Daily Monitoring projections.

Ingestion workers call this only after durable source metadata has been committed.
It never starts AI inference; it merely marks the relevant date projections dirty.
"""
from __future__ import annotations
from datetime import date, datetime
from zoneinfo import ZoneInfo


def notify_monitoring_change(days=None, *, node=None, source=None):
    values=[]
    if isinstance(days,(str,date,datetime)):
        days=[days]
    for value in days or []:
        try:
            if isinstance(value,datetime):
                parsed=value.date()
            elif isinstance(value,date):
                parsed=value
            else:
                parsed=date.fromisoformat(str(value)[:10])
            if 2000 <= parsed.year <= 2050:
                values.append(parsed.isoformat())
        except (TypeError,ValueError,OverflowError):
            continue
    if not values:
        values=[datetime.now(ZoneInfo('Asia/Jakarta')).date().isoformat()]
    unique=sorted(set(values))
    results=[]
    try:
        from . import daily_monitoring
        from . import monitoring_ui_snapshot
        for day in unique:
            daily_monitoring.invalidate_snapshot(day,node=node,source=source)
            monitoring_ui_snapshot.invalidate(day,source=source)
            results.append(day)
    except Exception:
        # The durable ingest must never fail because an optional UI projection
        # cache could not be invalidated; next bounded poll will still reconcile it.
        return {'invalidated':False,'dates':unique,'source':source}
    return {'invalidated':True,'dates':results,'source':source}
