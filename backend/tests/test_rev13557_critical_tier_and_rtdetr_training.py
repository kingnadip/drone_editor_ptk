from __future__ import annotations


def test_critical_tier_persists_and_implies_priority(monkeypatch):
    from copy import deepcopy
    from app.services import monitoring_dashboard as m

    state = {"cfg": {"nodes": ["Pelabuhan Merak"], "priority": [], "critical": []}}
    monkeypatch.setattr(m, "config", lambda: deepcopy(state["cfg"]))
    monkeypatch.setattr(m, "_resolve_registered_node", lambda name, cfg: name)
    monkeypatch.setattr(m, "_save_node_config", lambda cfg: state.update(cfg=deepcopy(cfg)))
    monkeypatch.setattr(m, "node_registry", lambda: {"nodes": [{
        "name": "Pelabuhan Merak", "priority": "Pelabuhan Merak" in state["cfg"]["priority"],
        "critical": "Pelabuhan Merak" in state["cfg"]["critical"]
    }]})

    result = m.set_node_critical("Pelabuhan Merak", True)
    assert result["persisted"] is True
    assert state["cfg"]["critical"] == ["Pelabuhan Merak"]
    assert state["cfg"]["priority"] == ["Pelabuhan Merak"]

    result = m.set_node_critical("Pelabuhan Merak", False)
    assert result["persisted"] is True
    assert state["cfg"]["critical"] == []
    assert state["cfg"]["priority"] == ["Pelabuhan Merak"]


def test_rtdetrv4_training_lane_is_separate_and_never_auto_promotes():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    script = root / "training" / "rtdetrv4" / "train_local.py"
    source = script.read_text(encoding="utf-8")
    assert "LibreRTDETRv4s.pt" in source
    assert "model.train(data=str(data)" in source
    assert "split='test'" in source
    assert "production_promotion='held_for_independent_drone_evaluation'" in source
    assert "RT-DETRv4-S" in source
    assert "Python 3.11 atau 3.12" in source


def test_new_critical_and_rtdetrv4_routes_are_registered():
    from app.main import app
    actual = {(method, route.path) for route in app.routes
              for method in (getattr(route, "methods", None) or [])}
    assert ("POST", "/api/v2/multipc/nodes/critical") in actual
    assert ("POST", "/api/training/datasets/versions/{version_id}/train-rtdetrv4") in actual
    assert ("GET", "/api/training/rtdetrv4/training/status") in actual


def test_critical_tier_is_used_by_batch_dispatch_prefetch():
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    source=(root/'app'/'workers'/'batch_worker.py').read_text(encoding='utf-8')
    assert 'cfg.get("critical")' in source
    assert 'v.filename' in source and 'v.source_meta_json' in source and 'v.metadata_json' in source
