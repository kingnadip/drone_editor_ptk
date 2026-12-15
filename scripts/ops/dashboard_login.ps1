param([ValidateRange(30,1800)][int]$WaitSeconds = 900)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
. (Join-Path $PSScriptRoot 'safe_log.ps1')
. (Join-Path $PSScriptRoot 'browser_launch.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$logDir = $env:DVP_LOG_DIR
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$logPath = Join-Path $logDir 'dashboard-login.log'
$env:DVP_AUTO_FRONTEND_REPAIR = '0'
$env:DVP_OPEN_BROWSER = '1'
$env:DVP_NO_BROWSER = '1'
$env:DVP_PERFORMANCE_PROFILE = 'responsive'

function Write-DashboardLog([string]$Message) {
    $line = '[{0}] {1}' -f [DateTimeOffset]::Now.ToString('o'), $Message
    try { [IO.File]::AppendAllText($logPath, $line + [Environment]::NewLine, [Text.UTF8Encoding]::new($false)) } catch {}
}

try {
    $package = Get-Content -LiteralPath (Join-Path $root 'frontend\package.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $expectedVersion = [string]$package.version
    $identity = Get-Content -LiteralPath (Join-Path $root 'backend\app\core\release_identity.py') -Raw -Encoding UTF8
    $expectedRecovery = [regex]::Match($identity, 'RECOVERY_REVISION\s*=\s*"([^"]+)"').Groups[1].Value
    if (-not $expectedVersion -or -not $expectedRecovery) { throw 'Release identity tidak dapat dibaca.' }

    # AtLogOn is a dashboard trigger only. If the boot task was delayed, request
    # that already-registered backend task; never launch a second backend here.
    $backendTask = Get-ScheduledTask -TaskName 'DVP-UAIP-Backend-24x7' -ErrorAction SilentlyContinue
    if ($backendTask -and [string]$backendTask.State -ne 'Running' -and [string]$backendTask.State -ne 'Disabled') {
        try { Start-ScheduledTask -TaskName 'DVP-UAIP-Backend-24x7' -ErrorAction Stop; Write-DashboardLog 'Backend task diminta start dari logon fallback.' } catch { Write-DashboardLog ('Backend task belum dapat dimulai: ' + $_.Exception.Message) }
    }

    $deadline = [DateTime]::UtcNow.AddSeconds($WaitSeconds)
    $statePath = Join-Path $logDir 'startup-state.json'
    $state = $null
    while ([DateTime]::UtcNow -lt $deadline) {
        if (Test-Path -LiteralPath $statePath) {
            try { $candidate = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { $candidate = $null }
            if ($candidate -and [string]$candidate.root -ieq $root -and
                [string]$candidate.app_version -eq $expectedVersion -and
                [string]$candidate.recovery_revision -eq $expectedRecovery -and
                [int]$candidate.port -ge 8000 -and [int]$candidate.port -le 8010) {
                try {
                    $live = Invoke-RestMethod -Uri ('http://127.0.0.1:' + [int]$candidate.port + '/api/live') -TimeoutSec 3 -ErrorAction Stop
                    if ($live.app -eq 'Drone Video Platform' -and $live.status -eq 'ok' -and
                        $live.version -eq $expectedVersion -and $live.installation_id -eq $candidate.installation_id -and
                        $live.recovery_revision -eq $expectedRecovery -and
                        $live.frontend_source_fingerprint -eq $candidate.frontend_source_fingerprint) {
                        $state = $candidate
                        break
                    }
                } catch {}
            }
        }
        Start-Sleep -Seconds 3
    }
    if (-not $state) {
        Write-DashboardLog ('Backend belum lulus /api/live setelah ' + $WaitSeconds + ' detik. Backend task tetap berjalan; tidak membuat supervisor kedua.')
        exit 3
    }

    $url = 'http://127.0.0.1:' + [int]$state.port + '/'
    if ($repairStarted) { Write-DashboardLog 'Frontend belum ready; repair staging dimulai terpisah. Dashboard recovery page akan menunggu bundle.' }
    $opened = Open-DvpDashboard -Url $url -State $state -Origin 'user_logon' -Force
    if (-not $opened) {
        try { Start-Process -FilePath $url -ErrorAction Stop | Out-Null; $opened = $true } catch { Write-DashboardLog ('Browser default gagal dibuka: ' + $_.Exception.Message) }
    }
    if ($opened) {
        Write-DashboardLog ('Dashboard dibuka. Backend PID=' + $state.backend_pid + '; URL=' + $url)
        exit 0
    }
    Write-DashboardLog ('Backend sehat, tetapi browser tidak dapat dibuka otomatis. URL=' + $url)
    exit 4
} catch {
    Write-DashboardLog ('FATAL: ' + $_.Exception.GetType().FullName + ': ' + $_.Exception.Message)
    exit 1
}
