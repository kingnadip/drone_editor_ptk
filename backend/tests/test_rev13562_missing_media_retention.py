from __future__ import annotations

import json


def test_missing_media_is_soft_marked_not_deleted(monkeypatch, tmp_path):
    from app.services import media_library_service as service

    missing = tmp_path / "offline-volume" / "source.mp4"
    updates = []
    monkeypatch.setattr(service.db, "now_iso", lambda: "2026-12-07T20:00:00")
    monkeypatch.setattr(service.db, "update", lambda table, row_id, values: updates.append((table, row_id, values)))
    row = {
        "id": 41, "path": str(missing), "status": "available",
        "metadata_json": json.dumps({"video_id": "abcdefghijk", "location": "Pelabuhan Merak"}),
    }

    assert service._mark_missing_media_row(row) is True
    assert len(updates) == 1
    table, row_id, values = updates[0]
    assert (table, row_id) == ("media_library", 41)
    assert values["status"] == "missing"
    meta = values["metadata_json"]
    assert meta["video_id"] == "abcdefghijk"
    assert meta["local_file_state"] == "missing"
    assert "DELETE" not in " ".join(str(value) for value in values.values()).upper()


def test_mirror_reconciliation_preserves_missing_history(monkeypatch, tmp_path):
    from app.services import media_library_service as service

    missing = tmp_path / "disconnected" / "clip.mp4"
    row = {"id": 7, "path": str(missing), "filename": "clip.mp4",
           "status": "available", "metadata_json": "{}"}
    updates = []
    monkeypatch.setattr(service.db, "query", lambda sql, params=(): [dict(row)])
    monkeypatch.setattr(service.db, "now_iso", lambda: "2026-12-07T20:00:00")
    monkeypatch.setattr(service.db, "update", lambda table, row_id, values: updates.append((table, row_id, values)))
    monkeypatch.setattr(service, "mirror_to_trimmer_library",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("missing file must not be mirrored")))

    result = service.mirror_all_downloads(limit=50)
    assert result["missing_histories_purged"] == 0
    assert result["missing_histories_preserved"] == 1
    assert updates and updates[0][2]["status"] == "missing"


def test_media_library_listing_does_not_probe_every_local_or_network_path(monkeypatch):
    from app.services import media_library_service as service

    media_row = {
        "id": 9, "path": r"\\\\nas\\offline\\clip.mp4",
        "filename": "clip.mp4", "status": "missing", "metadata_json": "{}",
        "created_at": "2026-12-07T00:00:00",
    }
    calls = []
    def query(sql, params=()):
        calls.append(sql)
        if "FROM media_library ORDER BY" in sql:
            return [dict(media_row)]
        if "FROM source_videos v" in sql:
            return []
        raise AssertionError(sql)
    monkeypatch.setattr(service.db, "query", query)
    monkeypatch.setattr(service.os.path, "isfile",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network filesystem probe on UI request")))
    result = service.list_media()
    assert len(result) == 1
    assert result[0]["exists"] is False
    assert result[0]["file_verification"] in {"background", "stored_status"}
    assert len(calls) == 2


def test_media_reconciliation_status_scan_has_supporting_index():
    from pathlib import Path
    schema = (Path(__file__).resolve().parents[1] / "app/database/schema.sql").read_text(encoding="utf-8")
    assert "ix_media_library_status_id ON media_library(status, id)" in schema
    assert "ix_source_videos_path ON source_videos(path)" in schema
