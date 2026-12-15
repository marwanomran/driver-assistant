"""Tests for the Strata lifecycle controller (app/strata_ctl.py) and the
server endpoints that expose it (/api/strata/status, /api/strata/{action}).

Everything is hermetic: fake Strata CLIs (.cmd batch files under fake
LOCALAPPDATA dirs), a call log, and monkeypatched feed/start_action. No real
Strata is touched — nothing here can restart, stop, or reload a real runtime.
Run: python tests/test_strata_ctl.py
"""
import asyncio
import os
import sys
import tempfile
import threading
import time

_tmp = tempfile.mkdtemp(prefix="da_stratactl_")
os.environ["DA_DATA_DIR"] = _tmp
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, db  # noqa: E402
config.DB_PATH = os.path.join(_tmp, "test.db")
db.init_db()

from app import strata_ctl  # noqa: E402

_failures: list[str] = []


def check(cond, label):
    if cond:
        print(f"  ok: {label}")
    else:
        _failures.append(label)
        print(f"  FAIL: {label}")


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


# ---------------- _first_json / parse_profiles (pure) ----------------
print("_first_json / parse_profiles:")
check(strata_ctl._first_json('banner\n{"a": 1}\ntrailing') == {"a": 1},
      "first JSON object found amid banner lines")
check(strata_ctl._first_json("no json here") is None, "garbage -> None")
check(strata_ctl._first_json("") is None, "empty -> None")
check(strata_ctl.parse_profiles(
    '{"profiles": [{"id": "launch-x"}, {"no_id": 1}]}') == [{"id": "launch-x"}],
    "entries without an id are dropped")
check(strata_ctl.parse_profiles('{"profiles": "oops"}') == [],
      "profiles not a list -> empty")
check(strata_ctl.parse_profiles("garbage") == [], "garbage -> empty")

# ---------------- discovery fake CLI ----------------
print("discover_profile (fake CLI):")
_disc_local = os.path.join(_tmp, "local_disc")
_disc_bin = os.path.join(_disc_local, "Strata", "terminal", "current", "bin")
os.makedirs(_disc_bin, exist_ok=True)
_DISC_CLI = os.path.join(_disc_bin, "strata.cmd")
_write(_DISC_CLI, "@echo off\r\n"
      "if \"%FAKE_PROFILES%\"==\"two\" goto :two\r\n"
      "if \"%FAKE_PROFILES%\"==\"none\" goto :none\r\n"
      "echo {\"schema_version\": 1, \"ok\": true, \"profiles\": "
      "[{\"id\": \"launch-only\", \"revision\": \"r1\", "
      "\"source_config\": \"%CFG_ONLY%\"}]}\r\n"
      "exit /b 0\r\n"
      ":two\r\n"
      "echo {\"schema_version\": 1, \"ok\": true, \"profiles\": "
      "[{\"id\": \"launch-a\", \"revision\": \"r1\", "
      "\"source_config\": \"%CFG_A%\"}, {\"id\": \"launch-b\", "
      "\"revision\": \"r2\", \"source_config\": \"%CFG_B%\"}]}\r\n"
      "exit /b 0\r\n"
      ":none\r\n"
      "echo {\"schema_version\": 1, \"ok\": true, \"profiles\": "
      "[{\"id\": \"cloud-profile\", \"revision\": \"r1\"}]}\r\n"
      "exit /b 0\r\n")

_cfg_dir = os.path.join(_tmp, "cfgs")
os.makedirs(_cfg_dir, exist_ok=True)
_write(os.path.join(_cfg_dir, "only.json"), '{"model_name": "solo-model"}')
_write(os.path.join(_cfg_dir, "a.json"), '{"model_name": "alpha"}')
_write(os.path.join(_cfg_dir, "b.json"), '{"model_name": "beta"}')

_old_local = os.environ.get("LOCALAPPDATA")
os.environ["LOCALAPPDATA"] = _disc_local
# NOTE: the fake CLI echoes these paths INSIDE a JSON string, so they must
# contain no backslashes (\U, \M ... are invalid JSON escapes). Forward
# slashes work for open() on Windows too.
os.environ["CFG_ONLY"] = os.path.join(_cfg_dir, "only.json").replace("\\", "/")
os.environ["CFG_A"] = os.path.join(_cfg_dir, "a.json").replace("\\", "/")
os.environ["CFG_B"] = os.path.join(_cfg_dir, "b.json").replace("\\", "/")
try:
    os.environ["FAKE_PROFILES"] = "single"
    check(strata_ctl.discover_profile(_DISC_CLI, None) == "launch-only",
          "single launch profile is picked with no hint")
    check(strata_ctl.discover_profile(_DISC_CLI, "solo-model") == "launch-only",
          "single launch profile is picked on model match")
    check(strata_ctl.discover_profile(_DISC_CLI, "other-model") == "launch-only",
          "single launch profile is picked even without a model match")
    os.environ["FAKE_PROFILES"] = "two"
    check(strata_ctl.discover_profile(_DISC_CLI, "beta") == "launch-b",
          "model hint picks the matching profile")
    check(strata_ctl.discover_profile(_DISC_CLI, "alpha") == "launch-a",
          "model hint picks the other matching profile")
    check(strata_ctl.discover_profile(_DISC_CLI, "gamma") is None,
          "several profiles, no match -> None (never guesses)")
    check(strata_ctl.discover_profile(_DISC_CLI, None) is None,
          "several profiles, no hint -> None")
    os.environ["FAKE_PROFILES"] = "none"
    check(strata_ctl.discover_profile(_DISC_CLI, "solo-model") is None,
          "no launch-* profiles -> None")
    check(strata_ctl.discover_profile("missing-cli", None) is None,
          "CLI that cannot run -> None")
finally:
    if _old_local is None:
        os.environ.pop("LOCALAPPDATA", None)
    else:
        os.environ["LOCALAPPDATA"] = _old_local

# ---------------- flow fake CLI (full operations) ----------------
print("operations (fake CLI, fake state):")
_flow_local = os.path.join(_tmp, "local_flow")
_flow_bin = os.path.join(_flow_local, "Strata", "terminal", "current", "bin")
os.makedirs(_flow_bin, exist_ok=True)
_calllog = os.path.join(_tmp, "calls.log")
_write(os.path.join(_flow_bin, "strata.cmd"), "@echo off\r\n"
      "echo %*>>\"%CALLLOG%\"\r\n"
      "if \"%1\"==\"profile\" goto :profiles\r\n"
      "if \"%2\"==\"status\" goto :status\r\n"
      "if \"%2\"==\"restart\" goto :restart\r\n"
      "if \"%2\"==\"start\" goto :start\r\n"
      "if \"%2\"==\"stop\" goto :stop\r\n"
      "if \"%2\"==\"verify\" goto :verify\r\n"
      "echo unknown command\r\n"
      "exit /b 2\r\n"
      ":profiles\r\n"
      "echo {\"schema_version\": 1, \"ok\": true, \"profiles\": "
      "[{\"id\": \"launch-testmodel\", \"revision\": \"rev1\", "
      "\"source_config\": \"%CFG%\"}]}\r\n"
      "exit /b 0\r\n"
      ":status\r\n"
      "if \"%FAKE_STATE%\"==\"ready\" goto :st_ready\r\n"
      "echo {\"schema_version\": 1, \"ok\": true, "
      "\"profile\": \"launch-testmodel\", \"state\": \"stopped\"}\r\n"
      "exit /b 0\r\n"
      ":st_ready\r\n"
      "echo {\"schema_version\": 1, \"ok\": true, "
      "\"profile\": \"launch-testmodel\", \"state\": \"ready\", "
      "\"api_url\": \"http://127.0.0.1:8080\"}\r\n"
      "exit /b 0\r\n"
      ":restart\r\n"
      "if \"%FAKE_DELAY%\"==\"1\" ping -n 4 127.0.0.1 >nul\r\n"
      "if \"%FAKE_FAIL%\"==\"restart\" exit /b 7\r\n"
      "echo restart ok\r\n"
      "exit /b 0\r\n"
      ":start\r\n"
      "if \"%FAKE_DELAY%\"==\"1\" ping -n 4 127.0.0.1 >nul\r\n"
      "if \"%FAKE_FAIL%\"==\"start\" exit /b 7\r\n"
      "echo start ok\r\n"
      "exit /b 0\r\n"
      ":stop\r\n"
      "if \"%FAKE_DELAY%\"==\"1\" ping -n 4 127.0.0.1 >nul\r\n"
      "if \"%FAKE_FAIL%\"==\"stop\" exit /b 7\r\n"
      "echo stop ok\r\n"
      "exit /b 0\r\n"
      ":verify\r\n"
      "if \"%FAKE_FAIL%\"==\"verify\" exit /b 7\r\n"
      "echo verify ok\r\n"
      "exit /b 0\r\n")

_cfg_file = os.path.join(_cfg_dir, "flow.json")
_write(_cfg_file, '{"model_name": "test-model"}')
os.environ["LOCALAPPDATA"] = _flow_local
os.environ["CALLLOG"] = _calllog
os.environ["CFG"] = _cfg_file.replace("\\", "/")  # inside JSON in the fake CLI


def run_op(action, *, state, fail=None, delay=None, hint="test-model"):
    """Run one lifecycle operation against the fake CLI; return
    (snapshot, cli_calls, on_done_result)."""
    _write(_calllog, "")
    os.environ["FAKE_STATE"] = state
    os.environ["FAKE_FAIL"] = fail or ""
    os.environ["FAKE_DELAY"] = delay or ""
    results: list[dict] = []
    started = strata_ctl.start_action(action, model_hint=hint,
                                      on_done=results.append)
    check(started, f"start_action('{action}') accepted")
    strata_ctl._wait_idle(deadline_s=30)
    deadline = time.time() + 5
    while not results and time.time() < deadline:
        time.sleep(0.01)
    snap = strata_ctl.snapshot()
    calls = [ln.strip() for ln in open(_calllog).read().splitlines()
             if ln.strip()]
    return snap, calls, (results[0] if results else None)


# 1. restart while ready -> restart + verify (the bat's happy path)
snap, calls, res = run_op("restart", state="ready")
check(snap["ok"] is True and snap["busy"] is False, "restart: ok, not busy")
check(any("runtime restart" in c for c in calls), "restart: runtime restart ran")
check(any("runtime verify" in c and "--load" in c for c in calls),
      "restart: verify --load ran")
check(not any(c.startswith("runtime start") for c in calls),
      "restart: no plain start when already ready")
check(res and res["ok"] is True and "restarted" in (res["message"] or ""),
      "restart: on_done reports success")
check("restarted" in (snap["message"] or ""), "restart: snapshot carries message")
check(len(snap["log"]) > 0, "restart: log captured")

# 2. restart while stopped -> start fresh + verify (no drain)
snap, calls, res = run_op("restart", state="stopped")
check(snap["ok"] is True, "restart(stopped): ok")
check(any("runtime start" in c for c in calls)
      and not any("runtime restart" in c for c in calls),
      "restart(stopped): start fresh, no restart/drain")
check(any("runtime verify" in c for c in calls),
      "restart(stopped): still verified afterwards")

# 3. launch while ready -> no-op, nothing spawned
snap, calls, res = run_op("start", state="ready")
check(snap["ok"] is True and "already running" in (snap["message"] or ""),
      "start(ready): no-op success")
check(not any(c.startswith("runtime start") for c in calls)
      and not any(c.startswith("runtime verify") for c in calls),
      "start(ready): nothing spawned, nothing verified")

# 4. launch while stopped -> start + verify
snap, calls, res = run_op("start", state="stopped")
check(snap["ok"] is True, "start(stopped): ok")
check(any("runtime start" in c for c in calls)
      and any("runtime verify" in c for c in calls),
      "start(stopped): start + verify ran")

# 5. close while ready -> stop only
snap, calls, res = run_op("stop", state="ready")
check(snap["ok"] is True, "stop(ready): ok")
check(any("runtime stop" in c for c in calls)
      and not any(c.startswith("runtime verify") for c in calls),
      "stop(ready): stop ran, no verify")

# 6. close while stopped -> no-op
snap, calls, res = run_op("stop", state="stopped")
check(snap["ok"] is True and "already stopped" in (snap["message"] or ""),
      "stop(stopped): no-op success")
check(not any(c.startswith("runtime stop") for c in calls),
      "stop(stopped): nothing spawned")

# 7. failing step -> error recorded, slot freed, on_done carries the error
snap, calls, res = run_op("restart", state="ready", fail="restart")
check(snap["ok"] is False and snap["busy"] is False,
      "failure: not ok, slot freed")
check(snap["error"] and "restart failed" in snap["error"],
      "failure: user-facing error message")
check(res and res["ok"] is False and res["error"],
      "failure: on_done carries the error")

# 8. verify failure after a successful restart still reports failure
snap, calls, res = run_op("restart", state="ready", fail="verify")
check(snap["ok"] is False and snap["error"] and "verification failed" in snap["error"],
      "verify failure: reported as failure")

# 9. one operation at a time: a slow op blocks a second start
_write(_calllog, "")
os.environ["FAKE_STATE"] = "ready"
os.environ["FAKE_FAIL"] = ""
os.environ["FAKE_DELAY"] = "1"   # the fake CLI pauses ~3 s per step
results: list[dict] = []
check(strata_ctl.start_action("stop", model_hint="test-model",
                              on_done=results.append) is True,
      "busy: first op started")
check(strata_ctl.start_action("restart", model_hint="test-model") is False,
      "busy: second op refused while one runs")
check(strata_ctl.snapshot()["busy"] is True, "busy: tracker says busy")
check(strata_ctl.start_action("bogus") is False, "unknown action refused")
strata_ctl._wait_idle(deadline_s=30)
check(strata_ctl.snapshot()["busy"] is False, "busy: slot freed when done")

# 10. model hint reaches discovery (profile picked by matching model_name)
snap, calls, res = run_op("stop", state="ready", hint="test-model")
check(snap["ok"] is True, "hint: operation succeeded with matching hint")
snap, calls, res = run_op("stop", state="ready", hint="wrong-model")
check(snap["ok"] is True,
      "hint mismatch: single profile still used (no guess needed)")

# 11. missing CLI -> friendly error, no crash
_old_local = os.environ.get("LOCALAPPDATA")
os.environ["LOCALAPPDATA"] = os.path.join(_tmp, "empty_local")
try:
    results = []
    check(strata_ctl.start_action("restart", on_done=results.append) is True,
          "no CLI: op accepted")
    strata_ctl._wait_idle(deadline_s=15)
    snap = strata_ctl.snapshot()
    check(snap["ok"] is False and snap["error"] and "not found" in snap["error"],
          "no CLI: friendly error message")
    check(results and results[0]["ok"] is False, "no CLI: on_done fired")
finally:
    os.environ["LOCALAPPDATA"] = _old_local or ""

# ---------------- server endpoints ----------------
print("server endpoints:")
import app.server as server  # noqa: E402
from app.config import DEFAULT_PROVIDERS  # noqa: E402

# model hint comes from the saved strata provider
db.set_setting("providers", {"strata": {"model": "test-model"}})
check(server._strata_model_hint() == "test-model",
      "hint: saved strata model used")
db.set_setting("providers", {})
check(server._strata_model_hint() == DEFAULT_PROVIDERS["strata"]["model"],
      "hint: falls back to the default strata model")
db.set_setting("providers", {"strata": {"model": "test-model"}})

_real_start = strata_ctl.start_action
captured: dict = {}


def _fake_start(action, *, model_hint=None, on_done=None):
    captured["action"] = action
    captured["model_hint"] = model_hint
    captured["on_done"] = on_done
    captured["calls"] = captured.get("calls", 0) + 1
    return captured.pop("ret", True)


try:
    strata_ctl.start_action = _fake_start

    # unknown action -> 400
    resp = asyncio.run(server.strata_action("bogus"))
    check(resp.status_code == 400, "POST unknown action -> 400")
    check(captured.get("calls", 0) == 0, "POST unknown action never starts work")

    # busy -> 409
    captured["ret"] = False
    resp = asyncio.run(server.strata_action("restart"))
    check(resp.status_code == 409, "POST while busy -> 409")

    # accepted -> immediate response with the tracker snapshot
    captured["ret"] = True
    captured.pop("calls", None)
    resp = asyncio.run(server.strata_action("restart"))
    check(resp["ok"] is True and resp["started"] is True
          and resp["action"] == "restart", "POST restart -> started")
    check(isinstance(resp.get("status"), dict) and "busy" in resp["status"],
          "POST restart -> snapshot included")
    check(captured["model_hint"] == "test-model",
          "POST restart -> provider model passed as hint")
    check(callable(captured.get("on_done")), "POST restart -> announce hook given")

    # status endpoint reflects the tracker
    resp = asyncio.run(server.strata_status())
    check(resp["ok"] is True and isinstance(resp["status"], dict),
          "GET status -> tracker snapshot")

    # announce: worker-thread result -> feed.publish on the main loop
    published: list[tuple] = []

    async def _fake_publish(kind, message, data=None):
        published.append((kind, message, data))

    loop = asyncio.new_event_loop()
    _loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    _loop_thread.start()
    real_publish = server.feed.publish
    server.feed.publish = _fake_publish
    try:
        fut = asyncio.run_coroutine_threadsafe(server.strata_action("stop"), loop)
        fut.result(timeout=10)
        on_done = captured["on_done"]
        threading.Thread(target=on_done, args=(
            {"action": "stop", "ok": True, "message": "Strata stopped.",
             "error": None},)).start()
        deadline = time.time() + 5
        while not published and time.time() < deadline:
            time.sleep(0.01)
        check(len(published) == 1 and published[0][0] == "strata"
              and "stopped" in published[0][1],
              "announce: success published as kind=strata")
        threading.Thread(target=on_done, args=(
            {"action": "stop", "ok": False, "message": None,
             "error": "stop failed"},)).start()
        deadline = time.time() + 5
        while len(published) < 2 and time.time() < deadline:
            time.sleep(0.01)
        check(len(published) == 2 and published[1][0] == "error",
              "announce: failure published as kind=error")
    finally:
        server.feed.publish = real_publish
        loop.call_soon_threadsafe(loop.stop)
        _loop_thread.join(timeout=5)
finally:
    strata_ctl.start_action = _real_start

print()
if _failures:
    print(f"{len(_failures)} FAILURE(S):")
    for f in _failures:
        print(f"  - {f}")
    sys.exit(1)
print("ALL TESTS PASSED")