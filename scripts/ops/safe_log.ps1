# Best-effort, cross-process-safe append for the shared DVP bootstrap log.
# Log contention must never turn a successful backend/browser action into failure.
if (-not (Get-Command Write-DvpSafeLog -ErrorAction SilentlyContinue)) {
    function Write-DvpSafeLog {
        [CmdletBinding()]
        param(
            [Parameter(Mandatory=$true)][string]$Path,
            [Parameter(Mandatory=$true)][AllowEmptyString()][string]$Message
        )
        $writer = $null
        $mutex = $null
        $acquired = $false
        $target = $Path
        try {
            $parent = Split-Path -Parent $Path
            if ($parent) { New-Item -ItemType Directory -Path $parent -Force -ErrorAction SilentlyContinue | Out-Null }
            $identity = [System.Security.Cryptography.SHA256]::Create()
            try {
                $hashBytes = $identity.ComputeHash([Text.Encoding]::UTF8.GetBytes([IO.Path]::GetFullPath($Path).ToLowerInvariant()))
                $hash = ([BitConverter]::ToString($hashBytes)).Replace('-', '').Substring(0,16)
            } finally { $identity.Dispose() }
            $mutexName = 'Local\DVP_SAFELOG_' + $hash
            $mutex = [System.Threading.Mutex]::new($false, $mutexName)
            try { $acquired = $mutex.WaitOne(1500) } catch [System.Threading.AbandonedMutexException] { $acquired = $true }
            if (-not $acquired) {
                # A non-cooperating reader/writer may hold the main file. Isolate
                # this process rather than throw into the startup/recovery flow.
                $target = Join-Path $parent (([IO.Path]::GetFileNameWithoutExtension($Path)) + '.fallback-' + $PID + '.log')
            }
            $line = '[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') + '] ' + $Message + [Environment]::NewLine
            $encoding = [System.Text.UTF8Encoding]::new($false)
            $bytes = $encoding.GetBytes($line)
            for ($attempt = 0; $attempt -lt 4; $attempt++) {
                $stream = $null
                try {
                    $stream = [IO.FileStream]::new($target, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)
                    $stream.Write($bytes, 0, $bytes.Length)
                    $stream.Flush()
                    return $true
                } catch {
                    if ($attempt -eq 3 -and $target -eq $Path) {
                        $target = Join-Path $parent (([IO.Path]::GetFileNameWithoutExtension($Path)) + '.fallback-' + $PID + '.log')
                        $attempt = -1
                    } elseif ($attempt -ge 2) { return $false }
                    Start-Sleep -Milliseconds (50 * ($attempt + 1))
                } finally { if ($stream) { try { $stream.Dispose() } catch {} } }
            }
        } catch { return $false }
        finally {
            if ($acquired -and $mutex) { try { $mutex.ReleaseMutex() } catch {} }
            if ($mutex) { $mutex.Dispose() }
        }
        return $false
    }
}
