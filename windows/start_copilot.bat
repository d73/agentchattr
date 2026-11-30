@echo off
setlocal
REM agentchattr - starts server (if not running) + GitHub Copilot CLI wrapper
REM Optional chat identity: --name NAME (for example: start_codex.bat --name c2)
REM Usage: start_copilot.bat
REM Requires the copilot CLI on PATH. First launch prompts GitHub login.
cd /d "%~dp0.."

REM Auto-create venv and install deps on first run
call "%~dp0ensure_venv.bat"
if errorlevel 1 exit /b 1

REM Pre-flight: check that copilot CLI is installed
echo Checking for copilot on PATH...
where copilot >nul 2>&1
if %errorlevel% neq 0 (
    echo.
    echo   Error: "copilot" was not found on PATH.
    echo   Install with: npm install -g @github/copilot
    echo   See https://github.com/github/copilot-cli for details.
    echo.
    pause
    exit /b 1
)

call "%~dp0launcher.bat" agent-server
if errorlevel 1 exit /b 1

echo Launching GitHub Copilot...
"%VENV_PY%" wrapper.py copilot %*
if %errorlevel% neq 0 (
    echo.
    echo   Agent exited unexpectedly. Check the output above.
    pause
)
