from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from app.core.uaip import artifacts, datasets, provisioning, store


def _use_database(monkeypatch, tmp_path: Path) -> Path:
    original_config = provisioning.config
    monkeypatch.setattr(provisioning, "config", lambda: {**original_config(), "execution_mode": "api_orchestrator"})
    db_path = tmp_path / "uaip.sqlite3"
    monkeypatch.setenv("DVP_UAIP_DB", str(db_path))
    monkeypatch.setenv("DVP_DATA_DIR", str(tmp_path / "data"))
    store.init_db()
    return db_path


def test_dataset_schema_migrates_legacy_single_primary_key(monkeypatch, tmp_path):
    db_path = tmp_path / "uaip.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute("""CREATE TABLE uaip_datasets (
        dataset_id TEXT PRIMARY KEY, name TEXT NOT NULL,
        version TEXT NOT NULL DEFAULT 'unversioned', status TEXT NOT NULL,
        license TEXT, source_url TEXT, metadata_json TEXT NOT NULL DEFAULT '{}', updated_at REAL NOT NULL
    )""")
    con.execute("INSERT INTO uaip_datasets VALUES(?,?,?,?,?,?,?,?)",
                ("legacy", "Legacy dataset", "v1", "registered", "MIT", None, "{}", 1.0))
    con.commit()
    con.close()
    monkeypatch.setenv("DVP_UAIP_DB", str(db_path))
    monkeypatch.setenv("DVP_DATA_DIR", str(tmp_path / "data"))

    store.init_db()
    info = sqlite3.connect(db_path).execute("PRAGMA table_info(uaip_datasets)").fetchall()
    primary_key = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
    assert primary_key == ["dataset_id", "version"]
    assert next(row for row in datasets.list_datasets() if row["dataset_id"] == "legacy")["version"] == "v1"


def test_dataset_registry_keeps_multiple_immutable_versions(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    datasets.register_dataset("testset", "Test dataset", "v1", "MIT", None, {"split": "train"})
    datasets.register_dataset("testset", "Test dataset", "v2", "MIT", None, {"split": "validation"})
    versions = {row["version"] for row in datasets.list_datasets() if row["dataset_id"] == "testset"}
    assert versions == {"v1", "v2"}


def test_artifact_dependencies_are_acyclic(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    files = tmp_path / "files"
    files.mkdir()
    a_path, b_path = files / "a.json", files / "b.json"
    a_path.write_text(json.dumps({"a": 1}), encoding="utf-8")
    b_path.write_text(json.dumps({"b": 1}), encoding="utf-8")
    a_id = artifacts.register_file(a_path, "test-a", copy_into_store=False)["artifact_id"]
    b_id = artifacts.register_file(b_path, "test-b", copy_into_store=False)["artifact_id"]
    artifacts.add_dependency(a_id, b_id)
    with pytest.raises(ValueError, match="siklus"):
        artifacts.add_dependency(b_id, a_id)
    assert len(artifacts.dependencies(a_id)) == 1


def test_zip_extractor_rejects_path_traversal(tmp_path):
    archive = tmp_path / "malicious.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escaped.txt", "unsafe")
    with pytest.raises(RuntimeError, match="path traversal"):
        provisioning._safe_extract_zip(archive, tmp_path / "extract", max_unpacked=1024)
    assert not (tmp_path / "escaped.txt").exists()


def test_provisioning_download_refuses_non_https(tmp_path):
    with pytest.raises(ValueError, match="HTTPS"):
        provisioning._download_file("http://example.invalid/model.bin", tmp_path / "model.bin", "test")


def test_manifest_is_idempotently_registered(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    first = provisioning.sync_manifest()
    second = provisioning.sync_manifest()
    assert first == second
    assert len(provisioning.list_items()) == first
    assert first >= 10


def test_orchestrator_can_append_serialized_tasks_to_live_job(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    from app.core.uaip.orchestrator import GlobalOrchestrator
    orchestrator = GlobalOrchestrator()
    orchestrator.register_handler("test.noop", lambda payload: {"ok": True})
    job = orchestrator.create_job("test", "Live job", [
        {"task_key": "first", "handler": "test.noop", "worker_pool": "io"},
    ])
    updated = orchestrator.append_tasks(job["job_id"], [
        {"task_key": "second", "handler": "test.noop", "worker_pool": "io"},
        {"task_key": "third", "handler": "test.noop", "worker_pool": "io"},
    ])
    by_key = {task["task_key"]: task for task in updated["tasks"]}
    assert by_key["second"]["depends_on"] == ["first"]
    assert by_key["third"]["depends_on"] == ["second"]
    assert updated["status"] == "queued"
    orchestrator.stop()


def test_retry_item_appends_to_existing_provisioning_job_without_duplicate_work(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    from app.core.uaip.orchestrator import GlobalOrchestrator
    orchestrator = GlobalOrchestrator()
    provisioning.register_handler(orchestrator)
    initial = provisioning.ensure_provisioning_job(orchestrator)
    assert initial and initial["tasks"]
    target = "onnx_runtime_cpu"
    with store.connect() as con:
        con.execute("UPDATE uaip_tasks SET status='succeeded' WHERE job_id=? AND task_key=?",
                    (initial["job_id"], target))
        con.execute("UPDATE uaip_provisioning_items SET state='failed',phase='failed_retryable' WHERE item_id=?", (target,))
    updated = provisioning.retry_item(orchestrator, target)
    assert updated["job_id"] == initial["job_id"]
    retry_tasks = [task for task in updated["tasks"] if task["payload"].get("item_id") == target]
    assert len(retry_tasks) == 2
    retry_task = max(retry_tasks, key=lambda task: task["task_key"])
    assert retry_task["task_key"].startswith(target + "__retry_")
    assert retry_task["depends_on"]
    # Optional comparison model is not automatically queued under the new light profile.
    assert sum(task["payload"].get("item_id") == "rfdetr_small" for task in updated["tasks"]) == 0
    assert sum(task["payload"].get("item_id") == "yolox_s_baseline" for task in updated["tasks"]) == 1
    orchestrator.stop()


def test_yolo11_agpl_candidate_is_manifested_after_training_runtime():
    manifest = provisioning.manifest()
    by_id = {item["item_id"]: item for item in manifest["items"]}
    assert "transformers" in by_id["training_tools"]["environment"]["imports"]
    assert by_id["yolo11_runtime"]["environment"]["system_site_packages"] is True
    assert "ultralytics==8.4.220" in by_id["yolo11_runtime"]["environment"]["no_deps_packages"]
    assert by_id["yolo11n_agpl"]["kind"] == "yolo11_model"
    assert by_id["yolo11n_agpl"]["requires_item"] == "yolo11_runtime"
    assert by_id["yolo11n_agpl"]["license_profile"] == "agpl_compatible"


def test_yolo11_agpl_profile_is_checked_before_install(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    config_path = tmp_path / "provisioning.json"
    config_path.write_text(json.dumps({"automatic_provisioning": True, "allow_agpl_models": False}), encoding="utf-8")
    monkeypatch.setattr(provisioning, "CONFIG_PATH", config_path)
    result = provisioning._execute_item({"item_id": "yolo11n_agpl"})
    row = next(item for item in provisioning.list_items() if item["item_id"] == "yolo11n_agpl")
    assert result["state"] == "blocked_license"
    assert row["state"] == "blocked_license"


def test_retry_running_component_does_not_enqueue_duplicate(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    from app.core.uaip.orchestrator import GlobalOrchestrator
    orchestrator = GlobalOrchestrator()
    provisioning.sync_manifest()
    with store.connect() as con:
        con.execute("UPDATE uaip_provisioning_items SET state='running' WHERE item_id='onnx_runtime_cpu'")
    result = provisioning.retry_item(orchestrator, "onnx_runtime_cpu")
    assert result["state"] == "running"
    assert "duplikat" in result["message"]
    assert orchestrator.list_jobs(10) == []
    orchestrator.stop()


def test_restart_health_probe_reuses_ready_component(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    monkeypatch.setattr(provisioning, "manifest", lambda: {"manifest_version": 1, "items": [
        {"item_id": "health-only", "title": "Health only", "kind": "unknown", "automatic": True}
    ]})
    provisioning.sync_manifest()
    with store.connect() as con:
        con.execute("UPDATE uaip_provisioning_items SET state='ready',progress=100 WHERE item_id='health-only'")
    seen = []
    monkeypatch.setattr(provisioning, "_probe_ready_item", lambda item: (seen.append(item["item_id"]) or True, None))
    from app.core.uaip.orchestrator import GlobalOrchestrator
    orchestrator = GlobalOrchestrator()
    assert provisioning.ensure_provisioning_job(orchestrator) is None
    assert seen == ["health-only"]
    assert orchestrator.list_jobs(10) == []
    orchestrator.stop()


def test_restart_health_probe_marks_missing_ready_component_for_repair(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    monkeypatch.setattr(provisioning, "manifest", lambda: {"manifest_version": 1, "items": [
        {"item_id": "health-only", "title": "Health only", "kind": "unknown", "automatic": True,
         "worker_pool": "io"}
    ]})
    provisioning.sync_manifest()
    with store.connect() as con:
        con.execute("UPDATE uaip_provisioning_items SET state='ready',progress=100 WHERE item_id='health-only'")
    monkeypatch.setattr(provisioning, "_probe_ready_item", lambda item: (False, "marker missing"))
    from app.core.uaip.orchestrator import GlobalOrchestrator
    orchestrator = GlobalOrchestrator()
    job = provisioning.ensure_provisioning_job(orchestrator)
    assert job and any(task["payload"].get("item_id") == "health-only" for task in job["tasks"])
    row = next(x for x in provisioning.list_items() if x["item_id"] == "health-only")
    assert row["state"] == "degraded"
    assert row["phase"] == "restart_health_probe_failed"
    orchestrator.stop()


def test_download_resumes_existing_partial_file_and_reuses_verified_target(monkeypatch, tmp_path):
    _use_database(monkeypatch, tmp_path)
    target = tmp_path / "cache" / "archive.bin"
    target.parent.mkdir(parents=True)
    part = target.with_name(target.name + ".part")
    part.write_bytes(b"abc")
    sidecar = target.with_name(target.name + ".part.json")
    sidecar.write_text(json.dumps({"url": "https://public.example/archive.bin", "etag": "etag-1"}), encoding="utf-8")

    class FakeResponse:
        status = 206
        headers = {"Content-Length": "3", "ETag": "etag-1", "Content-Range": "bytes 3-5/6"}
        def __init__(self): self.payload = [b"def", b""]
        def read(self, size=-1): return self.payload.pop(0)
        def close(self): pass
        def __enter__(self): return self
        def __exit__(self, *args): self.close()
        def getcode(self): return self.status

    captured = {}
    def fake_urlopen(request, timeout=45):
        captured["headers"] = dict(request.header_items())
        return FakeResponse()
    monkeypatch.setattr(provisioning.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(provisioning, "_disk_free", lambda path: 20 * 1024**3)
    result = provisioning._download_file("https://public.example/archive.bin", target, "resume-test", minimum_bytes=6)
    assert captured["headers"].get("Range") == "bytes=3-"
    assert target.read_bytes() == b"abcdef"
    assert result["size_bytes"] == 6

    def should_not_download(*args, **kwargs):
        raise AssertionError("verified file should be reused")
    monkeypatch.setattr(provisioning.urllib.request, "urlopen", should_not_download)
    reused = provisioning._download_file("https://public.example/archive.bin", target, "resume-test", minimum_bytes=6)
    assert reused["reused"] is True

@pytest.mark.parametrize(
    "item_id,runtime_id,ready_relative,asset_name",
    [
        ("paddle_ocr_runtime", "paddle", Path("paddleocr/english/ready.json"), "en_PP-OCRv6_rec.pdiparams"),
    ],
)
def test_restart_health_probe_requires_both_runtime_and_pretrained_assets(
    monkeypatch, tmp_path, item_id, runtime_id, ready_relative, asset_name
):
    _use_database(monkeypatch, tmp_path)
    runtimes = tmp_path / "runtimes"
    models_root = tmp_path / "models"
    env = runtimes / runtime_id
    python = env / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("python-placeholder", encoding="utf-8")
    spec = {"runtime_id": runtime_id, "packages": [], "imports": ["fake_module"]}
    import hashlib
    expected = hashlib.sha256(store.json_dump({
        "packages": [], "imports": ["fake_module"], "runtime": "current", "preinstall": [],
        "index_url": "https://pypi.org/simple", "extra_index_urls": [], "no_deps_packages": [],
        "system_site_packages": False, "use_shared_torch": False,
    }).encode("utf-8")).hexdigest()
    (env / ".uaip-provision-ready.json").write_text(json.dumps({"spec_hash": expected}), encoding="utf-8")
    monkeypatch.setattr(provisioning, "runtime_root", lambda: runtimes)
    monkeypatch.setattr(provisioning, "model_root", lambda: models_root)
    monkeypatch.setattr(provisioning, "_probe_environment", lambda *args, **kwargs: (True, None))

    asset = models_root / "assets" / asset_name
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"validated-model-weights")
    ready = models_root / ready_relative
    ready.parent.mkdir(parents=True, exist_ok=True)
    ready.write_text(json.dumps({"self_test": "passed", "pretrained_files": [
        {"path": str(asset), "sha256": provisioning._sha256(asset)}]}), encoding="utf-8")

    manifest_item = {"item_id": item_id, "kind": "python_environment", "environment": spec}
    healthy, reason = provisioning._probe_ready_item(manifest_item)
    assert healthy, reason
    asset.unlink()
    healthy, reason = provisioning._probe_ready_item(manifest_item)
    assert not healthy
    assert "checkpoint" in str(reason).lower() or "assets" in str(reason).lower()


def test_execution_with_minimum_disk_gate_initializes_kind_and_checks_all_storage_roots(monkeypatch, tmp_path):
    from types import SimpleNamespace
    _use_database(monkeypatch, tmp_path)
    runtime = tmp_path / "runtime-volume" / "envs"
    cache = tmp_path / "cache-volume" / "cache"
    runtime.mkdir(parents=True)
    cache.mkdir(parents=True)
    item = {
        "item_id": "disk-gated-environment", "title": "Disk-gated test runtime",
        "kind": "python_environment", "automatic": True, "worker_pool": "io",
        "min_free_disk_gb": 0.01,
        "environment": {"runtime_id": "test", "packages": [], "imports": []},
    }
    monkeypatch.setattr(provisioning, "manifest", lambda: {"manifest_version": 1, "items": [item]})
    monkeypatch.setattr(provisioning, "config", lambda: {"offline_mode": False, "allow_agpl_models": True})
    monkeypatch.setattr(provisioning, "runtime_root", lambda: runtime)
    monkeypatch.setattr(provisioning, "cache_root", lambda: cache)
    checked = []
    monkeypatch.setattr(provisioning.shutil, "disk_usage", lambda path: (checked.append(Path(path)) or SimpleNamespace(free=20 * 1024**3, total=40 * 1024**3, used=20 * 1024**3)))
    monkeypatch.setattr(provisioning, "_run_model_package", lambda item_id, spec: {"state": "ready", "test": True})

    result = provisioning._execute_item({"item_id": item["item_id"]})
    assert result["state"] == "ready"
    assert runtime in checked
    assert cache in checked


def test_zip_extractor_reuses_complete_tree_and_repairs_partial_tree(tmp_path):
    archive = tmp_path / "annotations.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("annotations/instances.json", '{"images": [], "annotations": []}')
        zf.writestr("annotations/categories.json", '[{"id": 1}]')
    destination = tmp_path / "managed" / "annotations"

    first = provisioning._safe_extract_zip(archive, destination, max_unpacked=1024 * 1024)
    assert first["reused"] is False
    assert first["files"] == 2
    assert (destination / "annotations" / "instances.json").is_file()

    reused = provisioning._safe_extract_zip(archive, destination, max_unpacked=1024 * 1024)
    assert reused["reused"] is True

    (destination / "annotations" / "instances.json").unlink()
    repaired = provisioning._safe_extract_zip(archive, destination, max_unpacked=1024 * 1024)
    assert repaired["reused"] is False
    assert repaired["files"] == 2
    assert (destination / "annotations" / "instances.json").is_file()


def test_download_rejects_https_url_that_redirects_to_http(monkeypatch, tmp_path):
    class RedirectedResponse:
        status = 200
        headers = {"Content-Length": "16"}
        closed = False
        def geturl(self): return "http://insecure.example/model.bin"
        def close(self): self.closed = True
        def read(self, size=-1): return b""

    response = RedirectedResponse()
    monkeypatch.setattr(provisioning.urllib.request, "urlopen", lambda *args, **kwargs: response)
    with pytest.raises(RuntimeError, match="keluar dari HTTPS"):
        provisioning._download_file("https://public.example/model.bin", tmp_path / "model.bin", "redirect-test")
    assert response.closed is True


def test_ollama_bootstrap_lock_prevents_concurrent_pull(tmp_path, monkeypatch):
    import importlib.util
    script = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "bootstrap_uaip.py"
    spec = importlib.util.spec_from_file_location("uaip_bootstrap_lock_test", script)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATUS", tmp_path / "models" / "ollama_status.json")
    with module.single_instance_lock() as first:
        assert first is True
        with module.single_instance_lock() as second:
            assert second is False
    with module.single_instance_lock() as after_release:
        assert after_release is True
