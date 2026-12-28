@echo off
rem ======================================================================
rem  Start the SGen Multiagentic Hospital Front Door Platform
rem    - FastAPI backend (also starts the six MCP servers)
rem    - Patient portal (Streamlit)
rem    - Staff portal  (Streamlit)
rem
rem  Usage:  start_app.bat              start and open the portals in a browser
rem          start_app.bat nobrowser    start without opening a browser
rem
rem  Ports:  preferred 8000 (API), 8501 (patient), 8502 (staff). When a port is
rem          taken by another program the next free port is used automatically.
rem          Preferred ports can be changed with HDF_API_PORT, HDF_PATIENT_PORT,
rem          HDF_STAFF_PORT.
rem  State:  data\run\processes.txt  (PID, start time and port of each process)
rem  Logs:   data\logs\api.err.log, patient.err.log, staff.err.log, mcp-*.log
rem  Stop:   stop_app.bat
rem ======================================================================
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
set CTL=powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\app_ctl.ps1"

if not defined HDF_API_PORT set "HDF_API_PORT=8000"
if not defined HDF_PATIENT_PORT set "HDF_PATIENT_PORT=8501"
if not defined HDF_STAFF_PORT set "HDF_STAFF_PORT=8502"
set "OPEN_BROWSER=1"
if /i "%~1"=="nobrowser" set "OPEN_BROWSER=0"

rem ---- Python: prefer the project virtual environment -------------------
if exist ".venv\Scripts\python.exe" (set "PY=%CD%\.venv\Scripts\python.exe") else (set "PY=python")
"%PY%" --version >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Python was not found. Install Python 3.11+ or create .venv first.
  exit /b 1
)

rem ---- Configuration -----------------------------------------------------
if not exist ".env" (
  echo [WARN] .env not found. Creating it from .env.example - set SECRET_KEY and DEMO_STAFF_PASSWORD in it.
  copy /y ".env.example" ".env" >nul
)
if not exist "data\logs" mkdir "data\logs"
if not exist "data\run" mkdir "data\run"

rem ---- Already running? ----------------------------------------------------
%CTL% -Action running
if not errorlevel 1 (
  echo [ERROR] The application is already running. Run stop_app.bat first.
  exit /b 1
)

rem ---- Pick free ports: jump to the next free port when one is taken --------
call :pick_port API_PORT %HDF_API_PORT% ""
if errorlevel 1 exit /b 1
call :pick_port PATIENT_PORT %HDF_PATIENT_PORT% "%API_PORT%"
if errorlevel 1 exit /b 1
call :pick_port STAFF_PORT %HDF_STAFF_PORT% "%API_PORT%,%PATIENT_PORT%"
if errorlevel 1 exit /b 1

rem ---- Ollama check: only when it is the selected provider -----------------
findstr /b /i /c:"LLM_PROVIDER=ollama" ".env" >nul
if not errorlevel 1 (
  powershell -NoProfile -Command "$ProgressPreference='SilentlyContinue'; try { Invoke-WebRequest -Uri 'http://localhost:11434/api/tags' -UseBasicParsing -TimeoutSec 3 | Out-Null; exit 0 } catch { exit 1 }" >nul 2>&1
  if errorlevel 1 echo [WARN] Ollama is not reachable at http://localhost:11434 - the assistant will use its rule-based fallback.
)

rem The portals call the API on the port chosen above.
set "API_BASE_URL=http://127.0.0.1:%API_PORT%/api/v1"
set "PYTHONIOENCODING=utf-8"

rem ---- API -----------------------------------------------------------------
echo Starting API on port %API_PORT% - the first start takes 30-60 seconds
%CTL% -Action launch -Name api -Port %API_PORT% >nul
if errorlevel 1 goto launch_failed
%CTL% -Action wait -Name api -TimeoutSec 240
if errorlevel 1 goto start_failed
echo API is ready.

rem ---- Portals ---------------------------------------------------------------
echo Starting patient portal on port %PATIENT_PORT% and staff portal on port %STAFF_PORT%
%CTL% -Action launch -Name patient -Port %PATIENT_PORT% >nul
if errorlevel 1 goto launch_failed
%CTL% -Action launch -Name staff -Port %STAFF_PORT% >nul
if errorlevel 1 goto launch_failed
%CTL% -Action wait -Name patient -TimeoutSec 90
if errorlevel 1 goto start_failed
%CTL% -Action wait -Name staff -TimeoutSec 90
if errorlevel 1 goto start_failed

echo.
echo ======================================================================
echo  SGen Multiagentic Hospital Front Door Platform is running
echo    Patient enquiry : http://127.0.0.1:%PATIENT_PORT%/enquiry
echo    Staff portal    : http://127.0.0.1:%STAFF_PORT%/staff
echo    API docs        : http://127.0.0.1:%API_PORT%/docs
echo    Staff password  : value of DEMO_STAFF_PASSWORD in .env
echo    Logs            : data\logs\
echo  Stop with stop_app.bat
echo ======================================================================
if "%OPEN_BROWSER%"=="1" (
  start "" "http://127.0.0.1:%PATIENT_PORT%/enquiry"
  start "" "http://127.0.0.1:%STAFF_PORT%/staff"
)
endlocal
exit /b 0

:launch_failed
echo [ERROR] A process could not be launched. Stopping what was started.
call "%~dp0stop_app.bat"
exit /b 1

:start_failed
echo [ERROR] Start-up did not complete - see data\logs. Stopping what was started.
call "%~dp0stop_app.bat"
exit /b 1

rem ---- Subroutines -------------------------------------------------------------
:pick_port
rem %1 = variable to set, %2 = preferred port, %3 = ports already chosen for this app
set "%~1="
for /f %%P in ('%CTL% -Action freeport -Start %~2 -Exclude "%~3"') do set "%~1=%%P"
if not defined %~1 (
  echo [ERROR] No free port found from %~2 upwards.
  exit /b 1
)
if not "!%~1!"=="%~2" echo   Port %~2 is in use by another program - using port !%~1! instead.
exit /b 0
