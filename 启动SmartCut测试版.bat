@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title SmartCut Test - Start

set "TEST_URL=http://127.0.0.1:18081"
set "HEALTH_URL=%TEST_URL%/health"
set "TEMP=%~dp0temp_test"
set "TMP=%~dp0temp_test"
set "HF_HOME=%~dp0cache_test\huggingface"
set "TRANSFORMERS_CACHE=%~dp0cache_test\transformers"
set "XDG_CACHE_HOME=%~dp0cache_test"

if not exist "%TEMP%" mkdir "%TEMP%"
if not exist "%HF_HOME%" mkdir "%HF_HOME%"

powershell -NoProfile -Command "try { $r=Invoke-RestMethod -Uri '%HEALTH_URL%' -TimeoutSec 2; if($r.ok){exit 0}else{exit 1} } catch { exit 1 }" >nul 2>nul
if not errorlevel 1 goto OPEN_PAGE

if not exist "%~dp0runtime_test\python\Scripts\pythonw.exe" goto MISSING_RUNTIME
if not exist "%~dp0server_config.json" goto MISSING_CONFIG

start "" /b "%~dp0runtime_test\python\Scripts\pythonw.exe" "%~dp0scripts\test_background_server.py"

for /L %%I in (1,1,40) do (
  powershell -NoProfile -Command "try { $r=Invoke-RestMethod -Uri '%HEALTH_URL%' -TimeoutSec 2; if($r.ok){exit 0}else{exit 1} } catch { exit 1 }" >nul 2>nul
  if not errorlevel 1 goto OPEN_PAGE
  powershell -NoProfile -Command "Start-Sleep -Milliseconds 750"
)

echo [ERROR] SmartCut 测试版未能在 40 秒内启动。
echo 日志：%~dp0logs_test\server\server.log
pause
exit /b 1

:OPEN_PAGE
start "" "%TEST_URL%"
exit /b 0

:MISSING_RUNTIME
echo [ERROR] 缺少独立测试运行环境：runtime_test\python\Scripts\pythonw.exe
pause
exit /b 2

:MISSING_CONFIG
echo [ERROR] 缺少测试配置：server_config.json
pause
exit /b 3
