@echo off
rem Stop the Fraud Detection Platform (API and dashboard). Other programs are not touched.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\app_control.ps1" stop
echo.
pause
