$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
. (Join-Path $PSScriptRoot 'safe_log.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$logDir = $env:DVP_LOG_DIR
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$runner = Join-Path $PSScriptRoot 'run_managed.ps1'
$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (-not (Test-Path -LiteralPath $runner)) { throw "Managed runner tidak ditemukan: $runner" }
if (-not (Test-Path -LiteralPath $psExe)) { throw "Windows PowerShell tidak ditemukan: $psExe" }

# A single hidden guardian owns the direct-start fallback. It does not create
# periodic scheduled tasks or CMD windows; it respawns only after an unexpected
# supervisor exit. Windows releases the lock automatically if this guardian dies.
$guardLockPath = Join-Path $logDir 'managed-fallback-guard.lock'
$guardLock = $null
try { $guardLock = [IO.File]::Open($guardLockPath, 'OpenOrCreate', 'ReadWrite', 'None') }
catch [IO.IOException] {
    Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[GUARD] Hidden fallback guardian sudah berjalan; instance tambahan tidak dibuat.' | Out-Null
    exit 0
}

$ownerLockPath = Join-Path $logDir 'managed-owner.lock'
$stopMarker = Join-Path $logDir 'stop.request'
$recordPath = Join-Path $logDir 'managed-fallback.json'
$aggregateOut = Join-Path $logDir 'managed-runner.stdout.log'
$aggregateErr = Join-Path $logDir 'managed-runner.stderr.log'
$attempt = 0
$runnerPid = $null

function Test-DvpOwnerLockHeld([string]$Path) {
    $probe = $null
    try {
        $probe = [IO.File]::Open($Path, 'OpenOrCreate', 'ReadWrite', 'None')
        return $false
    } catch [IO.IOException] {
        return $true
    } finally {
        if ($null -ne $probe) { $probe.Dispose() }
    }
}
function Write-DvpFallbackRecord([int]$ChildPid, [int]$AttemptNumber) {
    $payload = @{
        pid = [int]$PID
        guardian_pid = [int]$PID
        runner_pid = $ChildPid
        root = $root
        runner = $runner
        launched_at = [DateTimeOffset]::UtcNow.ToString('o')
        mode = 'hidden_guarded_managed_runner'
        attempt = $AttemptNumber
        owner_lock_acquired = [bool](Test-DvpOwnerLockHeld $ownerLockPath)
        stdout = $aggregateOut
        stderr = $aggregateErr
    }
    $tmp = $recordPath + '.' + $PID + '.tmp'
    [IO.File]::WriteAllText($tmp, ($payload | ConvertTo-Json -Depth 4), [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $tmp -Destination $recordPath -Force
}
function Merge-DvpAttemptLog([string]$Source, [string]$Destination) {
    if (Test-Path -LiteralPath $Source) {
        try {
            $content = Get-Content -LiteralPath $Source -Raw -Encoding UTF8 -ErrorAction Stop
            if ($content) { Add-Content -LiteralPath $Destination -Value $content -Encoding UTF8 }
        } catch {}
        Remove-Item -LiteralPath $Source -Force -ErrorAction SilentlyContinue
    }
}

try {
    if (-not (Test-Path -LiteralPath $aggregateOut)) { New-Item -ItemType File -Path $aggregateOut -Force | Out-Null }
    if (-not (Test-Path -LiteralPath $aggregateErr)) { New-Item -ItemType File -Path $aggregateErr -Force | Out-Null }
    Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[GUARD] Hidden direct-start guardian aktif; PID=" + $PID + '; recovery hanya setelah supervisor keluar tanpa STOP; tidak ada trigger periodik.') | Out-Null

    while (-not (Test-Path -LiteralPath $stopMarker)) {
        $attempt++
        $attemptStamp = [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss-fff')
        $attemptOut = Join-Path $logDir ("managed-runner-attempt-$attemptStamp.stdout.log")
        $attemptErr = Join-Path $logDir ("managed-runner-attempt-$attemptStamp.stderr.log")
        $arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $runner + '"'
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[GUARD] Memulai supervisor tersembunyi; attempt=" + $attempt + '; root=' + $root) | Out-Null
        try {
            $process = Start-Process -FilePath $psExe -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden `
                -RedirectStandardOutput $attemptOut -RedirectStandardError $attemptErr -PassThru -ErrorAction Stop
            $runnerPid = [int]$process.Id
            # Publish the child PID immediately, not after it exits, so the
            # diagnostics menu can distinguish guardian and managed runner.
            Write-DvpFallbackRecord -ChildPid $runnerPid -AttemptNumber $attempt
            $process.WaitForExit()
            $exitCode = [int]$process.ExitCode
        } catch {
            $exitCode = 1
            Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[GUARD][ERROR] Supervisor tidak dapat dimulai: " + $_.Exception.Message) | Out-Null
        }
        Merge-DvpAttemptLog $attemptOut $aggregateOut
        Merge-DvpAttemptLog $attemptErr $aggregateErr

        if (Test-Path -LiteralPath $stopMarker) { break }

        # If another legitimate runner (for example Task Scheduler at logon)
        # owns the singleton lock, wait for that owner to finish instead of
        # creating duplicate supervisors. The singleton lock remains authoritative.
        if (Test-DvpOwnerLockHeld $ownerLockPath) {
            $owner = $null
            try { $owner = Get-Content -LiteralPath (Join-Path $logDir 'managed-owner.json') -Raw -Encoding UTF8 | ConvertFrom-Json } catch {}
            $ownerPid = if ($owner -and $owner.pid) { [int]$owner.pid } else { 0 }
            Write-DvpFallbackRecord -ChildPid $ownerPid -AttemptNumber $attempt
            Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[GUARD] Supervisor lock masih dimiliki proses aktif PID=" + $ownerPid + '; guardian menunggu tanpa membuat instance kedua.') | Out-Null
            while ((Test-DvpOwnerLockHeld $ownerLockPath) -and -not (Test-Path -LiteralPath $stopMarker)) {
                Start-Sleep -Seconds 5
            }
            if (Test-Path -LiteralPath $stopMarker) { break }
        }

        if (Test-Path -LiteralPath $stopMarker) { break }
        $delay = [Math]::Min(60, [int](5 * [Math]::Pow(2, [Math]::Min(4, $attempt - 1))))
        Write-DvpFallbackRecord -ChildPid 0 -AttemptNumber $attempt
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[GUARD][RECOVERY] Managed supervisor keluar tanpa STOP; exit=" + $exitCode + '; respawn dalam ' + $delay + ' detik. CMD tidak dibuka ulang.') | Out-Null
        $remaining = $delay
        while ($remaining -gt 0 -and -not (Test-Path -LiteralPath $stopMarker)) {
            $slice = [Math]::Min(5, $remaining)
            Start-Sleep -Seconds $slice
            $remaining -= $slice
        }
    }
    Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[GUARD] Guardian dihentikan karena operator STOP; tidak ada restart otomatis.' | Out-Null
} finally {
    if ($null -ne $guardLock) { $guardLock.Dispose() }
}
