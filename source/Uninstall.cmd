@echo off
rem Double-click this file to remove PhoneCam from this laptop.
rem It runs uninstall.ps1 from this folder without changing your PowerShell settings,
rem and keeps the window open at the end so you can read what was removed.
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1" %*
echo.
pause
