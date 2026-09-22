@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title SmartCut Test - Stop

if not exist "%~dp0runtime_test\python\Scripts\python.exe" (
  echo [ERROR] 缺少独立测试运行环境。
  pause
  exit /b 2
)

"%~dp0runtime_test\python\Scripts\python.exe" "%~dp0scripts\stop_test_server.py"
if errorlevel 1 pause
exit /b %errorlevel%
