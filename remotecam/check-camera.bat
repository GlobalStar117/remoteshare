@echo off
rem On the VPS: checks why Google Meet, Zoom or Teams doesn't show the RemoteCam camera, and says how to fix it.
rem Run it while receive.bat is running.
cd /d "%~dp0"
if not exist .venv\installed.txt (
  echo First run - installing RemoteCam...
  call setup.bat || (pause & exit /b 1)
)
.venv\Scripts\python.exe -m remotecam check %*
pause
