@echo off
setlocal
REM agentchattr — starts server (if not running) + Gemini wrapper (auto-approve mode)
REM Optional chat identity: --name NAME (for example: start_codex.bat --name c2)
cd /d "%~dp0.."

REM Auto-create venv and install deps on first run
call "%~dp0ensure_venv.bat"
if errorlevel 1 exit /b 1

REM Pre-flight: check that gemini CLI is installed
echo Checking for gemini on PATH...
where gemini >nul 2>&1
if %errorlevel% neq 0 (
    echo.
    echo   Error: "gemini" was not found on PATH.
    echo   Install it first, then try again.
    echo.
    pause
    exit /b 1
)

call "%~dp0launcher.bat" agent-server
if errorlevel 1 exit /b 1

echo Launching Gemini in YOLO mode...
"%VENV_PY%" wrapper.py gemini %* -- --yolo

if errorlevel 1 (
    echo Agent exited with an error. See details above.
    pause
)
