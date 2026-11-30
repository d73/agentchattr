# agentchattr server control: server_ctl.ps1 stop|start|restart
# Finds the server via the configured web port (config.toml + config.local.toml + AGENTCHATTR_* env),
# verifies the listener is this checkout's run.py, and never touches agent wrappers.
param([Parameter(Mandatory)][ValidateSet('stop', 'start', 'restart')][string]$Action)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
. "$PSScriptRoot\server_ctl_lib.ps1"
$venvPy = Join-Path $root '.venv\Scripts\python.exe'
$py = if (Test-Path $venvPy) { $venvPy } else { 'python' }
$runPath = Join-Path $root 'run.py'

# Malformed config cannot supply a data path. Use the environment override or the
# checkout default for the probe traceback, before the child can use configured logs.
$fallbackDir = if ($env:AGENTCHATTR_DATA_DIR) { $env:AGENTCHATTR_DATA_DIR } else { Join-Path $root 'data' }
$fallbackLog = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
    (Join-Path $fallbackDir 'server-startup.stderr.log'))
$probeCursor = Get-StartupLogCursor $fallbackLog
$prevEap = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
$probe = & $py $runPath --print-launch-config --startup-error-log $fallbackLog 2>&1
$probeExit = $LASTEXITCODE
$ErrorActionPreference = $prevEap
if ($probeExit -ne 0) {
    $details = Read-StartupLog $fallbackLog $probeCursor
    if (-not $details) { $details = $probe | Select-Object -Last 1 }
    Write-Error "Could not read the server configuration. Details: $details`nError log: $fallbackLog"
    exit 1
}
$launchConfig = $probe | Select-Object -Last 1 | ConvertFrom-Json
$port = [int]$launchConfig.port
$logDir = $launchConfig.data_dir

function Get-ServerPid {
    $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { $c.OwningProcess } else { $null }
}

function Get-Chain([int]$ProcId) {
    # the process and up to 3 ancestors (venv launcher -> interpreter), as @{ExecutablePath; CommandLine}
    $chain = @(); $cur = $ProcId
    for ($i = 0; $i -lt 4 -and $cur; $i++) {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$cur" -ErrorAction SilentlyContinue
        if (-not $p) { break }
        $chain += @{ ExecutablePath = $p.ExecutablePath; CommandLine = $p.CommandLine }
        $cur = $p.ParentProcessId
    }
    return $chain
}

function Stop-Server {
    Write-Host "Checking for the agentchattr server on port $port..."
    $srvPid = Get-ServerPid
    if (-not $srvPid) { Write-Host "No server is listening on port $port."; return }
    $chain = Get-Chain $srvPid
    if (-not (Test-ChainOwnsServer $chain $root)) {
        Write-Error "Port $port is held by PID $srvPid ($($chain[0].CommandLine)), which cannot be verified as this checkout's run.py ($root). Not stopping it. (A server started with a relative `python run.py` can't be identified: stop it manually once and relaunch with windows\start.bat.)"
        exit 2
    }
    # the process tree too: the venv python launcher can sit in front of the real interpreter
    $tree = @($srvPid) + @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$srvPid" | ForEach-Object { $_.ProcessId })
    Write-Host "Stopping agentchattr (PID $srvPid)..."
    & taskkill /PID $srvPid /T /F | Out-Null
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        $alive = $tree | Where-Object { Get-Process -Id $_ -ErrorAction SilentlyContinue }
        if (-not $alive -and -not (Get-ServerPid)) { Write-Host "agentchattr stopped (PID $srvPid)."; return }
        Start-Sleep -Milliseconds 300
    }
    Write-Error "Server PID $srvPid did not exit within 30s."
    exit 3
}

function Start-Server {
    Write-Host "Starting agentchattr on port $port..."
    if (Get-ServerPid) { Write-Error "Port $port is already in use; not starting."; exit 4 }
    if (-not (Test-Path $venvPy)) {
        Write-Host 'Creating virtual environment...'
        & python -m venv .venv; if ($LASTEXITCODE -ne 0) { Write-Error "venv creation failed."; exit 5 }
    }
    # Windows PowerShell 5.1 turns native stderr into a terminating error under 'Stop'; probe under 'Continue'.
    $prevEap = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    & $venvPy -c "import fastapi, uvicorn, mcp" *> $null
    $depsOk = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prevEap
    if (-not $depsOk) {
        Write-Host 'Installing dependencies from requirements.txt...'
        & $venvPy -m pip install -r requirements.txt; if ($LASTEXITCODE -ne 0) { Write-Error "pip install failed."; exit 5 }
    }
    $stdoutPath = Join-Path $logDir 'server-startup.stdout.log'
    $stderrPath = Join-Path $logDir 'server-startup.stderr.log'
    $stderrCursor = Get-StartupLogCursor $stderrPath
    $arguments = '"' + $runPath + '" --capture-server-output split --startup-error-log "' + $stderrPath + '"'
    $p = Start-Process -FilePath $venvPy -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden -PassThru
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        if ($p.HasExited) {
            $details = Read-StartupLog $stderrPath $stderrCursor
            Write-Error "Server exited during startup (code $($p.ExitCode)). Details: $details`nError log: $stderrPath`nOutput log: $stdoutPath"
            exit 6
        }
        $lp = Get-ServerPid
        if ($lp) {
            $parentOf = @{}
            Get-CimInstance Win32_Process | ForEach-Object { $parentOf[[int]$_.ProcessId] = [int]$_.ParentProcessId }
            if (Test-InTree ([int]$lp) $p.Id $parentOf) {
                Write-Host "agentchattr started (PID $lp). Open http://localhost:$port"
                return
            }
            Write-Error "Port $port is now held by PID $lp, which is not the server I launched (PID $($p.Id))."
            exit 8
        }
        Start-Sleep -Milliseconds 300
    }
    Write-Error "Server did not start listening on port $port within 30s. Error log: $stderrPath. Output log: $stdoutPath."
    exit 7
}

switch ($Action) {
    'stop'    { Stop-Server }
    'start'   { Start-Server }
    'restart' { Stop-Server; Start-Server }
}
