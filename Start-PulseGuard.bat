@echo off
setlocal
cd /d "%~dp0"
title PulseGuard App Launcher

echo ========================================================
echo   PulseGuard // SRE Telemetry + Medicare AI App
echo ========================================================
echo.

set "PY_EXE="
if exist "%~dp0.venv\Scripts\python.exe" (
  set "PY_EXE=%~dp0.venv\Scripts\python.exe"
) else if exist "%LOCALAPPDATA%\Python\bin\python.exe" (
  set "PY_EXE=%LOCALAPPDATA%\Python\bin\python.exe"
) else (
  where python >nul 2>&1 && set "PY_EXE=python"
)

if "%PY_EXE%"=="" (
  echo [ERROR] Python 3.11+ was not found. Please install Python and run:
  echo   pip install -r requirements.txt
  pause
  exit /b 1
)

echo Using Python: %PY_EXE%
echo Starting server on http://127.0.0.1:8000 ...

start "PulseGuard Server" /min "%PY_EXE%" -m uvicorn app.main:app --host 127.0.0.1 --port 8000
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8000"

echo.
echo PulseGuard is running!
echo   App URL:   http://127.0.0.1:8000
echo   Medicare:  http://127.0.0.1:8000/medicare
echo   API Docs:  http://127.0.0.1:8000/docs
echo.
echo To stop the app, run Stop-PulseGuard.bat (or close the minimized server window).
endlocal
