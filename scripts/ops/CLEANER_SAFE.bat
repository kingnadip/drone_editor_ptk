@echo off
chcp 65001>nul
setlocal
rem Dry-run by default. Actual housekeeping runs in the backend with its lock.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0cleaner_safe.ps1" %*
exit /b %errorlevel%
