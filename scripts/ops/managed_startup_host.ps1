$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
. (Join-Path $PSScriptRoot 'safe_log.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$logDir = $env:DVP_LOG_DIR
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$bootLog = Join-Path $logDir 'launcher-bootstrap.log'
$stopMarker = Join-Path $logDir 'stop.request'
$env:DVP_MANAGED_TASK = '1'
$env:DVP_NO_BROWSER = '1'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PIP_NO_INPUT = '1'
$env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
$env:DVP_CPU_PROFILE = 'auto'
if (-not $env:DVP_PERFORMANCE_PROFILE) { $env:DVP_PERFORMANCE_PROFILE = 'responsive' }
if (-not $env:OMP_NUM_THREADS) { $env:OMP_NUM_THREADS = '1' }
if (-not $env:MKL_NUM_THREADS) { $env:MKL_NUM_THREADS = '1' }
if (-not $env:OPENBLAS_NUM_THREADS) { $env:OPENBLAS_NUM_THREADS = '1' }
if (-not $env:NUMEXPR_NUM_THREADS) { $env:NUMEXPR_NUM_THREADS = '1' }
$env:OMP_WAIT_POLICY = 'PASSIVE'
$env:KMP_BLOCKTIME = '0'
if (-not $env:DVP_AUTO_FRONTEND_REPAIR) { $env:DVP_AUTO_FRONTEND_REPAIR = '1' }

function Write-Boot([string]$Message) {
    try { Write-DvpSafeLog -Path $bootLog -Message $Message | Out-Null } catch {}
}
function Test-PythonCandidate([string]$Candidate) {
    if (-not $Candidate -or -not (Test-Path -LiteralPath $Candidate -PathType Leaf)) { return $false }
    try {
        & $Candidate -c 'import sys; assert sys.version_info >= (3,11) and sys.version_info < (3,13) and sys.maxsize > 2**32; print(sys.version.split()[0])' 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}
function Get-PreferredPythonExe {
    # runtime_manifest.json prefers Python 3.11. Accept 3.12 as a compatible
    # supported fallback, but do not let `py -3-64` silently choose 3.13 before
    # the 3.11 bootstrap has even been attempted.
    $localCandidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe')
    )
    foreach ($candidate in $localCandidates) {
        if (Test-PythonCandidate $candidate) { return $candidate }
    }
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        foreach ($selector in @('-3.11-64','-3.12-64')) {
            try {
                $output = @(& $pyLauncher.Source $selector -c 'import sys; print(sys.executable); assert sys.version_info >= (3,11) and sys.version_info < (3,13) and sys.maxsize > 2**32' 2>$null)
                if ($LASTEXITCODE -eq 0 -and $output.Count -gt 0) {
                    $candidate = ([string]$output[-1]).Trim()
                    if (Test-PythonCandidate $candidate) { return $candidate }
                }
            } catch {}
        }
    }
    return $null
}
function Get-CompatiblePythonFallback {
    # Only the manifest-compatible Python 3.11/3.12 runtimes are accepted.
    # Do not silently fall through to Python 3.13 (the previous startup failure).
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        try {
            $output = @(& $pyLauncher.Source -3-64 -c 'import sys; print(sys.executable); assert sys.version_info >= (3,11) and sys.version_info < (3,13) and sys.maxsize > 2**32' 2>$null)
            if ($LASTEXITCODE -eq 0 -and $output.Count -gt 0) {
                $candidate = ([string]$output[-1]).Trim()
                if (Test-PythonCandidate $candidate) { return $candidate }
            }
        } catch {}
    }
    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($python -and (Test-PythonCandidate $python.Source)) { return $python.Source }
    return $null
}
function Write-RunnerFailure([string]$HostLog, [string]$PythonExe, [int]$ExitCode) {
    $tail = @()
    if (Test-Path -LiteralPath $HostLog) {
        try { $tail = @(Get-Content -LiteralPath $HostLog -Encoding UTF8 -Tail 45 -ErrorAction Stop) } catch {}
    }
    $failure = [ordered]@{
        timestamp = [DateTimeOffset]::Now.ToString('o')
        root = $root
        python = $PythonExe
        exit_code = $ExitCode
        host_log = $HostLog
        last_lines = $tail
        note = 'Exit code Python bukan akar masalah; last_lines berisi traceback/diagnostik yang harus diperiksa.'
    }
    try {
        $failurePath = Join-Path $logDir 'last-startup-runner-failure.json'
        $tmp = $failurePath + '.' + $PID + '.tmp'
        [IO.File]::WriteAllText($tmp, ($failure | ConvertTo-Json -Depth 6), [Text.UTF8Encoding]::new($false))
        Move-Item -LiteralPath $tmp -Destination $failurePath -Force
    } catch {}
    Write-Boot ('STARTUP_RUNNER_FAILURE exit=' + $ExitCode + ' python=' + $PythonExe + ' log=' + $HostLog)
    foreach ($line in $tail) { Write-Boot ('[PYTHON] ' + [string]$line) }
}
$startup = Join-Path $root 'scripts\ops\startup.py'
$failures = 0
$wingetAttempted = $false
while (-not (Test-Path -LiteralPath $stopMarker)) {
    Write-Boot 'Managed startup attempt; runner=hidden-powershell; no-cmd-child'
    $pythonExe = Get-PreferredPythonExe
    if (-not $pythonExe) {
        if (-not $wingetAttempted) {
            $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
            if ($winget) {
                Write-Boot 'Python 3.11 x64 missing; attempting one silent WinGet bootstrap.'
                try {
                    $arguments = @('install','--id','Python.Python.3.11','--exact','--scope','user','--silent','--accept-package-agreements','--accept-source-agreements','--disable-interactivity')
                    $wingetOut = Join-Path $logDir 'python-winget.stdout.log'
                    $wingetErr = Join-Path $logDir 'python-winget.stderr.log'
                    $proc = Start-Process -FilePath $winget.Source -ArgumentList $arguments -Wait -PassThru -WindowStyle Hidden `
                        -RedirectStandardOutput $wingetOut -RedirectStandardError $wingetErr -ErrorAction Stop
                    Write-Boot ('WinGet Python 3.11 bootstrap exit=' + $proc.ExitCode + '; stdout=' + $wingetOut + '; stderr=' + $wingetErr)
                } catch { Write-Boot ('WinGet bootstrap error=' + $_.Exception.Message) }
                $wingetAttempted = $true
                $pythonExe = Get-PreferredPythonExe
            }
        }
        if (-not $pythonExe) {
            $pythonExe = Get-CompatiblePythonFallback
            if ($pythonExe) { Write-Boot ('[WARN] Python 3.11/3.12 tidak tersedia sesudah bootstrap; memakai fallback kompatibel: ' + $pythonExe) }
        }
    }
    if ($pythonExe) {
        Write-Boot ('Python runtime selected: ' + $pythonExe)
        try {
            Push-Location $root
            $hostOutputLog = Join-Path $logDir ('managed-startup-host-' + $PID + '.log')
            & $pythonExe -u $startup *>> $hostOutputLog
            $rc = [int]$LASTEXITCODE
            Write-Boot ('Startup runner output: ' + $hostOutputLog)
        } catch {
            $rc = 1
            Write-Boot ('Startup runner exception: ' + $_.Exception.Message)
        } finally { Pop-Location }
        Write-Boot ('Startup runner exited code=' + $rc)
        if ($rc -ne 0 -and -not (Test-Path -LiteralPath $stopMarker)) {
            Write-RunnerFailure -HostLog $hostOutputLog -PythonExe $pythonExe -ExitCode $rc
        }
        if (Test-Path -LiteralPath $stopMarker) { break }
        if ($rc -eq 0) {
            # A second Python supervisor may briefly own the singleton lock.
            # Keep this hidden host alive and retry; do not create a rapid task-restart loop.
            Write-Boot 'Startup runner returned zero without STOP; waiting 30 seconds before rechecking singleton ownership.'
            $remaining = 30
            while ($remaining -gt 0 -and -not (Test-Path -LiteralPath $stopMarker)) {
                Start-Sleep -Seconds 5
                $remaining -= 5
            }
            continue
        }
    } else {
        Write-Boot 'Python runtime 3.11/3.12 unavailable; Python 3.13+ is intentionally not used. Check python-winget.stdout.log and python-winget.stderr.log. Startup is not considered healthy.'
    }
    $failures++
    $delay = [Math]::Min(900, [int](60 * [Math]::Pow(2,[Math]::Min(4,$failures-1))))
    Write-Boot ("Recovery backoff " + $delay + ' seconds; stop marker is checked after the wait.')
    $remaining = $delay
    while ($remaining -gt 0 -and -not (Test-Path -LiteralPath $stopMarker)) {
        $slice = [Math]::Min(5,$remaining)
        Start-Sleep -Seconds $slice
        $remaining -= $slice
    }
}
Write-Boot 'Managed startup host stopped by operator STOP marker.'
exit 0
