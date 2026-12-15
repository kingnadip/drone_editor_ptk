param([string]$ExpectedRoot)
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
. (Join-Path $PSScriptRoot 'safe_log.ps1')
. (Join-Path $PSScriptRoot 'task_action_helpers.ps1')
$ErrorActionPreference = 'Continue'
if (-not $ExpectedRoot) { $ExpectedRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path }
$taskName = 'Drone Video Platform Automation'
$logDir = $env:DVP_LOG_DIR
$marker = Join-Path $logDir 'legacy-automation-stop.request'
$log = Join-Path $logDir 'legacy-automation-retirement.log'
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if (-not $task) { return }

# Inspect the registered task through exported XML, not Task.Actions COM arrays.
$actionSummary = Get-DvpTaskActionSummary $task
$owned = $false
if ($actionSummary.Count -eq 1) {
    $combined = ($actionSummary.FirstExecute + ' ' + $actionSummary.FirstArguments).Replace('/','\').Trim('"').ToLowerInvariant()
    # Recognize the exact legacy DVP worker even if its code folder is an older release path.
    if ($combined.Contains('cmd.exe') -and $combined -match '\\automation\\run_backend_silent\.bat') { $owned = $true }
}
if (-not $owned) {
    try {
        $detail = if ($actionSummary.Error) { ' ' + $actionSummary.Error } else { '' }
        Write-DvpSafeLog -Path $log -Message ("Task '$taskName' tidak cocok dengan aksi DVP lama atau action tidak dapat diverifikasi; tidak diubah." + $detail) | Out-Null
    } catch {}
    return
}

try {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    [IO.File]::WriteAllText($marker, 'RETIRE_LEGACY_AUTOMATION ' + [DateTime]::UtcNow.ToString('o'))
    if ($task.State -ne 'Disabled') { Disable-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Out-Null }

    # Do not marshal Schedule.Service running-task COM collections in PowerShell 5.1.
    # The old batch/Python worker observes the stop marker and exits cooperatively.
    $running = $false
    try {
        $processes = Get-CimInstance Win32_Process -ErrorAction Stop
        foreach ($process in $processes) {
            $line = [string]$process.CommandLine
            if ($line -match '(?i)automation[\\/]run_backend_silent\.bat|automation[\\/]auto_pipeline\.py') {
                $running = $true
                break
            }
        }
    } catch {
        # Fail closed: leave the task disabled until its owner can be verified.
        $running = $true
        Write-DvpSafeLog -Path $log -Message ('Pemeriksaan proses legacy gagal; task dibiarkan disabled: ' + $_.Exception.Message) | Out-Null
    }

    if (-not $running) {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
        Write-DvpSafeLog -Path $log -Message 'Task legacy milik DVP dinonaktifkan dan dihapus; startup CMD berulang dihentikan.' | Out-Null
    } else {
        # Do not kill an in-flight old automation cycle or any FFmpeg/AI worker.
        Write-DvpSafeLog -Path $log -Message 'Task legacy dinonaktifkan; instance aktif diminta berhenti kooperatif setelah siklus saat ini. Tidak ada proses yang dibunuh paksa.' | Out-Null
    }
} catch {
    try { Write-DvpSafeLog -Path $log -Message ('Retirement gagal: ' + $_.Exception.Message) | Out-Null } catch {}
}
