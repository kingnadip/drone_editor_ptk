@echo off
rem Resolve storage in PowerShell and import a generated, quoted CMD environment file.
rem Delayed expansion must remain disabled in callers so literal ! in paths survives.
for %%I in ("%~dp0..\..") do set "DVP_RESOLVE_ROOT=%%~fI"
set "DVP_RESOLVE_BASE=%DVP_RESOLVE_ROOT%\.dvp\tmp"
if not exist "%DVP_RESOLVE_BASE%" mkdir "%DVP_RESOLVE_BASE%" >nul 2>&1
if not exist "%DVP_RESOLVE_BASE%" (
  echo [ERROR] Portable TEMP pada folder paket tidak dapat dibuat: %DVP_RESOLVE_BASE%
  exit /b 2
)
set "TEMP=%DVP_RESOLVE_BASE%"
set "TMP=%DVP_RESOLVE_BASE%"
set "DVP_RESOLVE_TOKEN=%RANDOM%-%RANDOM%"
set "DVP_RESOLVE_CMD=%DVP_RESOLVE_BASE%\dvp-storage-%DVP_RESOLVE_TOKEN%.cmd"
set "DVP_RESOLVE_LOG=%DVP_RESOLVE_BASE%\dvp-storage-%DVP_RESOLVE_TOKEN%.log"
set "DVP_RESOLVE_PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%DVP_RESOLVE_PS%" set "DVP_RESOLVE_PS=powershell.exe"

"%DVP_RESOLVE_PS%" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0resolve_storage_export.ps1" -CmdFile "%DVP_RESOLVE_CMD%" >"%DVP_RESOLVE_LOG%" 2>&1
set "DVP_RESOLVE_RC=%ERRORLEVEL%"
if not "%DVP_RESOLVE_RC%"=="0" goto :resolve_failed
if not exist "%DVP_RESOLVE_CMD%" goto :resolve_missing
call "%DVP_RESOLVE_CMD%"
set "DVP_RESOLVED_OK=1"
del /q "%DVP_RESOLVE_CMD%" >nul 2>&1
del /q "%DVP_RESOLVE_LOG%" >nul 2>&1
set "DVP_RESOLVE_RC="
set "DVP_RESOLVE_TOKEN="
set "DVP_RESOLVE_CMD="
set "DVP_RESOLVE_LOG="
set "DVP_RESOLVE_PS="
set "DVP_RESOLVE_BASE="
set "DVP_RESOLVE_ROOT="
exit /b 0

:resolve_failed
echo [ERROR] Storage tidak dapat diverifikasi; database alternatif tidak dibuat.
if exist "%DVP_RESOLVE_LOG%" type "%DVP_RESOLVE_LOG%"
if exist "%DVP_RESOLVE_CMD%" del /q "%DVP_RESOLVE_CMD%" >nul 2>&1
if exist "%DVP_RESOLVE_LOG%" del /q "%DVP_RESOLVE_LOG%" >nul 2>&1
exit /b 2

:resolve_missing
echo [ERROR] Storage resolver tidak menghasilkan environment file.
if exist "%DVP_RESOLVE_LOG%" type "%DVP_RESOLVE_LOG%"
if exist "%DVP_RESOLVE_LOG%" del /q "%DVP_RESOLVE_LOG%" >nul 2>&1
exit /b 2
