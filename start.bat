@echo off
title Reel4K - Instagram Reel 4K Downloader
echo ============================================
echo   Reel4K - Setup & Start
echo ============================================
echo.

where python >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python dorakaledu! Python 3.10+ install chesi malli try cheyandi.
    pause
    exit /b 1
)

where ffmpeg >nul 2>&1
if %errorlevel% neq 0 (
    echo [WARNING] FFmpeg dorakaledu! 4K upscale & MP3 kosam FFmpeg install cheyandi:
    echo   winget install Gyan.FFmpeg
    echo.
)

if not exist "venv" (
    echo Virtual environment create chestunnanu...
    python -m venv venv
)

call venv\Scripts\activate.bat
echo Packages install / update chestunnanu...
pip install -r requirements.txt

echo.
echo Server start avutundi: http://127.0.0.1:5000
start "" http://127.0.0.1:5000
python app.py
pause
