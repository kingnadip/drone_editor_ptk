from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

from app.api import routes_sources
from app.services.traffic_intelligence import (
    _estimate_camera_transform, _tracking_identity_continuity, _transform_box_xyxy,
)

ROOT = Path(__file__).resolve().parents[2]


def test_single_video_url_is_queued_for_one_shot_processing_without_source_row(monkeypatch):
    cfg = {"youtube": {"sources": [], "videos": [], "node_keywords": ["Simpang Merdeka"]}}
    calls = []
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    jobs = {}
    scheduled = []
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_schedule_report_video_job", lambda job_id: scheduled.append(job_id) or True)
    monkeypatch.setattr(routes_sources, "_youtube_source_kind", lambda *args: ("video", "abcdefghijk", "https://youtu.be/abcdefghijk"))
    body = routes_sources.YouTubeSourceBody(
        source_url="https://youtu.be/abcdefghijk", scope="auto", label="Simpang Merdeka",
        node_keywords=["Simpang Merdeka"], poll_interval_minutes=5,
        enabled=True, rights_confirmed=False, auto_download_youtube=False,
    )
    result = routes_sources.save_youtube_source(body)

    assert result["one_shot_queued"] is True
    assert result["source_saved"] is False
    assert result["history_persisted"] is True
    assert len(scheduled) == 1
    assert jobs[scheduled[0]]["video_id"] == "abcdefghijk"
    assert "url" not in jobs[scheduled[0]]
    assert cfg["youtube"]["sources"] == []
    assert cfg["youtube"]["videos"] == []


def test_playlist_name_match_is_decided_before_metadata_scan(monkeypatch):
    monkeypatch.setattr(routes_sources, "_source_identity_references", lambda _parent: ["Simpang Merdeka"])
    monkeypatch.setattr(routes_sources, "_report_source_name_match", lambda candidate, parent: {
        "matched": "Simpang Merdeka" in str(candidate.get("title")), "score": 0.96})
    monkeypatch.setattr(routes_sources, "discover_youtube_source", lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError("playlist title match must short-circuit before metadata discovery")))
    result = routes_sources._playlist_relevance(
        {"title": "Live Simpang Merdeka", "url": "https://www.youtube.com/playlist?list=PL1234567890"},
        {"location_label": "Simpang Merdeka"},
    )
    assert result["relevant"] is True
    assert result["stage"] == "container_registered"
    assert result["sampled_items"] == 0


def test_camera_motion_affine_transform_compensates_tracker_boxes():
    rng = np.random.default_rng(7)
    previous = np.zeros((120, 213), dtype=np.uint8)
    for _ in range(350):
        x = int(rng.integers(4, 209))
        y = int(rng.integers(4, 116))
        radius = int(rng.integers(1, 4))
        cv2.circle(previous, (x, y), radius, int(rng.integers(90, 256)), -1)
    shift = np.float32([[1, 0, 2.0], [0, 1, -1.0]])
    current = cv2.warpAffine(previous, shift, (previous.shape[1], previous.shape[0]))

    matrix, diagnostics = _estimate_camera_transform(cv2, previous, current, 639, 360)

    assert matrix is not None
    assert diagnostics["status"] == "ok"
    assert diagnostics["inlier_ratio"] >= 0.30
    compensated = _transform_box_xyxy([100, 100, 200, 200], matrix)
    assert 105 <= compensated[0] <= 107
    assert 96 <= compensated[1] <= 98


def test_persistent_data_migration_copies_without_overwriting_existing_data(tmp_path):
    app_root = tmp_path / "application"
    legacy = app_root / "data"
    target = tmp_path / "user-data"
    (legacy / "source_manager").mkdir(parents=True)
    (legacy / "source_manager" / "history.json").write_text('{"old": true}', encoding="utf-8")
    (legacy / "config.json").write_text('{"legacy": true}', encoding="utf-8")
    (target / "source_manager").mkdir(parents=True)
    (target / "source_manager" / "history.json").write_text('{"new": true}', encoding="utf-8")

    result = subprocess.run([
        sys.executable, str(ROOT / "scripts" / "ops" / "prepare_persistent_data.py"),
        "--root", str(app_root), "--target", str(target),
    ], capture_output=True, text=True, check=True)

    assert (target / "config.json").read_text(encoding="utf-8") == '{"legacy": true}'
    assert (target / "source_manager" / "history.json").read_text(encoding="utf-8") == '{"new": true}'
    assert (legacy / "source_manager" / "history.json").exists()
    conflicts = list((target / "_migration_conflicts").rglob("history.json"))
    assert len(conflicts) == 1
    assert conflicts[0].read_text(encoding="utf-8") == '{"old": true}'
    assert "Data lama diperiksa" in result.stdout


def test_startup_migrates_data_before_database_and_does_not_block_on_ai_before_api():
    start = (ROOT / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    assert start.index("prepare_persistent_data.py") < start.index('"--init-db"')
    main_body = start.split("def main() -> int:", 1)[1]
    assert "prepare_data(launcher" in main_body and "run_server(launcher" in main_body
    assert "initialize_database(launcher" not in main_body
    assert "INSTALL_AI_PIPELINE_AUTO.bat" not in main_body
    assert "CHECK_AI_LOCAL.bat" not in main_body


def test_unique_count_is_withheld_when_tracker_identity_continuity_breaks():
    reliable = _tracking_identity_continuity(camera_transform_failures=0, sampled_frames=8)
    reset = _tracking_identity_continuity(camera_transform_failures=1, sampled_frames=8)
    too_few = _tracking_identity_continuity(camera_transform_failures=0, sampled_frames=1)

    assert reliable["reliable"] is True
    assert reset["reliable"] is False
    assert too_few["reliable"] is False
    assert "tidak diterbitkan" in reset["note"]


def test_manual_retry_controls_are_removed_from_main_work_queues():
    targets = [
        ROOT / "frontend/src/downloader/components/DownloadQueue.tsx",
        ROOT / "frontend/src/downloader/components/BatchSummary.tsx",
        ROOT / "frontend/src/trimmer/pages/Operations.jsx",
        ROOT / "frontend/src/trimmer/pages/Models.jsx",
    ]
    for target in targets:
        content = target.read_text(encoding="utf-8")
        assert "onRetryJob" not in content
        assert "onRetryFailed" not in content
        assert "retryFailed" not in content


def test_ai_bootstrap_uses_small_no_login_nanodet_and_skips_torch():
    start = (ROOT / "start.bat").read_text(encoding="utf-8")
    bootstrap = (ROOT / "scripts/ops/prepare_ai_pipeline.py").read_text(encoding="utf-8")
    assert "TORCH_HOME=%ADT_DATA_DIR%\\models\\torch" not in start
    assert "HF_HOME=%ADT_DATA_DIR%\\models\\huggingface" not in start
    assert "RT-DETRv4-S" in bootstrap and "YOLOX-S" in bootstrap and "fallback" in bootstrap.casefold()
    assert "evidence suite opsional" in bootstrap
    assert "ground-truth berlabel" in bootstrap
    assert "prepare_additional_pretrained_models()" not in bootstrap
    assert "pip install torch" not in bootstrap


def test_source_visual_scan_is_retired_for_all_video_ids(monkeypatch):
    cfg = {"youtube": {"sources": [{
        "source_id": "src-1", "scope": "streams", "identification_visual_status": "sample_irrelevant_needs_review",
        "identification_visual_history": [{"sampled_video_ids": ["old-video"]}],
        "identification_visual_result": {"sampled_video_ids": ["old-video"]},
    }]}}
    monkeypatch.setattr(routes_sources, "_config", lambda: cfg)
    writes = []
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: writes.append(args))
    same_video = routes_sources._schedule_source_identification_scan("src-1", [{"video_id": "old-video"}])
    new_video = routes_sources._schedule_source_identification_scan("src-1", [{"video_id": "new-video"}])

    assert same_video is False
    assert new_video is False
    assert cfg["youtube"]["sources"][0]["identification_visual_status"] == "sample_irrelevant_needs_review"
    assert writes == []


def test_static_source_and_react_modules_share_the_canonical_visual_framework():
    shared = ROOT / "frontend/src/shared/platform-framework.css"
    public = ROOT / "frontend/public/sources-static/platform-framework.css"
    assert shared.read_bytes() == public.read_bytes()
    dashboard = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    source = (ROOT / "frontend/sources/index.html").read_text(encoding="utf-8")
    assert 'href="/favicon.svg"' in dashboard
    
    import json
    package = json.loads((ROOT / 'frontend/package.json').read_text(encoding='utf-8'))
    assert f'/sources-static/platform-framework.css?v={package["version"]}' in source
    for stale in ("claymorphism.css", "enterprise-clay-contract.css", "platform-motion.css", "claymorphism-unified.css", "platform-experience.css"):
        assert f"/sources-static/{stale}" not in source


def test_persistent_data_migration_uses_environment_for_paths_with_spaces(tmp_path):
    import os
    import shutil

    app_root = tmp_path / "Application Folder"
    helper = app_root / "scripts" / "ops" / "prepare_persistent_data.py"
    helper.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "ops" / "prepare_persistent_data.py", helper)
    legacy = app_root / "data"
    legacy.mkdir(parents=True)
    (legacy / "history.json").write_text('{"history": true}', encoding="utf-8")

    target = tmp_path / "Users" / "HP 04" / "AppData" / "Local" / "DroneVideoPlatform" / "data"
    env = os.environ.copy()
    env["ADT_DATA_DIR"] = str(target)
    env.pop("DVP_DATA_DIR", None)

    result = subprocess.run(
        [sys.executable, str(helper)],
        env=env, capture_output=True, text=True, check=True,
    )

    assert (target / "history.json").read_text(encoding="utf-8") == '{"history": true}'
    assert "Data root aktif" in result.stdout


def test_windows_startup_uses_one_shot_bat_and_environment_for_persistent_path():
    start = (ROOT / "start.bat").read_text(encoding="utf-8")
    launcher = (ROOT / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    managed = (ROOT / "scripts" / "ops" / "run_managed.ps1").read_text(encoding="utf-8")
    storage = (ROOT / "scripts" / "ops" / "resolve_storage.ps1").read_text(encoding="utf-8")
    assert "launch_application.ps1" in start
    assert "DVP_MANAGED_TASK" in managed
    assert "prepare_persistent_data.py" in launcher
    assert 'env["ADT_DATA_DIR"]' in launcher
    assert "$env:ADT_DATA_DIR" in storage
    assert "scripts\\ops\\startup.py" not in start
    assert "--root %ROOT%" not in start
    assert "--target %ADT_DATA_DIR%" not in start

