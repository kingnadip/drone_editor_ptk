param([switch]$Apply)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
$state=Join-Path $env:DVP_LOG_DIR 'startup-state.json'
try {
    $s=Get-Content -LiteralPath $state -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($s.port -lt 8000 -or $s.port -gt 8010) { throw 'Port DVP tidak valid.' }
    $base='http://127.0.0.1:'+[int]$s.port
    $h=Invoke-RestMethod -Uri ($base+'/api/live') -TimeoutSec 5
    if ($h.app -ne 'Drone Video Platform' -or $h.installation_id -ne $s.installation_id) { throw 'Backend bukan instalasi DVP yang terdaftar.' }
    $mode=if($Apply){'true'}else{'false'}
    Invoke-RestMethod -Uri ($base+'/api/v2/operations/maintenance/cleanup?apply='+$mode) -Method Post -ContentType 'application/json' -Body '{}' -TimeoutSec 30 | ConvertTo-Json
} catch { Write-Host 'Cleaner tidak dijalankan. Pastikan backend DVP berjalan; tidak ada penghapusan file.';exit 1 }
