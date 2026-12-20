@echo off
setlocal
cd /d "%~dp0"
set "PY=C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if exist "%PY%" goto run
set "PY=python"
where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found.
  pause
  exit /b 1
)
:run
"%PY%" -u taskboard.py
pause
