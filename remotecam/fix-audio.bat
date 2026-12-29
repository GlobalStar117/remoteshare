@echo off
rem On the VPS: turns on Windows' sound services (many VPS images switch them off) and finds out why
rem VB-CABLE, the virtual microphone, doesn't show up. Asks for administrator rights.
setlocal
cd /d "%~dp0"
net session >nul 2>nul || (
  echo Asking for administrator rights...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
rem Installs on the first run, and again whenever requirements.txt changes (setup.bat keeps a copy).
fc /b requirements.txt .venv\installed.txt >nul 2>nul || (
  echo Installing what RemoteCam needs...
  call setup.bat || (pause & exit /b 1)
)
.venv\Scripts\python.exe -m remotecam check --sound --fix
echo.
pause
