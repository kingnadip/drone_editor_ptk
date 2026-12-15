from __future__ import annotations

import json

import pytest

from app.api import routes_sources, routes_intelligence
from app.services import ai_service, traffic_intelligence


def test_nanodet_supports_six_and_eight_tensor_export_heads():
    assert ai_service._nanodet_active_strides(6) == (8, 16, 32)
    assert ai_service._nanodet_active_strides(8) == (8, 16, 32, 64)
    with pytest.raises(RuntimeError, match="diharapkan 6 atau 8"):
        ai_service._nanodet_active_strides(7)


def test_nanodet_skips_unpaired_stride_head_instead_of_rejecting_whole_model():
    import numpy as np

    outputs = [
        np.zeros((1, 2704, 80), dtype=np.float32),
        np.zeros((1, 1690, 4, 8), dtype=np.float32),  # Rev67 mismatch: stride-8 regression head is malformed
        np.zeros((1, 676, 80), dtype=np.float32),
        np.zeros((1, 676, 4, 8), dtype=np.float32),
        np.zeros((1, 169, 80), dtype=np.float32),
        np.zeros((1, 169, 4, 8), dtype=np.float32),
    ]
    pairs = ai_service._nanodet_pair_outputs(outputs, input_size=416, class_count=80, reg_max=7)
    assert [row[0] for row in pairs] == [16, 32]
    warnings = ai_service._nanodet_output_warnings(outputs, input_size=416, class_count=80, reg_max=7)
    assert warnings and "anchor" in warnings[0].casefold()


def test_youtube_intake_uses_or_logic_for_independent_evidence_paths():
    source = {"node_keywords": ["Rest Area KM 57"]}
    base = {
        "metadata_screening": {
            "title_gate": {"valid": False, "node_match_score": 0, "weekday_written": False,
                           "date_warning": None, "separator_count": 0},
            "metadata_match": False,
            "name_match": {"matched": False, "score": 0},
            "pipeline_reason": "Belum ada bukti judul atau metadata.",
        },
    }
    cases = [
        ({**base, "metadata_screening": {**base["metadata_screening"], "title_gate": {"valid": True, "node_match_score": .91, "weekday_written": True, "date_warning": None, "separator_count": 3}}}, "title_node_weekday_date_time"),
        ({**base, "metadata_screening": {**base["metadata_screening"], "metadata_match": True, "name_match": {"matched": True, "score": .91}}}, "metadata_node_or_source_match"),
        ({**base, "llm_identity_match": {"matched": True, "score": .90}}, "local_llm_semantic_metadata_match"),
        ({**base, "identification_visual_screening": {"status": "relevant", "repeated_vehicle_evidence": True, "mean_vehicle_confidence": .92}}, "visual_transport_evidence"),
    ]
    for item, expected_basis in cases:
        accepted, detail = routes_sources._youtube_pipeline_eligibility(item, source)
        assert accepted is True
        assert detail["basis"] == expected_basis
    rejected, detail = routes_sources._youtube_pipeline_eligibility(base, source)
    assert rejected is False
    assert detail["basis"] == "awaiting_identity_evidence"


def test_title_gate_is_title_only_and_rejects_visual_or_channel_evidence_bypass():
    source = {"node_keywords": ["Pelabuhan Merak"]}
    valid = {
        "title": "LIVE DARI PELABUHAN MERAK | RABU, 18 MARET 2026 | 17.30 WIB",
        "description": "Keterangan acara lain", "channel_title": "Nama Channel Tidak Relevan",
        "visual_screening": {"status": "relevant", "score": 1.0},
    }
    gate = routes_sources._title_gate_evidence(valid, source)
    assert gate["valid"] is True
    assert gate["weekday_written"] is True
    assert gate["event_date"] == "2026-03-18"
    assert gate["event_time"] == "17.30"

    invalid = {
        **valid,
        "title": "Pemandangan Laut | RABU, 18 MARET 2026 | 17.30 WIB",
        "description": "Pelabuhan Merak live monitoring",
        "channel_title": "Pelabuhan Merak Official",
    }
    gate = routes_sources._title_gate_evidence(invalid, source)
    assert gate["valid"] is False
    assert gate["node_match"] is False


def test_whatsapp_job_storage_recursively_removes_urls(monkeypatch):
    rows = {
        "job-a": {
            "job_id": "job-a", "video_id": "abcdefghijk",
            "url": "https://youtube.com/watch?v=abcdefghijk",
            "source_metadata_item": {
                "title": "Pelabuhan Merak | Rabu, 18 Maret 2026 | 17.30 WIB",
                "watch_url": "https://youtube.com/watch?v=abcdefghijk",
                "formats": [{"format_id": "18", "url": "https://cdn.example/video.mp4"}],
                "channel": {"channel_url": "https://youtube.com/@merak"},
            },
        }
    }
    writes = []
    monkeypatch.setattr(routes_sources, "_read_json", lambda *_args, **_kwargs: rows)
    monkeypatch.setattr(routes_sources.db, "query", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: writes.append((name, value)))
    clean = routes_sources._report_video_jobs()
    assert clean["job-a"]["video_id"] == "abcdefghijk"
    assert "url" not in clean["job-a"]
    assert "watch_url" not in clean["job-a"]["source_metadata_item"]
    assert "url" not in clean["job-a"]["source_metadata_item"]["formats"][0]
    assert "channel_url" not in clean["job-a"]["source_metadata_item"]["channel"]
    assert writes


def test_report_video_job_update_never_persists_url_fields(monkeypatch):
    rows = {"job-b": {"job_id": "job-b", "video_id": "abcdefghijk", "status": "queued"}}
    persisted = {}

    def read_json(*_args, **_kwargs):
        return json.loads(json.dumps(rows))

    def write_json(name, value):
        persisted.update(json.loads(json.dumps(value)))

    monkeypatch.setattr(routes_sources, "_read_json", read_json)
    monkeypatch.setattr(routes_sources, "_write_json", write_json)
    result = routes_sources._update_report_video_job("job-b", {
        "status": "awaiting_rights",
        "source_metadata_item": {
            "title": "Pelabuhan Merak | Rabu, 18 Maret 2026 | 17.30 WIB",
            "webpage_url": "https://youtube.com/watch?v=abcdefghijk",
            "nested": {"playlist_url": "https://youtube.com/playlist?list=PL1234567890"},
        },
        "url": "https://youtube.com/watch?v=abcdefghijk",
    })
    assert result is not None
    serialized = json.dumps(persisted)
    assert "youtube.com" not in serialized
    assert "webpage_url" not in serialized
    assert "playlist_url" not in serialized


def test_transport_job_state_recovers_after_restart_as_interrupted(tmp_path, monkeypatch):
    monkeypatch.setattr(traffic_intelligence, "CALIBRATION_DIR", tmp_path / "calibrations")
    monkeypatch.setattr(traffic_intelligence, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(traffic_intelligence, "JOB_STATE_FILE", tmp_path / "traffic_jobs.json")
    with traffic_intelligence._LOCK:
        traffic_intelligence._JOBS.clear()
    traffic_intelligence._save_job_state("job-restart", {
        "job_id": "job-restart", "status": "running", "progress": 0.42,
        "stage": "Menganalisis video", "video_path": "D:/media/merak.mp4",
        "updated_at": "2026-11-26T08:00:00",
    })
    with traffic_intelligence._LOCK:
        traffic_intelligence._JOBS.clear()
    restored = traffic_intelligence.get_job("job-restart")
    assert restored is not None
    assert restored["status"] == "interrupted"
    assert restored["progress"] == 0.42
    assert "restart" in restored["error"].casefold()
    saved = json.loads((tmp_path / "traffic_jobs.json").read_text(encoding="utf-8"))
    assert saved["job-restart"]["status"] == "interrupted"


def test_transport_completed_report_is_restored_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(traffic_intelligence, "CALIBRATION_DIR", tmp_path / "calibrations")
    monkeypatch.setattr(traffic_intelligence, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(traffic_intelligence, "JOB_STATE_FILE", tmp_path / "traffic_jobs.json")
    (tmp_path / "reports").mkdir(parents=True)
    (tmp_path / "reports" / "job-done.json").write_text(
        json.dumps({"job_id": "job-done", "vehicle_count_unique": 17}), encoding="utf-8")
    with traffic_intelligence._LOCK:
        traffic_intelligence._JOBS.clear()
    restored = traffic_intelligence.get_job("job-done")
    assert restored is not None
    assert restored["status"] == "completed"
    assert restored["report"]["vehicle_count_unique"] == 17


def test_intelligence_catalog_resolves_media_library_metadata(monkeypatch):
    monkeypatch.setattr(routes_intelligence.db, "get", lambda table, key: {
        "id": key, "path": "D:/media/merak.mp4", "filename": "merak.mp4",
        "metadata": {"location": "Pelabuhan Merak", "event_date": "2026-03-18"},
    } if table == "media_library" else None)
    row = routes_intelligence._video_source_record(7, "media_library")
    assert row is not None
    assert row["_catalog_type"] == "media_library"
    assert row["source_meta"]["location"] == "Pelabuhan Merak"



def test_youtube_external_download_is_added_to_shared_library_immediately(tmp_path, monkeypatch):
    from app.services import media_library_service

    video = tmp_path / "merak.mp4"
    video.write_bytes(b"fake-video-content")
    manager_calls = []
    library_calls = []

    class FakeDownloaderHistory:
        def register_external_download(self, path, **kwargs):
            manager_calls.append((str(path), kwargs))

    monkeypatch.setattr(routes_sources, "_DOWNLOAD_MANAGER", FakeDownloaderHistory())
    monkeypatch.setattr(media_library_service, "register_download",
                        lambda path, metadata, **kwargs: library_calls.append((str(path), metadata, kwargs)) or {"id": 17})
    title = "LIVE PELABUHAN MERAK | RABU, 18 MARET 2026 | JAM 17.30 WIB"
    source = {"ephemeral_one_shot": True, "scope": "video", "node_keywords": ["Pelabuhan Merak"],
              "report_metadata": {"location": "Pelabuhan Merak"}, "auto_process": True}
    item = {"video_id": "abcdefghijk", "title": title, "watch_url": "https://youtube.com/watch?v=abcdefghijk",
            "report_metadata": {"location": "Pelabuhan Merak"}}
    item["metadata_screening"] = routes_sources._youtube_metadata_screening(item, source)
    item["analysis_eligibility"] = {"eligible": True, "basis": "title_node_weekday_date_time"}
    routes_sources._register_youtube_download(video, item, source, "whatsapp_report")

    assert len(manager_calls) == 1
    assert manager_calls[0][1]["url"] == ""
    assert manager_calls[0][1]["metadata"]["url_original"] == ""
    assert len(library_calls) == 1
    assert library_calls[0][1]["source_manager_type"] == "whatsapp_report"
    assert library_calls[0][1]["source_video_id"] == "abcdefghijk"
    assert library_calls[0][1]["analysis_eligibility"]["eligible"] is True
    assert "watch_url" not in library_calls[0][1]


def test_whatsapp_rate_limited_job_stays_queued_without_retry_ceiling(monkeypatch):
    job_id = "capacity-wait-job"
    jobs = {job_id: {
        "job_id": job_id, "video_id": "abcdefghijk", "rights_confirmed": True,
        "rate_limit_attempts": 7, "download_quality": 1080,
        "report_metadata": {"location": "Pelabuhan Merak", "date": "2026-03-17", "time": "01:30", "timezone": "WIB"},
        "source_metadata_item": {
            "video_id": "abcdefghijk",
            "title": "Pelabuhan Merak | 01.30 WIB | Selasa, 17 Maret 2026 | Padat",
            "channel_title": "Kanal Pantauan Merak",
        },
    }}
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_existing_media_path_for_video", lambda _video_id: None)
    monkeypatch.setattr(routes_sources, "_update_report_video_job", lambda jid, fields: jobs[jid].update(fields) or jobs[jid])
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"sources": [], "videos": [], "node_keywords": []}})
    monkeypatch.setattr(routes_sources, "_register_report_video_related_sources", lambda *a, **k: {
        "source_ids": [], "scheduled": 0, "warnings": []})
    monkeypatch.setattr(routes_sources, "_download_youtube_authorized", lambda *a, **k: {
        "status": "rate_limited", "retryable": True, "retry_after_seconds": 1800,
        "message": "Capacity window full",
    })
    routes_sources._run_report_video_job(job_id)
    row = jobs[job_id]
    assert row["status"] == "queued_retry"
    assert row["rate_limit_attempts"] == 8
    assert row["next_attempt_at"]
    assert row["stage"] == "Menunggu slot unduh global"


def test_global_download_rate_limit_returns_next_slot_time(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from app.downloader import ytdlp

    now = datetime.now(timezone.utc)
    stamps = [(now - timedelta(minutes=59, seconds=30) - timedelta(seconds=i)).isoformat()
              for i in range(25)]
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {
        "max_downloads_per_hour": 25, "sources": [], "videos": []}})
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default=None: {"timestamps": stamps})
    monkeypatch.setattr(routes_sources, "_write_json", lambda *a, **k: None)
    monkeypatch.setattr(routes_sources, "_DOWNLOAD_MANAGER", None)
    monkeypatch.setattr(routes_sources, "_download_archive_path", lambda: tmp_path / "archive.txt")
    monkeypatch.setattr(routes_sources, "_YOUTUBE_DOWNLOAD_LOCK", __import__("threading").RLock())
    result = routes_sources._download_youtube_authorized({
        "video_id": "abcdefghijk", "watch_url": "https://youtube.com/watch?v=abcdefghijk"
    }, {"download_delay_seconds": 120, "download_quality": 1080})
    assert result["status"] == "rate_limited"
    assert 60 <= result["retry_after_seconds"] <= 3600
