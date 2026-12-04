@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo First run - installing dependencies...
  call setup.bat || exit /b 1
)
.venv\Scripts\python.exe app.py %*
