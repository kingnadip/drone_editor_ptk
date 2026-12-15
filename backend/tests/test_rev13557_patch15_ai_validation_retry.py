from app.core.uaip import provisioning


def test_staged_ocr_and_moondream_resource_deferred_retry_in_one_minute(monkeypatch):
    monkeypatch.setattr(provisioning, "config", lambda: {
        "asset_validation_retry_seconds": 60,
        "deferred_resource_retry_seconds": 300,
        "production_slot_retry_seconds": 60,
    })
    assert provisioning._resource_retry_delay({
        "item_id": "paddle_ocr_runtime", "phase": "waiting_for_resource_headroom"
    }) == 60
    assert provisioning._resource_retry_delay({
        "item_id": "ollama_moondream_vision", "phase": "waiting_for_resource_headroom"
    }) == 60
    assert provisioning._resource_retry_delay({
        "item_id": "other_optional_item", "phase": "waiting_for_resource_headroom"
    }) == 300
