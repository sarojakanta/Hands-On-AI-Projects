<#
Start, restart or stop the API and the dashboard in the background.
Used by restart_app.bat and stop_app.bat in the project folder.

Only this project's processes are stopped: they are found by their command line, which contains
this folder's absolute path. Other programs (for example another app on port 8000) are never touched.

Ports: API_PORT and DASHBOARD_PORT in .env (default 8010 and 8501). If one is taken by another
program, the next free port is used and printed; the dashboard is always pointed at the API's port.
Logs: data\logs\api.log, api.err.log, dashboard.log, dashboard.err.log
#>
param([ValidateSet("restart", "stop")] [string]$Action = "restart")

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$DashboardScript = Join-Path $Root "dashboards\streamlit_app.py"
$LogDir = Join-Path $Root "data\logs"

function Read-EnvValue([string]$Name) {
    # Value of NAME=... from .env (comments and blank lines ignored), or $null.
    $envFile = Join-Path $Root ".env"
    if (-not (Test-Path $envFile)) { return $null }
    foreach ($line in Get-Content $envFile) {
        if ($line -match "^\s*$Name\s*=\s*(.+?)\s*$") { return $Matches[1].Trim('"').Trim("'") }
    }
    return $null
}

# Preferred ports: API_PORT and DASHBOARD_PORT in .env, else 8010 and 8501.
$ApiPort = 8010
$DashboardPort = 8501
$fromEnv = Read-EnvValue "API_PORT"
if ($fromEnv -match '^\d+$') { $ApiPort = [int]$fromEnv }
$fromEnv = Read-EnvValue "DASHBOARD_PORT"
if ($fromEnv -match '^\d+$') { $DashboardPort = [int]$fromEnv }

function Get-AppProcesses([string]$Kind) {
    $all = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue
    if ($Kind -eq "api") {
        return @($all | Where-Object { $_.CommandLine -and $_.CommandLine.Contains("app.main:app") -and
                                       $_.CommandLine.Contains($Root) })
    }
    return @($all | Where-Object { $_.CommandLine -and $_.CommandLine.Contains($DashboardScript) })
}

function Stop-App([string]$Kind, [string]$Label) {
    $procs = Get-AppProcesses $Kind
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    if ($procs.Count -gt 0) { Write-Host "Stopped $Label ($($procs.Count) process(es))." }
    else { Write-Host "$Label was not running." }
    return ($procs.Count -gt 0)
}

function Test-PortFree([int]$Port) {
    return -not (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

function Find-FreePort([int]$Preferred, [string]$Label, [int[]]$Exclude = @()) {
    # The preferred port, or the next free one (up to 20 further) if another program uses it.
    for ($port = $Preferred; $port -le $Preferred + 20; $port++) {
        if ($Exclude -contains $port) { continue }
        if (Test-PortFree $port) {
            if ($port -ne $Preferred) {
                $owner = (Get-NetTCPConnection -State Listen -LocalPort $Preferred -ErrorAction SilentlyContinue |
                          Select-Object -First 1).OwningProcess
                Write-Host "Port $Preferred is used by another program (process $owner); $Label uses port $port instead." -ForegroundColor Yellow
            }
            return $port
        }
    }
    throw "No free port for the $Label between $Preferred and $($Preferred + 20)."
}

function Wait-Url([string]$Url, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3
            if ($r.StatusCode -eq 200) { return $true }
        } catch { Start-Sleep -Milliseconds 700 }
    }
    return $false
}

# ------------------------------------------------------------------ stop
$dashboardWasRunning = Stop-App "dashboard" "Dashboard"
$null = Stop-App "api" "API"
Start-Sleep -Seconds 1
if ($Action -eq "stop") {
    Write-Host "App stopped."
    exit 0
}

# ------------------------------------------------------------------ start
if (-not (Test-Path $Python)) {
    Write-Host "Virtual environment not found at $Python. See README section 4 (first-time setup)." -ForegroundColor Red
    exit 1
}
$preferredDashboard = $DashboardPort
$ApiPort = Find-FreePort $ApiPort "API"
$DashboardPort = Find-FreePort $DashboardPort "dashboard" @($ApiPort)
if ($DashboardPort -ne $preferredDashboard) { $dashboardWasRunning = $false }  # new address: open a new tab
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

try { Invoke-WebRequest -Uri "http://localhost:11434/api/tags" -UseBasicParsing -TimeoutSec 3 | Out-Null }
catch { Write-Host "Note: Ollama is not running; the AI agents will use the mock model. Start the Ollama app to use llama3.1." -ForegroundColor Yellow }

Write-Host "Starting API on port $ApiPort ..."
Start-Process -FilePath $Python -WorkingDirectory $Root -WindowStyle Hidden `
    -ArgumentList @("-m", "uvicorn", "app.main:app", "--app-dir", "`"$Root`"", "--host", "127.0.0.1", "--port", "$ApiPort") `
    -RedirectStandardOutput (Join-Path $LogDir "api.log") -RedirectStandardError (Join-Path $LogDir "api.err.log")
if (-not (Wait-Url "http://127.0.0.1:$ApiPort/health" 90)) {
    Write-Host "API did not start within 90 s. See data\logs\api.err.log and api.log." -ForegroundColor Red
    exit 1
}
Write-Host "API is up."

Write-Host "Starting dashboard on port $DashboardPort ..."
$env:API_BASE_URL = "http://127.0.0.1:$ApiPort"
Start-Process -FilePath $Python -WorkingDirectory $Root -WindowStyle Hidden `
    -ArgumentList @("-m", "streamlit", "run", "`"$DashboardScript`"", "--server.port", "$DashboardPort",
                    "--server.headless", "true", "--browser.gatherUsageStats", "false") `
    -RedirectStandardOutput (Join-Path $LogDir "dashboard.log") -RedirectStandardError (Join-Path $LogDir "dashboard.err.log")
if (-not (Wait-Url "http://localhost:$DashboardPort/_stcore/health" 60)) {
    Write-Host "Dashboard did not start within 60 s. See data\logs\dashboard.err.log." -ForegroundColor Red
    exit 1
}
Write-Host "Dashboard is up."

try {
    $ready = Invoke-RestMethod "http://127.0.0.1:$ApiPort/health/ready" -TimeoutSec 10
    Write-Host "Readiness: $($ready.status)"
    $ready.checks.PSObject.Properties | ForEach-Object { Write-Host ("   {0,-12} {1}" -f $_.Name, $_.Value) }
} catch { Write-Host "Readiness check failed: $($_.Exception.Message)" -ForegroundColor Yellow }

Write-Host ""
Write-Host "Dashboard:    http://localhost:$DashboardPort" -ForegroundColor Green
Write-Host "API explorer: http://127.0.0.1:$ApiPort/docs" -ForegroundColor Green
if ($dashboardWasRunning) {
    Write-Host "Your open dashboard tab reconnects by itself (refresh it if it does not)."
} else {
    Start-Process "http://localhost:$DashboardPort"
}
