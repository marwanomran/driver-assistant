# Launcher git provisioning - makes sure git exists so the self-update step
# in the launcher can actually run. Git is needed to UPDATE a copy, never to
# run the app, so every failure path exits 0 and startup continues as-is.
#
# Strategy:
#   1. git on PATH?                                  -> done (silent, exit 0)
#   2. git in a known install dir (installed, but this
#      session's PATH predates it)?                  -> done (exit 0; the bat
#      prepends the known dirs to its own PATH)
#   3. winget install Git.Git (silent, best effort)
#   4. fallback: download the official Git for Windows
#      installer and run it per-user (/CURRENTUSER = no admin, no UAC)
#   5. after a successful install, persist the git dir on the user PATH
#      (registry + WM_SETTINGCHANGE broadcast) so future sessions find it.
#
# The whole run is capped at 180 s total: startup MAY block on the install
# (that is deliberate - a machine missing git can then self-update on this
# very launch), but a dead network or a hung installer can never hang us
# forever. Every step is wrapped; failures are warnings, not errors.
#
# Exit codes:
#    0 = git available, or best-effort failure (launcher continues)
#    3 = git missing and the install was skipped because
#        DA_GIT_INSTALL_TEST=1 is set (tests only - proves the decision tree
#        reaches the install step without touching the machine)
#
# Env overrides (tests / unusual installs):
#    DA_GIT_INSTALL_TEST=1  never install; report "install would run" (exit 3)
#    DA_GIT_DIRS            semicolon-separated list of dirs to probe for
#                           git.exe instead of the two standard install dirs
param()

$ErrorActionPreference = 'SilentlyContinue'
$TestMode = [bool]$env:DA_GIT_INSTALL_TEST
$TotalTimeoutSec = 180
$deadline = (Get-Date).AddSeconds($TotalTimeoutSec)

if ($env:DA_GIT_DIRS) {
    $GitDirs = @($env:DA_GIT_DIRS -split ';' | Where-Object { $_ })
} else {
    $GitDirs = @(
        (Join-Path $env:ProgramFiles 'Git\cmd'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Git\cmd')
    )
}

function Find-GitExe {
    $cmd = Get-Command git.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($dir in $GitDirs) {
        $exe = Join-Path $dir 'git.exe'
        if (Test-Path -LiteralPath $exe) { return $exe }
    }
    return $null
}

# Runs nothing; just locates. Fast path: git already available -> do nothing.
$gitExe = Find-GitExe
if ($gitExe) { exit 0 }

if ($TestMode) {
    Write-Output '[git-ensure] TEST MODE: git not found - install would run here (skipped).'
    exit 3
}

# Waits for a process, capped by $sec AND by the remaining global deadline.
# On timeout (or deadline) the process tree is killed. Returns $true if the
# process exited in time.
function Wait-CappedProcess {
    param($Proc, [int]$Sec)
    $remainingMs = [int](($deadline - (Get-Date)).TotalMilliseconds)
    $capMs = [Math]::Min($Sec * 1000, [Math]::Max(1, $remainingMs))
    if (-not $Proc.WaitForExit($capMs)) {
        try { & taskkill /PID $Proc.Id /T /F 2>$null | Out-Null } catch { }
        return $false
    }
    return $true
}

Write-Output '[setup] Git was not found - installing it (needed for self-updates)...'
$installed = $false

# --- Step 3: winget (handles agreements; may install machine-wide) ---------
$winget = Get-Command winget.exe -ErrorAction SilentlyContinue
if ($winget -and (Get-Date) -lt $deadline) {
    Write-Output '          Trying winget (Git.Git)...'
    try {
        $p = Start-Process -FilePath $winget.Source -PassThru -NoNewWindow -ArgumentList @(
            'install', '--id', 'Git.Git', '-e', '--silent',
            '--accept-source-agreements', '--accept-package-agreements')
        Wait-CappedProcess $p 120 | Out-Null
    } catch { }
    if (Find-GitExe) { $installed = $true }
}

# --- Step 4: fallback - official installer, per-user, no admin/UAC ---------
if (-not $installed -and (Get-Date) -lt $deadline) {
    Write-Output '          winget did not provide git - using the official installer...'
    # Resolve the newest release asset from the GitHub API.
    $url = $null
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/git-for-windows/git/releases/latest' `
            -Headers @{ 'User-Agent' = 'driver-assistant' } -TimeoutSec 20
        foreach ($a in $rel.assets) {
            if ($a.name -match '^Git-.*-64-bit\.exe$') { $url = $a.browser_download_url; break }
        }
    } catch { $url = $null }

    if (-not $url) {
        Write-Output '[warn] Could not resolve the Git download - skipping (the app will still run;'
        Write-Output '       self-update stays unavailable until git is installed manually).'
        exit 0
    }

    $installer = Join-Path $env:TEMP 'Git-installer-driver-assistant.exe'
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $installer -TimeoutSec 120
    } catch { $installer = $null }

    if ($installer -and (Test-Path -LiteralPath $installer)) {
        Write-Output '          Installing Git for this user (no admin needed)...'
        try {
            $p = Start-Process -FilePath $installer -PassThru -ArgumentList @(
                '/VERYSILENT', '/CURRENTUSER', '/NORESTART', '/NOCANCEL', '/SP-')
            Wait-CappedProcess $p 240 | Out-Null
        } catch { }
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
        if (Find-GitExe) { $installed = $true }
    }

    if (-not $installed) {
        Write-Output '[warn] Git could not be installed automatically - the app will still run;'
        Write-Output '       self-update stays unavailable until git is installed manually.'
        exit 0
    }
}

if (-not $installed) {
    Write-Output '[warn] Timed out before git could be installed - the app will still run.'
    exit 0
}

$gitExe = Find-GitExe
$gitDir = Split-Path -Parent $gitExe
Write-Output "[setup] Git installed: $gitExe"

# --- Step 5: persist on PATH for future sessions ---------------------------
# Machine-wide installs already updated the machine PATH. A per-user install
# may not be on PATH at all, so add the dir to the USER PATH (registry, not
# setx - no 1024-char truncation) and broadcast so explorer/new processes
# pick it up without a reboot.
try {
    $machineKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Environment'
    $userKey = 'HKCU:\Environment'
    $machinePath = (Get-ItemProperty -Path $machineKey -Name Path -ErrorAction SilentlyContinue).Path
    $userPath = (Get-ItemProperty -Path $userKey -Name Path -ErrorAction SilentlyContinue).Path
    $combined = "$machinePath;$userPath"
    $already = $false
    foreach ($seg in ($combined -split ';')) {
        if ($seg -and ($seg.TrimEnd('\') -ieq $gitDir.TrimEnd('\'))) { $already = $true; break }
    }
    if (-not $already) {
        $new = if ($userPath) { $userPath.TrimEnd(';') + ';' + $gitDir } else { $gitDir }
        Set-ItemProperty -Path $userKey -Name Path -Value $new -ErrorAction Stop
        try {
            if (-not ('Win32.NativeMethods' -as [type])) {
                Add-Type -Namespace Win32 -Name NativeMethods -MemberDefinition @'
[DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Auto)]
public static extern System.IntPtr SendNotifyMessage(System.IntPtr hwnd, uint msg, System.IntPtr wParam, string lParam);
'@
            }
            [Win32.NativeMethods]::SendNotifyMessage([IntPtr]::new(0xffff), 0x1A, [IntPtr]::Zero, 'Environment') | Out-Null
        } catch { }
    }
} catch { }

exit 0