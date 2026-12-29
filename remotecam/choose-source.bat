@echo off
rem On your computer: pick what RemoteCam sends - the video (USB camera, OBS Virtual Camera, test pattern...)
rem and the sound (a microphone, VB-CABLE, test tone, none). send.bat also asks at every start.
cd /d "%~dp0"
call send.bat --choose %*
