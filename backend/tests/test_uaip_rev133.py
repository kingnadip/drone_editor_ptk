from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path


def _backend_on_path():
    import sys
    root = Path(__file__).resolve().parents[2]
    backend = root / "backend"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))


def test_nonroad_transport_classes_remain_supported():
    _backend_on_path()
    from app.services.shared_ai.canonical_vehicle_taxonomy import (
        is_non_road_transport, is_road_user, normalize_class_label, label_from_class_id,
    )

    for label in ("train", "airplane", "plane", "boat", "ship"):
        canonical = normalize_class_label(label)
        assert is_non_road_transport(canonical), label
        assert not is_road_user(canonical), label
    assert label_from_class_id(4) == "airplane"
    assert label_from_class_id(6) == "train"
    assert label_from_class_id(8) == "boat"


def test_transport_ontology_marks_nonroad_context_only():
    _backend_on_path()
    from app.services.shared_ai.canonical_vehicle_taxonomy import ontology_payload

    payload = ontology_payload()
    assert payload["policy"]["non_road_transport_is_supported"] is True
    rows = {row["name"]: row for row in payload["classes"]}
    for label in ("train", "airplane", "boat", "ship"):
        assert label in rows
        assert rows[label]["traffic_countable"] is False
        assert rows[label]["group"] == "non_road_transport"


def test_artifact_store_is_content_addressed(tmp_path, monkeypatch):
    _backend_on_path()
    monkeypatch.setenv("DVP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DVP_UAIP_DB", str(tmp_path / "uaip.sqlite3"))
    from app.core.uaip import store, artifacts

    store.init_db()
    source = tmp_path / "input.bin"
    source.write_bytes(b"UAIP Rev133 artifact contract")
    row = artifacts.register_file(source, "test_artifact", metadata={"test": True})
    assert row["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert Path(row["path"]).is_file()
    assert artifacts.verify_artifacts()["valid"] == 1


def test_orchestrator_runs_persistent_dag_and_rejects_cycles(tmp_path, monkeypatch):
    _backend_on_path()
    monkeypatch.setenv("DVP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DVP_UAIP_DB", str(tmp_path / "uaip.sqlite3"))
    from app.core.uaip.orchestrator import GlobalOrchestrator, WorkflowError

    orchestrator = GlobalOrchestrator()
    orchestrator.register_handler("test.echo", lambda payload: {"value": payload.get("value")})
    try:
        try:
            orchestrator.create_job("cycle", "cycle", [
                {"task_key": "a", "handler": "test.echo", "depends_on": ["b"]},
                {"task_key": "b", "handler": "test.echo", "depends_on": ["a"]},
            ])
            raise AssertionError("DAG cycle harus ditolak")
        except WorkflowError:
            pass

        job = orchestrator.create_job("test_dag", "Test DAG", [
            {"task_key": "first", "handler": "test.echo", "worker_pool": "io", "payload": {"value": 1}},
            {"task_key": "second", "handler": "test.echo", "worker_pool": "cpu", "depends_on": ["first"], "payload": {"value": 2}},
        ])
        orchestrator.start()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            current = orchestrator.get_job(job["job_id"])
            if current["status"] in {"succeeded", "failed", "partially_succeeded"}:
                break
            time.sleep(0.1)
        assert current["status"] == "succeeded", current
        assert [task["status"] for task in current["tasks"]] == ["succeeded", "succeeded"]
    finally:
        orchestrator.stop()


def test_model_catalog_keeps_all_requested_transport_and_ai_families(tmp_path, monkeypatch):
    _backend_on_path()
    monkeypatch.setenv("DVP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DVP_UAIP_DB", str(tmp_path / "uaip.sqlite3"))
    from app.core.uaip.models import list_models
    from app.core.uaip.datasets import list_datasets

    model_ids = {row["model_id"] for row in list_models()}
    assert {"opencv_zoo_yolox_s", "sam2", "moondream_vision"}.issubset(model_ids)
    dataset_ids = {row["dataset_id"] for row in list_datasets()}
    assert {"coco"}.issubset(dataset_ids)
    assert not {"visdrone_det", "visdrone_mot", "uavdt", "uavid", "dota", "hagdavs_aerial_dataset", "drone_road_aerial_dataset", "uav_road_vehicles_voc", "indonesia_drone_local"}.intersection(dataset_ids)
