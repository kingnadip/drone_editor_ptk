@echo off
chcp 65001>nul
setlocal
cd /d "%~dp0"
echo This removes retired GIS/OSM/Aerial Takeout datasets and dedicated caches.
echo Core Trimmer AI (RT-DETRv4-S, YOLOX-S, ONNX/OpenVINO), custom detectors, shared AI evidence, videos, projects and exports are preserved.
echo.
python remove_gis_aerial_assets.py
if errorlevel 1 goto :done
echo.
choice /C YN /N /M "Apply the cleanup now? [Y/N] "
if errorlevel 2 goto :done
python remove_gis_aerial_assets.py --apply
:done
echo.
pause
endlocal
