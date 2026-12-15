@echo off
rem Double-click this file to set up PhoneCam.
rem It runs setup.ps1 from this folder without changing your PowerShell settings,
rem and keeps the window open at the end so you can read the summary.
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
echo.
pause
