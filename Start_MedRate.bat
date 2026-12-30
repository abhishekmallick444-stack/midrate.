@echo off
title MedRate Server
echo ================================================
echo   Starting MedRate (India + USA Medicine Finder)
echo ================================================
echo.
cd /d "%~dp0"
if not exist "medicines_clean.csv" if not exist "us_medicines_clean.csv" (
  echo [!] No CSV found! Put medicines_clean.csv and/or us_medicines_clean.csv here.
  echo.
  pause
  exit /b 1
)
echo Starting MedRate API server (keep this window open)...
start "" "med_finder.html"
timeout /t 2 /nobreak >nul
py med_api.py
pause
