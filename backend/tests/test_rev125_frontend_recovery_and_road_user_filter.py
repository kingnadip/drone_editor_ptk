from __future__ import annotations

import json
import os
from pathlib import Path


def test_road_user_filter_accepts_expected_transport_and_visdrone_aliases():
    from app.services.ai_analysis_queue import _filter_analysis_detection
    from app.services.shared_ai.canonical_vehicle_taxonomy import ROAD_USER_CLASSES

    class Detector:
        class_names = {}
        class_names_by_id = {}

    aliases = {
        "person": "person", "pedestrian": "person", "people": "person",
        "bicycle": "bicycle", "bike": "bicycle", "car": "car",
        "motorcycle": "motorcycle", "motorbike": "motorcycle", "motor": "motorcycle",
        "bus": "bus", "truck": "truck", "van": "van",
        "tricycle": "tricycle", "awning-tricycle": "tricycle",
    }
    for source_label, expected in aliases.items():
        row, reason, canonical = _filter_analysis_detection(
            {"label": source_label, "confidence": .95, "box": [.1, .1, .3, .3]}, Detector())
        assert row is not None, (source_label, reason)
        assert row["label"] == expected
        assert canonical in ROAD_USER_CLASSES


def test_non_road_transport_is_separate_and_generic_coco_objects_are_excluded():
    from app.services.ai_analysis_queue import _filter_analysis_detection

    class Detector:
        class_names = {}
        class_names_by_id = {}

    for label in ("boat", "ship", "train", "airplane"):
        row, reason, canonical = _filter_analysis_detection(
            {"label": label, "confidence": .95, "box": [.1, .1, .3, .3]}, Detector())
        assert row is None
        assert reason == "context_transport"
        assert canonical == label

    for label in ("laptop", "umbrella", "bird", "traffic-light", "bench", "chair"):
        row, reason, _ = _filter_analysis_detection(
            {"label": label, "confidence": .99, "box": [.1, .1, .3, .3]}, Detector())
        assert row is None
        assert reason == "excluded_non_road_class"


def test_class_specific_threshold_and_box_sanity_checks():
    from app.services.ai_analysis_queue import _filter_analysis_detection

    class Detector:
        class_names = {}
        class_names_by_id = {}

    def detect(label, confidence, box=(.1, .1, .3, .3)):
        return _filter_analysis_detection({"label": label, "confidence": confidence, "box": list(box)}, Detector())

    assert detect("car", .379)[0] is None
    assert detect("car", .38)[0] is not None
    assert detect("motorcycle", .399)[0] is None
    assert detect("motorcycle", .40)[0] is not None
    assert detect("person", .95, (10, 10, 200, 200))[0] is None
    assert detect("person", .95, (.3, .3, .2, .2))[0] is None
    assert detect("person", .95, (.1, .1, float("nan"), .4))[0] is None


def test_stale_ai_analysis_report_is_not_served(monkeypatch):
    from app.services import ai_analysis_queue as queue
    monkeypatch.setattr(queue, "_reports", lambda: {
        "old": {"size_bytes": 100, "mtime_ns": 200, "detection_policy_version": "road-users-v3", "classes": [{"label": "boat", "count": 90}]},
        "new": {"detection_policy_version": queue.AI_ANALYSIS_DETECTION_POLICY_VERSION,
                "classes": [{"label": "car", "count": 10}]},
    })
    assert queue.get_report("old") is None
    assert queue.AI_ANALYSIS_DETECTION_POLICY_VERSION == "uaip-transport-ontology-v7-motion-queue"
    assert queue.get_report("new")["classes"][0]["label"] == "car"


def test_custom_class_registry_never_treats_boat_or_ship_as_road_vehicle():
    from app.services.ai_service import RegisteredClassMappedDetector

    class Inner:
        available = True
        validated = True
        runtime_self_tested = True
        name = "test"
        runtime = "cpu"
        def detect_regions(self, _frame): return []

    mapped = RegisteredClassMappedDetector(
        Inner(), ["car", "boat", "ship", "bicycle", "people", "motor", "awning-tricycle"], "test-model")
    labels_by_id = mapped.class_names
    vehicle_labels = {labels_by_id[class_id] for class_id in mapped.vehicle_class_ids}
    person_labels = {labels_by_id[class_id] for class_id in mapped.person_class_ids}
    assert "car" in vehicle_labels and "bicycle" in vehicle_labels and "motor" in vehicle_labels
    assert "boat" not in vehicle_labels and "ship" not in vehicle_labels
    assert "people" in person_labels


def test_launcher_build_failure_does_not_trigger_npm_ci_loop():
    root = Path(__file__).parents[2]
    startup = (root / "scripts/ops/startup.py").read_text(encoding="utf-8")
    vite = (root / "frontend/vite.config.ts").read_text(encoding="utf-8")
    recovery = (root / "frontend/offline/index.html").read_text(encoding="utf-8")
    assert "Dependency tidak akan dipasang ulang otomatis" in startup
    assert "max_attempts = 1" in startup
    assert 'command === "serve"' in vite
    assert 'diagnostic' in recovery and 'reason_code' in recovery
    assert "Periksa kembali" in recovery
    assert "retrying dalam 30 detik" not in recovery.lower()


def test_recovery_status_api_exposes_command_exit_code_and_diagnostics(monkeypatch, tmp_path):
    from app.main import frontend_status, APP_VERSION, APP_INSTALLATION_ID, APP_FRONTEND_SOURCE_FINGERPRINT
    status_path = tmp_path / "frontend-repair-status.json"
    status_path.write_text(json.dumps({
        "state": "build_failed", "message": "Build gagal", "attempt": 1, "max_attempts": 1,
        "release_version": APP_VERSION, "installation_id": APP_INSTALLATION_ID,
        "source_fingerprint": APP_FRONTEND_SOURCE_FINGERPRINT,
        "diagnostic": "Could not resolve entry module", "command": "npm run build",
        "exit_code": 1, "reason_code": "vite_build_failed", "log_path": str(tmp_path / "startup.log"),
    }), encoding="utf-8")
    monkeypatch.setenv("DVP_FRONTEND_REPAIR_STATE", str(status_path))
    monkeypatch.setattr("app.main.FRONTEND_DIST", tmp_path / "no-dist")
    response = frontend_status()
    assert response["repair"]["state"] == "build_failed"
    assert response["repair"]["diagnostic"] == "Could not resolve entry module"
    assert response["repair"]["command"] == "npm run build"
    assert response["repair"]["exit_code"] == 1
    assert response["repair"]["reason_code"] == "vite_build_failed"


def test_ai_analysis_page_names_road_users_not_general_vehicle_classes():
    root = Path(__file__).parents[2]
    source = (root / "frontend/src/analysis/App.jsx").read_text(encoding="utf-8")
    assert "Pengguna jalan yang terdeteksi" in source
    assert "orang, sepeda, mobil, sepeda motor, bus, truk, van" in source
    assert "detection_filter.raw_detector_observations" in source
    assert "analysis-domain-warning" in source
    assert "tidak dapat memperbaiki objek jalan yang salah diprediksi" in source


def test_missing_frontend_packages_checks_vite_react_tailwind_and_icons(monkeypatch, tmp_path):
    from scripts.ops import startup
    frontend = tmp_path / "frontend"
    modules = frontend / "node_modules"
    monkeypatch.setattr(startup, "FRONTEND", frontend)
    for relative in (
        "vite/bin/vite.js", "@vitejs/plugin-react/package.json", "@tailwindcss/vite/package.json",
        "react/package.json", "react-dom/package.json", "lucide-react/package.json",
        "typescript/package.json", "esbuild/bin/esbuild",
    ):
        path = modules / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    if os.name == "nt":
        native = modules / ("@esbuild/win32-arm64" if "arm" in __import__("platform").machine().casefold() else "@esbuild/win32-x64") / "esbuild.exe"
        native.parent.mkdir(parents=True, exist_ok=True)
        native.write_bytes(b"native-binary-placeholder")
    assert startup.missing_frontend_packages() == []
    (modules / "vite/bin/vite.js").unlink()
    assert "vite" in startup.missing_frontend_packages()


def test_frontend_domain_warning_is_visible_for_generic_coco():
    root = Path(__file__).parents[2]
    source = (root / "frontend/src/analysis/App.jsx").read_text(encoding="utf-8")
    service = (root / "backend/app/services/ai_analysis_queue.py").read_text(encoding="utf-8")
    assert "generic_coco_not_drone_validated" in source
    assert "detector_domain_validation" in service
    assert "Filter kelas hanya membuang kategori" in service


def test_detector_domain_validation_marks_generic_coco_as_not_drone_validated():
    from app.services.ai_analysis_queue import _detector_domain_validation

    class GenericCoco:
        name = "YOLOX-S COCO · OpenCV DNN"
        dataset_name = "COCO 2017"
        model_note = "Generic COCO detector; neither checkpoint is drone-specific."

    result = _detector_domain_validation(GenericCoco())
    assert result["status"] == "generic_coco_not_drone_validated"
    assert result["drone_specialized"] is False
    assert "tidak dapat mengubah prediksi" in result["note"]


def test_startup_never_publishes_multi_attempt_frontend_repair_state():
    root = Path(__file__).parents[2]
    startup = (root / "scripts/ops/startup.py").read_text(encoding="utf-8")
    assert "max_attempts=3" not in startup
    assert "bounded retries" not in startup
    assert "single bounded attempt" in startup
    install_state = startup[startup.index('write_frontend_repair_state(launcher.env, "installing_dependencies"'):]
    install_state = install_state.split("install_ok = launcher.run", 1)[0]
    assert "max_attempts=1" in install_state
