from pathlib import Path


def test_source_manager_uses_rights_confirmation_as_auto_download_switch(monkeypatch):
    from app.api import routes_sources

    config = {"youtube": {"sources": [], "videos": [], "channels": [], "node_keywords": [],
                          "max_downloads_per_hour": 60}}
    monkeypatch.setattr(routes_sources, "_config", lambda: config)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(routes_sources, "_queue_source_initial_jobs",
                        lambda *_args, **_kwargs: {"metadata_queued": True, "identification_visual_queued": False})
    monkeypatch.setattr(routes_sources, "_source_public", lambda row: dict(row))
    monkeypatch.setattr(routes_sources, "_validate_media_mirror", lambda _body: (None, []))
    body = routes_sources.YouTubeSourceBody(
        source_url="https://www.youtube.com/playlist?list=PLRealExample98765",
        scope="playlist", auto_download_youtube=False, rights_confirmed=True,
    )
    result = routes_sources.save_youtube_source(body)
    source = config["youtube"]["sources"][0]
    assert result["source_saved"] is True
    assert source["source_origin"] == "source_manager"
    assert source["auto_download_youtube"] is True
    assert source["rights_confirmed"] is True
    assert source["download_policy"] == "automatic_when_rights_confirmed"
    assert source["source_manager_initial_run"] is True


def test_source_manager_initial_worker_forces_first_discovery_and_download_cycle(monkeypatch):
    from app.api import routes_sources

    source = {"source_id": "manager-1", "source_origin": "source_manager",
              "source_manager_initial_run": True}
    config = {"youtube": {"sources": [source]}}
    calls = []
    monkeypatch.setattr(routes_sources, "_config", lambda: config)
    monkeypatch.setattr(routes_sources, "_write_json", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(routes_sources, "_run_youtube_source",
                        lambda *args, **kwargs: calls.append((args, kwargs)))
    routes_sources._run_report_intake_job("manager-1")
    assert source["source_manager_initial_run"] is False
    assert calls == [(("manager-1", True, True), {})]


def test_auto_export_is_idempotent_and_does_not_duplicate_running_job(monkeypatch):
    from app.services import export_service

    calls = []
    monkeypatch.setattr(export_service.db, "get_settings", lambda: {})
    monkeypatch.setattr(export_service.db, "query", lambda *_args, **_kwargs: [
        {"id": 44, "status": "running", "output_path": None, "attempts": 1}
    ])
    monkeypatch.setattr(export_service, "start_export",
                        lambda *args: calls.append(args) or {"id": 45, "status": "queued"})
    result = export_service.ensure_auto_export(12)
    assert result["status"] == "running"
    assert result["already_scheduled"] is True
    assert calls == []


def test_auto_export_queues_final_when_no_existing_job(monkeypatch):
    from app.services import export_service

    calls = []
    monkeypatch.setattr(export_service.db, "get_settings", lambda: {})
    monkeypatch.setattr(export_service.db, "query", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(export_service, "start_export",
                        lambda *args: calls.append(args) or {"id": 46, "status": "queued"})
    result = export_service.ensure_auto_export(13)
    assert result["status"] == "queued"
    assert result["automatic"] is True
    assert calls == [(13, "final")]


def test_auto_export_respects_existing_successful_output(monkeypatch, tmp_path):
    from app.services import export_service

    output = tmp_path / "final.mp4"
    output.write_bytes(b"video")
    calls = []
    monkeypatch.setattr(export_service.db, "get_settings", lambda: {})
    monkeypatch.setattr(export_service.db, "query", lambda *_args, **_kwargs: [
        {"id": 47, "status": "done", "output_path": str(output), "attempts": 1}
    ])
    monkeypatch.setattr(export_service, "start_export",
                        lambda *args: calls.append(args) or {"id": 48, "status": "queued"})
    result = export_service.ensure_auto_export(14)
    assert result["already_exported"] is True
    assert calls == []


def test_timeline_selection_automatically_hands_off_to_export_worker():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app/services/timeline_service.py").read_text(encoding="utf-8")
    assert "export_service.ensure_auto_export(final_id)" in source
    assert "Selection completion is the hand-off point to the export worker" in source


def test_source_manager_frontend_download_switch_follows_rights_confirmation():
    root = Path(__file__).resolve().parents[2]
    source = (root / "frontend/public/sources-static/sources-dashboard.js").read_text(encoding="utf-8")
    assert 'auto_download_youtube:$("yt-rights-confirmed").checked' in source
    assert 'disabled style="width:auto;margin-right:8px" />Unduh otomatis video yang lolos identifikasi' in source
