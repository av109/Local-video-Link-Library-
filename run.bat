@echo off
setlocal
cd /d "%~dp0"

set "PY_CMD="
py -3 --version >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3"
) else (
    python --version >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=python"
    ) else if exist "%LOCALAPPDATA%\Python\bin\python.exe" (
        set "PY_CMD=%LOCALAPPDATA%\Python\bin\python.exe"
    )
)

if "%PY_CMD%"=="" (
    echo Could not find Python 3.11+ installed on this PC.
    echo Please install Python from https://www.python.org/downloads/ and try again.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment for first run...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo Failed to create virtual environment.
        pause
        exit /b 1
    )
    echo Installing required packages...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Failed to install requirements.
        pause
        exit /b 1
    )
)

if exist "tools\ffmpeg\bin\ffmpeg.exe" set "PATH=%CD%\tools\ffmpeg\bin;%PATH%"
where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo [Note] ffmpeg was not found on PATH.
    echo        Video downloads that merge separate audio+video streams work best with ffmpeg.
    echo        You can install it anytime in PowerShell/CMD with: winget install --id Gyan.FFmpeg --exact
    echo.
)

echo Starting Video Library on http://localhost:8000 ...
".venv\Scripts\python.exe" -m app.launch_windows

pause
