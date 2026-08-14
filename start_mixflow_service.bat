@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title MIXFLOW - Start Server

set "MIXFLOW_URL=http://127.0.0.1:8000/health"
set "MIXFLOW_TASK=MIXFLOW-Intranet-Server"

powershell -NoProfile -Command "try { $r=Invoke-RestMethod -Uri '%MIXFLOW_URL%' -TimeoutSec 2; if($r.ok){exit 0}else{exit 1} } catch { exit 1 }" >nul 2>nul
if not errorlevel 1 goto ONLINE

echo Starting the MIXFLOW Windows background server...
schtasks /Query /TN "%MIXFLOW_TASK%" >nul 2>nul
if errorlevel 1 goto FALLBACK

schtasks /Run /TN "%MIXFLOW_TASK%" >nul
if errorlevel 1 goto FALLBACK
goto WAIT_SERVER

:FALLBACK
echo Scheduled task not found. Starting an independent background process.
start "" /b "%~dp0runtime\python\pythonw.exe" "%~dp0scripts\background_server.py"

:WAIT_SERVER
for /L %%I in (1,1,20) do (
  powershell -NoProfile -Command "try { $r=Invoke-RestMethod -Uri '%MIXFLOW_URL%' -TimeoutSec 2; if($r.ok){exit 0}else{exit 1} } catch { exit 1 }" >nul 2>nul
  if not errorlevel 1 goto ONLINE
  timeout /t 1 /nobreak >nul
)

echo.
echo [ERROR] The server did not start within 20 seconds.
echo Log: %~dp0logs\server\server.log
pause
exit /b 1

:ONLINE
set "MIXFLOW_LAN_URL=http://192.168.10.74:8000"
if exist "%~dp0runtime\server_url.txt" set /p "MIXFLOW_LAN_URL="<"%~dp0runtime\server_url.txt"
echo.
echo ============================================================
echo   MIXFLOW is running as a Windows background service
echo ============================================================
echo   Local: http://127.0.0.1:8000
echo   LAN:   %MIXFLOW_LAN_URL%
echo.
echo   Closing this window or Codex will NOT stop the server.
echo ============================================================
pause
exit /b 0

