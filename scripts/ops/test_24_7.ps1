[CmdletBinding()]
param([switch]$Quiet)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
. (Join-Path $PSScriptRoot 'task_action_helpers.ps1')
Set-DvpStorageEnvironment -ReadOnly
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$expectedWorkingDirectory = $root
$checks = @(
    @{ Name='DVP-UAIP-Backend-24x7'; Runner=(Join-Path $PSScriptRoot 'run_backend_managed.ps1'); RequiredTrigger='LogonTrigger'; NeedsResume=$true },
    @{ Name='DVP-UAIP-Dashboard-AtLogOn'; Runner=(Join-Path $PSScriptRoot 'run_managed.ps1'); RequiredTrigger='LogonTrigger'; NeedsResume=$false }
)
$errors = [System.Collections.ArrayList]::new()
$currentSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
function Resolve-DvpSid([string]$Identity) {
    if ([string]::IsNullOrWhiteSpace($Identity)) { return '' }
    if ($Identity -match '^S-1-') { return $Identity }
    try { return ([System.Security.Principal.NTAccount]::new($Identity)).Translate([System.Security.Principal.SecurityIdentifier]).Value }
    catch { return '' }
}
foreach ($check in $checks) {
    try {
        $task = Get-ScheduledTask -TaskName $check.Name -ErrorAction Stop
        if ([string]$task.State -eq 'Disabled' -or -not [bool]$task.Settings.Enabled) { throw 'task disabled' }
        $action = Get-DvpTaskActionSummary $task
        if ($action.Count -ne 1) { throw ('action invalid: ' + $action.Error) }
        if ([IO.Path]::GetFullPath($action.FirstWorkingDirectory).TrimEnd('\') -ine $expectedWorkingDirectory.TrimEnd('\')) { throw ('WorkingDirectory bukan package root: ' + $action.FirstWorkingDirectory) }
        if ($action.FirstArguments.IndexOf([string]$check.Runner,[StringComparison]::OrdinalIgnoreCase) -lt 0) { throw 'task action masih menunjuk ke release/folder lain' }
        [xml]$xml = Export-ScheduledTask -TaskName $check.Name -ErrorAction Stop
        $logonType = [string]$xml.SelectSingleNode("//*[local-name()='Principal']/*[local-name()='LogonType']").InnerText
        $principalNode = $xml.SelectSingleNode("//*[local-name()='Principal']/*[local-name()='UserId']")
        $principal = if ($principalNode) { [string]$principalNode.InnerText } else { '' }
        if ($logonType -ne 'InteractiveToken') { throw ('LogonType harus InteractiveToken: ' + $logonType) }
        if ((Resolve-DvpSid $principal) -ne $currentSid) { throw ('Task bukan milik akun Windows aktif: ' + $principal) }
        if ($null -eq $xml.SelectSingleNode("//*[local-name()='$($check.RequiredTrigger)']")) { throw ('Trigger ' + $check.RequiredTrigger + ' tidak ada') }
        if ($check.NeedsResume -and $null -eq $xml.SelectSingleNode("//*[local-name()='EventTrigger']//*[contains(text(),'Power-Troubleshooter')]")) { throw 'Backend resume event tidak ada' }
        if (-not $check.NeedsResume -and $null -eq $xml.SelectSingleNode("//*[local-name()='SessionStateChangeTrigger']/*[local-name()='StateChange' and text()='SessionUnlock']")) { throw 'Dashboard session-unlock trigger tidak ada' }
        $settings = $xml.SelectSingleNode("//*[local-name()='Settings']")
        if ([string]$settings.WakeToRun -ne 'false') { throw 'WakeToRun harus false; task tidak boleh membangunkan PC secara berkala' }
        if ([string]$settings.StartWhenAvailable -ne 'true') { throw 'StartWhenAvailable bukan true' }
        if ($null -ne $xml.SelectSingleNode("//*[local-name()='TimeTrigger']")) { throw 'TimeTrigger periodik tidak diperbolehkan' }
        $info = Get-ScheduledTaskInfo -TaskName $check.Name -ErrorAction Stop
        if ([long]$info.LastTaskResult -in @(2147943726,-2147023570,1326)) { throw ('last task result indicates logon/action failure: ' + $info.LastTaskResult) }
    } catch {
        [void]$errors.Add(($check.Name + ': ' + $_.Exception.Message))
    }
}
$legacyWake = Get-ScheduledTask -TaskName 'DVP-UAIP-Wake-Recovery' -ErrorAction SilentlyContinue
if ($legacyWake -and [string]$legacyWake.State -ne 'Disabled') {
    [void]$errors.Add('DVP-UAIP-Wake-Recovery: legacy periodic wake task still enabled; run menu 9')
}
if ($errors.Count -gt 0) {
    if (-not $Quiet) { $errors | ForEach-Object { Write-Host ('[NEEDS-REPAIR] ' + $_) } }
    exit 1
}
if (-not $Quiet) { Write-Host '[OK] Backend dan dashboard memakai InteractiveToken tanpa password; tidak ada periodic wake task.' }
exit 0
