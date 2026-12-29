@echo off
rem On your computer: pick what RemoteCam sends (USB camera, OBS Virtual Camera, another camera, test pattern).
rem The choice is remembered; send.bat uses it from then on.
cd /d "%~dp0"
call send.bat --choose %*
