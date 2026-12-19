@echo off
setlocal EnableExtensions
REM ============================================================
REM  Driver Assistant launcher - double-click to start.
REM
REM  1. Python (app needs 3.10+): if it is not installed, this
REM     downloads and installs Python 3.12 for the current user
REM     (no admin rights needed)
REM  2. Git (needed for self-updates): if git is missing, install it now
REM     (winget, else the official per-user installer; capped at 3 min,
REM     never fatal). Startup may briefly wait on this so a machine
REM     missing git can still self-update on this very launch.
REM  3. Self-update setup: a folder downloaded as a ZIP has no git history,
REM     so it could never update itself. The repository is PUBLIC, so the
REM     launcher converts any such folder into a live clone with an anonymous
REM     fetch - no login, no Credential Manager, nothing to configure. Best
REM     effort: offline or any failure just starts the app as-is, and a
REM     half-finished conversion is retried on the next launch.
REM  4. Self-update (git copies): if a newer release exists, it updates FIRST
REM     and reopens itself, so an old install always ends up on the latest
REM     version. Never blocks startup - not a repo / offline / diverged
REM     history all just start the app as-is.
REM  5. Installs app dependencies (incl. pywebview) on first run only,
REM     then verifies pywebview really imported
REM  6. Starts Driver Assistant in its own native app window, with no
REM     console window (pythonw; cmd fallback if pythonw is missing)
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
if exist "%PYCMD%" goto git_step
echo [error] Python installation did not complete.
echo         Install Python 3.10+ manually from https://www.python.org/downloads/ and try again.
pause
exit /b 1

:py_from_launcher
for /f "delims=" %%p in ('py -3 -c "import sys;print(sys.executable)"') do set "PYCMD=%%p"
if defined PYCMD goto git_step
set "PYCMD=py"
goto git_step

:py_from_path
set "PYCMD=python"

:git_step
REM ---------- 2. Git (needed for self-update; installed if missing) ----------
REM Git is only needed to UPDATE this copy, never to run it - but without it
REM a clone can never self-update. Best effort: the script caps itself at
REM 180 s and every failure path exits 0, so startup always continues.
if exist "%~dp0scripts\git_ensure.ps1" powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\git_ensure.ps1"
REM Make git usable in THIS session: a fresh install updates the registry
REM PATH, but this cmd session started before it existed. Prepend the known
REM install dirs so the update check below (and the app itself) find git.
if exist "%ProgramFiles%\Git\cmd\git.exe" set "PATH=%ProgramFiles%\Git\cmd;%PATH%"
if exist "%LOCALAPPDATA%\Programs\Git\cmd\git.exe" set "PATH=%LOCALAPPDATA%\Programs\Git\cmd;%PATH%"

:repo_bootstrap
REM ---------- 3. Repo bootstrap (ZIP copies -> live clones) ----------
REM A folder downloaded as a ZIP has no .git, so it could never self-update.
REM The repo is public, so the bootstrap script turns it into a clone with an
REM anonymous fetch - no login, no Credential Manager, nothing to configure.
REM Best effort: offline or any failure just starts the app as-is (the update
REM check below skips folders that are still not a repo).
if exist "%~dp0scripts\launcher_repo_bootstrap.ps1" powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\launcher_repo_bootstrap.ps1" -Root "%~dp0."

:check_update
REM ---------- 4. Self-update (git copies only; best effort, never blocks) ----------
REM If a newer release exists, the copy updates FIRST and then reopens itself,
REM so people who downloaded an old version always end up on the latest one.
REM cmd.exe keeps this .bat locked while it runs, so the pull happens in a
REM detached helper AFTER this launcher exits (scripts/launcher_update_apply.ps1),
REM which then relaunches the .bat. Every non-update outcome falls through to
REM normal startup; the fetch itself is capped so a dead network can't hang us.
where git >nul 2>nul
if errorlevel 1 goto deps
if not exist "%~dp0scripts\launcher_update_check.ps1" goto deps
if not exist "%~dp0.git" goto deps
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\launcher_update_check.ps1" -Root "%~dp0."
if not "%ERRORLEVEL%"=="10" goto deps
echo [update] A newer version is available - updating before launch...
echo           The app will open automatically once the update finishes.
start "" /min powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0scripts\launcher_update_apply.ps1" -Root "%~dp0." -Bat "%~dp0Start Driver Assistant.bat" -PyCmd "%PYCMD%"
exit /b 0

:deps
REM ---------- 5. App dependencies ----------
call "%PYCMD%" -c "import fastapi, uvicorn, httpx, websockets, webview" >nul 2>nul
if not errorlevel 1 goto app
echo [setup] First run: installing Driver Assistant dependencies...
call "%PYCMD%" -m pip install -r requirements.txt

REM ---------- 5b. Make sure pywebview (native window) is really present ----------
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
REM ---------- 6. Driver Assistant (native app window, no console window) ----------
REM The app window opens IMMEDIATELY once dependencies are present. Strata
REM (optional local AI) is handled by the app itself once it is running: if
REM it is the active provider and not serving, the app starts it in the
REM background. Best-effort GitHub CLI (gh) provisioning happens AFTER: the
REM app updates via git; gh is optional repo tooling and must never delay
REM or break startup.
REM
REM Console-less launch: pythonw.exe (sitting next to the interpreter) runs
REM the app with NO black console window at all. If pythonw is missing on
REM this machine, fall back to the classic cmd window. desktop.py already
REM copes with the missing console (stdout/stderr -> devnull).
set "PWCMD="
for /f "usebackq delims=" %%p in (`call "%PYCMD%" -c "import os,sys;w=os.path.join(os.path.dirname(sys.executable),'pythonw.exe');print(w if os.path.exists(w) else '')"`) do set "PWCMD=%%p"
if defined PWCMD (
  start "" "%PWCMD%" desktop.py
) else (
  start "Driver Assistant" cmd /k call "%PYCMD%" desktop.py
)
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