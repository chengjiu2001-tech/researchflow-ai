@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop_researchflow.ps1"
if errorlevel 1 pause
endlocal
