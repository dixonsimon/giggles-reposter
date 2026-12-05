@echo off
title Giggles Reposter Bot
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python is not installed or not in PATH.
  echo Please install Python 3 from https://www.python.org/
  pause
  exit /b 1
)

echo ==============================================
echo   Starting Giggles Reposter Bot Dashboard...
echo ==============================================

rem Install any missing Python packages (quick no-op when already installed)
python -c "import fastapi, uvicorn, requests" >nul 2>nul
if errorlevel 1 (
  echo Installing required Python packages...
  python -m pip install -r requirements.txt
)

rem Free port 8462 if occupied by a previous instance
for /f "tokens=5" %%a in ('netstat -aon 2^>nul ^| findstr ":8462" ^| findstr "LISTENING"') do (
  taskkill /f /pid %%a >nul 2>nul
)

python app.py
pause
