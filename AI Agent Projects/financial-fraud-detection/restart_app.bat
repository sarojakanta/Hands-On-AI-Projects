@echo off
rem Restart the Fraud Detection Platform: API (port 8010) and dashboard (port 8501).
rem Stops only this project's processes, then starts both in the background.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\app_control.ps1" restart
echo.
pause
