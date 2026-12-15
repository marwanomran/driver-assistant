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
from .config import DATA_DIR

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
    """{version, sha, tag, repo} describing the RUNNING copy. Never raises."""
    root = repo_root()
    if not _is_repo(root):
        return {"version": "dev", "sha": "", "tag": "", "repo": False}
    tag = _latest_tag(root)
    sha = _short_sha(root)
    version = tag or f"{sha or 'dev'}"
    return {"version": version, "sha": sha, "tag": tag or "", "repo": True}


def check(force: bool = False) -> dict:
    """Compare local HEAD against origin. Returns a status dict; never raises.

    Statuses: repo=false (not a git copy) | ok (up to date) | update
    (behind) | diverged (local commits not on origin) | error.
    Background calls are throttled unless force=True."""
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
    ver = version_string()
    if behind > 0 and ahead == 0:
        return {"status": "update", "behind": behind, "ahead": ahead,
                "current": ver, "message": f"Update available — {behind} "
                f"commit{'s' if behind != 1 else ''} behind."}
    if behind > 0 and ahead > 0:
        return {"status": "diverged", "behind": behind, "ahead": ahead,
                "current": ver, "message": f"This copy has {ahead} local commit"
                f"{'s' if ahead != 1 else ''} not on the remote — resolve them "
                f"before updating."}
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
    if porcelain:
        return {"ok": False, "reason": "Working tree is not clean — commit or "
                "stash your local changes before updating."}
    behind, ahead = _behind_ahead(root)
    if ahead > 0:
        return {"ok": False, "reason": f"Local commits diverge from the remote "
                f"({ahead} ahead) — fast-forward is not possible."}
    if behind == 0:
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
    repo, refreshes requirements if changed, RESTARTS THE APP DIRECTLY
    (desktop.py with this same interpreter — no .bat, no shell, no file-lock
    waits), and writes the outcome to update_result.json (read on next start).
    The caller closes the app right after this returns, so the script ALWAYS
    restarts the app — even when the pull fails — and logs every step to %TEMP%
    (same log file as the launcher helper, so one file explains every update
    attempt). Never raises."""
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
            "& git pull --ff-only 2>&1 | Out-String | Write-Host",
            "$exit = $LASTEXITCODE",
            "Log ('git pull --ff-only exit=' + $exit)",
            "if ($exit -eq 0) {",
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
            "  Write-State 'failed' ('git pull --ff-only failed (exit ' + $exit + ' - reopening on the current version.')",
            "}",
            "# RESTART THE APP DIRECTLY — desktop.py with this same interpreter.",
            "# No .bat, no shell, no file-lock waits: the window opens immediately",
            "# and every step is logged. The .bat is only a last-resort fallback.",
            "if (Test-Path $desktop) {",
            "  Log ('restarting app directly: ' + $py + ' ' + $desktop)",
            "  Start-Process -FilePath $py -ArgumentList '\"' + $desktop + '\"' -WorkingDirectory $root",
            "} elseif ($bat) {",
            "  Log ('restarting via launcher: ' + $bat)",
            "  Start-Process -FilePath $bat -WorkingDirectory $root",
            "} else {",
            "  Log 'no restart path found - app stays closed'",
            "}",
            "exit 0",
        ]
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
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
