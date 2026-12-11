@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment...
    python -m venv .venv
    .venv\Scripts\python.exe -m pip install --upgrade pip
    .venv\Scripts\pip.exe install -r requirements.txt
)

if not exist "C:\Program Files\Google\Chrome\Application\chrome.exe" (
    if not exist "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" (
        echo Checking Playwright Chromium browser...
        .venv\Scripts\playwright.exe install chromium
    )
)

echo Starting DC API Management (FastAPI + Telegram Bot)...
.venv\Scripts\python.exe main.py
pause
