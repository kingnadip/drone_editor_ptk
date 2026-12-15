@echo off
chcp 65001>nul
setlocal EnableExtensions
for %%I in ("%~dp0..\..") do set "ROOT=%%~fI"
cd /d "%ROOT%"
call "%ROOT%\scripts\ops\resolve_storage.bat"
if errorlevel 1 (echo [GAGAL] Storage root tidak dapat ditulis. & pause & exit /b 2)
set "PYTHONPATH=%ROOT%\backend;%PYTHONPATH%"
set "PYTHONUTF8=1"
set "PY=%DVP_PYTHON_ENV%\Scripts\python.exe"
if exist "%PY%" goto :python_ready
rem A missing venv path must be cleared before falling back to py.exe/python.exe.
set "PY="
where py.exe >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if not defined PY (
  where python.exe >nul 2>&1
  if not errorlevel 1 set "PY=python"
)
if not defined PY (
  echo [GAGAL] Python 3.11+ tidak ditemukan. Jalankan launcher utama sekali untuk setup.
  pause
  exit /b 2
)
:python_ready
echo ============================================================
echo   PEMBERSIHAN PERMANEN DRONE VIDEO PLATFORM
echo ============================================================
echo Data: %DVP_DATA_DIR%
echo Runtime: %DVP_RUNTIME_ROOT%
echo.
echo Menghentikan Drone Video Platform sebelum melanjutkan.
call "%ROOT%\start.bat" /stop
if errorlevel 1 (echo [BLOCKED] Cleanup dibatalkan karena proses belum berhenti. & pause & exit /b 1)
if exist "%DVP_PYTHON_ENV%\Scripts\python.exe" (
  "%DVP_PYTHON_ENV%\Scripts\python.exe" "%ROOT%\scripts\ops\cleanup_permanent.py"
) else (
  %PY% "%ROOT%\scripts\ops\cleanup_permanent.py"
)
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%
