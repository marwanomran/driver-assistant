# Launcher self-update CHECK - answers one question: does this copy need to
# update before the app starts?
#
# Exit codes:
#   10 = behind origin -> the launcher should update first, then relaunch
#    0 = start the app as-is
#
# Every problem (not a git repo, git missing, offline/timeout, detached HEAD,
# diverged history, missing upstream) is exit 0. Updates must never hold back
# startup - this script is allowed to be silent about everything except the
# one "update available" answer.
param([string]$Root = (Get-Location).Path)

$ErrorActionPreference = 'SilentlyContinue'
if (-not $Root) { exit 0 }
Set-Location -LiteralPath $Root

# Must be a git working copy.
git rev-parse --git-dir 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { exit 0 }

# git fetch with a hard 25 s cap so a dead network can never hang startup.
$job = Start-Job -ScriptBlock {
    Set-Location -LiteralPath $using:Root
    git fetch origin --prune 2>&1
}
if (-not (Wait-Job $job -Timeout 25)) {
    Stop-Job $job
    Remove-Job $job -Force
    exit 0
}
Receive-Job $job | Out-Null
Remove-Job $job -Force

# Current branch; skip detached HEAD.
$branch = (git rev-parse --abbrev-ref HEAD 2>$null) | Select-Object -First 1
if (-not $branch -or $branch -eq 'HEAD') { exit 0 }

# behind/ahead vs origin/<branch>. Only a clean fast-forward counts as an
# update; diverged history or a missing upstream is skipped.
$counts = (git rev-list --left-right --count "HEAD...origin/$branch" 2>$null) | Select-Object -First 1
if (-not $counts) { exit 0 }
try {
    $parts = "$counts" -split '\s+'
    if ($parts.Count -lt 2) { exit 0 }
    $ahead  = [int]$parts[0]
    $behind = [int]$parts[1]
} catch {
    exit 0
}
if ($behind -gt 0 -and $ahead -eq 0) { exit 10 }
exit 0