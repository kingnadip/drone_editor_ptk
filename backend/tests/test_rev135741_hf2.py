"""HF2 regression checks; Windows scheduler execution is not simulated."""
import importlib.util
import sqlite3
from pathlib import Path
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('dvp_migration', ROOT/'scripts/ops/prepare_persistent_data.py')
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def test_snapshot_captures_committed_wal(tmp_path):
    source = tmp_path/'source.db'
    dest = tmp_path/'target.db'
    conn = sqlite3.connect(source)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE projects(id INTEGER)')
        conn.execute('INSERT INTO projects VALUES (1)')
        conn.commit()
        migration._copy_snapshot(source, dest)
        with sqlite3.connect(dest) as copied:
            assert copied.execute('SELECT id FROM projects').fetchall() == [(1,)]
        assert Path(str(source)+'-wal').exists()
    finally:
        conn.close()


def test_populated_database_never_replaced_by_larger_legacy(tmp_path):
    target = tmp_path/'target'; relative = Path('database/ai_drone_trimmer.db')
    dest = target/relative; dest.parent.mkdir(parents=True)
    source = tmp_path/'legacy.db'
    for p, ids in ((dest, [99]), (source, [1, 2, 3])):
        with sqlite3.connect(p) as c:
            c.execute('CREATE TABLE projects(id INTEGER)')
            c.executemany('INSERT INTO projects VALUES (?)', [(i,) for i in ids])
    assert migration._merge_or_copy_file(target, source, relative, 'legacy', 'test') == 'conflict-archived'
    with sqlite3.connect(dest) as c:
        assert c.execute('SELECT id FROM projects').fetchall() == [(99,)]
    assert (target/'_migration_conflicts/legacy_test'/relative).exists()


def test_unreadable_database_not_treated_as_empty(tmp_path):
    dest = tmp_path/'bad.db'; dest.write_bytes(b'broken')
    source = tmp_path/'legacy.db'
    with sqlite3.connect(source) as c:
        c.execute('CREATE TABLE projects(id INTEGER)'); c.execute('INSERT INTO projects VALUES (1)')
    assert migration._sqlite_user_rows(dest) is None
    assert not migration._can_restore_database(dest, source)


def test_projection_does_not_block_and_singleflight(monkeypatch):
    from app.services import monitoring_ui_snapshot as m
    release = threading.Event(); started = threading.Event(); calls = []
    def dashboard(day):
        calls.append(day); started.set(); release.wait(3)
        return {'date': day, 'rows': [{'id': 1}]}
    monkeypatch.setattr(m, 'dashboard', dashboard)
    monkeypatch.setattr(m, '_CACHE', m.OrderedDict())
    monkeypatch.setattr(m, '_FAILURES', {})
    monkeypatch.setattr(m, '_INFLIGHT', set())
    try:
        assert m.snapshot('2026-12-10')['snapshot_status'] == 'warming'
        assert started.wait(1)
        for _ in range(10):
            assert m.snapshot('2026-12-10')['snapshot_status'] == 'warming'
        assert calls == ['2026-12-10']
    finally:
        release.set()
    until = time.monotonic()+3
    while '2026-12-10' in m._INFLIGHT and time.monotonic()<until:
        time.sleep(.01)
    assert m.snapshot('2026-12-10')['rows'] == [{'id': 1}]


def test_windows_contracts():
    install = (ROOT/'scripts/ops/install_24_7.ps1').read_text(encoding='utf-8-sig')
    assert '<LogonType>ServiceAccount</LogonType>' not in install
    assert '<LogonType>Password</LogonType>' not in install
    assert '<LogonType>InteractiveToken</LogonType>' in install
    assert "<LogonType>InteractiveToken</LogonType>" in install
    assert 'stop_24_7.ps1' in (ROOT/'stop.bat').read_text()
