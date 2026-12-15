param([ValidateRange(3,30)][int]$TimeoutSeconds = 10, [switch]$Quiet)
$ErrorActionPreference = 'Stop'
$testScript = Join-Path $PSScriptRoot 'test_24_7.ps1'
if (-not (Test-Path -LiteralPath $testScript -PathType Leaf)) { exit 2 }
$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (-not (Test-Path -LiteralPath $psExe)) { $psExe = (Get-Command powershell.exe -ErrorAction Stop).Source }
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $psExe
$psi.Arguments = '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $testScript + '" -Quiet'
$psi.UseShellExecute = $false
$psi.CreateNoWindow = $true
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$proc = New-Object System.Diagnostics.Process
$proc.StartInfo = $psi
try {
    if (-not $proc.Start()) { throw 'Task validation process gagal dimulai.' }
    $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()
    if (-not $proc.WaitForExit($TimeoutSeconds * 1000)) {
        try { $proc.Kill() } catch {}
        try { $proc.WaitForExit(2000) | Out-Null } catch {}
        if (-not $Quiet) { Write-Host ('[WARN] Task Scheduler validation timeout setelah ' + $TimeoutSeconds + ' detik. START lokal tetap boleh berjalan; gunakan menu 9 untuk perbaikan eksplisit.') }
        exit 124
    }
    $out = $stdoutTask.Result
    $err = $stderrTask.Result
    $log = Join-Path $env:TEMP 'dvp-task-validation-last.log'
    [IO.File]::WriteAllText($log, ($out + [Environment]::NewLine + $err), (New-Object System.Text.UTF8Encoding($false)))
    if (-not $Quiet -and $proc.ExitCode -ne 0) {
        if ($out) { Write-Host $out }
        if ($err) { Write-Host $err }
    }
    exit $proc.ExitCode
} catch {
    if (-not $Quiet) { Write-Host ('[WARN] Task Scheduler validation tidak tersedia: ' + $_.Exception.Message) }
    exit 125
} finally {
    if ($proc) { $proc.Dispose() }
}
