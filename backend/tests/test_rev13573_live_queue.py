from app.services import trimmer_operations as service
from app.workers import batch_worker


def test_live_queue_uses_one_aggregate_query_and_reports_worker_state(monkeypatch):
    seen = {"query_one_calls": 0, "query_calls": 0, "sql": ""}

    def query_one(sql, params=()):
        seen["query_one_calls"] += 1
        seen["sql"] = sql
        assert "GROUP BY" not in sql
        return {"pending_total": 3, "waiting": 2, "processing": 1, "retry_wait": 1}

    def query(sql, params=()):
        seen["query_calls"] += 1
        raise AssertionError("live queue must not issue a second detail query")

    monkeypatch.setattr(service.db, "query_one", query_one)
    monkeypatch.setattr(service.db, "query", query)
    monkeypatch.setattr(batch_worker, "active_items", lambda: [7])

    result = service.queue_live_status()

    assert seen["query_one_calls"] == 1
    assert seen["query_calls"] == 0
    assert "LIMIT 8" not in seen["sql"]
    assert result["counts"] == {
        "pending_total": 3, "queued": 2, "processing": 1,
        "retry_wait": 1, "worker_active": 1,
    }
    assert result["examples"] == []
    assert result["poll_hint_ms"] == 3000
    assert result["updated_at"]


def test_live_queue_suggests_slow_poll_when_idle(monkeypatch):
    monkeypatch.setattr(service.db, "query_one", lambda sql, params=(): {
        "pending_total": 0, "waiting": 0, "processing": 0, "retry_wait": 0,
    })
    monkeypatch.setattr(service.db, "query", lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("idle live queue must not issue detail queries")
    ))
    monkeypatch.setattr(batch_worker, "active_items", lambda: [])

    result = service.queue_live_status()

    assert result["counts"]["pending_total"] == 0
    assert result["examples"] == []
    assert result["poll_hint_ms"] == 15000
