# Launcher repo bootstrap - turns ANY copy of Driver Assistant into a live git
# clone so it can self-update WITHOUT a login, a token, or Credential Manager.
#
# Why this exists: a folder downloaded as a ZIP (or copied plain) has no .git,
# so the launcher's self-update step skips it and it stays on whatever version
# the zip contained forever. The repository is PUBLIC, so the fix needs no
# credentials at all: fetch it anonymously and turn the folder into a working
# copy of it. There is nothing for the user to configure.
#
# What happens (all best effort - every failure path exits 0):
#   git missing?                          -> exit 0 (the launcher provisions
#                                            git just before this; nothing
#                                            else can help)
#   already a healthy clone (origin ok)   -> exit 0, silent no-op
#   clone but origin missing or wrong     -> point origin at the canonical repo
#   clone but EMPTY (an earlier conversion attempt died before any commit
#   landed)                               -> redo the full conversion below
#   NOT a repo (zip / plain folder)       -> git init, add origin, fetch, reset
#                                            the folder to origin/main, set
#                                            upstream. Repo files are rewritten
#                                            in place (so an old zip lands on
#                                            the latest version); files that
#                                            are not part of the repo are left
#                                            untouched. The app never writes
#                                            anything into this folder - settings
#                                            and history live in
#                                            Documents\DriverAssistant - so a
#                                            conversion can never touch user
#                                            data.
#
# Safety:
#   - Credential prompting is disabled everywhere (GIT_TERMINAL_PROMPT=0,
#     GCM_CAN_PROMPT=false, -c credential.helper= on the fetch): the repo is
#     public, an anonymous fetch always works, and a machine can never get
#     stuck on a login prompt or a Credential Manager window.
#   - The fetch is capped at 90 s, so a dead network can never hang startup;
#     the folder simply stays as-is and the app starts normally. A half-done
#     conversion is detected (repo without commits) and retried on the next
#     launch, so even a failed first attempt self-heals.
#
# Exit codes:
#    0 = converted, already fine, or best-effort failure (app starts as-is)
#
# Env overrides (tests / unusual setups):
#    DA_REPO_REMOTE   origin URL to use instead of the canonical repo
#    DA_REPO_TEST=1   never touch the network (tests only - proves the
#                     conversion path is reached without doing it)
param([string]$Root = (Get-Location).Path)

$ErrorActionPreference = 'SilentlyContinue'
if ($env:DA_REPO_REMOTE) {
    $CanonicalOrigin = $env:DA_REPO_REMOTE
} else {
    $CanonicalOrigin = 'https://github.com/marwanomran/driver-assistant.git'
}
$env:GIT_TERMINAL_PROMPT = '0'
$env:GCM_CAN_PROMPT = 'false'

if (-not $Root) { exit 0 }
if (-not (Test-Path -LiteralPath $Root -PathType Container)) { exit 0 }
Set-Location -LiteralPath $Root

# git must exist for any of this (the launcher installs it just before us).
if (-not (Get-Command git.exe -ErrorAction SilentlyContinue)) { exit 0 }

# --- Case 1: already a git working copy -----------------------------------
git rev-parse --git-dir 2>$null | Out-Null
if ($LASTEXITCODE -eq 0) {
    # A clone with at least one commit: only the origin remote needs checking.
    git rev-parse --verify --quiet HEAD 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        $remoteUrl = ((git remote get-url origin 2>$null) | Select-Object -First 1)
        if (-not $remoteUrl) {
            git remote add origin $CanonicalOrigin 2>$null | Out-Null
            Write-Output "[repo] Pointed this copy at the update server."
        } elseif ($remoteUrl -ne $CanonicalOrigin) {
            git remote set-url origin $CanonicalOrigin 2>$null | Out-Null
            Write-Output "[repo] Origin remote was '$remoteUrl' - repointed at the update server."
        }
        exit 0
    }
    # Repo but NO commits: an earlier conversion attempt died before anything
    # landed. Fall through and redo the conversion (git init is idempotent).
}

# --- Case 2: not a repo (or half-converted) -> convert into a clone --------
if ($env:DA_REPO_TEST) {
    Write-Output '[repo] TEST MODE: this folder would be converted (skipped).'
    exit 0
}

Write-Output '[setup] Setting up self-updates for this copy (one-time)...'

git init 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { exit 0 }
# Force the branch name to main on every git version (no -b flag needed;
# symbolic-ref just rewrites the unborn HEAD).
git symbolic-ref HEAD refs/heads/main 2>$null | Out-Null

# Origin remote: add it, or repoint one left behind by a failed attempt.
git remote add origin $CanonicalOrigin 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    git remote set-url origin $CanonicalOrigin 2>$null | Out-Null
}

# Fetch with a hard 90 s cap so a dead network can never hang startup.
$job = Start-Job -ScriptBlock {
    Set-Location -LiteralPath $using:Root
    git -c credential.helper= -c core.askpass= fetch origin --prune 2>&1
}
if (-not (Wait-Job $job -Timeout 90)) {
    Stop-Job $job
    Remove-Job $job -Force
    Write-Output '[warn] Could not reach the update server - the app starts as-is;'
    Write-Output '       self-updates will be set up on a later launch.'
    exit 0
}
Receive-Job $job | Out-Null
Remove-Job $job -Force

# The remote must have a main branch to land on.
$target = $null
foreach ($line in (git rev-parse --verify refs/remotes/origin/main 2>$null)) { $target = $line }
if (-not $target) {
    Write-Output '[warn] The update server has no main branch - the app starts as-is.'
    exit 0
}

# Land the folder on the latest version: reset --hard rewrites every repo file
# in place (including files from an older zip). Files that are NOT part of the
# repo are left untouched.
git reset --hard origin/main 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Output '[warn] Could not complete the self-update setup - the app starts as-is;'
    Write-Output '       it will be retried on the next launch.'
    exit 0
}

git branch --set-upstream-to=origin/main main 2>$null | Out-Null
Write-Output '[setup] Self-updates enabled - this copy now follows the latest release.'
exit 0