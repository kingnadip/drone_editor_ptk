import json
from pathlib import Path


def test_rev93_settings_restore_moderate_quality_tolerance_and_migration():
    root = Path(__file__).parents[2]
    config = (root / "backend/app/core/config.py").read_text(encoding="utf-8")
    db = (root / "backend/app/database/db.py").read_text(encoding="utf-8")
    assert '"quality_profile_version": 6' in config
    assert '"max_segment_blur_fraction": 0.18' in config
    assert '"min_good_frame_fraction": 0.80' in config
    assert 'if profile_version < 6:' in db
    assert '"max_segment_blur_fraction": (0.0, 0.18)' in db


def test_rev93_tiny_defect_fallback_is_last_resort_and_enhancement_is_optional():
    root = Path(__file__).parents[2]
    ai = (root / "backend/app/services/ai_service.py").read_text(encoding="utf-8")
    assert "fallback_tolerated_only_if_no_clean_alternative" in ai
    assert "if used_after_duration < 10.0 - 0.05:" in ai
    assert '"Enhancement pass"' not in ai
    assert '"export_policy"' in ai
    assert '"sharpen": False' not in ai
    assert "bad_fraction <= 0.15" in ai


def test_rev93_high_confidence_wrong_area_is_rejected_but_weak_area_evidence_is_not():
    root = Path(__file__).parents[2]
    ai = (root / "backend/app/services/ai_service.py").read_text(encoding="utf-8")
    scene = (root / "backend/app/services/scene_relevance.py").read_text(encoding="utf-8")
    assert 'classifier_scenic >= 0.66' in scene
    assert 'features["area_validation"] = "rejected_wrong_area"' in ai
    assert 'features["auto_select_eligible"] = False' in ai
    assert 'no_scene_model_evidence' in ai


def test_rev93_detection_boxes_are_real_yolox_outputs_and_rendered_with_visible_strokes():
    root = Path(__file__).parents[2]
    ai = (root / "backend/app/services/ai_service.py").read_text(encoding="utf-8")
    player = (root / "frontend/src/trimmer/components/VideoPlayer.jsx").read_text(encoding="utf-8")
    css = (root / "frontend/src/trimmer/styles/app.css").read_text(encoding="utf-8")
    assert 'len(s.detection_snapshots) < 1200' in ai
    assert 'detection_snapshots = detection_snapshots[-1320:]' in ai
    assert 'viewBox={`0 0 ${Math.max(1, Number(activeDetection.frame_width) || 1)}' in player
    assert 'stroke-width: 4' in css
    assert 'player-detection-label-bg' in player


def test_rev93_frontend_uses_shared_trimmer_font_and_lucide_icon_contract():
    root = Path(__file__).parents[2]
    css = (root / "frontend/src/trimmer/styles/app.css").read_text(encoding="utf-8")
    source_css = (root / "frontend/public/sources-static/platform-shell.css").read_text(encoding="utf-8")
    assert '.dvp-platform-shell svg.lucide' in css
    assert '.dvp-platform-shell svg.lucide' in source_css
    assert 'font-family: var(--font) !important' in css


def test_rev93_persistent_data_cleanup_removes_only_known_demo_source_fixtures(tmp_path):
    import importlib.util
    root = Path(__file__).parents[2]
    module_path = root / "scripts/ops/prepare_persistent_data.py"
    spec = importlib.util.spec_from_file_location("prepare_persistent_data_rev93", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    manager = tmp_path / "source_manager"
    manager.mkdir()
    (manager / "config.json").write_text(json.dumps({
        "youtube": {"sources": [
            {"source_id": "e68b1eda019c", "source_url": "https://www.youtube.com/@pantauan-merak/streams",
             "source_origin": "whatsapp_report"},
            {"source_id": "my-real-source", "source_url": "https://www.youtube.com/@mychannel/streams",
             "source_origin": "manual"}],
            "videos": [{"video_id": "abcdefghijk", "playlist_url": "https://www.youtube.com/playlist?list=PLATTACHED123"},
                       {"video_id": "realVideo1234"}]}
    }), encoding="utf-8")
    (tmp_path / "intelligence").mkdir()
    (tmp_path / "intelligence/system_alerts.json").write_text(json.dumps([
        {"message": "WhatsApp · Demo: Streams endpoint temporarily unavailable"},
        {"message": "Real alert"}]), encoding="utf-8")

    removed = module._sanitize_known_demo_source_records(tmp_path)
    cleaned = json.loads((manager / "config.json").read_text(encoding="utf-8"))
    alerts = json.loads((tmp_path / "intelligence/system_alerts.json").read_text(encoding="utf-8"))
    assert removed["sources"] == 1 and removed["videos"] == 1 and removed["alerts"] == 1
    assert [row["source_id"] for row in cleaned["youtube"]["sources"]] == ["my-real-source"]
    assert [row["video_id"] for row in cleaned["youtube"]["videos"]] == ["realVideo1234"]
    assert alerts == [{"message": "Real alert"}]


def test_rev93_persistent_cleanup_removes_placeholder_sqlite_jobs_but_keeps_real_jobs(tmp_path):
    import importlib.util
    import sqlite3
    root = Path(__file__).parents[2]
    module_path = root / "scripts/ops/prepare_persistent_data.py"
    spec = importlib.util.spec_from_file_location("prepare_persistent_data_rev93_sql", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db_dir = tmp_path / "database"
    db_dir.mkdir()
    connection = sqlite3.connect(db_dir / "ai_drone_trimmer.db")
    connection.execute("CREATE TABLE source_video_jobs(job_id TEXT, video_id TEXT, payload_json TEXT)")
    connection.executemany("INSERT INTO source_video_jobs VALUES(?,?,?)", [
        ("demo", "abcdefghijk", "{}"),
        ("real", "realVideo1234", "{}"),
    ])
    connection.commit(); connection.close()
    removed = module._sanitize_known_demo_source_records(tmp_path)
    connection = sqlite3.connect(db_dir / "ai_drone_trimmer.db")
    rows = connection.execute("SELECT job_id FROM source_video_jobs").fetchall()
    connection.close()
    assert removed["sqlite_jobs"] == 1
    assert rows == [("real",)]
