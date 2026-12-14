"""Tests for the launcher repo bootstrap (scripts/launcher_repo_bootstrap.ps1).

Everything is hermetic: a local bare remote stands in for GitHub, "zip-like"
folders are plain directories with no .git, and the origin URL is injected via
DA_REPO_REMOTE. No real repo, no real network, no Credential Manager prompts
(the script disables them anyway).

Covers the full promise: a ZIP copy converts into a live clone that the
existing launcher update pipeline then keeps up to date - and every failure
path exits 0 so the app always starts as-is.

Run: python tests/test_repo_bootstrap.py
"""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOOTSTRAP_PS1 = os.path.join(ROOT, "scripts", "launcher_repo_bootstrap.ps1")
CHECK_PS1 = os.path.join(ROOT, "scripts", "launcher_update_check.ps1")

TMP = tempfile.mkdtemp(prefix="da_repo_boot_")
_failures: list[str] = []


def check(cond, label):
    if cond:
        print(f"  ok: {label}")
    else:
        _failures.append(label)
        print(f"  FAIL: {label}")


def run(cmd, cwd=None, env=None, timeout=120):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       timeout=timeout, creationflags=flags, env=env)
    return p.returncode, p.stdout, p.stderr


def git(args, cwd):
    code, out, err = run(["git", *args], cwd=cwd)
    if code != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {err or out}")
    return out


def make_origin(name, files, tags=None):
    """Bare origin on branch main containing the given {path: content} files."""
    base = os.path.join(TMP, name)
    origin = os.path.join(base, "origin.git")
    seed = os.path.join(base, "seed")
    os.makedirs(base)
    git(["init", "--bare", "-b", "main", origin], cwd=base)
    git(["clone", origin, seed], cwd=base)
    for relpath, content in files.items():
        full = os.path.join(seed, relpath)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
    git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], cwd=seed)
    git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "release"], cwd=seed)
    if tags:
        for t in tags:
            git(["tag", t], cwd=seed)
    git(["push", "-u", "origin", "main"] + (["--tags"] if tags else []), cwd=seed)
    return origin


def push_new_commit(origin, filename="later.txt", content="new"):
    """Add a commit on origin so existing clones fall behind."""
    clone2 = os.path.join(os.path.dirname(origin), "pusher")
    git(["clone", origin, clone2], cwd=os.path.dirname(origin))
    with open(os.path.join(clone2, filename), "w", encoding="utf-8") as fh:
        fh.write(content)
    git(["-c", "user.name=t", "-c", "user.email=t@t", "add", filename], cwd=clone2)
    git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "new release"],
        cwd=clone2)
    git(["push", "origin", "main"], cwd=clone2)


def run_bootstrap(root, remote, test_mode=False):
    if not os.path.isdir(root):
        raise RuntimeError(f"bootstrap root does not exist: {root}")
    env = dict(os.environ)
    env["DA_REPO_REMOTE"] = remote
    if test_mode:
        env["DA_REPO_TEST"] = "1"
    # Note: plain path (no trailing backslash - see test_launcher_update.py).
    return run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", BOOTSTRAP_PS1, "-Root", root], env=env)


def run_check(root):
    return run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", CHECK_PS1, "-Root", root])[0]


def read(relpath, cwd):
    with open(os.path.join(cwd, relpath), encoding="utf-8") as fh:
        return fh.read()


# ---------------- conversion of a zip-like folder ----------------
print("launcher_repo_bootstrap:")

# 1. Plain folder (no .git) -> converted into a clone on main tracking origin.
origin1 = make_origin("convert", {"desktop.py": "latest code\n",
                                  "requirements.txt": "latest reqs\n"},
                      tags=["v9.9.9"])
zipdir = os.path.join(TMP, "zipcopy")
os.makedirs(zipdir)
# Old-version contents, like an extracted v1.0.x zip:
with open(os.path.join(zipdir, "desktop.py"), "w", encoding="utf-8") as fh:
    fh.write("OLD code\n")
with open(os.path.join(zipdir, "requirements.txt"), "w", encoding="utf-8") as fh:
    fh.write("old reqs\n")
# A stray file that is NOT part of the repo (must survive untouched):
with open(os.path.join(zipdir, "notes.txt"), "w", encoding="utf-8") as fh:
    fh.write("my notes\n")

code, out, err = run_bootstrap(zipdir, origin1)
check(code == 0, "zip folder -> exit 0")
check(os.path.isdir(os.path.join(zipdir, ".git")), ".git created by the conversion")
branch = git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=zipdir).strip()
check(branch == "main", f"landed on branch main (got {branch})")
upstream = git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
               cwd=zipdir).strip()
check(upstream == "origin/main", f"tracks origin/main (got {upstream})")
check(read("desktop.py", zipdir) == "latest code\n", "old file overwritten with latest version")
check(read("requirements.txt", zipdir) == "latest reqs\n", "requirements overwritten too")
check(os.path.exists(os.path.join(zipdir, "notes.txt"))
      and read("notes.txt", zipdir) == "my notes\n",
      "stray non-repo file left untouched")

# 2. The converted copy flows through the EXISTING update pipeline:
check(run_check(zipdir) == 0, "converted copy: up to date -> exit 0 (start as-is)")
push_new_commit(origin1)
check(run_check(zipdir) == 10, "converted copy: newer release -> exit 10 (self-update)")

# 3. Already a healthy clone -> silent no-op, nothing touched.
origin3 = make_origin("noop", {"desktop.py": "v1\n"})
work3 = os.path.join(TMP, "noop", "work")
git(["clone", origin3, work3], cwd=os.path.join(TMP, "noop"))
code, out, err = run_bootstrap(work3, origin3)
check(code == 0, "healthy clone -> exit 0")
check("[setup]" not in out, "healthy clone -> no conversion chatter")
check(read("desktop.py", work3) == "v1\n", "healthy clone -> files untouched")

# 4. Repo without origin -> origin gets pointed at the update server.
noremote = os.path.join(TMP, "noremote")
os.makedirs(noremote)
git(["init", "-b", "main", noremote], cwd=TMP)
with open(os.path.join(noremote, "desktop.py"), "w", encoding="utf-8") as fh:
    fh.write("x\n")
git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], cwd=noremote)
git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "initial"], cwd=noremote)
code, out, err = run_bootstrap(noremote, origin3)
check(code == 0, "repo without origin -> exit 0")
url = git(["remote", "get-url", "origin"], cwd=noremote).strip()
check(url == origin3, f"origin remote added (got {url})")

# 5. Repo with a WRONG origin -> repointed at the update server.
origin5b = make_origin("repoint", {"desktop.py": "b\n"})
work5 = os.path.join(TMP, "repoint", "work")
git(["clone", origin3, work5], cwd=os.path.join(TMP, "repoint"))
code, out, err = run_bootstrap(work5, origin5b)
check(code == 0, "wrong origin -> exit 0")
url = git(["remote", "get-url", "origin"], cwd=work5).strip()
check(url == origin5b, f"origin repointed (got {url})")

# 6. Dead network (unreachable origin) -> exit 0, folder stays usable, and a
#    later launch with a working origin RETRIES and completes the conversion.
origin6 = make_origin("retry", {"desktop.py": "latest\n"})
halfdir = os.path.join(TMP, "half")
os.makedirs(halfdir)
with open(os.path.join(halfdir, "desktop.py"), "w", encoding="utf-8") as fh:
    fh.write("OLD\n")
bogus = os.path.join(TMP, "does-not-exist.git")
code, out, err = run_bootstrap(halfdir, bogus)
check(code == 0, "unreachable origin -> exit 0 (app starts as-is)")
rev_ok = run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=halfdir)[0]
check(rev_ok != 0, "half-converted: repo exists but no commits yet")
code, out, err = run_bootstrap(halfdir, origin6)
check(code == 0, "retry with working origin -> exit 0")
check(read("desktop.py", halfdir) == "latest\n",
      "retry completes the conversion (old file overwritten)")

# 7. TEST MODE -> proves the conversion path is reached without touching
#    anything (mirrors git_ensure's DA_GIT_INSTALL_TEST hook).
testdir = os.path.join(TMP, "testmode")
os.makedirs(testdir)
code, out, err = run_bootstrap(testdir, origin6, test_mode=True)
check(code == 0, "test mode -> exit 0")
check("TEST MODE" in out, "test mode -> reports the skipped conversion")
check(not os.path.isdir(os.path.join(testdir, ".git")),
      "test mode -> nothing created")

# ---------------- summary ----------------
shutil.rmtree(TMP, ignore_errors=True)
if _failures:
    print(f"\n{len(_failures)} FAILURE(S):")
    for f in _failures:
        print(f"  - {f}")
    sys.exit(1)
print("\nAll repo-bootstrap checks passed.")