"""Git-based self-update for Driver Assistant.

The app folder IS a git working copy (clone of the GitHub repo). Updates are
plain git fast-forwards against origin — no release zips, no packaging.

Design rules:
  * NEVER crashes the app: every git operation is wrapped; failures become
    "updates unavailable" states in the UI, not exceptions.
  * Throttled: a background check runs at most once per CHECK_THROTTLE_SECONDS
    (unless forced from the UI). The last check time is stored in the DB.
  * Notify-only: the app never restarts on its own. "Update now" runs safety
    gates, then hands off to a detached updater script (written to the data
    dir) that waits for this process to exit, fast-forwards, refreshes
    dependencies if requirements.txt changed, restarts via the launcher .bat,
    and writes the result to a state file the app reads on next start.
  * Non-git copies (frozen builds, plain folders): updates are unavailable
    and every endpoint degrades gracefully.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Optional

from . import db
from .config import DATA_DIR, PORT

CHECK_THROTTLE_SECONDS = 30 * 60   # background checks are throttled to this
UPDATE_STATE_NAME = "update_result.json"


# ---------------- git plumbing ----------------

def _git(args: list[str], cwd: str = None, timeout: int = 90) -> tuple[int, str, str]:
    """Run git and return (returncode, stdout, stderr). Never raises."""
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True,
            timeout=timeout, creationflags=flags,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", "git is not installed or not on PATH"
    except subprocess.TimeoutExpired:
        return 124, "", "git timed out"
    except Exception as e:  # pragma: no cover - defensive
        return 1, "", str(e)


def repo_root() -> Optional[str]:
    """Absolute path of the git working-copy root, or None if not a repo."""
    code, out, _ = _git(["rev-parse", "--show-toplevel"])
    if code != 0 or not out:
        return None
    return out


def _is_repo(root: Optional[str]) -> bool:
    if not root:
        return False
    code, _, _ = _git(["rev-parse", "--git-dir"], cwd=root, timeout=10)
    return code == 0


def _git_dir(root: str) -> str:
    code, out, _ = _git(["rev-parse", "--absolute-git-dir"], cwd=root, timeout=10)
    return out if code == 0 and out else os.path.join(root, ".git")


def _fetch(root: str) -> tuple[bool, str]:
    """git fetch origin. Returns (ok, error_message)."""
    code, _, err = _git(["fetch", "origin", "--prune"], cwd=root, timeout=120)
    return (code == 0, "" if code == 0 else (err or f"git fetch failed (exit {code})"))


def _behind_ahead(root: str) -> tuple[int, int]:
    """(behind, ahead) counts of HEAD vs origin/<current-branch>."""
    code, branch, _ = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=root, timeout=10)
    if code != 0 or not branch or branch == "HEAD":
        return 0, 0
    code, counts, _ = _git(
        ["rev-list", "--left-right", "--count", f"HEAD...origin/{branch}"],
        cwd=root, timeout=15)
    if code != 0 or not counts:
        return 0, 0
    try:
        ahead, behind = (int(x) for x in counts.split())
        return behind, ahead
    except ValueError:
        return 0, 0


def _latest_tag(root: str) -> Optional[str]:
    code, out, _ = _git(["describe", "--tags", "--abbrev=0"], cwd=root, timeout=10)
    return out if code == 0 and out else None


def _short_sha(root: str) -> str:
    code, out, _ = _git(["rev-parse", "--short", "HEAD"], cwd=root, timeout=10)
    return out if code == 0 else ""


# ---------------- state helpers ----------------

def _setting(key: str, default):
    try:
        val = db.get_setting(key)
    except Exception:
        return default
    return default if val is None else val


# v1.0.12 — update flow fixes: "Check for updates" button returns the same
# {version, status} envelope as the status endpoint; the app closes itself on
# "Update now" and the updater script ALWAYS restarts it (even on failure),
# logs every step to %TEMP%, and writes the state file BOM-less (json.load
# chokes on a BOM); the index is served no-store and the browser polls-then-
# reloads after an update.
def version_string() -> dict:
    """{version, sha, tag, repo} of the folder on disk RIGHT NOW. Never raises.

    This is a live git query: after an external pull it already reports the
    new version even though the running process still has the old code in
    memory. Use RUNNING_VERSION / running_version() for what the app is
    actually executing."""
    root = repo_root()
    if not _is_repo(root):
        return {"version": "dev", "sha": "", "tag": "", "repo": False}
    tag = _latest_tag(root)
    sha = _short_sha(root)
    version = tag or f"{sha or 'dev'}"
    return {"version": version, "sha": sha, "tag": tag or "", "repo": True}


# Captured once, at import: import time is exactly when this process loaded
# its code, so this is the honest "running copy". Reporting version_string()
# live would claim versions the process never loaded (e.g. after a git pull
# that lands while the app keeps running).
RUNNING_VERSION = version_string()


def running_version() -> dict:
    """The version THIS process is actually running. Never raises."""
    return dict(RUNNING_VERSION)


def restart_pending() -> Optional[dict]:
    """None when the folder matches the running copy, else {version, sha} of
    the newer files on disk — i.e. the folder was updated but the app has not
    been restarted yet. Never raises."""
    disk = version_string()
    run = RUNNING_VERSION
    if not disk["repo"] or not run["repo"]:
        return None
    if (disk["version"], disk["sha"]) == (run["version"], run["sha"]):
        return None
    return {"version": disk["version"], "sha": disk["sha"]}


def check(force: bool = False) -> dict:
    """Compare local HEAD against origin, and the running copy against the
    folder. Returns a status dict; never raises.

    Statuses: repo=false (not a git copy) | ok (up to date) | update
    (behind origin — OR the folder already holds newer code than THIS process,
    i.e. a restart is pending) | diverged (local commits not on origin) |
    error. Background calls are throttled unless force=True."""
    root = repo_root()
    if not _is_repo(root):
        return {"status": "repo=false", "message": "This copy is not a git "
                "repository — updates are unavailable."}
    last = _setting("update_last_check_ts", 0.0)
    if not force and time.time() - float(last or 0) < CHECK_THROTTLE_SECONDS:
        return {"status": "throttled", "message": "Checked recently — use the "
                "Check for updates button to force a check."}
    db.set_setting("update_last_check_ts", time.time())
    ok, err = _fetch(root)
    if not ok:
        return {"status": "error", "message": err, "offline": True}
    behind, ahead = _behind_ahead(root)
    ver = running_version()   # what we RUN, not what the folder holds
    if behind > 0 and ahead == 0:
        return {"status": "update", "behind": behind, "ahead": ahead,
                "current": ver, "message": f"Update available — {behind} "
                f"commit{'s' if behind != 1 else ''} behind."}
    if behind > 0 and ahead > 0:
        return {"status": "diverged", "behind": behind, "ahead": ahead,
                "current": ver, "message": f"This copy has {ahead} local commit"
                f"{'s' if ahead != 1 else ''} not on the remote — resolve them "
                f"before updating."}
    pending = restart_pending()
    if pending:
        # Folder is up to date with origin, but THIS process still runs older
        # code (e.g. an external pull landed while the app kept running). The
        # user-facing fix is a restart: "Update now" fast-forwards (no-op),
        # then reopens the app on the newer files via the launcher.
        cur = ver.get("version") or "an older version"
        return {"status": "update", "behind": 0, "ahead": 0, "current": ver,
                "restart": True,
                "message": f"Restart needed — this app is running {cur}, but "
                           f"the app folder is already on {pending['version']}. "
                           f"Update now reopens the app on the new version."}
    return {"status": "ok", "behind": 0, "ahead": 0, "current": ver,
            "message": "Up to date."}


# ---------------- update safety gates ----------------

def update_gates() -> dict:
    """Safety checks that must pass before applying an update. Never raises."""
    root = repo_root()
    if not _is_repo(root):
        return {"ok": False, "reason": "This copy is not a git repository."}
    code, porcelain, err = _git(["status", "--porcelain"], cwd=root, timeout=30)
    if code != 0:
        return {"ok": False, "reason": f"git status failed: {err or 'exit ' + str(code)}"}
    # Only MODIFIED/STAGED tracked files block an update: UNTRACKED files (a
    # user's own .bat, notes, …) can never be harmed by a fast-forward — if an
    # incoming commit ever collides with one, the updater script's pull fails
    # cleanly, reports it and reopens the app anyway. Blocking on untracked
    # files would make every "Update now" dead-end for perfectly safe trees.
    lines = [l.strip() for l in porcelain.splitlines() if l.strip()]
    dirty = [l for l in lines if not l.startswith("??")]
    if dirty:
        # Name the folder AND the dirty files: "working tree is not clean"
        # alone is a dead end — the user can't tell WHICH copy is dirty.
        shown = "; ".join(dirty[:10])
        if len(dirty) > 10:
            shown += f"; … and {len(dirty) - 10} more"
        return {"ok": False, "reason": f"Working tree is not clean — commit "
                f"or stash the local changes in {root} before updating: "
                f"{shown}"}
    behind, ahead = _behind_ahead(root)
    if ahead > 0:
        return {"ok": False, "reason": f"Local commits diverge from the remote "
                f"({ahead} ahead) — fast-forward is not possible."}
    if behind == 0:
        # Restart-only case: the folder IS origin, but THIS process still runs
        # older code (an external pull landed while the app kept running). The
        # fix is a restart: "Update now" fast-forwards (no-op) and reopens the
        # app on the newer files via the launcher. Without a pending restart
        # there is truly nothing to do.
        if restart_pending():
            return {"ok": True, "behind": 0, "ahead": 0, "root": root,
                    "restart_only": True}
        return {"ok": False, "reason": "Already up to date — nothing to update."}
    code, _, err = _git(["rev-parse", "--verify", "origin/HEAD"], cwd=root, timeout=15)
    if code != 0:
        return {"ok": False, "reason": "No remote tracking branch found "
                "(origin/HEAD missing) — re-clone the repository."}
    return {"ok": True, "behind": behind, "ahead": ahead, "root": root}


# ---------------- detached updater script ----------------

def _bat_path(root: str) -> Optional[str]:
    """The launcher .bat inside the repo (fallback relaunch path only)."""
    for name in os.listdir(root):
        if name.lower().endswith(".bat") and "driver assistant" in name.lower():
            return os.path.join(root, name)
    bats = [f for f in os.listdir(root) if f.lower().endswith(".bat")]
    return os.path.join(root, bats[0]) if bats else None


def write_update_script() -> dict:
    """Write the detached updater script + state file into the data dir and
    launch it. The script: waits for this process to exit, fast-forwards the
    repo, refreshes requirements if changed, RESTARTS THE APP via the launcher
    .bat (the proven path — desktop.py only if the .bat is missing), verifies
    the local port answers again, and writes the outcome to update_result.json
    (read on next start). The caller closes the app right after this returns,
    so the script ALWAYS restarts the app — even when the pull fails — and
    logs every step to %TEMP% (same log file as the launcher helper, so one
    file explains every update attempt). Never raises.

    v1.0.16: the PowerShell hand-off launches WITHOUT DETACHED_PROCESS. That
    flag made powershell.exe exit with code 0 without executing a single line
    of the script (proven by a launch-flag probe matrix), so "Update now"
    closed the app and never reopened it. CREATE_NO_WINDOW alone is enough
    for a silent hand-off — never add DETACHED_PROCESS back."""
    root = repo_root()
    if not root or not _is_repo(root):
        return {"ok": False, "error": "This copy is not a git repository."}
    os.makedirs(DATA_DIR, exist_ok=True)
    script = os.path.join(DATA_DIR, "update_apply.ps1")
    state = os.path.join(DATA_DIR, UPDATE_STATE_NAME)
    bat = _bat_path(root)
    desktop = os.path.join(root, "desktop.py")
    req_backup = os.path.join(DATA_DIR, "requirements.before.txt")
    git_dir = _git_dir(root)
    py = sys.executable
    log = os.path.join(tempfile.gettempdir(), "driver-assistant-selfupdate.log")
    try:
        # Snapshot requirements BEFORE the pull so we can detect changes.
        req_src = os.path.join(root, "requirements.txt")
        if os.path.exists(req_src):
            shutil.copyfile(req_src, req_backup)
        lines = [
            "$ErrorActionPreference = 'Continue'",
            f"$root = '{root}'",
            f"$gitdir = '{git_dir}'",
            f"$state = '{state}'",
            f"$reqBackup = '{req_backup}'",
            f"$py = '{py}'",
            f"$bat = '{bat or ''}'",
            f"$desktop = '{desktop}'",
            f"$log = '{log}'",
            f"$port = {PORT}",
            "function Log($msg) {",
            "  \"{0} {1}\" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg | Add-Content -LiteralPath $log -Encoding UTF8",
            "}",
            "function Write-State($status, $detail) {",
            "  try {",
            "    $obj = @{ status = $status; detail = $detail; ts = (Get-Date).ToString('o') }",
            "    $json = $obj | ConvertTo-Json -Compress",
            "    # UTF-8 WITHOUT a BOM: the app reads this with plain utf-8",
            "    # (json.load chokes on a BOM), matching the launcher helper.",
            "    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)",
            "    [System.IO.File]::WriteAllText($state, $json, $utf8NoBom)",
            "    Log ('state written: ' + $status)",
            "  } catch { Log ('could not write state: ' + $_.Exception.Message) }",
            "}",
            "Log 'in-app updater started'",
            "# Wait for the app process to exit (max 60 s).",
            f"$p = Get-Process -Id {os.getpid()} -ErrorAction SilentlyContinue",
            "if ($p) { $p.WaitForExit(60000) | Out-Null }",
            "Start-Sleep -Milliseconds 500",
            "# Fast-forward only.",
            "Set-Location $root",
            "# Move aside untracked files the incoming merge would OVERWRITE so the",
            "# pull can succeed (git refuses an ff when an untracked local file",
            "# collides with a path the merge adds). Backups stay under .git.",
            "$gitdir2 = ''",
            "$branch = ''",
            "try {",
            "  $gitdir2 = (& git rev-parse --absolute-git-dir 2>$null) | Select-Object -First 1",
            "  if (-not $gitdir2) { $gitdir2 = Join-Path $root '.git' }",
            "  $branch = (& git rev-parse --abbrev-ref HEAD 2>$null) | Select-Object -First 1",
            "  # Best-effort fetch so the conflict detection below sees the CURRENT",
            "  # remote (the app's check may have fetched minutes ago). Never fatal.",
            "  & git fetch origin --prune 2>&1 | Out-Null",
            "} catch { }",
            "if ($branch -and $branch -ne 'HEAD') {",
            "  try {",
            "    $incoming = @(& git diff --name-only HEAD \"origin/$branch\" 2>$null | Where-Object { $_ })",
            "    if ($incoming.Count -gt 0) {",
            "      $untracked = @(& git ls-files --others 2>$null | Where-Object { $_ })",
            "      $conflicts = @($incoming | Where-Object { $untracked -contains $_ })",
            "      if ($conflicts.Count -gt 0) {",
            "        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'",
            "        foreach ($f in $conflicts) {",
            "          $src = Join-Path $root $f",
            "          $dst = Join-Path (Join-Path $gitdir2 'da_update_backup') \"$stamp\\$f\"",
            "          $dstDir = Split-Path -Parent $dst",
            "          if (-not (Test-Path -LiteralPath $dstDir)) { New-Item -ItemType Directory -Path $dstDir -Force | Out-Null }",
            "          Move-Item -LiteralPath $src -Destination $dst -Force",
            "          Log ('moved untracked ' + $f + ' aside to .git\\da_update_backup\\' + $stamp)",
            "        }",
            "      }",
            "    }",
            "  } catch { Log ('could not clear conflicting untracked files: ' + $_.Exception.Message) }",
            "}",
            "& git pull --ff-only 2>&1 | Out-String | Write-Host",
            "$exit = $LASTEXITCODE",
            "Log ('git pull --ff-only exit=' + $exit)",
            "if ($exit -eq 0) {",
            "  # Success: clear the failure marker so a later update is announced.",
            "  try {",
            "    $markerPath = Join-Path $gitdir2 'da_update_state.json'",
            "    if (Test-Path -LiteralPath $markerPath) { Remove-Item -LiteralPath $markerPath -Force }",
            "  } catch { }",
            "  # Refresh dependencies if requirements.txt changed.",
            "  if (Test-Path $reqBackup) {",
            "    $before = Get-Content $reqBackup -Raw",
            "    $after = ''",
            "    if (Test-Path (Join-Path $root 'requirements.txt')) { $after = Get-Content (Join-Path $root 'requirements.txt') -Raw }",
            "    if ($before -ne $after) {",
            "      Log 'requirements.txt changed - refreshing dependencies'",
            "      & $py -m pip install -r (Join-Path $root 'requirements.txt') 2>&1 | Out-Null",
            "    }",
            "  }",
            "  Write-State 'updated' 'Repository updated. Restarting...'",
            "} else {",
            "  # Failure marker (inside .git): lets the LAUNCHER's check script",
            "  # recognise a failed attempt against the SAME remote head and skip",
            "  # retrying, so a failed update cannot loop (anti-loop).",
            "  try {",
            "    $remoteHead = (& git rev-parse --short \"origin/$branch\" 2>$null) | Select-Object -First 1",
            "    if ($remoteHead) {",
            "      $markerPath = Join-Path $gitdir2 'da_update_state.json'",
            "      $prev = $null",
            "      if (Test-Path -LiteralPath $markerPath) { $prev = Get-Content -LiteralPath $markerPath -Raw | ConvertFrom-Json }",
            "      $failures = 1",
            "      if ($prev -and $prev.remote -eq $remoteHead -and $prev.failures) { $failures = [int]$prev.failures + 1 }",
            "      $obj = @{ remote = $remoteHead; ts = (Get-Date).ToString('o'); failures = $failures }",
            "      $json = $obj | ConvertTo-Json -Compress",
            "      $utf8NoBom = New-Object System.Text.UTF8Encoding($false)",
            "      [System.IO.File]::WriteAllText($markerPath, $json, $utf8NoBom)",
            "    }",
            "  } catch { Log ('could not write update marker: ' + $_.Exception.Message) }",
            "  Write-State 'failed' ('git pull --ff-only failed (exit ' + $exit + ' - reopening on the current version.')",
            "}",
            "# RESTART via the launcher .bat — the proven path (the same call the",
            "# launcher helper makes): the .bat opens a fresh window, re-checks",
            "# the version and starts the app. It also covers updates that touch",
            "# the launcher itself. desktop.py is only a fallback for copies",
            "# with no .bat.",
            "if ($bat -and (Test-Path -LiteralPath $bat)) {",
            "  Log ('restarting via launcher: ' + $bat)",
            "  $lp = Start-Process -FilePath $bat -WorkingDirectory $root -PassThru",
            "  if ($lp) { Log ('launcher process started, PID ' + $lp.Id) }",
            "} elseif (Test-Path -LiteralPath $desktop) {",
            "  Log ('no launcher found - restarting app directly: ' + $py + ' ' + $desktop)",
            "  $lp = Start-Process -FilePath $py -ArgumentList '\"' + $desktop + '\"' -WorkingDirectory $root -PassThru",
            "  if ($lp) { Log ('app process started, PID ' + $lp.Id) }",
            "} else {",
            "  Log 'no restart path found - app stays closed'",
            "}",
            "# Verify the app really came back: poll the local port for up to 30 s",
            "# with a RAW TCP CONNECT - no HTTP stack, no proxy settings, no IE",
            "# engine. If the port accepts a connection the app is up. (A system",
            "# proxy without a localhost bypass would make Invoke-WebRequest lie.",
            "# Probe-proven on this machine: loopback TCP works regardless.)",
            "$verified = $false",
            "for ($i = 0; $i -lt 15; $i++) {",
            "  Start-Sleep -Milliseconds 2000",
            "  $tcp = New-Object System.Net.Sockets.TcpClient",
            "  try {",
            "    $tcp.Connect('127.0.0.1', $port)",
            "    $verified = $true",
            "    break",
            "  } catch { } finally { $tcp.Close() }",
            "}",
            "if ($verified) {",
            "  Log 'verified: app is answering again after the update'",
            "} else {",
            "  Log 'WARNING: app did not answer on the local port within 30 s - if no window opened, start the .bat manually'",
            "}",
            "exit 0",
        ]
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        flags = 0
        if os.name == "nt":
            # v1.0.16: CREATE_NO_WINDOW only. DETACHED_PROCESS made this
            # PowerShell exit (code 0) without running a single line of the
            # script on some machines — the app closed and never reopened.
            # Probe-proven; never add DETACHED_PROCESS back here.
            flags = subprocess.CREATE_NO_WINDOW
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", script],
            creationflags=flags, cwd=root,
        )
        return {"ok": True, "message": "Update started — the app will close, "
                "update itself, and reopen automatically."}
    except Exception as e:
        return {"ok": False, "error": f"Could not start the updater: {e}"}


def read_update_result() -> Optional[dict]:
    """Read the updater's outcome file (if present); None when absent/broken."""
    path = os.path.join(DATA_DIR, UPDATE_STATE_NAME)
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def clear_update_result() -> None:
    try:
        path = os.path.join(DATA_DIR, UPDATE_STATE_NAME)
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass
