@echo off
setlocal
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && py -3.12 -c "" >nul 2>nul && set "PY=py -3.12"
if not exist .venv\Scripts\python.exe (
  echo Creating virtual environment...
  %PY% -m venv .venv || goto :fail
)
.venv\Scripts\python.exe -m pip install --upgrade pip || goto :fail
.venv\Scripts\python.exe -m pip install -r requirements.txt || goto :fail
.venv\Scripts\python.exe -m transcriber --download-models || goto :fail
.venv\Scripts\python.exe -m pytest -q tests || goto :fail
echo.
echo Setup complete. Drag audio or video files onto transcribe.bat, or run:  transcribe.bat FILE
exit /b 0
:fail
echo.
echo Setup failed - see the error above.
exit /b 1
