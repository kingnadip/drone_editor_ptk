"""Canonical calendar bounds shared by API routes and snapshot services.

The monitoring calendar intentionally supports 2000-2050. Enforce the same
range on the server so direct API requests cannot bypass the frontend picker.
"""
from __future__ import annotations
from datetime import date, datetime

MIN_YEAR = 2000
MAX_YEAR = 2050
MIN_DATE = date(MIN_YEAR, 1, 1)
MAX_DATE = date(MAX_YEAR, 12, 31)


def validate_calendar_date(value, *, label: str = "Tanggal") -> date:
    if isinstance(value, datetime):
        parsed = value.date()
    elif isinstance(value, date):
        parsed = value
    else:
        try:
            parsed = date.fromisoformat(str(value).strip()[:10])
        except (TypeError, ValueError):
            raise ValueError(f"{label} harus berupa tanggal ISO yang valid (YYYY-MM-DD).") from None
    if parsed < MIN_DATE or parsed > MAX_DATE:
        raise ValueError(f"{label} harus berada pada rentang 01-01-2000 sampai 31-12-2050.")
    return parsed


def validate_calendar_year(value) -> int:
    try:
        year = int(value)
    except (TypeError, ValueError):
        raise ValueError("Tahun kalender harus berupa bilangan bulat 2000–2050.") from None
    if not MIN_YEAR <= year <= MAX_YEAR:
        raise ValueError("Tahun kalender harus berada pada rentang 2000–2050.")
    return year
