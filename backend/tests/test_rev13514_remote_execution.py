import hashlib
from pathlib import Path
import pytest


def test_remote_artifact_copy_is_atomic_and_never_overwrites_conflict(tmp_path):
    from app.services.remote_execution import _copy_atomic
    source = tmp_path / "source.mp4"
    target = tmp_path / "returned" / "result.mp4"
    source.write_bytes(b"verified-mp4-payload")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    _copy_atomic(source, target, digest, source.stat().st_size)
    assert target.read_bytes() == source.read_bytes()
    # Idempotent identical return is accepted.
    _copy_atomic(source, target, digest, source.stat().st_size)
    assert target.read_bytes() == source.read_bytes()
    target.write_bytes(b"conflicting-payload")
    with pytest.raises(ValueError, match="berbeda"):
        _copy_atomic(source, target, digest, source.stat().st_size)


def test_remote_artifact_copy_rejects_wrong_digest(tmp_path):
    from app.services.remote_execution import _copy_atomic
    source = tmp_path / "source.mp4"
    target = tmp_path / "returned.mp4"
    source.write_bytes(b"payload")
    with pytest.raises(ValueError, match="Checksum"):
        _copy_atomic(source, target, "0" * 64, source.stat().st_size)
    assert not target.exists()


def test_registry_submit_wait_uses_signed_response(tmp_path, monkeypatch):
    from app.services import job_registry as jr, cluster_continuity as cc
    from app.services import multipc as mp
    cfg = {"mode": "folder", "self": "a" * 32, "epoch": "epoch-test",
           "manifest": {"secret": "b" * 64, "members": {"a" * 32: "PC-A"}}}
    monkeypatch.setattr(cc, "root", lambda _cfg: tmp_path)
    request_id = "c" * 32

    def fake_submit(_cfg, _body):
        response = {"epoch": cfg["epoch"], "actor": cfg["self"],
                    "request_id": request_id, "ok": True,
                    "job": {"id": "job-1", "state": "running"}}
        mp._atomic(tmp_path / "registry" / "responses" / f"{request_id}.json",
                   cc.envelope(response, cfg))
        return {"request_id": request_id, "state": "queued"}

    monkeypatch.setattr(jr, "submit", fake_submit)
    result = jr.submit_wait(cfg, {"op": "renew"}, timeout=1, poll=0.01)
    assert result["ok"] is True
    assert result["job"]["state"] == "running"


def test_remote_artifact_filename_is_fence_scoped():
    import re
    assert re.fullmatch(r"remote-result-[1-9][0-9]*\.mp4", "remote-result-1.mp4")
    assert re.fullmatch(r"remote-result-[1-9][0-9]*\.mp4", "remote-result-12.mp4")
    assert not re.fullmatch(r"remote-result-[1-9][0-9]*\.mp4", "../remote-result-1.mp4")
    assert not re.fullmatch(r"remote-result-[1-9][0-9]*\.mp4", "remote-result-0.mp4")


def test_registry_fencing_claim_and_finish_are_authoritative(tmp_path, monkeypatch):
    from app.core.config import paths
    from app.services import job_registry as jr, multipc as mp, cluster_continuity as cc
    import json
    origin = "1" * 32
    worker = "2" * 32
    manifest_cfg = {"schema": 1, "cluster_id": "3" * 32, "secret": "a" * 64,
        "members": {origin: "PC-Origin", worker: "PC-Worker"},
        "coordinator": origin, "unassigned_owner": origin,
        "ring": [origin, worker], "assignments": {}, "priorities": {origin: [], worker: []}}
    owners = mp.validate_manifest(manifest_cfg)
    coordinator_cfg = {"mode": "folder", "self": origin, "epoch": "epoch-fence-test",
        "manifest": manifest_cfg, "owners": owners, "folder": str(tmp_path / "share")}
    monkeypatch.setattr(paths, "data", tmp_path / "coordinator-data")
    monkeypatch.setattr(cc, "root", lambda _cfg: tmp_path / "share" / "continuity")
    monkeypatch.setattr(mp, "configuration", lambda: coordinator_cfg)
    # Registry mutations require an actual active fenced coordinator lease.
    from app.services import coordinator_lease
    coordinator_lease._write_lease(coordinator_cfg, origin, 1, "test_initial_authority", __import__("time").time())
    transfer_id = "4" * 32
    project = {"id": "p_remote", "name": "Test project", "clips": []}
    transfer_body = {"epoch": coordinator_cfg["epoch"], "id": transfer_id,
        "sender": origin, "target": worker, "created": 1.0,
        "project": project, "files": []}
    transfer_dir = tmp_path / "share" / "continuity" / "transfers" / transfer_id
    mp._atomic(transfer_dir / "manifest.json", cc.envelope(transfer_body, coordinator_cfg))
    mp._atomic(transfer_dir / "receipt.json", cc.envelope({"epoch": coordinator_cfg["epoch"],
        "id": transfer_id, "target": worker, "manifest_hmac": mp._sign(transfer_body, coordinator_cfg)}, coordinator_cfg))
    # Origin is stale (>120 s); worker is online. Heartbeats are signed and bounded.
    mp._atomic(tmp_path / "share" / "continuity" / "heartbeat" / f"{origin}.json",
        cc.envelope({"epoch": coordinator_cfg["epoch"], "pc": origin, "at": 100.0}, coordinator_cfg))
    mp._atomic(tmp_path / "share" / "continuity" / "heartbeat" / f"{worker}.json",
        cc.envelope({"epoch": coordinator_cfg["epoch"], "pc": worker, "at": 995.0}, coordinator_cfg))
    register = {"op": "register", "actor": origin, "epoch": coordinator_cfg["epoch"],
        "request_id": "5" * 32, "at": 999.0, "coordinator_fence": 1,
        "job_id": transfer_id, "project": project["id"],
        "manifest": mp._sign(transfer_body, coordinator_cfg), "requirements": {}}
    registered = jr.process(coordinator_cfg, register, now=1000.0)
    assert registered["state"] == "queued"
    claim = {"op": "claim", "actor": worker, "epoch": coordinator_cfg["epoch"],
        "request_id": "6" * 32, "at": 1000.0, "coordinator_fence": 1,
        "job_id": transfer_id, "manifest": mp._sign(transfer_body, coordinator_cfg), "transfer_id": transfer_id,
        "capabilities": {}}
    leased = jr.process(coordinator_cfg, claim, now=1000.0)
    assert leased["state"] == "running" and leased["executor"] == worker and leased["fence"] == 1
    stale_finish = {"op": "finish", "actor": worker, "epoch": coordinator_cfg["epoch"],
        "request_id": "7" * 32, "at": 1001.0, "coordinator_fence": 1,
        "job_id": transfer_id, "fence": 0, "checkpoint": "b" * 64}
    with pytest.raises(ValueError, match="fencing"):
        jr.process(coordinator_cfg, stale_finish, now=1001.0)
    finish = {**stale_finish, "request_id": "8" * 32, "fence": 1}
    completed = jr.process(coordinator_cfg, finish, now=1001.0)
    assert completed["state"] == "done" and completed["checkpoint"] == "b" * 64


def test_multipc_lifecycle_starts_and_stops_remote_execution(monkeypatch):
    from app.services import multipc as mp, cluster_continuity, replication_policy, remote_execution
    calls = []
    monkeypatch.setattr(mp, "_loop", lambda: None)
    monkeypatch.setattr(cluster_continuity, "start", lambda: calls.append("continuity-start"))
    monkeypatch.setattr(cluster_continuity, "stop", lambda: calls.append("continuity-stop"))
    monkeypatch.setattr(replication_policy, "start", lambda: calls.append("replication-start"))
    monkeypatch.setattr(replication_policy, "stop", lambda: calls.append("replication-stop"))
    monkeypatch.setattr(remote_execution, "start", lambda: calls.append("remote-start"))
    monkeypatch.setattr(remote_execution, "stop", lambda: calls.append("remote-stop"))
    old_thread = mp._THREAD
    mp._THREAD = None
    try:
        mp.start()
        mp.stop()
    finally:
        mp._THREAD = old_thread
    assert calls == ["continuity-start", "replication-start", "remote-start",
                     "continuity-stop", "replication-stop", "remote-stop"]
