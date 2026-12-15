from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo


def test_hourly_coverage_counts_one_node_hour_across_db_youtube_and_whatsapp(monkeypatch, tmp_path):
    from app.services import monitoring_dashboard as md
    from app.api import routes_sources
    from app.downloader import config as downloader_config
    from types import SimpleNamespace

    names = ["Node A", "Node B"]
    aliases = {md.key(name): name for name in names}
    cfg = {
        "timezone": "Asia/Jakarta", "stale_hours": 3, "grace_minutes": 20,
        "hourly_grace_minutes": 20, "hourly_monitor_all_nodes": True,
        "nodes": names, "priority": [], "critical": [], "aliases": {},
    }
    monkeypatch.setattr(md, "config", lambda: cfg)
    monkeypatch.setattr(md, "lookup", lambda _cfg: (names, aliases))
    monkeypatch.setattr(md.db, "query", lambda *_a, **_k: [{
        "id": 1, "path": str(tmp_path / "a.mp4"), "location_name": "Node A",
        "event_date": "2026-12-05", "event_time": "11:10",
        "source_meta_json": "{}", "metadata_json": "{}", "exported": 0,
        "failed": 0, "export_failed": 0,
    }])
    monkeypatch.setattr(downloader_config, "load_settings", lambda: SimpleNamespace(history_dir=tmp_path))
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"videos": [{
        "video_id": "youtube-same-hour", "is_live_now": False,
        "published_at": "2026-12-05T11:35:00+07:00", "monitoring_metadata": {},
        "node_identity": {"status": "identified", "confidence": .99, "threshold": .85,
                          "node_name": "Node A", "ambiguous": False},
    }], "sources": []}})
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: {
        "wa-1": {"job_id": "wa-1", "status": "queued_source_discovery", "report_metadata": {
            "location": "Node A", "date": "2026-12-05", "time": "11:50", "timezone": "WIB"}},
        "wa-future": {"job_id": "wa-future", "status": "queued_source_discovery", "report_metadata": {
            "location": "Node B", "date": "2026-12-06", "time": "09:00", "timezone": "WIB"}},
    })

    result = md.dashboard(now=datetime(2026, 12, 5, 12, 20, tzinfo=ZoneInfo("Asia/Jakarta")))
    by_name = {row["name"]: row for row in result["rows"]}
    assert by_name["Node A"]["reported_hours"][11] == 1
    assert by_name["Node A"]["reported_total"] == 1
    assert by_name["Node B"]["reported_total"] == 0
    assert "2026-12-06" in result["available_dates"]
    assert "2026-12-06" in result["semantics"] or "deduplicated" in result["semantics"]


def test_network_guard_keeps_service_running_and_reports_state_transitions(monkeypatch, tmp_path):
    from app.services import network_guard

    notifications = []
    monkeypatch.setattr(network_guard, "_notify_transition",
                        lambda online, state, initial=False: notifications.append((online, initial)))
    monkeypatch.setattr(network_guard, "_notify_npm_registry_transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(network_guard, "_persist", lambda state: None)
    with network_guard._LOCK:
        network_guard._STATE.update({
            "state": "unknown", "online": None, "checked_at": None,
            "npm_registry_online": None, "npm_registry_checked_at": None,
            "last_online_at": None, "last_offline_at": None,
            "consecutive_failures": 0, "last_error": None, "probes": [],
        })

    offline = network_guard.probe_once(lambda _host, _port: (False, "timeout"))
    assert offline["online"] is False
    assert offline["consecutive_failures"] == 1
    online = network_guard.probe_once(lambda _host, _port: (True, None))
    assert online["online"] is True
    assert online["consecutive_failures"] == 0
    assert notifications == [(False, True), (True, False)]


def test_preanalysis_duplicate_gate_holds_exact_node_date_time_and_operator_can_release(monkeypatch, tmp_path, request):
    from app.core.config import paths
    from app.database import db
    from app.services import preanalysis_duplicate_gate as gate

    def cleanup():
        db.close_thread_conn()
        monkeypatch.undo()
        paths.refresh()
        gate._TABLE_READY = False
        gate._TABLE_READY_PATH = None
    request.addfinalizer(cleanup)
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "dvp-data"))
    db.close_thread_conn()
    paths.refresh()
    gate._TABLE_READY = False
    gate._TABLE_READY_PATH = None
    db.init_db()
    template = db.query_one("SELECT code FROM templates ORDER BY code LIMIT 1")
    assert template
    now = db.now_iso()
    project_id = db.insert("projects", {
        "name": "Pelabuhan Gilimanuk", "template_code": template["code"],
        "location_name": "Pelabuhan Gilimanuk", "created_at": now, "updated_at": now,
    })
    batch_id = db.insert("batch_jobs", {
        "project_id": project_id, "name": "Batch uji", "template_code": template["code"],
        "final_duration": 30, "trip_mode": "round_trip", "concurrency": 1,
        "status": "running", "created_at": now,
    })
    existing_id = db.insert("source_videos", {
        "project_id": project_id, "batch_id": batch_id, "filename": "existing.mp4",
        "path": str(tmp_path / "existing.mp4"), "uploaded_at": now,
        "location_name": "Pelabuhan Gilimanuk", "event_date": "2026-12-05",
        "event_time": "11:00", "source_origin": "youtube",
    })
    candidate_id = db.insert("source_videos", {
        "project_id": project_id, "batch_id": batch_id, "filename": "candidate.mp4",
        "path": str(tmp_path / "candidate.mp4"), "uploaded_at": now,
        "location_name": "Pelabuhan Giimanuk", "event_date": "2026-12-05",
        "event_time": "11.00", "source_origin": "whatsapp_report",
    })
    item_id = db.insert("batch_items", {
        "batch_id": batch_id, "video_id": candidate_id, "status": "waiting",
        "progress": 0, "stage": "Menunggu", "queue_entered_at": 1.0,
    })
    candidate = db.query_one("""SELECT i.id,i.batch_id,v.id AS video_id,v.filename,v.path,
        v.location_name,v.event_time AS raw_event_time,v.event_time,v.event_date,
        v.source_origin,v.source_meta_json,v.order_index,p.name AS project_name,
        p.location_name AS project_location FROM batch_items i
        JOIN source_videos v ON v.id=i.video_id JOIN projects p ON p.id=v.project_id
        WHERE i.id=?""", (item_id,))

    held = gate.evaluate_candidate(candidate)
    assert held["decision"] == "hold" and held["status"] == "pending"
    stored = db.get("batch_items", item_id)
    assert stored["status"] == "waiting" and stored["defer_kind"] == "duplicate_review"
    reviews = gate.list_reviews()
    assert reviews["counts"]["pending"] == 1
    released = gate.decide(held["review_id"], "approve", "Sudah ditinjau; tetap diproses")
    assert released["status"] == "approved"
    assert db.get("batch_items", item_id)["defer_kind"] == "duplicate_approved"
    assert gate.evaluate_candidate(candidate)["decision"] == "allow"


def test_duplicate_gate_does_not_guess_when_event_identity_is_incomplete(monkeypatch, tmp_path):
    from app.services import preanalysis_duplicate_gate as gate

    monkeypatch.setattr(gate, "_find_existing", lambda *_args: (_ for _ in ()).throw(AssertionError("must not query")))
    result = gate.evaluate_candidate({
        "id": 12, "video_id": 22, "location_name": "Pelabuhan Gilimanuk",
        "event_date": "", "event_time": "", "source_meta_json": "{}",
    })
    assert result["decision"] == "allow"
    assert result["reason"] == "event_identity_incomplete"


def test_explicit_bptd_master_monitoring_identity_is_preserved_without_weakening_title_parser():
    from app.services.site_identity import key
    from app.services.node_naming import normalize_transport_node_name
    assert key("BPTD Kelas II Nusa Tenggara Barat") == "bptd kelas ii nusa tenggara barat"
    # Generic uploader/title parsing still refuses institution-only labels.
    assert normalize_transport_node_name("BPTD Kelas II Nusa Tenggara Barat") == ""


def test_throughput_reports_ingest_download_analysis_and_export_separately(monkeypatch):
    from app.services import monitoring_dashboard as md
    from datetime import datetime
    names = ["Node A", "Node B"]
    aliases = {md.key(name): name for name in names}
    monkeypatch.setattr(md, "config", lambda: {"timezone": "Asia/Jakarta", "nodes": names, "priority": [], "critical": [], "aliases": {}})
    monkeypatch.setattr(md, "lookup", lambda _cfg: (names, aliases))
    def fake_query(sql, _params=()):
        if "analysis_jobs" in sql:
            return [{"location_name": "Node A", "project_name": "Node A", "project_location": "Node A"}]
        if "export_jobs" in sql:
            return [{"location_name": "Node A", "project_name": "Node A", "project_location": "Node A"},
                    {"location_name": "Node B", "project_name": "Node B", "project_location": "Node B"}]
        if "NOT IN" in sql:
            return [{"location_name": "Node A", "source_origin": "youtube", "project_name": "Node A", "project_location": "Node A"}]
        return [{"location_name": "Node A", "source_origin": "youtube", "project_name": "Node A", "project_location": "Node A"},
                {"location_name": "Node B", "source_origin": "upload", "project_name": "Node B", "project_location": "Node B"}]
    monkeypatch.setattr(md.db, "query", fake_query)
    from app.services import multipc
    monkeypatch.setattr(multipc, "allows", lambda *args: True)
    result = md.throughput(datetime(2026, 12, 5, 12, 0))
    assert result["unique_nodes_ingested"] == 2
    assert result["unique_nodes_downloaded"] == 1
    assert result["unique_nodes_analysed"] == 1
    assert result["unique_nodes_exported"] == 2
    assert result["target_nodes"] == 24 and not result["target_reached"]


def test_hourly_csv_received_mode_uses_deduplicated_report_coverage(monkeypatch):
    from app.api import routes_uaip_operations as route
    from app.services import monitoring_dashboard as md
    captured = {}
    monkeypatch.setattr(md, "dashboard", lambda *_args, **_kwargs: {"rows": [], "date": "2026-12-05", "year": None})
    def csv_report(_data, field):
        captured["field"] = field
        return "Lokasi"
    monkeypatch.setattr(md, "csv_report", csv_report)
    response = route.hourly_monitoring_csv(date="2026-12-05", mode="received")
    assert captured["field"] == "reported_hours"
    assert response.status_code == 200 and b"Lokasi" in response.body



def test_duplicate_gate_prefers_already_analysed_event_even_when_new_candidate_id_is_older(monkeypatch, tmp_path):
    from app.services import preanalysis_duplicate_gate as gate
    from app.core.config import paths
    from app.database import db

    old_data = paths.data
    monkeypatch.setenv("ADT_DATA_DIR", str(tmp_path / "analysed-keeper"))
    paths.refresh()
    db.init_db()
    now = db.now_iso()
    template = db.scalar("SELECT code FROM templates LIMIT 1")
    project_id = db.insert("projects", {"name": "Keeper", "location_name": "Pelabuhan Gilimanuk",
                                          "template_code": template, "created_at": now, "updated_at": now})
    # Candidate is deliberately the lower/older ID; a completed analysis must still win.
    candidate_id = db.insert("source_videos", {"project_id": project_id, "filename": "new-candidate.mp4",
        "path": str(tmp_path / "new-candidate.mp4"), "uploaded_at": now,
        "location_name": "Pelabuhan Giimanuk", "event_date": "2026-12-05", "event_time": "11.00"})
    existing_id = db.insert("source_videos", {"project_id": project_id, "filename": "already-analysed.mp4",
        "path": str(tmp_path / "already-analysed.mp4"), "uploaded_at": now,
        "location_name": "Pelabuhan Gilimanuk", "event_date": "2026-12-05", "event_time": "11:00"})
    batch_id = db.insert("batch_jobs", {"project_id": project_id, "name": "Keeper batch", "template_code": template,
        "final_duration": 30, "trip_mode": "round_trip", "concurrency": 1, "status": "done", "created_at": now})
    done_item_id = db.insert("batch_items", {"batch_id": batch_id, "video_id": existing_id, "status": "done"})
    db.insert("analysis_jobs", {"video_id": existing_id, "batch_item_id": done_item_id, "status": "done",
        "started_at": now, "finished_at": now})
    candidate_batch = db.insert("batch_jobs", {"project_id": project_id, "name": "Candidate batch",
        "template_code": template, "final_duration": 30, "trip_mode": "round_trip", "concurrency": 1,
        "status": "running", "created_at": now})
    candidate_item_id = db.insert("batch_items", {"batch_id": candidate_batch, "video_id": candidate_id, "status": "waiting"})
    candidate = db.query_one("""SELECT i.id,i.batch_id,v.id AS video_id,v.filename,v.path,v.location_name,
        v.event_time,v.event_date,v.source_origin,v.source_meta_json,p.name AS project_name,
        p.location_name AS project_location FROM batch_items i JOIN source_videos v ON v.id=i.video_id
        JOIN projects p ON p.id=v.project_id WHERE i.id=?""", (candidate_item_id,))
    result = gate.evaluate_candidate(candidate)
    assert result["decision"] == "hold"
    assert result["existing_video_id"] == existing_id
    db.close_thread_conn()
    paths.data = old_data



def test_preanalysis_duplicate_gate_uses_hour_slot_not_exact_minute():
    from app.services.preanalysis_duplicate_gate import _identity

    a = _identity("Pelabuhan Gilimanuk", "2026-12-05", "11:00")
    b = _identity("Pelabuhan Gilimanuk I", "2026-12-05", "11:47 WIB")
    c = _identity("Pelabuhan Gilimanuk", "2026-12-05", "12:00")
    assert a == b
    assert a != c


def test_network_guard_tracks_npm_registry_separately_from_general_wan(monkeypatch):
    from app.services import network_guard
    monkeypatch.setattr(network_guard, "_notify_transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(network_guard, "_notify_npm_registry_transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(network_guard, "_persist", lambda state: None)
    def probe(host, _port):
        return (host == "registry.npmjs.org", None if host == "registry.npmjs.org" else "timeout")
    snapshot = network_guard.probe_once(probe)
    assert snapshot["online"] is False
    assert snapshot["npm_registry_online"] is True
    assert any(item["host"] == "registry.npmjs.org" for item in snapshot["probes"])


def test_network_guard_notifies_npm_registry_outage_and_recovery(monkeypatch):
    from app.services import network_guard
    notifications = []
    monkeypatch.setattr(network_guard, "_notify_transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(network_guard, "_notify_npm_registry_transition",
                        lambda online, state, initial=False: notifications.append((online, initial)))
    monkeypatch.setattr(network_guard, "_persist", lambda state: None)
    with network_guard._LOCK:
        network_guard._STATE.update({"online": True, "npm_registry_online": None,
                                     "checked_at": None, "npm_registry_checked_at": None})
    offline = network_guard.probe_once(lambda host, _port: (False, "timeout"))
    assert offline["npm_registry_online"] is False
    online = network_guard.probe_once(lambda host, _port: (host == "registry.npmjs.org", None if host == "registry.npmjs.org" else "timeout"))
    assert online["npm_registry_online"] is True
    assert notifications == [(False, True), (True, False)]
