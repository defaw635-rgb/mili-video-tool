@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title MIXFLOW - Install Auto Start

echo Installing the MIXFLOW Windows logon task for the current account...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_autostart.ps1"
if errorlevel 1 (
  echo [ERROR] Installation failed. Run this file as Administrator and retry.
  pause
  exit /b 1
)

echo.
echo [OK] MIXFLOW will start automatically after this Windows account logs on.
echo The server is already running in the background.
echo Closing this window or Codex will NOT stop the server.
pause
exit /b 0

