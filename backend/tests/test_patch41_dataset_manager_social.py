from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from app.core.config import paths
from app.services import dataset_manager as dm
from app.services import telegram_file_delivery as tg
from app.services import telegram_alerts


def _set_data_root(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "data", tmp_path / "data")
    monkeypatch.setattr(paths, "exports", tmp_path / "data" / "exports")
    monkeypatch.setattr(paths, "compiler_results", tmp_path / "data" / "compiler" / "results")
    monkeypatch.setattr(paths, "trimmer_results", tmp_path / "data" / "trimmer" / "results")
    (paths.data / "exports").mkdir(parents=True, exist_ok=True)


def _make_yolo_zip(path: Path):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("dataset/data.yaml", "path: .\ntrain: images/train\nval: images/val\ntest: images/test\nnames: [car, bus]\n")
        for split, byte in (("train", b"image-train"), ("val", b"image-val"), ("test", b"image-test")):
            zf.writestr(f"dataset/images/{split}/sample.jpg", byte)
            zf.writestr(f"dataset/labels/{split}/sample.txt", "0 0.5 0.5 0.2 0.2\n")


def test_manual_dataset_import_verify_extract_prepare_and_training_package(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    inbox = dm.root() / "inbox"
    archive = inbox / "mini-yolo.zip"
    _make_yolo_zip(archive)

    row = dm.import_local_archive(archive, {
        "dataset_id": "mini_yolo", "name": "Mini YOLO", "version": "1.0",
        "license": "CC BY 4.0", "license_status": "research_only",
        "rights_review_confirmed": True, "category": "object_detection",
    })
    assert not archive.exists()  # same-volume inbox move avoids duplicating large files
    assert row["status"] == "uploaded"
    assert len(row["archive_sha256"]) == 64

    verified = dm.verify_dataset("mini_yolo", "1.0")
    assert verified["status"] == "integrity_verified"
    assert verified["verification"]["ok"] is True

    extracted = dm.extract_dataset("mini_yolo", "1.0")
    assert extracted["status"] == "extracted"
    assert Path(extracted["extraction_path"]).is_dir()

    prepared = dm.prepare_dataset("mini_yolo", "1.0", source_grouping_confirmed=True, source_group_count=3)
    assert prepared["training_ready"] is True
    assert prepared["dataset_kind"] == "external_yolo"
    package = Path(prepared["training_package_path"])
    assert (package / "data.yaml").is_file()
    package_manifest = json.loads((package / "manifest.json").read_text())
    assert package_manifest["training_ready"] is True
    assert package_manifest["source_video_groups"] == 3


def test_resumable_chunk_upload_and_license_gate(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="Konfirmasi review lisensi"):
        dm.init_upload({"dataset_id": "demo", "name": "Demo", "version": "1", "filename": "demo.zip",
                        "size_bytes": 3, "license_status": "commercial_allowed"})

    chunk_size = dm.DEFAULT_CHUNK_BYTES
    first = b"a" * chunk_size
    last = b"xyz"
    session = dm.init_upload({"dataset_id": "demo", "name": "Demo", "version": "1", "filename": "demo.zip",
                              "size_bytes": chunk_size + len(last), "chunk_size_bytes": chunk_size, "license_status": "unknown"})
    upload_id = session["upload_id"]
    dm.write_chunk(upload_id, 1, last)
    state = dm.upload_status(upload_id)
    assert state["missing_chunks"] == [0]
    dm.write_chunk(upload_id, 0, first)
    dm.write_chunk(upload_id, 0, first)  # idempotent retry
    complete = dm.complete_upload(upload_id)
    assert complete["status"] == "uploaded"
    assert Path(complete["archive_path"]).read_bytes() == first + last


def test_zip_slip_is_rejected_before_extraction(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    archive = dm.root() / "inbox" / "unsafe.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../outside.txt", "unsafe")
    dm.import_local_archive(archive, {"dataset_id": "unsafe", "name": "Unsafe", "version": "1", "license_status": "unknown"})
    with pytest.raises(ValueError, match="Path traversal"):
        dm.verify_dataset("unsafe", "1")


def test_dataset_training_blocked_without_independent_source_split(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    archive = dm.root() / "inbox" / "mini.zip"
    _make_yolo_zip(archive)
    dm.import_local_archive(archive, {"dataset_id": "mini", "name": "Mini", "version": "1", "license_status": "research_only", "rights_review_confirmed": True})
    dm.verify_dataset("mini", "1")
    dm.extract_dataset("mini", "1")
    prepared = dm.prepare_dataset("mini", "1", source_grouping_confirmed=False, source_group_count=0)
    assert prepared["training_ready"] is False
    assert any("video" in x.lower() and "sumber" in x.lower() for x in prepared["preparation"]["training_blockers"])


def test_telegram_send_document_targets_are_stream_dispatch_only(monkeypatch, tmp_path):
    file = tmp_path / "small.mp4"
    file.write_bytes(b"video")
    targets = [{"chat_id": "-100123", "label": "group"}]
    calls = []
    monkeypatch.setattr(telegram_alerts, "_telegram_targets", lambda: ("123:abc", targets))
    monkeypatch.setattr(telegram_alerts, "_send_document_one", lambda path, caption, token, target: calls.append((Path(path).name, target["label"])) or True)
    assert telegram_alerts.send_document(file, "done") is True
    assert calls == [("small.mp4", "group")]


def test_send_file_to_telegram_requires_group_and_confirms(monkeypatch, tmp_path):
    _set_data_root(monkeypatch, tmp_path)
    video = paths.exports / "final.mp4"
    video.write_bytes(b"video")
    with pytest.raises(ValueError, match="Konfirmasi operator"):
        tg.send_file_to_group(video, confirm_send=False)
    monkeypatch.setattr(telegram_alerts, "status", lambda: {"enabled": True, "group_target_configured": True})
    from app.services import reporting_service
    monkeypatch.setattr(reporting_service, "_send_bundle_telegram", lambda path, caption, *, group_only=False: (group_only, None))
    result = tg.send_file_to_group(video, confirm_send=True)
    assert result["status"] == "sent"
    assert result["filename"] == "final.mp4"


def test_coordinator_takeover_notification_is_deduplicated(monkeypatch):
    from app.services import coordinator_lease
    calls = []
    from app.services import telegram_alerts
    monkeypatch.setattr(telegram_alerts, "enqueue_message", lambda text, dedupe_key=None: calls.append((text, dedupe_key)))
    cfg = {"epoch": "epoch-test", "manifest": {"members": {"pc-a": "Primary", "pc-b": "Shadow"}}}
    coordinator_lease._notify_authority_change(cfg, "pc-a", "pc-b", 9, "current_coordinator_heartbeat_stale")
    assert len(calls) == 1
    assert "TAKEOVER KOORDINATOR BAYANGAN" in calls[0][0]
    assert calls[0][1] == "coordinator-authority:epoch-test:9:pc-b"


def test_new_api_routers_are_registered_and_local_controls_can_be_exercised(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import routes_dataset_manager, routes_social, routes_multipc
    _set_data_root(monkeypatch, tmp_path)
    app = FastAPI()
    app.include_router(routes_dataset_manager.router)
    app.include_router(routes_social.router)
    app.dependency_overrides[routes_multipc.local_only] = lambda: None
    client = TestClient(app)
    response = client.get("/api/v2/dataset-manager")
    assert response.status_code == 200
    assert response.json()["storage"]["automatic_dataset_download"] is True
    monkeypatch.setattr(tg, "send_file_to_group", lambda path, confirm_send: {"status": "sent", "filename": "final.mp4", "parts": 1})
    response = client.post("/api/v2/social/telegram/send", json={"file_path": "fake", "confirm_send": True})
    assert response.status_code == 200
    assert response.json()["status"] == "sent"


def test_telegram_send_document_uses_streaming_multipart(monkeypatch, tmp_path):
    file = tmp_path / "clip.mp4"
    file.write_bytes(b"0123456789")
    captured = {"headers": [], "sent_bytes": 0}
    class Response:
        status = 200
        def read(self, size=-1): return b'{"ok":true}'
    class Connection:
        def __init__(self, host, timeout): captured["host"] = host
        def putrequest(self, method, path): captured["request"] = (method, path)
        def putheader(self, key, value): captured["headers"].append((key, value))
        def endheaders(self): pass
        def send(self, data): captured["sent_bytes"] += len(data)
        def getresponse(self): return Response()
        def close(self): pass
    monkeypatch.setattr(telegram_alerts.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(telegram_alerts, "_telegram_targets", lambda: ("123:abc", [{"chat_id": "-1001"}]))
    assert telegram_alerts.send_document(file, "caption") is True
    assert captured["host"] == "api.telegram.org"
    assert captured["request"][0] == "POST"
    assert captured["request"][1].endswith("/sendDocument")
    assert captured["sent_bytes"] > file.stat().st_size
    assert any(k.lower() == "content-length" for k, _ in captured["headers"])


def test_telegram_document_group_only_does_not_send_to_private_target(monkeypatch, tmp_path):
    file = tmp_path / "clip.mp4"
    file.write_bytes(b"video")
    monkeypatch.setattr(telegram_alerts, "_credentials_all", lambda: ("123:abc", "12345", True, "-100777", "22"))
    calls = []
    monkeypatch.setattr(telegram_alerts, "_send_document_one", lambda path, caption, token, target: calls.append(target) or True)
    assert telegram_alerts.send_document_to_group(file, "caption") is True
    assert len(calls) == 1
    assert calls[0]["chat_id"] == "-100777"
    assert calls[0]["topic_id"] == "22"
    assert calls[0]["label"] == "group"
