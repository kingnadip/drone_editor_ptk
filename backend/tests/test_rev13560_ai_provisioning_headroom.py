from __future__ import annotations

from app.core.uaip import provisioning


def test_ocr_and_moondream_full_validation_fit_observed_16gb_headroom():
    items = {row["item_id"]: row for row in provisioning.manifest()["items"]}
    paddle = items["paddle_ocr_runtime"]
    moondream = items["ollama_moondream_vision"]

    # The previous 7 GiB gate left both operators' installations stuck at 70%
    # despite 6.1 / 6.6 GiB free. Keep separate thresholds and retain the
    # explicit asset-download + runtime-self-test stages.
    assert paddle["min_ram_gb"] == 4.5
    assert moondream["min_ram_gb"] == 5.5
    assert paddle["asset_stage"] is True
    assert moondream["asset_stage"] is True
    assert paddle["automatic"] is True
    assert moondream["automatic"] is True
    assert "self-test" in paddle["note"].lower()
    assert "self-test" in moondream["note"].lower()
    policy = provisioning.manifest()["hardware_policy"]
    assert policy["heavy_models_require_available_ram_gb"] == 5.5
    assert policy["retry_deferred_every_seconds"] == 60
