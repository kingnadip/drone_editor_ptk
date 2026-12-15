@echo off
chcp 65001>nul
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
title Drone Video Platform Rev135.76.8 Patch49 HF29 - Menu Launcher

echo ============================================================
echo   DRONE VIDEO PLATFORM - MENU
echo ============================================================

if not exist "%~dp0start.bat" (
    echo [ERROR] start.bat tidak ditemukan pada folder ini.
    echo [ACTION] Ekstrak seluruh ZIP ke folder biasa, lalu jalankan ulang.
    echo [ROOT] %~dp0
    pause
    endlocal & exit /b 2
)

call "%~dp0start.bat" /menu
set "DVP_MENU_RC=%ERRORLEVEL%"
if not defined DVP_MENU_RC set "DVP_MENU_RC=2"
if not "%DVP_MENU_RC%"=="0" (
    echo.
    echo [ERROR] Menu berhenti dengan exit code %DVP_MENU_RC%.
    echo [ACTION] Pilih menu 4 untuk diagnosis; menu tidak memerlukan storage aktif.
    pause
)
endlocal & exit /b %DVP_MENU_RC%
