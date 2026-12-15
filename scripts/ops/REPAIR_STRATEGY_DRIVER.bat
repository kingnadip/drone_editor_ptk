@echo off
chcp 65001>nul
setlocal EnableExtensions DisableDelayedExpansion
for %%I in ("%~dp0..\..") do set "ROOT=%%~fI"
cd /d "%ROOT%"
call "%ROOT%\scripts\ops\resolve_storage.bat"
if errorlevel 1 (
echo [ERROR] Storage DVP tidak dapat disiapkan. Tidak ada perubahan dilakukan.
  exit /b 2
)
set "PY=%DVP_PYTHON_ENV%\Scripts\python.exe"
if not exist "%PY%" (
echo [ERROR] Backend venv belum ditemukan.
echo Jalankan start.bat satu kali untuk menyiapkan runtime wajib.
  exit /b 2
)
echo ============================================================
echo   PERBAIKAN DRIVER DATABASE PSYCOPG
echo ============================================================
echo [INFO] Pastikan tidak ada render, analisis, atau job aktif sebelum memperbaiki driver.
echo [INFO] Installer tidak akan menghentikan proses aplikasi secara paksa.
"%PY%" -m pip install --disable-pip-version-check --retries 2 --timeout 30 --only-binary=:all: --upgrade --force-reinstall "psycopg[binary]>=3.2,<4"
if errorlevel 1 (
echo [ERROR] Instalasi driver gagal. Lihat pesan pip di atas.
  exit /b 3
)
"%PY%" -c "import psycopg; from psycopg import pq; print('Driver:', psycopg.__version__, pq.__impl__)"
if errorlevel 1 (
echo [ERROR] Driver terpasang tetapi gagal dimuat.
  exit /b 4
)
echo [OK] Driver berhasil dimuat. Jalankan start.bat dan lakukan uji koneksi read-only.
exit /b 0
