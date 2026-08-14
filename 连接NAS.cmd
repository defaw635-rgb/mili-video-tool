@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
title MIXFLOW - 连接 NAS

echo ============================================================
echo   MIXFLOW NAS 连接助手
echo ============================================================
echo   请在运行混剪服务器的这台主机上操作。
echo   密码由 Windows 的 net use 命令读取，不会写入网页或数据库。
echo.

set "NAS_PATH="
set /p "NAS_PATH=请输入完整 NAS 共享路径（例如 \\192.168.25.250\视频剪辑）："
if not defined NAS_PATH (
  echo [失败] 路径不能为空。
  pause
  exit /b 1
)

if not "%NAS_PATH:~0,2%"=="\\" (
  echo [失败] 必须输入以 \\ 开头的 UNC 共享路径。
  pause
  exit /b 1
)

set "NAS_USER="
set /p "NAS_USER=请输入 NAS 用户名（没有专用账号可直接回车）："
echo.
echo 接下来 Windows 会要求输入密码；输入时屏幕不会显示字符。
if defined NAS_USER (
  net use "%NAS_PATH%" * /user:"%NAS_USER%" /persistent:yes
) else (
  net use "%NAS_PATH%" * /persistent:yes
)

if errorlevel 1 (
  echo.
  echo [失败] Windows 未能连接 NAS。请检查路径、账号、密码及 NAS 在线状态。
  echo 如果提示同一服务器存在不同账号连接，请先在资源管理器断开旧连接再重试。
  pause
  exit /b 1
)

dir "%NAS_PATH%" >nul 2>nul
if errorlevel 1 (
  echo.
  echo [警告] 已建立 Windows 连接，但当前账号仍无法读取该目录，请检查共享权限。
  pause
  exit /b 1
)

echo.
echo [完成] NAS 已连接并设置为持久连接。
echo 回到网页的目录窗口，点击“刷新”即可，无需重新输入密码。
pause

