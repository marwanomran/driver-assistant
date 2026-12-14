# Launcher self-update APPLY - runs detached (hidden) AFTER the launcher .bat
# has exited, because cmd.exe keeps the running .bat locked while it executes,
# so git cannot overwrite it mid-run.
#
# Flow: take a single-instance lock, wait for the launcher's cmd to release the
# .bat (max 60 s), fast-forward the repo, refresh dependencies if
# requirements.txt changed, write the outcome into the data dir (the app
# announces it on next start), then relaunch the .bat so the NEW version
# opens. Every failure path still relaunches the app - the user never ends up
# without it - and the failure is reported via the same update_result.json.
param(
    [string]$Root,
    [string]$Bat,
    [string]$PyCmd = 'py',
    [string]$LockPath = ''
)

$ErrorActionPreference = 'Continue'
$log = Join-Path $env:TEMP 'driver-assistant-selfupdate.log'

function Log([string]$msg) {
    "{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg |
        Add-Content -LiteralPath $log -Encoding UTF8
}

function Write-UpdateState([string]$DataDir, [string]$Status, [string]$Detail) {
    try {
        if (-not (Test-Path -LiteralPath $DataDir)) {
            New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
        }
        $obj = @{ status = $Status; detail = $Detail; ts = (Get-Date).ToString('o') }
        # Write UTF-8 WITHOUT a BOM: the app reads this file with plain utf-8
        # (json.load chokes on a BOM), matching what the in-app updater writes.
        $json = $obj | ConvertTo-Json -Compress
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText((Join-Path $DataDir 'update_result.json'), $json, $utf8NoBom)
    } catch {
        Log "could not write update state: $($_.Exception.Message)"
    }
}

# One updater at a time: if another instance holds the lock it will do the
# pull and the relaunch - exit quietly instead of double-launching the app.
# (LockPath is injectable for tests so they never collide with a real run.)
if (-not $LockPath) { $LockPath = Join-Path $env:TEMP 'driver-assistant-selfupdate.lock' }
try {
    # FileAccess.ReadWrite + FileShare.None = exclusive lock: a second instance
    # fails to open and exits. (There is no 'Exclusive' FileAccess value - the
    # old string threw here, so every helper exited "already running".)
    $lock = [System.IO.File]::Open($LockPath, 'OpenOrCreate', 'ReadWrite', 'None')
} catch {
    Log 'another updater is already running - exiting'
    exit 0
}

try {
    # Wait until the launcher's cmd has exited and released the .bat (max 60 s).
    $deadline = (Get-Date).AddSeconds(60)
    $released = $false
    while ((Get-Date) -lt $deadline) {
        try {
            $fs = [System.IO.File]::Open($Bat, 'Open', 'ReadWrite', 'None')
            $fs.Close()
            $released = $true
            break
        } catch { Start-Sleep -Milliseconds 500 }
    }
    if (-not $released) { Log 'timed out waiting for the launcher to release the .bat' }

    Set-Location -LiteralPath $Root

    # Snapshot requirements BEFORE the pull so we can detect changes.
    $reqPath = Join-Path $Root 'requirements.txt'
    $before = ''
    if (Test-Path -LiteralPath $reqPath) { $before = Get-Content -LiteralPath $reqPath -Raw }

    $pullOut = & git pull --ff-only 2>&1
    $pullExit = $LASTEXITCODE
    Log "git pull --ff-only exit=$pullExit :: $(($pullOut | Out-String).Trim())"

    # Data dir mirrors app/config.py: DA_DATA_DIR overrides <Documents>\DriverAssistant.
    $docs = [Environment]::GetFolderPath('MyDocuments')
    if (-not $docs) { $docs = Join-Path $env:USERPROFILE 'Documents' }
    if ($env:DA_DATA_DIR) { $dataDir = $env:DA_DATA_DIR } else { $dataDir = Join-Path $docs 'DriverAssistant' }

    if ($pullExit -ne 0) {
        # Never leave the user without the app: restart anyway (old code) and
        # let the app report the failure on next start.
        Write-UpdateState $dataDir 'failed' ("Self-update failed (exit $pullExit): " + (($pullOut | Out-String).Trim()))
    } else {
        if ($before) {
            $after = ''
            if (Test-Path -LiteralPath $reqPath) { $after = Get-Content -LiteralPath $reqPath -Raw }
            if ($before -ne $after) {
                Log 'requirements.txt changed - refreshing dependencies'
                & $PyCmd -m pip install -r $reqPath 2>&1 | Out-Null
            }
        }
        $tag = (& git describe --tags --abbrev=0 2>$null) | Select-Object -First 1
        $detail = if ($tag) { "latest release $tag" } else { 'the latest version' }
        Write-UpdateState $dataDir 'updated' $detail
    }

    Log "relaunching $Bat"
    Start-Process -FilePath $Bat -WorkingDirectory $Root
} catch {
    Log "unexpected error: $($_.Exception.Message)"
    # Best effort: still try to open the app.
    try { Start-Process -FilePath $Bat -WorkingDirectory $Root } catch { }
} finally {
    $lock.Close()
}
exit 0