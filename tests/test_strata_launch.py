"""Tests for the background Strata auto-launch (app/strata_launch.py) and the
server startup hook that uses it.

Everything is hermetic: a fake Strata CLI (.cmd batch under a fake
LOCALAPPDATA), a fake HTTP server for port probing, and monkeypatched
feed/startup internals. No real Strata, no real downloads, no real screens.
Run: python tests/test_strata_launch.py
"""
import asyncio
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

_tmp = tempfile.mkdtemp(prefix="da_strata_")
os.environ["DA_DATA_DIR"] = _tmp
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, db  # noqa: E402
config.DB_PATH = os.path.join(_tmp, "test.db")
db.init_db()

from app import strata_launch  # noqa: E402

_failures: list[str] = []


def check(cond, label):
    if cond:
        print(f"  ok: {label}")
    else:
        _failures.append(label)
        print(f"  FAIL: {label}")


# ---------------- parse_base_url ----------------
print("parse_base_url:")
check(strata_launch.parse_base_url("http://127.0.0.1:8080/v1") == ("127.0.0.1", 8080),
      "normal base url")
check(strata_launch.parse_base_url("http://host.local:9000/api/v1") == ("host.local", 9000),
      "host + non-default port")
check(strata_launch.parse_base_url("garbage") == ("127.0.0.1", 8080),
      "unparseable falls back to default")
check(strata_launch.parse_base_url("") == ("127.0.0.1", 8080),
      "empty falls back to default")

# ---------------- port_up ----------------
print("port_up:")


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"data":[]}')

    def log_message(self, *args):
        pass


_srv = HTTPServer(("127.0.0.1", 0), _H)
_port = _srv.server_address[1]
threading.Thread(target=_srv.serve_forever, daemon=True).start()
check(strata_launch.port_up("127.0.0.1", _port, timeout=2.0) is True,
      "listening port detected")
check(strata_launch.port_up("127.0.0.1", 1, timeout=0.5) is False,
      "closed port reported down")

# ---------------- parse_presets ----------------
print("parse_presets:")
check(strata_launch.parse_presets('{"presets": [{"name": "A"}]}')[0]["name"] == "A",
      "plain json object")
check(strata_launch.parse_presets(
    'banner line\n{"presets": [{"name": "B"}]}\ntrailing')[0]["name"] == "B",
      "tolerates stray banner lines")
check(strata_launch.parse_presets("not json at all") == [], "garbage -> empty")
check(strata_launch.parse_presets("") == [], "empty -> empty")
check(strata_launch.parse_presets('{"presets": [{"name": "A"}, {"no_name": 1}]}')
      == [{"name": "A"}], "entries without a name are dropped")
check(strata_launch.parse_presets('{"presets": "oops"}') == [],
      "presets not a list -> empty")

# ---------------- fake CLI under a fake LOCALAPPDATA ----------------
print("strata_cli / latest_preset (fake CLI):")
fake_local = os.path.join(_tmp, "local")
fake_bin = os.path.join(fake_local, "Strata", "terminal", "current", "bin")
os.makedirs(fake_bin, exist_ok=True)
_fake_ok = os.path.join(fake_bin, "strata.cmd")
with open(_fake_ok, "w", encoding="utf-8") as fh:
    fh.write("@echo off\r\n"
             "echo {\"schema_version\": 1, \"ok\": true, \"presets\": "
             "[{\"name\": \"FakePresetA\", \"last_used\": \"2026-12-01 10:00:00\"}, "
             "{\"name\": \"FakePresetB\", \"last_used\": \"2026-12-13 23:59:59\"}]}\r\n"
             "exit /b 0\r\n")
_fake_bad = os.path.join(fake_bin, "strata_bad.cmd")
with open(_fake_bad, "w", encoding="utf-8") as fh:
    fh.write("@echo off\r\necho sorry, no json here\r\nexit /b 0\r\n")

_old_local = os.environ.get("LOCALAPPDATA")
os.environ["LOCALAPPDATA"] = fake_local
try:
    cli = strata_launch.strata_cli()
    check(cli == _fake_ok, "CLI found under LOCALAPPDATA")
    check(strata_launch.latest_preset(cli) == "FakePresetB",
          "most recently used preset wins")
    check(strata_launch.latest_preset(_fake_bad) is None,
          "unparseable CLI output -> no preset")
finally:
    if _old_local is None:
        os.environ.pop("LOCALAPPDATA", None)
    else:
        os.environ["LOCALAPPDATA"] = _old_local

check(strata_launch.strata_cli() is None or os.path.isfile(strata_launch.strata_cli()),
      "real machine: CLI path either found or None (never a crash)")

# ---------------- startup hook (app.server._ensure_strata_running) ----------------
print("startup hook (monkeypatched):")
import app.server as server  # noqa: E402


def _run_hook(provider, providers, *, cli, preset, spawn_ok, down_for):
    """Run _ensure_strata_running with everything patched; return feed lines.

    `down_for` = how many initial port probes report "down" before it comes
    up (None = already serving). `spawn_ok` = start_background's result.
    asyncio.sleep is a no-op, so the readiness poll finishes instantly.
    """
    collected: list[tuple[str, str]] = []
    probe = {"calls": 0, "seen": []}
    spawns: list[tuple] = []

    db.set_setting("active_provider", provider)
    db.set_setting("providers", providers)

    real = (server.feed.publish, strata_launch.strata_cli,
            strata_launch.latest_preset, strata_launch.start_background,
            strata_launch.port_up, asyncio.sleep)

    async def _publish(kind, message, data=None):
        collected.append((kind, message))

    def _port_up(host, port, timeout=2.0):
        probe["calls"] += 1
        probe["seen"].append((host, port))
        if down_for is None:
            return True  # already serving
        return probe["calls"] > down_for  # first probes down, then up

    async def _sleep(_seconds):
        pass  # never actually wait in tests

    def _spawn(c, p):
        spawns.append((c, p))
        return spawn_ok

    try:
        server.feed.publish = _publish
        strata_launch.strata_cli = lambda: cli
        strata_launch.latest_preset = lambda _cli: preset
        strata_launch.start_background = _spawn
        strata_launch.port_up = _port_up
        server.asyncio.sleep = _sleep
        asyncio.run(server._ensure_strata_running())
    finally:
        (server.feed.publish, strata_launch.strata_cli,
         strata_launch.latest_preset, strata_launch.start_background,
         strata_launch.port_up, asyncio.sleep) = real
    return collected, spawns, probe


_strata_providers = {"strata": {"base_url": "http://127.0.0.1:1234/v1",
                                "model": "m"}}

# 1. Strata active, not serving, CLI + preset present -> background launch,
#    then the port comes up.
lines, spawns, probe = _run_hook("strata", _strata_providers, cli="fake-cli",
                                 preset="PresetX", spawn_ok=True, down_for=1)
check(any("starting it in the background (preset: PresetX)" in m
          for _, m in lines), "announces background start with the preset")
check(any("Strata is up at http://127.0.0.1:1234" in m for _, m in lines),
      "announces readiness at the configured base_url host/port")
check(spawns == [("fake-cli", "PresetX")],
      "spawned exactly once with cli + preset")
check(bool(probe["seen"]) and probe["seen"][0] == ("127.0.0.1", 1234),
      "probed the configured host/port")
check(all(k == "strata" for k, _ in lines), "all feed lines are kind=strata")

# 2. Strata already serving -> silent.
lines, spawns, _ = _run_hook("strata", _strata_providers, cli="fake-cli",
                             preset="PresetX", spawn_ok=True, down_for=None)
check(lines == [] and spawns == [],
      "already serving -> nothing published, nothing spawned")

# 3. Another provider active -> silent, even when Strata is down.
lines, spawns, _ = _run_hook("deepseek", _strata_providers, cli="fake-cli",
                             preset="PresetX", spawn_ok=True, down_for=99)
check(lines == [] and spawns == [],
      "non-strata provider -> hook stays silent")

# 4. Strata active but not installed -> informative feed line, no spawn.
lines, spawns, _ = _run_hook("strata", _strata_providers, cli=None,
                             preset="PresetX", spawn_ok=True, down_for=99)
check(len(lines) == 1 and "not installed" in lines[0][1],
      "CLI missing -> one explanatory feed line")
check(spawns == [], "CLI missing -> nothing spawned")

# 5. Installed but no saved preset (Strata setup never run) -> no spawn,
#    points the user at `strata launch`.
lines, spawns, _ = _run_hook("strata", _strata_providers, cli="fake-cli",
                             preset=None, spawn_ok=True, down_for=99)
check(len(lines) == 1 and "no model is set up yet" in lines[0][1],
      "no preset -> one explanatory feed line")
check(spawns == [], "no preset -> nothing spawned")

# 6. Spawn fails -> one failure feed line, no readiness wait.
lines, spawns, _ = _run_hook("strata", _strata_providers, cli="fake-cli",
                             preset="PresetX", spawn_ok=False, down_for=99)
check(len(lines) == 1 and "could not be started" in lines[0][1],
      "spawn failure -> one explanatory feed line")
check(spawns == [("fake-cli", "PresetX")],
      "spawn failure -> the attempt is still recorded")

# 7. Missing strata entry in providers -> falls back to DEFAULT_PROVIDERS.
db.set_setting("providers", {})
lines, spawns, probe = _run_hook("strata", {}, cli="fake-cli",
                                 preset="PresetX", spawn_ok=True, down_for=None)
default_host_port = None
from app.config import DEFAULT_PROVIDERS  # noqa: E402
from urllib.parse import urlparse as _up
_u = _up(DEFAULT_PROVIDERS["strata"]["base_url"])
default_host_port = (_u.hostname or "127.0.0.1", _u.port or 8080)
check(bool(probe["seen"]) and probe["seen"][0] == default_host_port,
      "no providers entry -> probes the default strata host/port")

_srv.shutdown()

print()
if _failures:
    print(f"{len(_failures)} FAILURE(S):")
    for f in _failures:
        print(f"  - {f}")
    sys.exit(1)
print("ALL TESTS PASSED")