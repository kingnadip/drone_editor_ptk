from app.services import telegram_alerts as telegram


def test_group_diagnostic_verifies_membership_and_admin_status(monkeypatch):
    monkeypatch.setattr(telegram, "_credentials_all", lambda: ("123:token", "42", True, "-100123", "77"))

    def probe(_token, method, fields=None):
        if method == "getMe":
            return {"id": 999, "username": "uaip_test_bot"}, None
        if method == "getChat" and fields["chat_id"] == "42":
            return {"type": "private"}, None
        if method == "getChat" and fields["chat_id"] == "-100123":
            return {"type": "supergroup", "title": "UAIP Operasional"}, None
        if method == "getChatMember":
            assert fields == {"chat_id": "-100123", "user_id": "999"}
            return {"status": "administrator", "can_send_messages": True}, None
        return None, "bad_request_or_chat_not_found"

    monkeypatch.setattr(telegram, "_probe_call", probe)
    result = telegram.diagnose_targets()
    group = next(row for row in result["targets"] if row["label"] == "group")
    assert result["ok"] is True
    assert result["group_configured"] is True
    assert group["chat_type"] == "supergroup"
    assert group["bot_status"] == "administrator"
    assert group["bot_is_admin"] is True


def test_group_diagnostic_explains_when_group_chat_id_is_missing(monkeypatch):
    monkeypatch.setattr(telegram, "_credentials_all", lambda: ("123:token", "42", True, "", ""))
    monkeypatch.setattr(telegram, "_probe_call", lambda _token, method, _fields=None: (
        ({"id": 999, "username": "uaip_test_bot"} if method == "getMe" else {"type": "private"}, None)
    ))
    result = telegram.diagnose_targets()
    assert result["ok"] is True
    assert result["group_configured"] is False
    assert "Chat ID grup belum diisi" in result["note"]


def test_send_test_reports_group_failure_even_if_private_target_succeeds(monkeypatch):
    targets = [
        {"label": "primary", "chat_id": "42", "topic_id": ""},
        {"label": "group", "chat_id": "-100123", "topic_id": "77"},
    ]
    monkeypatch.setattr(telegram, "_telegram_targets", lambda: ("123:token", targets))
    monkeypatch.setattr(telegram, "_send_one_detailed", lambda _text, _token, target: {
        "ok": target["label"] == "primary", "reason": None if target["label"] == "primary" else "bot_forbidden_or_no_send_permission"
    })
    result = telegram.send_test_detailed()
    assert result["ok"] is False
    assert result["sent"] == 1 and result["failed"] == 1
    assert [row["label"] for row in result["targets"]] == ["primary", "group"]
