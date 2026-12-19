"""Tests for the git-based self-update (app/updater.py).

Runs with a throwaway data dir + a LOCAL BARE REPO as the fake remote, so the
end-to-end flow (clone -> commit to remote -> app detects -> gates pass) works
without any network. Run: python tests/test_updater.py
"""
import os
import subprocess
import sys
import tempfile

_tmp = tempfile.mkdtemp(prefix="da_upd_")
os.environ["DA_DATA_DIR"] = _tmp
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, db  # noqa: E402
config.DB_PATH = os.path.join(_tmp, "test.db")
db.init_db()

from app import updater  # noqa: E402

_GIT_FLAGS = ["-c", "user.name=Test", "-c", "user.email=test@test.local"]


def _git(args, cwd):
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"
    return proc.stdout.strip()


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _pin_running_to_folder():
    """Pin RUNNING_VERSION to what the CURRENT folder holds.

    check() compares the running copy against the folder (restart-pending),
    so without pinning, a test repo's versions would always look "behind" the
    real repo this test process was launched from."""
    updater.RUNNING_VERSION = dict(updater.version_string())


def test_version_and_status_non_repo():
    """A folder that is not a git repo degrades gracefully everywhere."""
    plain = tempfile.mkdtemp(prefix="da_plain_", dir=_tmp)
    cwd = os.getcwd()
    try:
        os.chdir(plain)
        ver = updater.version_string()
        assert ver["repo"] is False and ver["version"] == "dev"
        st = updater.check(force=True)
        assert st["status"] == "repo=false"
        gates = updater.update_gates()
        assert gates["ok"] is False and "not a git repository" in gates["reason"]
        res = updater.write_update_script()
        assert res["ok"] is False
    finally:
        os.chdir(cwd)
    print("non-repo graceful degradation OK")


def test_git_flow_end_to_end():
    """Bare remote + clone: up-to-date -> new commit -> update detected ->
    gates pass -> apply writes the updater script + state file."""
    root = tempfile.mkdtemp(prefix="da_repo_", dir=_tmp)
    bare = os.path.join(root, "remote.git")
    work = os.path.join(root, "work")
    _git(["init", "--bare", "-b", "main", bare], root)
    _git(["clone", bare, work], root)
    _write(os.path.join(work, "a.txt"), "v1\n")
    _git(_GIT_FLAGS + ["add", "-A"], work)
    _git(_GIT_FLAGS + ["commit", "-m", "init"], work)
    _git(["branch", "-M", "main"], work)
    _git(["push", "-u", "origin", "main"], work)
    _git(_GIT_FLAGS + ["tag", "v1.0.0"], work)
    _git(["push", "origin", "v1.0.0"], work)

    cwd = os.getcwd()
    try:
        os.chdir(work)
        _pin_running_to_folder()   # folder == running copy -> no restart pending
        ver = updater.version_string()
        assert ver["repo"] is True and ver["tag"] == "v1.0.0", ver

        st = updater.check(force=True)
        assert st["status"] == "ok", st

        # Remote gets a new commit (simulating the next release).
        _write(os.path.join(bare, "..", "seed.txt"), "seed\n")
        seed = os.path.join(root, "seed")
        _git(["clone", bare, seed], root)
        _write(os.path.join(seed, "b.txt"), "v2\n")
        _git(_GIT_FLAGS + ["add", "-A"], seed)
        _git(_GIT_FLAGS + ["commit", "-m", "v2"], seed)
        _git(["push", "origin", "main"], seed)
        _git(_GIT_FLAGS + ["tag", "v1.0.1"], seed)
        _git(["push", "origin", "v1.0.1"], seed)

        st = updater.check(force=True)
        assert st["status"] == "update", st
        assert st["behind"] == 1, st

        gates = updater.update_gates()
        assert gates["ok"] is True and gates["behind"] == 1, gates

        # Apply: writes the detached updater script + snapshots requirements.
        _write(os.path.join(work, "requirements.txt"), "fastapi\n")
        res = updater.write_update_script()
        assert res["ok"] is True, res
        script = os.path.join(config.DATA_DIR, "update_apply.ps1")
        assert os.path.exists(script), "updater script was not written"
        content = open(script, encoding="utf-8").read()
        assert "git pull --ff-only" in content
        assert work.replace("\\", "/") in content or work in content
        assert os.path.exists(os.path.join(config.DATA_DIR, "requirements.before.txt"))

        # State file round-trip.
        assert updater.read_update_result() is None
        _write(os.path.join(config.DATA_DIR, updater.UPDATE_STATE_NAME),
               '{"status": "updated", "detail": "Repository updated.", "ts": "x"}')
        result = updater.read_update_result()
        assert result["status"] == "updated" and "Repository updated" in result["detail"]
        updater.clear_update_result()
        assert updater.read_update_result() is None
    finally:
        os.chdir(cwd)
    print("git update flow (clone -> remote commit -> detect -> gates -> apply) OK")


def test_dirty_tree_and_diverged_blocked():
    """Gates block updates when the tree is dirty or local commits diverge."""
    root = tempfile.mkdtemp(prefix="da_gate_", dir=_tmp)
    bare = os.path.join(root, "remote.git")
    work = os.path.join(root, "work")
    _git(["init", "--bare", "-b", "main", bare], root)
    _git(["clone", bare, work], root)
    _write(os.path.join(work, "a.txt"), "v1\n")
    _git(_GIT_FLAGS + ["add", "-A"], work)
    _git(_GIT_FLAGS + ["commit", "-m", "init"], work)
    _git(["branch", "-M", "main"], work)
    _git(["push", "-u", "origin", "main"], work)

    # updater.* resolves the repo from the CURRENT directory, so chdir into work.
    cwd = os.getcwd()
    os.chdir(work)
    try:
        # Dirty tree: uncommitted change blocks the update.
        _write(os.path.join(work, "a.txt"), "dirty\n")
        gates = updater.update_gates()
        assert gates["ok"] is False and "clean" in gates["reason"], gates
        # The reason must name WHICH folder is dirty and WHICH files changed,
        # so the user can act on it instead of staring at a dead-end message.
        assert work.replace("\\", "/") in gates["reason"], gates
        assert "a.txt" in gates["reason"], gates
        _git(_GIT_FLAGS + ["checkout", "--", "a.txt"], work)

        # Local commit + remote commit: diverged -> blocked, not fast-forwardable.
        seed = os.path.join(root, "seed")
        _git(["clone", bare, seed], root)
        _write(os.path.join(seed, "b.txt"), "remote\n")
        _git(_GIT_FLAGS + ["add", "-A"], seed)
        _git(_GIT_FLAGS + ["commit", "-m", "remote"], seed)
        _git(["push", "origin", "main"], seed)
        _write(os.path.join(work, "c.txt"), "local\n")
        _git(_GIT_FLAGS + ["add", "-A"], work)
        _git(_GIT_FLAGS + ["commit", "-m", "local"], work)
        gates = updater.update_gates()
        assert gates["ok"] is False and "diverge" in gates["reason"], gates
        st = updater.check(force=True)
        assert st["status"] == "diverged", st
        print("dirty-tree + diverged gates OK")
    finally:
        os.chdir(cwd)


def test_throttle():
    """Background checks are throttled; forced checks always run."""
    root = tempfile.mkdtemp(prefix="da_thr_", dir=_tmp)
    bare = os.path.join(root, "remote.git")
    work = os.path.join(root, "work")
    _git(["init", "--bare", "-b", "main", bare], root)
    _git(["clone", bare, work], root)
    _write(os.path.join(work, "a.txt"), "v1\n")
    _git(_GIT_FLAGS + ["add", "-A"], work)
    _git(_GIT_FLAGS + ["commit", "-m", "init"], work)
    _git(["branch", "-M", "main"], work)
    _git(["push", "-u", "origin", "main"], work)

    cwd = os.getcwd()
    try:
        os.chdir(work)
        _pin_running_to_folder()   # folder == running copy -> no restart pending
        st1 = updater.check(force=True)
        assert st1["status"] == "ok", st1
        st2 = updater.check(force=False)   # throttled (just checked)
        assert st2["status"] == "throttled", st2
        st3 = updater.check(force=True)    # forced -> runs again
        assert st3["status"] == "ok", st3
    finally:
        os.chdir(cwd)
    print("check throttling OK")


def test_running_version_vs_disk():
    """The reported version is what the process is RUNNING; when the folder
    moves ahead without a restart (external pull), restart_pending flags it."""
    root = tempfile.mkdtemp(prefix="da_run_", dir=_tmp)
    bare = os.path.join(root, "remote.git")
    work = os.path.join(root, "work")
    _git(["init", "--bare", "-b", "main", bare], root)
    _git(["clone", bare, work], root)
    _write(os.path.join(work, "a.txt"), "v1\n")
    _git(_GIT_FLAGS + ["add", "-A"], work)
    _git(_GIT_FLAGS + ["commit", "-m", "init"], work)
    _git(["branch", "-M", "main"], work)
    _git(_GIT_FLAGS + ["tag", "v1.0.0"], work)

    cwd = os.getcwd()
    saved = updater.RUNNING_VERSION
    try:
        os.chdir(work)
        # Simulate: this process loaded v0.9.0, but the folder is now v1.0.0.
        updater.RUNNING_VERSION = {"version": "v0.9.0", "sha": "abc1234",
                                   "tag": "v0.9.0", "repo": True}
        assert updater.running_version()["version"] == "v0.9.0"
        pend = updater.restart_pending()
        assert pend is not None and pend["version"] == "v1.0.0", pend
        # The folder holds newer code than this process -> the update button
        # must flip: status "update" with restart=True (behind == 0).
        st = updater.check(force=True)
        assert st["status"] == "update", st
        assert st["restart"] is True, st
        assert st["behind"] == 0, st
        assert st["current"]["version"] == "v0.9.0", st
        # Folder matches what is running -> nothing pending, back to "ok".
        updater.RUNNING_VERSION = dict(updater.version_string())
        assert updater.restart_pending() is None
        st = updater.check(force=True)
        assert st["status"] == "ok", st
    finally:
        os.chdir(cwd)
        updater.RUNNING_VERSION = saved
    print("running-vs-disk version reporting OK")


def test_gates_restart_only_and_untracked():
    """Gates: untracked files never block an update; and when the folder is
    up to date with origin but the RUNNING process is behind (external pull),
    the gates pass in restart-only mode so "Update now" can reopen the app on
    the newer files. A genuine behind-origin update still takes priority."""
    root = tempfile.mkdtemp(prefix="da_gates_", dir=_tmp)
    bare = os.path.join(root, "remote.git")
    work = os.path.join(root, "work")
    _git(["init", "--bare", "-b", "main", bare], root)
    _git(["clone", bare, work], root)
    _write(os.path.join(work, "a.txt"), "v1\n")
    _git(_GIT_FLAGS + ["add", "-A"], work)
    _git(_GIT_FLAGS + ["commit", "-m", "init"], work)
    _git(["branch", "-M", "main"], work)
    _git(["push", "-u", "origin", "main"], work)
    _git(_GIT_FLAGS + ["tag", "v1.0.0"], work)
    _git(["push", "origin", "v1.0.0"], work)

    cwd = os.getcwd()
    saved = updater.RUNNING_VERSION
    try:
        os.chdir(work)
        # Untracked files (a user's own .bat, notes, …) must NOT block.
        _write(os.path.join(work, "my notes.txt"), "local only\n")
        _pin_running_to_folder()
        gates = updater.update_gates()
        # Nothing to update yet (folder == origin == running) -> blocked.
        assert gates["ok"] is False and "up to date" in gates["reason"], gates
        # Folder == origin, but this process runs older code -> restart-only.
        updater.RUNNING_VERSION = {"version": "v0.9.0", "sha": "abc1234",
                                   "tag": "v0.9.0", "repo": True}
        gates = updater.update_gates()
        assert gates["ok"] is True and gates.get("restart_only") is True, gates
        st = updater.check(force=True)
        assert st["status"] == "update" and st["restart"] is True, st
        assert st["behind"] == 0, st
        # A genuine behind-origin update still wins over the restart case.
        seed = os.path.join(root, "seed")
        _git(["clone", bare, seed], root)
        _write(os.path.join(seed, "b.txt"), "v2\n")
        _git(_GIT_FLAGS + ["add", "-A"], seed)
        _git(_GIT_FLAGS + ["commit", "-m", "v2"], seed)
        _git(["push", "origin", "main"], seed)
        st = updater.check(force=True)
        assert st["status"] == "update" and st["behind"] == 1, st
        assert "restart" not in st, st
        gates = updater.update_gates()
        assert gates["ok"] is True and "restart_only" not in gates, gates
    finally:
        os.chdir(cwd)
        updater.RUNNING_VERSION = saved
    print("restart-only gates + untracked files OK")


if __name__ == "__main__":
    test_version_and_status_non_repo()
    test_git_flow_end_to_end()
    test_dirty_tree_and_diverged_blocked()
    test_throttle()
    test_running_version_vs_disk()
    test_gates_restart_only_and_untracked()
    print("\nALL UPDATER TESTS PASSED")
