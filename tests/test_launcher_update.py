"""Tests for the launcher self-update scripts (scripts/launcher_update_check.ps1
and scripts/launcher_update_apply.ps1).

Everything is hermetic: fake git repos (bare origin + clones) under a temp dir,
a fake "bat" that writes a marker instead of launching the app, a fake python
that logs its arguments, and a fake data dir via DA_DATA_DIR. No real repo, no
real network, no real app windows.

Run: python tests/test_launcher_update.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECK_PS1 = os.path.join(ROOT, "scripts", "launcher_update_check.ps1")
APPLY_PS1 = os.path.join(ROOT, "scripts", "launcher_update_apply.ps1")

TMP = tempfile.mkdtemp(prefix="da_launcher_upd_")
_failures: list[str] = []


def check(cond, label):
    if cond:
        print(f"  ok: {label}")
    else:
        _failures.append(label)
        print(f"  FAIL: {label}")


def run(cmd, cwd=None, timeout=120):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       timeout=timeout, creationflags=flags)
    return p.returncode, p.stdout, p.stderr


def git(args, cwd):
    code, out, err = run(["git", *args], cwd=cwd)
    if code != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {err or out}")
    return out


def make_repo(name):
    """Bare origin + working clone; returns (origin, work)."""
    base = os.path.join(TMP, name)
    origin = os.path.join(base, "origin.git")
    work = os.path.join(base, "work")
    os.makedirs(base)
    git(["init", "--bare", "-b", "main", origin], cwd=base)
    git(["clone", origin, work], cwd=base)
    git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty",
         "-m", "initial"], cwd=work)
    git(["push", "-u", "origin", "main"], cwd=work)
    return origin, work


def push_new_commit(origin, work, filename="newfile.txt", content="x"):
    """Add a commit on origin (via a second clone) so `work` falls behind."""
    clone2 = os.path.join(os.path.dirname(origin), "pusher")
    git(["clone", origin, clone2], cwd=os.path.dirname(origin))
    with open(os.path.join(clone2, filename), "w") as fh:
        fh.write(content)
    git(["-c", "user.name=t", "-c", "user.email=t@t", "add", filename], cwd=clone2)
    git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "new release"],
        cwd=clone2)
    git(["push", "origin", "main"], cwd=clone2)
    return clone2


def run_check(work):
    # NOTE: pass the path WITHOUT a trailing backslash - a trailing \" in the
    # command line makes PowerShell's argument parser eat the closing quote
    # (the bat passes "%~dp0." for the same reason).
    code, out, err = run([
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", CHECK_PS1, "-Root", work])
    return code


# ---------------- check script ----------------
print("launcher_update_check:")

# 1. Not a git repo -> start as-is.
plain = os.path.join(TMP, "plain")
os.makedirs(plain)
check(run_check(plain) == 0, "non-repo directory -> exit 0 (start as-is)")

# 2. Repo with no origin remote -> start as-is.
noremote = os.path.join(TMP, "noremote")
os.makedirs(noremote)
git(["init", "-b", "main", noremote], cwd=TMP)
git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty",
     "-m", "initial"], cwd=noremote)
check(run_check(noremote) == 0, "repo without origin -> exit 0 (start as-is)")

# 3. Up-to-date clone -> start as-is.
_, work_ok = make_repo("uptodate")
check(run_check(work_ok) == 0, "up-to-date clone -> exit 0 (start as-is)")

# 4. Behind origin -> update first.
_, work_behind = make_repo("behind")
push_new_commit(os.path.join(TMP, "behind", "origin.git"), work_behind)
check(run_check(work_behind) == 10, "behind origin -> exit 10 (update first)")

# 5. Diverged (local commit + remote commit) -> start as-is (no fast-forward).
_, work_div = make_repo("diverged")
git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty",
     "-m", "local only"], cwd=work_div)
push_new_commit(os.path.join(TMP, "diverged", "origin.git"), work_div)
check(run_check(work_div) == 0, "diverged history -> exit 0 (start as-is)")

# 6. Detached HEAD -> start as-is.
_, work_det = make_repo("detached")
sha = git(["rev-parse", "HEAD"], cwd=work_det).strip()
git(["checkout", "--detach", sha], cwd=work_det)
check(run_check(work_det) == 0, "detached HEAD -> exit 0 (start as-is)")

# ---------------- apply script ----------------
print("launcher_update_apply:")


def make_fake_bat(name):
    """A .bat that writes a marker file instead of launching anything."""
    marker = os.path.join(TMP, f"{name}.relaunched")
    bat = os.path.join(TMP, f"{name}.bat")
    with open(bat, "w") as fh:
        fh.write("@echo off\r\n")
        fh.write(f'echo relaunched>> "{marker}"\r\n')
        fh.write("exit /b 0\r\n")
    return bat, marker


def make_fake_py(name):
    """A .cmd that logs its arguments instead of doing anything."""
    log = os.path.join(TMP, f"{name}.pylog")
    pycmd = os.path.join(TMP, f"{name}.cmd")
    with open(pycmd, "w") as fh:
        fh.write("@echo off\r\n")
        fh.write(f'echo CALL: %*>> "{log}"\r\n')
        fh.write("exit /b 0\r\n")
    return pycmd, log


def wait_for(path, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(path):
            return True
        time.sleep(0.5)
    return False


def run_apply(work, bat, pycmd, data_dir):
    env = dict(os.environ)
    env["DA_DATA_DIR"] = data_dir
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    # Injectable lock path: hermetic even if a real updater is mid-run on
    # this machine (the default %TEMP% lock would make the helper exit).
    lock = os.path.join(
        TMP, f"selfupdate-{os.path.basename(os.path.dirname(work))}.lock")
    p = subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", APPLY_PS1, "-Root", work, "-Bat", bat, "-PyCmd", pycmd,
         "-LockPath", lock],
        creationflags=flags, env=env)
    return p


# 7. Fast-forward success: pull applied, requirements refreshed, state written,
#    app relaunched.
base7 = os.path.join(TMP, "apply_ok")
os.makedirs(base7)
origin7 = os.path.join(base7, "origin.git")
work7 = os.path.join(base7, "work")
git(["init", "--bare", "-b", "main", origin7], cwd=base7)
git(["clone", origin7, work7], cwd=base7)
with open(os.path.join(work7, "requirements.txt"), "w") as fh:
    fh.write("oldreq\n")
git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "requirements.txt"], cwd=work7)
git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "initial"], cwd=work7)
git(["tag", "v0.0.1"], cwd=work7)
git(["push", "-u", "origin", "main", "--tags"], cwd=work7)

clone2 = os.path.join(base7, "pusher")
git(["clone", origin7, clone2], cwd=base7)
with open(os.path.join(clone2, "requirements.txt"), "w") as fh:
    fh.write("newreq\n")
git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-am", "new release"], cwd=clone2)
git(["-c", "user.name=t", "-c", "user.email=t@t", "tag", "v9.9.9"], cwd=clone2)
git(["push", "origin", "main", "--tags"], cwd=clone2)

bat7, marker7 = make_fake_bat("apply_ok")
pycmd7, pylog7 = make_fake_py("apply_ok")
data7 = os.path.join(TMP, "data7")
p7 = run_apply(work7, bat7, pycmd7, data7)

check(wait_for(marker7), "app relaunched via the .bat")
try:
    p7.wait(timeout=60)  # helper exits right after relaunch; lock released
except subprocess.TimeoutExpired:
    p7.kill()
check(wait_for(os.path.join(data7, "update_result.json")), "update state written")
if os.path.exists(os.path.join(data7, "update_result.json")):
    with open(os.path.join(data7, "update_result.json"), encoding="utf-8-sig") as fh:
        state = json.load(fh)
    check(state.get("status") == "updated", f"state status=updated (got {state.get('status')})")
    check("v9.9.9" in str(state.get("detail", "")), f"state detail names the new tag (got {state.get('detail')})")
else:
    check(False, "state file readable")
check("newreq" in open(os.path.join(work7, "requirements.txt")).read(),
      "repo fast-forwarded to the new release")
check(wait_for(pylog7) and "pip install" in open(pylog7).read(),
      "dependencies refreshed because requirements.txt changed")

# 8. Requirements unchanged -> no pip invocation.
base8 = os.path.join(TMP, "apply_nopip")
os.makedirs(base8)
origin8 = os.path.join(base8, "origin.git")
work8 = os.path.join(base8, "work")
git(["init", "--bare", "-b", "main", origin8], cwd=base8)
git(["clone", origin8, work8], cwd=base8)
git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty",
     "-m", "initial"], cwd=work8)
git(["push", "-u", "origin", "main"], cwd=work8)
clone2b = os.path.join(base8, "pusher")
git(["clone", origin8, clone2b], cwd=base8)
with open(os.path.join(clone2b, "other.txt"), "w") as fh:
    fh.write("x\n")
git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "other.txt"], cwd=clone2b)
git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "release"], cwd=clone2b)
git(["push", "origin", "main"], cwd=clone2b)

bat8, marker8 = make_fake_bat("apply_nopip")
pycmd8, pylog8 = make_fake_py("apply_nopip")
data8 = os.path.join(TMP, "data8")
p8 = run_apply(work8, bat8, pycmd8, data8)
check(wait_for(marker8), "app relaunched (no requirements change)")
try:
    p8.wait(timeout=60)
except subprocess.TimeoutExpired:
    p8.kill()
time.sleep(2)
check(not os.path.exists(pylog8), "pip NOT invoked when requirements.txt unchanged")

# 9. Pull fails (dirty tree conflict) -> state=failed but app still relaunches.
base9 = os.path.join(TMP, "apply_fail")
os.makedirs(base9)
origin9 = os.path.join(base9, "origin.git")
work9 = os.path.join(base9, "work")
git(["init", "--bare", "-b", "main", origin9], cwd=base9)
git(["clone", origin9, work9], cwd=base9)
with open(os.path.join(work9, "shared.txt"), "w") as fh:
    fh.write("local base\n")
git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "shared.txt"], cwd=work9)
git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "initial"], cwd=work9)
git(["push", "-u", "origin", "main"], cwd=work9)
clone2c = os.path.join(base9, "pusher")
git(["clone", origin9, clone2c], cwd=base9)
with open(os.path.join(clone2c, "shared.txt"), "w") as fh:
    fh.write("remote version\n")
git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-am", "release"], cwd=clone2c)
git(["push", "origin", "main"], cwd=clone2c)
# Dirty the working copy on the same file -> ff-only pull must fail.
with open(os.path.join(work9, "shared.txt"), "w") as fh:
    fh.write("LOCAL UNCOMMITTED\n")

bat9, marker9 = make_fake_bat("apply_fail")
pycmd9, pylog9 = make_fake_py("apply_fail")
data9 = os.path.join(TMP, "data9")
p9 = run_apply(work9, bat9, pycmd9, data9)
check(wait_for(marker9), "app relaunched even when the pull failed")
try:
    p9.wait(timeout=60)
except subprocess.TimeoutExpired:
    p9.kill()
check(wait_for(os.path.join(data9, "update_result.json")), "failure state written")
if os.path.exists(os.path.join(data9, "update_result.json")):
    with open(os.path.join(data9, "update_result.json"), encoding="utf-8-sig") as fh:
        state = json.load(fh)
    check(state.get("status") == "failed", f"state status=failed (got {state.get('status')})")
else:
    check(False, "failure state readable")

# ---------------- summary ----------------
shutil.rmtree(TMP, ignore_errors=True)
if _failures:
    print(f"\n{len(_failures)} FAILURE(S):")
    for f in _failures:
        print(f"  - {f}")
    sys.exit(1)
print("\nAll launcher-update checks passed.")