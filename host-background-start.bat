@echo off
rem RemoteShare - run the HOST in the BACKGROUND on Windows: no window, and it
rem starts again at every login. Log: host.log in this folder.
rem   Start : double-click this file (flags pass through, e.g. --no-audio)
rem   Stop  : double-click host-background-stop.bat
setlocal
cd /d "%~dp0"
call "%~dp0start-host.bat" --setup-only
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" host.py --background start %*
echo.
".venv\Scripts\python.exe" host.py --show-password
echo Viewers need this password.
echo To change it: .venv\Scripts\python.exe host.py --new-password, then run this file again.
echo.
pause
