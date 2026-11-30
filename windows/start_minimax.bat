@echo off
setlocal
REM agentchattr — starts server (if not running) + MiniMax API agent wrapper
REM Optional chat identity: --name NAME (for example: start_codex.bat --name c2)
REM Usage: start_minimax.bat
REM Requires MINIMAX_API_KEY environment variable.
cd /d "%~dp0.."

REM Auto-create venv and install deps on first run
call "%~dp0ensure_venv.bat"
if errorlevel 1 exit /b 1

REM Check API key
echo Checking for the MiniMax API key...
if "%MINIMAX_API_KEY%"=="" (
    echo.
    echo   Error: MINIMAX_API_KEY environment variable is not set.
    echo   Get an API key at https://platform.minimax.io
    echo   Then: set MINIMAX_API_KEY=your-key-here
    echo.
    pause
    exit /b 1
)

call "%~dp0launcher.bat" agent-server
if errorlevel 1 exit /b 1

echo Launching MiniMax...
"%VENV_PY%" wrapper_api.py minimax %*
if %errorlevel% neq 0 (
    echo.
    echo   Agent exited unexpectedly. Check the output above.
    pause
)
