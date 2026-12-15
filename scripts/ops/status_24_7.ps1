$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
. (Join-Path $PSScriptRoot 'task_action_helpers.ps1')
$storageReady = $false
try {
    Set-DvpStorageEnvironment -ReadOnly | Out-Null
    $storageReady = (Test-Path -LiteralPath $env:DVP_HOME -PathType Container) -and (Test-Path -LiteralPath $env:DVP_DATA_DIR -PathType Container)
    if ($env:DVP_PORTABLE_MODE -eq '1' -and -not $storageReady) { Write-Host '[INFO] Portable workspace belum diinisialisasi; folder dibuat saat START/AI provisioning.'; $storageReady = $true }
} catch {
    Write-Host ('[STORAGE][ERROR] ' + $_.Exception.Message)
    Write-Host '[STORAGE][SAFE] Tidak memilih atau membuat database alternatif. Periksa storage-location.json dan volume yang dipin.'
    $anchorPath = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'DroneVideoPlatform\storage-location.json' } elseif ($env:APPDATA) { Join-Path $env:APPDATA 'DroneVideoPlatform\storage-location.json' } else { $null }
    $pinnedHome = $null
    try { if ($anchorPath -and (Test-Path -LiteralPath $anchorPath -PathType Leaf)) { $anchor = Get-Content -LiteralPath $anchorPath -Raw -Encoding UTF8 | ConvertFrom-Json; $pinnedHome = [string]$anchor.home } } catch {}
    if ($pinnedHome) { $env:DVP_HOME = $pinnedHome; $env:DVP_DATA_DIR = if ($anchor.data) { [string]$anchor.data } else { Join-Path $pinnedHome 'data' }; $env:DVP_LOG_DIR = Join-Path $pinnedHome 'logs' }
    else { $env:DVP_LOG_DIR = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'DroneVideoPlatform\diagnostics' } else { Join-Path $env:TEMP 'DroneVideoPlatform\diagnostics' } }
    if (-not (Test-Path -LiteralPath $env:DVP_LOG_DIR -PathType Container)) { try { New-Item -ItemType Directory -Path $env:DVP_LOG_DIR -Force | Out-Null } catch {} }
    if (-not $env:DVP_DATA_DIR) { $env:DVP_DATA_DIR = '[storage unavailable]' }
}
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$logDir = $env:DVP_LOG_DIR
$ownerLockPath = Join-Path $logDir 'managed-owner.lock'
$backendTaskName = 'DVP-UAIP-Backend-24x7'
$dashboardTaskName = 'DVP-UAIP-Dashboard-AtLogOn'
$legacyTaskName = 'DVP-UAIP-24x7'
$wakeTaskName = 'DVP-UAIP-Wake-Recovery' # legacy only; HF18 does not register a wake timer
function Get-DvpTaskRunnerRoot([object]$Task) {
    if (-not $Task) { return $null }
    $summary = Get-DvpTaskActionSummary $Task
    if ($summary.Count -ne 1 -or -not $summary.FirstArguments) { return $null }
    $match = [regex]::Match([string]$summary.FirstArguments, '(?i)-File\s+"([^"]+\.ps1)"')
    if (-not $match.Success) { return $null }
    $scriptPath = [Environment]::ExpandEnvironmentVariables($match.Groups[1].Value)
    if (-not [IO.Path]::IsPathRooted($scriptPath)) { return $null }
    try { return [IO.Path]::GetFullPath((Split-Path (Split-Path (Split-Path $scriptPath -Parent) -Parent) -Parent)) } catch { return $null }
}
$task = Get-ScheduledTask -TaskName $backendTaskName -ErrorAction SilentlyContinue
$dashboardTask = Get-ScheduledTask -TaskName $dashboardTaskName -ErrorAction SilentlyContinue
$legacyTask = Get-ScheduledTask -TaskName $legacyTaskName -ErrorAction SilentlyContinue
$wakeTask = Get-ScheduledTask -TaskName $wakeTaskName -ErrorAction SilentlyContinue

function Show-DvpTaskStatus([string]$TaskName, [string]$Role) {
    $current = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $current) { Write-Host ($Role + ': belum terdaftar (' + $TaskName + ')'); return }
    Write-Host ($Role + ': ' + $current.State + ' | Enabled: ' + ([string]$current.State -ne 'Disabled'))
    try {
        [xml]$taskXml = Export-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        $triggerNodes = $taskXml.SelectNodes("//*[local-name()='BootTrigger' or local-name()='LogonTrigger' or local-name()='SessionStateChangeTrigger' or local-name()='EventTrigger' or local-name()='CalendarTrigger' or local-name()='TimeTrigger']")
        $triggerNames = @()
        foreach ($node in $triggerNodes) {
            switch ($node.LocalName) {
                'BootTrigger' { $triggerNames += 'AtStartup' }
                'LogonTrigger' { $triggerNames += 'AtLogOn' }
                'SessionStateChangeTrigger' { $triggerNames += 'SessionStateChange' }
                'EventTrigger' { $triggerNames += 'Event' }
                'CalendarTrigger' { $triggerNames += 'Calendar' }
                'TimeTrigger' { $triggerNames += 'Time' }
            }
        }
        $principal = $taskXml.SelectSingleNode("//*[local-name()='Principal']")
        $logonType = if ($current.Principal.LogonType) { [string]$current.Principal.LogonType } elseif ($principal) { [string]$principal.LogonType } else { 'unknown' }
        $userId = if ($principal) { [string]$principal.UserId } else { 'unknown' }
        $settings = $taskXml.SelectSingleNode("//*[local-name()='Settings']")
        $restart = $taskXml.SelectSingleNode("//*[local-name()='RestartOnFailure']")
        Write-Host ('  Triggers: ' + (($triggerNames | Select-Object -Unique) -join ', '))
        Write-Host ('  Principal: ' + $userId + ' | LogonType: ' + $logonType)
        $actionSummary = Get-DvpTaskActionSummary $current
        Write-Host ('  Action: ' + $actionSummary.FirstExecute + ' ' + $actionSummary.FirstArguments)
        Write-Host ('  WorkingDirectory: ' + $actionSummary.FirstWorkingDirectory + ' | Exists: ' + [bool](-not [string]::IsNullOrWhiteSpace($actionSummary.FirstWorkingDirectory) -and (Test-Path -LiteralPath $actionSummary.FirstWorkingDirectory -PathType Container)))
        $taskRoot = Get-DvpTaskRunnerRoot $current
        if ($taskRoot) {
            $runnerPath = $null
            if ($actionSummary.FirstArguments -match '(?i)-File\s+"([^"]+\.ps1)"') { $runnerPath = [Environment]::ExpandEnvironmentVariables($Matches[1]) }
            Write-Host ('  Runner root: ' + $taskRoot + ' | Current package: ' + ($taskRoot.TrimEnd('\') -ieq $root.TrimEnd('\')))
            if ($taskRoot.TrimEnd('\') -ine $root.TrimEnd('\')) { Write-Host ('  [STALE] Task masih menunjuk release lain: ' + $taskRoot) }
            if ($runnerPath -and -not (Test-Path -LiteralPath $runnerPath -PathType Leaf)) { Write-Host ('  [ERROR] Runner file tidak ditemukan: ' + $runnerPath) }
        }
        if ($settings) {
            Write-Host ('  WakeToRun: ' + [string]$settings.WakeToRun + ' | StartWhenAvailable: ' + [string]$settings.StartWhenAvailable + ' | ExecutionTimeLimit: ' + [string]$settings.ExecutionTimeLimit)
        }
        if ($restart) { Write-Host ('  RestartOnFailure: interval=' + [string]$restart.Interval + ' | count=' + [string]$restart.Count) }
        $repetitions = $taskXml.SelectNodes("//*[local-name()='Repetition']")
        foreach ($repetition in $repetitions) {
            Write-Host ('  Repetition: interval=' + [string]$repetition.Interval + ' | duration=' + [string]$repetition.Duration)
        }
    } catch { Write-Host ('  [WARN] XML task tidak dapat dibaca: ' + $_.Exception.Message) }
    try {
        $taskInfo = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction Stop
        $taskInfo | Format-List LastRunTime,LastTaskResult,NextRunTime
        $result = [long]$taskInfo.LastTaskResult
        if ($result -eq 267011) { Write-Host '  [INFO] 0x41303: task belum pernah dijalankan; Ready bukan bukti runtime aktif.' }
        elseif ($result -in @(2147942667,-2147024629)) { Write-Host '  [ERROR] 0x8007010B ERROR_DIRECTORY: WorkingDirectory/action directory tidak valid saat task dijalankan.' }
        elseif ($result -in @(2147943726, -2147023570, 1326)) { Write-Host '  [ERROR] Scheduler logon/principal gagal; HF18 menggunakan InteractiveToken dan tidak menyimpan password.' }
        elseif ($result -ne 0 -and $result -ne 267009) { Write-Host ('  [WARN] Scheduler result 0x{0:X8}; periksa action dan log watchdog.' -f $result) }
    } catch {}
}

Write-Host ('[CURRENT PACKAGE] ' + $root)
if ($env:DVP_PORTABLE_MODE -eq '1') { Write-Host ('[PORTABLE][OK] Semua storage/runtime/model/cache/log/secrets/backups DVP: ' + $env:DVP_HOME) }
Write-Host ('[PERSISTENT DATA] ' + $env:DVP_DATA_DIR)
if (-not $storageReady) { Write-Host '[DEGRADED] Pemeriksaan storage gagal; diagnosis Task Scheduler dan lifecycle tetap dilanjutkan.' }
$activeStatePath = Join-Path $logDir 'startup-state.json'
if (Test-Path -LiteralPath $activeStatePath -PathType Leaf) {
    try {
        $activeState = Get-Content -LiteralPath $activeStatePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($activeState.root -and [string]$activeState.root -ine $root) {
            Write-Host ('[WARN] State terakhir berasal dari release lain: ' + $activeState.root + '. Ini bukan bukti package saat ini berjalan.')
        }
    } catch { Write-Host ('[WARN] startup-state.json tidak dapat dibaca: ' + $_.Exception.Message) }
} else {
    Write-Host '[INFO] startup-state.json belum ada pada log directory ini; belum ada status startup lokal yang tersimpan.'
}
Write-Host '=== PASSWORDLESS USER-SESSION BACKEND + DASHBOARD SCHEDULER ===' 
Show-DvpTaskStatus $backendTaskName 'Backend auto-start after login'
Show-DvpTaskStatus $dashboardTaskName 'Dashboard user session'
if (Get-ScheduledTask -TaskName $wakeTaskName -ErrorAction SilentlyContinue) { Write-Host '[WARN] Legacy Wake-Recovery task masih terdaftar; jalankan menu 9 untuk menghapus task periodik yang dikenal.' } else { Write-Host '[OK] Tidak ada Wake-Recovery task periodik.' }
if ($legacyTask) { Write-Host '[WARN] Task legacy DVP-UAIP-24x7 masih terdaftar; jalankan menu 9 untuk migrasi task yang dikenal.' }
if (-not $task) { Write-Host '[DEGRADED] Backend auto-start setelah login belum terdaftar; gunakan menu 9.' }
$staleTaskRoots = @()
foreach ($candidateTask in @($task,$dashboardTask)) {
    $candidateRoot = Get-DvpTaskRunnerRoot $candidateTask
    if ($candidateRoot -and $candidateRoot.TrimEnd('\') -ine $root.TrimEnd('\')) { $staleTaskRoots += $candidateRoot }
}
if ($staleTaskRoots.Count -gt 0) {
    Write-Host '[SCHEDULER][REPAIR REQUIRED] Satu atau lebih task menunjuk release lama atau folder yang sudah tidak ada.'
    Write-Host '[ACTION] Gunakan menu 9 dari paket aktif untuk memperbarui action/WorkingDirectory dan menghapus wake timer lama. Tidak meminta password dan tidak membuat database.'
}

Write-Host "`n=== WINDOWS POWER / SLEEP / RESUME DIAGNOSTICS ==="
Write-Host '[INFO] /a menunjukkan sleep states yang didukung; /lastwake menunjukkan sumber resume terakhir; /waketimers menunjukkan timer aktif.'
function Show-DvpPowerCfg([string]$ArgumentText) {
    $cmdExe = Join-Path $env:SystemRoot 'System32\cmd.exe'
    try {
        $output = @(& $cmdExe /d /c (('powercfg.exe ' + $ArgumentText + ' 2>&1')) 2>&1)
        $exitCode = $LASTEXITCODE
        if ($output.Count -gt 0) { $output | ForEach-Object { Write-Host ([string]$_) } }
        if ($exitCode -ne 0 -and (($output -join "`n") -match '(?i)administrator privileges|elevated command prompt')) {
            Write-Host '[INFO] Perintah ini memerlukan terminal Administrator; diagnostik lainnya tetap valid.'
        } elseif ($exitCode -ne 0) {
            Write-Host ('[INFO] powercfg exit code: ' + $exitCode)
        }
    } catch { Write-Host ('[INFO] powercfg ' + $ArgumentText + ' tidak dapat dijalankan: ' + $_.Exception.Message) }
}
foreach ($powerArg in @('/a','/lastwake','/waketimers')) {
    Write-Host ("--- powercfg " + $powerArg + " ---")
    Show-DvpPowerCfg $powerArg
}
Write-Host '--- powercfg /devicequery wake_armed ---'
Show-DvpPowerCfg '/devicequery wake_armed'
$isAdmin = $false
try { $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent()); $isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) } catch {}
if ($isAdmin) {
    Write-Host "`n=== WINDOWS POWER REQUESTS (ELEVATED) ==="
    & powercfg.exe /requests 2>&1
} else {
    Write-Host '[INFO] powercfg /requests dilewati karena CMD tidak elevated; pemeriksaan kemampuan sleep/resume tetap ditampilkan.'
}
if (Test-Path -LiteralPath (Join-Path $logDir 'stop.request')) { Write-Host 'STOP aktif. Backend memang ditahan. Setelah storage valid, jalankan START eksplisit untuk menghapus marker secara aman.' }
$recovery = Join-Path $logDir 'last-recovery.json'
if (Test-Path -LiteralPath $recovery) { Write-Host '--- Diagnosis lifecycle ---'; Get-Content -LiteralPath $recovery }

$ownerIdentityPath = Join-Path $logDir 'managed-owner.json'
if (Test-Path -LiteralPath $ownerIdentityPath) {
    try {
        $ownerIdentity = Get-Content -LiteralPath $ownerIdentityPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $ownerProcess = if ($ownerIdentity.pid) { Get-Process -Id ([int]$ownerIdentity.pid) -ErrorAction SilentlyContinue } else { $null }
        Write-Host ("Managed owner PID=" + $ownerIdentity.pid + " active=" + [bool]$ownerProcess + " root=" + $ownerIdentity.root)
        if ($ownerIdentity.root -and [IO.Path]::GetFullPath([string]$ownerIdentity.root).TrimEnd('\') -ine [IO.Path]::GetFullPath($root).TrimEnd('\')) {
            Write-Host ('[WARN] Supervisor aktif berasal dari release lain; root aktif sekarang: ' + $root)
        }
    } catch { Write-Host ('[WARN] managed-owner.json tidak dapat dibaca: ' + $_.Exception.Message) }
}
$dashboardOwnerPath = Join-Path $logDir 'dashboard-owner.json'
if (Test-Path -LiteralPath $dashboardOwnerPath) {
    try {
        $dashboardOwner = Get-Content -LiteralPath $dashboardOwnerPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $dashboardProcess = if ($dashboardOwner.pid) { Get-Process -Id ([int]$dashboardOwner.pid) -ErrorAction SilentlyContinue } else { $null }
        Write-Host ("Dashboard owner PID=" + $dashboardOwner.pid + " active=" + [bool]$dashboardProcess + " role=" + $dashboardOwner.role + " root=" + $dashboardOwner.root)
    } catch { Write-Host ('[WARN] dashboard-owner.json tidak dapat dibaca: ' + $_.Exception.Message) }
}
if (Test-Path -LiteralPath (Join-Path $logDir 'dashboard.stop.request')) { Write-Host 'Dashboard STOP marker aktif; watcher browser tidak akan dijalankan sampai START/install eksplisit.' }

$stateFile = Join-Path $logDir 'startup-state.json'
$modePath = Join-Path $logDir 'supervisor-mode.json'
if (Test-Path -LiteralPath $modePath) {
    try {
        $mode = Get-Content -LiteralPath $modePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($mode.root -eq $root) {
            $backendHealthyNow = $false
            try {
                $probeState = if (Test-Path -LiteralPath $stateFile) {
                    Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
                } else { $null }
                if ($probeState -and $probeState.root -eq $root -and [int]$probeState.port -ge 8000 -and [int]$probeState.port -le 8010) {
                    $liveProbe = Invoke-RestMethod -Uri ('http://127.0.0.1:' + [int]$probeState.port + '/api/live') -TimeoutSec 3 -ErrorAction Stop
                    $backendHealthyNow = ($liveProbe.app -eq 'Drone Video Platform' -and $liveProbe.status -eq 'ok' -and
                        $liveProbe.version -eq $probeState.app_version -and $liveProbe.installation_id -eq $probeState.installation_id -and
                        $liveProbe.recovery_revision -eq $probeState.recovery_revision -and
                        $liveProbe.frontend_source_fingerprint -eq $probeState.frontend_source_fingerprint)
                }
            } catch { $backendHealthyNow = $false }
            Write-Host "`n=== SUPERVISOR MODE ==="
            Write-Host ('Mode: ' + [string]$mode.mode)
            Write-Host ('Task Scheduler registered: ' + [bool]$mode.task_registered)
            Write-Host ('Fallback process launched: ' + [bool]$mode.fallback_started)
            Write-Host ('Backend health verified (live API probe): ' + [bool]$backendHealthyNow)
            if ($mode.warning) { Write-Host ('WARNING: ' + [string]$mode.warning) }
            if (-not $mode.task_registered) {
                Write-Host '[INFO] Auto-start HF18 berjalan setelah user login; proses tidak berjalan sebelum login/logoff.'
            }
        }
    } catch { Write-Host ('[WARN] supervisor-mode.json tidak dapat dibaca: ' + $_.Exception.Message) }
}

if (Test-Path -LiteralPath $stateFile) {
    try {
        $state = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $state | Format-List
        $manualBrowserLatch=Join-Path $logDir 'dashboard.manual-close.marker'
        Write-Host ('Dashboard manual-close latch: ' + (Test-Path -LiteralPath $manualBrowserLatch))
        $browserExitRecords=@(Get-ChildItem -LiteralPath $logDir -Filter 'managed-chrome-exit-*.json' -File -ErrorAction SilentlyContinue | Sort-Object LastWriteTimeUtc -Descending)
        if ($browserExitRecords.Count -gt 0) {
            Write-Host 'Chrome managed-process exit classification (latest):'
            try { Get-Content -LiteralPath $browserExitRecords[0].FullName -Raw -Encoding UTF8 | ConvertFrom-Json | Format-List } catch { Write-Host '[WARN] Exit record tidak dapat dibaca.' }
        }
        $browserRecord=Join-Path $logDir 'browser-request.json'
        if (Test-Path -LiteralPath $browserRecord) {
            try {
                $b=Get-Content -LiteralPath $browserRecord -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($b.installation_id -eq $state.installation_id -and $b.revision -eq $state.recovery_revision) {
                    Write-Host 'Browser launch request (request accepted bukan bukti halaman selesai dirender):'
                    $b | Format-List url,browser_mode,browser_path,browser_pid,request_accepted,error,requested_at
                    if ($b.browser_pid) {
                        $browserProcess=Get-Process -Id ([int]$b.browser_pid) -ErrorAction SilentlyContinue
                        Write-Host ('Chrome process PID '+$b.browser_pid+': '+[bool]$browserProcess)
                    }
                }
            } catch {}
        }
        $fallbackRecord=Join-Path $logDir 'managed-fallback.json'
        if (Test-Path -LiteralPath $fallbackRecord) {
            try {
                $fallback=Get-Content -LiteralPath $fallbackRecord -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($fallback.root -eq $root) {
                    $guardianPid = if ($fallback.guardian_pid) { [int]$fallback.guardian_pid } else { [int]$fallback.pid }
                    $runnerPid = if ($fallback.runner_pid) { [int]$fallback.runner_pid } else { 0 }
                    $guardianProcess=Get-Process -Id $guardianPid -ErrorAction SilentlyContinue
                    $runnerProcess=if ($runnerPid -gt 0) { Get-Process -Id $runnerPid -ErrorAction SilentlyContinue } else { $null }
                    Write-Host ('Hidden recovery guardian PID '+$guardianPid+': '+[bool]$guardianProcess+' | runner PID '+$runnerPid+': '+[bool]$runnerProcess+' | attempt '+$fallback.attempt)
                    if (-not $guardianProcess) {
                        $backendOwnerActive = $false
                        if (Test-Path -LiteralPath $ownerLockPath) {
                            $ownerProbe = $null
                            try {
                                $ownerProbe = [IO.File]::Open($ownerLockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
                            } catch {
                                $backendOwnerActive = $true
                            } finally {
                                if ($null -ne $ownerProbe) { $ownerProbe.Dispose() }
                            }
                        }
                        if ($task -and [string]$task.State -eq 'Running' -and $backendOwnerActive) {
                            Write-Host '[INFO] Guardian fallback tidak aktif karena Task Scheduler backend sedang memegang singleton owner lock.'
                        } else {
                            Write-Host '[INFO] Tidak ada guardian fallback aktif; task auto-start after-login dan restart-on-failure menjadi lapisan pemulihan terjadwal.'
                        }
                    }
                }
            } catch { Write-Host ('[WARN] managed-fallback.json tidak dapat dibaca: '+$_.Exception.Message) }
        }
        if ($state.root -ne $root) { Write-Host ('[WARN] Status ini berasal dari folder lain: '+$state.root) }
        if ($task -and (Get-ScheduledTaskInfo -TaskName 'DVP-UAIP-Backend-24x7').LastTaskResult -eq 267009) { Write-Host 'Task result 267009 (0x41301): task sedang berjalan, bukan error instalasi.' }
        if ($state.port -ge 8000 -and $state.port -le 8010) {
            try {
                $health = Invoke-RestMethod -Uri ('http://127.0.0.1:' + $state.port + '/api/live') -TimeoutSec 5
                if ($health.app -eq 'Drone Video Platform' -and $health.version -eq $state.app_version -and $health.installation_id -eq $state.installation_id -and $health.frontend_source_fingerprint -eq $state.frontend_source_fingerprint -and $health.recovery_revision -eq $state.recovery_revision) {
                    Write-Host ('HTTP status: ' + $health.status + ' | ' + $state.url)
                    try {
                        $storage=Invoke-RestMethod -Uri ($state.url.TrimEnd('/')+'/api/system/storage-integrity') -TimeoutSec 20
                        Write-Host '--- Persistent storage inventory ---'
                        $storage | Select-Object integrity_state,data_root,database_path,database_exists,database_bytes,runtime_blocked | Format-List
                        if ($storage.database_summary) {
                            Write-Host 'Database rows:'
                            $storage.database_summary.counts | Format-List
                            if ($storage.database_summary.project_names_sample) {
                                Write-Host 'Project catalog sample from the ACTIVE database (read-only; newest 60):'
                                $storage.database_summary.project_names_sample | Format-Table id,name,location_name -AutoSize
                            }
                        }
                        if ($storage.data_inventory) { Write-Host 'Data inventory:'; $storage.data_inventory | Format-List }
                        foreach ($candidate in @($storage.alternate_databases)) { Write-Host ('[WARN] Alternate database with records: ' + $candidate.path + ' rows=' + $candidate.meaningful_rows) }
                        foreach ($candidate in @($storage.alternate_data_roots)) { Write-Host ('[WARN] Alternate data root: ' + $candidate.data_root + ' inventory=' + ($candidate.data_inventory | ConvertTo-Json -Compress)) }
                        if ($storage.error) { Write-Host ('[STORAGE][ATTENTION] ' + $storage.error) }
                    } catch { Write-Host ('[WARN] Inventaris database persisten belum terbaca: ' + $_.Exception.Message) }
                    try { $f=Invoke-RestMethod -Uri ($state.url.TrimEnd('/')+'/api/system/frontend-status') -TimeoutSec 10; Write-Host ('Frontend ready: '+$f.ready); if ($f.repair) { $f.repair | Format-List } } catch { Write-Host ('[WARN] Status frontend belum terbaca: ' + $_.Exception.Message) }
                    try {
                        $ops=Invoke-RestMethod -Uri ($state.url.TrimEnd('/')+'/api/system/operations-health') -TimeoutSec 20
                        Write-Host '--- Power guard backend ---'
                        $ops.power | Format-List enabled,active,reason,last_success_at,last_error,display_required,lock_screen_allowed
                        Write-Host '--- Persistent storage integrity ---'
                        $ops.storage | Format-List integrity_state,runtime_blocked,data_root,database_path,database_exists,database_bytes,integrity_marker_exists,windows_anchor_exists
                        Write-Host '--- Media reconciliation (non-destructive) ---'
                        $ops.media_reconciliation | Format-List state,started_at,finished_at,processed,mirrored,missing_preserved,error
                        try {
                            $pc=Invoke-RestMethod -Uri ($state.url.TrimEnd('/')+'/api/system/process-control') -TimeoutSec 5
                            Write-Host '--- Global process control ---'
                            $pc | Format-List state,action,updated_at,stop_marker_present,control_plane_remains_active
                        } catch { Write-Host '[WARN] Status process-control belum terbaca.' }
                    } catch { Write-Host ('[WARN] Status power/storage backend belum terbaca: ' + $_.Exception.Message) }
                } else { Write-Host ('HTTP menjawab, tetapi identitas tidak cocok. Version='+$health.version+'; expected='+$state.app_version+'; frontend fingerprint='+$health.frontend_source_fingerprint) }
            } catch { Write-Host ('HTTP belum tersedia: ' + $_.Exception.Message) }
        }
        if ($state.log -and (Test-Path -LiteralPath $state.log)) {
            Write-Host '--- Log startup terakhir (40 baris) ---'
            Get-Content -LiteralPath $state.log -Encoding UTF8 -Tail 40
        }
    } catch { Write-Host ('Status tidak dapat dibaca: ' + $_.Exception.Message) }
}
$boot = Join-Path $logDir 'launcher-bootstrap.log'
if (Test-Path -LiteralPath $boot) {
    Write-Host '--- Bootstrap terakhir (20 baris) ---'
    Get-Content -LiteralPath $boot -Encoding UTF8 -Tail 20
}

Write-Host "`n=== BACKEND EXIT DIAGNOSTICS ==="
foreach ($diagName in @('backend-runner-exit.json','backend-last-exit.json')) {
    $diagPath = Join-Path $env:DVP_LOG_DIR $diagName
    if (Test-Path -LiteralPath $diagPath) {
        Write-Host ("--- " + $diagName + " ---")
        try {
            $diag = Get-Content -LiteralPath $diagPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $diag | Format-List timestamp,pid,port,exit_code,signal,signal_number,interpretation,origin,stop_marker_present,exception,diagnostic_note
        } catch { Write-Host ("[WARN] Diagnostik tidak dapat dibaca: " + $_.Exception.Message) }
    }
}
Write-Host "`n=== STARTUP RUNNER DIAGNOSTICS ==="
foreach ($diagnosticName in @('managed-owner.json','dashboard-owner.json','backend-unattended-task.log','frontend-dependency-diagnostic.json','frontend-repair-cli.stdout.log','frontend-repair-cli.stderr.log','dashboard-login.log','launcher-direct-start.log','launcher-bootstrap.log','managed-runner.stdout.log','managed-runner.stderr.log','direct-supervisor.stdout.log','direct-supervisor.stderr.log','python-winget.stdout.log','python-winget.stderr.log','last-startup-runner-failure.json','startup-fatal-error.log')) {
    $diagnosticPath = Join-Path $logDir $diagnosticName
    if (Test-Path -LiteralPath $diagnosticPath -PathType Leaf) {
        Write-Host ('--- ' + $diagnosticName + ' ---')
        Get-Content -LiteralPath $diagnosticPath -Encoding UTF8 -Tail 35 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_ }
    }
}
$latestHostLog = Get-ChildItem -LiteralPath $logDir -Filter 'managed-startup-host-*.log' -File -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($latestHostLog) {
    Write-Host ('--- Python runner log: ' + $latestHostLog.FullName + ' ---')
    Get-Content -LiteralPath $latestHostLog.FullName -Encoding UTF8 -Tail 60 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_ }
}

Write-Host ('Folder log: ' + $logDir)
if (Test-Path -LiteralPath (Join-Path $logDir 'stop.request')) {
    $verified = Join-Path $logDir 'stop-verified.json'
    if (Test-Path -LiteralPath $verified) { Write-Host '--- Pemeriksaan STOP terakhir (historis) ---'; Get-Content -LiteralPath $verified }
    Write-Host 'Gunakan start.bat /stop untuk memeriksa ulang lock dan melepas task. start.bat adalah satu-satunya pengendali lifecycle.'
}
