@echo off
rem On the VPS: is the background receiver running? Shows the password and the last log lines.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo RemoteCam was never set up in this folder.
  pause
  exit /b 0
)
.venv\Scripts\python.exe -m remotecam background status
pause
