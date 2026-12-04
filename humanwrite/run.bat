@echo off
rem HumanWrite: start the API server and open the playground.
rem   run.bat              start on http://127.0.0.1:8780 and open the browser
rem   run.bat --show-key   print the API key
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo First run - installing...
  call setup.bat || exit /b 1
)
if "%~1"=="" (
  .venv\Scripts\python.exe -m humanwrite --open
) else (
  .venv\Scripts\python.exe -m humanwrite %*
)
