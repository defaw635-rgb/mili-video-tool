@echo off
setlocal
cd /d "%~dp0"

set "PYTHON_EXE=%~dp0runtime\python\python.exe"
set "APP_FILE=%~dp0batch_video_mixer.py"

if not exist "%PYTHON_EXE%" (
  echo Start failed: runtime\python\python.exe was not found.
  echo Please make sure the whole tool folder was copied or extracted.
  echo Do not run this file from inside the zip archive.
  pause
  exit /b 1
)

if not exist "%APP_FILE%" (
  echo Start failed: batch_video_mixer.py was not found.
  pause
  exit /b 1
)

if not exist "%~dp0ffmpeg.exe" (
  echo Start failed: ffmpeg.exe was not found.
  pause
  exit /b 1
)

if not exist "%~dp0ffprobe.exe" (
  echo Start failed: ffprobe.exe was not found.
  pause
  exit /b 1
)

"%PYTHON_EXE%" "%APP_FILE%"

if errorlevel 1 (
  echo.
  echo The app exited with an error. Please screenshot this window.
  pause
)

endlocal
