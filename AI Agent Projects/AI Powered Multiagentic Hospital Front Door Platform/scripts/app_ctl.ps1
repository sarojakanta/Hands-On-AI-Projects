<#
Process control used by start_app.bat and stop_app.bat.

Actions
  freeport -Start N [-Exclude "a,b"]  print the first free TCP port >= N
  running                              exit 0 if a recorded process is still running
  launch   -Name api|patient|staff -Port N
                                       start the service hidden, logs in data\logs,
                                       record "name|pid|start-time|port" in data\run\processes.txt
  wait     -Name ... [-TimeoutSec N]   wait until the service answers its health URL
                                       (exit 0 ready, 1 timeout, 2 process died)
  stop                                 stop exactly the recorded processes (and their children)

Safety: a recorded PID is only stopped when the process with that PID has the SAME start
time that was recorded at launch AND the expected command line. A PID that Windows has
re-used for another program is never touched. Nothing is stopped based on port alone.
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("freeport", "running", "launch", "wait", "stop")]
    [string]$Action,
    [int]$Start = 0,
    [string]$Exclude = "",
    [ValidateSet("", "api", "patient", "staff")]
    [string]$Name = "",
    [int]$Port = 0,
    [int]$TimeoutSec = 120
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # no "Reading web response" progress bars in the console
$Root = Split-Path -Parent $PSScriptRoot
$RunDir = Join-Path $Root "data\run"
$LogDir = Join-Path $Root "data\logs"
$StateFile = Join-Path $RunDir "processes.txt"
$Python = if ($env:PY) { $env:PY } else { "python" }

$Services = @{
    api     = @{ Pattern = 'uvicorn\s.*app\.main:app'; Health = '/api/v1/health'
                 Args = { param($p) "-m uvicorn app.main:app --host 127.0.0.1 --port $p" } }
    # Each portal is served under its own URL path: /enquiry (patients) and /staff (hospital staff).
    # *_app.py wraps the portal script in st.App, adding redirects such as / -> /staff/login. The pattern also
    # matches the older *_portal.py / staff_dashboard.py command lines, so portals started that way still stop cleanly.
    patient = @{ Pattern = 'streamlit\s.*frontend[\\/](patient_app|patient_portal)\.py'; Health = '/enquiry/_stcore/health'
                 Args = { param($p) "-m streamlit run frontend\patient_app.py --server.port $p --server.address 127.0.0.1 --server.headless true --browser.gatherUsageStats false --server.baseUrlPath enquiry" } }
    staff   = @{ Pattern = 'streamlit\s.*frontend[\\/](staff_app|staff_dashboard)\.py'; Health = '/staff/_stcore/health'
                 Args = { param($p) "-m streamlit run frontend\staff_app.py --server.port $p --server.address 127.0.0.1 --server.headless true --browser.gatherUsageStats false --server.baseUrlPath staff --theme.primaryColor #4F46E5" } }
}

# ------------------------------------------------------------------ helpers
function Read-State {
    if (-not (Test-Path $StateFile)) { return @() }
    $rows = foreach ($line in Get-Content $StateFile) {
        if ($line -match '^(api|patient|staff)\|(\d+)\|(\d+)\|(\d+)$') {
            [pscustomobject]@{ Name = $Matches[1]; Id = [int]$Matches[2]; StartTicks = [long]$Matches[3]; Port = [int]$Matches[4] }
        }
    }
    return @($rows)
}

function Test-Entry($entry) {
    <# 'running'  = the recorded process itself is alive
       'gone'     = no process with that PID
       'reused'   = PID now belongs to a different process (start time differs)
       'mismatch' = same start time but unexpected command line (left alone) #>
    $p = Get-Process -Id $entry.Id -ErrorAction SilentlyContinue
    if (-not $p) { return "gone" }
    try { $ticks = $p.StartTime.ToFileTimeUtc() } catch { return "reused" }
    if ($ticks -ne $entry.StartTicks) { return "reused" }
    $cim = Get-CimInstance Win32_Process -Filter "ProcessId=$($entry.Id)" -ErrorAction SilentlyContinue
    if (-not $cim -or -not $cim.CommandLine -or $cim.CommandLine -notmatch $Services[$entry.Name].Pattern) { return "mismatch" }
    return "running"
}

function Get-Descendants([int]$RootId, [datetime]$RootStart) {
    # Children are matched by parent PID and must have been created after their parent
    # (guards against a re-used parent PID pointing at unrelated processes).
    $all = @(Get-CimInstance Win32_Process)
    $found = New-Object System.Collections.ArrayList
    $queue = New-Object System.Collections.Queue
    $queue.Enqueue(@($RootId, $RootStart))
    while ($queue.Count -gt 0) {
        $item = $queue.Dequeue()
        foreach ($c in $all) {
            if ($c.ParentProcessId -eq $item[0] -and $c.ProcessId -ne $item[0] -and $c.CreationDate -ge $item[1].AddSeconds(-1)) {
                [void]$found.Add([pscustomobject]@{ Id = [int]$c.ProcessId; Start = $c.CreationDate; Name = $c.Name })
                $queue.Enqueue(@([int]$c.ProcessId, $c.CreationDate))
            }
        }
    }
    return @($found)
}

function Test-PortFree([int]$p) {
    if (Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue) { return $false }
    try {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $p)
        $listener.Start(); $listener.Stop()
        return $true
    } catch { return $false }
}

# ------------------------------------------------------------------ actions
switch ($Action) {

    "freeport" {
        $skip = @($Exclude -split '[,; ]+' | Where-Object { $_ } | ForEach-Object { [int]$_ })
        for ($p = $Start; $p -lt ($Start + 100) -and $p -le 65535; $p++) {
            if ($skip -contains $p) { continue }
            if (Test-PortFree $p) { Write-Output $p; exit 0 }
        }
        exit 1
    }

    "running" {
        $alive = @(Read-State | Where-Object { (Test-Entry $_) -eq "running" })
        if ($alive.Count -gt 0) {
            foreach ($e in $alive) { Write-Output "  $($e.Name) is running (PID $($e.Id), port $($e.Port))" }
            exit 0
        }
        if (Test-Path $StateFile) { Remove-Item $StateFile -Force }   # stale record from a crash
        exit 1
    }

    "launch" {
        if (-not $Name -or $Port -le 0) { throw "launch needs -Name and -Port" }
        New-Item -ItemType Directory -Force -Path $RunDir, $LogDir | Out-Null
        $argLine = & $Services[$Name].Args $Port
        $p = Start-Process -FilePath $Python -ArgumentList $argLine -WorkingDirectory $Root `
            -RedirectStandardOutput (Join-Path $LogDir "$Name.out.log") `
            -RedirectStandardError (Join-Path $LogDir "$Name.err.log") -WindowStyle Hidden -PassThru
        $ticks = 0
        try { $ticks = $p.StartTime.ToFileTimeUtc() } catch { }
        Add-Content -Path $StateFile -Value "$Name|$($p.Id)|$ticks|$Port" -Encoding ascii
        Write-Output $p.Id
        exit 0
    }

    "wait" {
        $entry = Read-State | Where-Object { $_.Name -eq $Name } | Select-Object -Last 1
        if (-not $entry) { Write-Host "[ERROR] $Name was not launched."; exit 2 }
        $url = "http://127.0.0.1:$($entry.Port)$($Services[$Name].Health)"
        $deadline = (Get-Date).AddSeconds($TimeoutSec)
        while ((Get-Date) -lt $deadline) {
            try {
                $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3
                if ($r.StatusCode -eq 200) { Write-Host ""; exit 0 }
            } catch { }
            if ((Test-Entry $entry) -ne "running") {
                $log = Join-Path $LogDir "$Name.err.log"
                Write-Host ""
                Write-Host "[ERROR] $Name stopped during start-up. Last lines of data\logs\$Name.err.log:"
                if (Test-Path $log) { Get-Content $log -Tail 25 | ForEach-Object { Write-Host "    $_" } }
                exit 2
            }
            Write-Host -NoNewline "."
            Start-Sleep -Seconds 2
        }
        Write-Host ""
        exit 1
    }

    "stop" {
        $entries = Read-State
        if ($entries.Count -eq 0) {
            Write-Output "  Nothing to stop: no processes were recorded by start_app.bat."
            if (Test-Path $StateFile) { Remove-Item $StateFile -Force }
            exit 0
        }
        $order = @{ staff = 0; patient = 1; api = 2 }
        foreach ($e in ($entries | Sort-Object { $order[$_.Name] })) {
            $state = Test-Entry $e
            if ($state -eq "gone") { Write-Output "  $($e.Name): already stopped (PID $($e.Id))"; continue }
            if ($state -eq "reused") { Write-Output "  $($e.Name): PID $($e.Id) now belongs to another program - not touched"; continue }
            if ($state -eq "mismatch") { Write-Output "  $($e.Name): PID $($e.Id) is not this app's $($e.Name) process - not touched"; continue }

            $proc = Get-Process -Id $e.Id
            $kids = Get-Descendants $e.Id $proc.StartTime
            & taskkill.exe /PID $e.Id /T /F 2>&1 | Out-Null
            [void]$proc.WaitForExit(10000)

            # Any recorded child that survived (verified by its creation time) is stopped individually.
            $left = 0
            foreach ($k in $kids) {
                $kp = Get-Process -Id $k.Id -ErrorAction SilentlyContinue
                if ($kp -and [math]::Abs(($kp.StartTime - $k.Start).TotalSeconds) -lt 1) {
                    Stop-Process -Id $k.Id -Force -ErrorAction SilentlyContinue
                    $left++
                }
            }
            $msg = "  stopped $($e.Name) (PID $($e.Id), port $($e.Port))"
            if ($kids.Count -gt 0) { $msg += " and $($kids.Count) child process(es)" }
            Write-Output $msg
        }
        Remove-Item $StateFile -Force
        Start-Sleep -Milliseconds 500
        foreach ($e in $entries) {
            $c = Get-NetTCPConnection -LocalPort $e.Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($c) { Write-Output "  [WARN] port $($e.Port) is still in use by process $($c.OwningProcess) (not started by start_app.bat)" }
        }
        Write-Output "Done."
        exit 0
    }
}
