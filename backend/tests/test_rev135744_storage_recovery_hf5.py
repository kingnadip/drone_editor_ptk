from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "scripts" / "ops"


def test_storage_recovery_is_unique_candidate_only_and_preserves_anchor_backup():
    resolver = (OPS / "resolve_storage.ps1").read_text(encoding="utf-8-sig")
    assert "Get-DvpStorageRecoveryCandidates" in resolver
    assert "Test-DvpSqliteHeader" in resolver
    assert "candidates.Count -gt 1" in resolver
    assert "candidates.Count -eq 0" in resolver
    assert ".before-recovery-" in resolver
    assert "storage-integrity.json" in resolver
    assert "No folder/database baru" in resolver or "Tidak ada folder/database baru" in resolver


def test_storage_diagnostics_are_read_only_and_report_candidates():
    diagnostic = (OPS / "diagnose_storage.ps1").read_text(encoding="utf-8-sig")
    assert "Get-DvpStorageRecoveryCandidates" in diagnostic
    assert "[RECOVERY][UNIQUE]" in diagnostic
    assert "[RECOVERY][AMBIGUOUS]" in diagnostic
    assert "[RECOVERY][NONE]" in diagnostic


def test_normal_start_skips_task_scheduler_and_menu_data_never_mkdirs_missing_storage():
    start = (ROOT / "start.bat").read_text(encoding="utf-8")
    assert "test_24_7.ps1" not in start
    assert "test_24_7_bounded.ps1" not in start
    assert "choice /C" not in start
    assert "Read-Host 'Pilih menu" in start
    menu_data = start[start.index("\n:menu_data\n"):start.index("\n:menu_cleanup\n")]
    assert "mkdir" not in menu_data.casefold()
    assert "Folder data belum ada" in menu_data


def test_launcher_has_temp_fallback_log_when_storage_resolution_fails():
    launcher = (OPS / "launch_application.ps1").read_text(encoding="utf-8-sig")
    assert "launcher-diagnostics" in launcher
    assert "diagnose_storage.ps1" in launcher
