@echo off
setlocal EnableExtensions
REM ============================================================
REM  Knowledge Hub launcher - double-click to start.
REM
REM  Starts the hub server on port 8411, LOCAL-ONLY on this machine.
REM  The public domain knowledge.homelab.sarl reaches just the sync
REM  endpoints (via Traefik); the Hub UI itself stays on 127.0.0.1.
REM
REM  Accounts, machine tokens and the inbox live in this folder and
REM  are never touched by app updates. A console window opens with
REM  the server log - closing that window stops the hub, or run
REM  stop_hub.bat from anywhere.
REM
REM  The desktop app also runs this automatically when its IP check
REM  says this machine is the hub host (it sets DA_AUTO_HUB=1, which
REM  suppresses the keypress prompts below - nothing hangs unattended).
REM ============================================================

set "DA_DATA_DIR=C:\Users\Marwa\DriverAssistantHub"
set "DA_PORT=8411"
set "DA_HUB_MODE=1"

REM Already running? Nothing to do.
netstat -aon | findstr "LISTENING" | findstr ":8411 " >nul 2>nul
if not errorlevel 1 (
  echo [info] Knowledge Hub is already running on port 8411.
  echo         Open http://127.0.0.1:8411 - nothing else to do.
  if not "%DA_AUTO_HUB%"=="1" pause
  exit /b 0
)

REM ---------- Python (3.10+) ----------
set "PYCMD=py"
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 (
  python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
  if errorlevel 1 (
    echo [error] Python 3.10+ is required but was not found.
    if not "%DA_AUTO_HUB%"=="1" pause
    exit /b 1
  )
  set "PYCMD=python"
)

REM ---------- App folder ----------
REM Prefer the live install (the self-updating clone); fall back to the
REM dev clone while the hub feature is not in the live version yet.
set "APP_DIR=C:\Users\Marwa\Downloads\driver-assistant-1.0.9"
if not exist "%APP_DIR%\app\hub.py" set "APP_DIR=F:\driver-assistant"
if not exist "%APP_DIR%\app\server.py" (
  echo [error] Driver Assistant app not found - looked in:
  echo         %APP_DIR%
  if not "%DA_AUTO_HUB%"=="1" pause
  exit /b 1
)

REM ---------- Dependencies (first run only) ----------
call "%PYCMD%" -c "import fastapi, uvicorn, httpx" >nul 2>nul
if errorlevel 1 (
  echo [setup] First run: installing dependencies...
  call "%PYCMD%" -m pip install -r "%APP_DIR%\requirements.txt"
)

echo Starting Knowledge Hub - open http://127.0.0.1:8411 in a moment.
start "Knowledge Hub" /D "%APP_DIR%" cmd /k call "%PYCMD%" -m app.server
exit /b 0