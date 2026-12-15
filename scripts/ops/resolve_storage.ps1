# Shared PowerShell resolver. Dot-source, then call Set-DvpStorageEnvironment.
# A per-user anchor pins the selected storage root across releases and logons.
# If the pinned volume becomes unavailable, fail closed instead of silently
# switching to a fresh empty database on another drive.

function Get-DvpStorageAnchorPath {
    $base = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } elseif ($env:APPDATA) { $env:APPDATA } else { $null }
    if (-not $base) { return $null }
    return (Join-Path $base 'DroneVideoPlatform\storage-location.json')
}

function Get-DvpIntegrityAnchorPath {
    $base = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } elseif ($env:APPDATA) { $env:APPDATA } else { $null }
    if (-not $base) { return $null }
    return (Join-Path $base 'DroneVideoPlatform\storage-integrity-anchor.json')
}

function Get-DvpFullPathKey([string]$Value) {
    if ([string]::IsNullOrWhiteSpace($Value)) { return '' }
    try { return [IO.Path]::GetFullPath($Value).TrimEnd([char[]]@([char]92)).ToLowerInvariant() }
    catch { return $Value.TrimEnd([char[]]@([char]92)).ToLowerInvariant() }
}

function Test-DvpSqliteHeader([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    $stream = $null
    try {
        $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
        $buffer = New-Object byte[] 16
        $read = $stream.Read($buffer, 0, 16)
        $expected = [byte[]](83,81,76,105,116,101,32,102,111,114,109,97,116,32,51,0)
        if ($read -ne 16) { return $false }
        for ($i = 0; $i -lt 16; $i++) { if ($buffer[$i] -ne $expected[$i]) { return $false } }
        return $true
    } catch { return $false }
    finally { if ($null -ne $stream) { $stream.Dispose() } }
}

function Get-DvpDiscoveredStorageRoots([string]$PinnedHome, [string]$AppRoot) {
    # Bounded, targeted discovery: search only DVP-owned roots for the exact
    # application database name. Never crawl an entire volume or model/media cache.
    $scanRoots = New-Object System.Collections.Generic.List[string]
    $scanSeen = @{}
    $addScan = {
        param([string]$Value)
        if ([string]::IsNullOrWhiteSpace($Value)) { return }
        try {
            $full = [IO.Path]::GetFullPath($Value)
            $key = Get-DvpFullPathKey $full
            if (-not $scanSeen.ContainsKey($key) -and (Test-Path -LiteralPath $full -PathType Container)) {
                $scanSeen[$key] = $true
                $scanRoots.Add($full)
            }
        } catch {}
    }
    if (Test-Path -LiteralPath 'D:\DVP' -PathType Container) { & $addScan 'D:\DVP' }
    if ($PinnedHome) { & $addScan $PinnedHome }
    if ($env:LOCALAPPDATA) { & $addScan (Join-Path $env:LOCALAPPDATA 'DroneVideoPlatform') }
    if ($env:APPDATA) { & $addScan (Join-Path $env:APPDATA 'DroneVideoPlatform') }
    if ($AppRoot) {
        & $addScan $AppRoot
        try {
            $parent = Split-Path -Parent $AppRoot
            foreach ($sibling in @(Get-ChildItem -LiteralPath $parent -Directory -Filter 'DroneVideoPlatform_*' -ErrorAction SilentlyContinue)) {
                & $addScan $sibling.FullName
                foreach ($nested in @(Get-ChildItem -LiteralPath $sibling.FullName -Directory -Filter 'DroneVideoPlatform_*' -ErrorAction SilentlyContinue)) {
                    & $addScan $nested.FullName
                }
            }
        } catch {}
    }

    $found = New-Object System.Collections.Generic.List[string]
    $queue = New-Object System.Collections.Queue
    foreach ($scanRoot in $scanRoots) { $queue.Enqueue([pscustomobject]@{ Path=$scanRoot; Depth=0 }) }
    $visited = @{}
    $skipNames = @{}
    foreach ($name in @('node_modules','.git','.venv','venv','runtime','ai','cache','caches','models','logs','tmp','temp','dist','build','__pycache__','media','videos','downloads','exports','backup','backups','archive','archives')) { $skipNames[$name] = $true }
    $maxDirectories = 2500
    $maxDepth = 6
    $scanClock = [Diagnostics.Stopwatch]::StartNew()
    while ($queue.Count -gt 0 -and $visited.Count -lt $maxDirectories -and $scanClock.Elapsed.TotalSeconds -lt 12) {
        $item = $queue.Dequeue()
        $path = [string]$item.Path
        $key = Get-DvpFullPathKey $path
        if ($visited.ContainsKey($key)) { continue }
        $visited[$key] = $true
        try {
            $dirInfo = Get-Item -LiteralPath $path -Force -ErrorAction Stop
            if (($dirInfo.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
        } catch { continue }

        foreach ($databaseFile in @(Get-ChildItem -LiteralPath $path -Filter 'ai_drone_trimmer.db' -File -Force -ErrorAction SilentlyContinue)) {
            $databaseFolder = Split-Path -Parent $databaseFile.FullName
            if ([IO.Path]::GetFileName($databaseFolder) -ieq 'database') {
                $dataRoot = Split-Path -Parent $databaseFolder
                if ($dataRoot) { $found.Add([IO.Path]::GetFullPath($dataRoot)) }
            }
        }
        if ([int]$item.Depth -ge $maxDepth) { continue }
        foreach ($child in @(Get-ChildItem -LiteralPath $path -Directory -Force -ErrorAction SilentlyContinue)) {
            if ($skipNames.ContainsKey($child.Name.ToLowerInvariant())) { continue }
            if (($child.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
            $queue.Enqueue([pscustomobject]@{ Path=$child.FullName; Depth=([int]$item.Depth + 1) })
            if ($visited.Count + $queue.Count -ge ($maxDirectories * 2)) { break }
        }
    }
    $scanClock.Stop()
    $script:DvpStorageScanDirectoryCount = $visited.Count
    $script:DvpStorageScanElapsedSeconds = [Math]::Round($scanClock.Elapsed.TotalSeconds, 2)
    return @($found.ToArray() | Select-Object -Unique)
}

function Get-DvpStorageRecoveryCandidates([string]$PinnedData, [string]$AppRoot, $Anchor) {
    $roots = New-Object System.Collections.Generic.List[string]
    $seen = @{}
    $add = {
        param([string]$Value)
        if ([string]::IsNullOrWhiteSpace($Value)) { return }
        try {
            $full = [IO.Path]::GetFullPath($Value)
            $key = Get-DvpFullPathKey $full
            if (-not $seen.ContainsKey($key)) { $seen[$key] = $true; $roots.Add($full) }
        } catch {}
    }

    if ($Anchor -and $Anchor.home) {
        & $add (Join-Path ([string]$Anchor.home) 'data')
        & $add ([string]$Anchor.home)
    }
    & $add 'D:\DVP\data'
    & $add 'D:\DVP\Users\default\data'
    if ($env:LOCALAPPDATA) {
        & $add (Join-Path $env:LOCALAPPDATA 'DVP\data')
        & $add (Join-Path $env:LOCALAPPDATA 'DroneVideoPlatform\data')
    }
    if ($env:APPDATA) { & $add (Join-Path $env:APPDATA 'DVP\data') }
    if ($AppRoot) {
        & $add (Join-Path $AppRoot 'data')
        & $add (Join-Path $AppRoot '.dvp\data')
        & $add (Join-Path $AppRoot 'backend\data')
        try {
            $parent = Split-Path -Parent $AppRoot
            foreach ($sibling in @(Get-ChildItem -LiteralPath $parent -Directory -Filter 'DroneVideoPlatform_*' -ErrorAction SilentlyContinue)) {
                & $add (Join-Path $sibling.FullName 'data')
                & $add (Join-Path $sibling.FullName '.dvp\data')
                & $add (Join-Path $sibling.FullName 'backend\data')
            }
        } catch {}
    }
    $usersRoot = 'D:\DVP\Users'
    if (Test-Path -LiteralPath $usersRoot -PathType Container) {
        foreach ($userFolder in @(Get-ChildItem -LiteralPath $usersRoot -Directory -Force -ErrorAction SilentlyContinue)) {
            & $add (Join-Path $userFolder.FullName 'data')
            & $add $userFolder.FullName
        }
    }
    if ($env:DVP_STORAGE_CANDIDATE_ROOTS) {
        foreach ($candidate in ([string]$env:DVP_STORAGE_CANDIDATE_ROOTS -split ';')) { & $add $candidate.Trim() }
    }

    # Also discover a uniquely relocated database under bounded DVP-owned roots.
    # This handles a renamed/moved data folder without searching the whole D: drive.
    $pinnedHome = if ($Anchor -and $Anchor.home) { [string]$Anchor.home } else { $null }
    foreach ($discoveredRoot in @(Get-DvpDiscoveredStorageRoots -PinnedHome $pinnedHome -AppRoot $AppRoot)) { & $add $discoveredRoot }

    $integrityAnchorPath = Get-DvpIntegrityAnchorPath
    $globalIntegrity = $null
    if ($integrityAnchorPath -and (Test-Path -LiteralPath $integrityAnchorPath -PathType Leaf)) {
        try { $globalIntegrity = Get-Content -LiteralPath $integrityAnchorPath -Raw -Encoding UTF8 | ConvertFrom-Json }
        catch { throw ('Storage integrity anchor tidak dapat dibaca; tidak melakukan re-pin otomatis: ' + $_.Exception.Message) }
    }
    $results = New-Object System.Collections.Generic.List[object]
    foreach ($dataRoot in $roots) {
        if ((Get-DvpFullPathKey $dataRoot) -eq (Get-DvpFullPathKey $PinnedData)) { continue }
        $database = Join-Path $dataRoot 'database\ai_drone_trimmer.db'
        if (-not (Test-DvpSqliteHeader $database)) { continue }
        $markerPath = Join-Path $dataRoot 'maintenance\storage-integrity.json'
        $marker = $null
        $markerMatchesPinnedOrigin = $false
        if (Test-Path -LiteralPath $markerPath -PathType Leaf) {
            try { $marker = Get-Content -LiteralPath $markerPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { continue }
            $markerMatchesCandidate = ((Get-DvpFullPathKey ([string]$marker.data_root)) -eq (Get-DvpFullPathKey $dataRoot) -and
                (Get-DvpFullPathKey ([string]$marker.database_path)) -eq (Get-DvpFullPathKey $database))
            $markerMatchesPinnedOrigin = ((Get-DvpFullPathKey ([string]$marker.data_root)) -eq (Get-DvpFullPathKey $PinnedData) -and
                (Get-DvpFullPathKey ([string]$marker.database_path)) -eq (Get-DvpFullPathKey (Join-Path $PinnedData 'database\ai_drone_trimmer.db')))
            if (-not $markerMatchesCandidate -and -not $markerMatchesPinnedOrigin) { continue }
        }
        $globalMatches = $false
        if ($globalIntegrity) {
            $globalMatches = ((Get-DvpFullPathKey ([string]$globalIntegrity.data_root)) -eq (Get-DvpFullPathKey $dataRoot) -and
                (Get-DvpFullPathKey ([string]$globalIntegrity.database_path)) -eq (Get-DvpFullPathKey $database))
            $globalMatchesPinnedOrigin = ((Get-DvpFullPathKey ([string]$globalIntegrity.data_root)) -eq (Get-DvpFullPathKey $PinnedData) -and
                (Get-DvpFullPathKey ([string]$globalIntegrity.database_path)) -eq (Get-DvpFullPathKey (Join-Path $PinnedData 'database\ai_drone_trimmer.db')))
            if (-not $globalMatches -and -not $globalMatchesPinnedOrigin -and -not $markerMatchesPinnedOrigin) { continue }
        }
        $candidateHome = if ([IO.Path]::GetFileName($dataRoot).Equals('data', [StringComparison]::OrdinalIgnoreCase)) { Split-Path -Parent $dataRoot } else { $dataRoot }
        $results.Add([pscustomobject]@{ Home=$candidateHome; Data=$dataRoot; Database=$database; Marker=$marker; MarkerPath=$markerPath; GlobalMatches=$globalMatches })
    }
    return @($results.ToArray())
}

function Repair-DvpStorageAnchorIfUnique([string]$AnchorPath, $Anchor, [string]$AppRoot) {
    if (-not $AnchorPath -or -not $Anchor) { return $false }
    $pinnedHome = [string]$Anchor.home
    $pinnedData = if ($Anchor.data) { [string]$Anchor.data } else { Join-Path $pinnedHome 'data' }
    $pinnedDatabase = Join-Path $pinnedData 'database\ai_drone_trimmer.db'
    $markerPath = Join-Path $pinnedData 'maintenance\storage-integrity.json'
    $globalAnchorPath = Get-DvpIntegrityAnchorPath
    $hasIntegrityPin = (Test-Path -LiteralPath $markerPath -PathType Leaf) -or ($globalAnchorPath -and (Test-Path -LiteralPath $globalAnchorPath -PathType Leaf))
    $pinnedFolderExists = Test-Path -LiteralPath $pinnedData -PathType Container
    $pinnedDbValid = Test-DvpSqliteHeader $pinnedDatabase
    if ($pinnedFolderExists -and $pinnedDbValid) { return $false }
    # An uninitialized first install may have an empty data directory. Still
    # search for a unique prior DVP database first; only allow first-install
    # bootstrap when no prior candidate and no integrity pin exist.
    $emptyFirstInstall = ($pinnedFolderExists -and -not $hasIntegrityPin -and -not (Test-Path -LiteralPath $pinnedDatabase))

    $candidates = @(Get-DvpStorageRecoveryCandidates -PinnedData $pinnedData -AppRoot $AppRoot -Anchor $Anchor)
    if ($candidates.Count -eq 0) {
        if ($emptyFirstInstall) { return $false }
        throw ('Storage pin tidak tersedia: ' + $pinnedData + '. Tidak ditemukan database SQLite DVP lama yang dapat diverifikasi pada lokasi standar. Tidak ada folder/database baru yang dibuat. Periksa start.bat /status dan pulihkan folder/database atau backup asli.')
    }
    if ($candidates.Count -gt 1) {
        $paths = (($candidates | ForEach-Object { $_.Database }) -join '; ')
        throw ('Storage pin tidak tersedia: ' + $pinnedData + '. Ditemukan beberapa database kandidat sehingga pemilihan otomatis tidak aman: ' + $paths + '. Tidak ada anchor atau database yang diubah.')
    }

    $candidate = $candidates[0]
    $stamp = [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss')
    $anchorBackup = $AnchorPath + '.before-recovery-' + $stamp + '.bak'
    Copy-Item -LiteralPath $AnchorPath -Destination $anchorBackup -ErrorAction Stop
    $payload = [ordered]@{
        schema = 1
        home = if (Test-Path -LiteralPath $pinnedHome -PathType Container) { [IO.Path]::GetFullPath($pinnedHome) } else { [IO.Path]::GetFullPath([string]$candidate.Home) }
        data = [IO.Path]::GetFullPath([string]$candidate.Data)
        pinned_at = [DateTimeOffset]::UtcNow.ToString('o')
        recovery = 'unique_verified_sqlite_candidate'
        previous_data = $pinnedData
    }
    $anchorTemp = $AnchorPath + '.' + $PID + '.recovery.tmp'
    $anchorJson = $payload | ConvertTo-Json -Depth 5
    [IO.File]::WriteAllText($anchorTemp, $anchorJson, ([Text.UTF8Encoding]::new($false)))

    $globalBackup = $null
    $globalTemp = $null
    $markerBackup = $null
    $markerTemp = $null
    $markerPayload = $candidate.Marker
    if ($markerPayload -and (
        (Get-DvpFullPathKey ([string]$markerPayload.data_root)) -ne (Get-DvpFullPathKey ([string]$candidate.Data)) -or
        (Get-DvpFullPathKey ([string]$markerPayload.database_path)) -ne (Get-DvpFullPathKey ([string]$candidate.Database)))) {
        # The marker may still identify the original pinned path after a folder
        # was moved. Preserve its original bytes before updating path metadata.
        $markerBackup = $candidate.MarkerPath + '.before-recovery-' + $stamp + '.bak'
        Copy-Item -LiteralPath $candidate.MarkerPath -Destination $markerBackup -ErrorAction Stop
        $markerPayload.data_root = [IO.Path]::GetFullPath([string]$candidate.Data)
        $markerPayload.database_path = [IO.Path]::GetFullPath([string]$candidate.Database)
        $markerTemp = $candidate.MarkerPath + '.' + $PID + '.recovery.tmp'
        [IO.File]::WriteAllText($markerTemp, ($markerPayload | ConvertTo-Json -Depth 8), ([Text.UTF8Encoding]::new($false)))
    }
    if ($globalAnchorPath -and (Test-Path -LiteralPath $globalAnchorPath -PathType Leaf) -and -not $candidate.GlobalMatches) {
        $globalBackup = $globalAnchorPath + '.before-recovery-' + $stamp + '.bak'
        Copy-Item -LiteralPath $globalAnchorPath -Destination $globalBackup -ErrorAction Stop
        $globalTemp = $globalAnchorPath + '.' + $PID + '.recovery.tmp'
        if (-not $markerPayload) { $markerPayload = Get-Content -LiteralPath $globalAnchorPath -Raw -Encoding UTF8 | ConvertFrom-Json }
        if ($markerPayload.PSObject.Properties['data_root']) { $markerPayload.data_root = [IO.Path]::GetFullPath([string]$candidate.Data) }
        if ($markerPayload.PSObject.Properties['database_path']) { $markerPayload.database_path = [IO.Path]::GetFullPath([string]$candidate.Database) }
        [IO.File]::WriteAllText($globalTemp, ($markerPayload | ConvertTo-Json -Depth 8), ([Text.UTF8Encoding]::new($false)))
    }
    try {
        if ($markerTemp) { Move-Item -LiteralPath $markerTemp -Destination $candidate.MarkerPath -Force -ErrorAction Stop }
        if ($globalTemp) { Move-Item -LiteralPath $globalTemp -Destination $globalAnchorPath -Force -ErrorAction Stop }
        Move-Item -LiteralPath $anchorTemp -Destination $AnchorPath -Force -ErrorAction Stop
    } catch {
        if ($markerBackup -and (Test-Path -LiteralPath $markerBackup)) { Copy-Item -LiteralPath $markerBackup -Destination $candidate.MarkerPath -Force -ErrorAction SilentlyContinue }
        if ($globalBackup -and (Test-Path -LiteralPath $globalBackup)) { Copy-Item -LiteralPath $globalBackup -Destination $globalAnchorPath -Force -ErrorAction SilentlyContinue }
        throw ('Pemulihan anchor gagal; backup anchor asli tersedia: ' + $anchorBackup + '. ' + $_.Exception.Message)
    } finally {
        foreach ($temporaryPath in @($anchorTemp,$globalTemp,$markerTemp)) { if ($temporaryPath -and (Test-Path -LiteralPath $temporaryPath)) { Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue } }
    }
    Write-Host ('[STORAGE][RECOVERED] Lokasi lama tidak tersedia. Anchor dipulihkan ke satu database SQLite dengan header valid: ' + $candidate.Database)
    Write-Host ('[STORAGE][BACKUP] Anchor sebelumnya: ' + $anchorBackup)
    return $true
}

function Set-DvpStorageEnvironment([switch]$ReadOnly) {
    # Rev135.76.7 HF18 portable mode: every DVP-managed mutable path is relative to
    # this extracted release. The old per-user AppData anchor is deliberately
    # ignored; it is read only by portable_workspace.py for one-time archival.
    $portableRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
    $portableMarker = Join-Path $portableRoot 'DVP_PORTABLE_MODE.json'
    if (Test-Path -LiteralPath $portableMarker -PathType Leaf) {
        $homePath = Join-Path $portableRoot '.dvp'
        $dataPath = Join-Path $homePath 'data'
        $env:DVP_PORTABLE_MODE = '1'
        $env:DVP_PORTABLE_ROOT = $portableRoot
        $env:DVP_HOME = $homePath
        $env:DVP_STORAGE_ROOT = $homePath
        $env:DVP_DATA_DIR = $dataPath
        $env:ADT_DATA_DIR = $dataPath
        $env:DVP_RUNTIME_ROOT = Join-Path $homePath 'runtime'
        $env:DVP_PYTHON_ENV = Join-Path $env:DVP_RUNTIME_ROOT 'backend-venv'
        $env:DVP_AI_RUNTIME_ROOT = Join-Path $homePath 'ai\environments'
        $env:DVP_AI_CACHE_ROOT = Join-Path $homePath 'ai\cache'
        $env:DVP_TORCH_SITE = Join-Path $homePath 'ai\torch'
        $env:DVP_TORCH_TRAINING_SITE = Join-Path $homePath 'ai\torch-training'
        $env:DVP_TRAINING_SITE = $env:DVP_TORCH_TRAINING_SITE
        $env:DVP_LOG_DIR = Join-Path $homePath 'logs'
        $env:DVP_SECRETS_DIR = Join-Path $homePath 'secrets'
        $env:DVP_TEMP_DIR = Join-Path $homePath 'tmp'
        $env:DVP_BACKUP_DIR = Join-Path $homePath 'backups'
        $env:DVP_OLLAMA_MODELS = Join-Path $homePath 'ai\ollama\models'
        $env:DVP_UAIP_DB = Join-Path $dataPath 'database\uaip_control_plane.sqlite3'
        $env:TEMP = $env:DVP_TEMP_DIR
        $env:TMP = $env:DVP_TEMP_DIR
        if (-not $ReadOnly) {
            foreach ($path in @($homePath,$dataPath,$env:DVP_RUNTIME_ROOT,$env:DVP_AI_RUNTIME_ROOT,
                $env:DVP_AI_CACHE_ROOT,$env:DVP_TORCH_SITE,$env:DVP_TORCH_TRAINING_SITE,
                $env:DVP_LOG_DIR,$env:DVP_SECRETS_DIR,$env:DVP_TEMP_DIR,$env:DVP_BACKUP_DIR,$env:DVP_OLLAMA_MODELS)) {
                New-Item -ItemType Directory -Path $path -Force -ErrorAction Stop | Out-Null
            }
            $probe = Join-Path $homePath ('.dvp-portable-probe-' + $PID + '.tmp')
            [IO.File]::WriteAllText($probe,'DVP portable storage probe')
            Remove-Item -LiteralPath $probe -Force -ErrorAction Stop
        }
        return
    }
    $appRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
    # Always choose a stable per-user anchor destination, even on first run.
    # The previous resolver only assigned $anchorPath when the file already
    # existed, so initial installs never created the pin and later restarts
    # could silently choose a different data root.
    $anchorPath = $null
    if ($env:LOCALAPPDATA) {
        $anchorPath = Join-Path $env:LOCALAPPDATA 'DroneVideoPlatform\storage-location.json'
    } elseif ($env:APPDATA) {
        $anchorPath = Join-Path $env:APPDATA 'DroneVideoPlatform\storage-location.json'
    }
    $overrideRequested = ([string]$env:DVP_STORAGE_OVERRIDE -match '^(1|true|yes|on)$')
    if (-not $ReadOnly -and -not $overrideRequested -and $anchorPath -and (Test-Path -LiteralPath $anchorPath -PathType Leaf)) {
        try {
            $recoveryAnchor = Get-Content -LiteralPath $anchorPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ([int]$recoveryAnchor.schema -ne 1 -or -not $recoveryAnchor.home -or -not [IO.Path]::IsPathRooted([string]$recoveryAnchor.home)) {
                throw 'Storage anchor schema/home tidak valid; tidak mencoba pemulihan otomatis.'
            }
            if ($recoveryAnchor.data -and -not [IO.Path]::IsPathRooted([string]$recoveryAnchor.data)) {
                throw 'Storage anchor data harus berupa path absolut; tidak mencoba pemulihan otomatis.'
            }
            Repair-DvpStorageAnchorIfUnique -AnchorPath $anchorPath -Anchor $recoveryAnchor -AppRoot $appRoot | Out-Null
        } catch { throw $_ }
    }
    $explicitHome = [string]($env:DVP_HOME)
    if (-not $explicitHome -and $env:DVP_STORAGE_ROOT) { $explicitHome = [string]$env:DVP_STORAGE_ROOT }
    $explicitData = [string]($env:ADT_DATA_DIR)
    if (-not $explicitData -and $env:DVP_DATA_DIR) { $explicitData = [string]$env:DVP_DATA_DIR }
    $explicitOverride = ([string]$env:DVP_STORAGE_OVERRIDE -match '^(1|true|yes|on)$')
    $autoHome = $false
    $anchoredData = $null
    $useAnchor = ($anchorPath -and (Test-Path -LiteralPath $anchorPath -PathType Leaf) -and -not $explicitOverride)

    if ($useAnchor) {
        try {
            $anchor = Get-Content -LiteralPath $anchorPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ([int]$anchor.schema -ne 1 -or -not $anchor.home -or -not [IO.Path]::IsPathRooted([string]$anchor.home)) {
                throw 'Storage anchor schema/path tidak valid.'
            }
            $env:DVP_HOME = [string]$anchor.home
            if ($anchor.data -and [IO.Path]::IsPathRooted([string]$anchor.data)) { $anchoredData = [string]$anchor.data }
            # A pinned anchor wins over stale inherited variables. Deliberate
            # path changes require DVP_STORAGE_OVERRIDE=1 on the launcher.
            $explicitHome = $null
            $explicitData = $null
        } catch { throw ('Storage anchor tidak valid; tidak ada perpindahan database otomatis: ' + $_.Exception.Message) }
    } elseif ($explicitHome) {
        $env:DVP_HOME = $explicitHome
    } else {
        $autoHome = $true
        if (Test-Path -LiteralPath 'D:\') {
            $domain = if ($env:USERDOMAIN) { $env:USERDOMAIN } else { 'LOCAL' }
            $user = if ($env:USERNAME) { $env:USERNAME } else { 'default' }
            $segment = (($domain + '_' + $user) -replace '[^A-Za-z0-9._-]+','_')
            $env:DVP_HOME = Join-Path 'D:\DVP\Users' $segment
        }
        elseif ($env:LOCALAPPDATA) { $env:DVP_HOME = Join-Path $env:LOCALAPPDATA 'DVP' }
        elseif ($env:APPDATA) { $env:DVP_HOME = Join-Path $env:APPDATA 'DVP' }
        else { $env:DVP_HOME = Join-Path $appRoot '.dvp' }
    }

    if ($useAnchor) {
        $env:DVP_DATA_DIR = if ($anchoredData) { $anchoredData } else { Join-Path $env:DVP_HOME 'data' }
    } elseif ($explicitData) { $env:DVP_DATA_DIR = $explicitData }
    elseif (-not $env:DVP_DATA_DIR) { $env:DVP_DATA_DIR = Join-Path $env:DVP_HOME 'data' }

    if (-not $ReadOnly -and $useAnchor -and (-not (Test-Path -LiteralPath $env:DVP_DATA_DIR -PathType Container))) {
        throw ('Folder data yang dipin tidak tersedia: ' + $env:DVP_DATA_DIR + '. Tidak dibuat ulang otomatis.')
    }
    if (-not $ReadOnly) {
        try {
            New-Item -ItemType Directory -Path $env:DVP_HOME -Force -ErrorAction Stop | Out-Null
            New-Item -ItemType Directory -Path $env:DVP_DATA_DIR -Force -ErrorAction Stop | Out-Null
            $probe = Join-Path $env:DVP_HOME ('.dvp-write-test-' + $PID + '.tmp')
            [System.IO.File]::WriteAllText($probe, 'DVP storage probe')
            Remove-Item -LiteralPath $probe -Force -ErrorAction Stop
            $dataProbe = Join-Path $env:DVP_DATA_DIR ('.dvp-data-write-test-' + $PID + '.tmp')
            [System.IO.File]::WriteAllText($dataProbe, 'DVP data probe')
            Remove-Item -LiteralPath $dataProbe -Force -ErrorAction Stop
        } catch {
            # Never switch to a new volume when the chosen location is unavailable.
            # That behaviour made existing DBs look empty after drive/permission issues.
            throw ('Storage yang dipilih tidak tersedia/ditulis. Data tidak dipindahkan atau dibuat ulang otomatis. Periksa volume/path lalu jalankan lagi: ' + $_.Exception.Message)
        }
    }

    $env:DVP_STORAGE_ROOT = $env:DVP_HOME
    $env:ADT_DATA_DIR = $env:DVP_DATA_DIR
    if (-not $env:DVP_RUNTIME_ROOT) { $env:DVP_RUNTIME_ROOT = Join-Path $env:DVP_HOME 'runtime' }
    if (-not $env:DVP_PYTHON_ENV) { $env:DVP_PYTHON_ENV = Join-Path $env:DVP_RUNTIME_ROOT 'backend-venv' }
    if (-not $env:DVP_AI_RUNTIME_ROOT) { $env:DVP_AI_RUNTIME_ROOT = Join-Path $env:DVP_HOME 'ai\environments' }
    if (-not $env:DVP_AI_CACHE_ROOT) { $env:DVP_AI_CACHE_ROOT = Join-Path $env:DVP_HOME 'ai\cache' }
    if (-not $env:DVP_TORCH_SITE) { $env:DVP_TORCH_SITE = Join-Path $env:DVP_HOME 'ai\torch' }
    if (-not $env:DVP_TORCH_TRAINING_SITE) { $env:DVP_TORCH_TRAINING_SITE = Join-Path $env:DVP_HOME 'ai\torch-training' }
    if (-not $env:DVP_TRAINING_SITE) { $env:DVP_TRAINING_SITE = $env:DVP_TORCH_TRAINING_SITE }
    if (-not $env:DVP_LOG_DIR) { $env:DVP_LOG_DIR = Join-Path $env:DVP_HOME 'logs' }
    if (-not $env:DVP_SECRETS_DIR) { $env:DVP_SECRETS_DIR = Join-Path $env:DVP_HOME 'secrets' }
    if (-not $env:DVP_TEMP_DIR) { $env:DVP_TEMP_DIR = Join-Path $env:DVP_HOME 'tmp' }
    if (-not $env:DVP_BACKUP_DIR) { $env:DVP_BACKUP_DIR = Join-Path $env:DVP_HOME 'backups' }
    if (-not $env:DVP_OLLAMA_MODELS) { $env:DVP_OLLAMA_MODELS = Join-Path $env:DVP_HOME 'ai\ollama\models' }
    if (-not $ReadOnly) {
        $env:TEMP = $env:DVP_TEMP_DIR
        $env:TMP = $env:DVP_TEMP_DIR
        foreach ($path in @($env:DVP_HOME,$env:DVP_DATA_DIR,$env:DVP_LOG_DIR,$env:DVP_TEMP_DIR)) {
            New-Item -ItemType Directory -Path $path -Force | Out-Null
        }
    }

    if (-not $ReadOnly -and $anchorPath -and (-not (Test-Path -LiteralPath $anchorPath -PathType Leaf) -or $explicitOverride)) {
        $anchorDir = Split-Path -Parent $anchorPath
        New-Item -ItemType Directory -Path $anchorDir -Force | Out-Null
        $anchorPayload = @{ schema = 1; home = [IO.Path]::GetFullPath($env:DVP_HOME); data = [IO.Path]::GetFullPath($env:DVP_DATA_DIR); pinned_at = [DateTimeOffset]::UtcNow.ToString('o') }
        $anchorTemp = $anchorPath + '.' + $PID + '.tmp'
        $json = $anchorPayload | ConvertTo-Json -Depth 4
        [System.IO.File]::WriteAllText($anchorTemp, $json, ([System.Text.UTF8Encoding]::new($false)))
        Move-Item -LiteralPath $anchorTemp -Destination $anchorPath -Force | Out-Null
    }
}
