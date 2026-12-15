from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "scripts" / "ops"


def test_storage_discovery_is_bounded_and_does_not_scan_entire_drive():
    resolver = (OPS / "resolve_storage.ps1").read_text(encoding="utf-8-sig")
    assert "Get-DvpDiscoveredStorageRoots" in resolver
    assert "$maxDirectories = 2500" in resolver
    assert "$maxDepth = 6" in resolver
    assert "D:\\DVP" in resolver
    assert "node_modules" in resolver and "runtime" in resolver
    assert "Get-ChildItem -LiteralPath $path -Filter 'ai_drone_trimmer.db' -File" in resolver
    assert "Get-ChildItem -LiteralPath 'D:\\'" not in resolver


def test_moved_storage_integrity_markers_are_backed_up_and_rebased():
    resolver = (OPS / "resolve_storage.ps1").read_text(encoding="utf-8-sig")
    assert "markerMatchesPinnedOrigin" in resolver
    assert "markerPayload.data_root = [IO.Path]::GetFullPath([string]$candidate.Data)" in resolver
    assert "markerPayload.database_path = [IO.Path]::GetFullPath([string]$candidate.Database)" in resolver
    assert "markerBackup = $candidate.MarkerPath + '.before-recovery-'" in resolver
    assert "globalBackup = $globalAnchorPath + '.before-recovery-'" in resolver
    assert "Tidak ada folder/database baru yang dibuat" in resolver


def test_scheduler_only_repair_does_not_require_or_create_data_directory():
    installer = (OPS / "install_24_7.ps1").read_text(encoding="utf-8-sig")
    start = (ROOT / "start.bat").read_text(encoding="utf-8")
    assert "[switch]$RepairTasksOnly" in installer
    assert "if ($RepairTasksOnly)" in installer
    assert "DVP_PORTABLE_MODE" in (OPS / "resolve_storage.ps1").read_text(encoding="utf-8-sig")
    assert "Scheduler-only repair: STOP markers retained" in installer
    assert "-RepairTasksOnly" in start
    assert "New-Item -ItemType Directory -Path $env:DVP_DATA_DIR" not in installer


def test_scheduler_uses_passwordless_interactive_token_and_status_is_resilient():
    installer = (OPS / "install_24_7.ps1").read_text(encoding="utf-8-sig")
    status = (OPS / "status_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "<LogonType>InteractiveToken</LogonType>" in installer
    assert "<LogonType>ServiceAccount</LogonType>" not in installer
    assert "<LogonType>Password</LogonType>" not in installer
    assert "-RepairTasksOnly" not in status  # status stays read-only
    assert "startup-state.json belum ada" in status
    assert "[STALE] Task masih menunjuk release lain" in status
    assert "function Show-DvpPowerCfg" in status
    assert "& powercfg.exe $powerArg" not in status


def test_batch_launchers_remain_utf8_no_bom_and_crlf():
    for path in ROOT.rglob("*.bat"):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), str(path)
        assert raw.startswith(b"@echo off"), str(path)
        assert b"\r\n" in raw, str(path)
        assert b"\n" not in raw.replace(b"\r\n", b""), str(path)
