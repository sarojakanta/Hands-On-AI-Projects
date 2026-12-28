@echo off
rem ======================================================================
rem  Stop the SGen Multiagentic Hospital Front Door Platform started with start_app.bat.
rem
rem  Stops exactly the processes recorded in data\run\processes.txt: the API
rem  (with its six MCP server child processes) and both portals. A recorded PID
rem  is stopped only if it still has the same start time and command line as
rem  when it was launched, so other programs are never affected.
rem ======================================================================
setlocal EnableExtensions
cd /d "%~dp0"
echo Stopping SGen Multiagentic Hospital Front Door Platform...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\app_ctl.ps1" -Action stop
endlocal
exit /b 0
