"""SQLite-backed editorial governance: immutable templates, alternates, nested edits,
revision requests and protected masters. PostgreSQL is not used by this subsystem.
"""
from __future__ import annotations
import hashlib, json, sqlite3, time, uuid
from contextlib import contextmanager
from pathlib import Path
from ..core.config import paths

def _now(): return time.time()
def _json(value): return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
def _digest(value): return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()

@contextmanager
def _db():
    paths.database_dir.mkdir(parents=True, exist_ok=True)
    con=sqlite3.connect(str(paths.database), timeout=30, isolation_level=None)
    con.row_factory=sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=FULL")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS editorial_template_versions(
          id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL,
          payload_json TEXT NOT NULL, sha256 TEXT NOT NULL, parent_sha256 TEXT,
          status TEXT NOT NULL DEFAULT 'draft', created_at REAL NOT NULL,
          UNIQUE(name,version));
        CREATE TABLE IF NOT EXISTS editorial_template_rollouts(
          id TEXT PRIMARY KEY, template_id TEXT NOT NULL, project_id TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL,
          applied_at REAL, result_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS editorial_alternates(
          id TEXT PRIMARY KEY, source_project_id TEXT NOT NULL, alternate_project_id TEXT NOT NULL,
          name TEXT NOT NULL, created_at REAL NOT NULL, source_sha256 TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS editorial_nested_sequences(
          id TEXT PRIMARY KEY, parent_project_id TEXT NOT NULL, child_project_id TEXT NOT NULL,
          start_seconds REAL NOT NULL, inserted_clip_ids_json TEXT NOT NULL,
          created_at REAL NOT NULL, child_sha256 TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS editorial_revision_requests(
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL, request TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'open', requested_by TEXT NOT NULL DEFAULT 'operator',
          created_at REAL NOT NULL, updated_at REAL NOT NULL, resolution TEXT);
        CREATE TABLE IF NOT EXISTS editorial_master_approvals(
          project_id TEXT PRIMARY KEY, project_sha256 TEXT NOT NULL, approved_by TEXT NOT NULL,
          approved_at REAL NOT NULL, note TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS editorial_adjustment_layers(
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
          start_seconds REAL NOT NULL, duration REAL NOT NULL, payload_json TEXT NOT NULL,
          created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS editorial_cluster_events(
          id TEXT PRIMARY KEY, pc_id TEXT NOT NULL, event_type TEXT NOT NULL,
          event_json TEXT NOT NULL, created_at REAL NOT NULL);
        """)
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()

def project_digest(project:dict)->str: return _digest(project)

def assert_editable(project_id:str):
    with _db() as c:
        row=c.execute("SELECT project_sha256 FROM editorial_master_approvals WHERE project_id=?",(project_id,)).fetchone()
        if row: raise ValueError("Protected Master terkunci. Buat Alternate Edit atau cabut approval secara eksplisit sebelum mengubah proyek.")

def approve_master(project:dict, approved_by:str, note:str=""):
    digest=project_digest(project)
    with _db() as c:
        c.execute("""INSERT INTO editorial_master_approvals(project_id,project_sha256,approved_by,approved_at,note)
        VALUES(?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET project_sha256=excluded.project_sha256,
        approved_by=excluded.approved_by,approved_at=excluded.approved_at,note=excluded.note""",
        (project["id"],digest,(approved_by or "operator")[:120],_now(),(note or "")[:1000]))
    return {"project_id":project["id"],"sha256":digest,"protected":True}

def unprotect_master(project_id:str, reason:str):
    if not reason.strip(): raise ValueError("Alasan pencabutan approval wajib diisi.")
    with _db() as c:
        row=c.execute("SELECT * FROM editorial_master_approvals WHERE project_id=?",(project_id,)).fetchone()
        if not row: return {"project_id":project_id,"protected":False}
        c.execute("DELETE FROM editorial_master_approvals WHERE project_id=?",(project_id,))
    return {"project_id":project_id,"protected":False,"previous_sha256":row["project_sha256"],"reason":reason[:1000]}

def master_status(project:dict):
    with _db() as c: row=c.execute("SELECT * FROM editorial_master_approvals WHERE project_id=?",(project["id"],)).fetchone()
    if not row:return {"protected":False,"current_sha256":project_digest(project)}
    current=project_digest(project)
    return {"protected":True,"approved_sha256":row["project_sha256"],"current_sha256":current,
            "integrity_ok":current==row["project_sha256"],"approved_by":row["approved_by"],"approved_at":row["approved_at"],"note":row["note"]}

def create_template(name:str,payload:dict):
    name=(name or "").strip()[:100]
    if not name or not isinstance(payload,dict): raise ValueError("Nama dan payload template wajib.")
    digest=_digest(payload);ident=uuid.uuid4().hex;now=_now()
    with _db() as c:
        row=c.execute("SELECT version,sha256 FROM editorial_template_versions WHERE name=? ORDER BY version DESC LIMIT 1",(name,)).fetchone()
        version=(int(row["version"])+1) if row else 1
        parent=row["sha256"] if row else None
        c.execute("INSERT INTO editorial_template_versions VALUES(?,?,?,?,?,?,?,?)",
                  (ident,name,version,_json(payload),digest,parent,"published",now))
    return {"id":ident,"name":name,"version":version,"sha256":digest,"parent_sha256":parent,"status":"published","created_at":now}

def list_templates():
    with _db() as c:
        rows=c.execute("""SELECT t.* FROM editorial_template_versions t
        JOIN (SELECT name,MAX(version) version FROM editorial_template_versions GROUP BY name) x
        ON x.name=t.name AND x.version=t.version ORDER BY t.name""").fetchall()
    return [dict(r) | {"payload":json.loads(r["payload_json"])} for r in rows]

def get_template(ident:str):
    with _db() as c: row=c.execute("SELECT * FROM editorial_template_versions WHERE id=?",(ident,)).fetchone()
    if not row: raise ValueError("Versi template tidak ditemukan.")
    return dict(row) | {"payload":json.loads(row["payload_json"])}

def queue_template_rollout(template_id:str, project_ids:list[str]):
    t=get_template(template_id)
    if not project_ids or len(project_ids)>500: raise ValueError("Pilih 1–500 proyek untuk rollout.")
    created=[]
    with _db() as c:
        for pid in dict.fromkeys(str(x) for x in project_ids):
            ident=uuid.uuid4().hex
            c.execute("INSERT INTO editorial_template_rollouts(id,template_id,project_id,state,created_at) VALUES(?,?,?,'pending',?)",
                      (ident,template_id,pid,_now()))
            created.append({"id":ident,"template_id":template_id,"project_id":pid,"state":"pending"})
    return {"template":t["name"],"version":t["version"],"rollouts":created}

def create_alternate(source_project:dict, alternate_project:dict, name:str):
    ident=uuid.uuid4().hex
    with _db() as c:
        c.execute("INSERT INTO editorial_alternates VALUES(?,?,?,?,?,?)",
                  (ident,source_project["id"],alternate_project["id"],name[:120],_now(),project_digest(source_project)))
    return {"id":ident,"source_project_id":source_project["id"],"alternate_project_id":alternate_project["id"],"name":name}

def list_alternates(project_id:str):
    with _db() as c: rows=c.execute("SELECT * FROM editorial_alternates WHERE source_project_id=? ORDER BY created_at DESC",(project_id,)).fetchall()
    return [dict(r) for r in rows]

def add_revision_request(project_id:str, request:str, requested_by:str="operator"):
    request=(request or "").strip()
    if not request: raise ValueError("Instruksi revisi tidak boleh kosong.")
    ident=uuid.uuid4().hex;now=_now()
    with _db() as c:
        c.execute("INSERT INTO editorial_revision_requests(id,project_id,request,status,requested_by,created_at,updated_at) VALUES(?,?,?,'open',?,?,?)",
                  (ident,project_id,request[:5000],(requested_by or "operator")[:120],now,now))
    return {"id":ident,"project_id":project_id,"request":request,"status":"open","created_at":now}

def list_revision_requests(project_id:str):
    with _db() as c: rows=c.execute("SELECT * FROM editorial_revision_requests WHERE project_id=? ORDER BY created_at DESC",(project_id,)).fetchall()
    return [dict(r) for r in rows]

def update_revision_request(ident:str,status:str,resolution:str=""):
    if status not in ("open","in_progress","resolved","rejected"): raise ValueError("Status revisi tidak valid.")
    with _db() as c:
        cur=c.execute("UPDATE editorial_revision_requests SET status=?,resolution=?,updated_at=? WHERE id=?",
                      (status,(resolution or "")[:5000],_now(),ident))
        if not cur.rowcount: raise ValueError("Permintaan revisi tidak ditemukan.")
        row=c.execute("SELECT * FROM editorial_revision_requests WHERE id=?",(ident,)).fetchone()
    return dict(row)

def add_nested_record(parent_id,child_id,start,clip_ids,child_sha):
    ident=uuid.uuid4().hex
    with _db() as c:
        c.execute("INSERT INTO editorial_nested_sequences VALUES(?,?,?,?,?,?,?)",
                  (ident,parent_id,child_id,float(start),_json(clip_ids),_now(),child_sha))
    return {"id":ident,"parent_project_id":parent_id,"child_project_id":child_id,"start_seconds":float(start),"inserted_clip_ids":clip_ids}

def list_nested(project_id):
    with _db() as c: rows=c.execute("SELECT * FROM editorial_nested_sequences WHERE parent_project_id=? ORDER BY created_at",(project_id,)).fetchall()
    return [dict(r)|{"inserted_clip_ids":json.loads(r["inserted_clip_ids_json"])} for r in rows]

def add_adjustment(project_id,name,start,duration,payload,ident=None):
    if start<0 or duration<=0: raise ValueError("Rentang adjustment layer tidak valid.")
    ident=ident or uuid.uuid4().hex
    with _db() as c:
        c.execute("INSERT INTO editorial_adjustment_layers VALUES(?,?,?,?,?,?,?)",
                  (ident,project_id,name[:120],float(start),float(duration),_json(payload),_now()))
    return {"id":ident,"project_id":project_id,"name":name,"start_seconds":start,"duration":duration,"payload":payload}

def list_adjustments(project_id):
    with _db() as c: rows=c.execute("SELECT * FROM editorial_adjustment_layers WHERE project_id=? ORDER BY start_seconds",(project_id,)).fetchall()
    return [dict(r)|{"payload":json.loads(r["payload_json"])} for r in rows]

def cluster_event(pc_id,event_type,payload):
    ident=uuid.uuid4().hex
    with _db() as c:c.execute("INSERT INTO editorial_cluster_events VALUES(?,?,?,?,?)",(ident,pc_id[:100],event_type[:80],_json(payload),_now()))
    return ident

def cluster_digest(limit=100):
    with _db() as c: rows=c.execute("SELECT * FROM editorial_cluster_events ORDER BY created_at DESC LIMIT ?",(max(1,min(500,int(limit))),)).fetchall()
    return [dict(r)|{"event":json.loads(r["event_json"])} for r in rows]


def finish_rollout(rollout_id:str,state:str,result:dict):
    if state not in ("applied","skipped","failed"): raise ValueError("Status rollout tidak valid.")
    with _db() as c:
        cur=c.execute("UPDATE editorial_template_rollouts SET state=?,applied_at=?,result_json=? WHERE id=?",
                      (state,_now(),_json(result),rollout_id))
        if not cur.rowcount: raise ValueError("Rollout tidak ditemukan.")
        row=c.execute("SELECT * FROM editorial_template_rollouts WHERE id=?",(rollout_id,)).fetchone()
    return dict(row)|{"result":json.loads(row["result_json"])}

def remove_nested_record(ident:str):
    with _db() as c:
        row=c.execute("SELECT * FROM editorial_nested_sequences WHERE id=?",(ident,)).fetchone()
        if not row:return None
        c.execute("DELETE FROM editorial_nested_sequences WHERE id=?",(ident,))
    return dict(row)|{"inserted_clip_ids":json.loads(row["inserted_clip_ids_json"])}

def remove_adjustment(ident:str):
    with _db() as c:
        row=c.execute("SELECT * FROM editorial_adjustment_layers WHERE id=?",(ident,)).fetchone()
        if not row:return None
        c.execute("DELETE FROM editorial_adjustment_layers WHERE id=?",(ident,))
    return dict(row)|{"payload":json.loads(row["payload_json"])}
