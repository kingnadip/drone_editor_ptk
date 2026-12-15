from __future__ import annotations

import json
from pathlib import Path


def test_transport_sample_schedule_is_bounded_and_keeps_full_duration():
    from app.services.traffic_intelligence import _build_transport_sample_times

    schedule = _build_transport_sample_times(6 * 60 * 60, 1.0, 480)
    samples = schedule["sample_times"]
    assert len(samples) == 480
    assert schedule["requested_total_samples"] > len(samples)
    assert schedule["sampling_capped"] is True
    assert samples[0] == 0.0
    assert abs(samples[-1] - 6 * 60 * 60) < 1e-6
    assert all(left < right for left, right in zip(samples, samples[1:]))
    assert schedule["effective_sample_fps"] < 1.0


def test_transport_sample_schedule_preserves_requested_rate_for_short_clips():
    from app.services.traffic_intelligence import _build_transport_sample_times

    schedule = _build_transport_sample_times(10, 1.0, 480)
    assert schedule["sampling_capped"] is False
    assert len(schedule["sample_times"]) == 11
    assert schedule["sample_times"][0] == 0.0
    assert schedule["sample_times"][-1] == 10.0


def test_transport_job_status_is_lightweight_and_excludes_report(monkeypatch):
    from app.services import traffic_intelligence

    job_id = "rev87-status-probe"
    monkeypatch.setitem(traffic_intelligence._JOBS, job_id, {
        "job_id": job_id, "status": "completed", "progress": 1.0,
        "stage": "Selesai", "report": {"timeline": [{"x": i} for i in range(480)]},
    })
    status = traffic_intelligence.get_job_status(job_id)
    assert status["status"] == "completed"
    assert status["progress"] == 1.0
    assert "report" not in status


def test_transport_report_is_loaded_only_on_explicit_request(tmp_path, monkeypatch):
    from app.services import traffic_intelligence

    monkeypatch.setattr(traffic_intelligence, "REPORT_DIR", tmp_path)
    job_id = "rev87-report-probe"
    expected = {"job_id": job_id, "timeline": [{"time_s": i} for i in range(3)]}
    (tmp_path / f"{job_id}.json").write_text(json.dumps(expected), encoding="utf-8")
    monkeypatch.delitem(traffic_intelligence._JOBS, job_id, raising=False)
    assert traffic_intelligence.get_job_report(job_id) == expected


def test_transport_page_uses_lazy_reports_and_incremental_timeline_rendering():
    frontend = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "trimmer" / "pages" / "Intelligence.jsx").read_text(encoding="utf-8")
    assert "trafficAnalysisJobStatus(job.job_id)" in frontend
    assert "trafficAnalysisReport(job.job_id)" in frontend
    assert "report.timeline.slice(0, timelineLimit)" in frontend
    assert "Coba muat laporan lagi" in frontend
    assert 'setInterval(() => { if (!document.hidden) loadVisualQueue(false); }, 30000)' in frontend


def test_large_json_responses_are_compressed():
    main = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert "GZipMiddleware" in main
    assert "minimum_size=1024" in main


def test_api_deadline_covers_response_body_not_just_headers():
    api = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "trimmer" / "services" / "api.js").read_text(encoding="utf-8")
    assert api.index("res = await fetch(BASE + path, init);") < api.index("text = await res.text();") < api.index("window.clearTimeout(timeoutId);", api.index("text = await res.text();"))


def test_transport_video_catalog_deduplicates_with_indexed_sql_not_full_path_scan():
    source = (Path(__file__).resolve().parents[1] / "app" / "api" / "routes_intelligence.py").read_text(encoding="utf-8")
    schema = (Path(__file__).resolve().parents[1] / "app" / "database" / "schema.sql").read_text(encoding="utf-8")
    assert "NOT EXISTS (SELECT 1 FROM source_videos AS s WHERE s.path = m.path)" in source
    assert 'CREATE INDEX IF NOT EXISTS ix_source_videos_path ON source_videos(path)' in schema
    assert 'db.query("SELECT path FROM source_videos")' not in source


def test_transport_intelligence_page_is_code_split_from_trimmer_shell():
    app = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "trimmer" / "App.jsx").read_text(encoding="utf-8")
    assert 'lazy(() => import("./pages/Intelligence.jsx"))' in app
    assert "<Suspense fallback=" in app


def test_visual_ai_report_has_manual_retry_after_failed_load():
    page = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "trimmer" / "pages" / "Intelligence.jsx").read_text(encoding="utf-8")
    assert "const loadVisualReport = async (key)" in page
    assert "Coba muat hasil lagi" in page
    assert "visualReportErrors[item.key]" in page
