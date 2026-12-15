"""Durable SQLite history/queue for Video Compiler renders.

The queue stores a small replay specification, never a serialized FFmpeg command or
an absolute media path snapshot. A queued/running render can therefore be rebuilt
from the saved Compiler project after a process restart.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from ..core.config import paths


def connection():
    p = paths.data / 'database' / 'compiler_render_jobs.sqlite3'
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    c.execute('PRAGMA synchronous=FULL')
    c.execute('''CREATE TABLE IF NOT EXISTS render_jobs(
        id TEXT PRIMARY KEY, project_id TEXT, payload TEXT, updated REAL,
        spec TEXT NOT NULL DEFAULT '{}'
    )''')
    columns = {r['name'] for r in c.execute('PRAGMA table_info(render_jobs)')}
    if 'spec' not in columns:
        c.execute("ALTER TABLE render_jobs ADD COLUMN spec TEXT NOT NULL DEFAULT '{}'")
    c.execute('CREATE INDEX IF NOT EXISTS ix_render_jobs_project_updated ON render_jobs(project_id,updated DESC)')
    c.commit()
    return c


def save(job):
    public = {k: v for k, v in job.items() if not k.startswith('_')}
    spec = job.get('_spec') or {}
    with closing(connection()) as c, c:
        c.execute('''INSERT INTO render_jobs(id,project_id,payload,updated,spec)
            VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            project_id=excluded.project_id,payload=excluded.payload,
            updated=excluded.updated,spec=excluded.spec''',
            (job['id'], job['project_id'], json.dumps(public, ensure_ascii=False),
             time.time(), json.dumps(spec, ensure_ascii=False)))


def _decode(row):
    item = json.loads(row['payload'])
    try:
        item['_spec'] = json.loads(row['spec'] or '{}')
    except (TypeError, ValueError):
        item['_spec'] = {}
    return item


def rows(pid=None):
    sql = 'SELECT payload,spec FROM render_jobs'
    args = ()
    if pid:
        sql += ' WHERE project_id=?'
        args = (pid,)
    sql += ' ORDER BY updated DESC'
    with closing(connection()) as c:
        data = c.execute(sql, args).fetchall()
    out = []
    for row in data:
        item = _decode(row)
        item.pop('_spec', None)
        if item.get('status') in ('queued', 'running'):
            item.update(status='interrupted',
                        message='Proses sebelumnya terhenti. Antrean akan dipulihkan dari proyek tersimpan.',
                        eta_seconds=None)
        out.append(item)
    return out


def recoverable():
    """Return jobs whose execution can safely be rebuilt from their project."""
    with closing(connection()) as c:
        data = c.execute("SELECT payload,spec FROM render_jobs WHERE json_extract(payload,'$.status') IN ('queued','running','interrupted') ORDER BY updated ASC").fetchall()
    result = []
    for row in data:
        item = _decode(row)
        # Rev135.9 jobs predate the replay spec. Their saved project already
        # contains the canonical export defaults, so an empty override is safe.
        if not item.get('_spec'):
            item['_spec'] = {'export': {}, 'replayable': True}
        if item.get('_spec', {}).get('replayable') is True:
            result.append(item)
    return result


def get(job_id):
    with closing(connection()) as c:
        row = c.execute('SELECT payload,spec FROM render_jobs WHERE id=?', (job_id,)).fetchone()
    return _decode(row) if row else None


def update_output_path(job_id, output_path):
    """Relink a verified render record to its canonical managed artifact."""
    with closing(connection()) as c, c:
        row=c.execute('SELECT payload FROM render_jobs WHERE id=?',(job_id,)).fetchone()
        if not row:return False
        item=json.loads(row['payload']);item['output_path']=str(output_path)
        item['output_file']=str(output_path)
        c.execute('UPDATE render_jobs SET payload=?,updated=? WHERE id=?',
                  (json.dumps(item,ensure_ascii=False),time.time(),job_id))
    return True


def mark_superseded(job_id, replacement=None):
    """Retire a replaced hourly segment without leaving a broken download link."""
    if not job_id:return False
    with closing(connection()) as c, c:
        row=c.execute('SELECT payload FROM render_jobs WHERE id=?',(job_id,)).fetchone()
        if not row:return False
        item=json.loads(row['payload']);item['status']='superseded';item['output_path']=None;item['output_file']=None
        item['message']='Segmen jam digantikan setelah master baru lolos QA. Gunakan segmen/master aktif pada produksi per jam.'
        if replacement:item['replacement_path']=str(replacement)
        c.execute('UPDATE render_jobs SET payload=?,updated=? WHERE id=?',
                  (json.dumps(item,ensure_ascii=False),time.time(),job_id))
    return True
