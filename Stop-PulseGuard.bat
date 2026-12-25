@echo off
setlocal
echo Stopping PulseGuard server on port 8000...
set "FOUND=0"
for /f "tokens=5" %%a in ('netstat -aon ^| findstr ":8000 " ^| findstr "LISTENING"') do (
  set "FOUND=1"
  echo Killing PID %%a...
  taskkill /F /PID %%a >nul 2>&1
)
if "%FOUND%"=="0" (
  echo No process is currently listening on port 8000.
) else (
  echo PulseGuard stopped.
)
timeout /t 2 /nobreak >nul
endlocal
