@echo off
rem On the VPS: checks why Google Meet, Zoom or Teams doesn't show the RemoteCam camera or hear its sound,
rem and says how to fix it.
rem Run it while receive.bat is running.
cd /d "%~dp0"
rem Installs on the first run, and again whenever requirements.txt changes (setup.bat keeps a copy).
fc /b requirements.txt .venv\installed.txt >nul 2>nul || (
  echo Installing what RemoteCam needs...
  call setup.bat || (pause & exit /b 1)
)
.venv\Scripts\python.exe -m remotecam check %*
pause
