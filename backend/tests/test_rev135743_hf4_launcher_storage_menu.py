from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "scripts" / "ops"


def test_all_batch_launchers_are_utf8_without_bom_and_crlf():
    files = list(ROOT.rglob("*.bat"))
    assert files
    for path in files:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), str(path)
        assert raw.startswith(b"@echo off"), str(path)
        assert b"\r\n" in raw, str(path)
        assert b"\n" not in raw.replace(b"\r\n", b""), str(path)


def test_menu_and_status_remain_available_when_storage_is_unavailable():
    start = (ROOT / "start.bat").read_text(encoding="utf-8")
    menu = start[start.index(":menu\n"):start.index(":menu_run\n")]
    assert "resolve_storage.bat" not in menu
    assert ":status" in start and "diagnose_storage.ps1" in start
    status = (OPS / "status_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "[STORAGE][SAFE]" in status
    assert "Tidak memilih atau membuat database alternatif" in status
    stop = (OPS / "stop_24_7.ps1").read_text(encoding="utf-8-sig")
    control = (OPS / "process_control_cli.ps1").read_text(encoding="utf-8-sig")
    assert "Set-DvpStorageEnvironment -ReadOnly" in stop
    assert "Set-DvpStorageEnvironment -ReadOnly" in control


def test_storage_batch_export_does_not_parse_powershell_output_with_for_f():
    bat = (OPS / "resolve_storage.bat").read_text(encoding="utf-8")
    export = (OPS / "resolve_storage_export.ps1").read_text(encoding="utf-8-sig")
    resolver = (OPS / "resolve_storage.ps1").read_text(encoding="utf-8-sig")
    assert "for /f" not in bat.casefold()
    assert "-CmdFile" in bat and "call \"%DVP_RESOLVE_CMD%\"" in bat
    assert "WriteAllLines($CmdFile" in export
    assert "Set-DvpStorageEnvironment | Out-Null" in export
    assert "Move-Item -LiteralPath $anchorTemp -Destination $anchorPath -Force | Out-Null" in resolver


def test_normal_start_does_not_query_task_scheduler_or_repair_tasks_implicitly():
    start = (ROOT / "start.bat").read_text(encoding="utf-8")
    assert "test_24_7_bounded.ps1" not in start
    assert "test_24_7.ps1" not in start
    assert "call :ensure_admin /start" not in start
    assert "menu 9" in start
    assert "Read-Host 'Pilih menu" in start
    assert "choice /C" not in start


def test_user_docs_are_consolidated_and_legacy_notes_archived():
    root_docs = {p.name for p in ROOT.glob("*.md")}
    assert root_docs == {"README.md", "QUICK_START.md", "CHANGELOG.md", "THIRD_PARTY_AI_NOTICES.md"}
    archive = ROOT / "docs" / "REFERENCE_NOTES_ARCHIVE.zip"
    assert archive.is_file() and archive.stat().st_size > 0
