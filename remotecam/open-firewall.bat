@echo off
rem Run once on the VPS: lets the sender reach the receiver through Windows Firewall.
rem   open-firewall.bat          TCP port 8790
rem   open-firewall.bat 9000     another port (if you start the receiver with --port 9000)
setlocal
set "PORT=%~1"
if "%PORT%"=="" set "PORT=8790"
net session >nul 2>nul || (
  echo Asking for administrator rights...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%PORT%' -Verb RunAs"
  exit /b
)
netsh advfirewall firewall delete rule name="RemoteCam" >nul 2>nul
netsh advfirewall firewall add rule name="RemoteCam" dir=in action=allow protocol=TCP localport=%PORT% || goto :fail
echo.
echo Windows Firewall now lets TCP port %PORT% in.
echo If your VPS provider has its own firewall or security group, open TCP %PORT% there too.
pause
exit /b 0
:fail
echo Could not add the firewall rule.
pause
exit /b 1
