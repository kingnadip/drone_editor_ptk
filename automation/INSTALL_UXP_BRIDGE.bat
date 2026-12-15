@echo off
chcp 65001>nul
setlocal
set ROOT=%~dp0..
set PLUGIN=%ROOT%\adobe\plugin\DroneVisionPremiereBridge
if not exist "%PLUGIN%\manifest.json" (
echo [ERROR] Manifest UXP tidak ditemukan: %PLUGIN%
  pause
  exit /b 1
)
echo ============================================================
echo DroneVision Premiere UXP Bridge
echo ============================================================
echo Plugin ditemukan:
echo %PLUGIN%
echo.
echo Prasyarat:
echo 1. Adobe Premiere Pro minimal 25.6.0 dan lisensi Premiere aktif.
echo 2. Install UXP Developer Tools dari Adobe Creative Cloud Desktop.
echo 3. Aktifkan Developer Mode pada UXP Developer Tools dan Premiere Pro.
echo.
echo Instalasi satu kali:
echo 1. Buka UXP Developer Tools.
echo 2. Pilih Add Plugin / Add Plugin... lalu pilih manifest.json di folder di atas.
echo 3. Klik Load (atau Load ^& Watch).
echo 4. Di Premiere: Window ^> UXP Plugins ^> DroneVision Auto.
echo 5. Biarkan panel tersebut terbuka pada sesi Windows yang sama agar bridge melakukan polling.
echo.
echo Bridge ini tidak dapat memasang plugin secara diam-diam atau menjalankan Premiere headless.
start "" explorer.exe "%PLUGIN%"
set UDT=%ProgramFiles%\Adobe\UXP Developer Tools\UXPDeveloperTool.exe
if exist "%UDT%" start "" "%UDT%"
pause
endlocal
