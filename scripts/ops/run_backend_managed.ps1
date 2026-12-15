param()
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
. (Join-Path $PSScriptRoot 'safe_log.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$logDir = $env:DVP_LOG_DIR
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$stopMarker = Join-Path $logDir 'stop.request'
$ownerLockPath = Join-Path $logDir 'managed-owner.lock'
$ownerMetadataPath = Join-Path $logDir 'managed-owner.json'
$hostScript = Join-Path $PSScriptRoot 'managed_startup_host.ps1'
$powerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$logPath = Join-Path $logDir 'backend-unattended-task.log'
$lock = $null
$job = $null
$exitCode = 1

function Write-BackendTaskLog([string]$Message) {
    $line = '[{0}] {1}' -f [DateTimeOffset]::Now.ToString('o'), $Message
    try { [IO.File]::AppendAllText($logPath, $line + [Environment]::NewLine, [Text.UTF8Encoding]::new($false)) } catch {}
    try { Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[BACKEND-24X7] ' + $Message) | Out-Null } catch {}
}

try {
    if (Test-Path -LiteralPath $stopMarker) {
        Write-BackendTaskLog 'STOP marker aktif; backend unattended tidak dimulai.'
        exit 0
    }
    if (-not (Test-Path -LiteralPath $hostScript -PathType Leaf)) { throw "Managed startup host tidak ditemukan: $hostScript" }
    if (-not (Test-Path -LiteralPath $powerShell -PathType Leaf)) { throw "Windows PowerShell tidak ditemukan: $powerShell" }

    # Keep the same Windows identity as the interactive installation so the
    # existing per-user storage anchor and DPAPI-protected PostgreSQL secrets load.
    $env:DVP_MANAGED_TASK = '1'
    $env:DVP_BACKEND_UNATTENDED = '1'
    $env:DVP_NO_BROWSER = '1'
    $env:DVP_DISABLE_BROWSER = '1'
    $env:DVP_OPEN_BROWSER = '0'
    # Frontend npm/Vite repair is started by startup.py in a background thread
    # after the current user logs on (and on resume recovery). It never opens
    # Chrome and does not delay the API listener or backend worker startup.
    $env:DVP_AUTO_FRONTEND_REPAIR = '1'
    $env:DVP_AUTO_OPTIONAL_SETUP = '0'
    $env:DVP_PERFORMANCE_PROFILE = 'responsive'
    $env:DVP_CPU_INFERENCE_THREADS = '1'
    $env:DVP_CPU_MAX_CONCURRENT_AI_JOBS = '3'
    $env:DRONE_VIDEO_ANALYSIS_WORKERS = '3'
    $env:OMP_NUM_THREADS = '1'
    $env:MKL_NUM_THREADS = '1'
    $env:OPENBLAS_NUM_THREADS = '1'
    $env:NUMEXPR_NUM_THREADS = '1'
    $env:OMP_WAIT_POLICY = 'PASSIVE'
    $env:KMP_BLOCKTIME = '0'

    # Wait for a same-root manual START to finish. This task remains the recovery
    # owner and acquires the backend lock when that foreground supervisor exits.
    while (-not (Test-Path -LiteralPath $stopMarker)) {
        try {
            $lock = [IO.File]::Open($ownerLockPath, 'OpenOrCreate', 'ReadWrite', 'None')
            break
        } catch [IO.IOException] {
            $owner = $null
            try { $owner = Get-Content -LiteralPath $ownerMetadataPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch {}
            if ($owner -and $owner.root -and ([string]$owner.root).TrimEnd('\') -ine $root.TrimEnd('\')) {
                throw "Supervisor lain dari root berbeda sedang aktif: $($owner.root). Safe handover harus dilakukan sebelum backend task ini mengambil alih."
            }
            Start-Sleep -Seconds 5
        }
    }
    if (Test-Path -LiteralPath $stopMarker) { exit 0 }

    $ownerToken = [guid]::NewGuid().ToString('N')
    $env:DVP_MANAGED_OWNER_PID = [string]$PID
    $env:DVP_MANAGED_OWNER_ROOT = $root
    $env:DVP_MANAGED_OWNER_TOKEN = $ownerToken
    $ownerMetadata = [ordered]@{
        schema = 3
        pid = [int]$PID
        root = $root
        runner = $PSCommandPath
        role = 'unattended_backend_24x7'
        owner_token = $ownerToken
        logon_type = 'InteractiveToken'
        started_at = [DateTimeOffset]::UtcNow.ToString('o')
    }
    $ownerTemp = $ownerMetadataPath + '.' + $PID + '.tmp'
    [IO.File]::WriteAllText($ownerTemp, ($ownerMetadata | ConvertTo-Json -Depth 4), [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $ownerTemp -Destination $ownerMetadataPath -Force

    Add-Type -Path (Join-Path $PSScriptRoot 'OwnedJob.cs')
    $failureCount = 0
    Write-BackendTaskLog ('Unattended backend owner aktif. PID=' + $PID + '; root=' + $root + '; child restart loop=enabled.')

    # The child host is restarted internally with capped exponential backoff.
    # Task Scheduler RestartOnFailure is a second-level guard if this runner itself fails.
    while (-not (Test-Path -LiteralPath $stopMarker)) {
        $job = $null
        $stopAt = $null
        $childStartedAt = [DateTime]::UtcNow
        try {
            $command = '"' + $powerShell + '" -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $hostScript + '"'
            $job = New-Object DvpOwnedJob -ArgumentList @($powerShell, $command, $root)
            Write-BackendTaskLog ('Backend startup host dimulai; failure_count=' + $failureCount)
            $backendHealthySeen = $false
            $backendHealthFailures = 0
            $nextBackendHealthProbe = [DateTime]::UtcNow.AddSeconds(20)

            while (-not $job.Exited) {
                if (-not (Test-Path -LiteralPath $stopMarker) -and [DateTime]::UtcNow -ge $nextBackendHealthProbe) {
                    $nextBackendHealthProbe = [DateTime]::UtcNow.AddSeconds(20)
                    try {
                        $statePath = Join-Path $logDir 'startup-state.json'
                        $state = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json
                        if ($state.root -ine $root -or $state.state -notin @('ready','existing_backend') -or [int]$state.port -lt 8000 -or [int]$state.port -gt 8010) {
                            if ($backendHealthySeen) { throw 'startup-state missing, stale, or belongs to another release after backend was healthy.' }
                        } else {
                            $health = Invoke-RestMethod -Uri ('http://127.0.0.1:' + [int]$state.port + '/api/live') -TimeoutSec 4 -ErrorAction Stop
                            if ($health.app -ne 'Drone Video Platform' -or $health.status -ne 'ok' -or
                                $health.version -ne $state.app_version -or
                                $health.installation_id -ne $state.installation_id -or
                                $health.recovery_revision -ne $state.recovery_revision -or
                                $health.frontend_source_fingerprint -ne $state.frontend_source_fingerprint) {
                                throw 'API /api/live identity/version/fingerprint tidak cocok dengan startup-state release aktif.'
                            }
                            $backendHealthySeen = $true
                            $backendHealthFailures = 0
                        }
                    } catch {
                        if ($backendHealthySeen) {
                            $backendHealthFailures++
                            Write-BackendTaskLog ('Backend health probe gagal ' + $backendHealthFailures + '/12: ' + $_.Exception.Message)
                            if ($backendHealthFailures -ge 12) {
                                Write-BackendTaskLog 'API tidak responsif pada 12 probe berurutan (~4 menit) setelah pernah sehat; menghentikan hanya owned process tree agar supervisor melakukan restart dengan durable queue/checkpoint. Probe singkat tidak lagi membunuh backend yang sedang sibuk.'
                                try { $job.Terminate() } catch { Write-BackendTaskLog ('Owned job terminate gagal: ' + $_.Exception.Message) }
                                break
                            }
                        }
                    }
                }
                if (Test-Path -LiteralPath $stopMarker) {
                    if ($null -eq $stopAt) {
                        $stopAt = [DateTime]::UtcNow
                        Write-BackendTaskLog 'STOP diterima; menunggu backend menutup worker dan database secara kooperatif.'
                    }
                    if (([DateTime]::UtcNow - $stopAt).TotalSeconds -ge 180) {
                        Write-BackendTaskLog 'Graceful shutdown melewati 180 detik; menghentikan hanya process tree yang dimiliki backend task.'
                        $job.Terminate()
                        break
                    }
                }
                Start-Sleep -Seconds 1
            }

            if (Test-Path -LiteralPath $stopMarker) {
                if (-not $job.Exited) { try { $job.Terminate() } catch {}; for ($wait=0; $wait -lt 5 -and -not $job.Exited; $wait++) { Start-Sleep -Seconds 1 } }
                $exitCode = 0
                $childExit = if ($job.Exited) { $job.ExitCode } else { -1 }
                Write-BackendTaskLog ('Backend berhenti karena STOP. Child exit=' + $childExit)
                break
            }

            $childExit = if ($job.Exited) { [int]$job.ExitCode } else { -1 }
            $childRuntimeSeconds = ([DateTime]::UtcNow - $childStartedAt).TotalSeconds
            if ($childRuntimeSeconds -ge 600) { $failureCount = 0 }
            $failureCount++
            Write-BackendTaskLog ('Backend startup host keluar tanpa STOP. Child exit=' + $childExit + '; runtime_seconds=' + [int]$childRuntimeSeconds + '; recovery loop akan mencoba lagi.')
        } catch {
            $failureCount++
            Write-BackendTaskLog ('Child supervisor start/run gagal: ' + $_.Exception.GetType().FullName + ': ' + $_.Exception.Message)
        } finally {
            if ($job) {
                try { if (-not $job.Exited -and (Test-Path -LiteralPath $stopMarker)) { $job.Terminate() } } catch {}
                try { $job.Dispose() } catch {}
                $job = $null
            }
        }

        if (Test-Path -LiteralPath $stopMarker) { $exitCode = 0; break }
        $delay = [Math]::Min(300, [int](5 * [Math]::Pow(2, [Math]::Min(6, [Math]::Max(0, $failureCount - 1)))))
        Write-BackendTaskLog ('Retry child supervisor dalam ' + $delay + ' detik (exponential backoff).')
        for ($i = 0; $i -lt $delay; $i++) {
            if (Test-Path -LiteralPath $stopMarker) { break }
            Start-Sleep -Seconds 1
        }
    }
    if (Test-Path -LiteralPath $stopMarker) { $exitCode = 0 }
} catch {
    $exitCode = 1
    Write-BackendTaskLog ('FATAL runner failure: ' + $_.Exception.GetType().FullName + ': ' + $_.Exception.Message)
} finally {
    if ($job) {
        try { if (-not $job.Exited -and (Test-Path -LiteralPath $stopMarker)) { $job.Terminate() } } catch {}
        try { $job.Dispose() } catch {}
    }
    if ($null -ne $lock) { $lock.Dispose() }
    try {
        $owner = Get-Content -LiteralPath $ownerMetadataPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ([int]$owner.pid -eq [int]$PID -and [string]$owner.root -ieq $root) {
            Remove-Item -LiteralPath $ownerMetadataPath -Force -ErrorAction SilentlyContinue
        }
    } catch {}
    Write-BackendTaskLog ('Backend task exit=' + $exitCode)
}
exit $exitCode
