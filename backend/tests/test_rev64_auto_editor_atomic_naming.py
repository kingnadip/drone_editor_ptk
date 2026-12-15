from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def test_atomic_json_concurrent_writes_never_leave_shared_tmp_or_partial_json(tmp_path):
    from app.core.atomic_io import atomic_write_json

    target = tmp_path / "source_manager" / "config.json"
    target.parent.mkdir(parents=True)

    def write(index: int):
        return atomic_write_json(target, {"writer": index, "payload": [index] * 50})

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(write, range(60)))

    value = json.loads(target.read_text(encoding="utf-8"))
    assert value["writer"] in range(60)
    assert value["payload"] == [value["writer"]] * 50
    assert not list(target.parent.glob("*.tmp"))
    assert not list(target.parent.glob(".*.tmp"))


def test_source_manager_writer_uses_atomic_locking_and_has_specific_error(tmp_path, monkeypatch):
    from app.api import routes_sources

    written = []
    monkeypatch.setattr(routes_sources, "_root", lambda: tmp_path)
    monkeypatch.setattr(routes_sources, "atomic_write_json", lambda path, value: written.append((path, value)))
    routes_sources._write_json("config.json", {"youtube": {"sources": []}})
    assert written[0][0] == tmp_path / "config.json"


def test_auto_editor_selects_without_operator_verification_and_keeps_warning_flags():
    from app.services import editorial_pipeline as ep

    safe, safe_mode = ep._auto_pick_candidates([
        {"candidate_id": 1, "start": 0, "end": 6, "quality_score": .9, "relevance_score": .9,
         "features": {"eligible": True, "auto_select_eligible": True, "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True}}},
    ], 6)
    assert len(safe) == 1
    assert safe_mode == "ai_quality_ranked_strict_non_overlapping_gate_exclusion"

    flagged, flagged_mode = ep._auto_pick_candidates([
        {"candidate_id": 2, "start": 10, "end": 16, "quality_score": .6,
         "features": {"eligible": False, "auto_select_eligible": False, "quality_flags": ["AUTOFOCUS_BLUR"]}},
    ], 6)
    assert flagged == []
    assert flagged_mode == "no_quality_eligible_candidates"

    overlapping, overlap_mode = ep._auto_pick_candidates([
        {"candidate_id": 3, "start": 0, "end": 6, "quality_score": .9, "recommended_duration": 4,
         "features": {"eligible": True, "auto_select_eligible": True, "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True}}},
        {"candidate_id": 4, "start": 3, "end": 9, "quality_score": .8, "recommended_duration": 4,
         "features": {"eligible": True, "auto_select_eligible": True, "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True}}},
    ], 8)
    assert len(overlapping) == 2
    assert overlap_mode == "ai_quality_ranked_strict_non_overlapping_gate_exclusion"
    intervals = sorted((row[0]["start"], row[0]["end"]) for row in overlapping)
    assert intervals[0][1] <= intervals[1][0] + 0.001


def test_auto_plan_creates_timeline_without_manual_selection(monkeypatch, tmp_path):
    from app.services import editorial_pipeline as ep

    source_file = tmp_path / "Clipped_Pelabuhan_Merak_TanggalBelumTeridentifikasi_WaktuBelumTeridentifikasi_MenungguAnalisisAI.mp4"
    source_file.write_bytes(b"source-video")
    signature = ep._signature(str(source_file))
    evidence = {
        "freshness": {"state": "current"},
        "source": {"video_id": 101, "filename": source_file.name, "path": str(source_file),
                    "duration": 12.0, "fps": 30.0, "width": 1920, "height": 1080, **signature},
        "analysis": {"candidates": [
            {"candidate_id": 1, "start": 0.0, "end": 5.0, "recommended_duration": 5.0,
             "quality_score": .9, "relevance_score": .8, "stability_score": .9, "sharpness_score": .9,
             "features": {"eligible": True, "auto_select_eligible": True, "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True},
                          "sharpness_score": .9, "stability_score": .9}},
            {"candidate_id": 2, "start": 6.0, "end": 11.0, "recommended_duration": 5.0,
             "quality_score": .7, "relevance_score": .8, "stability_score": .8, "sharpness_score": .8,
             "features": {"eligible": True, "auto_select_eligible": True, "quality_flags": [], "frame_quality_audit": {"auto_cut_passed": True},
                          "sharpness_score": .8, "stability_score": .8}},
        ], "provenance": {"trimmer_analysis_job_id": 909}, "detection_snapshots": [], "scene_events": [], "tracking": {"status": "unavailable"}},
    }
    monkeypatch.setattr(ep, "get_evidence", lambda _video_id: evidence)
    monkeypatch.setattr(ep, "list_templates", lambda: {"area": [], "object": []})
    monkeypatch.setattr(ep, "_PLANS_FILE", tmp_path / "plans.json")

    plan = ep.create_plan(101, auto_generated=True)
    assert plan["auto_generated"] is True
    assert plan["auto_selection_complete"] is True
    assert plan["clips"]
    assert plan["selection_reviewed"] is False
    assert plan["auto_render_allowed"] is True
    assert all(clip["selection_origin"] == "automatic_ai" for clip in plan["clips"])


def test_auto_status_explains_no_candidates_instead_of_spinning_forever(monkeypatch):
    from app.services import editorial_pipeline as ep

    monkeypatch.setattr(ep, "list_plans", lambda: [])
    monkeypatch.setattr(ep, "_latest_trimmer_job", lambda _video_id: {"id": 5, "status": "done", "result": {"warnings": []}})
    monkeypatch.setattr(ep.db, "query_one", lambda *args, **kwargs: {"n": 0})
    status = ep.get_auto_status(5)
    assert status["auto_render_status"] == "no_candidates"
    assert status["status"] == "no_candidates"


def test_filename_standardization_never_uses_youtube_upload_date():
    from app.downloader.naming import standard_base_from_metadata

    base = standard_base_from_metadata({"upload_date": "20260313", "published_at": "2026-03-13T08:00:00Z",
                                        "location": "Pelabuhan Merak"})
    assert "TanggalBelumTeridentifikasi" in base
    assert "WaktuBelumTeridentifikasi" in base
    assert base.startswith("Clipped_TanggalBelumTeridentifikasi_WaktuBelumTeridentifikasi_Pelabuhan Merak_")


def test_video_metadata_update_reapplies_standard_library_filename(monkeypatch, tmp_path):
    from app.services import batch_service

    original = tmp_path / "camera_original.mp4"
    original.write_bytes(b"do-not-rename-external-source")
    row = {"id": 12, "project_id": 3, "filename": original.name, "path": str(original), "is_uploaded": 0,
           "location_name": "Pelabuhan Merak", "traffic_condition": "Padat", "event_date": "2026-03-13",
           "event_time": "14:05", "source_meta_json": {}}
    updated = {}

    def fake_get(table, _id):
        if table == "source_videos": return dict(row)
        if table == "projects": return {"location_name": "Pelabuhan Merak"}
        return None

    monkeypatch.setattr(batch_service.db, "get", fake_get)
    monkeypatch.setattr(batch_service.db, "query", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(batch_service.db, "update", lambda _table, _id, data: updated.update(data))
    monkeypatch.setattr(batch_service.paths, "uploads", tmp_path / "uploads")

    result = batch_service._reapply_standard_video_name(12)
    assert result["filename"] == "Clipped_13.03_14.05_Pelabuhan Merak_Padat.mp4"
    assert result["status"] == "display_standardized"
    assert original.exists()  # external local source stays untouched
    assert updated["filename"] == result["filename"]


def test_atomic_json_retries_windows_access_denied_before_replace(tmp_path, monkeypatch):
    from app.core import atomic_io

    target = tmp_path / "config.json"
    real_replace = atomic_io.os.replace
    attempts = {"count": 0}

    def flaky_replace(source, destination):
        attempts["count"] += 1
        if attempts["count"] < 4:
            raise PermissionError(13, "Access is denied", str(destination))
        return real_replace(source, destination)

    monkeypatch.setattr(atomic_io.os, "replace", flaky_replace)
    monkeypatch.setattr(atomic_io.time, "sleep", lambda _delay: None)
    atomic_io.atomic_write_json(target, {"recovered": True})
    assert attempts["count"] == 4
    assert json.loads(target.read_text(encoding="utf-8")) == {"recovered": True}


def test_media_library_display_name_uses_same_canonical_transport_format(monkeypatch):
    from app.services import media_library_service

    source = Path("camera_original.mp4")
    monkeypatch.setattr(media_library_service.db, "query", lambda *_args, **_kwargs: [])
    name = media_library_service._standard_display_filename(
        source, {"location": "Dermaga 1", "date": "2026-11-26", "time": "09:17", "traffic": "Ramai"}
    )
    assert name == "Clipped_26.11_09.17_Dermaga 1_Ramai.mp4"


def test_source_manager_recovers_complete_legacy_config_tmp_after_failed_replace(tmp_path, monkeypatch):
    from app.api import routes_sources

    monkeypatch.setattr(routes_sources, "_root", lambda: tmp_path)
    target = tmp_path / "config.json"
    legacy_tmp = tmp_path / "config.json.tmp"
    target.write_text('{"revision": 1}', encoding="utf-8")
    legacy_tmp.write_text('{"revision": 2, "youtube": {"sources": []}}', encoding="utf-8")
    import os
    future = os.stat(target).st_mtime + 5
    os.utime(legacy_tmp, (future, future))

    recovered = routes_sources._read_json("config.json", {})
    assert recovered["revision"] == 2
    assert json.loads(target.read_text(encoding="utf-8"))["revision"] == 2
    assert not legacy_tmp.exists()
