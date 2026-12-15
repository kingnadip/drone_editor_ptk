. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
. (Join-Path $PSScriptRoot 'safe_log.ps1')


function Write-DvpBrowserLog {
    param([string]$Path,[string]$Message)
    # Logging is intentionally non-fatal: a shared file lock must never prevent
    # the browser from opening after the backend has become healthy.
    try { [void](Write-DvpSafeLog -Path $Path -Message $Message) } catch { return $false }
    return $true
}

function Find-DvpChrome {
    $candidates = New-Object System.Collections.Generic.List[string]
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA, $env:ProgramW6432)) {
        if ($base) { $candidates.Add((Join-Path $base 'Google\Chrome\Application\chrome.exe')) }
    }
    foreach ($keyPath in @(
        'HKCU:\Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe',
        'HKLM:\Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe',
        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe'
    )) {
        try {
            $entry = Get-ItemProperty -LiteralPath $keyPath -ErrorAction Stop
            $registered = [string]$entry.'(default)'
            if ($registered) { $candidates.Add($registered) }
        } catch {}
    }
    try {
        $command = Get-Command chrome.exe -ErrorAction Stop
        if ($command.Source) { $candidates.Add([string]$command.Source) }
    } catch {}
    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    return $null
}




function Get-DvpChromeCrashRecordId {
    # Capture the current cursor so an old Windows Error event never causes a
    # browser reopen loop. A manual Chrome close does not create Application
    # Error / Windows Error Reporting records and is therefore not auto-reopened.
    try {
        $events = @(Get-WinEvent -FilterHashtable @{ LogName='Application'; Id=1000,1001; StartTime=(Get-Date).AddDays(-2) } -MaxEvents 100 -ErrorAction Stop |
            Where-Object { $_.Message -match '(?i)chrome\.exe' } | Sort-Object RecordId -Descending)
        if ($events.Count -gt 0) { return [long]$events[0].RecordId }
    } catch {}
    return [long]0
}

function Get-DvpChromeCrashRecordAfter {
    param([long]$AfterRecordId)
    try {
        $events = @(Get-WinEvent -FilterHashtable @{ LogName='Application'; Id=1000,1001; StartTime=(Get-Date).AddMinutes(-15) } -MaxEvents 100 -ErrorAction Stop |
            Where-Object { [long]$_.RecordId -gt $AfterRecordId -and $_.Message -match '(?i)chrome\.exe' } |
            Sort-Object RecordId)
        if ($events.Count -gt 0) { return $events[0] }
    } catch {}
    return $null
}

function Reset-DvpManagedChrome {
    param([string]$Chrome,[string]$Profile)
    # The profile is dedicated to DVP, never the operator's personal Chrome.
    # If an older DVP Chrome instance was started before DevTools was enabled,
    # close only that dedicated profile gracefully so the managed instance can
    # start with a loopback-only DevTools endpoint for reliable tab refresh.
    try {
        $probe=Invoke-RestMethod -Uri 'http://127.0.0.1:9222/json/version' -TimeoutSec 1 -ErrorAction Stop
        if ($probe.Browser) { return }
    } catch {}
    $profileRunning = $false
    try {
        $profileProcesses = @(Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" -ErrorAction Stop |
            Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($Profile,[StringComparison]::OrdinalIgnoreCase) -ge 0 })
        $profileRunning = $profileProcesses.Count -gt 0
    } catch {}
    if ($profileRunning) {
        try {
            $quitArgs=@('--user-data-dir="' + $Profile + '"','chrome://quit')
            $quit=Start-Process -FilePath $Chrome -ArgumentList $quitArgs -PassThru -ErrorAction Stop
            if ($quit) { $quit.WaitForExit(5000) }
            Start-Sleep -Milliseconds 500
        } catch {}
    }
}



function Close-DvpDashboardTabs {
    try {
        $tabs=Invoke-RestMethod -Uri 'http://127.0.0.1:9222/json/list' -TimeoutSec 2 -ErrorAction Stop
        $closed=0
        foreach ($tab in @($tabs)) {
            if ($tab.type -eq 'page' -and [string]$tab.url -match '^http://127\.0\.0\.1:80(0[0-9]|10)/') {
                try {
                    $id=[uri]::EscapeDataString([string]$tab.id)
                    Invoke-WebRequest -Uri ('http://127.0.0.1:9222/json/close/' + $id) -TimeoutSec 2 -UseBasicParsing | Out-Null
                    $closed++
                } catch {}
            }
        }
        return $closed
    } catch { return -1 }
}


function Get-DvpDashboardTab {
    try {
        $tabs = Invoke-RestMethod -Uri 'http://127.0.0.1:9222/json/list' -TimeoutSec 2 -ErrorAction Stop
        foreach ($tab in @($tabs)) {
            if ($tab.type -eq 'page' -and [string]$tab.url -match '^http://127\.0\.0\.1:80(0[0-9]|10)/') { return $tab }
        }
    } catch {}
    return $null
}

function Get-DvpManagedChromeProcessCount {
    $profile = Join-Path $env:DVP_HOME 'browser-profile'
    try {
        return @((Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" -ErrorAction Stop |
            Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($profile,[StringComparison]::OrdinalIgnoreCase) -ge 0 })).Count
    } catch {
        # WMI/CIM can be restricted by policy. The .NET Process handles do not
        # require WMI and are authoritative for a root process we have watched.
        $alive = 0
        try { foreach ($watch in @($global:DvpManagedChromeExitWatchers.Values)) { if ($watch.Process -and -not $watch.Process.HasExited) { $alive++ } } } catch {}
        if ($alive -gt 0) { return $alive }
        return @(Get-DvpManagedChromeMainProcessIds).Count
    }
}

function Get-DvpManagedChromeMainProcessIds {
    # Only the browser root process is tracked. Renderer/utility subprocess exits
    # are normal Chrome behavior and must not trigger a dashboard reopen.
    $profile = Join-Path $env:DVP_HOME 'browser-profile'
    try {
        $ids = @((Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" -ErrorAction Stop |
            Where-Object {
                $_.CommandLine -and
                $_.CommandLine.IndexOf($profile,[StringComparison]::OrdinalIgnoreCase) -ge 0 -and
                $_.CommandLine -notmatch '(?i)(^|\s)--type='
            } | ForEach-Object { [int]$_.ProcessId }))
        if ($ids.Count -gt 0) { return $ids }
    } catch {}
    # The last successful dedicated-browser launch records the root PID. This
    # fallback lets a new supervisor attach a .NET exit watcher when CIM is denied.
    try {
        $requestPath = Join-Path $env:DVP_LOG_DIR 'browser-request.json'
        $request = Get-Content -LiteralPath $requestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $browserRootPid = [int]$request.browser_pid
        if ($browserRootPid -gt 0) {
            $process = Get-Process -Id $browserRootPid -ErrorAction Stop
            return @([int]$process.Id)
        }
    } catch {}
    return @()
}

function Register-DvpManagedChromeExitWatch {
    param([System.Diagnostics.Process]$Process)
    if ($null -eq $Process) { return }
    try {
        $processId = [int]$Process.Id
        if ($processId -le 0) { return }
        if ($null -eq $global:DvpManagedChromeExitWatchers) { $global:DvpManagedChromeExitWatchers = @{} }
        if ($global:DvpManagedChromeExitWatchers.ContainsKey($processId)) { return }
        $source = "DvpChromeProcessExit_$PID`_$processId"
        $Process.EnableRaisingEvents = $true
        $messageData = [pscustomobject]@{ Path=[string]$global:DvpBrowserExitEventPath; ProcessId=$processId }
        Register-ObjectEvent -InputObject $Process -EventName Exited -SourceIdentifier $source -MessageData $messageData -Action {
            try {
                $watched = $Event.Sender
                $context = $Event.MessageData
                $record = [ordered]@{
                    process_id = [int]$context.ProcessId
                    exit_status = [long]$watched.ExitCode
                    time_created = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
                    recorded_at = [DateTimeOffset]::UtcNow.ToString('o')
                    source = 'dotnet_process_exited_event'
                }
                [IO.File]::WriteAllText([string]$context.Path,($record | ConvertTo-Json -Depth 4 -Compress),[Text.UTF8Encoding]::new($false))
            } catch {}
        } | Out-Null
        $global:DvpManagedChromeExitWatchers[$processId] = [pscustomobject]@{ Process=$Process; Source=$source }
        Write-DvpBrowserLog -Path (Join-Path $env:DVP_LOG_DIR 'launcher-bootstrap.log') -Message ("[BROWSER] .NET Process.Exited watcher attached to managed Chrome root PID=" + $processId) | Out-Null
        if ($Process.HasExited -and -not (Test-Path -LiteralPath $global:DvpBrowserExitEventPath)) {
            $record = [ordered]@{ process_id=$processId; exit_status=[long]$Process.ExitCode; time_created=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds(); recorded_at=[DateTimeOffset]::UtcNow.ToString('o'); source='dotnet_process_exited_poll' }
            [IO.File]::WriteAllText([string]$global:DvpBrowserExitEventPath,($record | ConvertTo-Json -Depth 4 -Compress),[Text.UTF8Encoding]::new($false))
        }
    } catch {
        try { Write-DvpBrowserLog -Path (Join-Path $env:DVP_LOG_DIR 'launcher-bootstrap.log') -Message ('[BROWSER][WARN] .NET Chrome process-exit watcher unavailable; process-count/Windows crash-log fallback remains active: ' + $_.Exception.Message) | Out-Null } catch {}
    }
}

function Register-DvpManagedChromeMainPid {
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return }
    try {
        if ($null -ne $global:DvpManagedChromeBrowserPids) {
            [bool]$added = $false
            [void]$global:DvpManagedChromeBrowserPids.TryAdd($ProcessId,$true)
        }
        $process = Get-Process -Id $ProcessId -ErrorAction Stop
        Register-DvpManagedChromeExitWatch -Process $process
    } catch {}
}

function Sync-DvpManagedChromeMainPids {
    try {
        foreach ($processId in @(Get-DvpManagedChromeMainProcessIds)) {
            Register-DvpManagedChromeMainPid -ProcessId ([int]$processId)
        }
    } catch {}
}

function Invoke-DvpDashboardNavigate {
    param($Tab,[string]$Url)
    if ($null -eq $Tab -or -not $Tab.webSocketDebuggerUrl) { return $false }
    $client = $null
    $cts = $null
    try {
        $client = New-Object System.Net.WebSockets.ClientWebSocket
        $cts = New-Object System.Threading.CancellationTokenSource
        $cts.CancelAfter(4000)
        $uri = [Uri][string]$Tab.webSocketDebuggerUrl
        $client.ConnectAsync($uri,$cts.Token).GetAwaiter().GetResult()
        $message = @{ id = 1; method = 'Page.navigate'; params = @{ url = $Url } } | ConvertTo-Json -Depth 5 -Compress
        $bytes = [Text.Encoding]::UTF8.GetBytes($message)
        $segment = [System.ArraySegment[byte]]::new([byte[]]$bytes)
        $client.SendAsync($segment,[System.Net.WebSockets.WebSocketMessageType]::Text,$true,$cts.Token).GetAwaiter().GetResult()
        return $true
    } catch {
        try { Write-DvpBrowserLog -Path (Join-Path $env:DVP_LOG_DIR 'launcher-bootstrap.log') -Message ('[BROWSER] Page.navigate failed: ' + $_.Exception.Message) | Out-Null } catch {}
        return $false
    } finally {
        if ($client) { try { $client.Abort() } catch {}; $client.Dispose() }
        if ($cts) { $cts.Dispose() }
    }
}

function Get-DvpDashboardTabState {
    # $true = managed dashboard tab exists; $false = DevTools confirmed no tab;
    # $null = DevTools unavailable and caller must inspect managed Chrome processes.
    try {
        $null = Invoke-RestMethod -Uri 'http://127.0.0.1:9222/json/version' -TimeoutSec 1 -ErrorAction Stop
        return ($null -ne (Get-DvpDashboardTab))
    } catch { return $null }
}

# A browser launch request is not proof that the browser rendered the page.
function Enter-DvpBrowserRequestLock {
    param([int]$TimeoutMilliseconds = 8000)
    $stream = $null
    $path = Join-Path $env:DVP_LOG_DIR 'browser-request.lock'
    $deadline = [DateTime]::UtcNow.AddMilliseconds($TimeoutMilliseconds)
    do {
        try {
            $stream = [IO.File]::Open($path,'OpenOrCreate','ReadWrite','None')
            return $stream
        } catch [IO.IOException] {
            Start-Sleep -Milliseconds 200
        } catch {
            return $null
        }
    } while ([DateTime]::UtcNow -lt $deadline)
    return $null
}

function Write-DvpBrowserRequestRecord {
    param([string]$Path,$Payload)
    $tmp = $Path + '.' + $PID + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
    try {
        $parent = Split-Path -Parent $Path
        if ($parent) { New-Item -ItemType Directory -Path $parent -Force -ErrorAction SilentlyContinue | Out-Null }
        $json = $Payload | ConvertTo-Json -Depth 8 -Compress
        [IO.File]::WriteAllText($tmp, $json, [Text.UTF8Encoding]::new($false))
        if (Test-Path -LiteralPath $Path) {
            # Atomic same-volume replacement; a reader sees either the old or new complete JSON.
            try { [IO.File]::Replace($tmp, $Path, $null, $true) }
            catch { Move-Item -LiteralPath $tmp -Destination $Path -Force -ErrorAction Stop }
        } else {
            Move-Item -LiteralPath $tmp -Destination $Path -ErrorAction Stop
        }
        return $true
    } catch {
        try { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue } catch {}
        try { Write-DvpBrowserLog -Path (Join-Path $env:DVP_LOG_DIR 'launcher-bootstrap.log') -Message ('[BROWSER] request-state write failed without cancelling browser action: ' + $_.Exception.Message) | Out-Null } catch {}
        return $false
    }
}

function Open-DvpDashboard {
    param([string]$Url,$State,[string]$Origin,[switch]$Force)
    $dir=$env:DVP_LOG_DIR
    $lock=$null
    try {
        $lock=Enter-DvpBrowserRequestLock -TimeoutMilliseconds 10000
        if (-not $lock) { throw 'Permintaan dashboard lain masih berjalan; request ini tidak membuat jendela Chrome kedua.' }
        $record=Join-Path $dir 'browser-request.json'
        if (-not $Force -and (Test-Path -LiteralPath $record)) {
            try {
                $old=Get-Content -LiteralPath $record -Raw -Encoding UTF8 | ConvertFrom-Json
                $sameRecentRequest = ($old.url -eq $Url -and $old.installation_id -eq $State.installation_id -and
                    $old.revision -eq $State.recovery_revision -and $old.request_accepted -eq $true -and
                    ([DateTimeOffset]::UtcNow-[DateTimeOffset]::Parse($old.requested_at)).TotalSeconds -lt 10)
                if ($sameRecentRequest) {
                    # Do not let a stale accepted record suppress the first browser
                    # launch after a crash/clean close. For the dedicated Chrome
                    # profile, confirm a live tab or managed browser process first.
                    if ([string]$old.browser_mode -like 'chrome_window*') {
                        $tabState = Get-DvpDashboardTabState
                        if ($tabState -eq $true) { return $true }
                        $managedChromeCount = Get-DvpManagedChromeProcessCount
                        if ($managedChromeCount -gt 0 -and [string]$old.browser_mode -eq 'chrome_window_started_devtools_unconfirmed') { return $true }
                    } elseif ([string]$old.browser_mode -like 'default_browser*') {
                        return $true
                    }
                }
            } catch {}
        }
        $accepted=$false; $failure=$null; $browserMode='default_browser'; $browserPath=$null; $browserPid=$null
        try {
            if ($env:DVP_OPEN_BROWSER -eq '0') {
                $browserMode='disabled_by_environment'
                $accepted=$true
            } else {
                $chrome=Find-DvpChrome
                if ($chrome) {
                    # Reuse the managed tab first. New dedicated Chrome instances receive
                    # background timer/renderer flags so foreground refresh remains
                    # responsive when the window is minimized or occluded.
                    $existingTab = Get-DvpDashboardTab
                    if ($existingTab -and (Invoke-DvpDashboardNavigate -Tab $existingTab -Url $Url)) {
                        $browserPath=$chrome; $browserMode='chrome_window_reused_tab'
                        $browserPid=$null; $accepted=$true
                    } else {
                        $profile=Join-Path $env:DVP_HOME 'browser-profile'
                        New-Item -ItemType Directory -Path $profile -Force | Out-Null
                        Reset-DvpManagedChrome -Chrome $chrome -Profile $profile
                        $chromeArgs=@(
                            '--user-data-dir="' + $profile + '"',
                            '--remote-debugging-address=127.0.0.1',
                            '--remote-debugging-port=9222',
                            '--disable-background-timer-throttling',
                            '--disable-renderer-backgrounding',
                            '--disable-backgrounding-occluded-windows',
                            '--new-tab',
                            $Url
                        )
                        $proc=Start-Process -FilePath $chrome -ArgumentList $chromeArgs -PassThru -ErrorAction Stop
                        $browserPath=$chrome; $browserPid=[int]$proc.Id
                        Register-DvpManagedChromeMainPid -ProcessId $browserPid
                        Register-DvpManagedChromeExitWatch -Process $proc
                        $browserMode='chrome_window_dedicated_profile'
                        $accepted=$true
                        # Confirm the managed page where DevTools is available. A
                        # missing DevTools handshake is diagnostic only: Start-Process
                        # already succeeded and must not be retried into duplicate windows.
                        $confirmUntil=[DateTime]::UtcNow.AddSeconds(4)
                        do {
                            if (Get-DvpDashboardTab) { break }
                            Start-Sleep -Milliseconds 250
                        } while ([DateTime]::UtcNow -lt $confirmUntil)
                        if (-not (Get-DvpDashboardTab)) {
                            $browserMode='chrome_window_started_devtools_unconfirmed'
                        }
                    }
                } else {
                    Start-Process -FilePath $Url -ErrorAction Stop
                    $browserMode='default_browser_chrome_not_found'
                    $accepted=$true
                }
            }
        } catch {
            $failure=$_.Exception.Message
            # Last-resort shell association is used only when the dedicated Chrome
            # launch itself failed. Backend health is independent of this action.
            try {
                Start-Process -FilePath $Url -ErrorAction Stop | Out-Null
                $accepted=$true; $browserMode='default_browser_fallback_after_chrome_error'
            } catch { $failure += ' | default browser fallback failed: ' + $_.Exception.Message }
        }
        $payload=@{url=$Url;installation_id=$State.installation_id;revision=$State.recovery_revision;origin=$Origin;browser_mode=$browserMode;browser_path=$browserPath;browser_pid=$browserPid;request_accepted=$accepted;error=$failure;requested_at=[DateTimeOffset]::UtcNow.ToString('o')}
        # State-file persistence is best-effort and must never reverse a successful browser launch.
        [void](Write-DvpBrowserRequestRecord -Path $record -Payload $payload)
        Write-DvpBrowserLog -Path (Join-Path $dir 'launcher-bootstrap.log') -Message ("[BROWSER] mode=$browserMode accepted=$accepted pid=$browserPid path=$browserPath error=$failure") | Out-Null
        return $accepted
    } catch {
        try { Write-DvpBrowserLog -Path (Join-Path $dir 'launcher-bootstrap.log') -Message ("[BROWSER] launch wrapper error: " + $_.Exception.Message) | Out-Null } catch {}
        return $false
    } finally { if ($lock) { $lock.Dispose() } }
}

# Refresh/reopen only on an explicit START, confirmed lifecycle recovery, backend
# replacement, or a managed Chrome process exit detected by run_managed.ps1.
# A dashboard tab closed while its managed Chrome session remains alive is treated
# as operator intent; a disappeared process tree is treated as recoverable.
function Refresh-DvpDashboard {
    param([string]$Url,$State,[string]$Origin)
    $dir=$env:DVP_LOG_DIR
    try {
        $tab = Get-DvpDashboardTab
        if ($tab) {
            if (-not (Invoke-DvpDashboardNavigate -Tab $tab -Url $Url)) { return $false }
            $payload=@{url=$Url;installation_id=$State.installation_id;revision=$State.recovery_revision;origin=$Origin;browser_mode='chrome_window_reused_tab';request_accepted=$true;refreshed_at=[DateTimeOffset]::UtcNow.ToString('o');requested_at=[DateTimeOffset]::UtcNow.ToString('o')}
            $recordLock = Enter-DvpBrowserRequestLock -TimeoutMilliseconds 2500
            if ($recordLock) {
                try { [void](Write-DvpBrowserRequestRecord -Path (Join-Path $dir 'browser-request.json') -Payload $payload) }
                finally { $recordLock.Dispose() }
            } else {
                Write-DvpBrowserLog -Path (Join-Path $dir 'launcher-bootstrap.log') -Message '[BROWSER] browser tab was navigated; state record write skipped because another writer owns the request lock.' | Out-Null
            }
            Write-DvpBrowserLog -Path (Join-Path $dir 'launcher-bootstrap.log') -Message ("[BROWSER] existing dashboard tab navigated; origin=$Origin url=$Url") | Out-Null
            return $true
        }
        # A persisted manual-close latch is checked by run_managed.ps1 before this
        # function is called. Resume/unlock/network recovery may recreate a missing
        # tab only when no operator-close intent is present.
        if ($Origin -in @('chrome_crash_recovery','operator_open_request','system_resume','session_unlock','network_recovery','backend_or_platform_switch')) {
            $forceOpen = ($Origin -eq 'operator_open_request')
            return (Open-DvpDashboard -Url $Url -State $State -Origin $Origin -Force:$forceOpen)
        }
        Write-DvpBrowserLog -Path (Join-Path $dir 'launcher-bootstrap.log') -Message ("[BROWSER] refresh skipped: managed tab is not available; origin=$Origin") | Out-Null
        return $false
    } catch {
        Write-DvpBrowserLog -Path (Join-Path $dir 'launcher-bootstrap.log') -Message ("[BROWSER] dashboard refresh failed: " + $_.Exception.Message) | Out-Null
        return $false
    }
}
