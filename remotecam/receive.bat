@echo off
rem On the Windows VPS: creates the virtual camera and waits for the sender. Needs OBS Studio installed.
cd /d "%~dp0"
if not exist .venv\installed.txt (
  echo First run - installing RemoteCam...
  call setup.bat || (pause & exit /b 1)
)
.venv\Scripts\python.exe -m remotecam receive %*
if errorlevel 1 pause
