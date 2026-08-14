@echo off
setlocal
cd /d "%~dp0"
title Create Mixer Platform Administrator
set "MIXER_PYTHON=%~dp0runtime\python\python.exe"
if not exist "%MIXER_PYTHON%" (
  echo [ERROR] Missing embedded Python. Check the V2 folder.
  pause
  exit /b 1
)
"%MIXER_PYTHON%" -c "import fastapi" >nul 2>nul
if errorlevel 1 (
  echo Installing required dependencies for the first run...
  "%MIXER_PYTHON%" -m pip install --index-url https://pypi.org/simple -r "%~dp0requirements_server.txt"
  if errorlevel 1 (
    echo [ERROR] Dependency installation failed.
    pause
    exit /b 1
  )
)
"%MIXER_PYTHON%" "%~dp0scripts\create_admin.py"
pause
