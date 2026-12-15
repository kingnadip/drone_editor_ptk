$ErrorActionPreference = 'Continue'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Manifest = Join-Path $Root 'adobe\plugin\DroneVisionPremiereBridge\manifest.json'
Write-Host '=== DroneVision UXP diagnostic ==='
if (Test-Path $Manifest) {
  $m = Get-Content $Manifest -Raw | ConvertFrom-Json
  Write-Host "Manifest: OK · $($m.name) v$($m.version) · Premiere min $($m.host.minVersion)"
} else { Write-Host 'Manifest: TIDAK DITEMUKAN' }
$Premiere = @(
  "$env:ProgramFiles\Adobe\Adobe Premiere Pro 2026\Adobe Premiere Pro.exe",
  "$env:ProgramFiles\Adobe\Adobe Premiere Pro 2025\Adobe Premiere Pro.exe",
  "$env:ProgramFiles\Adobe\Adobe Premiere Pro 2024\Adobe Premiere Pro.exe"
) | Where-Object { Test-Path $_ }
if ($Premiere) { $Premiere | ForEach-Object { Write-Host "Premiere: $_" } }
else { Write-Host 'Premiere: tidak ditemukan pada lokasi standar; periksa Creative Cloud.' }
$Udt = @("$env:ProgramFiles\Adobe\UXP Developer Tools\UXPDeveloperTool.exe", "$env:ProgramFiles\Common Files\Adobe\UXPDeveloperTool\UXPDeveloperTool.exe") | Where-Object { Test-Path $_ }
if ($Udt) { $Udt | ForEach-Object { Write-Host "UXP Developer Tools: $_" } }
else { Write-Host 'UXP Developer Tools: belum terdeteksi pada lokasi standar. Install melalui Creative Cloud Desktop.' }
try { $r=Invoke-RestMethod 'http://127.0.0.1:8000/api/adobe/health' -TimeoutSec 3; Write-Host "Bridge API: $($r.status)" }
catch { Write-Host 'Bridge API: backend belum aktif atau endpoint tidak merespons.' }
Write-Host "Plugin path: $Root\adobe\plugin\DroneVisionPremiereBridge"
