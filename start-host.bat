@echo off
rem RemoteShare - HOST launcher for Windows (the computer being shared).
rem Double-click it, or run it from a terminal with flags, e.g.:
rem   start-host.bat --no-audio
rem   start-host.bat --signal ws://OTHER-RELAY:8080/ws
rem First run creates .venv and installs dependencies; later runs just start.
rem Dependencies are reinstalled automatically when requirements.txt changes.
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto deps

set "PY="
py -3.12 -c "import sys" >nul 2>&1 && set "PY=py -3.12"
if not defined PY py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set "PY=python"
if not defined PY goto nopython
echo [setup] First run - creating virtualenv...
%PY% -m venv .venv
if errorlevel 1 goto fail

:deps
fc /b requirements.txt ".venv\installed-requirements.txt" >nul 2>&1
if not errorlevel 1 goto run
echo [setup] Installing dependencies - one time, takes a minute...
".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt
if errorlevel 1 goto fail
copy /y requirements.txt ".venv\installed-requirements.txt" >nul
echo [setup] Done.

:run
if /i "%~1"=="--setup-only" exit /b 0
echo [host] Starting... close this window or press Ctrl+C to stop.
".venv\Scripts\python.exe" host.py %*
echo.
pause
exit /b 0

:nopython
echo ERROR: Python 3.10 or newer was not found.
echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH",
echo then double-click this file again.
pause
exit /b 1

:fail
echo ERROR: setup failed - see the messages above.
pause
exit /b 1
