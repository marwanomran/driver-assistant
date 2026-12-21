"""Background start of Strata when it is the active provider.

Strata (local AI) is optional: the app runs fully with DeepSeek or any API
provider. When Strata IS the active provider and its local server is not
up, the app starts it in the background — no screens, no model picking, and
nothing is ever downloaded from here. It reuses the most recently used
saved Strata preset (`strata launch --preset NAME --no-tui`); a preset only
exists after the user ran Strata's own guided setup once, so a machine that
never set Strata up is left alone (the app just notes it in the feed).

All functions here are side-effect-free except `start_background`, and the
server wraps everything so a Strata problem can never disturb the app.
"""
import json
import os
import socket
import subprocess
from urllib.parse import urlparse

# Where the Strata terminal CLI lives (installed per-user, no admin).
_CLI_RELS = ("Strata", "terminal", "current", "bin", "strata.cmd")

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def strata_cli() -> str | None:
    """Path of the Strata CLI on this machine, or None when not installed."""
    base = os.environ.get("LOCALAPPDATA") or ""
    if not base:
        return None
    path = os.path.join(base, *_CLI_RELS)
    return path if os.path.isfile(path) else None


def parse_base_url(base_url: str) -> tuple[str, int]:
    """Provider base URL -> (host, port). 'http://127.0.0.1:8080/v1' ->
    ('127.0.0.1', 8080). Anything unparseable falls back to the default."""
    try:
        u = urlparse((base_url or "").strip())
        host = u.hostname or "127.0.0.1"
        port = u.port or 8080
        return host, int(port)
    except Exception:
        return "127.0.0.1", 8080


def port_up(host: str, port: int, timeout: float = 2.0) -> bool:
    """Cheap TCP probe — is something listening at host:port?"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def parse_presets(payload: str) -> list[dict]:
    """Preset list from `strata launch --list-presets --output json`.

    Tolerates stray banner lines BEFORE or AFTER the JSON object; keeps only
    entries that actually carry a name."""
    text = (payload or "").strip()
    decoder = json.JSONDecoder()
    data = None
    idx = text.find("{")
    while idx >= 0:
        try:
            # raw_decode reads exactly one JSON value and ignores trailing
            # text, so banner lines after the object are harmless.
            data, _ = decoder.raw_decode(text, idx)
            break
        except ValueError:
            idx = text.find("{", idx + 1)
    if data is None:
        return []
    presets = data.get("presets") if isinstance(data, dict) else None
    if not isinstance(presets, list):
        return []
    return [p for p in presets if isinstance(p, dict) and p.get("name")]


def latest_preset(cli: str) -> str | None:
    """Name of the most recently used saved preset, or None when there is
    none. Read-only: `--list-presets` never changes anything."""
    try:
        proc = subprocess.run(
            [cli, "launch", "--list-presets", "--output", "json"],
            capture_output=True, text=True, timeout=30,
            creationflags=_NO_WINDOW)
        presets = parse_presets(proc.stdout)
    except Exception:
        return None
    if not presets:
        return None

    def _stamp(p):
        # ISO-ish stamps ("2026-12-14 07:14:00.551805") sort correctly as text.
        return str(p.get("last_used") or p.get("created") or "")

    return max(presets, key=_stamp).get("name")


def start_background(cli: str, preset: str) -> bool:
    """Spawn `strata launch --preset NAME --no-tui` hidden; True when spawned.

    Safe by construction: with --no-tui Strata never opens screens and never
    asks questions (it refuses instead), and it never restarts an instance
    that is already serving the same choices. True just means the process
    was spawned — use `port_up` to watch for the server coming up."""
    try:
        subprocess.Popen(
            [cli, "launch", "--preset", preset, "--no-tui"],
            creationflags=_NO_WINDOW,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False