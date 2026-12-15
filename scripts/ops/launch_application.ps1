param([ValidateRange(30,900)][int]$WaitSeconds = 600)
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); $OutputEncoding = [Console]::OutputEncoding } catch {}
$build = 'Rev135.76.8-patch49-hf29-postgres-source-queue-and-critical-history-recovery'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$logDir = $null
$logPath = $null
try {
    $fallbackLogDir = Join-Path $root '.dvp\logs'
    New-Item -ItemType Directory -Path $fallbackLogDir -Force -ErrorAction Stop | Out-Null
    $logPath = Join-Path $fallbackLogDir 'launcher-direct-start.log'
} catch {}

function Write-Launch([string]$Message, [ConsoleColor]$Color = [ConsoleColor]::Gray) {
    $line = '[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    try { Write-Host $line -ForegroundColor $Color } catch { Write-Host $line }
    if ($script:logPath) {
        try { [IO.File]::AppendAllText($script:logPath, $line + [Environment]::NewLine, [Text.UTF8Encoding]::new($false)) } catch {}
    }
}

function Test-DvpLockHeld([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    $stream = $null
    try {
        $stream = [IO.File]::Open($Path, 'Open', 'ReadWrite', 'None')
        return $false
    } catch [IO.IOException] {
        return $true
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
    }
}

function Get-DvpLockOwnerRoot {
    # Prefer live process metadata; older releases fall back to their process
    # record and then startup-state. Never trust a stale owner file by itself.
    $ownerPath = Join-Path $logDir 'managed-owner.json'
    if (Test-Path -LiteralPath $ownerPath) {
        try {
            $owner = Get-Content -LiteralPath $ownerPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $proc = if ($owner.pid) { Get-Process -Id ([int]$owner.pid) -ErrorAction SilentlyContinue } else { $null }
            if ($proc -and $owner.root) { return [string]$owner.root }
        } catch {}
    }
    $fallbackPath = Join-Path $logDir 'managed-fallback.json'
    if (Test-Path -LiteralPath $fallbackPath) {
        try {
            $fallback = Get-Content -LiteralPath $fallbackPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $proc = if ($fallback.pid) { Get-Process -Id ([int]$fallback.pid) -ErrorAction SilentlyContinue } else { $null }
            if ($proc -and $fallback.root) { return [string]$fallback.root }
        } catch {}
    }
    $statePath = Join-Path $logDir 'startup-state.json'
    if (Test-Path -LiteralPath $statePath) {
        try {
            $state = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($state.root) { return [string]$state.root }
        } catch {}
    }
    return $null
}

function Set-DvpExplicitOpenRequest {
    $controlPath = Join-Path $logDir 'lifecycle-control.lock'
    $control = $null
    $deadline = [DateTime]::UtcNow.AddSeconds(20)
    do {
        try { $control = [IO.File]::Open($controlPath, 'OpenOrCreate', 'ReadWrite', 'None'); break }
        catch [IO.IOException] { Start-Sleep -Milliseconds 500 }
    } while ([DateTime]::UtcNow -lt $deadline)
    if (-not $control) { throw 'Operasi STOP/START lain masih memegang lifecycle-control.lock.' }
    try {
        $stop = Join-Path $logDir 'stop.request'
        $dashboardStop = Join-Path $logDir 'dashboard.stop.request'
        $manual = Join-Path $logDir 'dashboard.manual-close.marker'
        $open = Join-Path $logDir 'dashboard.open-request.marker'
        # Explicit operator START re-arms both backend and dashboard control planes.
        # This is deliberately done even when Task Scheduler registration failed
        # and launch_application must use the local foreground fallback.
        if (Test-Path -LiteralPath $stop) { Remove-Item -LiteralPath $stop -Force }
        if (Test-Path -LiteralPath $dashboardStop) { Remove-Item -LiteralPath $dashboardStop -Force }
        if (Test-Path -LiteralPath $manual) { Remove-Item -LiteralPath $manual -Force }
        [IO.File]::WriteAllText($open, [DateTimeOffset]::UtcNow.ToString('o'), [Text.UTF8Encoding]::new($false))
    } finally { $control.Dispose() }
}

function Get-DvpHealthyBackend {
    $statePath = Join-Path $logDir 'startup-state.json'
    if (-not (Test-Path -LiteralPath $statePath)) { return $null }
    try { $state = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json }
    catch { return $null }
    if ([string]$state.root -ine $root) { return $null }
    if ([string]$state.app_version -ne $script:expectedVersion -or
        [string]$state.recovery_revision -ne $script:expectedRecovery) { return $null }
    $port = 0
    try { $port = [int]$state.port } catch { return $null }
    if ($port -lt 8000 -or $port -gt 8010) { return $null }
    try {
        $live = Invoke-RestMethod -Uri ('http://127.0.0.1:' + $port + '/api/live') -TimeoutSec 3 -ErrorAction Stop
        if ($live.app -ne 'Drone Video Platform' -or $live.status -ne 'ok' -or
            $live.version -ne $script:expectedVersion -or
            $live.installation_id -ne $state.installation_id -or
            $live.recovery_revision -ne $script:expectedRecovery -or
            $live.frontend_source_fingerprint -ne $state.frontend_source_fingerprint) { return $null }
        return $state
    } catch { return $null }
}

function Show-DvpRecentProgress {
    # Surface activity from hidden bootstrap processes in the operator CMD.
    # Avoid printing the same tail every polling cycle.
    $candidates = @(
        (Join-Path $logDir 'launcher-bootstrap.log'),
        (Join-Path $logDir 'managed-runner.stdout.log'),
        (Join-Path $logDir 'managed-runner.stderr.log'),
        (Join-Path $logDir 'direct-supervisor.stdout.log'),
        (Join-Path $logDir 'direct-supervisor.stderr.log'),
        (Join-Path $logDir 'direct-python-supervisor.stdout.log'),
        (Join-Path $logDir 'direct-python-supervisor.stderr.log'),
        (Join-Path $logDir 'startup-fatal-error.log'),
        (Join-Path $logDir 'last-startup-runner-failure.json')
    )
    $hostLog = Get-ChildItem -LiteralPath $logDir -Filter 'managed-startup-host-*.log' -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($hostLog) { $candidates += $hostLog.FullName }
    foreach ($file in $candidates) {
        if (-not (Test-Path -LiteralPath $file)) { continue }
        try {
            $tail = @(Get-Content -LiteralPath $file -Encoding UTF8 -Tail 4 -ErrorAction Stop)
            if ($tail.Count -eq 0) { continue }
            $signature = ($tail -join "`n")
            if ($script:visibleProgressSignatures[$file] -ne $signature) {
                $script:visibleProgressSignatures[$file] = $signature
                Write-Launch ('[LOG] ' + [IO.Path]::GetFileName($file) + ':') DarkGray
                foreach ($line in $tail) { if (-not [string]::IsNullOrWhiteSpace($line)) { Write-Host ('      ' + $line.Trim()) } }
            }
        } catch {}
    }
}

function Show-DvpLogTail {
    $files = @(
        (Join-Path $logDir 'launcher-bootstrap.log'),
        (Join-Path $logDir 'launcher-direct-start.log'),
        (Join-Path $logDir 'manual-start-supervisor.log'),
        (Join-Path $logDir 'managed-runner.stdout.log'),
        (Join-Path $logDir 'managed-runner.stderr.log'),
        (Join-Path $logDir 'direct-supervisor.stdout.log'),
        (Join-Path $logDir 'direct-supervisor.stderr.log'),
        (Join-Path $logDir 'direct-python-supervisor.stdout.log'),
        (Join-Path $logDir 'direct-python-supervisor.stderr.log'),
        (Join-Path $logDir 'startup-fatal-error.log'),
        (Join-Path $logDir 'last-startup-runner-failure.json')
    )
    $statePath = Join-Path $logDir 'startup-state.json'
    if (Test-Path -LiteralPath $statePath) {
        try {
            $s = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($s.log) { $files += [string]$s.log }
        } catch {}
    }
    $hostLog = Get-ChildItem -LiteralPath $logDir -Filter 'managed-startup-host-*.log' -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($hostLog) { $files += $hostLog.FullName }
    foreach ($file in ($files | Select-Object -Unique)) {
        if (Test-Path -LiteralPath $file) {
            Write-Launch ('--- log tail: ' + $file + ' ---') Yellow
            Get-Content -LiteralPath $file -Encoding UTF8 -Tail 18 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_ }
        }
    }
}

try {
    . (Join-Path $PSScriptRoot 'resolve_storage.ps1')
    Set-DvpStorageEnvironment
    . (Join-Path $PSScriptRoot 'safe_log.ps1')
    . (Join-Path $PSScriptRoot 'browser_launch.ps1')
    $logDir = $env:DVP_LOG_DIR
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    $logPath = Join-Path $logDir 'launcher-direct-start.log'
    $script:visibleProgressSignatures = @{}
    Write-Launch ('[BUILD] ' + $build + ' | ROOT=' + $root) Cyan
    Write-Launch ('[STORAGE] HOME=' + $env:DVP_HOME + ' | DATA=' + $env:DVP_DATA_DIR)

    $required = @(
        (Join-Path $root 'frontend\package.json'),
        (Join-Path $root 'frontend\package-lock.json'),
        (Join-Path $root 'backend\app\main.py'),
        (Join-Path $root 'scripts\ops\startup.py'),
        (Join-Path $PSScriptRoot 'start_managed_hidden.ps1'),
        (Join-Path $PSScriptRoot 'run_managed.ps1'),
        (Join-Path $PSScriptRoot 'run_backend_managed.ps1'),
        (Join-Path $PSScriptRoot 'dashboard_login.ps1'),
        (Join-Path $PSScriptRoot 'managed_startup_host.ps1')
    )
    foreach ($path in $required) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw ('File wajib tidak ditemukan: ' + $path) }
    }
    $package = Get-Content -LiteralPath (Join-Path $root 'frontend\package.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $script:expectedVersion = [string]$package.version
    $releaseIdentity = Get-Content -LiteralPath (Join-Path $root 'backend\app\core\release_identity.py') -Raw -Encoding UTF8
    $script:expectedRecovery = [regex]::Match($releaseIdentity, 'RECOVERY_REVISION\s*=\s*"([^"]+)"').Groups[1].Value
    if (-not $script:expectedVersion -or -not $script:expectedRecovery) { throw 'Identitas release (frontend version/recovery revision) tidak dapat dibaca.' }

    $psVersion = $PSVersionTable.PSVersion
    if ($psVersion.Major -lt 5) { throw ('PowerShell terlalu lama: ' + $psVersion) }
    Write-Launch ('[PREFLIGHT] PowerShell ' + $psVersion + '; release=' + $script:expectedVersion + '; recovery=' + $script:expectedRecovery)
    Write-Launch '[PREFLIGHT] Dependensi backend wajib dan frontend akan disiapkan otomatis oleh startup runner. Task Scheduler bukan prasyarat START.'

    $env:DVP_DISABLE_BROWSER = '0'
    $env:DVP_OPEN_BROWSER = '1'
    $env:DVP_AUTO_FRONTEND_REPAIR = '1' # startup.py is the single frontend repair owner

    # DVP_HOME/logs is shared across releases. A lock held by Patch2/Patch3 must
    # not be mistaken for this extracted folder's supervisor. Check owner metadata
    # and startup-state root before touching shared browser/STOP markers.
    $ownerLock = Join-Path $logDir 'managed-owner.lock'
    $ownerHeld = Test-DvpLockHeld $ownerLock
    if ($ownerHeld) {
        $activeRoot = Get-DvpLockOwnerRoot
        if (-not $activeRoot -or $activeRoot.TrimEnd('\') -ine $root.TrimEnd('\')) {
            $shownRoot = if ($activeRoot) { $activeRoot } else { 'tidak diketahui (lock lama tanpa metadata)' }
            Write-Launch ('[BLOCKED][OLD_SUPERVISOR] managed-owner.lock sedang dipegang oleh root lain: ' + $shownRoot) Red
            Write-Launch '[SAFE_HANDOVER] Tidak akan membunuh proses, menghapus lock, atau membuka backend versi lain secara diam-diam.' Yellow
            Write-Launch '[ACTION] Jalankan start.bat /stop dari folder paket baru ini. Tunggu sampai status menyatakan lock dilepas, lalu jalankan start.bat lagi.' Yellow
            Write-Launch ('[INFO] Data persisten tetap di: ' + $env:DVP_HOME) Gray
            Show-DvpLogTail
            exit 42
        }
        Write-Launch '[SUPERVISOR] Lock dimiliki supervisor dari root instalasi yang sama.' Yellow
    }

    Set-DvpExplicitOpenRequest
    $healthy = Get-DvpHealthyBackend
    if (-not $healthy) {
        for ($probePort = 8000; $probePort -le 8010; $probePort++) {
            try {
                $foreignLive = Invoke-RestMethod -Uri ('http://127.0.0.1:' + $probePort + '/api/live') -TimeoutSec 2 -ErrorAction Stop
                if ($foreignLive.app -eq 'Drone Video Platform' -and $foreignLive.status -eq 'ok') {
                    $modulePath = ''
                    try { $modulePath = [string]$foreignLive.admission_runtime.module_file } catch {}
                    Write-Launch ('[BLOCKED][FOREIGN_BACKEND] DVP backend lain masih aktif pada port ' + $probePort + '; loaded source=' + $modulePath) Red
                    Write-Launch '[ACTION] Jalankan stop.bat dari paket aktif ini; STOP akan menelusuri runner/root release lama dari Scheduled Task dan metadata, lalu verifikasi lock sebelum START ulang.' Yellow
                    exit 42
                }
            } catch {}
        }
    }
    if ($healthy) {
        $url = 'http://127.0.0.1:' + [int]$healthy.port + '/'
        Write-Launch ('[HEALTH] Backend yang cocok sudah aktif: ' + $url) Green
        $opened = Open-DvpDashboard -Url $url -State $healthy -Origin 'operator_start_request' -Force
        if (-not $opened) {
            Write-Launch '[BROWSER][WARN] Helper Chrome tidak mengonfirmasi pembukaan; mencoba Windows default browser.' Yellow
            try { Start-Process -FilePath $url -ErrorAction Stop | Out-Null; $opened = $true }
            catch { Write-Launch ('[BROWSER][ERROR] ' + $_.Exception.Message) Red }
        }
        if ($opened) { Write-Launch '[BROWSER][OK] Dashboard/recovery page diminta terbuka.' Green }
        else { Write-Launch ('[BROWSER][WARN] Backend sudah sehat, tetapi browser tidak berhasil dibuka otomatis. Buka URL ini manual: ' + $url) Yellow }
        exit 0
    }

    if (Test-DvpLockHeld $ownerLock) {
        Write-Launch '[SUPERVISOR] Managed supervisor root yang sama sudah berjalan; tidak membuat supervisor kedua.' Yellow
    } else {
        $starter = Join-Path $PSScriptRoot 'start_managed_hidden.ps1'
        $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        if (-not (Test-Path -LiteralPath $psExe)) { $psExe = (Get-Command powershell.exe -ErrorAction Stop).Source }
        $stdout = Join-Path $logDir 'direct-supervisor.stdout.log'
        $stderr = Join-Path $logDir 'direct-supervisor.stderr.log'
        $arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $starter + '"'
        Write-Launch '[SUPERVISOR] Menjalankan supervisor langsung secara tersembunyi; jalur START lokal tidak bergantung pada scheduler.' Cyan
        $launcherProcess = Start-Process -FilePath $psExe -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru -ErrorAction Stop
        Write-Launch ('[SUPERVISOR] Start helper PID=' + $launcherProcess.Id + '; stdout=' + $stdout)
    }

    Write-Launch '[PHASE] Bootstrap backend dimulai. Aktivitas Python/pip/npm/model akan ditampilkan dari log tersembunyi.' Cyan
    $deadline = [DateTime]::UtcNow.AddSeconds($WaitSeconds)
    $nextProgress = [DateTime]::UtcNow
    $lastState = ''
    $lastLog = ''
    while ([DateTime]::UtcNow -lt $deadline) {
        $healthy = Get-DvpHealthyBackend
        if (-not $healthy -and (Test-DvpLockHeld $ownerLock)) {
            $racingOwnerRoot = Get-DvpLockOwnerRoot
            if (-not $racingOwnerRoot -or $racingOwnerRoot.TrimEnd('\') -ine $root.TrimEnd('\')) {
                $shownRoot = if ($racingOwnerRoot) { $racingOwnerRoot } else { 'tidak diketahui' }
                Write-Launch ('[BLOCKED][OLD_SUPERVISOR] Lock saat START race dimiliki root lain: ' + $shownRoot) Red
                Write-Launch '[ACTION] Jalankan start.bat /stop, tunggu lock lama dilepas, lalu ulangi START.' Yellow
                Show-DvpLogTail
                exit 42
            }
        }
        if ($healthy) {
            $url = 'http://127.0.0.1:' + [int]$healthy.port + '/'
            Write-Launch ('[HEALTH][OK] /api/live tervalidasi: ' + $url) Green
                $opened = Open-DvpDashboard -Url $url -State $healthy -Origin 'operator_start_request' -Force
            if (-not $opened) {
                try { Start-Process -FilePath $url -ErrorAction Stop | Out-Null; $opened = $true }
                catch { Write-Launch ('[BROWSER][ERROR] Default browser gagal dibuka: ' + $_.Exception.Message) Red }
            }
            if ($opened) { Write-Launch '[BROWSER][OK] Dashboard lokal diminta terbuka.' Green }
            else { Write-Launch ('[BROWSER][WARN] Backend sehat. Buka manual: ' + $url) Yellow }
            exit 0
        }
        $statePath = Join-Path $logDir 'startup-state.json'
        if (Test-Path -LiteralPath $statePath) {
            try {
                $s = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($s.root -ieq $root) {
                    $description = [string]$s.state
                    if ($s.error) { $description += ' | ' + [string]$s.error }
                    if ($s.retry_seconds) { $description += ' | retry=' + [string]$s.retry_seconds + 's' }
                    if ($description -ne $lastState) { Write-Launch ('[PHASE] ' + $description) Yellow; $lastState = $description }
                    if ($s.log) { $lastLog = [string]$s.log }
                } elseif ($s.root) {
                    $description = 'startup-state historis dari root lain: ' + [string]$s.root + ' (bukan blocker; supervisor lock dan /api/live menentukan kepemilikan aktif)'
                    if ($description -ne $lastState) { Write-Launch ('[HISTORY][STALE_STATE] ' + $description) Yellow; $lastState = $description }
                }
            } catch { }
        }
        if ([DateTime]::UtcNow -ge $nextProgress) {
            Write-Launch ('[WAIT] Backend health pending | phase=' + $lastState + ' | supervisor active check') Cyan
            Show-DvpRecentProgress
            $nextProgress = [DateTime]::UtcNow.AddSeconds(9)
        }
        Start-Sleep -Seconds 3
    }

    if (Test-DvpLockHeld $ownerLock) {
        Write-Launch ('[PENDING] Supervisor aktif, tetapi /api/live belum siap setelah ' + $WaitSeconds + ' detik. Proses tidak dihentikan; periksa status dan log.') Yellow
        Write-Launch ('[INFO] Log directory: ' + $logDir)
        if ($lastLog) { Write-Launch ('[INFO] Startup log: ' + $lastLog) }
        Show-DvpLogTail
        exit 3
    }
    Write-Launch '[ERROR] Supervisor tidak memegang lock dan backend belum lulus /api/live. Startup berhenti sebelum readiness.' Red
    Write-Launch ('[INFO] Log directory: ' + $logDir)
    Show-DvpLogTail
    exit 2
} catch {
    Write-Launch ('[DIRECT_START_FAILED] ' + $_.Exception.Message) Red
    if ($logDir) { Show-DvpLogTail }
    else {
        Write-Launch '[INFO] Storage diagnostics read-only:' Yellow
        try { & (Join-Path $PSScriptRoot 'diagnose_storage.ps1') } catch { Write-Launch ('[DIAGNOSTIC][WARN] ' + $_.Exception.Message) Yellow }
        if ($logPath) { Write-Launch ('[INFO] Fallback log: ' + $logPath) Gray }
    }
    exit 2
}
