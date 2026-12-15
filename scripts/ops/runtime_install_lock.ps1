# Shared lock for installers that may modify the DVP backend virtual environment.
# Compatible with scripts/ops/startup.py installation_lock() on Windows.
function Enter-DvpRuntimeInstallLock {
    param([int]$TimeoutSeconds = 1800)
    $runtimeRoot = Split-Path -Parent $env:DVP_PYTHON_ENV
    New-Item -ItemType Directory -Path $runtimeRoot -Force | Out-Null
    $lockPath = Join-Path $runtimeRoot '.dvp-backend-venv-repair.lock'
    $stream = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
    try {
        if ($stream.Length -eq 0) { $stream.WriteByte(48); $stream.Flush() }
        $deadline = [DateTime]::UtcNow.AddSeconds([Math]::Max(1, $TimeoutSeconds))
        do {
            try { $stream.Lock(0, 1); return $stream }
            catch [IO.IOException] { Start-Sleep -Milliseconds 500 }
        } while ([DateTime]::UtcNow -lt $deadline)
        throw ('Runtime backend masih dipakai installer lain setelah ' + $TimeoutSeconds + ' detik: ' + $lockPath)
    } catch {
        $stream.Dispose()
        throw
    }
}
function Exit-DvpRuntimeInstallLock {
    param([IO.FileStream]$Stream)
    if ($null -eq $Stream) { return }
    try { $Stream.Unlock(0, 1) } catch {}
    $Stream.Dispose()
}
