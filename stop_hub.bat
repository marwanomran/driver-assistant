@echo off
setlocal EnableExtensions
REM ============================================================
REM  Stops the Knowledge Hub (port 8411). Safe to run anytime -
REM  does nothing when the hub is not running.
REM ============================================================

set "FOUND=0"
for /f "tokens=5" %%p in ('netstat -aon ^| findstr "LISTENING" ^| findstr ":8411 "') do (
  echo Stopping Knowledge Hub - process %%p
  taskkill /pid %%p /f >nul 2>nul
  set "FOUND=1"
)

REM Close the console window if it is still open (best effort).
taskkill /fi "WINDOWTITLE eq Knowledge Hub*" /f >nul 2>nul

if "%FOUND%"=="1" (
  echo Knowledge Hub stopped.
) else (
  echo Knowledge Hub is not running - nothing to stop.
)
pause