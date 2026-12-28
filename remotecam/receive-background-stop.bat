@echo off
rem On the VPS: stop the background receiver and stop starting it at sign-in.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Nothing to stop - RemoteCam was never set up in this folder.
  pause
  exit /b 0
)
.venv\Scripts\python.exe -m remotecam background stop
pause
