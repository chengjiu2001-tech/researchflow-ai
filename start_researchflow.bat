@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_researchflow.ps1"
if errorlevel 1 pause
endlocal
