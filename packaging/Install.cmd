@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install.ps1"
if errorlevel 1 goto failed
echo.
echo Installation finished. Shortcuts are ready on the Desktop and in the Start menu.
pause
exit /b 0

:failed
echo.
echo Installation failed. Review the PowerShell message above.
pause
exit /b 1
