# Pure helpers for server_ctl.ps1 (dot-sourced; unit-tested with mocked process data).

function Split-CommandLine([string]$CommandLine) {
    $out = @()
    foreach ($m in [regex]::Matches($CommandLine, '"([^"]*)"|(\S+)')) {
        $out += $(if ($m.Groups[1].Success) { $m.Groups[1].Value } else { $m.Groups[2].Value })
    }
    return $out
}

function Get-PythonScript([string]$CommandLine) {
    # Returns the script a Python interpreter command line executes, or $null when the executable is not
    # Python or the run is -c/-m/stdin (no script file). Only the interpreter's own script position counts.
    $tokens = @(Split-CommandLine $CommandLine)
    if ($tokens.Count -lt 2) { return $null }
    $exeName = ($tokens[0] -split '[\x5C/]')[-1]
    if ($exeName -notmatch '^pythonw?(\d+(\.\d+)*)?(\.exe)?$') { return $null }
    for ($i = 1; $i -lt $tokens.Count; $i++) {
        $a = $tokens[$i]
        if ($a -eq '-' -or $a -eq '--') { return $null }
        if ($a -match '^-[A-Za-z]') {
            if ($a -cmatch '^-[A-Za-z]*[cm]') { return $null }        # -c / -m: no script file
            if ($a -ceq '-W' -or $a -ceq '-X') { $i++ }               # options that take a separate value
            continue
        }
        if ($a -match '^--') { continue }
        return $a                                                      # first positional = the script
    }
    return $null
}

function Test-OwnsServer($Proc, $Root) {
    # $Proc: @{ ExecutablePath; CommandLine }. True only for a Python interpreter whose script is this checkout's run.py:
    #  - an absolute script path that resolves to <Root>\run.py, or
    $script = Get-PythonScript $Proc.CommandLine
    if (-not $script) { return $false }
    $rootFull = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    $want = Join-Path $rootFull 'run.py'
    if ([IO.Path]::IsPathRooted($script)) {
        return [string]::Equals([IO.Path]::GetFullPath($script), $want, 'OrdinalIgnoreCase')
    }
    # A bare/relative run.py cannot be tied to a checkout (a running process's cwd is not readable): refuse.
    return $false
}

function Test-ChainOwnsServer($Chain, $Root) {
    # $Chain: the listener and its ancestors (listener first). The venv launcher may be the parent of the real interpreter.
    foreach ($p in $Chain) { if (Test-OwnsServer $p $Root) { return $true } }
    return $false
}

function Test-InTree([int]$ListenerPid, [int]$LaunchedPid, $ParentOf) {
    # $ParentOf: hashtable pid -> parent pid. True if the listener is the launched process or a descendant.
    $cur = $ListenerPid
    for ($i = 0; $i -lt 8 -and $cur; $i++) {
        if ($cur -eq $LaunchedPid) { return $true }
        $cur = $ParentOf[$cur]
    }
    return $false
}

function Get-StartupLogCursor([string]$Path) {
    $file = Get-Item -LiteralPath $Path -ErrorAction SilentlyContinue
    $marker = if ($file) {
        Get-Item -LiteralPath (Join-Path $file.DirectoryName ('.' + $file.Name + '.started')) -ErrorAction SilentlyContinue
    }
    @{
        Offset = [long]$file.Length
        Created = $file.CreationTimeUtc
        Started = $marker.LastWriteTimeUtc
    }
}

function Read-StartupLog([string]$Path, $Cursor, [int]$MaxBytes = 4096) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return '' }
    $current = Get-StartupLogCursor $Path
    $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
    $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share)
    try {
        $length = $stream.Length
        $offset = if ($current.Created -eq $Cursor.Created -and $current.Started -eq $Cursor.Started -and
            $length -ge $Cursor.Offset) { $Cursor.Offset } else { 0 }
        $start = [Math]::Max($offset, $length - $MaxBytes)
        $count = [int]($length - $start)
        if ($count -le 0) { return '' }
        $null = $stream.Seek($start, [IO.SeekOrigin]::Begin)
        $buffer = New-Object byte[] $count
        $read = $stream.Read($buffer, 0, $count)
        $details = [Text.Encoding]::UTF8.GetString($buffer, 0, $read).Trim()
        if ($start -gt $offset) { $details = "[Earlier startup output omitted]`n$details" }
        return $details
    } finally {
        $stream.Dispose()
    }
}
