from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

def test_sync_download_history_exists_and_is_non_destructive():
    source = (ROOT / "backend/app/services/media_library_service.py").read_text(encoding="utf-8")
    assert "def sync_download_history(manager)" in source
    assert "status not in _OK" in source
    assert "if not path.is_file() or path.stat().st_size <= 0" in source
    assert "register_download(" in source

def test_scheduler_has_unattended_boot_backend_and_interactive_logon_dashboard():
    source = (ROOT / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    backend = (ROOT / "scripts/ops/run_backend_managed.ps1").read_text(encoding="utf-8-sig")
    dashboard = (ROOT / "scripts/ops/dashboard_login.ps1").read_text(encoding="utf-8-sig")
    assert "DVP-UAIP-Backend-24x7" in source
    assert "DVP-UAIP-Dashboard-AtLogOn" in source
    assert "<LogonTrigger>" in source and "<LogonType>InteractiveToken</LogonType>" in source
    assert "<LogonTrigger>" in source and "<LogonType>InteractiveToken</LogonType>" in source
    assert "<Count>255</Count>" in source and "<Interval>PT1M</Interval>" in source
    assert "DVP_AUTO_FRONTEND_REPAIR = '1'" in backend
    assert "DVP_OPEN_BROWSER = '0'" in backend
    repair_launcher = (ROOT / "scripts/ops/frontend_repair_launcher.ps1").read_text(encoding="utf-8-sig")
    assert "$env:DVP_DISABLE_BROWSER =" not in repair_launcher
    assert "$env:DVP_OPEN_BROWSER =" not in repair_launcher
    assert "$sid" in source and "Start-ScheduledTask -TaskName $dashboardTaskName" in source
    assert "Start-ScheduledTask -TaskName 'DVP-UAIP-Backend-24x7'" in dashboard
    assert "-RepetitionInterval" not in source and "<WakeToRun>false</WakeToRun>" in source
    assert "Remove-KnownStaleTask $wakeTaskName" in source and "<Interval>PT5M</Interval>" not in source

def test_scheduler_status_reports_trigger_types():
    source = (ROOT / "scripts/ops/status_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "Triggers:" in source
    assert "BootTrigger" in source and "LogonTrigger" in source  # legacy task diagnostic remains backward-compatible

def test_frontend_preflight_does_not_reject_required_file_guard():
    source = (ROOT / "frontend/scripts_test_rev13533_startup_browser.mjs").read_text(encoding="utf-8")
    assert "if not exist .*run_managed\\.ps1.*goto :bad_scripts" in source
    assert "doesNotMatch(start, /(?:^|\\r?\\n)\\s*(?:call|start)" in source


def test_sync_download_history_is_idempotent_and_ignores_missing_or_pending_files(monkeypatch, tmp_path):
    from app.services import media_library_service

    good = tmp_path / "complete.mp4"
    good.write_bytes(b"video")
    missing = tmp_path / "missing.mp4"
    persisted = set()
    calls = []

    class Batch:
        def to_dict(self):
            return {
                "id": "dl-1", "report_date": "2026-12-08", "jobs": [
                    {"id": "done", "status": "success", "output_path": str(good), "metadata": {}},
                    {"id": "duplicate", "status": "success", "output_path": str(good), "metadata": {}},
                    {"id": "missing", "status": "success", "output_path": str(missing), "metadata": {}},
                    {"id": "pending", "status": "downloading", "output_path": str(good), "metadata": {}},
                ],
            }

    class Manager:
        def list(self):
            return [Batch()]

    monkeypatch.setattr(
        media_library_service.db,
        "query_one",
        lambda _sql, params=(): {"id": 1} if params and params[0] in persisted else None,
    )

    def register(path, metadata, **kwargs):
        key = media_library_service._path_key(path)
        calls.append((key, kwargs))
        persisted.add(key)
        return {"id": len(calls)}

    monkeypatch.setattr(media_library_service, "register_download", register)
    assert media_library_service.sync_download_history(Manager()) == 1
    assert media_library_service.sync_download_history(Manager()) == 0
    assert len(calls) == 1
    assert calls[0][1]["batch_id"] == "dl-1"
    assert calls[0][1]["job_id"] == "done"
