"""Managed lifecycle control for the local Strata runtime (Settings buttons).

The app's Strata provider runs under Strata's own supervisor (`strata
runtime`). The Restart / Launch / Close buttons in Settings drive that
supervisor with the same CLI commands the manual "Restart Strata.bat" uses:
check status -> drain -> reload (or start fresh) -> verify one-token
generation. Only ONE operation runs at a time; its progress is tracked here
so the UI can poll it.

Model reloads take minutes, so operations run in a worker thread and the
server answers immediately. Everything is best-effort: a Strata problem must
never disturb the app.
"""
import json
import subprocess
import threading
import time

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

ACTIONS = ("start", "stop", "restart")

# Strata caps its own internal waits (start/stop/verify <= 600 s, restart
# drain <= 1800 s + startup <= 600 s); subprocess timeouts sit just above.
_TIMEOUTS = {"status": 30, "profiles": 30, "start": 660, "restart": 1700,
             "stop": 400, "verify": 660}

_lock = threading.Lock()
_state = {
    "busy": False,
    "action": None,
    "phase": None,
    "started_at": None,
    "finished_at": None,
    "ok": None,
    "message": None,
    "error": None,
    "log": [],
}

_MESSAGES = {
    "restart": "Strata restarted — model reloaded, expert cache rebuilt from scratch, generation verified.",
    "start": "Strata started and verified serving (generation ready).",
    "stop": "Strata stopped (drained). AI calls will fail until it is launched again.",
}


class StrataCtlError(Exception):
    """A Strata lifecycle step failed; the message is user-facing."""


def snapshot() -> dict:
    """Current tracker state (a copy). Busy flag, phase, last result, recent log."""
    with _lock:
        return dict(_state, log=list(_state["log"][-30:]))


# ---------------- CLI helpers ----------------

def _run(cli: str, args: list, timeout: float) -> tuple[int, str]:
    """Run one Strata CLI command hidden; (exit code, combined output)."""
    proc = subprocess.run([cli, *args], capture_output=True, text=True,
                          errors="replace", timeout=timeout,
                          creationflags=_NO_WINDOW, stdin=subprocess.DEVNULL)
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def _first_json(text: str):
    """First JSON object in `text`, tolerating banner lines around it."""
    decoder = json.JSONDecoder()
    idx = (text or "").find("{")
    while idx >= 0:
        try:
            data, _ = decoder.raw_decode(text, idx)
            return data
        except ValueError:
            idx = text.find("{", idx + 1)
    return None


def parse_profiles(payload: str) -> list[dict]:
    """Profile list from `strata profile list --output json`; keeps entries
    that carry an id. Tolerates stray banner lines before/after the JSON."""
    data = _first_json(payload)
    if not isinstance(data, dict):
        return []
    profiles = data.get("profiles")
    if not isinstance(profiles, list):
        return []
    return [p for p in profiles if isinstance(p, dict) and p.get("id")]


def _model_of(source_config: str) -> str:
    """model_name from a saved launch config, '' when unreadable."""
    try:
        with open(source_config, "r", encoding="utf-8-sig") as fh:
            return str(json.load(fh).get("model_name") or "")
    except Exception:
        return ""


def discover_profile(cli: str, model_hint: str | None = None) -> str | None:
    """Name of the launch runtime profile to control, or None.

    `strata profile list` is authoritative. Prefers the profile whose saved
    launch config serves `model_hint` (the app's Strata provider model); a
    single launch-* profile is that profile. Several launch profiles with no
    model match: None — the app never guesses which model to reload."""
    try:
        rc, out = _run(cli, ["profile", "list", "--output", "json"],
                       _TIMEOUTS["profiles"])
    except Exception:
        return None
    launch = [p for p in (parse_profiles(out) if rc == 0 else [])
              if str(p.get("id", "")).startswith("launch-")]
    if not launch:
        return None
    if model_hint:
        for p in launch:
            if _model_of(str(p.get("source_config") or "")) == model_hint:
                return str(p["id"])
    if len(launch) == 1:
        return str(launch[0]["id"])
    return None


def _state_of(cli: str, profile: str) -> str | None:
    """Instance state ('ready', 'stopped', ...) or None when unknown."""
    try:
        rc, out = _run(cli, ["runtime", "status", "--profile", profile,
                             "--output", "json"], _TIMEOUTS["status"])
    except Exception:
        return None
    if rc != 0:
        return None
    data = _first_json(out)
    return str(data.get("state")) if isinstance(data, dict) else None


# ---------------- tracker ----------------

def _log(line: str) -> None:
    with _lock:
        _state["log"].append(line)
        if len(_state["log"]) > 200:
            del _state["log"][:len(_state["log"]) - 200]


def _phase(phase: str) -> None:
    with _lock:
        _state["phase"] = phase


def _finish(ok: bool, message: str | None = None, error: str | None = None) -> None:
    with _lock:
        _state.update(busy=False, phase=None, ok=ok, message=message,
                      error=error, finished_at=time.time())


def start_action(action: str, *, model_hint: str | None = None,
                 on_done=None) -> bool:
    """Claim the single operation slot and run `action` in a worker thread.

    Returns False when the action is unknown or one is already running.
    `on_done(result)` fires on the worker thread when the operation ends."""
    if action not in ACTIONS:
        return False
    with _lock:
        if _state["busy"]:
            return False
        _state.update(busy=True, action=action, phase="starting...",
                      started_at=time.time(), finished_at=None, ok=None,
                      message=None, error=None, log=[])
    threading.Thread(target=_worker, args=(action, model_hint, on_done),
                     daemon=True).start()
    return True


def _step(cli: str, args: list, timeout: float, label: str) -> str:
    _log(f"$ strata {' '.join(args)}")
    try:
        rc, out = _run(cli, args, timeout)
    except Exception as exc:
        _log(f"could not run: {exc}")
        raise StrataCtlError(f"{label} could not be run ({type(exc).__name__})")
    for line in (out or "").splitlines()[-10:]:
        _log(line)
    if rc != 0:
        raise StrataCtlError(f"{label} failed (exit {rc}): {(out or '')[-300:]}")
    return out


def _worker(action: str, model_hint: str | None, on_done) -> None:
    result = {"action": action, "ok": False, "message": None, "error": None}
    try:
        # Lazy facade import (03-TARGET-STRUCTURE §4 rule 7): the baseline's
        # top-level `from . import strata_launch` becomes a call-time resolve
        # through `app.strata_launch`, so attribute patches on that module
        # (tests/test_strata_launch.py:161-164) are seen here and this module
        # stays importable before the facade lands.
        from .. import strata_launch
        cli = strata_launch.strata_cli()
        if not cli:
            raise StrataCtlError(
                "Strata CLI not found under LOCALAPPDATA\\Strata — is Strata "
                "installed on this machine?")
        profile = discover_profile(cli, model_hint)
        if not profile:
            raise StrataCtlError(
                "No saved Strata launch profile found — run `strata launch` "
                "once to set up a model.")
        _log(f"profile: {profile}")
        _phase("checking instance status...")
        state = _state_of(cli, profile)
        _log(f"instance state: {state or 'unknown'}")

        if action == "stop":
            if state == "stopped":
                result.update(ok=True, message="Strata was already stopped.")
            else:
                _phase("draining and stopping...")
                _step(cli, ["runtime", "stop", "--profile", profile],
                      _TIMEOUTS["stop"], "stop")
                result.update(ok=True, message=_MESSAGES["stop"])
        elif action == "start":
            if state == "ready":
                result.update(ok=True,
                              message="Strata was already running — nothing to do.")
            else:
                _phase("loading model (can take a few minutes)...")
                _step(cli, ["runtime", "start", "--profile", profile,
                            "--wait", "600"], _TIMEOUTS["start"], "start")
                _phase("verifying (one-token generation)...")
                _step(cli, ["runtime", "verify", "--profile", profile,
                            "--load", "--wait", "600"], _TIMEOUTS["verify"],
                      "verification")
                result.update(ok=True, message=_MESSAGES["start"])
        else:  # restart
            if state == "ready":
                _phase("draining, then reloading model — the expert cache "
                       "rebuilds from scratch (a few minutes)...")
                _step(cli, ["runtime", "restart", "--profile", profile,
                            "--startup-wait", "600"], _TIMEOUTS["restart"],
                      "restart")
            else:
                # stopped (or unknown): nothing to drain — start fresh.
                _phase("not running — starting fresh (model load takes a few "
                       "minutes)...")
                _step(cli, ["runtime", "start", "--profile", profile,
                            "--wait", "600"], _TIMEOUTS["start"], "start")
            _phase("verifying (one-token generation)...")
            _step(cli, ["runtime", "verify", "--profile", profile,
                        "--load", "--wait", "600"], _TIMEOUTS["verify"],
                  "verification")
            result.update(ok=True, message=_MESSAGES["restart"])

        _finish(True, message=result["message"])
    except StrataCtlError as exc:
        _log(f"error: {exc}")
        _finish(False, error=str(exc))
        result.update(error=str(exc))
    except Exception as exc:
        _log(f"unexpected error: {type(exc).__name__}: {exc}")
        _finish(False, error=f"unexpected error ({type(exc).__name__})")
        result.update(error=f"unexpected error ({type(exc).__name__})")
    if on_done:
        try:
            on_done(result)
        except Exception:
            pass  # announcing a result must never disturb the app


def _wait_idle(deadline_s: float = 20.0) -> bool:
    """Test helper: wait until no operation is busy. True when idle."""
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        if not snapshot()["busy"]:
            return True
        time.sleep(0.01)
    return not snapshot()["busy"]
