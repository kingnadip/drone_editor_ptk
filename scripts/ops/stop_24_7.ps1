[CmdletBinding()]
param([switch]$Detach, [ValidateRange(15,900)][int]$TimeoutSeconds=180)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment -ReadOnly
. (Join-Path $PSScriptRoot 'task_action_helpers.ps1')
$logDir = $env:DVP_LOG_DIR
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$backendTaskName = 'DVP-UAIP-Backend-24x7'
$dashboardTaskName = 'DVP-UAIP-Dashboard-AtLogOn'
$legacyTaskName = 'DVP-UAIP-24x7'
$wakeTaskName = 'DVP-UAIP-Wake-Recovery'
$backendLockPath = Join-Path $env:DVP_DATA_DIR '.backend-instance.lock'
$controlPath = Join-Path $logDir 'lifecycle-control.lock'
$runtimeRoot = Join-Path $env:DVP_HOME 'runtime'
$frontendLockPath = Join-Path $root 'frontend\.dvp-frontend-repair.lock'
$venvLockPath = Join-Path $runtimeRoot '.dvp-backend-venv-repair.lock'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null

function Write-DvpStopLog([string]$Message) {
    $line = '[{0}] {1}' -f [DateTimeOffset]::Now.ToString('o'), $Message
    Write-Host $line
    try { [IO.File]::AppendAllText((Join-Path $logDir 'stop.log'), $line + [Environment]::NewLine, [Text.UTF8Encoding]::new($false)) } catch {}
}
function Test-DvpLockReleased([string]$Path, [bool]$Exclusive=$false) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $true }
    $stream = $null
    try {
        if ($Exclusive) { $stream = [IO.File]::Open($Path, 'Open', 'ReadWrite', 'None') }
        else { $stream = [IO.File]::Open($Path, 'Open', 'ReadWrite', 'ReadWrite'); $stream.Lock(0,1); $stream.Unlock(0,1) }
        return $true
    } catch { return $false }
    finally { if ($null -ne $stream) { $stream.Dispose() } }
}
function Test-DvpOwnedTask([string]$TaskName, [string[]]$AllowedScripts) {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task) { return @{ Task=$null; Owned=$false; Reason='missing' } }
    $summary = Get-DvpTaskActionSummary $task
    if ($summary.Count -ne 1 -or -not $summary.FirstArguments) { return @{ Task=$task; Owned=$false; Reason='action_unreadable' } }
    foreach ($scriptName in $AllowedScripts) {
        if ($summary.FirstArguments -match ('(?i)\\' + [regex]::Escape($scriptName) + '"?')) {
            return @{ Task=$task; Owned=$true; Reason='matched' }
        }
    }
    return @{ Task=$task; Owned=$false; Reason='action_not_owned' }
}
function Stop-DvpOwnedTask([string]$TaskName, [string[]]$AllowedScripts,
                           [System.Collections.ArrayList]$Disabled, [System.Collections.ArrayList]$Warnings) {
    $check = Test-DvpOwnedTask $TaskName $AllowedScripts
    if (-not $check.Task) { return }
    if (-not $check.Owned) { [void]$Warnings.Add("Task $TaskName tidak cocok dengan runner DVP; tidak diubah."); return }
    try {
        if ([string]$check.Task.State -eq 'Running') {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop
            Write-DvpStopLog ("Scheduled task dihentikan: " + $TaskName)
        }
    } catch { [void]$Warnings.Add(($TaskName + ' stop: ' + $_.Exception.Message)) }
    try {
        if ([string]$check.Task.State -ne 'Disabled') { Disable-ScheduledTask -TaskName $TaskName -ErrorAction Stop | Out-Null }
        [void]$Disabled.Add($TaskName)
    } catch { [void]$Warnings.Add(($TaskName + ' disable: ' + $_.Exception.Message)) }
}
function Write-DvpStopMarker([string]$Source) {
    $path = Join-Path $logDir 'stop.request'
    $marker = [IO.File]::Open($path, 'Create', 'Write', 'Read')
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes('USER_STOP ' + [DateTime]::UtcNow.ToString('o') + ' source=' + $Source)
        $marker.Write($bytes,0,$bytes.Length); $marker.Flush($true)
    } finally { $marker.Dispose() }
}
function Write-DvpDashboardStopMarker([string]$Source) {
    [IO.File]::WriteAllText((Join-Path $logDir 'dashboard.stop.request'),
        'USER_STOP ' + [DateTime]::UtcNow.ToString('o') + ' source=' + $Source,
        [Text.UTF8Encoding]::new($false))
}
function Write-DvpStopMarkerAt([string]$TargetLogDir, [string]$Source) {
    if (-not (Test-Path -LiteralPath $TargetLogDir -PathType Container)) { return }
    foreach ($name in @('stop.request','dashboard.stop.request')) {
        $path = Join-Path $TargetLogDir $name
        [IO.File]::WriteAllText($path, 'USER_STOP ' + [DateTime]::UtcNow.ToString('o') + ' source=' + $Source,
            [Text.UTF8Encoding]::new($false))
    }
}
function Get-DvpProcessInventory {
    try { return @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop) } catch {
        try { return @(Get-WmiObject -Class Win32_Process -ErrorAction Stop) } catch {
            Write-DvpStopLog ('[WARN] Inventaris proses CIM/WMI tidak tersedia: ' + $_.Exception.Message)
            return $null
        }
    }
}
function Test-DvpProcessSnapshot([object]$Original) {
    if (-not $Original) { return $false }
    $id = [int]$Original.ProcessId
    if ($id -le 0) { return $false }
    $live = $null
    try { $live = Get-CimInstance -ClassName Win32_Process -Filter ("ProcessId=" + $id) -ErrorAction Stop }
    catch { try { $live = Get-WmiObject -Class Win32_Process -Filter ("ProcessId=" + $id) -ErrorAction Stop } catch { return $false } }
    if (-not $live) { return $false }
    if ([int]$live.ProcessId -ne $id -or [int]$live.ParentProcessId -ne [int]$Original.ParentProcessId) { return $false }
    if ([string]$live.CommandLine -ne [string]$Original.CommandLine) { return $false }
    if ([string]$Original.ExecutablePath -and [string]$live.ExecutablePath -ine [string]$Original.ExecutablePath) { return $false }
    if ([string]$Original.CreationDate -and [string]$live.CreationDate -ne [string]$Original.CreationDate) { return $false }
    return $true
}
function Test-DvpProcessCommand([object]$Process, [string]$ExpectedRoot, [string]$ExpectedRunner) {
    if (-not $Process) { return $false }
    $line = [string]$Process.CommandLine
    if (-not $line) { return $false }
    if ($ExpectedRoot -and $line.IndexOf($ExpectedRoot.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase) -lt 0) { return $false }
    if ($ExpectedRunner -and $line.IndexOf($ExpectedRunner, [StringComparison]::OrdinalIgnoreCase) -lt 0) { return $false }
    return $true
}
function Get-DvpOwnerRoots {
    $candidateRoots = [System.Collections.ArrayList]::new()
    [void]$candidateRoots.Add($root)
    foreach ($name in @('managed-owner.json','dashboard-owner.json','startup-state.json','managed-fallback.json')) {
        $path = Join-Path $logDir $name
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            try {
                $identity = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($identity.root -and [IO.Path]::IsPathRooted([string]$identity.root)) {
                    [void]$candidateRoots.Add([IO.Path]::GetFullPath([string]$identity.root))
                }
            } catch {}
        }
    }
    # Task Scheduler can retain a runner path from a deleted previous release.
    # Use only the known DVP task names and known runner filenames as additional
    # roots, so a still-live process from that old path can be safely identified.
    $taskSpecs = @(
        @{ Name=$backendTaskName; Scripts=@('run_backend_managed.ps1') },
        @{ Name=$dashboardTaskName; Scripts=@('run_managed.ps1') },
        @{ Name=$legacyTaskName; Scripts=@('run_managed.ps1','run_backend_managed.ps1') }
    )
    foreach ($spec in $taskSpecs) {
        $task = Get-ScheduledTask -TaskName $spec.Name -ErrorAction SilentlyContinue
        if (-not $task) { continue }
        $summary = Get-DvpTaskActionSummary $task
        if ($summary.Count -ne 1 -or -not $summary.FirstArguments) { continue }
        $match = [regex]::Match([string]$summary.FirstArguments, '(?i)([A-Z]:\\[^\"]*\\scripts\\ops\\(?:run_managed|run_backend_managed)\.ps1)')
        if (-not $match.Success) { continue }
        $runnerPath = [IO.Path]::GetFullPath($match.Groups[1].Value)
        if ([IO.Path]::GetFileName($runnerPath) -notin $spec.Scripts) { continue }
        $taskRoot = [IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($runnerPath)))
        if ($taskRoot -and [IO.Path]::IsPathRooted($taskRoot)) { [void]$candidateRoots.Add([IO.Path]::GetFullPath($taskRoot)) }
    }
    # If a stale task entry was deleted but its runner process remains, derive
    # the root only from a known DVP runner path in the live process command line.
    $processes = Get-DvpProcessInventory
    if ($null -ne $processes) {
        foreach ($proc in $processes) {
            $line = [string]$proc.CommandLine
            if (-not $line) { continue }
            $match = [regex]::Match($line, '(?i)([A-Z]:\\.*?DroneVideoPlatform_Rev[^\"\\]+)\\scripts\\ops\\(?:run_managed|run_backend_managed|start_managed_hidden|launch_application)\.ps1')
            if ($match.Success) {
                try { [void]$candidateRoots.Add([IO.Path]::GetFullPath($match.Groups[1].Value)) } catch {}
            }
        }
    }
    return @($candidateRoots | Select-Object -Unique)
}
function Get-DvpOwnedProcessSet([object[]]$Processes, [string[]]$CandidateRoots) {
    if ($null -eq $Processes) { return $null }
    $byId = @{}
    foreach ($proc in $Processes) { try { $byId[[int]$proc.ProcessId] = $proc } catch {} }
    $seedIds = @{}
    $addVerified = {
        param([int]$ProcessId,[string]$ExpectedRoot,[string]$ExpectedRunner)
        if ($ProcessId -le 0 -or -not $ExpectedRoot -or -not $ExpectedRunner) { return }
        if (-not $byId.ContainsKey($ProcessId)) { return }
        $candidate = $byId[$ProcessId]
        if (Test-DvpProcessCommand $candidate $ExpectedRoot $ExpectedRunner) { $seedIds[$ProcessId] = $true }
    }

    $metadataDirs = [System.Collections.ArrayList]::new()
    [void]$metadataDirs.Add($logDir)
    foreach ($candidateRoot in $CandidateRoots) {
        if ($candidateRoot -and $candidateRoot.TrimEnd('\') -ine $root.TrimEnd('\')) {
            [void]$metadataDirs.Add((Join-Path (Join-Path $candidateRoot '.dvp') 'logs'))
        }
    }
    # Validate owner metadata from the active package and any previous release
    # roots discovered from DVP-owned Scheduled Task actions.
    foreach ($metadataDir in ($metadataDirs | Select-Object -Unique)) {
        foreach ($metaName in @('managed-owner.json','dashboard-owner.json')) {
            $metaPath = Join-Path $metadataDir $metaName
            if (Test-Path -LiteralPath $metaPath -PathType Leaf) {
                try {
                    $m = Get-Content -LiteralPath $metaPath -Raw -Encoding UTF8 | ConvertFrom-Json
                    $mRoot = [IO.Path]::GetFullPath([string]$m.root)
                    $runnerName = [IO.Path]::GetFileName([string]$m.runner)
                    if ($runnerName -in @('run_managed.ps1','run_backend_managed.ps1')) {
                        $expected = Join-Path $mRoot ('scripts\ops\' + $runnerName)
                        if ([string]$m.runner -and [IO.Path]::GetFullPath([string]$m.runner) -ieq [IO.Path]::GetFullPath($expected)) {
                            & $addVerified ([int]$m.pid) $mRoot $expected
                        }
                    }
                } catch {}
            }
        }
        $statePath = Join-Path $metadataDir 'startup-state.json'
        if (Test-Path -LiteralPath $statePath -PathType Leaf) {
            try {
                $state = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
                $stateRoot = [IO.Path]::GetFullPath([string]$state.root)
                if ($stateRoot) {
                    $stateProc = $null
                    try { $stateProc = $byId[[int]$state.supervisor_pid] } catch {}
                    if ($stateProc -and (Test-DvpProcessCommand $stateProc $stateRoot 'startup.py')) {
                        $seedIds[[int]$state.supervisor_pid] = $true
                    }
                    # The API worker may outlive the Python startup supervisor.
                    # Trust its PID only when both the recorded venv executable
                    # and the live Win32 process image match this package's venv.
                    $backendProc = $null
                    try { $backendProc = $byId[[int]$state.backend_pid] } catch {}
                    $expectedPython = [string]$state.python_executable
                    if ($backendProc -and $expectedPython -and [IO.Path]::IsPathRooted($expectedPython)) {
                        $expectedPython = [IO.Path]::GetFullPath($expectedPython)
                        $packagePython = [IO.Path]::GetFullPath((Join-Path $stateRoot '.dvp\runtime\backend-venv\Scripts\python.exe'))
                        $imagePath = [string]$backendProc.ExecutablePath
                        $commandLine = [string]$backendProc.CommandLine
                        if ($expectedPython -ieq $packagePython -and $imagePath -and [IO.Path]::GetFullPath($imagePath) -ieq $expectedPython -and $commandLine -match '(?i)(uvicorn|app\.main|adt\.main)') {
                            $seedIds[[int]$state.backend_pid] = $true
                        }
                    }
                }
            } catch {}
        }
        $fallbackPath = Join-Path $metadataDir 'managed-fallback.json'
        if (Test-Path -LiteralPath $fallbackPath -PathType Leaf) {
            try {
                $fallback = Get-Content -LiteralPath $fallbackPath -Raw -Encoding UTF8 | ConvertFrom-Json
                $fRoot = [IO.Path]::GetFullPath([string]$fallback.root)
                if ($fRoot) {
                    $guardian = Join-Path $fRoot 'scripts\ops\start_managed_hidden.ps1'
                    $runner = Join-Path $fRoot 'scripts\ops\run_managed.ps1'
                    & $addVerified ([int]$fallback.guardian_pid) $fRoot $guardian
                    & $addVerified ([int]$fallback.runner_pid) $fRoot $runner
                }
            } catch {}
        }
    }

    # Catch DVP runner processes even when owner JSON was left stale, but only
    # when the command line names a known runner and an exact recorded package root.
    foreach ($proc in $Processes) {
        $line = [string]$proc.CommandLine
        if (-not $line) { continue }
        foreach ($candidateRoot in $CandidateRoots) {
            if ($line.IndexOf($candidateRoot.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase) -lt 0) { continue }
            if ($line -match '(?i)\\(run_managed|run_backend_managed|managed_startup_host|start_managed_hidden|launch_application|request_start)\.ps1' -or
                ($line -match '(?i)\\startup\.py' -and $line.IndexOf($candidateRoot,[StringComparison]::OrdinalIgnoreCase) -ge 0) -or
                $line -match '(?i)\\run_backend\.py') {
                $seedIds[[int]$proc.ProcessId] = $true
                break
            }
        }
    }

    # Never terminate this STOP PowerShell or any of its ancestors.
    $protectedIds = @{$PID=$true}
    $parentId = $PID
    for ($i=0; $i -lt 16; $i++) {
        if (-not $byId.ContainsKey($parentId)) { break }
        $parentId = [int]$byId[$parentId].ParentProcessId
        if ($parentId -le 0 -or $protectedIds.ContainsKey($parentId)) { break }
        $protectedIds[$parentId] = $true
    }
    foreach ($protected in @($protectedIds.Keys)) { if ($seedIds.ContainsKey([int]$protected)) { $seedIds.Remove([int]$protected) } }

    # Close the complete descendant tree so ffmpeg/npm/python children are also owned.
    $ownedIds = @{}
    foreach ($id in $seedIds.Keys) { $ownedIds[[int]$id] = $true }
    $changed = $true
    while ($changed) {
        $changed = $false
        foreach ($proc in $Processes) {
            $id = [int]$proc.ProcessId
            $parent = [int]$proc.ParentProcessId
            if ($id -gt 0 -and -not $ownedIds.ContainsKey($id) -and -not $protectedIds.ContainsKey($id) -and $ownedIds.ContainsKey($parent)) {
                $ownedIds[$id] = $true; $changed = $true
            }
        }
    }
    $owned = @()
    foreach ($id in $ownedIds.Keys) { if ($byId.ContainsKey([int]$id)) { $owned += $byId[[int]$id] } }
    return $owned
}
function Get-DvpRuntimeLockRecords([string[]]$CandidateRoots) {
    $records = [System.Collections.ArrayList]::new()
    foreach ($record in @(
        @{ Path=(Join-Path $logDir 'managed-owner.lock'); Exclusive=$true },
        @{ Path=(Join-Path $logDir 'dashboard-owner.lock'); Exclusive=$true },
        @{ Path=(Join-Path $logDir 'managed-fallback-guard.lock'); Exclusive=$true },
        @{ Path=(Join-Path $logDir 'supervisor.lock'); Exclusive=$false },
        @{ Path=(Join-Path $logDir 'browser-request.lock'); Exclusive=$true },
        @{ Path=(Join-Path $logDir 'uaip-standalone-provisioning.lock'); Exclusive=$false },
        @{ Path=(Join-Path $logDir 'uaip-provisioning-cli.lock'); Exclusive=$false },
        @{ Path=$backendLockPath; Exclusive=$false },
        @{ Path=$frontendLockPath; Exclusive=$false },
        @{ Path=$venvLockPath; Exclusive=$false }
    )) { [void]$records.Add($record) }
    foreach ($candidateRoot in $CandidateRoots) {
        if (-not $candidateRoot -or $candidateRoot.TrimEnd('\') -ieq $root.TrimEnd('\')) { continue }
        $oldHome = Join-Path $candidateRoot '.dvp'
        $oldLogs = Join-Path $oldHome 'logs'
        $oldRuntime = Join-Path $oldHome 'runtime'
        $oldData = Join-Path $oldHome 'data'
        foreach ($record in @(
            @{ Path=(Join-Path $oldLogs 'managed-owner.lock'); Exclusive=$true },
            @{ Path=(Join-Path $oldLogs 'dashboard-owner.lock'); Exclusive=$true },
            @{ Path=(Join-Path $oldLogs 'managed-fallback-guard.lock'); Exclusive=$true },
            @{ Path=(Join-Path $oldLogs 'supervisor.lock'); Exclusive=$false },
            @{ Path=(Join-Path $oldLogs 'browser-request.lock'); Exclusive=$true },
            @{ Path=(Join-Path $oldLogs 'uaip-standalone-provisioning.lock'); Exclusive=$false },
            @{ Path=(Join-Path $oldLogs 'uaip-provisioning-cli.lock'); Exclusive=$false },
            @{ Path=(Join-Path $oldLogs 'lifecycle-control.lock'); Exclusive=$true },
            @{ Path=(Join-Path $oldData '.backend-instance.lock'); Exclusive=$false },
            @{ Path=(Join-Path $candidateRoot 'frontend\.dvp-frontend-repair.lock'); Exclusive=$false },
            @{ Path=(Join-Path $oldRuntime '.dvp-backend-venv-repair.lock'); Exclusive=$false }
        )) { [void]$records.Add($record) }
    }
    $seen = @{}
    $unique = [System.Collections.ArrayList]::new()
    foreach ($record in $records) {
        $key = [IO.Path]::GetFullPath([string]$record.Path).ToLowerInvariant()
        if (-not $seen.ContainsKey($key)) { $seen[$key]=$true; [void]$unique.Add($record) }
    }
    return @($unique.ToArray())
}
function Get-DvpLockedRuntimeFiles([object[]]$Records) {
    $locked = @()
    foreach ($record in $Records) {
        if (Test-Path -LiteralPath $record.Path -PathType Leaf) {
            if (-not (Test-DvpLockReleased $record.Path ([bool]$record.Exclusive))) { $locked += [string]$record.Path }
        }
    }
    return $locked
}
function Remove-DvpUnlockedRuntimeFiles([object[]]$Records, [System.Collections.ArrayList]$Removed, [System.Collections.ArrayList]$Warnings) {
    foreach ($record in $Records) {
        $path = [string]$record.Path
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
        if (-not (Test-DvpLockReleased $path ([bool]$record.Exclusive))) {
            [void]$Warnings.Add('Lock masih aktif; file dipertahankan: ' + $path)
            continue
        }
        try { Remove-Item -LiteralPath $path -Force -ErrorAction Stop; [void]$Removed.Add($path) }
        catch { [void]$Warnings.Add('Tidak dapat menghapus lock yang sudah bebas: ' + $path + ' (' + $_.Exception.Message + ')') }
    }
}
function Remove-DvpStaleFrontendStages([string[]]$CandidateRoots, [System.Collections.ArrayList]$Removed, [System.Collections.ArrayList]$Warnings) {
    $stageRoots = [System.Collections.ArrayList]::new()
    [void]$stageRoots.Add((Join-Path $runtimeRoot 'frontend-deps-staging'))
    foreach ($candidateRoot in $CandidateRoots) {
        if (-not $candidateRoot -or $candidateRoot.TrimEnd('\') -ieq $root.TrimEnd('\')) { continue }
        [void]$stageRoots.Add((Join-Path (Join-Path (Join-Path $candidateRoot '.dvp') 'runtime') 'frontend-deps-staging'))
    }
    foreach ($stageRoot in ($stageRoots | Select-Object -Unique)) {
        if (-not (Test-Path -LiteralPath $stageRoot -PathType Container)) { continue }
        try {
            $item = Get-Item -LiteralPath $stageRoot -Force
            if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                [void]$Warnings.Add('Staging path adalah reparse point; tidak dihapus: ' + $stageRoot)
                continue
            }
            Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction Stop
            [void]$Removed.Add($stageRoot)
        } catch { [void]$Warnings.Add('Staging frontend lama tidak dapat dibersihkan: ' + $stageRoot + ' (' + $_.Exception.Message + ')') }
    }
}

# STOP marker is durable before task/process inspection. It suppresses watchdog,
# guardian and Task Scheduler recovery even if this script is interrupted.
try { Write-DvpStopMarker 'manual_stop'; Write-DvpDashboardStopMarker 'manual_stop' }
catch { Write-Host ('[ERROR] Stop marker tidak dapat ditulis: ' + $_.Exception.Message); exit 1 }
$candidateRoots = Get-DvpOwnerRoots
foreach ($candidateRoot in $candidateRoots) {
    if (-not $candidateRoot -or $candidateRoot.TrimEnd('\') -ieq $root.TrimEnd('\')) { continue }
    $oldLogDir = Join-Path (Join-Path $candidateRoot '.dvp') 'logs'
    try { Write-DvpStopMarkerAt $oldLogDir 'handover_stop_from_current_release' }
    catch { Write-DvpStopLog ('[WARN] Stop marker old root gagal ditulis ' + $oldLogDir + ': ' + $_.Exception.Message) }
}
Write-DvpStopLog ('STOP request diterima untuk root=' + $root + '; candidate roots=' + (@($candidateRoots) -join '; '))

$disabled = [System.Collections.ArrayList]::new()
$warnings = [System.Collections.ArrayList]::new()
$removedLocks = [System.Collections.ArrayList]::new()
$removedStages = [System.Collections.ArrayList]::new()
$killedPids = [System.Collections.ArrayList]::new()
$records = @()
$control = $null
$controlDeadline = [DateTime]::UtcNow.AddSeconds(20)
do {
    try { $control = [IO.File]::Open($controlPath, 'OpenOrCreate', 'ReadWrite', 'None'); break }
    catch [IO.IOException] { Start-Sleep -Milliseconds 500 }
} while ([DateTime]::UtcNow -lt $controlDeadline)
if ($null -eq $control) { [void]$warnings.Add('lifecycle-control.lock masih dipegang proses lain; STOP marker tetap aktif dan penghentian DVP dilanjutkan secara dominan.') }

try {
    Stop-DvpOwnedTask $backendTaskName @('run_backend_managed.ps1') $disabled $warnings
    Stop-DvpOwnedTask $dashboardTaskName @('run_managed.ps1','dashboard_login.ps1') $disabled $warnings
    Stop-DvpOwnedTask $legacyTaskName @('run_managed.ps1','run_backend_managed.ps1') $disabled $warnings
    Stop-DvpOwnedTask $wakeTaskName @('wake_recovery.ps1') $disabled $warnings

    $legacyAutomation = Get-ScheduledTask -TaskName 'Drone Video Platform Automation' -ErrorAction SilentlyContinue
    if ($legacyAutomation) {
        $summary = Get-DvpTaskActionSummary $legacyAutomation
        $combined = (($summary.FirstExecute + ' ' + $summary.FirstArguments).Replace('/','\').Trim('"')).ToLowerInvariant()
        if ($summary.Count -eq 1 -and $combined.Contains('cmd.exe') -and $combined -match '\\automation\\run_backend_silent\.bat') {
            try {
                if ([string]$legacyAutomation.State -eq 'Running') { Stop-ScheduledTask -TaskName 'Drone Video Platform Automation' -ErrorAction Stop }
                Disable-ScheduledTask -TaskName 'Drone Video Platform Automation' -ErrorAction Stop | Out-Null
                [void]$disabled.Add('Drone Video Platform Automation')
            } catch { [void]$warnings.Add(('Legacy automation: ' + $_.Exception.Message)) }
        } else { [void]$warnings.Add('Task legacy automation tidak cocok; tidak diubah.') }
    }

    if ($Detach) {
        $record = @{ state='stop_requested'; reason='user_detach'; requested_at=[DateTime]::UtcNow.ToString('o'); disabled_tasks=@($disabled); warnings=@($warnings) }
        [IO.File]::WriteAllText((Join-Path $logDir 'stop-ui-status.json'), ($record | ConvertTo-Json -Depth 5 -Compress), [Text.UTF8Encoding]::new($false))
        Write-DvpStopLog '[OK] STOP marker disimpan dan task DVP dinonaktifkan; proses dibiarkan menutup secara kooperatif (Detach).'
        exit 0
    }

    try { & (Join-Path $PSScriptRoot 'retire_legacy_automation.ps1') -ExpectedRoot $root }
    catch { [void]$warnings.Add('Legacy cleanup: ' + $_.Exception.Message) }
    [IO.File]::WriteAllText((Join-Path $logDir 'legacy-automation-stop.request'), 'USER_STOP ' + [DateTime]::UtcNow.ToString('o'))
    $verified = Join-Path $logDir 'stop-verified.json'
    if (Test-Path -LiteralPath $verified) { Remove-Item -LiteralPath $verified -Force }

    $records = Get-DvpRuntimeLockRecords $candidateRoots
    $graceSeconds = [Math]::Min(60, [Math]::Max(15, [int]($TimeoutSeconds / 3)))
    $graceDeadline = [DateTime]::UtcNow.AddSeconds($graceSeconds)
    Write-DvpStopLog ("Menunggu graceful shutdown " + $graceSeconds + ' detik; proses DVP dan antrean diberi kesempatan menyelesaikan checkpoint/menutup SQLite.')
    do {
        $inventory = Get-DvpProcessInventory
        if ($null -eq $inventory) { break }
        $owned = Get-DvpOwnedProcessSet $inventory $candidateRoots
        $locked = Get-DvpLockedRuntimeFiles $records
        $runningTasks = @()
        foreach ($name in @($backendTaskName,$dashboardTaskName,$legacyTaskName,$wakeTaskName)) {
            $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
            if ($task -and [string]$task.State -eq 'Running') { $runningTasks += $name }
        }
        if ($owned.Count -eq 0 -and $locked.Count -eq 0 -and $runningTasks.Count -eq 0) { break }
        Start-Sleep -Seconds 2
    } while ([DateTime]::UtcNow -lt $graceDeadline)

    # Force escalation is deliberately DVP-scoped: only a process whose command
    # line proves a known DVP runner/root, plus its descendants, is terminated.
    $inventory = Get-DvpProcessInventory
    if ($null -eq $inventory) {
        [void]$warnings.Add('CIM/WMI tidak dapat menginventaris proses; force-kill dibatalkan demi mencegah proses aplikasi lain ikut dihentikan.')
    } else {
        $owned = Get-DvpOwnedProcessSet $inventory $candidateRoots
        if ($owned.Count -gt 0) {
            $ownedIds = @{}
            foreach ($proc in $owned) { $ownedIds[[int]$proc.ProcessId] = $true }
            $topLevel = @($owned | Where-Object { -not $ownedIds.ContainsKey([int]$_.ParentProcessId) })
            foreach ($proc in $topLevel) {
                $id = [int]$proc.ProcessId
                if ($id -le 0 -or $id -eq $PID) { continue }
                try {
                    if (-not (Test-DvpProcessSnapshot $proc)) {
                        [void]$warnings.Add(('PID ' + $id + ' berubah/keluar sejak inventaris; force-stop dilewati untuk mencegah PID-reuse kill.'))
                        continue
                    }
                    $taskkill = Join-Path $env:SystemRoot 'System32\taskkill.exe'
                    if (Test-Path -LiteralPath $taskkill -PathType Leaf) {
                        $output = & $taskkill /PID $id /T /F 2>&1 | Out-String
                        Write-DvpStopLog ("[FORCE] taskkill /T /F PID=$id name=$($proc.Name): " + $output.Trim())
                        [void]$killedPids.Add($id)
                    } else {
                        Stop-Process -Id $id -Force -ErrorAction Stop
                        [void]$killedPids.Add($id)
                    }
                } catch { [void]$warnings.Add(('Force-stop PID ' + $id + ': ' + $_.Exception.Message)) }
            }
            Start-Sleep -Seconds 3
            # taskkill may not see detached children on all Windows builds; stop
            # only the remaining PIDs already proven to be descendants of DVP.
            $inventory = Get-DvpProcessInventory
            if ($null -ne $inventory) {
                $remaining = Get-DvpOwnedProcessSet $inventory $candidateRoots
                foreach ($proc in ($remaining | Sort-Object @{Expression='ParentProcessId';Descending=$true})) {
                    $id = [int]$proc.ProcessId
                    if ($id -le 0 -or $id -eq $PID) { continue }
                    try {
                        if (-not (Test-DvpProcessSnapshot $proc)) {
                            [void]$warnings.Add(('Descendant PID ' + $id + ' berubah/keluar sejak inventaris; dilewati untuk mencegah PID-reuse kill.'))
                            continue
                        }
                        Stop-Process -Id $id -Force -ErrorAction Stop
                        [void]$killedPids.Add($id)
                    } catch { [void]$warnings.Add(('Force-stop descendant PID ' + $id + ': ' + $_.Exception.Message)) }
                }
            }
        }
    }

    $deadline = [DateTime]::UtcNow.AddSeconds([Math]::Max(10, $TimeoutSeconds - $graceSeconds))
    $owned = @(); $locked = @(); $runningTasks = @(); $inventoryFailed = $false
    do {
        $inventory = Get-DvpProcessInventory
        if ($null -eq $inventory) { $inventoryFailed = $true; break }
        $owned = Get-DvpOwnedProcessSet $inventory $candidateRoots
        $locked = Get-DvpLockedRuntimeFiles $records
        $runningTasks = @()
        foreach ($name in @($backendTaskName,$dashboardTaskName,$legacyTaskName,$wakeTaskName)) {
            $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
            if ($task -and [string]$task.State -eq 'Running') { $runningTasks += $name }
        }
        if ($owned.Count -eq 0 -and $locked.Count -eq 0 -and $runningTasks.Count -eq 0) { break }
        Start-Sleep -Seconds 2
    } while ([DateTime]::UtcNow -lt $deadline)

    if ($inventoryFailed -or $owned.Count -gt 0 -or $locked.Count -gt 0 -or $runningTasks.Count -gt 0) {
        if ($owned.Count -gt 0) { Write-DvpStopLog ('[PENDING] Proses DVP masih aktif: ' + (($owned | ForEach-Object { "$($_.ProcessId):$($_.Name)" }) -join ', ')) }
        if ($locked.Count -gt 0) { Write-DvpStopLog ('[PENDING] Lock masih dipegang: ' + ($locked -join ', ')) }
        if ($runningTasks.Count -gt 0) { Write-DvpStopLog ('[PENDING] Scheduled task masih Running: ' + ($runningTasks -join ', ')) }
        $pending = @{ state='stop_pending'; root=$root; checked_at=[DateTime]::UtcNow.ToString('o'); remaining_pids=@($owned | ForEach-Object { [int]$_.ProcessId }); locked_files=@($locked); running_tasks=@($runningTasks); force_killed_pids=@($killedPids); disabled_tasks=@($disabled); warnings=@($warnings) }
        [IO.File]::WriteAllText((Join-Path $logDir 'stop-ui-status.json'), ($pending | ConvertTo-Json -Depth 6 -Compress), [Text.UTF8Encoding]::new($false))
        Write-Host '[PENDING] STOP belum terverifikasi. Marker tetap aktif; tidak ada data persisten yang dihapus.'
        exit 2
    }

    # Re-acquire the lifecycle mutex if the initial STOP attempt could not own it.
    # Never clean lock files while a concurrent START/repair operation still owns it.
    if ($null -eq $control) {
        try { $control = [IO.File]::Open($controlPath, 'OpenOrCreate', 'ReadWrite', 'None') }
        catch {
            $pendingControl = @{ state='stop_pending'; root=$root; checked_at=[DateTime]::UtcNow.ToString('o'); reason='lifecycle_control_busy'; lock=$controlPath; disabled_tasks=@($disabled); force_killed_pids=@($killedPids); warnings=@($warnings) }
            [IO.File]::WriteAllText((Join-Path $logDir 'stop-ui-status.json'), ($pendingControl | ConvertTo-Json -Depth 6 -Compress), [Text.UTF8Encoding]::new($false))
            Write-DvpStopLog '[PENDING] Lifecycle mutex masih dipegang proses lain; cleanup ditunda agar tidak balapan dengan START.'
            exit 2
        }
    }

    # All known local runtime locks are now free. Delete only these ephemeral
    # launcher/runtime mutex files; never delete domain/distributed locks or data.
    Remove-DvpUnlockedRuntimeFiles $records $removedLocks $warnings
    Remove-DvpStaleFrontendStages $candidateRoots $removedStages $warnings

    # Release the lifecycle mutex before removing its empty sentinel file.
    $control.Dispose(); $control = $null
    if (Test-Path -LiteralPath $controlPath -PathType Leaf) {
        if (Test-DvpLockReleased $controlPath $true) {
            try { Remove-Item -LiteralPath $controlPath -Force -ErrorAction Stop; [void]$removedLocks.Add($controlPath) }
            catch {
                $pendingControl = @{ state='stop_pending'; root=$root; checked_at=[DateTime]::UtcNow.ToString('o'); reason='lifecycle_control_cleanup_failed'; lock=$controlPath; warnings=@($warnings.ToArray() + @($_.Exception.Message)) }
                [IO.File]::WriteAllText((Join-Path $logDir 'stop-ui-status.json'), ($pendingControl | ConvertTo-Json -Depth 6 -Compress), [Text.UTF8Encoding]::new($false))
                Write-DvpStopLog ('[PENDING] Lifecycle lock bebas tetapi file gagal dihapus: ' + $_.Exception.Message)
                exit 2
            }
        } else {
            $pendingControl = @{ state='stop_pending'; root=$root; checked_at=[DateTime]::UtcNow.ToString('o'); reason='lifecycle_control_reacquired'; lock=$controlPath; warnings=@($warnings) }
            [IO.File]::WriteAllText((Join-Path $logDir 'stop-ui-status.json'), ($pendingControl | ConvertTo-Json -Depth 6 -Compress), [Text.UTF8Encoding]::new($false))
            Write-DvpStopLog '[PENDING] Lifecycle mutex diambil proses lain setelah STOP; tidak melaporkan STOP terverifikasi.'
            exit 2
        }
    }
    Start-Sleep -Milliseconds 100
    if ((Test-Path -LiteralPath $controlPath -PathType Leaf) -and -not (Test-DvpLockReleased $controlPath $true)) {
        $pendingControl = @{ state='stop_pending'; root=$root; checked_at=[DateTime]::UtcNow.ToString('o'); reason='lifecycle_control_reacquired'; lock=$controlPath; warnings=@($warnings) }
        [IO.File]::WriteAllText((Join-Path $logDir 'stop-ui-status.json'), ($pendingControl | ConvertTo-Json -Depth 6 -Compress), [Text.UTF8Encoding]::new($false))
        Write-DvpStopLog '[PENDING] Lifecycle mutex dibuat ulang oleh proses lain setelah cleanup.'
        exit 2
    }

    # Owner metadata is advisory only; remove it after the corresponding process
    # tree and lock are proven gone. Keep stop.request markers to suppress recovery.
    $metadataPaths = [System.Collections.ArrayList]::new()
    foreach ($name in @('managed-owner.json','dashboard-owner.json','managed-fallback.json')) {
        [void]$metadataPaths.Add((Join-Path $logDir $name))
    }
    foreach ($candidateRoot in $candidateRoots) {
        if (-not $candidateRoot -or $candidateRoot.TrimEnd('\') -ieq $root.TrimEnd('\')) { continue }
        $oldLogDir = Join-Path (Join-Path $candidateRoot '.dvp') 'logs'
        foreach ($name in @('managed-owner.json','dashboard-owner.json','managed-fallback.json')) {
            [void]$metadataPaths.Add((Join-Path $oldLogDir $name))
        }
        if (Test-Path -LiteralPath $oldLogDir -PathType Container) {
            $oldState = @{ state='stopped'; root=$candidateRoot; stopped_at=[DateTime]::UtcNow.ToString('o'); reason='operator_stop_handover' }
            try { [IO.File]::WriteAllText((Join-Path $oldLogDir 'startup-state.json'), ($oldState | ConvertTo-Json -Depth 4 -Compress), [Text.UTF8Encoding]::new($false)) }
            catch { [void]$warnings.Add('startup-state old root tidak dapat diperbarui: ' + $_.Exception.Message) }
        }
    }
    foreach ($path in ($metadataPaths | Select-Object -Unique)) {
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            try { Remove-Item -LiteralPath $path -Force -ErrorAction Stop }
            catch { [void]$warnings.Add('Metadata owner tidak dapat dibersihkan: ' + $path + ' (' + $_.Exception.Message + ')') }
        }
    }
    $stoppedState = @{ state='stopped'; root=$root; stopped_at=[DateTime]::UtcNow.ToString('o'); reason='operator_stop'; force_killed_pids=@($killedPids); cleaned_runtime_locks=@($removedLocks) }
    [IO.File]::WriteAllText((Join-Path $logDir 'startup-state.json'), ($stoppedState | ConvertTo-Json -Depth 5 -Compress), [Text.UTF8Encoding]::new($false))
    $record = @{ state='stopped'; detached=$true; reason='user_stop'; checked_at=[DateTime]::UtcNow.ToString('o'); root=$root; covered_roots=@($candidateRoots); disabled_tasks=@($disabled); force_killed_pids=@($killedPids); cleaned_runtime_locks=@($removedLocks); cleaned_frontend_staging=@($removedStages); preserved_data=@('database','projects','batches','source_videos','exports','queues','models','datasets','cache','secrets','backups'); warnings=@($warnings) }
    [IO.File]::WriteAllText((Join-Path $logDir 'stop-verified.json'), ($record | ConvertTo-Json -Depth 7 -Compress), [Text.UTF8Encoding]::new($false))
    [IO.File]::WriteAllText((Join-Path $logDir 'stop-ui-status.json'), ($record | ConvertTo-Json -Depth 7 -Compress), [Text.UTF8Encoding]::new($false))
    Write-DvpStopLog ('[OK] DVP berhenti. Force-killed PID=' + (@($killedPids) -join ',') + '; runtime lock dibersihkan=' + @($removedLocks).Count + '; staging dibersihkan=' + @($removedStages).Count)
    Write-DvpStopLog '[SAFE] Database, proyek, video, batch, antrean persisten, model, dataset, cache, secrets, dan backup dipertahankan.'
    Write-Host '[OK] STOP terverifikasi: proses/pohon DVP berhenti dan lock runtime lokal yang aman dibersihkan.'
    Write-Host '[INFO] stop.request tetap aktif sampai START eksplisit berikutnya. Data operasional dan cache persisten dipertahankan.'
    if ($warnings.Count) { $warnings | ForEach-Object { Write-Host ('[WARN] ' + $_) } }
    exit 0
} catch {
    Write-DvpStopLog ('[ERROR] ' + $_.Exception.GetType().FullName + ': ' + $_.Exception.Message)
    Write-Host ('[ERROR] ' + $_.Exception.Message)
    exit 1
} finally {
    if ($null -ne $control) { $control.Dispose() }
}
# The known DVP-UAIP-Wake-Recovery task is disabled, not unregistered here;
# registrasi dipertahankan so menu 9 can refresh its action safely later.
# The shared Stop-DvpOwnedTask helper applies: Disable-ScheduledTask -TaskName $wakeTaskName
