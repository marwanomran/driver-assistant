@echo off
setlocal EnableExtensions
REM ============================================================
REM  Driver Assistant launcher - double-click to start.
REM
REM  1. Python (app needs 3.10+): if it is not installed, this
REM     downloads and installs Python 3.12 for the current user
REM     (no admin rights needed)
REM  2. Installs app dependencies (incl. pywebview) on first run only,
REM     then verifies pywebview really imported
REM  3. Starts Driver Assistant in its own native app window
REM
REM  Strata (OPTIONAL local AI) is handled entirely by the app itself: when
REM  it is the active provider and not serving, the app starts it in the
REM  background on launch. Nothing Strata-related runs in this launcher.
REM ============================================================
cd /d "%~dp0"

REM ---------- 1. Python ----------
REM Preferred: the "py" launcher with Python 3.10 or newer.
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 goto py_from_launcher
REM Fallback: python on PATH that really runs and is 3.10 or newer.
REM (A bare "where python" also matches the Microsoft Store stub, which is
REM  not a real interpreter - running it exits nonzero, so this check skips
REM  it and correctly falls through to the download/install below.)
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 goto py_from_path

REM Nothing usable found: download and install Python 3.12 (per-user install).
set "PYINSTALLER=%TEMP%\python-3.12.7-amd64.exe"
echo [setup] Python was not found - downloading the Python 3.12 installer (~26 MB)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -TimeoutSec 300 -Uri 'https://www.python.org/ftp/python/3.12.7/python-3.12.7-amd64.exe' -OutFile '%PYINSTALLER%' } catch { exit 1 }"
if exist "%PYINSTALLER%" goto py_install
echo [error] Could not download the Python installer.
echo         Check the internet connection and try again.
pause
exit /b 1

:py_install
echo [setup] Installing Python for this user (no admin needed)...
"%PYINSTALLER%" /quiet InstallAllUsers=0 PrependPath=1 Include_test=0
del "%PYINSTALLER%" >nul 2>nul
REM The installer puts Python here; PrependPath updates PATH for future sessions.
set "PYCMD=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if exist "%PYCMD%" goto deps
echo [error] Python installation did not complete.
echo         Install Python 3.10+ manually from https://www.python.org/downloads/ and try again.
pause
exit /b 1

:py_from_launcher
for /f "delims=" %%p in ('py -3 -c "import sys;print(sys.executable)"') do set "PYCMD=%%p"
if defined PYCMD goto deps
set "PYCMD=py"
goto deps

:py_from_path
set "PYCMD=python"

:deps
REM ---------- 2. App dependencies ----------
call "%PYCMD%" -c "import fastapi, uvicorn, httpx, websockets, webview" >nul 2>nul
if not errorlevel 1 goto app
echo [setup] First run: installing Driver Assistant dependencies...
call "%PYCMD%" -m pip install -r requirements.txt

REM ---------- 2b. Make sure pywebview (native window) is really present ----------
call "%PYCMD%" -c "import webview" >nul 2>nul
if not errorlevel 1 goto app
echo [setup] pywebview was not found - installing it now...
call "%PYCMD%" -m pip install pywebview
call "%PYCMD%" -c "import webview" >nul 2>nul
if not errorlevel 1 goto app
echo [error] pywebview could not be installed, but the native window needs it.
echo         Try manually:  python -m pip install pywebview
pause
exit /b 1

:app
REM ---------- 3. Driver Assistant (native app window, no browser) ----------
REM The app window opens IMMEDIATELY once dependencies are present. Strata
REM (optional local AI) is handled by the app itself once it is running: if
REM it is the active provider and not serving, the app starts it in the
REM background. Best-effort GitHub CLI (gh) provisioning happens AFTER: the
REM app updates via git; gh is optional repo tooling and must never delay
REM or break startup.
start "Driver Assistant" cmd /k call "%PYCMD%" desktop.py
call :gh_ensure
exit /b 0

REM ---------- subroutine: ensure GitHub CLI (gh) is available (best effort) ----------
REM Optional provisioning only. Never returns an error that stops the app:
REM every failure path exits 0 so the launcher continues to the app window.
:gh_ensure
where gh >nul 2>nul
if not errorlevel 1 exit /b 0
REM Already installed but not on this session's PATH yet.
if exist "%ProgramFiles%\GitHub CLI\gh.exe" exit /b 0
echo [setup] GitHub CLI (gh) was not found - installing it (optional, best effort)...
where winget >nul 2>nul
if errorlevel 1 (
  echo [warn] winget is not available - skipping the optional GitHub CLI install.
  exit /b 0
)
winget install --id GitHub.cli -e --silent --accept-source-agreements --accept-package-agreements >nul 2>nul
where gh >nul 2>nul
if not errorlevel 1 exit /b 0
if exist "%ProgramFiles%\GitHub CLI\gh.exe" exit /b 0
echo [warn] GitHub CLI could not be installed automatically - it is optional and the app will still run.
exit /b 0