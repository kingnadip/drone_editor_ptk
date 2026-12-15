from __future__ import annotations

import builtins

from app.core.uaip import resources


def test_resource_gate_has_os_fallback_when_isolated_ai_python_has_no_psutil(monkeypatch):
    original_import = builtins.__import__

    def without_psutil(name, *args, **kwargs):
        if name == "psutil":
            raise ModuleNotFoundError("No module named 'psutil' (simulated isolated AI Python)")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_psutil)
    monkeypatch.setattr(resources, "_SNAPSHOT_CACHE", None)
    monkeypatch.setattr(resources, "_SNAPSHOT_CACHE_AT", 0.0)
    snapshot = resources.resource_snapshot(force=True)

    assert snapshot["memory"]["total_bytes"] and snapshot["memory"]["total_bytes"] > 0
    assert snapshot["memory"]["available_bytes"] and snapshot["memory"]["available_bytes"] > 0
    assert snapshot["cpu"]["logical"] and snapshot["cpu"]["logical"] >= 1
    assert snapshot["cpu"]["telemetry_source"] == "stdlib_fallback" or str(snapshot["cpu"]["telemetry_source"]).startswith("windows_")
    assert snapshot["summary"]["total_ram_gb"] > 0
    assert snapshot["summary"]["available_ram_gb"] > 0
