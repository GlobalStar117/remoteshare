@echo off
rem RemoteCam setup: creates .venv and installs the dependencies (about 150 MB). Safe to run again.
setlocal
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && py -3.12 -c "" >nul 2>nul && set "PY=py -3.12"
if "%PY%"=="python" where py >nul 2>nul && py -3.11 -c "" >nul 2>nul && set "PY=py -3.11"
if "%PY%"=="python" where py >nul 2>nul && py -3.13 -c "" >nul 2>nul && set "PY=py -3.13"
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul || (
  echo Python 3.9 or newer is needed. Install it from https://www.python.org/downloads/
  echo and tick "Add python.exe to PATH".
  goto :fail
)
if not exist .venv\Scripts\python.exe (
  echo Creating virtual environment...
  %PY% -m venv .venv || goto :fail
)
set "VPY=.venv\Scripts\python.exe"
%VPY% -m pip install --upgrade pip || goto :fail
%VPY% -m pip install -r requirements.txt || goto :fail
copy /y requirements.txt .venv\installed.txt >nul
echo.
echo Setup complete.
exit /b 0
:fail
echo.
echo Setup failed - see the error above.
exit /b 1
