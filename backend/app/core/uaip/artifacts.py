from __future__ import annotations

import hashlib
import mimetypes
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from . import store


def artifact_root() -> Path:
    from ..config import paths
    base = Path(os.environ.get("DVP_DATA_DIR") or os.environ.get("ADT_DATA_DIR") or paths.data)
    return base / "artifacts" / "sha256"


def _target_for(digest: str) -> Path:
    return artifact_root() / digest[:2] / digest[2:4] / digest


def register_file(path: str | Path, kind: str, *, media_id: str | None = None,
                  job_id: str | None = None, mime_type: str | None = None,
                  schema_version: str = "1", metadata: dict[str, Any] | None = None,
                  copy_into_store: bool = True) -> dict[str, Any]:
    source = Path(path).expanduser().resolve()
    if not source.is_file(): raise FileNotFoundError(source)
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""): digest.update(chunk)
    sha = digest.hexdigest()
    target = _target_for(sha)
    if copy_into_store:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            temp = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
            shutil.copyfile(source, temp)
            os.replace(temp, target)
        stored_path = target
    else:
        stored_path = source
    detected_mime = mime_type or mimetypes.guess_type(source.name)[0] or "application/octet-stream"
    with store.connect() as con:
        con.execute("""INSERT OR IGNORE INTO uaip_artifacts(artifact_id,sha256,kind,media_id,job_id,path,size_bytes,
            mime_type,schema_version,metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (f"art_{hashlib.sha256((sha + chr(0) + kind + chr(0) + schema_version).encode()).hexdigest()[:24]}", sha, kind, media_id, job_id, str(stored_path), stored_path.stat().st_size,
             detected_mime, schema_version, store.json_dump(metadata or {}), store.now()))
        row = con.execute("SELECT * FROM uaip_artifacts WHERE sha256=? AND kind=? AND schema_version=?",
                          (sha, kind, schema_version)).fetchone()
    return serialize_artifact(row)


def list_artifacts(limit: int = 100, media_id: str | None = None, kind: str | None = None) -> list[dict]:
    limit = max(1, min(1000, int(limit)))
    clauses, params = [], []
    if media_id: clauses.append("media_id=?"); params.append(media_id)
    if kind: clauses.append("kind=?"); params.append(kind)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with store.connect() as con:
        rows = con.execute("SELECT * FROM uaip_artifacts" + where + " ORDER BY created_at DESC LIMIT ?", (*params, limit)).fetchall()
    return [serialize_artifact(row) for row in rows]


def get_artifact(artifact_id: str) -> dict | None:
    with store.connect() as con:
        row = con.execute("SELECT * FROM uaip_artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
    return serialize_artifact(row) if row else None


def verify_artifacts(limit: int = 500) -> dict:
    rows = list_artifacts(limit)
    valid = missing = corrupt = 0
    for row in rows:
        path = Path(row["path"])
        if not path.is_file(): missing += 1; continue
        h = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""): h.update(chunk)
        if h.hexdigest() == row["sha256"]: valid += 1
        else: corrupt += 1
    return {"checked": len(rows), "valid": valid, "missing": missing, "corrupt": corrupt}


def serialize_artifact(row) -> dict:
    return {"artifact_id": row["artifact_id"], "sha256": row["sha256"], "kind": row["kind"],
            "media_id": row["media_id"], "job_id": row["job_id"], "path": row["path"],
            "size_bytes": row["size_bytes"], "mime_type": row["mime_type"],
            "schema_version": row["schema_version"], "metadata": store.json_load(row["metadata_json"]),
            "created_at": row["created_at"]}


def add_dependency(artifact_id: str, depends_on_artifact_id: str, relation: str = "input") -> dict[str, Any]:
    """Record a directed provenance edge: artifact_id was built from its input artifact."""
    if artifact_id == depends_on_artifact_id:
        raise ValueError("Artifact tidak boleh bergantung pada dirinya sendiri.")
    with store.connect() as con:
        for candidate in (artifact_id, depends_on_artifact_id):
            if not con.execute("SELECT 1 FROM uaip_artifacts WHERE artifact_id=?", (candidate,)).fetchone():
                raise KeyError(candidate)
        # Adding input -> output edges must not introduce a cycle.
        cycle = con.execute("""WITH RECURSIVE descendants(id) AS (
            SELECT depends_on_artifact_id FROM uaip_artifact_dependencies WHERE artifact_id=?
            UNION SELECT d.depends_on_artifact_id FROM uaip_artifact_dependencies d
                 JOIN descendants x ON d.artifact_id=x.id
        ) SELECT 1 FROM descendants WHERE id=? LIMIT 1""", (depends_on_artifact_id, artifact_id)).fetchone()
        if cycle:
            raise ValueError("Relasi dependency akan membentuk siklus artifact.")
        con.execute("INSERT OR IGNORE INTO uaip_artifact_dependencies(artifact_id,depends_on_artifact_id,relation,created_at) VALUES(?,?,?,?)",
                    (artifact_id, depends_on_artifact_id, relation[:80], store.now()))
    return {"artifact_id": artifact_id, "depends_on_artifact_id": depends_on_artifact_id, "relation": relation}


def dependencies(artifact_id: str) -> list[dict[str, Any]]:
    with store.connect() as con:
        rows = con.execute("""SELECT d.artifact_id,d.depends_on_artifact_id,d.relation,d.created_at,
            a.kind,a.sha256,a.path FROM uaip_artifact_dependencies d
            JOIN uaip_artifacts a ON a.artifact_id=d.depends_on_artifact_id
            WHERE d.artifact_id=? ORDER BY d.created_at""", (artifact_id,)).fetchall()
    return [{"artifact_id": r["artifact_id"], "depends_on_artifact_id": r["depends_on_artifact_id"],
             "relation": r["relation"], "created_at": r["created_at"], "input_kind": r["kind"],
             "input_sha256": r["sha256"], "input_path": r["path"]} for r in rows]
