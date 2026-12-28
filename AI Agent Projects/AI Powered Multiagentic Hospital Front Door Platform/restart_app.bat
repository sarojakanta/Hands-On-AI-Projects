@echo off
rem ======================================================================
rem  Restart the SGen Multiagentic Hospital Front Door Platform.
rem
rem  Runs stop_app.bat (stops exactly the processes recorded at the last start)
rem  and then start_app.bat (picks free ports and starts everything again).
rem  Works whether or not the application is currently running.
rem
rem  Usage:  restart_app.bat              restart and open the portals in a browser
rem          restart_app.bat nobrowser    restart without opening a browser
rem ======================================================================
setlocal EnableExtensions
cd /d "%~dp0"

call "%~dp0stop_app.bat"
echo.
call "%~dp0start_app.bat" %*
set "RC=%errorlevel%"
endlocal & exit /b %RC%
