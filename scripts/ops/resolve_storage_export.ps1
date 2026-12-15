param([Parameter(Mandatory=$true)][string]$CmdFile)
$ErrorActionPreference = 'Stop'
try {
    . (Join-Path $PSScriptRoot 'resolve_storage.ps1')
    Set-DvpStorageEnvironment -ReadOnly | Out-Null

    # Export through a generated CMD file instead of parsing arbitrary PowerShell
    # output with FOR /F. This avoids CMD metacharacter/formatting corruption.
    $names = @(
        'DVP_PORTABLE_MODE','DVP_PORTABLE_ROOT','DVP_HOME','DVP_STORAGE_ROOT','DVP_DATA_DIR','ADT_DATA_DIR','DVP_UAIP_DB',
        'DVP_RUNTIME_ROOT','DVP_PYTHON_ENV','DVP_AI_RUNTIME_ROOT','DVP_AI_CACHE_ROOT',
        'DVP_TORCH_SITE','DVP_TORCH_TRAINING_SITE','DVP_TRAINING_SITE',
        'DVP_LOG_DIR','DVP_SECRETS_DIR','DVP_TEMP_DIR','DVP_BACKUP_DIR',
        'DVP_OLLAMA_MODELS','TEMP','TMP'
    )
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($name in $names) {
        $value = [Environment]::GetEnvironmentVariable($name, 'Process')
        if ($null -eq $value) { $value = '' }
        if ($value.Contains("`r") -or $value.Contains("`n") -or $value.Contains('"')) {
            throw ('Nilai environment tidak aman untuk CMD: ' + $name)
        }
        # Percent signs are the only CMD expansion character inside quoted SET
        # assignments; double them so paths containing % remain literal.
        $value = $value.Replace('%','%%')
        $lines.Add(('set "' + $name + '=' + $value + '"'))
    }
    $lines.Add('set "DVP_RESOLVED_OK=1"')
    $parent = Split-Path -Parent $CmdFile
    if (-not (Test-Path -LiteralPath $parent -PathType Container)) {
        New-Item -ItemType Directory -Path $parent -Force -ErrorAction Stop | Out-Null
    }
    [IO.File]::WriteAllLines($CmdFile, [string[]]$lines.ToArray(), [System.Text.UTF8Encoding]::new($false))
    exit 0
} catch {
    [Console]::Error.WriteLine('[DVP_STORAGE_ERROR] ' + $_.Exception.Message)
    exit 2
}
