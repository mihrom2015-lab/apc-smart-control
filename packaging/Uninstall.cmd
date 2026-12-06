@echo off
setlocal
cd /d "%TEMP%"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Uninstall.ps1"
if errorlevel 1 goto failed
echo.
echo APC Smart Control was removed. User calibration settings were kept.
pause
exit /b 0

:failed
echo.
echo Uninstall failed. Review the PowerShell message above.
pause
exit /b 1
