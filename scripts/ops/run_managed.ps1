param([switch]$Resume, [switch]$StartupTrigger, [switch]$DashboardOnly)
# Common entry for Task Scheduler and foreground fallback; owns bootstrap too.
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
. (Join-Path $PSScriptRoot 'browser_launch.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$package = Get-Content -LiteralPath (Join-Path $root 'frontend\package.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$expectedVersion = [string]$package.version
$releaseIdentity = Get-Content -LiteralPath (Join-Path $root 'backend\app\core\release_identity.py') -Raw -Encoding UTF8
$expectedRecovery = [regex]::Match($releaseIdentity,'RECOVERY_REVISION\s*=\s*"([^"]+)"').Groups[1].Value
$logDir = $env:DVP_LOG_DIR
if ($StartupTrigger) {
    $previousManualClose = Join-Path $logDir 'dashboard.manual-close.marker'
    if (Test-Path -LiteralPath $previousManualClose) {
        Remove-Item -LiteralPath $previousManualClose -Force -ErrorAction SilentlyContinue
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[BROWSER] New Windows boot/logon task invocation cleared the previous-session dashboard-close latch.' | Out-Null
    }
}
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$stop = if ($DashboardOnly) { Join-Path $logDir 'dashboard.stop.request' } else { Join-Path $logDir 'stop.request' }
$ownerMetadataPath = if ($DashboardOnly) { Join-Path $logDir 'dashboard-owner.json' } else { Join-Path $logDir 'managed-owner.json' }
$ownerLockPath = if ($DashboardOnly) { Join-Path $logDir 'dashboard-owner.lock' } else { Join-Path $logDir 'managed-owner.lock' }
$lock = $null; $job = $null; $rc = 1
try {
    try { $lock = [IO.File]::Open($ownerLockPath,'OpenOrCreate','ReadWrite','None') }
    catch [IO.IOException] { Write-Host 'DVP supervisor untuk role ini sudah berjalan; owner lock sedang dipakai.'; exit 0 }
    $ownerRole = if ($DashboardOnly) { 'interactive_dashboard' } else { 'combined_manual_supervisor' }
    $ownerToken = [guid]::NewGuid().ToString('N')
    $env:DVP_MANAGED_OWNER_PID = [string]$PID
    $env:DVP_MANAGED_OWNER_ROOT = $root
    $env:DVP_MANAGED_OWNER_TOKEN = $ownerToken
    $ownerMetadata = [ordered]@{ schema=3; pid=[int]$PID; root=$root; runner=$PSCommandPath; role=$ownerRole; owner_token=$ownerToken; started_at=[DateTimeOffset]::UtcNow.ToString('o') }
    $ownerTemp = $ownerMetadataPath + '.' + $PID + '.tmp'
    [IO.File]::WriteAllText($ownerTemp, ($ownerMetadata | ConvertTo-Json -Depth 4), [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $ownerTemp -Destination $ownerMetadataPath -Force
    if ($Resume -and -not $DashboardOnly) {
        try { $control = [IO.File]::Open((Join-Path $logDir 'lifecycle-control.lock'),'OpenOrCreate','ReadWrite','None') }
        catch [IO.IOException] { Write-Host 'Operasi STOP/START lain sedang berjalan.'; exit 43 }
        try { if (Test-Path -LiteralPath $stop) { Remove-Item -LiteralPath $stop -Force } }
        finally { $control.Dispose() }
    }
    if (Test-Path -LiteralPath $stop) { exit 0 }
    $roleLabel = if ($DashboardOnly) { '[DASHBOARD-ONLY] ' } else { '[MANAGED] ' }
    Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ($roleLabel+[DateTime]::Now+" root="+$root) | Out-Null
    # Telegram secret is opened only by backend notification service.
    $env:DVP_MANAGED_TASK = '1'
    if ($DashboardOnly) {
        # Interactive dashboard watcher has its own lock and never owns/starts the backend process.
        $env:DVP_OPEN_BROWSER = '1'
        $env:DVP_DISABLE_BROWSER = '0'
        $env:DVP_NO_BROWSER = '1'
        $env:DVP_AUTO_FRONTEND_REPAIR = '0' # backend startup.py is the only frontend installer/build owner
        $backendTask = Get-ScheduledTask -TaskName 'DVP-UAIP-Backend-24x7' -ErrorAction SilentlyContinue
        if ($backendTask -and [string]$backendTask.State -ne 'Running' -and [string]$backendTask.State -ne 'Disabled') {
            try { Start-ScheduledTask -TaskName 'DVP-UAIP-Backend-24x7' -ErrorAction Stop } catch {
                Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[DASHBOARD-ONLY][WARN] Backend task belum dapat dimulai: ' + $_.Exception.Message) | Out-Null
            }
        }
    } else {
        # The dashboard opens by default on explicit START. A stale opt-out value
        # must not silently leave localhost closed.
        if ($env:DVP_DISABLE_BROWSER -eq '1') { $env:DVP_OPEN_BROWSER = '0' }
        else { $env:DVP_OPEN_BROWSER = '1' }
        $env:DVP_NO_BROWSER = '1'
        $hostScript = Join-Path $PSScriptRoot 'managed_startup_host.ps1'
        $powerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        if (-not (Test-Path -LiteralPath $hostScript) -or -not (Test-Path -LiteralPath $powerShell)) {
            throw 'Hidden PowerShell startup host atau PowerShell executable tidak ditemukan.'
        }
        Add-Type -Path (Join-Path $PSScriptRoot 'OwnedJob.cs')
        $command = '"' + $powerShell + '" -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $hostScript + '"'
        $job = New-Object DvpOwnedJob -ArgumentList @($powerShell,$command,$root)
    }
    $sessionUnlockSource = "DvpSessionUnlock_$PID"
    $sessionResumeSource = "DvpSessionResume_$PID"
    $sessionUnlockMarker = Join-Path $logDir 'session-unlocked.marker'
    $sessionResumeMarker = Join-Path $logDir 'system-resumed.marker'
    $sessionEndingMarker = Join-Path $logDir 'system-session-ending.marker'
    $systemLifecyclePath = Join-Path $logDir 'system-lifecycle.json'
    $manualCloseMarker = Join-Path $logDir 'dashboard.manual-close.marker'
    $openRequestMarker = Join-Path $logDir 'dashboard.open-request.marker'
    $global:DvpSessionUnlockMarker = $sessionUnlockMarker
    $global:DvpSessionResumeMarker = $sessionResumeMarker
    $global:DvpSystemLifecyclePath = $systemLifecyclePath
    $global:DvpSessionEndingMarker = $sessionEndingMarker
    $global:DvpManualCloseMarker = $manualCloseMarker
    $global:DvpSessionUnlockHandler = $null
    $global:DvpSessionEndingHandler = $null
    $global:DvpPowerModeHandler = $null
    Remove-Item -LiteralPath $sessionUnlockMarker,$sessionResumeMarker -Force -ErrorAction SilentlyContinue
    # Subscribe independently: a denied unlock subscription must not prevent
    # the resume subscription (or vice versa) from being registered. Some
    # Windows images lack Win32_SessionChangeEvent (WBEM_E_INVALID_CLASS), so
    # prefer the .NET SessionSwitch event and retain WMI as a fallback.
    try {
        Add-Type -AssemblyName Microsoft.Win32.SystemEvents -ErrorAction Stop
        $global:DvpSessionUnlockHandler = [Microsoft.Win32.SessionSwitchEventHandler]{
            param($sender,$eventArgs)
            if ($eventArgs.Reason -eq [Microsoft.Win32.SessionSwitchReason]::SessionUnlock) {
                try { [System.IO.File]::WriteAllText($global:DvpSessionUnlockMarker,[DateTime]::UtcNow.ToString('o')) } catch {}
            }
        }
        [Microsoft.Win32.SystemEvents]::add_SessionSwitch($global:DvpSessionUnlockHandler)
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[SESSION] .NET SessionSwitch unlock recovery watcher registered.' | Out-Null
    } catch {
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[SESSION][WARN] .NET SessionSwitch watcher unavailable: ' + $_.Exception.Message) | Out-Null
    }
    # Distinguish an operator closing Chrome from Windows ending/suspending the
    # interactive session. A clean process exit alone is not proof of operator intent.
    try {
        Add-Type -AssemblyName Microsoft.Win32.SystemEvents -ErrorAction Stop
        $global:DvpSessionEndingHandler = [Microsoft.Win32.SessionEndingEventHandler]{
            param($sender,$eventArgs)
            try {
                $stamp = [DateTimeOffset]::UtcNow.ToString('o')
                $record = [ordered]@{ kind='session_ending'; reason=[string]$eventArgs.Reason; recorded_at=$stamp }
                [IO.File]::WriteAllText($global:DvpSystemLifecyclePath,($record | ConvertTo-Json -Compress),[Text.UTF8Encoding]::new($false))
                [IO.File]::WriteAllText($global:DvpSessionEndingMarker,$stamp,[Text.UTF8Encoding]::new($false))
                Remove-Item -LiteralPath $global:DvpManualCloseMarker -Force -ErrorAction SilentlyContinue
            } catch {}
        }
        [Microsoft.Win32.SystemEvents]::add_SessionEnding($global:DvpSessionEndingHandler)
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[SESSION] Windows SessionEnding lifecycle watcher registered.' | Out-Null
    } catch {
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[SESSION][WARN] SessionEnding watcher unavailable: ' + $_.Exception.Message) | Out-Null
    }
    try {
        Add-Type -AssemblyName Microsoft.Win32.SystemEvents -ErrorAction Stop
        $global:DvpPowerModeHandler = [Microsoft.Win32.PowerModeChangedEventHandler]{
            param($sender,$eventArgs)
            if ($eventArgs.Mode -eq [Microsoft.Win32.PowerModes]::Suspend) {
                try {
                    $record = [ordered]@{ kind='suspend'; recorded_at=[DateTimeOffset]::UtcNow.ToString('o') }
                    [IO.File]::WriteAllText($global:DvpSystemLifecyclePath,($record | ConvertTo-Json -Compress),[Text.UTF8Encoding]::new($false))
                } catch {}
            }
        }
        [Microsoft.Win32.SystemEvents]::add_PowerModeChanged($global:DvpPowerModeHandler)
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[POWER] Windows suspend lifecycle watcher registered.' | Out-Null
    } catch {
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[POWER][WARN] Suspend watcher unavailable: ' + $_.Exception.Message) | Out-Null
    }
    try {
        Register-WmiEvent -Query "SELECT * FROM Win32_SessionChangeEvent WHERE EventType = 8" -SourceIdentifier $sessionUnlockSource -Action {
                try { [System.IO.File]::WriteAllText($global:DvpSessionUnlockMarker,[DateTime]::UtcNow.ToString('o')) } catch {}
            } | Out-Null
            Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[SESSION] WMI SessionUnlock fallback registered.' | Out-Null
        } catch {
            Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[SESSION][WARN] Unlock watcher unavailable (.NET and WMI): ' + $_.Exception.Message) | Out-Null
        }
    try {
        Register-WmiEvent -Query "SELECT * FROM Win32_PowerManagementEvent WHERE EventType = 7" -SourceIdentifier $sessionResumeSource -Action {
            try { [System.IO.File]::WriteAllText($global:DvpSessionResumeMarker,[DateTime]::UtcNow.ToString('o')) } catch {}
        } | Out-Null
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[SESSION] System-resume recovery watcher registered.' | Out-Null
    } catch { Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[SESSION][WARN] Resume watcher unavailable: ' + $_.Exception.Message) | Out-Null }
    $stopAt = $null; $opened = $false; $nextBrowser = [DateTime]::MinValue; $nextStatus = [DateTime]::MinValue
    $refreshPending = $false; $refreshOrigin = 'system_resume'
    $manualDashboardClose = (Test-Path -LiteralPath $manualCloseMarker); $dashboardTabObserved = $false
    # A manual tab-close choice is scoped to the current Windows boot. If Windows
    # restarted after that marker was written, the previous browser session ended
    # because of a system lifecycle event; clear the stale latch for this new boot.
    if ($manualDashboardClose) {
        try {
            $bootUtc = (Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction Stop).LastBootUpTime.ToUniversalTime()
            $markerUtc = (Get-Item -LiteralPath $manualCloseMarker -ErrorAction Stop).LastWriteTimeUtc
            if ($bootUtc -gt $markerUtc.AddSeconds(3)) {
                Remove-Item -LiteralPath $manualCloseMarker -Force -ErrorAction SilentlyContinue
                $manualDashboardClose = $false
                Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[RECOVERY] Windows boot changed since the previous dashboard close marker; auto-open re-enabled for the new session.' | Out-Null
            }
        } catch { }
    }
    if (Test-Path -LiteralPath $systemLifecyclePath) {
        try {
            $life = Get-Content -LiteralPath $systemLifecyclePath -Raw -Encoding UTF8 | ConvertFrom-Json
            $bootUtc = (Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction Stop).LastBootUpTime.ToUniversalTime()
            $lifeUtc = [DateTimeOffset]::Parse([string]$life.recorded_at).UtcDateTime
            if ($life.kind -eq 'session_ending' -or $bootUtc -gt $lifeUtc.AddSeconds(3)) {
                Remove-Item -LiteralPath $manualCloseMarker,$sessionEndingMarker,$systemLifecyclePath -Force -ErrorAction SilentlyContinue
                $manualDashboardClose = $false
                Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[RECOVERY] Lifecycle Windows terdeteksi; latch penutupan manual dari sesi sebelumnya tidak diterapkan ke sesi baru.' | Out-Null
            }
        } catch { }
    }
    if ($manualDashboardClose) { $opened = $true; Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[BROWSER] Explicit dashboard-tab close intent loaded; dashboard auto-open is paused until START or a new Windows boot.' | Out-Null }
    $browserCrashPending = $false
    $browserExitRetry = 0; $browserLaunchRequestedAt = $null
    $nextDashboardTabCheck = [DateTime]::UtcNow.AddSeconds(15)
    $lastNetworkOnline = $null; $nextNetworkCheck = [DateTime]::UtcNow.AddSeconds(15)
    $networkStatusPath = Join-Path $env:DVP_DATA_DIR 'health\network-status.json'
    $lastBackendPid = ''; $lastBackendUrl = ''; $lastRevision = ''; $lastFingerprint = ''; $lastAppVersion = ''
    $backendHealthySeen = $false; $backendHealthFailures = 0; $nextBackendHealthProbe = [DateTime]::UtcNow.AddSeconds(20)
    $lastChromeCrashRecord = Get-DvpChromeCrashRecordId
    $nextChromeCrashCheck = [DateTime]::UtcNow.AddSeconds(15)
    $chromeExitSource = "DvpChromeStop_$PID"
    $browserExitEventPath = Join-Path $logDir ("managed-chrome-exit-$PID.json")
    Remove-Item -LiteralPath $browserExitEventPath -Force -ErrorAction SilentlyContinue
    $global:DvpManagedChromeBrowserPids = [System.Collections.Concurrent.ConcurrentDictionary[int,bool]]::new()
    $global:DvpManagedChromeExitWatchers = @{}
    $global:DvpBrowserExitEventPath = $browserExitEventPath
    try {
        $chromeEventContext = [pscustomobject]@{ PidRegistry=$global:DvpManagedChromeBrowserPids; OutputPath=$browserExitEventPath }
        Register-WmiEvent -Query "SELECT * FROM Win32_ProcessStopTrace WHERE ProcessName='chrome.exe'" -SourceIdentifier $chromeExitSource -MessageData $chromeEventContext -Action {
            try {
                $stopped = $Event.SourceEventArgs.NewEvent
                $context = $Event.MessageData
                $stoppedPid = [int]$stopped.ProcessID
                if ($context.PidRegistry -and $context.PidRegistry.ContainsKey($stoppedPid)) {
                    $record = [ordered]@{
                        process_id = $stoppedPid
                        exit_status = [long]$stopped.ExitStatus
                        time_created = [long]$stopped.TIME_CREATED
                        recorded_at = [DateTimeOffset]::UtcNow.ToString('o')
                    }
                    [IO.File]::WriteAllText([string]$context.OutputPath,($record | ConvertTo-Json -Depth 4 -Compress),[Text.UTF8Encoding]::new($false))
                    $ignored = $false
                    [void]$context.PidRegistry.TryRemove($stoppedPid,[ref]$ignored)
                }
            } catch {}
        } | Out-Null
        Sync-DvpManagedChromeMainPids
    } catch {
        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[BROWSER][WARN] WMI process-stop subscription unavailable; .NET Process.Exited watcher and Windows crash-log fallback remain active: ' + $_.Exception.Message) | Out-Null
    }
    while ($DashboardOnly -or ($null -ne $job -and -not $job.Exited)) {
        if (-not $DashboardOnly -and $null -ne $job -and -not (Test-Path -LiteralPath $stop) -and [DateTime]::UtcNow -ge $nextBackendHealthProbe) {
            $nextBackendHealthProbe = [DateTime]::UtcNow.AddSeconds(20)
            try {
                $healthState = Get-Content -LiteralPath (Join-Path $logDir 'startup-state.json') -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json
                if ($healthState.root -ine $root -or $healthState.state -notin @('ready','existing_backend') -or [int]$healthState.port -lt 8000 -or [int]$healthState.port -gt 8010) {
                    if ($backendHealthySeen) { throw 'startup-state missing, stale, or belongs to another release after backend was healthy.' }
                } else {
                    $live = Invoke-RestMethod -Uri ('http://127.0.0.1:' + [int]$healthState.port + '/api/live') -TimeoutSec 4 -ErrorAction Stop
                    if ($live.app -ne 'Drone Video Platform' -or $live.status -ne 'ok' -or
                        $live.version -ne $healthState.app_version -or
                        $live.installation_id -ne $healthState.installation_id -or
                        $live.recovery_revision -ne $healthState.recovery_revision -or
                        $live.frontend_source_fingerprint -ne $healthState.frontend_source_fingerprint) {
                        throw 'API /api/live identity/version/fingerprint tidak cocok dengan startup-state release aktif.'
                    }
                    $backendHealthySeen = $true
                    $backendHealthFailures = 0
                }
            } catch {
                if ($backendHealthySeen) {
                    $backendHealthFailures++
                    Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[HEALTH][WARN] Backend API probe gagal ' + $backendHealthFailures + '/12: ' + $_.Exception.Message) | Out-Null
                    if ($backendHealthFailures -ge 12) {
                        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[HEALTH][RECOVERY] API tidak responsif pada 12 probe berurutan (~4 menit) setelah pernah sehat; menghentikan hanya owned process tree agar supervisor/Task Scheduler dapat restart dari durable queue/checkpoint.' | Out-Null
                        try { $job.Terminate() } catch { Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ('[HEALTH][ERROR] Owned job terminate gagal: ' + $_.Exception.Message) | Out-Null }
                        break
                    }
                }
            }
        }
        if (Test-Path -LiteralPath $sessionEndingMarker) {
            $manualDashboardClose = $false
            $opened = $false
            $dashboardTabObserved = $false
            Remove-Item -LiteralPath $manualCloseMarker,$sessionEndingMarker,$systemLifecyclePath -Force -ErrorAction SilentlyContinue
            Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[SESSION] Windows logoff/shutdown terdeteksi; manual-close latch dibersihkan agar auto-open aktif pada logon berikutnya.' | Out-Null
        }
        if (Test-Path -LiteralPath $sessionUnlockMarker) {
            $refreshPending = $true; $refreshOrigin = 'session_unlock'
            Remove-Item -LiteralPath $sessionUnlockMarker -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path -LiteralPath $sessionResumeMarker) {
            $refreshPending = $true; $refreshOrigin = 'system_resume'
            Remove-Item -LiteralPath $sessionResumeMarker -Force -ErrorAction SilentlyContinue
            try {
                $life = Get-Content -LiteralPath $systemLifecyclePath -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($life.kind -eq 'suspend') { Remove-Item -LiteralPath $systemLifecyclePath -Force -ErrorAction SilentlyContinue }
            } catch {}
        }
        if (Test-Path -LiteralPath $openRequestMarker) {
            Remove-Item -LiteralPath $openRequestMarker -Force -ErrorAction SilentlyContinue
            $manualDashboardClose = $false
            $refreshPending = $true; $refreshOrigin = 'operator_open_request'
            Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[BROWSER] Explicit operator START request received; dashboard reopen is permitted.' | Out-Null
        }
        if ([DateTime]::UtcNow -ge $nextChromeCrashCheck) {
            $nextChromeCrashCheck = [DateTime]::UtcNow.AddSeconds(15)
            $crash = Get-DvpChromeCrashRecordAfter $lastChromeCrashRecord
            if ($crash) {
                $lastChromeCrashRecord = [long]$crash.RecordId
                $manualDashboardClose = $false
                $browserCrashPending = $true
                Remove-Item -LiteralPath $manualCloseMarker -Force -ErrorAction SilentlyContinue
                $refreshPending = $true; $refreshOrigin = 'chrome_crash_recovery'
                Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[RECOVERY] Chrome application crash detected in Windows Application log; record=" + $crash.RecordId) | Out-Null
            }
        }
        if ([DateTime]::UtcNow -ge $nextNetworkCheck) {
            $nextNetworkCheck = [DateTime]::UtcNow.AddSeconds(15)
            try {
                if (Test-Path -LiteralPath $networkStatusPath) {
                    $networkState = Get-Content -LiteralPath $networkStatusPath -Raw -Encoding UTF8 | ConvertFrom-Json
                    if ($networkState.online -is [bool]) {
                        $currentNetworkOnline = [bool]$networkState.online
                        if ($null -ne $lastNetworkOnline -and -not $lastNetworkOnline -and $currentNetworkOnline) {
                            $tabState = Get-DvpDashboardTabState
                            if ($opened -and -not $manualDashboardClose -and $tabState -eq $true) {
                                $refreshPending = $true; $refreshOrigin = 'network_recovery'
                                Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[RECOVERY] Internet access restored; refreshing the still-open DVP dashboard tab.' | Out-Null
                            } elseif ($opened -and -not $manualDashboardClose -and $null -eq $tabState) {
                                $refreshPending = $true; $refreshOrigin = 'network_recovery'
                            }
                        }
                        $lastNetworkOnline = $currentNetworkOnline
                    }
                }
            } catch {}
        }
        if ([DateTime]::UtcNow -ge $nextDashboardTabCheck -and $opened -and -not $manualDashboardClose -and -not $browserCrashPending -and -not $refreshPending) {
            $nextDashboardTabCheck = [DateTime]::UtcNow.AddSeconds(15)
            $tabState = Get-DvpDashboardTabState
            Sync-DvpManagedChromeMainPids
            $chromeCount = Get-DvpManagedChromeProcessCount
            if ($tabState -eq $true) {
                try {
                    if (Test-Path -LiteralPath $systemLifecyclePath) {
                        $life = Get-Content -LiteralPath $systemLifecyclePath -Raw -Encoding UTF8 | ConvertFrom-Json
                        if ($life.kind -eq 'suspend') { Remove-Item -LiteralPath $systemLifecyclePath -Force -ErrorAction SilentlyContinue }
                    }
                } catch {}
                $dashboardTabObserved = $true
                $browserLaunchRequestedAt = $null
                $browserExitRetry = 0
            } elseif ($chromeCount -eq 0 -and ($dashboardTabObserved -or ($null -ne $browserLaunchRequestedAt -and ([DateTime]::UtcNow - $browserLaunchRequestedAt).TotalSeconds -ge 45))) {
                # WMI ProcessStopTrace captures the dedicated Chrome exit status.
                # A clean exit is operator intent only when no Windows session-ending
                # or suspend lifecycle marker exists; crashes and system lifecycle exits
                # are recovered automatically.
                $exitInfo = $null
                if (Test-Path -LiteralPath $browserExitEventPath) {
                    try { $exitInfo = Get-Content -LiteralPath $browserExitEventPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch {}
                }
                $systemLifecycleExit = $false
                try {
                    if (Test-Path -LiteralPath $systemLifecyclePath) {
                        $life = Get-Content -LiteralPath $systemLifecyclePath -Raw -Encoding UTF8 | ConvertFrom-Json
                        $systemLifecycleExit = $life.kind -in @('suspend','session_ending')
                    }
                } catch {}
                $uncleanExit = ($null -ne $exitInfo -and [long]$exitInfo.exit_status -ne 0) -or $browserCrashPending -or $systemLifecycleExit
                $gracefulExit = ($null -ne $exitInfo -and [long]$exitInfo.exit_status -eq 0)
                if ($gracefulExit -and -not $uncleanExit) {
                    $manualDashboardClose = $true; $refreshPending = $false; $opened = $true
                    [IO.File]::WriteAllText($manualCloseMarker,[DateTimeOffset]::UtcNow.ToString('o'),[Text.UTF8Encoding]::new($false))
                    Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[BROWSER] Dedicated Chrome exited cleanly (status 0) without a Windows lifecycle event; treated as operator close and automatic reopen paused until explicit START or next Windows boot.' | Out-Null
                } elseif ($uncleanExit) {
                    $manualDashboardClose = $false; $refreshPending = $false; $opened = $false
                    $dashboardTabObserved = $false; $browserLaunchRequestedAt = $null
                    Remove-Item -LiteralPath $manualCloseMarker,$browserExitEventPath -Force -ErrorAction SilentlyContinue
                    $browserExitRetry++
                    $retryDelay = [int][Math]::Min(300, 15 * [Math]::Pow(2, [Math]::Min(4, $browserExitRetry - 1)))
                    $nextBrowser = [DateTime]::UtcNow.AddSeconds($retryDelay)
                    if ($systemLifecycleExit) {
                        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[RECOVERY] Dedicated Chrome exited after Windows suspend/logoff/shutdown lifecycle; dashboard reopen scheduled in " + $retryDelay + ' seconds (attempt ' + $browserExitRetry + ').') | Out-Null
                        Remove-Item -LiteralPath $systemLifecyclePath -Force -ErrorAction SilentlyContinue
                    } else {
                        Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[RECOVERY] Dedicated Chrome exited abnormally; dashboard reopen scheduled in " + $retryDelay + ' seconds (attempt ' + $browserExitRetry + ').') | Out-Null
                    }
                } else {
                    # An unclassified exit is not proof of operator intent. Recover
                    # by default; only a positively observed clean exit (status 0)
                    # or an explicitly closed DVP tab is treated as operator close.
                    $manualDashboardClose = $false; $refreshPending = $false; $opened = $false
                    $dashboardTabObserved = $false; $browserLaunchRequestedAt = $null
                    Remove-Item -LiteralPath $manualCloseMarker -Force -ErrorAction SilentlyContinue
                    $browserExitRetry++
                    $retryDelay = [int][Math]::Min(300, 15 * [Math]::Pow(2, [Math]::Min(4, $browserExitRetry - 1)))
                    $nextBrowser = [DateTime]::UtcNow.AddSeconds($retryDelay)
                    Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[RECOVERY][WARN] Managed Chrome exited without a classifiable WMI/WER record; treated as system/process failure and dashboard reopen scheduled in " + $retryDelay + ' seconds. Operator close still requires a clean exit record or explicit STOP.') | Out-Null
                }
                $browserCrashPending = $false
            } elseif ($dashboardTabObserved -and $tabState -eq $false -and $chromeCount -gt 0) {
                # DevTools responds and the managed Chrome process is still alive,
                # but the DVP tab is gone. This is the strongest available signal
                # of an intentional tab close. Pause reopen to avoid fighting the
                # operator; explicit START clears this marker.
                $manualDashboardClose = $true; $refreshPending = $false
                [IO.File]::WriteAllText($manualCloseMarker, [DateTimeOffset]::UtcNow.ToString('o'))
                Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message '[BROWSER] DVP tab closed while managed Chrome is still running; treated as operator tab-close intent. Use START to reopen.' | Out-Null
            }
        }
        if (Test-Path -LiteralPath $stop) {
            if ($null -eq $stopAt) { $stopAt = [DateTime]::UtcNow }
            # Allow Python to stop admission and close SQLite before hard recovery.
            if (([DateTime]::UtcNow - $stopAt).TotalSeconds -ge 45) { break }
        } elseif ($env:DVP_OPEN_BROWSER -eq '0') {
            $opened = $true
        } elseif ([DateTime]::UtcNow -ge $nextBrowser) {
            $nextBrowser = [DateTime]::UtcNow.AddSeconds(10)
            try {
                $s = Get-Content -LiteralPath (Join-Path $logDir 'startup-state.json') -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($s.root -eq $root -and $s.app_version -eq $expectedVersion -and $s.recovery_revision -eq $expectedRecovery -and $s.state -in @('ready','existing_backend') -and $s.port -ge 8000 -and $s.port -le 8010) {
                    $url = 'http://127.0.0.1:' + $s.port + '/'
                    $h = Invoke-RestMethod -Uri ($url + 'api/live') -TimeoutSec 2
                    $admissionPath = Join-Path $root 'backend\app\core\uaip\admission.py'
                    if ($h.app -eq 'Drone Video Platform' -and $h.status -eq 'ok' -and $h.version -eq $s.app_version -and $h.installation_id -eq $s.installation_id -and $h.frontend_source_fingerprint -eq $s.frontend_source_fingerprint -and $h.recovery_revision -eq $s.recovery_revision -and $h.admission_runtime.helper_available -eq $true -and $h.admission_runtime.module_file -ieq $admissionPath) {
                        $currentPid = [string]$s.backend_pid
                        $currentRevision = [string]$s.recovery_revision
                        $currentFingerprint = [string]$s.frontend_source_fingerprint
                        $changed = (($lastBackendUrl -and $lastBackendPid -ne $currentPid) -or
                                    ($lastBackendUrl -and $lastBackendUrl -ne $url) -or
                                    ($lastRevision -and $lastRevision -ne $currentRevision) -or
                                    ($lastFingerprint -and $lastFingerprint -ne $currentFingerprint) -or
                                    ($lastAppVersion -and $lastAppVersion -ne [string]$s.app_version))
                        if (-not $opened) {
                            if (-not $manualDashboardClose) {
                                $opened = Open-DvpDashboard -Url $url -State $s -Origin 'managed_task'
                                if ($opened) { $browserLaunchRequestedAt = [DateTime]::UtcNow; Remove-Item -LiteralPath $manualCloseMarker -Force -ErrorAction SilentlyContinue }
                            }
                        } elseif ($refreshPending -or $changed) {
                            $origin = if ($refreshPending) { $refreshOrigin } else { 'backend_or_platform_switch' }
                            $tabState = Get-DvpDashboardTabState
                            $crashRecovery = ($origin -eq 'chrome_crash_recovery')
                            if ($manualDashboardClose -and -not $crashRecovery) {
                                $refreshPending = $false
                            } elseif ($crashRecovery -or $origin -eq 'operator_open_request' -or
                                      $origin -in @('system_resume','session_unlock','backend_or_platform_switch') -or $tabState -eq $true) {
                                $opened = Refresh-DvpDashboard -Url $url -State $s -Origin $origin
                                if ($opened -and $tabState -ne $true) { $browserLaunchRequestedAt = [DateTime]::UtcNow }
                                $refreshPending = -not $opened
                                if ($opened) {
                                    $manualDashboardClose = $false; $browserCrashPending = $false
                                    Remove-Item -LiteralPath $manualCloseMarker -Force -ErrorAction SilentlyContinue
                                }
                            } elseif ($tabState -eq $false) {
                                # A clean missing tab during an ordinary refresh is treated as
                                # operator intent. Explicit resume/unlock recovery is handled above;
                                # a previously persisted manual-close marker always takes precedence.
                                $manualDashboardClose = $true; $refreshPending = $false
                                Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[BROWSER] Refresh skipped; no dashboard tab is open and no Chrome crash event was detected. origin=" + $origin) | Out-Null
                            } else {
                                # DevTools is temporarily unreachable during resume/startup;
                                # keep the refresh pending instead of misclassifying it as manual close.
                                $refreshPending = $true
                            }
                        }
                        if ($opened) {
                            $lastBackendPid = $currentPid; $lastBackendUrl = $url
                            $lastRevision = $currentRevision; $lastFingerprint = $currentFingerprint
                            $lastAppVersion = [string]$s.app_version
                        }
                    }
                }
            } catch { }
        }
        if ($Resume -and [DateTime]::UtcNow -ge $nextStatus) {
            $nextStatus=[DateTime]::UtcNow.AddSeconds(10)
            $boot=Join-Path $logDir 'launcher-bootstrap.log'
            if (Test-Path -LiteralPath $boot) { Get-Content -LiteralPath $boot -Encoding UTF8 -Tail 4 }
        }
        Start-Sleep -Seconds 1
    }
    if ($DashboardOnly -and (Test-Path -LiteralPath $stop)) { $rc = 0 }
    elseif ($null -ne $job -and $job.Exited) {
        $rc = [int]$job.ExitCode
        if (-not (Test-Path -LiteralPath $stop)) {
            # An unmarked child exit is an unexpected termination, even when
            # it returned code 0. Non-zero forces Task Scheduler's native
            # restart-on-failure policy; recovery does not rely on a periodic launcher.
            Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[RECOVERY] Owned DVP runner exited without operator STOP; exit=$rc; requesting scheduler restart.") | Out-Null
            if ($rc -eq 0) { $rc = 1 }
        }
    }
    if ($null -ne $job -and $job.Active -gt 0) {
        $job.Terminate()
        $deadline = [DateTime]::UtcNow.AddSeconds(10)
        while ($job.Active -gt 0 -and [DateTime]::UtcNow -lt $deadline) { Start-Sleep -Milliseconds 200 }
        if ($null -ne $job -and $job.Active -gt 0) { throw 'Owned job masih memiliki proses aktif.' }
    }
    if (Test-Path -LiteralPath $stop) { $rc = 0 }
} catch {
    Write-DvpSafeLog -Path (Join-Path $logDir 'launcher-bootstrap.log') -Message ("[OWNED JOB] " + $_.Exception.Message) | Out-Null
    Write-Host $_.Exception.Message
    $rc = 1
} finally {
    try {
        if ($global:DvpSessionUnlockHandler) {
            [Microsoft.Win32.SystemEvents]::remove_SessionSwitch($global:DvpSessionUnlockHandler)
        }
    } catch {}
    try {
        if ($global:DvpSessionEndingHandler) {
            [Microsoft.Win32.SystemEvents]::remove_SessionEnding($global:DvpSessionEndingHandler)
        }
    } catch {}
    try {
        if ($global:DvpPowerModeHandler) {
            [Microsoft.Win32.SystemEvents]::remove_PowerModeChanged($global:DvpPowerModeHandler)
        }
    } catch {}
    try { Unregister-Event -SourceIdentifier $sessionUnlockSource -ErrorAction SilentlyContinue } catch {}
    try { Get-Job -Name $sessionUnlockSource -ErrorAction SilentlyContinue | Remove-Job -Force -ErrorAction SilentlyContinue } catch {}
    try { Unregister-Event -SourceIdentifier $sessionResumeSource -ErrorAction SilentlyContinue } catch {}
    try { Get-Job -Name $sessionResumeSource -ErrorAction SilentlyContinue | Remove-Job -Force -ErrorAction SilentlyContinue } catch {}
    try { Unregister-Event -SourceIdentifier $chromeExitSource -ErrorAction SilentlyContinue } catch {}
    try {
        foreach ($watch in @($global:DvpManagedChromeExitWatchers.Values)) {
            try { Unregister-Event -SourceIdentifier $watch.Source -ErrorAction SilentlyContinue } catch {}
            try { if ($watch.Process) { $watch.Process.Dispose() } } catch {}
        }
        $global:DvpManagedChromeExitWatchers.Clear()
    } catch {}
    try { Get-Job -Name $chromeExitSource -ErrorAction SilentlyContinue | Remove-Job -Force -ErrorAction SilentlyContinue } catch {}
    Remove-Variable -Name DvpSessionUnlockMarker -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpSessionResumeMarker -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpSessionUnlockHandler -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpSessionEndingHandler -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpPowerModeHandler -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpSystemLifecyclePath -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpSessionEndingMarker -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpManualCloseMarker -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpManagedChromeBrowserPids -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpManagedChromeExitWatchers -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable -Name DvpBrowserExitEventPath -Scope Global -ErrorAction SilentlyContinue
    if ($null -ne $job) { $job.Dispose() }
    if ($null -ne $lock) { $lock.Dispose() }
    # Release the exclusive lock before deleting our metadata. A new release may
    # acquire it immediately and replace this file; PID checking prevents us from
    # deleting metadata written by that newer owner.
    if (Test-Path -LiteralPath $ownerMetadataPath) {
        try {
            $currentOwner = Get-Content -LiteralPath $ownerMetadataPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ([int]$currentOwner.pid -eq [int]$PID -and [string]$currentOwner.root -ieq [string]$root) {
                Remove-Item -LiteralPath $ownerMetadataPath -Force -ErrorAction SilentlyContinue
            }
        } catch {}
    }
}
exit $rc
