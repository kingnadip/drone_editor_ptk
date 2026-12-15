from __future__ import annotations

from datetime import date


def test_daily_period_accepts_historical_years_without_release_year_shortcut():
    from app.services.daily_monitoring import _period

    start, end = _period(2021, 7, 14)
    assert start == date(2021, 7, 14)
    assert end == date(2021, 7, 14)


def test_available_event_dates_merge_local_and_postgres_without_making_postgres_mandatory(monkeypatch):
    from app.services import daily_monitoring, strategy_postgres

    def fake_query(sql, args=()):
        assert 'source_videos' in sql and 'location_groups' in sql
        return [{'event_day': '2023-08-17'}, {'event_day': '2025-12-25'}]

    monkeypatch.setattr(daily_monitoring.db, 'query', fake_query)
    monkeypatch.setattr(strategy_postgres, 'cached_event_dates', lambda limit=5000: ['2026-12-01', '2026-12-07'])
    monkeypatch.setattr(daily_monitoring, 'config', lambda: {'timezone': 'Asia/Jakarta'})

    values = daily_monitoring._available_event_dates(limit=5000)
    assert '2023-08-17' in values
    assert '2025-12-25' in values
    assert '2026-12-01' in values
    assert '2026-12-07' in values
    assert values == sorted(set(values), reverse=True)


def test_daily_calendar_period_enforces_server_side_2000_to_2050_bounds():
    import pytest
    from app.services.daily_monitoring import _period

    assert _period(2000, 1, 1) == (date(2000, 1, 1), date(2000, 1, 1))
    assert _period(2050, 12, 31) == (date(2050, 12, 31), date(2050, 12, 31))
    for year in (1999, 2051):
        with pytest.raises(ValueError, match='2000–2050'):
            _period(year, 1, 1)


def test_master_nodes_are_loaded_from_local_manifest_without_postgres():
    from app.services import monitoring_dashboard as dashboard

    nodes = dashboard._master_nodes_from_disk()
    assert len(nodes) == 92
    assert len({name.casefold() for name in nodes}) == 92
    assert 'Pel. Gilimanuk' in nodes


def test_calendar_bounds_are_enforced_even_when_no_local_or_postgres_rows_exist():
    import pytest
    from app.services.daily_monitoring import _period

    for year in (2000, 2021, 2026, 2030, 2050):
        start, end = _period(year, 1, 1)
        assert start.year == year and start.month == 1 and start.day == 1
        assert end == start
    for year in (1999, 2051):
        with pytest.raises(ValueError):
            _period(year, 1, 1)


def test_local_master_inventory_is_the_source_of_truth_for_all_92_nodes():
    from app.services import monitoring_dashboard as dashboard

    cfg = dashboard.config()
    assert len(cfg['master_nodes']) == 92
    assert len(cfg['nodes']) >= 92
    assert 'Pel. Gilimanuk' in cfg['master_nodes']


def test_calendar_sql_bounds_cover_year_0001_and_9999_without_overflow():
    from app.services.daily_monitoring import _iso_shift

    assert _iso_shift(date.min, -1) == '0000-12-31'
    assert _iso_shift(date.max, 1) == '10000-01-01'
    assert _iso_shift(date.max, 2) == '10000-01-02'
