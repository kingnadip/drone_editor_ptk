param(
    [ValidateSet('', 'core', 'temporal_vision', 'training', 'ocr', 'local_vision', 'yolo11', 'all_safe', 'full', 'resume')]
    [string]$Profile = '',
    [switch]$StatusOnly
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PIP_NO_INPUT = '1'
$env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
$env:DVP_CLI_PROGRESS = '1'
$env:PIP_PROGRESS_BAR = 'on'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
$script:AiWorkspaceMode = 'shared'
$script:AiWorkspaceRoot = $null
$script:AiWorkspaceReason = ''
$script:ReadOnlyStatus = [bool]$StatusOnly
$script:AiLastExitCode = 0
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$backend = Join-Path $root 'backend'
$cli = Join-Path $PSScriptRoot 'ai_provision_cli.py'
$controlProbe = Join-Path $PSScriptRoot 'ai_control_probe.py'
$revisionText = Get-Content -LiteralPath (Join-Path $backend 'app\core\release_identity.py') -Raw -Encoding UTF8
$revision = [regex]::Match($revisionText, 'RECOVERY_REVISION\s*=\s*"([^"]+)"').Groups[1].Value


function Test-DvpWritablePath([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path) -or -not (Test-Path -LiteralPath $Path -PathType Container)) { return $false }
    if ($script:ReadOnlyStatus) { return $true }
    $probe = Join-Path $Path ('.dvp-ai-workspace-probe-' + $PID + '.tmp')
    try {
        [IO.File]::WriteAllText($probe, 'DVP AI workspace probe')
        Remove-Item -LiteralPath $probe -Force -ErrorAction Stop
        return $true
    } catch {
        try { Remove-Item -LiteralPath $probe -Force -ErrorAction SilentlyContinue } catch {}
        return $false
    }
}

function Initialize-DvpAiProvisioningWorkspace {
    # AI/model setup must remain usable while the main application data volume
    # is unavailable. Read the canonical anchor without repairing or rewriting it.
    Remove-Item Env:\DVP_STORAGE_OVERRIDE -ErrorAction SilentlyContinue
    $sharedReady = $false
    $reason = ''
    try {
        if ($script:ReadOnlyStatus) { Set-DvpStorageEnvironment -ReadOnly }
        else { Set-DvpStorageEnvironment }
        # `$HOME is a read-only automatic variable in Windows PowerShell (case-insensitive).
        # Never assign to `$home; use an application-specific variable instead.
        $resolvedHome = [string]$env:DVP_HOME
        $resolvedData = [string]$env:DVP_DATA_DIR
        $sharedReady = (Test-DvpWritablePath $resolvedHome) -and (Test-DvpWritablePath $resolvedData)
        if (-not $sharedReady) { $reason = 'Storage aplikasi utama tidak tersedia/ tidak dapat ditulis.' }
    } catch {
        $reason = $_.Exception.Message
        $sharedReady = $false
    }

    if ($sharedReady) {
        $script:AiWorkspaceMode = 'shared'
        $script:AiWorkspaceRoot = $env:DVP_HOME
        $env:ADT_DATA_DIR = $env:DVP_DATA_DIR
        $env:DVP_UAIP_DB = Join-Path $env:DVP_DATA_DIR 'database\uaip_control_plane.sqlite3'
        if (-not $env:DVP_LOG_DIR) { $env:DVP_LOG_DIR = Join-Path $env:DVP_HOME 'logs' }
        if (-not $env:DVP_TEMP_DIR) { $env:DVP_TEMP_DIR = Join-Path $env:DVP_HOME 'tmp' }
        if ($script:ReadOnlyStatus) { Write-Host ('[AI-WORKSPACE][READ-ONLY] Shared storage path exists: ' + $env:DVP_HOME) }
        else { Write-Host ('[AI-WORKSPACE] Shared persistent storage: ' + $env:DVP_HOME) }
    } elseif ([string]$env:DVP_PORTABLE_MODE -eq '1') {
        $script:AiWorkspaceMode = 'shared'
        $script:AiWorkspaceRoot = $env:DVP_HOME
        $env:ADT_DATA_DIR = $env:DVP_DATA_DIR
        $env:DVP_UAIP_DB = Join-Path $env:DVP_DATA_DIR 'database\uaip_control_plane.sqlite3'
        if (-not $env:DVP_LOG_DIR) { $env:DVP_LOG_DIR = Join-Path $env:DVP_HOME 'logs' }
        if (-not $env:DVP_TEMP_DIR) { $env:DVP_TEMP_DIR = Join-Path $env:DVP_HOME 'tmp' }
        Write-Host ('[AI-WORKSPACE][PORTABLE] Workspace mengikuti folder paket: ' + $env:DVP_HOME)
        if ($script:ReadOnlyStatus) { Write-Host '[AI-WORKSPACE][READ-ONLY] Workspace belum diinisialisasi; tidak membuat folder/ledger.' }
    } else {
        $base = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } elseif ($env:APPDATA) { $env:APPDATA } elseif ($env:USERPROFILE) { $env:USERPROFILE } else { $env:TEMP }
        $workspace = Join-Path $base 'DroneVideoPlatform\AI-Standalone'
        $data = Join-Path $workspace 'data'
        $script:AiWorkspaceMode = 'standalone'
        $script:AiWorkspaceRoot = $workspace
        $script:AiWorkspaceReason = $reason
        $env:DVP_STORAGE_OVERRIDE = '1'
        $env:DVP_HOME = $workspace
        $env:DVP_STORAGE_ROOT = $workspace
        $env:DVP_DATA_DIR = $data
        $env:ADT_DATA_DIR = $data
        $env:DVP_RUNTIME_ROOT = Join-Path $workspace 'runtime'
        $env:DVP_AI_RUNTIME_ROOT = Join-Path $workspace 'ai\environments'
        $env:DVP_AI_CACHE_ROOT = Join-Path $workspace 'ai\cache'
        $env:DVP_TORCH_SITE = Join-Path $workspace 'ai\torch'
        $env:DVP_TORCH_TRAINING_SITE = Join-Path $workspace 'ai\torch-training'
        $env:DVP_TRAINING_SITE = $env:DVP_TORCH_TRAINING_SITE
        $env:DVP_LOG_DIR = Join-Path $workspace 'logs'
        $env:DVP_SECRETS_DIR = Join-Path $workspace 'secrets'
        $env:DVP_TEMP_DIR = Join-Path $workspace 'tmp'
        $env:DVP_BACKUP_DIR = Join-Path $workspace 'backups'
        $env:DVP_OLLAMA_MODELS = Join-Path $workspace 'ai\ollama\models'
        $env:DVP_UAIP_DB = Join-Path $workspace 'control-plane\uaip_control_plane.sqlite3'
        $env:TEMP = $env:DVP_TEMP_DIR
        $env:TMP = $env:DVP_TEMP_DIR
        Write-Host '[AI-WORKSPACE][ISOLATED] Storage utama belum tersedia.'
        Write-Host ('[AI-WORKSPACE][ISOLATED] AI manager tetap dapat dibuka; workspace terpisah: ' + $workspace)
        Write-Host '[AI-WORKSPACE][ISOLATED] Model/cache yang diunduh di sini tidak otomatis terlihat oleh backend sampai storage utama dipulihkan.'
        if ($reason) { Write-Host ('[AI-WORKSPACE][REASON] ' + $reason) }
    }
}

Initialize-DvpAiProvisioningWorkspace

function Get-SystemPython {
    foreach ($minor in @('311','312')) {
        $local = Join-Path $env:LOCALAPPDATA ('Programs\Python\Python' + $minor + '\python.exe')
        if (Test-Path -LiteralPath $local) {
            try { & $local -c 'import sys; assert sys.version_info >= (3,11) and sys.version_info < (3,13) and sys.maxsize > 2**32' 2>$null; if ($LASTEXITCODE -eq 0) { return $local } } catch {}
        }
    }
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        foreach ($selector in @('-3.11-64','-3.12-64')) {
            try {
                $candidate = (& $pyLauncher.Source $selector -c 'import sys; print(sys.executable); assert sys.version_info >= (3,11) and sys.version_info < (3,13) and sys.maxsize > 2**32' 2>$null | Select-Object -First 1)
                if ($LASTEXITCODE -eq 0 -and $candidate -and (Test-Path -LiteralPath ([string]$candidate).Trim())) { return ([string]$candidate).Trim() }
            } catch {}
        }
    }
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($command) {
        try { & $command.Source -c 'import sys; assert sys.version_info >= (3,11) and sys.version_info < (3,13) and sys.maxsize > 2**32' 2>$null; if ($LASTEXITCODE -eq 0) { return $command.Source } } catch {}
    }
    return $null
}

function Test-AIControlPython([string]$Candidate) {
    if (-not $Candidate -or -not (Test-Path -LiteralPath $Candidate -PathType Leaf)) { return $false }
    if (-not (Test-Path -LiteralPath $controlProbe -PathType Leaf)) {
        Write-Host ('[ERROR] Skrip diagnostik control-plane tidak ditemukan: ' + $controlProbe)
        return $false
    }
    # Use a real source file rather than a PowerShell-quoted -c expression.
    # This avoids path/CWD quoting ambiguity and preserves the complete Python traceback.
    # Status-only diagnostics write transient logs under TEMP, never under the
    # persistent application workspace. The provisioning ledger is opened read-only.
    $logDir = if ($script:ReadOnlyStatus) { Join-Path $env:DVP_TEMP_DIR 'DVP-AI-diagnostics' } elseif ($env:DVP_LOG_DIR) { $env:DVP_LOG_DIR } else { Join-Path $env:DVP_TEMP_DIR 'DVP-logs' }
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $stdout = Join-Path $logDir ("ai-control-probe-$stamp.out.log")
    $stderr = Join-Path $logDir ("ai-control-probe-$stamp.err.log")
    $argumentLine = '-X utf8 "' + $controlProbe.Replace('"','\"') + '" --read-only'
    try {
        $process = Start-Process -FilePath $Candidate -ArgumentList $argumentLine -WorkingDirectory $root `
            -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
        $waited = $process.WaitForExit(90000)
        if (-not $waited) {
            try { $process.Kill() } catch {}
            try { $process.WaitForExit() } catch {}
            Write-Host '[ERROR] Probe AI control-plane melewati batas 90 detik; proses probe milik manager dihentikan.'
            Write-Host ('[DIAGNOSTIC] stdout=' + $stdout)
            Write-Host ('[DIAGNOSTIC] stderr=' + $stderr)
            return $false
        }
        # WaitForExit(timeout) signals completion, but refresh the Process object
        # before reading ExitCode; otherwise some PS 5.1 hosts expose an empty value.
        $process.WaitForExit()
        $process.Refresh()
        $exitCode = $null
        try { $exitCode = [int]$process.ExitCode } catch {}
        $stdoutText = if (Test-Path -LiteralPath $stdout) { Get-Content -LiteralPath $stdout -Raw -Encoding UTF8 -ErrorAction SilentlyContinue } else { '' }
        $stderrText = if (Test-Path -LiteralPath $stderr) { Get-Content -LiteralPath $stderr -Raw -Encoding UTF8 -ErrorAction SilentlyContinue } else { '' }
        $outputLines = @()
        if ($stdoutText) { $outputLines += ([string]$stdoutText -split '\r?\n') }
        if ($stderrText) { $outputLines += ([string]$stderrText -split '\r?\n') }
        foreach ($line in $outputLines) {
            if (-not [string]::IsNullOrWhiteSpace([string]$line)) { Write-Host ([string]$line) }
        }
        if ($null -eq $exitCode) {
            Write-Host '[ERROR] Exit code proses control-plane tidak dapat dibaca setelah proses selesai.'
        } elseif ($exitCode -eq 0 -and $stdoutText -match 'DVP_AI_CONTROL_PYTHON_OK') {
            Write-Host '[OK] Control-plane probe selesai; exit_code=0; success marker tervalidasi.'
            return $true
        } else {
            Write-Host ('[ERROR] Control-plane Python exit code: ' + $exitCode)
            if ($exitCode -eq 0) { Write-Host '[ERROR] Probe keluar dengan kode 0 tetapi success marker tidak ditemukan.' }
        }
        Write-Host ('[DIAGNOSTIC] stdout=' + $stdout)
        Write-Host ('[DIAGNOSTIC] stderr=' + $stderr)
        return $false
    } catch {
        Write-Host ('[ERROR] Probe Python tidak dapat dijalankan: ' + $_.Exception.Message)
        Write-Host ('[DIAGNOSTIC] stdout=' + $stdout)
        Write-Host ('[DIAGNOSTIC] stderr=' + $stderr)
        return $false
    }
}
function Get-AIManagerPython {
    # Isolated control-plane interpreter: this manager must NEVER touch the shared backend virtual environment.
    $systemPython = Get-SystemPython
    if (-not $systemPython -and $script:ReadOnlyStatus) {
        throw 'Python control-plane 3.11/3.12 x64 belum tersedia. Menu status bersifat read-only dan tidak memasang Python; gunakan menu 3 untuk bootstrap runtime AI.'
    }
    if (-not $systemPython) {
        $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
        if ($winget) {
            Write-Host '[INFO] Python 3.11 x64 belum ditemukan; memasang interpreter control-plane secara per-user.'
            $wingetArgs = @('install','--id','Python.Python.3.11','--exact','--scope','user','--accept-package-agreements','--accept-source-agreements','--disable-interactivity')
            # Keep WinGet's native transfer/install progress visible in the operator CMD.
            $proc = Start-Process -FilePath $winget.Source -ArgumentList $wingetArgs -PassThru -NoNewWindow
            $startedAt = [DateTime]::UtcNow
            $nextNotice = $startedAt.AddSeconds(5)
            while (-not $proc.HasExited) {
                $systemPython = Get-SystemPython
                if ($systemPython) { break }
                if ([DateTime]::UtcNow -ge $nextNotice) {
                    $elapsed = [int]([DateTime]::UtcNow - $startedAt).TotalSeconds
                    Write-Host ('[WAIT] WinGet memasang Python control-plane; berjalan ' + $elapsed + ' detik. Menu tetap tidak menyentuh backend-venv.')
                    $nextNotice = [DateTime]::UtcNow.AddSeconds(10)
                }
                Start-Sleep -Seconds 2
                try { $proc.Refresh() } catch {}
            }
            if ($proc.HasExited) { $proc.Refresh(); Write-Host ('[INFO] WinGet control-plane Python selesai dengan kode ' + $proc.ExitCode) }
            $systemPython = Get-SystemPython
        }
    }
    if (-not $systemPython) { throw 'Python control-plane 3.11/3.12 x64 tidak ditemukan. Instal Python 3.11 x64 atau 3.12 x64, lalu jalankan SETUP_AI_STACK.bat kembali.' }
    if (-not (Test-AIControlPython $systemPython)) {
        $diagnosticRoot = if ($script:ReadOnlyStatus) { Join-Path $env:TEMP 'DVP-AI-diagnostics' } else { $env:DVP_LOG_DIR }
        throw ('Python control-plane ditemukan, tetapi probe/import CLI lokal gagal. Lihat log ai-control-probe di ' + $diagnosticRoot + '. Backend venv tidak disentuh.')
    }
    Write-Host ('[OK] AI Manager memakai interpreter control-plane terpisah: ' + $systemPython)
    Write-Host '[SAFE] Tidak membaca, memindahkan, memasang, atau mengunci backend-venv.'
    return $systemPython
}

function Invoke-LocalProfile([string]$SelectedProfile, [bool]$AckAgpl) {
    if ($script:AiWorkspaceMode -eq 'standalone') {
        Write-Host ''
        Write-Host '[PERINGATAN] Storage utama belum tersedia. Komponen AI akan disimpan pada workspace terpisah dan tidak otomatis terintegrasi dengan backend sampai storage utama dipulihkan.'
        Write-Host ('Lokasi: ' + $script:AiWorkspaceRoot)
        $confirmation = Read-Host 'Ketik GUNAKAN-LOKASI-TERPISAH untuk melanjutkan provisioning di lokasi ini'
        if ($confirmation -cne 'GUNAKAN-LOKASI-TERPISAH') { Write-Host '[DIBATALKAN] Tidak ada komponen yang diunduh atau dipasang.'; $script:AiLastExitCode = 4; return }
    }
    $py = Get-AIManagerPython
    Write-Host ''
    Write-Host ('[DIRECT] Profil ' + $SelectedProfile + ' dijalankan lokal; tidak menunggu API/backend.')
    $arguments = @($cli, '--profile', $SelectedProfile)
    if ($AckAgpl) { $arguments += '--ack-agpl' }
    Push-Location $root
    try { & $py @arguments; $code = [int]$LASTEXITCODE }
    finally { Pop-Location }
    if ($code -eq 0) { Write-Host '[OK] Profil diproses; status/hasil disimpan pada database UAIP lokal.' }
    elseif ($code -eq 2) { Write-Host '[WARN] Sebagian komponen gagal atau menunggu kebijakan/resource/jaringan. Progress dan cache tetap disimpan untuk retry.' }
    else { Write-Host ('[INFO] Installer berhenti dengan kode ' + $code) }
    $script:AiLastExitCode = $code
}

function Show-LocalStatus {
    $py = Get-AIManagerPython
    Push-Location $root
    try { & $py $cli --status-only; $code = [int]$LASTEXITCODE }
    finally { Pop-Location }
    $script:AiLastExitCode = $code
}

function Invoke-DatasetManager([string]$Action) {
    if ($script:AiWorkspaceMode -ne 'shared') {
        Write-Host '[BLOCKED] Dataset Manager memerlukan shared persistent storage agar hasil download terlihat oleh backend/frontend setelah aplikasi dipasang.' -ForegroundColor Yellow
        Write-Host ('[BLOCKED] Workspace AI saat ini terisolasi: ' + $script:AiWorkspaceRoot)
        Write-Host '[ACTION] Pulihkan/pasang storage utama, jalankan ulang SETUP_AI_STACK.bat, lalu pilih menu 4.'
        $script:AiLastExitCode = 3
        return
    }
    $py = Get-AIManagerPython
    $datasetCli = Join-Path $root 'scripts\dataset_manager_cli.py'
    if (-not (Test-Path -LiteralPath $datasetCli -PathType Leaf)) { throw ('Dataset Manager CLI tidak ditemukan: ' + $datasetCli) }
    Write-Host ''
    Write-Host ('[DATASET] Menjalankan ' + $Action + ' secara lokal; backend/frontend tidak diperlukan untuk operasi CMD ini.')
    Push-Location $root
    try { & $py $datasetCli $Action; $code = [int]$LASTEXITCODE }
    finally { Pop-Location }
    $script:AiLastExitCode = $code
    if ($code -eq 0) { Write-Host '[OK] Operasi Dataset Manager selesai.' }
    else { Write-Host ('[WARN] Dataset Manager berhenti dengan kode ' + $code + '. Periksa pesan di atas dan ulangi setelah perbaikan.') }
}

try {
    if ($StatusOnly) { Show-LocalStatus; exit $script:AiLastExitCode }
    if ($Profile) {
        $ack = $false
        if ($Profile -in @('yolo11','full')) {
            Write-Host 'PERINGATAN LISENSI: profil ini mencakup komponen AGPL-3.0. Penuhi kewajiban lisensi/source/network-use yang berlaku.'
            $answer = Read-Host 'Ketik SETUJU-AGPL untuk mencatat persetujuan eksplisit'
            if ($answer -cne 'SETUJU-AGPL') { Write-Host '[DIBATALKAN] Persetujuan AGPL tidak diberikan.'; exit 4 }
            $ack = $true
        }
        Invoke-LocalProfile $Profile $ack
        exit $script:AiLastExitCode
    }

    while ($true) {
        Clear-Host
        Write-Host '============================================================'
        Write-Host ' DRONE VIDEO PLATFORM - AI / MODEL / FRAMEWORK MANAGER'
        Write-Host (' ' + $revision + ' · Persistent provisioning · CPU/RAM aware · DIRECT LOCAL')
        Write-Host '============================================================'
        Write-Host ' Installer mandiri: tidak menunggu backend, API, frontend, atau dashboard; backend-venv tidak pernah disentuh.'
        Write-Host ' Dependency aplikasi inti disiapkan oleh START; menu ini hanya untuk model/AI besar.'
        Write-Host ' Satu pilihan menjalankan semua komponen dalam kelompok berurutan; komponen READY dilewati.'
        Write-Host ' read_only=true pada probe hanya berarti pemeriksaan awal read-only; provisioning terpilih tetap menyimpan checkpoint/status ke UAIP ledger.'
        Write-Host (' Workspace: ' + $script:AiWorkspaceMode + ' | root=' + $script:AiWorkspaceRoot)
        Write-Host ''
        Write-Host ' 1. Instal komponen AI non-AGPL (model/framework; hanya metadata anotasi COCO tanpa image, bukan dataset drone besar)'
        Write-Host ' 2. Lanjutkan/retry SEMUA komponen yang belum READY'
        Write-Host ' 3. Instal komponen CORE detector/inference (RT-DETRv4-S, YOLOX-S, ONNX/OpenVINO)'
        Write-Host ' A. Komponen AGPL (YOLO11 saja atau seluruh manifest; perlu persetujuan)'
        Write-Host ' 4. Download / lanjutkan dataset drone · verifikasi · ekstrak · registrasi · katalog/storage (batas 10 GB per dataset)'
        Write-Host ' 5. Analisis · persiapan dataset · training RT-DETRv4-S (jika memenuhi syarat)'
        Write-Host ' S. Status dan verifikasi lokal'
        Write-Host ' 0. Keluar'
        Write-Host ''
        $choice = (Read-Host 'Pilih [1, 2, 3, A, 4, 5, S, 0]').Trim().ToUpperInvariant()
        switch ($choice) {
            '1' {
                Invoke-LocalProfile 'all_safe' $false
                Write-Host ('[AI] Hasil proses: exit_code=' + $script:AiLastExitCode)
                Start-Sleep -Seconds 2
            }
            '2' {
                Invoke-LocalProfile 'resume' $false
                Write-Host ('[AI] Hasil retry: exit_code=' + $script:AiLastExitCode)
                Start-Sleep -Seconds 2
            }
            '3' {
                Invoke-LocalProfile 'core' $false
                Write-Host ('[AI] Hasil CORE: exit_code=' + $script:AiLastExitCode)
                Start-Sleep -Seconds 2
            }
            'A' {
                Write-Host 'Pilih cakupan AGPL: Y = YOLO11 saja; F = seluruh manifest termasuk AGPL; selain itu batal.'
                $scope = (Read-Host 'Cakupan [Y/F]').Trim().ToUpperInvariant()
                if ($scope -in @('Y','F')) {
                    Write-Host 'AGPL-3.0: tinjau kewajiban lisensi, source distribution, dan network-use sebelum melanjutkan.'
                    $answer = Read-Host 'Ketik SETUJU-AGPL untuk mencatat persetujuan eksplisit'
                    if ($answer -ceq 'SETUJU-AGPL') {
                        $selected = if ($scope -eq 'Y') { 'yolo11' } else { 'full' }
                        Invoke-LocalProfile $selected $true
                        Write-Host ('[AI] Hasil proses AGPL: exit_code=' + $script:AiLastExitCode)
                    } else {
                        Write-Host '[DIBATALKAN] Persetujuan AGPL tidak diberikan.'
                        $script:AiLastExitCode = 4
                    }
                } else {
                    Write-Host '[DIBATALKAN] Tidak ada komponen AGPL yang dipilih.'
                    $script:AiLastExitCode = 4
                }
                Start-Sleep -Seconds 2
            }
            '4' {
                Invoke-DatasetManager '4'
                Start-Sleep -Seconds 2
            }
            '5' {
                Invoke-DatasetManager '5'
                Start-Sleep -Seconds 2
            }
            'S' {
                Show-LocalStatus
                Start-Sleep -Seconds 2
            }
            '0' { break }
            default { Write-Host 'Pilihan tidak dikenal.'; Start-Sleep -Seconds 1 }
        }
        if ($choice -eq '0') { break }
    }
    exit 0
} catch {
    Write-Host ('[ERROR] ' + $_.Exception.Message)
    Write-Host 'Tidak ada backend/API yang dijalankan oleh AI Manager. Periksa path runtime, log, resource, dan koneksi HTTPS.'
    exit 2
}
