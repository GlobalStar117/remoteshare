@echo off
rem Transcribe audio/video files with speaker labels. Drag files onto this .bat, or:
rem   transcribe.bat "C:\path\meeting.mp4" --speakers 2 --names "Alex,Kato"
setlocal
set "HERE=%~dp0"
if not exist "%HERE%.venv\Scripts\python.exe" (
  echo First run - installing...
  call "%HERE%setup.bat" || goto :end
)
set "PYTHONPATH=%HERE%"
"%HERE%.venv\Scripts\python.exe" -X utf8 -m transcriber %*
:end
rem keep the window open when started by drag and drop or double click
echo %CMDCMDLINE% | find /i "%~nx0" >nul && pause
