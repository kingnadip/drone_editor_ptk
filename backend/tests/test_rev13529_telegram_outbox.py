from __future__ import annotations

import json

from app.core.uaip import store
from app.services import telegram_alerts


def test_telegram_outbox_is_persistent_and_deduplicated(tmp_path, monkeypatch):
    db_path = tmp_path / "uaip-test.sqlite3"
    monkeypatch.setenv("DVP_UAIP_DB", str(db_path))
    monkeypatch.setattr(telegram_alerts, "status", lambda: {"enabled": True, "configured": True})
    first = telegram_alerts.enqueue_message("status test", dedupe_key="test-event-1", delivery_keys=["a1"])
    second = telegram_alerts.enqueue_message("status test", dedupe_key="test-event-1", delivery_keys=["a1"])
    assert first["queued"] is True
    assert second["deduplicated"] is True
    with store.connect() as con:
        row = con.execute("SELECT text,status,delivery_keys_json FROM uaip_telegram_outbox WHERE dedupe_key=?", ("test-event-1",)).fetchone()
    assert row["text"] == "status test"
    assert row["status"] == "queued"
    assert json.loads(row["delivery_keys_json"]) == ["a1"]


def test_telegram_outbox_marks_alert_delivered_only_after_success(tmp_path, monkeypatch):
    db_path = tmp_path / "uaip-delivery.sqlite3"
    monkeypatch.setenv("DVP_UAIP_DB", str(db_path))
    target = {"key": "primary-456", "label": "primary", "chat_id": "456", "topic_id": ""}
    monkeypatch.setattr(telegram_alerts, "_telegram_targets", lambda: ("123:token", [target]))
    monkeypatch.setattr(telegram_alerts, "status", lambda: {"enabled": True, "configured": True})
    monkeypatch.setattr(telegram_alerts, "_send_one", lambda text, token, item: True)
    receipt = telegram_alerts.enqueue_message("alert", dedupe_key="alert-key", delivery_keys=["alert-1"])
    assert receipt["queued"] is True
    assert telegram_alerts._deliver_outbox_once() is True
    with store.connect() as con:
        status = con.execute("SELECT status FROM uaip_telegram_outbox WHERE dedupe_key='alert-key'").fetchone()[0]
        delivered = con.execute("SELECT COUNT(*) FROM uaip_alert_delivery WHERE id='alert-1'").fetchone()[0]
    assert status == "sent"
    assert delivered == 1
