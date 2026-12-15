"""Persistent bounded store for reusable per-frame visual evidence stages."""
from __future__ import annotations
import json, os, sqlite3, time
from pathlib import Path
from threading import RLock
from typing import Any

class VisualEvidenceStore:
    def __init__(self, db_path: str | Path | None = None, *, max_rows: int = 500_000,
                 max_bytes: int | None = None, ttl_seconds: int = 30*86400,
                 maintenance_interval_seconds: float = 60.0,
                 maintenance_write_interval: int = 128):
        self._path = Path(db_path).expanduser() if db_path else None
        try:
            configured_mb = int(os.getenv("DVP_VISUAL_EVIDENCE_MAX_MB", "256") or 256)
        except (TypeError, ValueError):
            configured_mb = 256
        self.max_rows=max(1000,int(max_rows))
        self.max_bytes=max(16*1024*1024, int(max_bytes if max_bytes is not None else configured_mb*1024*1024))
        self.ttl_seconds=max(3600,int(ttl_seconds)); self._lock=RLock(); self._ready=set()
        self._maintenance_interval_seconds=max(5.0,float(maintenance_interval_seconds))
        self._maintenance_write_interval=max(1,int(maintenance_write_interval))
        self._writes_since_maintenance=0; self._last_maintenance_at=-1e12
        self._maintenance_runs=0; self._last_maintenance_seconds=0.0
    @property
    def path(self):
        if self._path is not None: return self._path
        override=os.getenv('DVP_VISUAL_EVIDENCE_DB')
        if override: return Path(override).expanduser()
        from ...core.config import paths
        return paths.data/'intelligence'/'shared_ai'/'visual_evidence.sqlite3'
    def _connect(self):
        p=self.path; p.parent.mkdir(parents=True,exist_ok=True); c=sqlite3.connect(str(p),timeout=20)
        c.execute('PRAGMA busy_timeout=20000'); key=str(p.resolve())
        with self._lock:
            if key not in self._ready:
                c.execute('PRAGMA journal_mode=WAL'); c.execute('PRAGMA synchronous=NORMAL')
                c.execute('CREATE TABLE IF NOT EXISTS visual_evidence (evidence_key TEXT PRIMARY KEY, source_key TEXT NOT NULL, stage TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL, accessed REAL NOT NULL)')
                c.execute('CREATE INDEX IF NOT EXISTS idx_visual_evidence_source_stage ON visual_evidence(source_key,stage)')
                c.execute('CREATE INDEX IF NOT EXISTS idx_visual_evidence_created ON visual_evidence(created)')
                c.execute('CREATE INDEX IF NOT EXISTS idx_visual_evidence_lru ON visual_evidence(accessed)')
                c.commit(); self._ready.add(key)
        return c
    def get(self,key:str):
        now=time.time(); c=self._connect()
        try:
            row=c.execute('SELECT payload FROM visual_evidence WHERE evidence_key=? AND created>=?',(str(key),now-self.ttl_seconds)).fetchone()
            if not row:return None
            c.execute('UPDATE visual_evidence SET accessed=? WHERE evidence_key=?',(now,str(key))); c.commit()
            try:return json.loads(row[0])
            except (ValueError,TypeError):return None
        finally:c.close()
    def _maintenance_due(self):
        now=time.monotonic()
        with self._lock:
            self._writes_since_maintenance+=1
            due=(self._writes_since_maintenance>=self._maintenance_write_interval
                 or now-self._last_maintenance_at>=self._maintenance_interval_seconds)
            if due:
                self._writes_since_maintenance=0; self._last_maintenance_at=now
            return due
    def _prune(self,c,now):
        started=time.perf_counter()
        c.execute('DELETE FROM visual_evidence WHERE created<?',(now-self.ttl_seconds,))
        n,total_bytes=c.execute('SELECT COUNT(*),COALESCE(SUM(length(payload)),0) FROM visual_evidence').fetchone()
        if n>self.max_rows or total_bytes>self.max_bytes:
            rows=c.execute('SELECT evidence_key,length(payload) FROM visual_evidence ORDER BY accessed ASC').fetchall()
            for evidence_key,payload_bytes in rows:
                if n<=self.max_rows and total_bytes<=self.max_bytes: break
                c.execute('DELETE FROM visual_evidence WHERE evidence_key=?',(evidence_key,))
                n-=1; total_bytes-=int(payload_bytes or 0)
        c.commit()
        with self._lock:
            self._maintenance_runs+=1
            self._last_maintenance_seconds=round(time.perf_counter()-started,6)
    def put(self,key:str,source_key:str,stage:str,payload:Any):
        encoded=json.dumps(payload,separators=(',',':'),ensure_ascii=False,allow_nan=False); now=time.time(); c=self._connect()
        try:
            c.execute('INSERT INTO visual_evidence VALUES(?,?,?,?,?,?) ON CONFLICT(evidence_key) DO UPDATE SET payload=excluded.payload,created=excluded.created,accessed=excluded.accessed',(str(key),str(source_key),str(stage),encoded,now,now))
            if self._maintenance_due(): self._prune(c,now)
            else: c.commit()
        finally:c.close()
    def stats(self):
        c=self._connect()
        try:
            n, size = c.execute('SELECT COUNT(*),COALESCE(SUM(length(payload)),0) FROM visual_evidence').fetchone()
            with self._lock:
                maintenance={'maintenance_runs':self._maintenance_runs,'writes_since_maintenance':self._writes_since_maintenance,'last_maintenance_seconds':self._last_maintenance_seconds}
            return {'records':int(n),'max_records':self.max_rows,'persistent_bytes':int(size),'max_bytes':self.max_bytes,**maintenance}
        finally:c.close()

_STORE=VisualEvidenceStore()
def get_visual_evidence_store():return _STORE
