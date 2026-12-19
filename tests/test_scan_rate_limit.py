"""Tests for the driver-channel scan cooldown (30 min) and the startup
auto-scan (skip when recent, auto-add when stale). Run:
python -m pytest tests/test_scan_rate_limit.py -q (or: python tests/test_scan_rate_limit.py).

Uses a throwaway DA_DATA_DIR so the real DB is never touched.
"""
import asyncio
import os
import sys
import tempfile
import time

# Throwaway data dir BEFORE any app import — config derives DB_PATH from it.
_tmp = tempfile.mkdtemp(prefix="da_scan_")
os.environ["DA_DATA_DIR"] = _tmp
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app import server  # noqa: E402

DB_FILE = os.path.join(_tmp, "scan_test.db")
_fresh_count = 0


def _fresh_db():
    """Point the app at a throwaway DB file and initialise it. A unique file
    per test avoids Windows file locks from earlier connections, and the
    schema guard is reset so init_db actually creates the tables."""
    global _fresh_count, DB_FILE
    _fresh_count += 1
    DB_FILE = os.path.join(_tmp, f"scan_{_fresh_count}.db")
    db.config.DB_PATH = DB_FILE
    db._schema_done = False
    db.init_db()


def _run(coro_fn):
    return asyncio.run(coro_fn())


def test_rate_limit_blocks_within_window():
    _fresh_db()
    db.set_setting("slack_token", "xoxp-test")
    db.set_setting("last_driver_scan_ts", time.time() - 60)
    assert server._scan_cooldown_wait() > 0
    resp = _run(server.scan_channels)
    assert resp.status_code == 429
    import json
    body = json.loads(resp.body)
    assert body["ok"] is False
    assert body["rate_limited"] is True
    assert body["wait_minutes"] >= 1
    # scan/apply is gated the same way
    resp2 = _run(lambda: server.scan_apply({}))
    assert resp2.status_code == 429


def test_rate_limit_allows_after_window():
    _fresh_db()
    db.set_setting("slack_token", "xoxp-test")
    db.set_setting("last_driver_scan_ts",
                   time.time() - server.SCAN_MIN_INTERVAL_SECS - 60)
    assert server._scan_cooldown_wait() <= 0
    orig = server._scan_driver_channels

    async def fake_scan(token):
        return ([{"id": "C1TEST01", "name": "12345_john-doe-au",
                  "is_private": True, "is_member": True}], 0)

    server._scan_driver_channels = fake_scan
    try:
        result = _run(server.scan_channels)
    finally:
        server._scan_driver_channels = orig
    assert result["ok"] is True
    assert len(result["channels"]) == 1
    assert result["channels"][0]["driver"] == "John Doe"


def test_scan_driver_channels_filters_non_members_and_stamps():
    _fresh_db()
    fake = [
        {"id": "C1MEMBER01", "name": "12345_john-doe-au",
         "is_private": True, "is_member": True},
        {"id": "C2OUTSIDER", "name": "23456_jane-roe-au",
         "is_private": True, "is_member": False},
    ]
    orig = server._driver_channels

    async def fake_list(_client):
        return fake

    server._driver_channels = fake_list
    try:
        kept, skipped = _run(lambda: server._scan_driver_channels("xoxp-test"))
    finally:
        server._driver_channels = orig
    assert [c["id"] for c in kept] == ["C1MEMBER01"]
    assert skipped == 1
    # the scan stamped the cooldown timestamp
    assert db.get_setting("last_driver_scan_ts") is not None


def test_startup_scan_skips_when_recent():
    _fresh_db()
    db.set_setting("slack_token", "xoxp-test")
    db.set_setting("last_driver_scan_ts", time.time() - 60)
    calls = []
    orig_scan = server._scan_driver_channels
    orig_delay = server._STARTUP_SCAN_DELAY_SECS

    async def fake_scan(token):
        calls.append(token)
        return [], 0

    server._scan_driver_channels = fake_scan
    server._STARTUP_SCAN_DELAY_SECS = 0
    try:
        _run(server._auto_scan_at_startup)
    finally:
        server._scan_driver_channels = orig_scan
        server._STARTUP_SCAN_DELAY_SECS = orig_delay
    assert calls == []          # scan never ran
    assert db.list_channels() == []


def test_startup_scan_skips_without_token():
    _fresh_db()                 # no slack_token setting at all
    calls = []
    orig_scan = server._scan_driver_channels
    orig_delay = server._STARTUP_SCAN_DELAY_SECS

    async def fake_scan(token):
        calls.append(token)
        return [], 0

    server._scan_driver_channels = fake_scan
    server._STARTUP_SCAN_DELAY_SECS = 0
    try:
        _run(server._auto_scan_at_startup)
    finally:
        server._scan_driver_channels = orig_scan
        server._STARTUP_SCAN_DELAY_SECS = orig_delay
    assert calls == []          # silent no-op without a token


def test_startup_scan_auto_adds_when_stale():
    _fresh_db()
    db.set_setting("slack_token", "xoxp-test")
    # A channel with a manually configured driver must keep it.
    db.add_channel("C3KEEP001", "34567_custom-driver-au", auto_scan=1,
                   driver="Custom Name")
    fake = [
        {"id": "C1NEW0001", "name": "12345_john-doe-au",
         "is_private": True, "is_member": True},
        {"id": "C3KEEP001", "name": "34567_custom-driver-au",
         "is_private": True, "is_member": True},
    ]
    orig_scan = server._scan_driver_channels
    orig_delay = server._STARTUP_SCAN_DELAY_SECS

    async def fake_scan(token):
        return fake, 0

    server._scan_driver_channels = fake_scan
    server._STARTUP_SCAN_DELAY_SECS = 0
    try:
        _run(server._auto_scan_at_startup)
    finally:
        server._scan_driver_channels = orig_scan
        server._STARTUP_SCAN_DELAY_SECS = orig_delay
    chans = {c["id"]: c for c in db.list_channels()}
    assert "C1NEW0001" in chans and "C3KEEP001" in chans
    assert chans["C1NEW0001"]["driver"] == "John Doe"
    assert chans["C1NEW0001"]["auto_scan"] == 1
    # manual driver name never overwritten by the scan
    assert chans["C3KEEP001"]["driver"] == "Custom Name"


def test_auto_add_keeps_manual_driver_name():
    _fresh_db()
    db.add_channel("C9KEEP009", "98765_kept-manual-au", auto_scan=1,
                   driver="Hand Typed")
    added = server._auto_add_driver_channels(
        [{"id": "C9KEEP009", "name": "98765_kept-manual-au"}])
    assert added == 1
    row = [c for c in db.list_channels() if c["id"] == "C9KEEP009"][0]
    assert row["driver"] == "Hand Typed"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("all scan-rate-limit tests passed")