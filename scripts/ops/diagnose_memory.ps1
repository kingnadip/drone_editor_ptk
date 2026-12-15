$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$logDir = $env:DVP_LOG_DIR
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$profile = Join-Path $env:DVP_HOME 'browser-profile'
$dataRoot = [string]$env:DVP_DATA_DIR
$homeRoot = [string]$env:DVP_HOME
function Test-ContainsPath([string]$Text, [string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Text) -or [string]::IsNullOrWhiteSpace($Path)) { return $false }
    return $Text.IndexOf($Path, [StringComparison]::OrdinalIgnoreCase) -ge 0
}
function Get-TaskSnapshot([string]$Name) {
    try {
        $task = Get-ScheduledTask -TaskName $Name -ErrorAction Stop
        $info = Get-ScheduledTaskInfo -TaskName $Name -ErrorAction SilentlyContinue
        return [pscustomobject]@{
            name = $Name; state = [string]$task.State
            last_run = if ($info) { $info.LastRunTime.ToString('o') } else { $null }
            last_result = if ($info) { $info.LastTaskResult } else { $null }
            actions = @($task.Actions | ForEach-Object { [pscustomobject]@{ execute = [string]$_.Execute; arguments = [string]$_.Arguments; working_directory = [string]$_.WorkingDirectory } })
            wake_to_run = [bool]$task.Settings.WakeToRun
        }
    } catch { return [pscustomobject]@{ name = $Name; state = 'not_found'; last_run = $null; last_result = $null; actions = @(); wake_to_run = $null } }
}
try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    $totalBytes = [double]$os.TotalVisibleMemorySize * 1KB
    $freeBytes = [double]$os.FreePhysicalMemory * 1KB
    $rawProcesses = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    # Renderer/GPU/utility subprocesses normally do not repeat --user-data-dir.
    # Identify the managed Chrome root by its dedicated profile, then walk descendants.
    $dvpChromeIds = New-Object 'System.Collections.Generic.HashSet[int]'
    foreach ($item in $rawProcesses) {
        if ([string]$item.Name -ieq 'chrome.exe' -and (Test-ContainsPath ([string]$item.CommandLine) $profile)) {
            [void]$dvpChromeIds.Add([int]$item.ProcessId)
        }
    }
    $added = $true
    while ($added) {
        $added = $false
        foreach ($item in $rawProcesses) {
            if ([string]$item.Name -ieq 'chrome.exe' -and -not $dvpChromeIds.Contains([int]$item.ProcessId) -and $dvpChromeIds.Contains([int]$item.ParentProcessId)) {
                [void]$dvpChromeIds.Add([int]$item.ProcessId); $added = $true
            }
        }
    }
    $processes = @($rawProcesses | ForEach-Object {
        $cmd = [string]$_.CommandLine
        $name = [string]$_.Name
        $ws = 0.0
        try { $p = Get-Process -Id ([int]$_.ProcessId) -ErrorAction Stop; $ws = [double]$p.WorkingSet64 } catch {}
        $isDvpChrome = ($name -ieq 'chrome.exe') -and $dvpChromeIds.Contains([int]$_.ProcessId)
        $exe = [string]$_.ExecutablePath
        $isDvpPython = ($name -ieq 'python.exe') -and (
            (Test-ContainsPath $cmd $root) -or (Test-ContainsPath $cmd $dataRoot) -or
            (Test-ContainsPath $cmd $homeRoot) -or (Test-ContainsPath $cmd 'backend-venv') -or
            (Test-ContainsPath $exe $root) -or (Test-ContainsPath $exe $dataRoot) -or
            (Test-ContainsPath $exe $homeRoot) -or (Test-ContainsPath $exe 'backend-venv')
        )
        [pscustomobject]@{
            name = $name; pid = [int]$_.ProcessId; parent_pid = [int]$_.ParentProcessId
            working_set_bytes = [long]$ws
            working_set_mb = [math]::Round($ws / 1MB, 1)
            dvp_chrome = [bool]$isDvpChrome; dvp_python = [bool]$isDvpPython
            command_line = if ($cmd.Length -gt 1000) { $cmd.Substring(0,1000) } else { $cmd }
        }
    })
    $chrome = @($processes | Where-Object { $_.name -ieq 'chrome.exe' })
    $python = @($processes | Where-Object { $_.name -ieq 'python.exe' })
    $dvpChrome = @($processes | Where-Object { $_.dvp_chrome })
    $dvpPython = @($processes | Where-Object { $_.dvp_python })
    $sum = { param($Items) [long](($Items | Measure-Object -Property working_set_bytes -Sum).Sum) }
    $top = @($processes | Sort-Object working_set_bytes -Descending | Select-Object -First 30)
    $taskNames = @('DVP-UAIP-Backend-24x7','DVP-UAIP-Dashboard-AtLogOn','DVP-UAIP-24x7','DVP-UAIP-Wake-Recovery','Drone Video Platform Automation')
    $tasks = @($taskNames | ForEach-Object { Get-TaskSnapshot $_ })
    $memory = [pscustomobject]@{
        total_gb = [math]::Round($totalBytes / 1GB, 2)
        available_gb = [math]::Round($freeBytes / 1GB, 2)
        used_percent = if ($totalBytes -gt 0) { [math]::Round((1 - ($freeBytes / $totalBytes)) * 100, 1) } else { $null }
        commit_limit_gb = [math]::Round(([double]$os.SizeStoredInPagingFiles * 1KB) / 1GB, 2)
    }
    $summary = [pscustomobject]@{
        generated_at = [DateTimeOffset]::Now.ToString('o')
        machine = $env:COMPUTERNAME; release_root = $root; data_root = $dataRoot
        memory = $memory
        process_totals = [pscustomobject]@{
            chrome_instances = $chrome.Count; chrome_working_set_mb = [math]::Round((& $sum $chrome) / 1MB, 1)
            dvp_chrome_instances = $dvpChrome.Count; dvp_chrome_working_set_mb = [math]::Round((& $sum $dvpChrome) / 1MB, 1)
            python_instances = $python.Count; python_working_set_mb = [math]::Round((& $sum $python) / 1MB, 1)
            dvp_python_instances = $dvpPython.Count; dvp_python_working_set_mb = [math]::Round((& $sum $dvpPython) / 1MB, 1)
            node_working_set_mb = [math]::Round((& $sum @($processes | Where-Object { $_.name -ieq 'node.exe' })) / 1MB, 1)
            cmd_instances = @($processes | Where-Object { $_.name -ieq 'cmd.exe' }).Count
            powershell_instances = @($processes | Where-Object { $_.name -match '^(powershell|pwsh)\.exe$' }).Count
        }
        tasks = $tasks
        top_processes = $top
        notes = @(
            'Working Set adalah memori fisik yang sedang dipetakan ke proses; shared pages dapat muncul pada beberapa proses dan tidak boleh dijumlahkan sebagai pemakaian privat yang presisi.',
            'DVP Chrome diidentifikasi melalui user-data-dir ChromeProfile khusus DVP; seluruh proses turunan renderer/GPU/utility dihitung melalui pohon parent PID. Chrome lain tidak dianggap milik DVP.',
            'DVP Python diidentifikasi melalui command line atau executable path yang cocok dengan folder release/data/runtime DVP.',
            'Diagnostik ini hanya membaca status. Tidak ada proses yang dihentikan dan tidak ada cache atau file yang dihapus.'
        )
    }
    $path = Join-Path $logDir 'memory-process-diagnostic.json'
    $summary | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $path -Encoding UTF8
    Write-Host '=== DVP MEMORY / PROCESS DIAGNOSTIC ==='
    Write-Host ('RAM total:       {0:N2} GB' -f $memory.total_gb)
    Write-Host ('RAM tersedia:    {0:N2} GB' -f $memory.available_gb)
    Write-Host ('RAM terpakai:    {0:N1} %' -f $memory.used_percent)
    Write-Host ('Chrome semua:    {0} proses / {1:N1} MB Working Set' -f $summary.process_totals.chrome_instances,$summary.process_totals.chrome_working_set_mb)
    Write-Host ('Chrome DVP:      {0} proses / {1:N1} MB Working Set' -f $summary.process_totals.dvp_chrome_instances,$summary.process_totals.dvp_chrome_working_set_mb)
    Write-Host ('Python semua:    {0} proses / {1:N1} MB Working Set' -f $summary.process_totals.python_instances,$summary.process_totals.python_working_set_mb)
    Write-Host ('Python DVP:      {0} proses / {1:N1} MB Working Set' -f $summary.process_totals.dvp_python_instances,$summary.process_totals.dvp_python_working_set_mb)
    Write-Host ('CMD aktif:       {0}' -f $summary.process_totals.cmd_instances)
    Write-Host "`nTask Scheduler:"
    $tasks | Format-Table name,state,last_result -AutoSize
    Write-Host "`nTop 15 proses berdasarkan Working Set:"
    $top | Select-Object -First 15 name,pid,working_set_mb,dvp_chrome,dvp_python | Format-Table -AutoSize
    Write-Host ("`nLaporan JSON: " + $path)
    exit 0
} catch {
    Write-Error ('Diagnostik RAM gagal: ' + $_.Exception.Message)
    exit 2
}
