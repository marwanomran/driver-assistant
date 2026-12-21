# Launcher self-update CHECK - answers one question: does this copy need to
# update before the app starts?
#
# Exit codes:
#   10 = behind origin -> the launcher should update first, then relaunch
#        (EXCEPT when a recent failed apply already targeted this exact
#        remote head - then 0: start the app as-is, anti-loop)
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
if ($behind -gt 0 -and $ahead -eq 0) {
    # Anti-loop: if the last APPLY attempt already FAILED against this exact
    # remote head recently, do NOT ask for another update - start the app as-is
    # (the UI still announces the failed update from update_result.json). The
    # marker lives inside .git, so it never blocks or is blocked by the pull.
    $gitdir = (& git rev-parse --absolute-git-dir 2>$null) | Select-Object -First 1
    if ($gitdir) {
        $markerPath = Join-Path $gitdir 'da_update_state.json'
        if (Test-Path -LiteralPath $markerPath) {
            $remoteHead = (& git rev-parse --short "origin/$branch" 2>$null) | Select-Object -First 1
            try {
                $marker = Get-Content -LiteralPath $markerPath -Raw | ConvertFrom-Json
                if ($marker -and $marker.remote -eq $remoteHead -and [int]$marker.failures -ge 1) {
                    $age = (New-TimeSpan -Start ([datetime]$marker.ts) -End (Get-Date)).TotalHours
                    if ($age -lt 6) { exit 0 }
                    # Older than 6 h: retry the update once (fresh chance).
                }
            } catch { }
        }
    }
    exit 10
}
exit 0