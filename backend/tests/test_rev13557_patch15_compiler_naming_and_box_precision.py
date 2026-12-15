import json
from pathlib import Path

from app.compiler import store
from app.services.shared_ai.box_fusion import reconcile


def test_compiler_project_names_normalize_recognized_transport_suffixes():
    assert store._canonical_project_name("Pelabuhan Gilimanuk I") == "Pelabuhan Gilimanuk"
    assert store._canonical_project_name("Pelabuhan Gilimanuk Tgl") == "Pelabuhan Gilimanuk"
    assert store._canonical_project_name("Pelabuhan Gilimanuk Rabu") == "Pelabuhan Gilimanuk"
    assert store._canonical_project_name("Pelabuhan Gilimanuk Normal Lancar") == "Pelabuhan Gilimanuk"
    assert store._canonical_project_name("Monitoring Arus Mudik — Pelabuhan Gilimanuk Normal Lancar") == (
        "Monitoring Arus Mudik — Pelabuhan Gilimanuk"
    )
    # A generic label that cannot identify one physical node is preserved for review.
    assert store._canonical_project_name("Pelabuhan Domestik Dan Internasional") == "Pelabuhan Domestik Dan Internasional"


def test_existing_compiler_project_migration_preserves_ids_and_timeline(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    source = projects / "p123.json"
    payload = {"id": "p123", "name": "Pelabuhan Gilimanuk Rabu", "clips": [{"id": "c1"}], "tracks": []}
    source.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(store, "dirs", lambda: {"projects": projects})

    result = store.normalize_existing_project_names()
    saved = json.loads(source.read_text(encoding="utf-8"))
    assert result["renamed"] == 1
    assert result["project_ids_preserved"] is True
    assert saved["id"] == "p123"
    assert saved["name"] == "Pelabuhan Gilimanuk"
    assert saved["clips"] == payload["clips"]


def test_conservative_box_fusion_does_not_merge_close_adjacent_vehicles():
    adjacent = [
        {"class_id": 2, "label": "car", "confidence": 0.92, "box": [0.1, 0.1, 0.5, 0.5], "model_source": "rtdetr"},
        {"class_id": 2, "label": "car", "confidence": 0.90, "box": [0.2, 0.1, 0.6, 0.5], "model_source": "rtdetr"},
    ]
    assert len(reconcile(adjacent)) == 2
    duplicates = [adjacent[0], {**adjacent[0], "confidence": 0.88, "model_source": "second_tile"}]
    merged = reconcile(duplicates)
    assert len(merged) == 1
    assert merged[0]["supporting_models"] == ["rtdetr", "second_tile"]
