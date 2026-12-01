@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo First run - installing LiveVoice...
  call setup.bat || exit /b 1
)
.venv\Scripts\python.exe download_models.py --check >nul 2>nul || (
  .venv\Scripts\python.exe download_models.py || exit /b 1
)
.venv\Scripts\python.exe app.py %*
