from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.uaip import provisioning, store


def _prepare(monkeypatch, tmp_path: Path):
    original_config = provisioning.config
    monkeypatch.setattr(provisioning, "config", lambda: {**original_config(), "execution_mode": "api_orchestrator"})
    data = tmp_path / "persistent-data"
    data.mkdir()
    monkeypatch.setenv("DVP_DATA_DIR", str(data))
    monkeypatch.setenv("DVP_UAIP_DB", str(data / "database" / "uaip.sqlite3"))
    store.init_db()
    provisioning.sync_manifest()
    return data


def test_operator_profile_persists_outside_release_and_enables_torch(monkeypatch, tmp_path):
    data = _prepare(monkeypatch, tmp_path)
    calls = {}

    def fake_ensure(orchestrator=None, *, retry_failed=False, include_item_ids=None, check_ready=True):
        calls.update(retry_failed=retry_failed, include_item_ids=set(include_item_ids or set()))
        return {"job_id": "job-test", "status": "queued"}

    monkeypatch.setattr(provisioning, "ensure_provisioning_job", fake_ensure)
    result = provisioning.enable_operator_profile("temporal_vision")

    assert result["state"] == "scheduled"
    assert calls["retry_failed"] is True
    assert calls["include_item_ids"] == {"torch_mobile_s3d", "s3d_temporal_checkpoint"}
    prefs_path = data / "uaip" / "operator_provisioning.json"
    prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert set(prefs["enabled_item_ids"]) >= {"torch_mobile_s3d", "s3d_temporal_checkpoint"}
    assert "temporal_vision" in prefs["enabled_profiles"]
    assert provisioning._light_policy(
        {"item_id": "torch_mobile_s3d"}, {"lightweight_production_profile": True, "optional_provisioning_enabled": []}
    ) is None


def test_s3d_operator_profile_expands_torch_dependency(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    calls = {}
    monkeypatch.setattr(provisioning, "ensure_provisioning_job",
                        lambda orchestrator=None, **kwargs: calls.update(kwargs) or {"job_id": "job-s3d"})
    result = provisioning.enable_operator_profile("temporal_vision")
    assert "torch_mobile_s3d" in result["selected_item_ids"]
    assert "s3d_temporal_checkpoint" in result["selected_item_ids"]
    spec = {x["item_id"]: x for x in provisioning.manifest()["items"]}
    assert spec["s3d_temporal_checkpoint"]["requires_item"] == "torch_mobile_s3d"


def test_training_profile_expands_shared_torch_dependency(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    calls = {}
    monkeypatch.setattr(provisioning, "ensure_provisioning_job",
                        lambda orchestrator=None, **kwargs: calls.update(kwargs) or {"job_id": "job-training"})
    result = provisioning.enable_operator_profile("training")
    assert set(result["dependency_item_ids"]) == {"torch_mobile_s3d"}
    assert calls["include_item_ids"] == {"training_tools", "torch_mobile_s3d"}


def test_agpl_profile_requires_explicit_ack_before_persisting(monkeypatch, tmp_path):
    data = _prepare(monkeypatch, tmp_path)
    with pytest.raises(PermissionError, match="AGPL-3.0"):
        provisioning.enable_operator_profile("yolo11", acknowledge_agpl=False)
    prefs_path = data / "uaip" / "operator_provisioning.json"
    assert not prefs_path.exists()


def test_agpl_ack_is_recorded_for_yolo11(monkeypatch, tmp_path):
    data = _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(provisioning, "ensure_provisioning_job", lambda *a, **kw: {"job_id": "job-yolo"})
    result = provisioning.enable_operator_profile("yolo11", acknowledge_agpl=True)
    assert set(result["agpl_acknowledged_item_ids"]) == {"yolo11_runtime", "yolo11n_agpl"}
    prefs = json.loads((data / "uaip" / "operator_provisioning.json").read_text(encoding="utf-8"))
    assert prefs["license_acknowledgements"]["yolo11n_agpl"]["explicit_operator_acknowledgement"] is True


def test_full_profile_contains_manifest_but_does_not_bypass_agpl_gate(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    catalog = provisioning.operator_profile_catalog()
    full = next(x for x in catalog["profiles"] if x["profile"] == "full")
    assert set(full["item_ids"]) == {x["item_id"] for x in provisioning.manifest()["items"]}
    assert full["requires_agpl_acknowledgement"] is True
    with pytest.raises(PermissionError):
        provisioning.enable_operator_profile("full", acknowledge_agpl=False)


def test_operator_profile_rejects_unknown_component_profile(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="tidak dikenal"):
        provisioning.enable_operator_profile("download-everything-now")


def test_operator_setup_route_exposes_profiles_and_queues_through_unified_backend(monkeypatch):
    from app.api import routes_uaip

    monkeypatch.setattr(routes_uaip.provisioning, "operator_profile_catalog",
                        lambda: {"profiles": [{"profile": "temporal_vision"}]})
    monkeypatch.setattr(routes_uaip.provisioning, "config", lambda: {"execution_mode": "api_orchestrator"})
    assert routes_uaip.provisioning_profiles()["profiles"][0]["profile"] == "temporal_vision"

    captured = {}
    monkeypatch.setattr(routes_uaip, "get_orchestrator", lambda: "shared-orchestrator")
    monkeypatch.setattr(routes_uaip.provisioning, "enable_operator_profile",
                        lambda profile, acknowledge_agpl=False, orchestrator=None: captured.update(
                            profile=profile, acknowledge_agpl=acknowledge_agpl,
                            orchestrator=orchestrator) or {"state": "scheduled"})
    response = routes_uaip.start_operator_provisioning(
        routes_uaip.OperatorProvisioningRequest(profile="temporal_vision"))
    assert response["state"] == "scheduled"
    assert captured == {"profile": "temporal_vision", "acknowledge_agpl": False,
                        "orchestrator": "shared-orchestrator"}


def test_operator_setup_route_returns_license_gate_as_forbidden(monkeypatch):
    from app.api import routes_uaip
    from fastapi import HTTPException

    monkeypatch.setattr(routes_uaip, "get_orchestrator", lambda: object())
    def deny(*_args, **_kwargs):
        raise PermissionError("AGPL-3.0 acknowledgement required")
    monkeypatch.setattr(routes_uaip.provisioning, "enable_operator_profile", deny)
    with pytest.raises(HTTPException) as error:
        routes_uaip.start_operator_provisioning(
            routes_uaip.OperatorProvisioningRequest(profile="yolo11"))
    assert error.value.status_code == 403
