"""Tests for scripts/git_ensure.ps1 (launcher git provisioning).

Hermetic: the real script runs, but the install is never triggered. The
DA_GIT_INSTALL_TEST=1 hook makes the script report "install would run here"
(exit 3) instead of installing, and DA_GIT_DIRS/PATH are overridden per case
so the whole decision tree can be exercised without touching the machine.
The one plain run (git present) only proves the fast no-op path and that
the script parses.

Run: python tests/test_git_ensure.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENSURE_PS1 = os.path.join(ROOT, "scripts", "git_ensure.ps1")
POWERSHELL = os.path.join(
    os.environ.get("SystemRoot", r"C:\Windows"),
    "System32", "WindowsPowerShell", "v1.0", "powershell.exe")

TMP = tempfile.mkdtemp(prefix="da_git_ensure_")
_failures: list[str] = []


def check(cond, label):
    if cond:
        print(f"  ok: {label}")
    else:
        _failures.append(label)
        print(f"  FAIL: {label}")


def run_ensure(env_overrides=None, timeout=90):
    """Run git_ensure.ps1; returns (exit_code, stdout)."""
    env = dict(os.environ)
    env.pop("DA_GIT_INSTALL_TEST", None)
    if env_overrides:
        env.update(env_overrides)
    p = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", ENSURE_PS1],
        capture_output=True, text=True, timeout=timeout, env=env,
        creationflags=subprocess.CREATE_NO_WINDOW)
    return p.returncode, p.stdout


def git_on_path():
    return shutil.which("git") is not None


print("git_ensure:")

# 1. git already present -> silent, instant no-op (script parses, exits 0).
if git_on_path():
    t0 = time.time()
    code, out = run_ensure()
    check(code == 0, "git present -> exit 0")
    check("[setup]" not in out, "git present -> silent no-op (no install)")
    check(time.time() - t0 < 15, "git present -> returns fast (no blocking)")
else:
    print("  skip: no git on PATH for the plain-run case")

# 2. Test mode + git present -> still a no-op (detection runs first).
code, out = run_ensure({"DA_GIT_INSTALL_TEST": "1"})
check(code == 0 and "[setup]" not in out,
      "test mode + git present -> no-op exit 0")

# 3. Test mode + git nowhere -> decision tree reaches the install step,
#    reported via exit 3 instead of actually installing anything.
#    (DA_GIT_DIRS points the probe at empty temp dirs; overriding
#    ProgramFiles/LOCALAPPDATA is unreliable in child processes on this
#    machine - they get reset to the real values - so the dirs are
#    injected explicitly instead.)
pf = os.path.join(TMP, "pf")
la = os.path.join(TMP, "la")
os.makedirs(pf)
os.makedirs(la)
sys32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
code, out = run_ensure({
    "DA_GIT_INSTALL_TEST": "1",
    "PATH": sys32,
    "DA_GIT_DIRS": pf + ";" + la,
})
check(code == 3, "git nowhere + test mode -> exit 3 (install decision reached)")
check("TEST MODE" in out, "install step reported as 'would run'")

# 4. git installed on disk but not on this session's PATH -> found via the
#    known install dir (this is the "just installed, PATH predates it" case).
git_dir = os.path.dirname(shutil.which("git")) if git_on_path() else None
if git_dir:
    code, out = run_ensure({
        "DA_GIT_INSTALL_TEST": "1",
        "PATH": sys32,
        "DA_GIT_DIRS": git_dir,
    })
    check(code == 0 and "[setup]" not in out,
          "git off PATH but installed -> found via install dir (exit 0)")
else:
    print("  skip: no git on PATH for the off-PATH case")

# ---------------- summary ----------------
shutil.rmtree(TMP, ignore_errors=True)
if _failures:
    print(f"\n{len(_failures)} FAILURE(S):")
    for f in _failures:
        print(f"  - {f}")
    sys.exit(1)
print("\nAll git-ensure checks passed.")