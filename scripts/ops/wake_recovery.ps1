param([Parameter(Mandatory=$true)][string]$LogDirectory)
# Independent recovery watchdog. Task Scheduler runs this script as LocalSystem.
# The user's log directory is passed explicitly: SYSTEM has a different LOCALAPPDATA profile.
$ErrorActionPreference = 'Stop'
if ([string]::IsNullOrWhiteSpace($LogDirectory) -or -not [IO.Path]::IsPathRooted($LogDirectory)) {
    Write-Error 'LogDirectory must be an explicit absolute path.'
    exit 2
}
try {
    $logDir = [IO.Path]::GetFullPath($LogDirectory)
    if (-not (Test-Path -LiteralPath $logDir -PathType Container)) {
        New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    }
    . (Join-Path $PSScriptRoot 'safe_log.ps1')
} catch {
    Write-Error ('Wake-Recovery cannot access the configured user log directory: ' + $_.Exception.Message)
    exit 3
}
$stop = Join-Path $logDir 'stop.request'
$taskName = 'DVP-UAIP-Backend-24x7'
$log = Join-Path $logDir 'wake-recovery.log'
if (Test-Path -LiteralPath $stop) {
    try { Write-DvpSafeLog -Path $log -Message 'STOP marker present; recovery intentionally suppressed.' | Out-Null } catch {}
    exit 0
}
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if (-not $task) {
    try { Write-DvpSafeLog -Path $log -Message 'Backend task is missing; watchdog cannot recreate user credentials and will leave installation untouched.' | Out-Null } catch {}
    exit 0
}
if ([string]$task.State -eq 'Disabled') {
    try {
        Enable-ScheduledTask -TaskName $taskName -ErrorAction Stop | Out-Null
        $task = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
        Write-DvpSafeLog -Path $log -Message 'Backend task was disabled without an operator STOP marker; task re-enabled.' | Out-Null
    } catch {
        try { Write-DvpSafeLog -Path $log -Message ("Backend task could not be re-enabled: " + $_.Exception.Message) | Out-Null } catch {}
        exit 1
    }
}
try {
    $info = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction Stop
    $lastResult = [long]$info.LastTaskResult
    if ($lastResult -eq 267011) {
        Write-DvpSafeLog -Path $log -Message 'Backend task has not run yet (0x41303); first start/recovery will be requested when the owner lock is free.' | Out-Null
    } elseif ($lastResult -in @(2147942667,-2147024629)) {
        Write-DvpSafeLog -Path $log -Message 'Backend task previously failed with ERROR_DIRECTORY (0x8007010B). Reinstall/repair this release so Task Scheduler WorkingDirectory is the stable Windows System32 directory; retrying only if the recorded directory exists.' | Out-Null
    }
    if ($lastResult -in @(2147943726, -2147023570, 1326)) {
        Write-DvpSafeLog -Path $log -Message 'Backend credential failure (0x8007052E); automatic restart cannot repair credentials. Re-register backend with valid account password.' | Out-Null
        exit 0
    }
    try {
        [xml]$backendXml = Export-ScheduledTask -TaskName $taskName -ErrorAction Stop
        $workingNode = $backendXml.SelectSingleNode("//*[local-name()='Exec']/*[local-name()='WorkingDirectory']")
        $workingDirectory = if ($workingNode) { [Environment]::ExpandEnvironmentVariables([string]$workingNode.InnerText) } else { '' }
        if (-not [string]::IsNullOrWhiteSpace($workingDirectory) -and -not (Test-Path -LiteralPath $workingDirectory -PathType Container)) {
            Write-DvpSafeLog -Path $log -Message ('Backend task WorkingDirectory tidak tersedia: ' + $workingDirectory + '; jalankan installer release terbaru dengan elevasi untuk memperbarui action ke System32. Recovery berikutnya dicoba pada trigger 5 menit berikutnya.') | Out-Null
            exit 0
        }
    } catch {
        Write-DvpSafeLog -Path $log -Message ('Backend task action tidak dapat diverifikasi: ' + $_.Exception.Message) | Out-Null
    }

    # A supervisor that owns managed-owner.lock is alive even if Scheduler reports
    # a transient state; only request a start when the singleton lock is free.
    $ownerFree = $true
    $ownerPath = Join-Path $logDir 'managed-owner.lock'
    if (Test-Path -LiteralPath $ownerPath) {
        $probe = $null
        try { $probe = [IO.File]::Open($ownerPath,'Open','ReadWrite','None') }
        catch { $ownerFree = $false }
        finally { if ($null -ne $probe) { $probe.Dispose() } }
    }
    if (-not $ownerFree -or [string]$task.State -in @('Running','Queued')) { exit 0 }
    if (-not (Test-Path -LiteralPath $stop)) {
        Start-ScheduledTask -TaskName $taskName -ErrorAction Stop
        Write-DvpSafeLog -Path $log -Message 'Main supervisor was not running and owner lock was free; recovery start requested.' | Out-Null
    }
} catch {
    try { Write-DvpSafeLog -Path $log -Message ("Wake recovery error: " + $_.Exception.Message) | Out-Null } catch { }
    exit 1
}
exit 0
