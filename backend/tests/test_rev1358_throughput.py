from datetime import datetime
from zoneinfo import ZoneInfo


def test_throughput_merges_aliases_and_excludes_unknown_nodes(monkeypatch):
    from app.services import monitoring_dashboard as md
    from app.services import multipc

    rows = [
        {"location_name": "GT Cilegon Timur", "project_name": "P1", "project_location": ""},
        {"location_name": "GT. Ciltim", "project_name": "P2", "project_location": ""},
        {"location_name": "Unknown Toll Gate", "project_name": "P3", "project_location": ""},
    ]
    monkeypatch.setattr(md, "config", lambda: {"timezone": "Asia/Jakarta"})
    monkeypatch.setattr(md, "lookup", lambda cfg: (
        ["GT Cilegon Timur"] + [f"Node {i}" for i in range(23)],
        {"gerbang tol cilegon timur": "GT Cilegon Timur", "gerbang tol ciltim": "GT Cilegon Timur"},
    ))
    monkeypatch.setattr(md.db, "query", lambda sql, params=(): rows if "analysis_jobs" in sql else [])
    monkeypatch.setattr(multipc, "allows", lambda *args: True)

    result = md.throughput(datetime(2026, 12, 1, 13, 0, tzinfo=ZoneInfo("Asia/Jakarta")))
    assert result["window_minutes"] == 60
    assert result["unique_nodes_processed"] == 1
    assert result["unique_nodes_exported"] == 0
    assert result["registered_master_nodes"] == 24
    assert result["minimum_target_nodes"] == 20
    assert result["target_nodes"] == 24
    assert result["max_possible_nodes"] == 24
    assert result["minimum_target_reached"] is False
    assert result["target_reached"] is False
    assert result["timezone"] == "Asia/Jakarta"
    assert result["measured_at"].endswith("+07:00")
