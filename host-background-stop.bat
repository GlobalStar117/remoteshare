@echo off
rem RemoteShare - stop the background HOST and remove it from login startup (Windows).
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto none
".venv\Scripts\python.exe" host.py --background stop
pause
exit /b 0

:none
echo Nothing to stop - the host was never set up in this folder.
pause
