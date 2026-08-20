@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1

if not exist ".venv\Scripts\python.exe" (
    echo Creating local virtual environment...
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 -m venv .venv
    ) else (
        python -m venv .venv
    )
    if errorlevel 1 (
        echo Failed to create the virtual environment.
        pause
        exit /b 1
    )
)

echo Installing Python dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo Dependency installation failed.
    pause
    exit /b 1
)

echo Installing Playwright Chromium if needed...
".venv\Scripts\python.exe" -m playwright install chromium
if errorlevel 1 (
    echo Playwright browser installation failed.
    pause
    exit /b 1
)

echo Starting Mubu exporter...
".venv\Scripts\python.exe" mubu_exporter.py
if errorlevel 1 pause
