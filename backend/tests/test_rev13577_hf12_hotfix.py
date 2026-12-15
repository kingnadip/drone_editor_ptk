from __future__ import annotations

from pathlib import Path


def test_all_safe_profile_is_dynamic_and_excludes_agpl():
    from app.core.uaip.provisioning import operator_profile_item_ids

    specs = {
        "yolox_s_baseline": {"license": "Apache-2.0"},
        "onnx_runtime_cpu": {"license": "Apache-2.0"},
        "openvino_cpu_runtime": {"license": "Apache-2.0"},
        "training_tools": {"license": "Apache-2.0"},
        "paddle_ocr_runtime": {"license": "Apache-2.0"},
        "moondream": {"license": "Model card terms"},
        "rtdetrv4_s_primary": {"license": "Apache-2.0"},
        "coco_val2017_dataset": {"license": "CC BY 4.0"},
        "yolo11_runtime": {"license_profile": "agpl_compatible", "license": "AGPL-3.0"},
        "yolo11n_agpl": {"license": "AGPL-3.0"},
    }
    selected = operator_profile_item_ids("all_safe", specs)
    assert set(specs) - {"yolo11_runtime", "yolo11n_agpl"} == selected
    assert "yolox_s_baseline" in selected
    assert "onnx_runtime_cpu" in selected
    assert "openvino_cpu_runtime" in selected
    assert "rtdetrv4_s_primary" in selected
    from app.core.uaip.provisioning import _operator_item_requires_agpl
    assert _operator_item_requires_agpl(specs["yolo11_runtime"])
    assert _operator_item_requires_agpl(specs["yolo11n_agpl"])


def test_hourly_compiler_reserves_three_distinct_nodes_but_serializes_same_node_day(monkeypatch):
    from app.services import hourly_production

    monkeypatch.setattr(hourly_production, "_ACTIVE_KEYS", set())
    monkeypatch.setattr(hourly_production, "_ACTIVE_NODE_DAYS", set())
    assert hourly_production._POOL._max_workers == 3

    first = hourly_production._reserve_active("Pelabuhan Merak", "2026-03-25", 9, 3)
    assert first is not None
    # A second hour for the same node/day must wait for the first master merge.
    assert hourly_production._reserve_active("Pelabuhan Merak", "2026-03-25", 10, 3) is None

    second = hourly_production._reserve_active("Pelabuhan Ketapang", "2026-03-25", 9, 3)
    third = hourly_production._reserve_active("Stasiun Bekasi", "2026-03-25", 9, 3)
    fourth = hourly_production._reserve_active("Gerbang Tol Cikatama", "2026-03-25", 9, 3)
    assert second is not None and third is not None
    assert fourth is None

    hourly_production._release_active(first)
    fourth = hourly_production._reserve_active("Gerbang Tol Cikatama", "2026-03-25", 9, 3)
    assert fourth is not None


def test_hourly_compiler_resource_capacity_never_exceeds_three(monkeypatch):
    from app.core.uaip import admission
    from app.services import hourly_production

    monkeypatch.setattr(admission, "capacity_diagnostics", lambda: {"max_jobs": 7, "allowed": True})
    assert hourly_production._hourly_worker_capacity()[0] == 3
    monkeypatch.setattr(admission, "capacity_diagnostics", lambda: {"max_jobs": 0, "allowed": False})
    assert hourly_production._hourly_worker_capacity()[0] == 0


def test_ai_cli_does_not_report_deferred_profile_as_success():
    root = Path(__file__).resolve().parents[2]
    cli = (root / "scripts/ops/ai_provision_cli.py").read_text(encoding="utf-8")
    assert 'if state != "ready"' in cli
    assert "[INCOMPLETE]" in cli
    assert "[VERIFIED]" in cli
    assert "Gunakan menu 9" in cli


def test_windows_browser_exit_uses_session_and_power_lifecycle_markers():
    root = Path(__file__).resolve().parents[2]
    runner = (root / "scripts/ops/run_managed.ps1").read_text(encoding="utf-8-sig")
    assert "SystemEvents]::add_SessionEnding" in runner
    assert "SystemEvents]::add_PowerModeChanged" in runner
    assert "$systemLifecycleExit" in runner
    assert "cleanly without a Windows lifecycle event" in runner
    assert "Windows logoff/shutdown terdeteksi" in runner
    assert "Dedicated Chrome exited cleanly (status 0); treated as operator close" not in runner


def test_single_release_numbered_operator_menu_is_the_only_dronevideoplatform_launcher():
    root = Path(__file__).resolve().parents[2]
    versioned = root / "DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat"
    assert versioned.is_file()
    assert not (root / "DroneVideoPlatform.bat").exists()
    assert sorted(path.name for path in root.glob("DroneVideoPlatform*.bat")) == [versioned.name]
    source = versioned.read_text(encoding="utf-8-sig")
    assert 'call "%~dp0start.bat" /menu' in source
    start_text = (root / "start.bat").read_text(encoding="utf-8-sig")
    assert 'Pilih menu [1-9, P, R, M, 0]' in start_text


def test_yolox_model_activation_requires_a_passed_baseline():
    root = Path(__file__).resolve().parents[2]
    source = (root / "backend/app/api/routes_training.py").read_text(encoding="utf-8")
    assert 'if enable:' in source
    assert 'if not dataset_version_id:' in source
    assert 'regression.get("status") != "passed" or regression.get("passed") is not True' in source
    assert "baseline held-out harus tersedia" in source
    assert "Jalankan evaluasi model produksi sebagai baseline" in source


def test_legacy_project_titles_normalize_to_physical_node_identity():
    from app.services.node_naming import normalize_transport_node_name

    assert normalize_transport_node_name("Rest Area KM 57 Cikampek Ramai Lancar 02") == "Rest Area KM 57 Tol Jakarta-Cikampek"
    assert normalize_transport_node_name("Sta Bekasi") == "Stasiun Bekasi"
    assert normalize_transport_node_name("Pelabuhan Ciwandan & Anyer Normal Lancar 02") == "Pelabuhan Ciwandan & Anyer"
    assert normalize_transport_node_name("Gerbang Tol Cikatama I Sel 24 Mar") == "Gerbang Tol Cikatama"
    assert normalize_transport_node_name("Pelabuhan Giimanuk") == "Pelabuhan Gilimanuk"
    assert normalize_transport_node_name("Pelabuhan Pototano (ekor Antrian") == "Pelabuhan Pototano Ekor Antrian"
    assert normalize_transport_node_name("Pelabuhan Lembar (buffer Zone") == "Pelabuhan Lembar Buffer Zone"
    assert normalize_transport_node_name("Pelabuhan Domestik Dan Internasional") == ""


def test_storage_diagnostic_includes_bounded_read_only_project_name_sample(tmp_path):
    import sqlite3
    from app.core.storage_integrity import _sqlite_summary

    database = tmp_path / "ai_drone_trimmer.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, location_name TEXT)")
        connection.executemany(
            "INSERT INTO projects(name, location_name) VALUES (?, ?)",
            [(f"Project {index}", f"Node {index}") for index in range(75)],
        )
        connection.commit()
    finally:
        connection.close()

    summary = _sqlite_summary(database)
    assert summary is not None
    assert summary["counts"]["projects"] == 75
    assert len(summary["project_names_sample"]) == 60
    assert summary["project_names_sample"][0]["name"] == "Project 74"
    assert summary["project_names_sample"][0]["location_name"] == "Node 74"


def test_core_profile_includes_pinned_rtdetrv4_primary_and_onnx_forward_test():
    from app.core.uaip import provisioning

    specs = {str(item["item_id"]): item for item in provisioning.manifest()["items"]}
    core = provisioning.operator_profile_item_ids("core", specs)
    safe = provisioning.operator_profile_item_ids("all_safe", specs)
    item = specs["rtdetrv4_s_primary"]
    assert "rtdetrv4_s_primary" in core and "rtdetrv4_s_primary" in safe
    assert item["kind"] == "rtdetrv4_model"
    assert item["license"] == "Apache-2.0"
    assert item["requires_items"] == ["onnx_runtime_cpu"]
    assert item["size_bytes"] == 42192126
    assert len(item["sha256"]) == 64
    assert item["source_url"].startswith("https://")
    source = (Path(__file__).resolve().parents[2] / "backend/app/core/uaip/provisioning.py").read_text(encoding="utf-8")
    assert "onnx.checker.check_model(model)" in source
    assert 'providers=["CPUExecutionProvider"]' in source
    assert "sha256_and_onnx_cpu_forward_test_passed" in source
