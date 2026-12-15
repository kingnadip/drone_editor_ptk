[CmdletBinding()]
param(
    [switch]$StartNow,
    [switch]$RepairTasksOnly,
    [switch]$RefreshCredentials
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
. (Join-Path $PSScriptRoot 'safe_log.ps1')
. (Join-Path $PSScriptRoot 'task_action_helpers.ps1')

$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$logDir = $env:DVP_LOG_DIR
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$backendTaskName = 'DVP-UAIP-Backend-24x7'
$dashboardTaskName = 'DVP-UAIP-Dashboard-AtLogOn'
$wakeTaskName = 'DVP-UAIP-Wake-Recovery'
$legacyTaskName = 'DVP-UAIP-24x7'
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$backendRunner = Join-Path $PSScriptRoot 'run_backend_managed.ps1'
$dashboardRunner = Join-Path $PSScriptRoot 'run_managed.ps1'

function Write-InstallLog([string]$Message) {
    $line = '[{0}] {1}' -f [DateTimeOffset]::Now.ToString('o'), $Message
    try { Write-DvpSafeLog -Path (Join-Path $logDir 'scheduler-install.log') -Message $Message | Out-Null } catch {}
    Write-Host $line
}

function ConvertTo-XmlText([string]$Value) {
    return [System.Security.SecurityElement]::Escape([string]$Value)
}

function Resolve-TaskPrincipalSid([string]$PrincipalId) {
    $value = ([string]$PrincipalId).Trim()
    if (-not $value) { return $null }
    if ($value -match '^S-1-[0-9-]+$') { return $value }
    try {
        return ([Security.Principal.NTAccount]::new($value)).Translate([Security.Principal.SecurityIdentifier]).Value
    } catch {
        return $null
    }
}

function Test-CurrentTaskPrincipal([string]$PrincipalId) {
    $actualSid = Resolve-TaskPrincipalSid $PrincipalId
    if ($actualSid -and $actualSid -eq $sid) { return $true }
    $raw = ([string]$PrincipalId).Trim()
    $knownNames = @($user, [string]$env:USERNAME, ("{0}\{1}" -f $env:USERDOMAIN, $env:USERNAME), (".\{0}" -f $env:USERNAME))
    foreach ($known in $knownNames) {
        if ($known -and $raw -ieq $known) { return $true }
    }
    return $false
}

function Get-TaskActionInfo($Task) {
    if (-not $Task) { return $null }
    # Use exported task XML instead of enumerating COM-backed Task.Actions.
    # This is stable on Windows PowerShell 5.1 builds with ScheduledTasks bugs.
    $summary = Get-DvpTaskActionSummary $Task
    if (-not $summary -or $summary.Count -ne 1) { return $null }
    $arguments = [string]$summary.FirstArguments
    $match = [regex]::Match($arguments, '(?i)-File\s+"?(.+?\.ps1)"?(?:\s|$)')
    $scriptPath = if ($match.Success) { [Environment]::ExpandEnvironmentVariables($match.Groups[1].Value) } else { $null }
    $taskRoot = $null
    if ($scriptPath -and [IO.Path]::IsPathRooted($scriptPath)) {
        try { $taskRoot = [IO.Path]::GetFullPath((Split-Path (Split-Path (Split-Path $scriptPath -Parent) -Parent) -Parent)) } catch {}
    }
    return [pscustomobject]@{
        Execute = [string]$summary.FirstExecute
        Arguments = $arguments
        WorkingDirectory = [string]$summary.FirstWorkingDirectory
        ScriptPath = $scriptPath
        Root = $taskRoot
    }
}

function Test-KnownDvpAction($Task, [string[]]$AllowedScripts) {
    $info = Get-TaskActionInfo $Task
    if (-not $info -or -not $info.ScriptPath) { return $false }
    $name = [IO.Path]::GetFileName($info.ScriptPath)
    return $AllowedScripts -contains $name
}

function Assert-TaskTargetsCurrentRelease($Task, [string]$TaskName, [string]$ExpectedRunner) {
    $info = Get-TaskActionInfo $Task
    if (-not $info -or -not $info.ScriptPath) { throw "Task '$TaskName' action tidak dapat dibaca setelah registrasi." }
    $actualRunner = [IO.Path]::GetFullPath([string]$info.ScriptPath)
    $actualWorking = [IO.Path]::GetFullPath([string]$info.WorkingDirectory)
    if ($actualRunner -ine [IO.Path]::GetFullPath($ExpectedRunner)) {
        throw "Task '$TaskName' masih menunjuk runner release lain: $actualRunner (expected=$ExpectedRunner)."
    }
    if ($actualWorking -ine [IO.Path]::GetFullPath($root)) {
        throw "Task '$TaskName' WorkingDirectory salah: $actualWorking (expected=$root); ini dapat memicu ERROR_DIRECTORY 0x8007010B."
    }
}

function Remove-KnownStaleTask([string]$TaskName, [string[]]$AllowedScripts) {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task) { return }
    if (-not (Test-KnownDvpAction $task $AllowedScripts)) {
        throw "Task '$TaskName' mempunyai action yang tidak dapat diverifikasi; tidak diubah otomatis."
    }
    if ([string]$task.State -eq 'Running') {
        throw "Task '$TaskName' masih Running. Hentikan dari release yang memilikinya setelah pekerjaan produksi idle, lalu ulangi menu 9."
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
    Write-InstallLog ("Task lama/periodik dihapus setelah action DVP diverifikasi: " + $TaskName)
}


function Assert-DvpNoForeignBackend {
    # Cross-release safety: inspect the legacy owner metadata and the live API
    # before replacing scheduled actions. managed-owner.lock/backend-instance.lock
    # are never broken or removed by scheduler repair.
    $legacyAnchorPath = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'DroneVideoPlatform\storage-location.json' } elseif ($env:APPDATA) { Join-Path $env:APPDATA 'DroneVideoPlatform\storage-location.json' } else { $null }
    if ($legacyAnchorPath -and (Test-Path -LiteralPath $legacyAnchorPath -PathType Leaf)) {
        try {
            $legacyAnchor = Get-Content -LiteralPath $legacyAnchorPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $legacyHome = [string]$legacyAnchor.home
            if ($legacyHome -and ([IO.Path]::GetFullPath($legacyHome).TrimEnd('\') -ine $env:DVP_HOME.TrimEnd('\'))) {
                $ownerLockPath = Join-Path $legacyHome 'logs\managed-owner.lock'
                if (Test-Path -LiteralPath $ownerLockPath -PathType Leaf) {
                    $ownerLockProbe = $null
                    try { $ownerLockProbe = [IO.File]::Open($ownerLockPath, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None) }
                    catch { throw 'Supervisor release lain masih memegang managed-owner.lock. Jalankan STOP penuh dari paket aktif (stop.bat/menu 7); task lama akan ditelusuri dari action-nya sebelum menu 9.' }
                    finally { if ($null -ne $ownerLockProbe) { $ownerLockProbe.Dispose() } }
                }
                $ownerPath = Join-Path $legacyHome 'logs\managed-owner.json'
                if (Test-Path -LiteralPath $ownerPath -PathType Leaf) {
                    $owner = Get-Content -LiteralPath $ownerPath -Raw -Encoding UTF8 | ConvertFrom-Json
                    $ownerPid = 0
                    if ([int]::TryParse([string]$owner.pid, [ref]$ownerPid) -and $ownerPid -gt 0 -and (Get-Process -Id $ownerPid -ErrorAction SilentlyContinue)) {
                        $ownerRoot = [string]$owner.root
                        if ($ownerRoot -and [IO.Path]::GetFullPath($ownerRoot).TrimEnd('\') -ine $root.TrimEnd('\')) {
                            throw "Supervisor release lama masih aktif (PID=$ownerPid, root=$ownerRoot). Jalankan STOP penuh dari paket aktif (stop.bat/menu 7); runner lama akan ditelusuri dari action task sebelum menu 9."
                        }
                    }
                }
            }
        } catch {
            if ($_.Exception.Message -like 'Supervisor release lama*') { throw }
            Write-InstallLog ('[WARN] Metadata anchor/owner lama tidak dapat diverifikasi; pemeriksaan port tetap dijalankan: ' + $_.Exception.Message)
        }
    }
    for ($port = 8000; $port -le 8010; $port++) {
        try {
            $live = Invoke-RestMethod -Uri ('http://127.0.0.1:' + $port + '/api/live') -TimeoutSec 2 -ErrorAction Stop
            if ($live.app -eq 'Drone Video Platform' -and $live.status -eq 'ok') {
                $modulePath = [string]$live.admission_runtime.module_file
                $currentBackend = (Join-Path $root 'backend').TrimEnd('\')
                if (-not $modulePath -or -not $modulePath.StartsWith($currentBackend, [StringComparison]::OrdinalIgnoreCase)) {
                    throw "Backend DVP release lain masih aktif pada port $port (loaded module=$modulePath). Jalankan STOP penuh dari paket aktif (stop.bat/menu 7), tunggu proses/lock bebas, lalu ulangi menu 9."
                }
            }
        } catch {
            if ($_.Exception.Message -like 'Backend DVP release lain masih aktif*') { throw }
        }
    }
}

function New-TaskXml([string]$TaskName, [string]$Description, [string]$Runner,
                     [string]$Arguments, [bool]$Dashboard) {
    $runnerXml = ConvertTo-XmlText $Runner
    $rootXml = ConvertTo-XmlText $root
    $psExeXml = ConvertTo-XmlText $psExe
    $argsXml = ConvertTo-XmlText $Arguments
    $descriptionXml = ConvertTo-XmlText $Description
    $sidXml = ConvertTo-XmlText $sid
    $taskNameXml = ConvertTo-XmlText $TaskName
    $triggers = if ($Dashboard) {
@"
    <LogonTrigger><Enabled>true</Enabled><UserId>$sidXml</UserId></LogonTrigger>
    <SessionStateChangeTrigger><Enabled>true</Enabled><StateChange>SessionUnlock</StateChange><UserId>$sidXml</UserId></SessionStateChangeTrigger>
"@
    } else {
@"
    <LogonTrigger><Enabled>true</Enabled><UserId>$sidXml</UserId></LogonTrigger>
    <EventTrigger><Enabled>true</Enabled><Subscription>&lt;QueryList&gt;&lt;Query Id="0" Path="System"&gt;&lt;Select Path="System"&gt;*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and (EventID=1)]]&lt;/Select&gt;&lt;/Query&gt;&lt;/QueryList&gt;</Subscription></EventTrigger>
"@
    }
    $restart = if ($Dashboard) { '<RestartOnFailure><Interval>PT1M</Interval><Count>5</Count></RestartOnFailure>' } else { '<RestartOnFailure><Interval>PT1M</Interval><Count>255</Count></RestartOnFailure>' }
    return @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>$descriptionXml</Description><URI>\$taskNameXml</URI></RegistrationInfo>
  <Triggers>$triggers</Triggers>
  <Principals><Principal id="Author"><UserId>$sidXml</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled><Hidden>true</Hidden><RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun><ExecutionTimeLimit>PT0S</ExecutionTimeLimit><Priority>7</Priority>
    $restart
  </Settings>
  <Actions Context="Author"><Exec><Command>$psExeXml</Command><Arguments>$argsXml</Arguments><WorkingDirectory>$rootXml</WorkingDirectory></Exec></Actions>
</Task>
"@
}

try {
    if (-not (Test-Path -LiteralPath $backendRunner -PathType Leaf)) { throw "Backend runner tidak ditemukan: $backendRunner" }
    if (-not (Test-Path -LiteralPath $dashboardRunner -PathType Leaf)) { throw "Dashboard runner tidak ditemukan: $dashboardRunner" }
    if (-not (Test-Path -LiteralPath $psExe -PathType Leaf)) { throw "Windows PowerShell tidak ditemukan: $psExe" }

    # Retire only the explicitly recognized legacy DVP CMD automation before
    # registering the managed PowerShell tasks. Foreign/ambiguous tasks are
    # left untouched by the retirement script.
    $legacyRetirement = Join-Path $PSScriptRoot 'retire_legacy_automation.ps1'
    if (Test-Path -LiteralPath $legacyRetirement -PathType Leaf) {
        & $legacyRetirement -ExpectedRoot $root
        Write-InstallLog 'Pemeriksaan dan retirement automation CMD lama selesai (jika cocok).'
    }

    if ($RefreshCredentials) {
        Write-InstallLog 'Parameter RefreshCredentials deprecated: HF18 tidak menyimpan/meminta password Windows.'
    }
    Write-Host '============================================================'
    Write-Host ' DVP - AUTO-START TANPA PASSWORD WINDOWS'
    Write-Host '============================================================'
    Write-Host ('Akun: ' + $user)
    Write-Host 'Backend: AtLogOn + resume event, InteractiveToken.'
    Write-Host 'Dashboard: AtLogOn + session unlock, InteractiveToken.'
    Write-Host 'Tidak ada password/PIN Windows yang diminta atau disimpan.'
    Write-Host 'Backend berjalan setelah user login; saat layar dikunci ia tetap berada pada sesi yang sama.'
    Write-Host 'Catatan daya: layar mati tidak sama dengan Windows sleep; automatic idle sleep menangguhkan CPU sampai event resume.'
    Write-Host 'Tidak membuat database dan tidak menghapus STOP marker.'
    Write-Host ('Portable storage: ' + $env:DVP_HOME)
    if ($RepairTasksOnly) { Write-InstallLog 'Scheduler-only repair: STOP markers retained; no database is created.' }
    Assert-DvpNoForeignBackend

    # Retire the old five-minute wake task: it caused periodic wake timers and
    # browser/backend flicker. Resume recovery is event-triggered, never timed.
    Remove-KnownStaleTask $wakeTaskName @('wake_recovery.ps1')
    Remove-KnownStaleTask $legacyTaskName @('run_managed.ps1','run_backend_managed.ps1')

    $backendTask = Get-ScheduledTask -TaskName $backendTaskName -ErrorAction SilentlyContinue
    if ($backendTask) {
        $info = Get-TaskActionInfo $backendTask
        if (-not $info -or -not $info.ScriptPath -or [IO.Path]::GetFileName($info.ScriptPath) -ne 'run_backend_managed.ps1') {
            throw "Task '$backendTaskName' action tidak cocok dengan runner DVP yang diharapkan; tidak diubah."
        }
        if ([string]$backendTask.State -eq 'Running' -and $info.Root -and $info.Root.TrimEnd('\') -ine $root.TrimEnd('\')) {
            throw "Backend task masih berjalan dari release lain: $($info.Root). Jalankan STOP penuh dari paket aktif (stop.bat/menu 7) sebelum migrasi."
        }
    }

    $dashboardTask = Get-ScheduledTask -TaskName $dashboardTaskName -ErrorAction SilentlyContinue
    if ($dashboardTask) {
        $info = Get-TaskActionInfo $dashboardTask
        if (-not $info -or -not $info.ScriptPath -or [IO.Path]::GetFileName($info.ScriptPath) -notin @('run_managed.ps1','dashboard_login.ps1')) {
            throw "Task '$dashboardTaskName' action tidak cocok dengan runner dashboard DVP; tidak diubah."
        }
        if ([string]$dashboardTask.State -eq 'Running' -and $info.Root -and $info.Root.TrimEnd('\') -ine $root.TrimEnd('\')) {
            throw "Dashboard task masih berjalan dari release lain: $($info.Root). Tutup/stop sesi task lama sebelum migrasi."
        }
    }

    $backendArgs = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $backendRunner + '"'
    $dashboardArgs = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $dashboardRunner + '" -StartupTrigger -DashboardOnly'
    $backendXml = New-TaskXml $backendTaskName 'DVP backend managed; auto-start after user logon and Windows resume; no stored password; portable release-local storage.' $backendRunner $backendArgs $false
    $dashboardXml = New-TaskXml $dashboardTaskName 'DVP interactive dashboard watcher; auto-open after logon/unlock; no periodic wake trigger.' $dashboardRunner $dashboardArgs $true

    if ($backendTask) {
        $oldInfo = Get-TaskActionInfo $backendTask
        if ($oldInfo -and $oldInfo.Root -and $oldInfo.Root.TrimEnd('\') -ine $root.TrimEnd('\')) {
            Write-InstallLog ("Memperbarui backend task stale dari root " + $oldInfo.Root + ' ke ' + $root)
        }
    }
    if ($dashboardTask) {
        $oldInfo = Get-TaskActionInfo $dashboardTask
        if ($oldInfo -and $oldInfo.Root -and $oldInfo.Root.TrimEnd('\') -ine $root.TrimEnd('\')) {
            Write-InstallLog ("Memperbarui dashboard task stale dari root " + $oldInfo.Root + ' ke ' + $root)
        }
    }
    Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force -ErrorAction Stop | Out-Null
    Register-ScheduledTask -TaskName $dashboardTaskName -Xml $dashboardXml -Force -ErrorAction Stop | Out-Null

    $backendCheck = Get-ScheduledTask -TaskName $backendTaskName -ErrorAction Stop
    $dashboardCheck = Get-ScheduledTask -TaskName $dashboardTaskName -ErrorAction Stop
    Assert-TaskTargetsCurrentRelease $backendCheck $backendTaskName $backendRunner
    Assert-TaskTargetsCurrentRelease $dashboardCheck $dashboardTaskName $dashboardRunner
    if ([string]$backendCheck.Principal.LogonType -notin @('Interactive','InteractiveToken')) { throw 'Verifikasi backend gagal: LogonType bukan InteractiveToken.' }
    if ([string]$dashboardCheck.Principal.LogonType -notin @('Interactive','InteractiveToken')) { throw 'Verifikasi dashboard gagal: LogonType bukan InteractiveToken.' }
    if (-not (Test-CurrentTaskPrincipal ([string]$backendCheck.Principal.UserId))) {
        $actual = [string]$backendCheck.Principal.UserId
        $resolved = Resolve-TaskPrincipalSid $actual
        throw ("Verifikasi backend gagal: principal bukan user saat ini. actual='{0}', resolved_sid='{1}', expected_sid='{2}', expected_user='{3}'." -f $actual, $resolved, $sid, $user)
    }
    if (-not (Test-CurrentTaskPrincipal ([string]$dashboardCheck.Principal.UserId))) {
        $actual = [string]$dashboardCheck.Principal.UserId
        $resolved = Resolve-TaskPrincipalSid $actual
        throw ("Verifikasi dashboard gagal: principal bukan user saat ini. actual='{0}', resolved_sid='{1}', expected_sid='{2}', expected_user='{3}'." -f $actual, $resolved, $sid, $user)
    }

    Write-InstallLog ("Backend task registered: user=" + $user + '; LogonType=InteractiveToken; root=' + $root)
    Write-InstallLog ("Dashboard task registered: user=" + $user + '; LogonType=InteractiveToken; root=' + $root)
    Write-Host '[OK] Backend dan dashboard auto-start terdaftar tanpa password Windows.'
    Write-Host '[OK] Task wake periodik dihapus; tidak ada WakeToRun atau timer 5-menit.'
    Write-Host '[INFO] Task akan mulai setelah login Windows berikutnya. START manual tetap dapat digunakan sekarang.'

    if ($StartNow -and -not $RepairTasksOnly) {
        if (-not (Test-Path -LiteralPath (Join-Path $logDir 'stop.request'))) {
            Start-ScheduledTask -TaskName $backendTaskName -ErrorAction Stop
            Start-ScheduledTask -TaskName $dashboardTaskName -ErrorAction SilentlyContinue
        } else {
            Write-Host '[INFO] STOP marker aktif; StartNow tidak memulai backend.'
        }
    }
    exit 0
} catch {
    Write-Host ('[SCHEDULER][ERROR] ' + $_.Exception.Message)
    try { Write-DvpSafeLog -Path (Join-Path $logDir 'scheduler-install.log') -Message ('[ERROR] ' + $_.Exception.Message) | Out-Null } catch {}
    exit 2
}
