from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys

import cv2
import numpy as np

from app.api import routes_sources
from app.services import monitoring_intelligence, traffic_intelligence, video_fingerprint


def test_monitoring_title_normalizes_case_quotes_separators_and_time_formats():
    title = '"REST AREA km 57" | "Jam 08:45 WIB" | "SELASA, 24/11/2026" | "KONDISI MACET TOTAL"'
    result = monitoring_intelligence.normalize_monitoring_title(
        title, node_keywords=["Rest Area KM57"]
    )
    assert result["canonical_title"] == "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Macet"
    assert result["recognition_status"] == "identified"
    assert result["source_title_raw"] == title
    assert result["completeness_score"] == 100


def test_monitoring_title_without_zone_or_with_wrong_weekday_requires_review():
    no_zone = monitoring_intelligence.normalize_monitoring_title(
        "Rest Area KM 57 | 08.45 | 24/11/2026 | PADAT"
    )
    wrong_day = monitoring_intelligence.normalize_monitoring_title(
        "Rest Area KM 57 | 08.45 WIB | Rabu, 24 November 2026 | PADAT"
    )
    # The timezone is optional; the title's weekday/date/time remain explicit.
    assert no_zone["recognition_status"] == "identified"
    assert any("Zona waktu" in warning for warning in no_zone["warnings"])
    assert wrong_day["recognition_status"] == "identified"
    assert wrong_day["weekday_corrected_from_source"] is True
    assert any("tidak sesuai tanggal" in warning for warning in wrong_day["warnings"])
    assert no_zone["event_key"] is None
    assert wrong_day["event_key"] is not None


def test_metadata_does_not_treat_youtube_publication_time_as_event_time_or_duplicate():
    item = {
        "video_id": "abcdefghijk",
        "title": "Pantauan Rest Area KM 57",
        "published_at": "2026-11-24T01:45:00Z",
    }
    fields = routes_sources._youtube_event_fields(item, {})
    assert fields["date"] is None
    assert fields["time"] is None
    assert routes_sources._youtube_standard_identity_key(item, {}) is None
    assert routes_sources._youtube_download_base_name(item, {}).startswith("TanggalBelumTeridentifikasi_WaktuBelumTeridentifikasi_Rest Area KM 57_")


def test_explicit_node_local_datetime_can_name_without_timezone_label_but_not_auto_deduplicate():
    item = {
        "video_id": "abcdefghijk",
        "title": "Rest Area KM 57 | 08.45 | Selasa, 24 November 2026 | Padat",
    }
    assert routes_sources._youtube_download_base_name(item, {}).startswith("24.11_08.45_Rest Area KM 57_")
    # Complete event metadata supports naming, but does not prove that two files are the same view.
    assert routes_sources._youtube_standard_identity_key(item, {}).startswith("canonical_event:")
    assert routes_sources._same_standard_identity_duplicate_map([item], [{**item, "video_id": "lmnopqrstuv"}]) == {}


def test_explicit_report_timezone_can_complete_event_metadata_without_using_publish_time():
    item = {
        "video_id": "report-timezone-1",
        "title": "Pantauan Rest Area KM 57",
        "report_date": "2026-11-24",
        "report_time": "08:45",
        "report_timezone": "WIB",
    }
    source = {"location_label": "Rest Area KM 57"}
    fields = routes_sources._youtube_event_fields(item, source)
    assert fields["date"] == "2026-11-24"
    assert fields["time"] == "08:45"
    assert fields["timezone"] == "WIB"
    assert routes_sources._youtube_standard_identity_key(item, source) is not None


def test_calibration_validation_accepts_meter_line_and_rejects_nonfinite_values():
    valid = {
        "node_key": "km57_cam01",
        # Fifth independently measured correspondence validates the homography
        # beyond the four points that merely define a planar fit.
        "image_points": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9], [0.37, 0.62]],
        "world_points_m": [[0, 0], [100, 0], [100, 100], [0, 100], [33.75, 65]],
        "centerline_image_points": [[0.5, 0.1], [0.5, 0.9]],
        "counting_line_station_m": 50,
        "direction_positive_label": "Ke arah selatan",
    }
    normalized = traffic_intelligence.validate_calibration(valid)
    assert normalized["counting_line_station_m"] == 50
    assert normalized["direction_positive_label"] == "Ke arah selatan"
    invalid = {**valid, "counting_line_station_m": float("nan")}
    try:
        traffic_intelligence.validate_calibration(invalid)
    except ValueError as exc:
        assert "finite" in str(exc)
    else:
        raise AssertionError("NaN pada counting line seharusnya ditolak")


class _SyntheticVehicleDetector:
    available = True
    name = "Synthetic test detector"
    vehicle_class_ids = {2}
    class_names = {2: "car"}

    def detect_regions(self, frame):
        # Three stationary vehicles aligned along the centerline. Boxes are in pixels.
        return [
            {"class_id": 2, "label": "car", "confidence": 0.92, "box": [145, 58, 175, 78]},
            {"class_id": 2, "label": "car", "confidence": 0.94, "box": [145, 94, 175, 114]},
            {"class_id": 2, "label": "car", "confidence": 0.93, "box": [145, 130, 175, 150]},
        ]


def _write_test_video(path: Path):
    width, height, fps, frames = 320, 240, 2, 14
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    if not writer.isOpened():
        raise RuntimeError("OpenCV mp4v writer unavailable in this environment")
    # Fixed road texture enables a meaningful static-camera check.
    rng = np.random.default_rng(12)
    base = rng.integers(35, 55, size=(height, width, 1), dtype=np.uint8)
    base = np.repeat(base, 3, axis=2)
    cv2.line(base, (160, 10), (160, 230), (95, 95, 95), 2)
    for y in range(8, 235, 18):
        cv2.circle(base, (20 + (y % 55), y), 2, (180, 180, 180), -1)
    for _ in range(frames):
        frame = base.copy()
        for y in (58, 94, 130):
            cv2.rectangle(frame, (145, y), (175, y + 20), (170, 170, 170), -1)
        writer.write(frame)
    writer.release()


def test_traffic_analysis_only_emits_meter_when_calibrated_and_camera_static(tmp_path, monkeypatch):
    video = tmp_path / "synthetic_queue.mp4"
    _write_test_video(video)
    monkeypatch.setattr(traffic_intelligence, "CALIBRATION_DIR", tmp_path / "calibrations")
    monkeypatch.setattr(traffic_intelligence, "REPORT_DIR", tmp_path / "reports")
    calibration = {
        "node_key": "synthetic_cam",
        # Five independently measured pairs permit leave-one-out validation.
        "image_points": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9], [0.37, 0.62]],
        "world_points_m": [[0, 0], [100, 0], [100, 100], [0, 100], [33.75, 65]],
        "centerline_image_points": [[0.5, 0.1], [0.5, 0.9]],
        "lane_centerlines_image_points": [[[0.5, 0.1], [0.5, 0.9]]],
        "road_polygon_image": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]],
        "counting_line_station_m": 50,
        "min_queue_vehicles": 3,
        "slow_speed_threshold_kmh": 5,
        "max_vehicle_gap_m": 30,
    }
    report = traffic_intelligence.analyze_video(
        video, _SyntheticVehicleDetector(), calibration=calibration, sample_fps=1, max_seconds=0
    )
    assert report["coverage_complete"] is True
    assert report["analysis_scope"] == "entire_video_duration"
    assert report["sampled_until_s"] == report["last_decodable_frame_time_s"]
    assert report["detector_inference_performed"] is True
    assert report["vehicle_count_unique"] == 3
    assert report["calibration"]["valid_for_meter_measurement"] is True
    assert report["queue_measurement"]["available"] is True
    assert report["queue_measurement"]["visible_queue_span_max_m"] is not None
    assert report["queue_measurement"]["queue_length_max_m"] is None
    assert report["queue_measurement"]["full_queue_length_available"] is False
    assert report["calibration"]["validation_mode"] == "leave_one_out_cross_validation"
    assert report["calibration"]["leave_one_out_rmse_m"] <= 1.0
    assert report["confidence_index"] >= 80
    assert report["flow_measurement"]["available"] is True
    assert report["vehicle_counts_by_class"]["car"] == 3

    confirmed = {
        **calibration,
        "queue_head_visible_confirmed": True,
        "queue_tail_visible_confirmed": True,
    }
    full_queue_report = traffic_intelligence.analyze_video(
        video, _SyntheticVehicleDetector(), calibration=confirmed, sample_fps=1, max_seconds=10
    )
    assert full_queue_report["queue_measurement"]["full_queue_length_available"] is True
    assert full_queue_report["queue_measurement"]["queue_length_max_m"] == full_queue_report["queue_measurement"]["visible_queue_span_max_m"]

    visual_only = traffic_intelligence.analyze_video(
        video, _SyntheticVehicleDetector(), calibration=None, sample_fps=1, max_seconds=10
    )
    assert visual_only["vehicle_count_unique"] == 3
    assert visual_only["queue_measurement"]["queue_length_max_m"] is None
    assert visual_only["median_speed_kmh"] is None
    assert any("Tidak ada kalibrasi" in warning for warning in visual_only["warnings"])


def test_fingerprint_similarity_never_claims_automatic_deduplication():
    left = {"hashes": ["0000000000000000", "1111111111111111", "2222222222222222", "3333333333333333"], "duration_s": 30}
    right = {"hashes": ["0000000000000000", "1111111111111111", "2222222222222222", "3333333333333333"], "duration_s": 30}
    result = video_fingerprint.compare_fingerprints(left, right)
    assert result["candidate"] is True
    assert result["auto_deduplicate"] is False


def test_torch_hardware_and_status_probes_do_not_import_torch_into_api_process():
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    code = r'''import sys
from app.services import hardware_service, video_temporal_suite, pretrained_visual_suite
hardware_service.detect(force=True)
video_temporal_suite.status()
pretrained_visual_suite.suite_status()
assert "torch" not in sys.modules, "a startup/status path imported torch in the API worker"
print("isolated-torch-probe-ok")'''
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root / "backend")
    result = subprocess.run([sys.executable, "-c", code], cwd=root, env=env,
                            capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "isolated-torch-probe-ok" in result.stdout


def test_all_module_modals_use_the_same_trimmer_shell():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "frontend"
    shared = (root / "src/shared/Modal.tsx").read_text(encoding="utf-8")
    trimmer = (root / "src/trimmer/components/ui.jsx").read_text(encoding="utf-8")
    downloader = (root / "src/downloader/components/SettingsPanel.tsx").read_text(encoding="utf-8")
    compiler_export = (root / "src/compiler/components/ExportDialog.jsx").read_text(encoding="utf-8")
    compiler_missing = (root / "src/compiler/components/MissingMedia.jsx").read_text(encoding="utf-8")
    platform = (root / "src/shared/PlatformDialog.tsx").read_text(encoding="utf-8")
    sources = (root / "public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")
    menu = (root / "src/menu/main.js").read_text(encoding="utf-8")
    dashboard = (root / "src/menu/HomeDashboard.jsx").read_text(encoding="utf-8")
    dashboard_entry = (root / "src/menu/main.jsx").read_text(encoding="utf-8")
    for part in (shared, trimmer, downloader, compiler_export, compiler_missing, platform, sources, menu, dashboard):
        assert "modal-backdrop" in part or "SharedModal" in part or "<Modal" in part
    assert 'className="modal-head"' in shared
    assert 'modal-body' in shared
    assert 'className="modal-foot"' in shared
    assert "statusDialogOpen" in dashboard and "<Modal" in dashboard
    assert "onClose={() => setStatusDialogOpen(false)}" in dashboard
    assert "HomeDashboard" in dashboard_entry and "PlatformShell" in dashboard
    assert "dataset.dvpDialogBackdrop" in sources
    assert (root / "src/shared/design-system.css").read_text(encoding="utf-8") == \
           (root / "public/sources-static/design-system.css").read_text(encoding="utf-8")


def test_optional_torch_bootstrap_uses_short_external_cpu_wheels_without_importing_torch_in_api_process():
    root = Path(__file__).resolve().parents[2]
    suite = (root / "backend" / "app" / "services" / "pretrained_visual_suite.py").read_text(encoding="utf-8")
    probe = (root / "scripts" / "ops" / "torch_runtime_probe.py").read_text(encoding="utf-8")
    assert "DVP_TORCH_SITE" in suite and "--target" in suite
    assert "https://download.pytorch.org/whl/cpu" in suite
    assert "download.pytorch.org/whl/cu" not in suite
    assert "subprocess.run" in suite and "torch_runtime_probe.py" in suite
    assert "sys.path.insert(0, _torch_site)" in probe


def test_canonical_duplicate_identity_ignores_condition_revision():
    base = {"recorded_date": "2026-11-24", "recorded_time": "08:45",
            "recorded_timezone": "WIB", "parsed_location": "Rest Area KM 57"}
    first = {**base, "recorded_traffic": "Padat", "title": "Drone | Rest Area KM 57"}
    revision = {**base, "recorded_traffic": "Macet", "title": "Drone revisi | Rest Area KM 57"}
    assert routes_sources._youtube_standard_identity_key(first, {}) == routes_sources._youtube_standard_identity_key(revision, {})


def test_event_fields_build_canonical_title_from_report_fallback():
    item = {"title": "Pantauan Rest Area KM 57", "report_date": "2026-11-24",
            "report_time": "08:45", "report_timezone": "WIB", "report_traffic": "Padat"}
    fields = routes_sources._youtube_event_fields(item, {"location_label": "Rest Area KM 57"})
    assert fields["canonical_title"] == "Rest Area KM 57 | Selasa, 24 November 2026 | 08.45 WIB | Padat"
