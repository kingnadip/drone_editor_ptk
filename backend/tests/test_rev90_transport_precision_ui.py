from pathlib import Path


def test_transport_ai_uses_only_road_motor_vehicle_labels():
    from app.services.traffic_intelligence import _canonical_road_vehicle
    assert _canonical_road_vehicle({"label": "car", "confidence": .9}) == ("car", .38)
    assert _canonical_road_vehicle({"label": "motorcycle", "confidence": .9}) == ("motorcycle", .58)
    for label in ("boat", "ship", "train", "airplane", "laptop", "tv", "person", "bicycle"):
        assert _canonical_road_vehicle({"label": label, "confidence": .99})[0] is None


def test_auto_node_name_uses_filename_then_metadata_then_content_and_ignores_uploader():
    from app.services.media_library_service import _resolve_node_name, _auto_node_day_key
    assert _resolve_node_name({
        "source_filename": "21.03_19.00_Bptd Jatim_Lancar.mp4",
        "location": "Pelabuhan Ketapang",
        "ocr_text": "Pelabuhan Merak",
    }) == "Pelabuhan Ketapang"
    assert _resolve_node_name({
        "source_filename": "BPTD Jatim - Laporan.mp4",
        "location": "Pelabuhan Ketapang",
    }) == "Pelabuhan Ketapang"
    assert _resolve_node_name({
        "source_filename": "video-001.mp4",
        "location": "",
        "ocr_text": "Papan nama Pelabuhan Ketapang",
    }) == "Pelabuhan Ketapang"
    location, event_date, _ = _auto_node_day_key({
        "source_filename": "BPTD Jatim - Laporan.mp4",
        "location": "Pelabuhan Ketapang",
        "date": "2026-04-03",
    })
    assert location == "Pelabuhan Ketapang"
    assert event_date == "2026-04-03"


def test_trimmer_intelligence_does_not_render_detection_object_as_react_child():
    root = Path(__file__).parents[2]
    ui = (root / "frontend/src/trimmer/pages/Intelligence.jsx").read_text(encoding="utf-8")
    assert "{detectionCountValue(shot.detections)} objek" in ui
    assert "{shot.detections} objek" not in ui


def test_analysis_queue_filters_primary_report_to_road_users_only():
    from app.services import ai_analysis_queue as queue
    from app.services.shared_ai.canonical_vehicle_taxonomy import ROAD_USER_CLASSES

    class Detector:
        class_names = {}
        class_names_by_id = {}

    accepted = ("person", "pedestrian", "people", "bicycle", "bike", "car", "motorcycle",
                "motorbike", "motor", "bus", "truck", "van", "tricycle", "awning-tricycle")
    for label in accepted:
        row, rejection, canonical = queue._filter_analysis_detection(
            {"label": label, "confidence": .95, "box": [.1, .1, .3, .3]}, Detector())
        assert row is not None, (label, rejection)
        assert canonical in ROAD_USER_CLASSES
    for label in ("boat", "ship", "train", "airplane", "plane", "laptop", "umbrella", "bird", "traffic-light"):
        row, rejection, canonical = queue._filter_analysis_detection(
            {"label": label, "confidence": .99, "box": [.1, .1, .3, .3]}, Detector())
        assert row is None, label
        assert canonical not in ROAD_USER_CLASSES
    assert queue.AI_ANALYSIS_DETECTION_POLICY_VERSION == "uaip-transport-ontology-v7-motion-queue"



def test_analysis_and_sources_offer_page_jump_and_select_all():
    root = Path(__file__).parents[2]
    analysis = (root / "frontend/src/analysis/App.jsx").read_text(encoding="utf-8")
    sources = (root / "frontend/public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")
    assert 'Lompat ke halaman antrean' in analysis
    assert 'data-select-youtube-page' in sources
    assert 'data-result-page' in sources


def test_cross_module_source_delete_is_explicit_and_confined_to_managed_downloads(tmp_path):
    import inspect
    from app.services import archive_service
    from app.api import routes_batch
    assert "delete_source_media" in inspect.signature(archive_service.delete_batch).parameters
    assert "delete_source_media" in inspect.signature(archive_service.delete_project).parameters
    assert "delete_source_media" in inspect.signature(routes_batch.delete_project).parameters
    outside = tmp_path / "external-source.mp4"
    outside.write_bytes(b"not-managed")
    result = archive_service._delete_managed_download_across_modules({"path": str(outside)})
    assert result["deleted"] is False
    assert outside.exists()


def test_project_and_batch_delete_ui_exposes_cross_module_media_option():
    root = Path(__file__).parents[2]
    ui = (root / "frontend/src/trimmer/components/BatchActions.jsx").read_text(encoding="utf-8")
    assert "withSourceMedia" in ui
    assert "sinkronkan Source Manager, Downloader, Media Library, dan AI Analysis" in ui
