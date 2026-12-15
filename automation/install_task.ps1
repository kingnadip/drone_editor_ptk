$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Installer = Join-Path $Root 'scripts\ops\install_24_7.ps1'
if (-not (Test-Path -LiteralPath $Installer)) { throw "Installer 24/7 tidak ditemukan: $Installer" }
Write-Host '[INFO] Pendaftaran task CMD lama tidak lagi digunakan.'
Write-Host '[INFO] Menggunakan DVP-UAIP-24x7 dengan host PowerShell tersembunyi.'
& $Installer -StartNow
if ($?) { exit 0 } else { exit 1 }
