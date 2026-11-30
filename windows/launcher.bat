@echo off
REM Shared setup stages. Shims retain their original argument expansion and wrapper invocation.
if /i "%~1"=="agent-server" goto agent_server
if /i "%~1"=="venv" goto ensure_venv
if /i "%~1"=="create-venv" goto create_venv
exit /b 1

:create_venv
if exist ".venv\Scripts\python.exe" exit /b 0
echo Creating virtual environment...
python -m venv .venv
if errorlevel 1 exit /b 1
exit /b 0

:ensure_venv
echo Checking the Python environment...
call :create_venv
if errorlevel 1 (
    echo ERROR: could not create .venv. Is Python installed and on PATH?
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -c "import fastapi, uvicorn, mcp, regex" >nul 2>nul
if errorlevel 1 (
    echo Installing dependencies from requirements.txt...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo ERROR: dependency install failed. See the messages above.
        pause
        exit /b 1
    )
)
REM Use the interpreter directly. activate.bat hardcodes the original venv path.
set "VENV_PY=%CD%\.venv\Scripts\python.exe"
exit /b 0

:agent_server
REM Start the configured server if needed; show and retain startup errors.
echo Checking for the agentchattr server...
"%VENV_PY%" -c "import socket; from config_loader import load_config; socket.create_connection(('127.0.0.1', load_config()['server']['port']), 1)" >nul 2>&1
if errorlevel 1 (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0server_ctl.ps1" start
    if errorlevel 1 (
        echo Server startup failed. See details above.
        pause
        exit /b 1
    )
) else (
    echo agentchattr server is already listening.
)
exit /b 0
