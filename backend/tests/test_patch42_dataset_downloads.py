from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from app.core.config import paths
from app.services import dataset_manager as dm
from app.services import dataset_downloader as dd


def _set_data_root(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "data", tmp_path / "data")
    monkeypatch.setattr(paths, "exports", tmp_path / "data" / "exports")
    monkeypatch.setattr(paths, "compiler_results", tmp_path / "data" / "compiler" / "results")
    monkeypatch.setattr(paths, "trimmer_results", tmp_path / "data" / "trimmer" / "results")
    (paths.data / "exports").mkdir(parents=True, exist_ok=True)


def _make_bundle_files(dataset_id="mini_bundle", version="1_0"):
    base = dm.root() / "incoming" / dataset_id / version / "assets"
    base.mkdir(parents=True, exist_ok=True)
    archive = base / "frames.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("dataset/README.txt", "drone sample")
        zf.writestr("dataset/images/train/a.jpg", b"image-data")
    annotation = base / "annotations.json"
    annotation.write_text('{"images": [], "annotations": []}', encoding="utf-8")
    return archive, annotation


def test_download_bundle_register_verify_extract_and_sidecar(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    archive, annotation = _make_bundle_files()
    row = dm.register_download_bundle({
        "dataset_id": "mini_bundle", "name": "Mini Bundle", "version": "1_0",
        "license": "CC BY 4.0", "license_status": "unknown", "source_url": "https://example.test/dataset",
        "category": "object_detection",
    }, [
        {"path": str(archive), "name": archive.name, "kind": "archive"},
        {"path": str(annotation), "name": annotation.name, "kind": "file"},
    ])
    assert row["status"] == "downloaded"
    assert len(row["download_assets"]) == 2
    verified = dm.verify_dataset("mini_bundle", "1_0")
    assert verified["status"] == "integrity_verified"
    assert verified["verification"]["entry_count"] == 2
    extracted = dm.extract_dataset("mini_bundle", "1_0")
    assert extracted["status"] == "extracted"
    root = Path(extracted["extraction_path"])
    assert (root / "dataset" / "README.txt").read_text() == "drone sample"
    assert (root / "metadata" / "annotations.json").is_file()
    assert extracted["extracted_files"] == 3


def test_bundle_verify_rejects_changed_asset(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    archive, annotation = _make_bundle_files("changed_bundle")
    row = dm.register_download_bundle({"dataset_id": "changed_bundle", "name": "Changed", "version": "1_0"}, [
        {"path": str(archive), "kind": "archive"}, {"path": str(annotation), "kind": "file"},
    ])
    annotation.write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="Ukuran aset|SHA-256 aset"):
        dm.verify_dataset("changed_bundle", "1_0")


def test_downloader_resolves_zenodo_assets_and_md5(monkeypatch):
    payload = {"files": [
        {"key": "UAVDT.zip", "size": 400, "checksum": "md5:" + "a" * 32,
         "links": {"content": "https://zenodo.org/api/records/1/files/UAVDT.zip/content"}},
        {"key": "extra.zip", "size": 999, "checksum": "md5:" + "b" * 32,
         "links": {"content": "https://zenodo.org/api/records/1/files/extra.zip/content"}},
    ]}
    monkeypatch.setattr(dd, "_http_json", lambda url: payload)
    rows = dd._resolve_zenodo(dd.SOURCES["uavdt_rights_pending"])
    assert [x["name"] for x in rows] == ["UAVDT.zip"]
    assert rows[0]["expected_md5"] == "a" * 32
    assert rows[0]["size_bytes"] == 400


def test_dataset_download_size_cap_blocks_over_10_gib(monkeypatch):
    monkeypatch.setattr(dd, "_resolve_zenodo", lambda spec: [{"name": "UAVDT.zip", "url": "https://zenodo.org/api/records/1/files/file.zip/content",
        "size_bytes": 10_000_000_000 + 1, "kind": "archive", "provider": "zenodo"}])
    with pytest.raises(RuntimeError, match="mencapai/melebihi batas otomatis 10 GB"):
        dd._resolve_assets("uavdt_rights_pending")


def test_http_download_resumes_from_partial_file(monkeypatch, tmp_path):
    target = tmp_path / "sample.zip"
    part = target.with_name(target.name + ".part")
    part.write_bytes(b"hello")
    captured = {}

    class Response:
        status = 206
        headers = {"Content-Range": "bytes 5-9/10"}
        def __init__(self): self.data = b"world"
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, size=-1):
            if not self.data: return b""
            value, self.data = self.data[:size], self.data[size:]
            return value
        def getcode(self): return 206

    def fake_urlopen(request, timeout=0):
        captured["range"] = request.get_header("Range")
        return Response()

    monkeypatch.setattr(dd, "urlopen", fake_urlopen)
    dd._download_http({"name": "sample.zip", "url": "https://zenodo.org/api/records/1/files/sample.zip/content", "size_bytes": 10}, target)
    assert captured["range"] == "bytes=5-"
    assert target.read_bytes() == b"helloworld"
    assert not part.exists()


def test_catalog_has_auto_and_manual_datasets(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    rows = dd.catalog_status()
    by_id = {x["dataset_id"]: x for x in rows}
    assert by_id["mobdrone_ccby"]["download"]["supported"] is True
    assert by_id["songdo_vision_2026_v2"]["download"]["supported"] is False
    assert "10 GB" in by_id["songdo_vision_2026_v2"]["download"]["manual_reason"]
    assert "dewil_rights_pending" in by_id
    assert "dut_vtuav_rights_pending" in by_id


def test_dataset_download_pipeline_download_register_verify_extract(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    catalog_row = next(x for x in dd._dataset_rows() if x["dataset_id"] == "uavdt_rights_pending")
    spec = dict(dd.SOURCES["uavdt_rights_pending"])
    assets = [{"name": "uavdt.zip", "url": "https://zenodo.org/api/records/1/files/uavdt.zip/content", "size_bytes": 100,
               "expected_md5": None, "kind": "archive", "provider": "zenodo"}]
    monkeypatch.setattr(dd, "_resolve_assets", lambda dataset_id: (spec, assets))
    def fake_download(asset, target, progress=None):
        with zipfile.ZipFile(target.with_name(target.name + ".part"), "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("UAVDT/README.txt", "tiny")
        target.with_name(target.name + ".part").replace(target)
    monkeypatch.setattr(dd, "_download_http", fake_download)
    row = dd.download_dataset("uavdt_rights_pending")
    assert row["status"] == "extracted"
    assert Path(row["extraction_path"], "UAVDT", "README.txt").read_text() == "tiny"
    assert row["license_status"] == "unknown"
    assert row["training_ready"] is False


def test_api_exposes_catalog_and_download_job_routes(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import routes_dataset_manager, routes_multipc
    _set_data_root(monkeypatch, tmp_path)
    app = FastAPI()
    app.include_router(routes_dataset_manager.router)
    app.dependency_overrides[routes_multipc.local_only] = lambda: None
    client = TestClient(app)
    catalog = client.get("/api/v2/dataset-manager/catalog")
    assert catalog.status_code == 200
    assert catalog.json()["max_auto_download_gb"] == 10
    assert len(catalog.json()["datasets"]) >= 15
    monkeypatch.setattr(dd, "start_download_job", lambda dataset_id: {"job_id": "a" * 32, "dataset_id": dataset_id, "status": "queued"})
    response = client.post("/api/v2/dataset-manager/catalog/mobdrone_ccby/download")
    assert response.status_code == 200
    assert response.json()["dataset_id"] == "mobdrone_ccby"


def test_visdrone_det_adapter_converts_annotations_to_yolo(tmp_path):
    from PIL import Image
    extraction = tmp_path / "visdrone"
    for split, folder in [("train", "VisDrone_DET_train/VisDrone2019-DET-train"),
                          ("val", "VisDrone_DET_val/VisDrone2019-DET-val"),
                          ("test", "VisDrone_DET_test-dev/VisDrone2019-DET-test-dev")]:
        base = extraction / folder
        images = base / "images"
        annotations = base / "annotations"
        images.mkdir(parents=True, exist_ok=True)
        annotations.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (100, 80), (120, 120, 120)).save(images / f"{split}_000001.jpg")
        (annotations / f"{split}_000001.txt").write_text("10,20,30,40,1,4,0,0\n", encoding="utf-8")
    result = dm._adapt_visdrone_det_to_yolo(extraction)
    assert result["adapter"] == "visdrone_det_txt_to_yolo"
    assert result["splits"]["train"]["boxes"] == 1
    label = extraction / "VisDrone_DET_train" / "VisDrone2019-DET-train" / "labels" / "train_000001.txt"
    assert label.read_text().startswith("3 ")
    assert (extraction / "data.yaml").is_file()
    assert result["source_annotations_preserved"] is True


def test_download_file_lock_prevents_concurrent_process_downloads(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    with dd._download_file_lock():
        with pytest.raises(RuntimeError, match="Download dataset lain sedang berjalan"):
            with dd._download_file_lock():
                pass


def test_manual_only_source_cannot_start_download_job(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="16.1"):
        dd.start_download_job("songdo_vision_2026_v2")


def test_dataset_download_exactly_10_gb_is_manual(monkeypatch):
    monkeypatch.setattr(dd, "_resolve_zenodo", lambda spec: [{"name": "UAVDT.zip", "url": "https://zenodo.org/api/records/1/files/file.zip/content",
        "size_bytes": 10_000_000_000, "kind": "archive", "provider": "zenodo"}])
    with pytest.raises(RuntimeError, match="mencapai/melebihi batas otomatis 10 GB"):
        dd._resolve_assets("uavdt_rights_pending")


def test_auto_bundle_expansion_at_10_gb_is_blocked(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    archive, annotation = _make_bundle_files("expanded_too_large")
    dm.register_download_bundle({"dataset_id": "expanded_too_large", "name": "Expanded", "version": "1_0"}, [
        {"path": str(archive), "kind": "archive"},
    ])
    monkeypatch.setattr(dm, "_inspect_archive_file", lambda path: {"entry_count": 1, "uncompressed_bytes": 10_000_000_000})
    with pytest.raises(ValueError, match="hasil ekstraksi mencapai/melebihi batas otomatis 10 GB"):
        dm.verify_dataset("expanded_too_large", "1_0")


def test_download_job_from_same_host_live_process_is_not_marked_interrupted(monkeypatch, tmp_path):
    import os, socket, time
    _set_data_root(monkeypatch, tmp_path)
    job_id = "b" * 32
    job = {"job_id": job_id, "dataset_id": "mobdrone_ccby", "status": "downloading",
           "stage": "download", "pid": os.getpid(), "hostname": socket.gethostname(),
           "updated_at": time.time()}
    dd._write_job(job)
    rows = dd.list_download_jobs()
    assert rows[0]["status"] == "downloading"


def test_stale_cross_pc_download_job_becomes_interrupted(monkeypatch, tmp_path):
    import time
    _set_data_root(monkeypatch, tmp_path)
    job_id = "c" * 32
    job = {"job_id": job_id, "dataset_id": "mobdrone_ccby", "status": "downloading",
           "stage": "download", "pid": 12345, "hostname": "OTHER-PC",
           "updated_at": time.time() - 180}
    dd._write_job(job)
    rows = dd.list_download_jobs()
    assert rows[0]["status"] == "interrupted"


def test_figshare_m3ot_metadata_resolves_license_and_size(monkeypatch):
    monkeypatch.setattr(dd, "_http_json", lambda url: {
        "license": {"name": "CC BY 4.0"},
        "files": [{"name": "M3OT.zip", "download_url": "https://ndownloader.figshare.com/files/123",
                   "size": 9_510_000_000, "supplied_md5": "a" * 32}],
    })
    spec, assets = dd._resolve_assets("m3ot_ccby4")
    assert spec["resolved_license"] == "CC BY 4.0"
    assert assets[0]["name"] == "M3OT.zip"
    assert assets[0]["size_bytes"] == 9_510_000_000
