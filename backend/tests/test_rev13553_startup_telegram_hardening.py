from __future__ import annotations

import json
from pathlib import Path


def test_telegram_supports_private_and_group_targets_with_forum_topic(monkeypatch):
    from app.services import telegram_alerts as tg
    monkeypatch.setattr(tg, "_credentials_all", lambda: (
        "123456:ABCDEFGHIJKLMNOPQRST", "12345", True, "-100987654321", "77"
    ))
    token, targets = tg._telegram_targets()
    assert token == "123456:ABCDEFGHIJKLMNOPQRST"
    assert [x["label"] for x in targets] == ["primary", "group"]
    assert targets[0]["chat_id"] == "12345"
    assert targets[1]["chat_id"] == "-100987654321"
    assert targets[1]["topic_id"] == "77"
    state = tg.status()
    assert state["configured"] and state["enabled"]
    assert state["primary_target_configured"] and state["group_target_configured"]
    assert state["target_count"] == 2


def test_telegram_outbox_retries_only_the_target_that_failed(tmp_path, monkeypatch):
    from app.core.uaip import store
    from app.services import telegram_alerts as tg

    monkeypatch.setattr(store, "db_path", lambda: tmp_path / "telegram-outbox.sqlite3")
    monkeypatch.setattr(tg, "_OUTBOX_READY_PATH", None)
    monkeypatch.setattr(tg, "_OUTBOX_STATUS_CACHE", None)
    monkeypatch.setattr(tg, "_OUTBOX_STATUS_CACHE_AT", 0.0)
    token = "123456:ABCDEFGHIJKLMNOPQRST"
    targets = [
        {"key": "private-key", "label": "primary", "chat_id": "12345", "topic_id": ""},
        {"key": "group-key", "label": "group", "chat_id": "-100987654321", "topic_id": "77"},
    ]
    monkeypatch.setattr(tg, "_credentials_all", lambda: (token, "12345", True, "-100987654321", "77"))
    monkeypatch.setattr(tg, "_telegram_targets", lambda: (token, targets))
    calls = []

    def send_one(text, sent_token, target):
        calls.append(target["key"])
        return target["key"] == "private-key" or calls.count("group-key") >= 2

    monkeypatch.setattr(tg, "_send_one", send_one)
    receipt = tg.enqueue_message("test group delivery", dedupe_key="group-retry-test")
    assert receipt["queued"] is True

    assert tg._deliver_outbox_once() is True  # private succeeds
    assert tg._deliver_outbox_once() is True  # group first attempt fails
    assert calls == ["private-key", "group-key"]

    with store.connect() as con:
        con.execute("UPDATE uaip_telegram_target_delivery SET next_attempt_at=0 WHERE target_key='group-key'")
    assert tg._deliver_outbox_once() is True  # only group is retried
    with store.connect() as con:
        message = con.execute("SELECT status FROM uaip_telegram_outbox WHERE message_id=?",
                               (receipt["message_id"],)).fetchone()
        deliveries = {r["target_key"]: r["status"] for r in con.execute(
            "SELECT target_key,status FROM uaip_telegram_target_delivery WHERE message_id=?",
            (receipt["message_id"],))}
    assert message["status"] == "sent"
    assert deliveries == {"private-key": "sent", "group-key": "sent"}
    assert calls == ["private-key", "group-key", "group-key"]
    monkeypatch.setattr(tg, "_OUTBOX_STATUS_CACHE", None)
    monkeypatch.setattr(tg, "_OUTBOX_STATUS_CACHE_AT", 0.0)
    snapshot = tg.outbox_status()
    assert snapshot["counts"]["sent"] == 1
    assert snapshot["target_deliveries"]["sent"] == 2


def test_direct_startup_is_not_reported_healthy_without_matching_api_identity():
    root = Path(__file__).resolve().parents[2]
    launcher = (root / "scripts/ops/launch_application.ps1").read_text(encoding="utf-8-sig")
    starter = (root / "scripts/ops/start_managed_hidden.ps1").read_text(encoding="utf-8-sig")
    status = (root / "scripts/ops/status_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "Get-DvpHealthyBackend" in launcher
    assert "Invoke-RestMethod" in launcher and "/api/live" in launcher
    assert "start_managed_hidden.ps1" in launcher and "run_managed.ps1" in starter
    assert "last-startup-runner-failure.json" in launcher
    assert "startup-state.json" in status


def test_root_has_one_lifecycle_controller_and_no_duplicate_version_launchers():
    root = Path(__file__).resolve().parents[2]
    start = (root / "start.bat").read_text(encoding="utf-8-sig")
    assert "launch_application.ps1" in start
    assert "/install-24-7" in start and "/status" in start and "/stop" in start
    assert {p.name for p in root.glob("*.bat")} == {"start.bat", "stop.bat", "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat", "SETUP_AI_STACK.bat"}
    assert [p.name for p in root.glob("DroneVideoPlatform_Rev*.bat")] == ["DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat"]
    assert not (root / "scripts/legacy_launchers").exists()
