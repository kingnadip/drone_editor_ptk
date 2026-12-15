@echo off
chcp 65001>nul
setlocal
cd /d "%~dp0.."
call "%CD%\scripts\ops\resolve_storage.bat"
if errorlevel 1 (echo [GAGAL] Storage root tidak dapat ditulis. & pause & exit /b 2)
set "PY=%DVP_PYTHON_ENV%\Scripts\python.exe"
if not exist "%PY%" set "PY=%CD%\backend\.venv\Scripts\python.exe"
if not exist "%PY%" (
echo Virtual environment belum ada. Jalankan start.bat satu kali.
  pause
  exit /b 2
)
"%PY%" "%CD%\automation\auto_pipeline.py" --once
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (echo Satu siklus selesai.) else (echo Siklus gagal. Periksa %DVP_LOG_DIR%\automation.log.)
pause
exit /b %RC%
