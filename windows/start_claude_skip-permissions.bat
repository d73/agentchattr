@echo off
setlocal
REM agentchattr — starts server (if not running) + Claude wrapper (auto-approve mode)
REM Optional chat identity: --name NAME (for example: start_codex.bat --name c2)
cd /d "%~dp0.."

REM Auto-create venv and install deps on first run
call "%~dp0ensure_venv.bat"
if errorlevel 1 exit /b 1

REM Pre-flight: check that claude CLI is installed
echo Checking for claude on PATH...
where claude >nul 2>&1
if %errorlevel% neq 0 (
    echo.
    echo   Error: "claude" was not found on PATH.
    echo   Install it first, then try again.
    echo.
    pause
    exit /b 1
)

call "%~dp0launcher.bat" agent-server
if errorlevel 1 exit /b 1

echo Launching Claude in auto-approve mode...
"%VENV_PY%" wrapper.py claude --dangerously-skip-permissions %*
if %errorlevel% neq 0 (
    echo.
    echo   Agent exited unexpectedly. Check the output above.
    pause
)
