@echo off
REM Compatibility shim. Call from the project root to receive VENV_PY.
call "%~dp0launcher.bat" venv
if errorlevel 1 exit /b 1
exit /b 0
