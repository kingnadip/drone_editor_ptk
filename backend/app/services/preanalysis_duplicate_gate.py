"""Hard pre-analysis gate for exact canonical node + calendar-date + event-hour duplicates.

It never deletes media. Exact identity collisions are durably held for operator
review; an explicit approval releases the item and an explicit rejection marks
it cancelled as a duplicate. Missing/incomplete identities continue through the
existing metadata/SHA-256/perceptual review path rather than being guessed.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime

from ..database import db

_TABLE_READY = False
_TABLE_READY_PATH = None


def _ensure_table() -> None:
    global _TABLE_READY, _TABLE_READY_PATH
    current_path = str(__import__("app.core.config", fromlist=["paths"]).paths.database)
    if _TABLE_READY and _TABLE_READY_PATH == current_path:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS preanalysis_duplicate_reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        candidate_video_id INTEGER NOT NULL UNIQUE,
        existing_video_id INTEGER NOT NULL,
        batch_item_id INTEGER NOT NULL,
        node_name TEXT NOT NULL,
        event_date TEXT NOT NULL,
        event_time TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        match_method TEXT NOT NULL DEFAULT 'canonical_node_date_hour',
        evidence_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        reviewed_at TEXT,
        reviewer_note TEXT
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS ix_preanalysis_duplicate_status ON preanalysis_duplicate_reviews(status, created_at)")
    _TABLE_READY = True
    _TABLE_READY_PATH = current_path


def _clock(value) -> str | None:
    """Normalize a capture timestamp to its hourly identity slot.

    The original minute is retained in the evidence payload and source metadata,
    but the one-video-per-node-per-hour rule compares HH:00 slots.
    """
    match = re.search(r"(?<!\d)([01]?\d|2[0-3])[:.]([0-5]\d)(?!\d)", str(value or ""))
    return f"{int(match.group(1)):02d}:00" if match else None


def _identity(node: str, event_date: str, event_time: str) -> tuple[str, str, str] | None:
    from .node_naming import normalize_transport_node_name
    from .monitoring_dashboard import canonical_node_key
    normalized = normalize_transport_node_name(node)
    date_value = str(event_date or "").strip()[:10]
    clock = _clock(event_time)
    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError:
        return None
    if not normalized or not clock:
        return None
    return canonical_node_key(normalized), date_value, clock


def _candidate_fields(row: dict) -> tuple[tuple[str, str, str] | None, str]:
    from .node_naming import normalize_transport_node_name
    node_raw = row.get("location_name") or row.get("project_location") or row.get("project_name") or ""
    node = normalize_transport_node_name(node_raw)
    event_date = row.get("event_date")
    event_time = row.get("event_time")
    if not event_date or not event_time:
        raw = row.get("source_meta_json") or {}
        if isinstance(raw, str):
            try: raw = json.loads(raw or "{}")
            except (TypeError, ValueError): raw = {}
        if isinstance(raw, dict):
            event_date = event_date or raw.get("event_date") or raw.get("date")
            event_time = event_time or raw.get("event_time") or raw.get("time")
    identity = _identity(node, event_date, event_time) if node else None
    return identity, node


def _find_exact_matches(candidate_video_id: int, identity: tuple[str, str, str]) -> list[dict]:
    """Return every exact-identity peer and its processing evidence.

    Results are deterministic. A successfully analysed peer is preferred as
    the canonical keeper; if none has completed analysis, the oldest source
    video ID is the single keeper. This prevents duplicate candidates from
    holding one another and deadlocking an entire same-hour capture group.
    """
    node_key, event_date, _event_time = identity
    rows = db.query("""SELECT v.id AS video_id,
            COALESCE(NULLIF(v.location_name,''),NULLIF(g.location_name,''),NULLIF(p.location_name,''),p.name) AS node_name,
            COALESCE(NULLIF(v.event_date,''),g.event_date) AS event_date,
            COALESCE(NULLIF(v.event_time,''),g.event_time) AS event_time,
            v.filename,v.path,v.source_origin,v.source_meta_json,p.name AS project_name,
            CASE WHEN EXISTS (
                SELECT 1 FROM analysis_jobs a WHERE a.video_id=v.id AND a.status='done'
            ) THEN 1 ELSE 0 END AS analysis_done,
            CASE WHEN EXISTS (
                SELECT 1 FROM final_videos f JOIN export_jobs e ON e.final_video_id=f.id
                WHERE f.source_video_id=v.id AND e.kind='final' AND e.status='done'
            ) THEN 1 ELSE 0 END AS final_export_done
        FROM source_videos v
        JOIN projects p ON p.id=v.project_id
        LEFT JOIN location_groups g ON g.id=v.location_group_id
        WHERE v.id<>? AND (v.event_date=? OR
            ((v.event_date IS NULL OR v.event_date='') AND g.event_date=?))
        ORDER BY v.id ASC LIMIT 1000""", (int(candidate_video_id), event_date, event_date))
    matches = []
    for existing in rows:
        existing_identity = _identity(existing.get("node_name") or "", existing.get("event_date"), existing.get("event_time"))
        if existing_identity and existing_identity == identity:
            matches.append(existing)
    return matches


def _find_existing(candidate_video_id: int, identity: tuple[str, str, str]) -> dict | None:
    """Backward-compatible helper retained for integrations and diagnostics."""
    matches = _find_exact_matches(candidate_video_id, identity)
    return matches[0] if matches else None


def _canonical_keeper(candidate_id: int, matches: list[dict]) -> dict | None:
    """Select the one record allowed to represent an exact event identity."""
    if not matches:
        return None
    # A previously completed analysis/export is stronger evidence than an
    # unprocessed import. If several exist, retain the oldest completed one.
    completed = [row for row in matches if int(row.get("analysis_done") or 0) or int(row.get("final_export_done") or 0)]
    pool = completed or matches
    return min(pool, key=lambda row: int(row["video_id"]))


def _hold_review(row: dict, existing: dict, node: str, identity: tuple[str, str, str]) -> dict:
    _ensure_table()
    candidate_id = int(row["video_id"])
    item_id = int(row["id"])
    now_iso = db.now_iso()
    evidence = {
        "candidate_video_id": candidate_id, "existing_video_id": int(existing["video_id"]),
        "candidate_filename": row.get("filename"), "existing_filename": existing.get("filename"),
        "candidate_actual_event_time": row.get("event_time"),
        "existing_actual_event_time": existing.get("event_time"),
        "candidate_source_origin": row.get("source_origin"), "existing_source_origin": existing.get("source_origin"),
        "identity": {"node": node, "date": identity[1], "time": identity[2], "granularity": "hour"},
        "weekday": datetime.strptime(identity[1], "%Y-%m-%d").strftime("%A"),
        "policy": "Canonical node/date/hour match is held; original event minutes remain in evidence for operator review.",
    }
    with db.transaction() as conn:
        conn.execute("""INSERT OR IGNORE INTO preanalysis_duplicate_reviews
            (candidate_video_id,existing_video_id,batch_item_id,node_name,event_date,event_time,status,match_method,evidence_json,created_at)
            VALUES(?,?,?,?,?,?,'pending','canonical_node_date_hour',?,?)""",
            (candidate_id, int(existing["video_id"]), item_id, node, identity[1], identity[2], json.dumps(evidence, ensure_ascii=False), now_iso))
        review = conn.execute("SELECT * FROM preanalysis_duplicate_reviews WHERE candidate_video_id=?", (candidate_id,)).fetchone()
        review_status = str(review["status"] if review else "pending")
        if review_status == "pending":
            conn.execute("""UPDATE batch_items SET status='waiting', progress=0,
                stage='Ditahan: kandidat duplikat identitas simpul/tanggal/jam',
                defer_kind='duplicate_review', defer_reason=?, retry_after=?, last_progress_at=?
                WHERE id=? AND status='waiting'""",
                (f"Identitas sama dengan video #{int(existing['video_id'])}; menunggu keputusan operator.", time.time()+86400*365, now_iso, item_id))
        elif review_status == "rejected":
            conn.execute("""UPDATE batch_items SET status='cancelled',progress=0,
                stage='Dibatalkan operator: duplikat terkonfirmasi',
                defer_kind='duplicate_rejected',defer_reason='Operator menandai sebagai duplikat',
                retry_after=NULL,finished_at=?,last_progress_at=? WHERE id=? AND status='waiting'""",
                (now_iso, now_iso, item_id))
    if review_status == "pending":
        try:
            from . import telegram_alerts
            dedupe = hashlib.sha256(f"preanalysis-duplicate|{candidate_id}|{existing['video_id']}".encode()).hexdigest()
            telegram_alerts.enqueue_message(
                f"[REVIEW DUPLIKAT PRA-ANALISIS] {node} · {identity[1]} · {identity[2]}\n"
                f"Video baru #{candidate_id} ({row.get('filename') or 'nama belum tersedia'}) memiliki identitas kejadian yang sama dengan video #{existing['video_id']} ({existing.get('filename') or 'nama belum tersedia'}).\n"
                "Analisis ditahan sementara dan tidak ada file yang dihapus. Buka AI Analysis → Duplikasi → Review pra-analisis; pilih Tetap proses atau Tandai duplikat.",
                dedupe_key=dedupe)
        except Exception:
            pass
    return {"decision": "hold" if review_status == "pending" else review_status,
            "status": review_status, "candidate_video_id": candidate_id,
            "existing_video_id": int(existing["video_id"]), "review_id": int(review["id"]) if review else None}


def evaluate_candidate(row: dict) -> dict:
    """Return allow/hold/rejected for one not-yet-claimed batch item."""
    _ensure_table()
    candidate_id = int(row.get("video_id") or 0)
    existing_review = db.query_one("SELECT * FROM preanalysis_duplicate_reviews WHERE candidate_video_id=?", (candidate_id,))
    if existing_review:
        if existing_review.get("status") == "approved":
            return {"decision": "allow", "review_id": int(existing_review["id"])}
        if existing_review.get("status") == "rejected":
            return {"decision": "rejected", "review_id": int(existing_review["id"])}
        return {"decision": "hold", "review_id": int(existing_review["id"]),
                "existing_video_id": int(existing_review["existing_video_id"])}
    identity, node = _candidate_fields(row)
    if not identity:
        # Insufficient evidence is not a duplicate. The established metadata and
        # visual fingerprint queues remain responsible for deeper comparison.
        return {"decision": "allow", "reason": "event_identity_incomplete"}
    matches = _find_exact_matches(candidate_id, identity)
    if not matches:
        return {"decision": "allow", "reason": "no_exact_event_identity_match"}
    keeper = _canonical_keeper(candidate_id, matches)
    if keeper is None:
        return {"decision": "allow", "reason": "no_canonical_keeper"}
    # When there is no already-completed peer, include the current candidate
    # in the deterministic ordering. This lets exactly one (oldest) candidate
    # proceed even when every item in a newly imported group is still pending.
    has_completed_peer = any(int(x.get("analysis_done") or 0) or int(x.get("final_export_done") or 0) for x in matches)
    if not has_completed_peer and candidate_id < int(keeper["video_id"]):
        return {"decision": "allow", "reason": "canonical_oldest_group_representative",
                "canonical_video_id": candidate_id, "duplicate_peer_count": len(matches)}
    # Exactly one source record represents an event. Other records are held
    # for operator review; an already analysed/exported record always wins.
    return _hold_review(row, keeper, node, identity)


def list_reviews(limit: int = 200) -> dict:
    _ensure_table()
    limit = max(1, min(1000, int(limit)))
    rows = db.query("""SELECT r.*, c.filename AS candidate_filename,c.path AS candidate_path,
            e.filename AS existing_filename,e.path AS existing_path,
            b.name AS batch_name,p.name AS project_name
        FROM preanalysis_duplicate_reviews r
        LEFT JOIN source_videos c ON c.id=r.candidate_video_id
        LEFT JOIN source_videos e ON e.id=r.existing_video_id
        LEFT JOIN batch_items i ON i.id=r.batch_item_id
        LEFT JOIN batch_jobs b ON b.id=i.batch_id
        LEFT JOIN projects p ON p.id=b.project_id
        ORDER BY CASE r.status WHEN 'pending' THEN 0 ELSE 1 END,r.created_at DESC LIMIT ?""", (limit,))
    counts = {row["status"]: int(row["n"]) for row in db.query("SELECT status,COUNT(*) n FROM preanalysis_duplicate_reviews GROUP BY status")}
    for row in rows:
        raw_evidence = row.get("evidence") or row.get("evidence_json") or "{}"
        try:
            row["evidence"] = json.loads(raw_evidence) if isinstance(raw_evidence, str) else raw_evidence
        except (TypeError, ValueError):
            row["evidence"] = {}
        row.pop("evidence_json", None)
    return {"items": rows, "counts": counts, "policy": "canonical node + ISO calendar date + HH hour slot; actual source minute retained in evidence; missing fields bypass hard gate and continue metadata/fingerprint checks"}


def decide(review_id: int, decision: str, note: str = "") -> dict:
    _ensure_table()
    decision = str(decision or "").strip().lower()
    if decision not in {"approve", "reject"}:
        raise ValueError("Keputusan harus approve atau reject.")
    row = db.query_one("SELECT * FROM preanalysis_duplicate_reviews WHERE id=?", (int(review_id),))
    if not row:
        raise FileNotFoundError("Review duplikat tidak ditemukan.")
    if row["status"] != "pending":
        return {"review_id": int(review_id), "status": row["status"], "unchanged": True}
    now = db.now_iso()
    status = "approved" if decision == "approve" else "rejected"
    with db.transaction() as conn:
        conn.execute("UPDATE preanalysis_duplicate_reviews SET status=?,reviewed_at=?,reviewer_note=? WHERE id=? AND status='pending'",
                     (status, now, str(note or "")[:1000], int(review_id)))
        if decision == "approve":
            conn.execute("""UPDATE batch_items SET status='waiting',progress=0,retry_after=NULL,
                defer_kind='duplicate_approved',defer_reason=NULL,
                stage='Disetujui operator: diteruskan ke analisis',last_progress_at=?
                WHERE id=? AND status='waiting'""", (now, int(row["batch_item_id"])))
        else:
            conn.execute("""UPDATE batch_items SET status='cancelled',progress=0,retry_after=NULL,
                defer_kind='duplicate_rejected',defer_reason='Operator menandai duplikat',
                stage='Dibatalkan operator: duplikat terkonfirmasi',finished_at=?,last_progress_at=?
                WHERE id=? AND status='waiting'""", (now, now, int(row["batch_item_id"])))
    try:
        from . import telegram_alerts
        action = "disetujui untuk tetap diproses" if decision == "approve" else "ditandai sebagai duplikat dan dikeluarkan dari antrean analisis"
        telegram_alerts.enqueue_message(
            f"[KEPUTUSAN REVIEW DUPLIKAT] {row['node_name']} · {row['event_date']} · {row['event_time']}\n"
            f"Video #{row['candidate_video_id']} dibandingkan dengan #{row['existing_video_id']} {action}.\nCatatan: {note or '—'}",
            dedupe_key=f"preanalysis-review-{review_id}-{status}")
    except Exception:
        pass
    return {"review_id": int(review_id), "status": status, "candidate_video_id": int(row["candidate_video_id"]),
            "existing_video_id": int(row["existing_video_id"]), "decision": decision}
