@echo off
chcp 65001>nul
setlocal EnableExtensions
cd /d "%~dp0..\.."
title Drone Video Platform - Diagnosis
where py >nul 2>&1
if not errorlevel 1 goto :use_py
where python >nul 2>&1
if not errorlevel 1 goto :use_python
echo [GAGAL] Python tidak ditemukan di PATH.
set "RC=2"
goto :done
:use_py
py -3 "scripts\ops\diagnose_platform.py"
set "RC=%ERRORLEVEL%"
goto :done
:use_python
python "scripts\ops\diagnose_platform.py"
set "RC=%ERRORLEVEL%"
:done
echo.
echo Laporan diagnostik tersimpan di folder logs aplikasi.
pause
exit /b %RC%
