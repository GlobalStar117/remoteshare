@echo off
rem On the computer with the webcam:  send.bat <vps-address> --password <password>
rem After the first connection the address and password are remembered, so a double-click is enough.
cd /d "%~dp0"
if not exist .venv\installed.txt (
  echo First run - installing RemoteCam...
  call setup.bat || (pause & exit /b 1)
)
.venv\Scripts\python.exe -m remotecam send %*
if errorlevel 1 pause
