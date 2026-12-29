@echo off
rem On the Windows VPS: creates the virtual camera (needs OBS Studio) and the virtual microphone (needs
rem VB-CABLE, optional), then waits for the sender.
cd /d "%~dp0"
rem Installs on the first run, and again whenever requirements.txt changes (setup.bat keeps a copy).
fc /b requirements.txt .venv\installed.txt >nul 2>nul || (
  echo Installing what RemoteCam needs...
  call setup.bat || (pause & exit /b 1)
)
.venv\Scripts\python.exe -m remotecam receive %*
if errorlevel 1 pause
