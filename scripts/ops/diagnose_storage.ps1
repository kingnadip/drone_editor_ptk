$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment -ReadOnly
$anchorPath = Get-DvpStorageAnchorPath
Write-Host '=== DVP STORAGE DIAGNOSTICS (READ-ONLY) ==='
Write-Host ('Windows identity: ' + [Security.Principal.WindowsIdentity]::GetCurrent().Name)
Write-Host ('D: volume exists: ' + (Test-Path -LiteralPath 'D:\' -PathType Container))
if ($env:DVP_PORTABLE_MODE -eq '1') {
    Write-Host '[PORTABLE] Storage anchor AppData lama sengaja diabaikan.'
    Write-Host ('Package root: ' + $env:DVP_PORTABLE_ROOT)
    Write-Host ('Portable home: ' + $env:DVP_HOME)
    Write-Host ('Portable data: ' + $env:DVP_DATA_DIR)
    foreach ($path in @($env:DVP_HOME,$env:DVP_DATA_DIR,$env:DVP_RUNTIME_ROOT,$env:DVP_AI_RUNTIME_ROOT,$env:DVP_LOG_DIR,$env:DVP_SECRETS_DIR,$env:DVP_BACKUP_DIR)) {
        Write-Host ('Path [' + $path + ']: ' + (Test-Path -LiteralPath $path -PathType Container))
    }
    $portableMarker = Join-Path $env:DVP_HOME 'portable-workspace-v1.json'
    Write-Host ('Portable migration marker exists: ' + (Test-Path -LiteralPath $portableMarker -PathType Leaf))
    if (Test-Path -LiteralPath $portableMarker -PathType Leaf) {
        try { $migration = Get-Content -LiteralPath $portableMarker -Raw -Encoding UTF8 | ConvertFrom-Json; Write-Host ('Legacy archive: ' + $migration.legacy_archive); Write-Host ('Project data reset: ' + $migration.project_data_reset) } catch { Write-Host ('[WARN] Portable migration marker unreadable: ' + $_.Exception.Message) }
    } else { Write-Host '[INFO] Portable migration belum dilakukan; first START akan mengarsipkan AppData lama dan menginisialisasi data operasional kosong.' }
    Write-Host '[INFO] Diagnostik read-only; tidak membuat database atau mengubah storage anchor.'
    exit 0
}
Write-Host ('Storage anchor: ' + $anchorPath)
if (-not $anchorPath -or -not (Test-Path -LiteralPath $anchorPath -PathType Leaf)) {
    Write-Host '[WARN] Storage anchor tidak ditemukan; tidak ada perubahan yang dilakukan.'
    exit 1
}
try {
    $anchor = Get-Content -LiteralPath $anchorPath -Raw -Encoding UTF8 | ConvertFrom-Json
    Write-Host ('Anchor schema: ' + $anchor.schema)
    Write-Host ('Pinned home: ' + $anchor.home)
    Write-Host ('Pinned data: ' + $anchor.data)
    $appRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
    $candidates = @(Get-DvpStorageRecoveryCandidates -PinnedData ([string]$anchor.data) -AppRoot $appRoot -Anchor $anchor)
    Write-Host ('[RECOVERY][SCAN] Direktori DVP yang diperiksa (maksimum 8.000): ' + [int]$script:DvpStorageScanDirectoryCount)
    if ($candidates.Count -eq 1) {
        Write-Host ('[RECOVERY][UNIQUE] Satu database SQLite lama dengan header valid: ' + $candidates[0].Database)
        Write-Host ('[RECOVERY][INFO] Ukuran database: ' + (Get-Item -LiteralPath $candidates[0].Database).Length + ' bytes')
        Write-Host ('[RECOVERY][INFO] WAL tersedia: ' + (Test-Path -LiteralPath ($candidates[0].Database + '-wal')) + ' | SHM tersedia: ' + (Test-Path -LiteralPath ($candidates[0].Database + '-shm')))
        Write-Host '[RECOVERY][INFO] START berikutnya dapat memulihkan anchor secara otomatis dan menyimpan backup anchor/marker lama.'
    } elseif ($candidates.Count -gt 1) {
        Write-Host '[RECOVERY][AMBIGUOUS] Beberapa database ditemukan; tidak ada pemilihan otomatis:'
        $candidates | ForEach-Object { Write-Host ('  - ' + $_.Database) }
    } else {
        Write-Host '[RECOVERY][NONE] Tidak ditemukan database SQLite DVP lain pada lokasi standar maupun scan terbatas folder DVP. Tidak ada folder/database baru yang dibuat.'
    }
    foreach ($path in @([string]$anchor.home,[string]$anchor.data)) {
        Write-Host ('Path exists [' + $path + ']: ' + (Test-Path -LiteralPath $path -PathType Container))
        if (Test-Path -LiteralPath $path -PathType Container) {
            try { $acl = Get-Acl -LiteralPath $path -ErrorAction Stop; Write-Host ('Owner [' + $path + ']: ' + $acl.Owner) }
            catch { Write-Host ('ACL read warning [' + $path + ']: ' + $_.Exception.Message) }
            $probe = Join-Path $path ('.dvp-diagnostic-probe-' + $PID + '.tmp')
            try { [IO.File]::WriteAllText($probe, 'DVP diagnostic probe'); Remove-Item -LiteralPath $probe -Force -ErrorAction Stop; Write-Host ('Write access [' + $path + ']: OK') }
            catch { Write-Host ('[ERROR] Write access [' + $path + ']: ' + $_.Exception.Message); try { Remove-Item -LiteralPath $probe -Force -ErrorAction SilentlyContinue } catch {} }
        }
    }
} catch { Write-Host ('[ERROR] Anchor tidak dapat dibaca: ' + $_.Exception.Message); exit 2 }
Write-Host '[INFO] Diagnostik non-destruktif; hanya membuat/menghapus probe sementara, tidak mengubah anchor, database, atau data pengguna.'
