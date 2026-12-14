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
REM  3. Installs Strata if it is not on this machine
REM  4. If Strata is not serving, opens its interactive setup window so you
REM     pick the model that fits THIS computer (nothing is pre-chosen or
REM     pre-downloaded), then downloads it
REM  5. Starts Driver Assistant in its own native app window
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
if not errorlevel 1 goto strata_install
echo [setup] First run: installing Driver Assistant dependencies...
call "%PYCMD%" -m pip install -r requirements.txt

REM ---------- 2b. Make sure pywebview (native window) is really present ----------
call "%PYCMD%" -c "import webview" >nul 2>nul
if not errorlevel 1 goto strata_install
echo [setup] pywebview was not found - installing it now...
call "%PYCMD%" -m pip install pywebview
call "%PYCMD%" -c "import webview" >nul 2>nul
if not errorlevel 1 goto strata_install
echo [error] pywebview could not be installed, but the native window needs it.
echo         Try manually:  python -m pip install pywebview
pause
exit /b 1

:strata_install
REM ---------- 3. Strata: install if missing ----------
set "STRATA_CLI=%LOCALAPPDATA%\Strata\terminal\current\bin\strata.cmd"
if exist "%STRATA_CLI%" goto strata_server
echo [setup] Strata was not found - installing it now (no admin rights needed)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm -TimeoutSec 120 https://github.com/Niko1221/Strata/releases/latest/download/install.ps1 | iex"
if exist "%STRATA_CLI%" goto strata_server
echo [error] Strata installation failed.
echo         Open PowerShell and run the official installer, then start this file again:
echo         irm https://github.com/Niko1221/Strata/releases/latest/download/install.ps1 ^| iex
pause
exit /b 1

:strata_server
REM ---------- 4. Strata server: start in its own window if not up ----------
call :strata_up
if not errorlevel 1 goto app
echo [strata] Strata is not serving yet.

:launch_strata
REM Interactive setup - every computer is different, so no model is
REM pre-chosen or pre-downloaded here. The Strata screens list any saved
REM presets first; a new machine goes through the model catalog, which marks
REM each model fits / tight / does not fit for this graphics card and RAM,
REM then downloads what you picked.
echo [strata] Opening the Strata window - choose a model for this computer...
echo [strata]   Arrows select, Enter continues, ? explains a screen, q quits.
echo [strata]   Tip: keep the defaults - port 8080 - so the app can connect.
start "Strata" cmd /k call "%STRATA_CLI%" launch

:wait_loop
echo [strata] Waiting for the server - up to 5 minutes.
echo [strata] Choose/download in the Strata window if needed; the app starts
echo [strata] anyway and begins classifying once Strata is ready.
set /a waits=0
:wait_inner
call :strata_up
if not errorlevel 1 goto strata_ready
set /a waits+=1
if %waits% lss 60 goto wait_tick
goto strata_timeout
:wait_tick
ping -n 6 127.0.0.1 >nul
goto wait_inner

:strata_ready
echo [ok] Strata is ready at http://127.0.0.1:8080
goto app

:strata_timeout
echo [warn] Strata is still loading after 5 minutes - starting the app anyway.
echo [warn] It will begin classifying once Strata is ready.

:app
REM ---------- 5. Driver Assistant (native app window, no browser) ----------
REM Best-effort GitHub CLI (gh) provisioning BEFORE the app opens. The app
REM updates via git; gh is optional repo tooling. This must never block or
REM break the app — if gh is present or cannot be installed, it just continues.
call :gh_ensure
start "Driver Assistant" cmd /k call "%PYCMD%" desktop.py
exit /b 0

REM ---------- subroutine: is the Strata server responding? ----------
:strata_up
where curl >nul 2>nul
if not errorlevel 1 goto up_curl
call "%PYCMD%" -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/v1/models', timeout=3).status==200 else 1)" >nul 2>nul
exit /b %errorlevel%

:up_curl
curl -s -m 3 -o nul http://127.0.0.1:8080/v1/models
exit /b %errorlevel%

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