param(
    [Parameter(Mandatory=$true)]
    [ValidateSet('pause','resume')]
    [string]$Action
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment -ReadOnly
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$package = Get-Content -LiteralPath (Join-Path $root 'frontend\package.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$expectedVersion = [string]$package.version
$identityText = Get-Content -LiteralPath (Join-Path $root 'backend\app\core\release_identity.py') -Raw -Encoding UTF8
$expectedRecovery = [regex]::Match($identityText, 'RECOVERY_REVISION\s*=\s*"([^"]+)"').Groups[1].Value
$statePath = Join-Path $env:DVP_LOG_DIR 'startup-state.json'
if (-not (Test-Path -LiteralPath $statePath)) {
    Write-Host '[ERROR] Startup state belum tersedia. Jalankan start.bat terlebih dahulu.'
    exit 2
}
try {
    $state = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
    $stateRoot = [IO.Path]::GetFullPath([string]$state.root).TrimEnd('\')
    $expectedRoot = [IO.Path]::GetFullPath($root).TrimEnd('\')
    if ($stateRoot -ine $expectedRoot) { throw ('Startup state berasal dari release lain: ' + [string]$state.root) }
    if ([string]$state.app_version -ne $expectedVersion -or [string]$state.recovery_revision -ne $expectedRecovery) { throw 'Identitas release startup-state tidak cocok dengan paket aktif.' }
    $port = [int]$state.port
    if ($port -lt 8000 -or $port -gt 8010) { throw 'Port backend pada startup-state tidak valid.' }
    $live = Invoke-RestMethod -Uri ("http://127.0.0.1:$port/api/live") -TimeoutSec 3 -ErrorAction Stop
    if ($live.app -ne 'Drone Video Platform' -or $live.status -ne 'ok' -or $live.version -ne $expectedVersion -or
        $live.installation_id -ne $state.installation_id -or $live.recovery_revision -ne $expectedRecovery -or
        $live.frontend_source_fingerprint -ne $state.frontend_source_fingerprint) { throw 'Backend live identity tidak cocok; aksi pause/resume ditolak.' }
    $uri = "http://127.0.0.1:$port/api/system/process-control/$Action"
    $result = Invoke-RestMethod -Method Post -Uri $uri -TimeoutSec 12 -Headers @{ 'Accept'='application/json' }
    Write-Host ("[OK] " + $result.state + " · action=" + $result.action)
    if ($Action -eq 'pause') {
        Write-Host 'Penerimaan/eksekusi pekerjaan baru ditahan; pekerjaan aktif mengikuti checkpoint yang didukung.'
    } else {
        Write-Host 'Scheduler, worker, dan antrean yang dijeda diaktifkan kembali.'
    }
    exit 0
} catch {
    Write-Host ("[ERROR] Kontrol proses gagal: " + $_.Exception.Message)
    Write-Host 'Periksa start.bat /status dan pastikan backend /api/live sehat.'
    exit 1
}
