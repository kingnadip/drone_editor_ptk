# One backend owns provisioning. A status check never starts pip/model inference.
param([switch]$Prepare,[switch]$Maintenance,[switch]$Detailed)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
try { Set-DvpStorageEnvironment -ReadOnly }
catch {
    $env:DVP_LOG_DIR = Join-Path $env:TEMP 'DVP-diagnostics'
    Write-Host ('[STORAGE][WARN] Storage utama belum dapat dibaca; menu tidak membuat/mengganti anchor: ' + $_.Exception.Message)
}
$root=(Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not $env:DVP_LOG_DIR) { $env:DVP_LOG_DIR = Join-Path $env:TEMP 'DVP-diagnostics' }
$logDir=$env:DVP_LOG_DIR
$revisionText=Get-Content -LiteralPath (Join-Path $root 'backend\app\core\release_identity.py') -Raw -Encoding UTF8
$revision=[regex]::Match($revisionText,'RECOVERY_REVISION\s*=\s*"([^"]+)"').Groups[1].Value
$package = Get-Content -LiteralPath (Join-Path $root 'frontend\package.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$expectedVersion = [string]$package.version
function Invoke-DvpJson {
    param([string]$Uri,[string]$Method='GET',[int]$TimeoutSec=20)
    # Windows PowerShell 5.1 may interpret JSON without charset as ANSI.
    $response=Invoke-WebRequest -UseBasicParsing -Uri $Uri -Method $Method -TimeoutSec $TimeoutSec
    $response.RawContentStream.Position=0
    $reader=[System.IO.StreamReader]::new($response.RawContentStream,[System.Text.Encoding]::UTF8,$true)
    try { $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
}
function Find-Backend {
    $s=Get-Content -LiteralPath (Join-Path $logDir 'startup-state.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $stateRoot = [IO.Path]::GetFullPath([string]$s.root).TrimEnd('\')
    $expectedRoot = [IO.Path]::GetFullPath($root).TrimEnd('\')
    if ($stateRoot -ine $expectedRoot) { throw ('Backend aktif/terakhir berasal dari folder lain: '+$s.root+'; STOP versi lama terlebih dahulu.') }
    if ([string]$s.app_version -ne $expectedVersion -or [string]$s.recovery_revision -ne $revision) { throw ('Identitas release supervisor berbeda; jalankan START revisi ini setelah STOP versi lama.') }
    if ([int]$s.port -lt 8000 -or [int]$s.port -gt 8010) { throw ('Tahap startup: '+$s.state+' '+$s.error) }
    $url='http://127.0.0.1:'+[int]$s.port
    $h=Invoke-DvpJson -Uri ($url+'/api/live') -TimeoutSec 3
    if ($h.app -ne 'Drone Video Platform' -or $h.status -ne 'ok' -or $h.version -ne $expectedVersion -or
        $h.installation_id -ne $s.installation_id -or $h.recovery_revision -ne $revision -or
        $h.frontend_source_fingerprint -ne $s.frontend_source_fingerprint) { throw 'Identitas backend tidak cocok; tidak mengirim perintah ke instance lain.' }
    return @{State=$s;Url=$url}
}
function Show-LocalRuntime {
    $python=(Join-Path $env:DVP_PYTHON_ENV 'Scripts\python.exe')
    if (Test-Path -LiteralPath $python) {
        Write-Host ('[LOCAL] Python runtime: '+$python)
        # Import cv2 only in the existing backend environment, not global Python.
        & $python -c "import cv2; print('OpenCV '+cv2.__version__+' | DNN '+str(hasattr(cv2.dnn,'readNetFromONNX')))" 2>&1 | ForEach-Object { Write-Host $_ }
        if ($LASTEXITCODE -ne 0) { Write-Host '[WARN] Core runtime belum sehat. START melakukan repair.' }
    } else { Write-Host '[WAIT] Runtime inti belum dibuat.' }
}
try {
    $connection=$null; $lastError=''
    $deadline=[DateTime]::UtcNow.AddSeconds(45)
    $nextNotice=[DateTime]::UtcNow.AddSeconds(5)
    do {
        try { $connection=Find-Backend; break } catch { $lastError=$_.Exception.Message }
        if (Test-Path -LiteralPath (Join-Path $logDir 'stop.request')) { break }
        if ([DateTime]::UtcNow -ge $nextNotice) { Write-Host ('[WAIT] Menunggu backend/API siap untuk menu maintenance/status: '+$lastError); $nextNotice=[DateTime]::UtcNow.AddSeconds(5) }
        Start-Sleep -Seconds 2
    } while ([DateTime]::UtcNow -lt $deadline)
    if (-not $connection) {
        Write-Host ('[WAIT] '+$lastError)
        if (-not $Prepare -and -not $Maintenance) { Show-LocalRuntime }
        Write-Host 'Status AI persisten tidak dapat dikonfirmasi tanpa API. Gunakan menu 1 untuk START, menu 4 untuk diagnosis.'
        exit 2
    }
    $s=$connection.State; $url=$connection.Url
    Write-Host ('[OK] Backend '+$revision+' | '+$url)
    Write-Host ('Python: '+$s.python_executable+' | OpenCV inti sudah diimpor oleh backend.')
    if ($Maintenance) {
        Invoke-DvpJson -Method Post -Uri ($url+'/api/v2/operations/maintenance') -TimeoutSec 120 | ConvertTo-Json -Depth 8
        exit 0
    }
    if ($Prepare) {
        $request=Invoke-DvpJson -Method Post -Uri ($url+'/api/v2/provisioning/start?retry_failed=true') -TimeoutSec 90
        Write-Host ('[QUEUE] '+$request.state+'; pekerjaan diteruskan di backend.')
    }
    $p=Invoke-DvpJson -Uri ($url+'/api/v2/provisioning/status') -TimeoutSec 20
    Write-Host ('Validated: '+$p.ready+'/'+$p.total+' ('+$p.progress+'%) | Running: '+[int]$p.by_state.running+' | Pending: '+[int]$p.by_state.pending+' | Deferred: '+([int]$p.by_state.deferred_resource+[int]$p.by_state.deferred_offline)+' | Failed: '+[int]$p.by_state.failed)
    Write-Host ('Assets prepared: '+$p.assets_prepared+'/'+$p.total+' | Excluded retired/optional components: '+$p.excluded_count)
    foreach ($item in ($p.items | Sort-Object {$_.manifest.priority})) {
        $line='[{0,-17}] {1} | {2} | {3}%' -f $item.state,$item.title,$item.phase,$item.progress
        Write-Host $line
        if ($item.error) { Write-Host ('  '+$item.error) }
    }
    if ($p.admission) { Write-Host ('Slot aktif: '+$p.admission.active_slots+' | Produksi menunggu: '+$p.admission.production_waiters+' | Background menunggu: '+$p.admission.background_waiters+' | Retry slot: '+$p.resource_retry_seconds+' detik') }
    if ($p.active_item) { Write-Host ('Aktif: '+$p.active_item.title+' | attempt '+$p.active_item.attempt) }
    if ($Detailed) { $p | ConvertTo-Json -Depth 8 }
    Write-Host ('Runtime: '+$p.runtime_root)
    Write-Host '[INFO] Menu 2 hanya status; menu 3 menjadwalkan retry. Pending/running bukan gagal. Ready bukan jaminan akurasi atau adapter produksi aktif.'
    Write-Host ('Dashboard: '+$url+'/')
    exit 0
} catch {
    Write-Host ('[ERROR] '+$_.Exception.Message)
    Write-Host 'Periksa menu 4 dan log startup; tidak menjalankan installer paralel.'
    exit 2
}
