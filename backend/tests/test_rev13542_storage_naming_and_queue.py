from pathlib import Path
import json

import pytest


def test_storage_anchor_pins_the_original_home_and_data_path(tmp_path):
    from app.core.storage_layout import resolve_storage_layout

    anchor = tmp_path / "local" / "DroneVideoPlatform" / "storage-location.json"
    anchor.parent.mkdir(parents=True)
    anchor.write_text(json.dumps({
        "schema": 1,
        "home": str(tmp_path / "pinned-home"),
        "data": str(tmp_path / "pinned-data"),
    }), encoding="utf-8")
    layout = resolve_storage_layout(
        {"LOCALAPPDATA": str(tmp_path / "local"), "USERDOMAIN": "WORKGROUP", "USERNAME": "operator"},
        platform_name="posix", d_drive_exists=False, anchor_path=anchor,
    )
    assert layout.home == (tmp_path / "pinned-home").absolute()
    assert layout.data == (tmp_path / "pinned-data").absolute()


def test_invalid_storage_anchor_fails_closed_instead_of_selecting_a_new_empty_database(tmp_path):
    from app.core.storage_layout import resolve_storage_layout

    anchor = tmp_path / "storage-location.json"
    anchor.write_text('{"schema": 99, "home": "D:/old"}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="Storage anchor"):
        resolve_storage_layout({"LOCALAPPDATA": str(tmp_path)}, platform_name="posix",
                               d_drive_exists=False, anchor_path=anchor)


def test_transport_node_normalization_covers_current_inventory_variants():
    from app.services.node_naming import normalize_transport_node_name
    from app.services.site_identity import compound_group

    assert normalize_transport_node_name("Sta Bekasi") == "Stasiun Bekasi"
    assert normalize_transport_node_name("Pelabuhan Giimanuk") == "Pelabuhan Gilimanuk"
    assert normalize_transport_node_name("Gerbang Tol Cikatama I Sel 24 Mar") == "Gerbang Tol Cikatama"
    assert normalize_transport_node_name("Pelabuhan Pototano (ekor Antrian") == "Pelabuhan Pototano Ekor Antrian"
    assert normalize_transport_node_name("Pelabuhan Lembar (buffer Zone") == "Pelabuhan Lembar Buffer Zone"
    assert normalize_transport_node_name("Pelabuhan Domestik Dan Internasional") == ""
    compound = normalize_transport_node_name("Pelabuhan Penyeberangan Pt Sma & Pt Wika Beton")
    assert compound == "Pelabuhan Wika Beton & Pelabuhan SMA"
    assert compound_group(compound) == ("Pel. Wika Beton", "Pel. SMA")
    # The Cipali route qualifier remains part of this site label until the
    # operator explicitly aliases it to another KM130 camera/node.
    assert normalize_transport_node_name("Rest Area KM 130 Tol Cipali") == "Rest Area KM 130 Tol Cipali"


def test_project_location_aliases_resolve_through_the_editable_master_registry():
    from app.services.batch_service import _canonical_transport_location

    assert _canonical_transport_location("Gerbang Tol Cikatama I Sel 24 Mar") == "Gerbang Tol Cikatama"
    assert _canonical_transport_location("Pelabuhan Penyeberangan Pt Sma & Pt Wika Beton") == "Pelabuhan Wika Beton & Pelabuhan SMA"


def test_editorial_output_uses_edited_prefix_and_standard_event_identity():
    from app.downloader.naming import standard_base_from_metadata

    base = standard_base_from_metadata({
        "event_date": "2026-12-04", "event_time": "17:30",
        "location_name": "Pelabuhan Gilimanuk", "traffic_condition": "Ramai Lancar",
    })
    assert base == "Clipped_04.12_17.30_Pelabuhan Gilimanuk_Ramai Lancar"
    edited = "Edited_" + base.removeprefix("Clipped_")
    assert edited.startswith("Edited_04.12_17.30_")


def test_multipc_auto_assignment_is_default_and_compound_sites_keep_one_owner(monkeypatch):
    from app.services import multipc, project_catalog

    node_cfg = {
        "timezone": "Asia/Jakarta",
        "nodes": ["Pel. Wika Beton & Pel. SMA", "GT Cikatama", "Pel. Gilimanuk"],
        "priority": [], "critical": [],
        "aliases": {"Gerbang Tol Cikatama": "GT Cikatama"},
    }
    monkeypatch.setattr(multipc, "_monitoring_node_config", lambda: node_cfg)
    monkeypatch.setattr(project_catalog, "catalog", lambda: [])
    manifest = multipc.new_manifest()
    assert manifest["assignment_mode"] == "automatic"
    first = manifest["coordinator"]
    second = "b" * 32
    manifest["members"][second] = "PC B"
    manifest["priorities"][second] = []
    assigned = multipc.auto_assign(manifest)
    assert assigned["assignment_mode"] == "automatic"
    compound_owner = assigned["assignments"]["Pel. Wika Beton & Pel. SMA"]
    assert compound_owner in {first, second}
    assert assigned["assignments"].get("Pel. Wika Beton & Pel. SMA") == compound_owner


def test_manual_multipc_assignment_rejects_split_compound_facility_ownership(monkeypatch):
    from app.services import multipc

    node_cfg = {
        "timezone": "Asia/Jakarta",
        "nodes": ["Pel. Wika Beton & Pel. SMA"],
        "priority": [], "critical": [], "aliases": {},
    }
    monkeypatch.setattr(multipc, "_monitoring_node_config", lambda: node_cfg)
    from app.services import project_catalog
    monkeypatch.setattr(project_catalog, "catalog", lambda: [])
    manifest = multipc.new_manifest()
    first = manifest["coordinator"]
    second = "b" * 32
    manifest["members"][second] = "PC B"
    manifest["priorities"][second] = []
    manifest["assignment_mode"] = "manual"
    manifest["assignments"] = {
        "Pel. Wika Beton & Pel. SMA": first,
        "Pel. Wika Beton": second,
    }
    with pytest.raises(ValueError, match="fasilitas gabungan"):
        multipc.validate_manifest(manifest)
    repaired = multipc.auto_assign(manifest)
    assert repaired["assignment_mode"] == "automatic"
    assert multipc.validate_manifest(repaired)


def test_hourly_success_target_never_drops_below_24_when_registry_is_incomplete(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.services import monitoring_dashboard as md, multipc

    monkeypatch.setattr(md, "config", lambda: {"timezone": "Asia/Jakarta"})
    monkeypatch.setattr(md, "lookup", lambda _cfg: (["Node A", "Node B", "Node C"], {}))
    monkeypatch.setattr(md.db, "query", lambda _sql, _params=(): [])
    monkeypatch.setattr(multipc, "allows", lambda *_args: True)
    result = md.throughput(datetime(2026, 12, 4, 17, 0, tzinfo=ZoneInfo("Asia/Jakarta")))
    assert result["target_nodes"] == 24
    assert result["max_possible_nodes"] == 3
    assert result["target_reached"] is False
    assert result["target_note"].startswith("Target tetap 24")


def test_folder_mode_enforces_three_cluster_wide_analysis_leases(tmp_path):
    from app.services import analysis_slot_leases
    from app.core.uaip.admission import AdmissionDeferred

    cfg = {
        "mode": "folder", "folder": str(tmp_path), "epoch": "epoch-a",
        "manifest": {"cluster_id": "cluster-123"},
        "self": {"id": "a" * 32, "name": "PC A"},
    }
    assert analysis_slot_leases.status(cfg)["free_slots"] == 3
    with analysis_slot_leases.acquire(node_key="node-1", job_id=1, video_id=11, cfg=cfg) as first:
        assert first.valid
        with analysis_slot_leases.acquire(node_key="node-2", job_id=2, video_id=12, cfg=cfg) as second:
            with analysis_slot_leases.acquire(node_key="node-3", job_id=3, video_id=13, cfg=cfg) as third:
                state = analysis_slot_leases.status(cfg)
                assert state["active_slots"] == 3 and state["free_slots"] == 0
                with pytest.raises(AdmissionDeferred, match="Tiga slot analisis cluster"):
                    analysis_slot_leases.acquire(node_key="node-4", job_id=4, video_id=14,
                                                 wait_seconds=0.01, cfg=cfg)
                assert first.valid and second.valid and third.valid
    assert analysis_slot_leases.status(cfg)["free_slots"] == 3


def test_cluster_slot_lease_uses_stable_cluster_id_across_manifest_epochs(tmp_path):
    from app.services.analysis_slot_leases import _root

    first = {"mode": "folder", "folder": str(tmp_path), "epoch": "epoch-a", "manifest": {"cluster_id": "same-cluster"}}
    second = {"mode": "folder", "folder": str(tmp_path), "epoch": "epoch-b", "manifest": {"cluster_id": "same-cluster"}}
    assert _root(first) == _root(second)


def test_offline_snapshot_mode_reports_that_cluster_wide_slots_are_not_enforced():
    from app.services.analysis_slot_leases import status

    state = status({"mode": "offline"})
    assert state["enforced"] is False
    assert state["free_slots"] is None
    assert "tidak menyediakan batas slot cluster real-time" in state["note"]


def test_expired_cluster_slot_lease_is_reclaimed_but_recent_corrupt_lease_fails_closed(tmp_path):
    import json
    import time
    from app.services import analysis_slot_leases

    cfg = {
        "mode": "folder", "folder": str(tmp_path), "epoch": "epoch-a",
        "manifest": {"cluster_id": "cluster-stale"},
        "self": {"id": "a" * 32, "name": "PC A"},
    }
    root = analysis_slot_leases._root(cfg)
    root.mkdir(parents=True)
    expired = root / "analysis-slot-00.json"
    expired.write_text(json.dumps({"lease_id": "old", "expires_at": time.time() - 1}), encoding="utf-8")
    state = analysis_slot_leases.status(cfg)
    assert state["free_slots"] == 3
    assert not expired.exists()

    corrupt = root / "analysis-slot-01.json"
    corrupt.write_text("not-json", encoding="utf-8")
    state = analysis_slot_leases.status(cfg)
    assert state["free_slots"] == 2
    assert any(slot["state"] == "unknown" for slot in state["slots"])


def test_automatic_assignment_ignores_non_node_category_labels(monkeypatch):
    from app.services import multipc, project_catalog

    node_cfg = {"timezone": "Asia/Jakarta", "nodes": ["GT Cikatama"],
                "priority": [], "critical": [], "aliases": {}}
    monkeypatch.setattr(multipc, "_monitoring_node_config", lambda: node_cfg)
    monkeypatch.setattr(project_catalog, "catalog", lambda: [
        {"name": "Pelabuhan Domestik Dan Internasional",
         "location_name": "Pelabuhan Domestik Dan Internasional", "points": []}
    ])
    manifest = multipc.new_manifest()
    assigned = multipc.auto_assign(manifest)
    assert "Pelabuhan Domestik Dan Internasional" not in assigned["assignments"]
    assert "GT Cikatama" in assigned["assignments"]


def test_dispatcher_stops_claiming_when_all_three_shared_cluster_slots_are_occupied(monkeypatch):
    from app.workers import batch_worker
    from app.services import multipc, analysis_slot_leases
    from app.core.uaip import admission
    from app.database import db

    monkeypatch.setattr(db, "get_settings", lambda: {"global_trimmer_concurrency": 3})
    monkeypatch.setattr(batch_worker, "_executor", object())
    monkeypatch.setattr(admission, "capacity", lambda: 3)
    monkeypatch.setattr(batch_worker, "_effective_worker_limit", lambda *_args: 3)
    monkeypatch.setattr(multipc, "configuration", lambda: {"mode": "folder", "folder": "Z:/shared", "manifest": {"cluster_id": "c"}})
    monkeypatch.setattr(analysis_slot_leases, "status", lambda _cfg: {
        "mode": "folder", "enforced": True, "capacity": 3, "active_slots": 3,
        "free_slots": 0, "slots": [],
    })
    reasons = []
    monkeypatch.setattr(batch_worker, "_annotate_capacity_wait", reasons.append)
    assert batch_worker._dispatch_once() == 0
    assert reasons and "Tiga slot analisis cluster sedang digunakan" in reasons[-1]
