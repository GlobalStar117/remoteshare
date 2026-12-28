@echo off
rem On the VPS: run the receiver in the background - no window - and start it again at every sign-in.
rem   Start : double-click this file (receiver options pass through, e.g. --size 1920x1080)
rem           add --no-autostart to run it now without starting at sign-in
rem   Status: receive-background-status.bat (password, last log lines)
rem   Stop  : receive-background-stop.bat
cd /d "%~dp0"
if not exist .venv\installed.txt (
  echo First run - installing RemoteCam...
  call setup.bat || (pause & exit /b 1)
)
.venv\Scripts\python.exe -m remotecam background start %*
echo.
pause
