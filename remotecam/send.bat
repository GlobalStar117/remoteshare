@echo off
rem On the computer with the webcam:  send.bat <vps-address> --password <password>
rem After the first connection the address and password are remembered, so a double-click is enough.
cd /d "%~dp0"
rem Installs on the first run, and again whenever requirements.txt changes (setup.bat keeps a copy).
fc /b requirements.txt .venv\installed.txt >nul 2>nul || (
  echo Installing what RemoteCam needs...
  call setup.bat || (pause & exit /b 1)
)
.venv\Scripts\python.exe -m remotecam send %*
if errorlevel 1 pause
