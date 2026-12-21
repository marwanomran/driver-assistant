"""Deactivated (parked) channels: listed greyed-out at the bottom, excluded
from polling, and never revived or overridden by startup/manual/automatic
scans (the fix for deactivated drivers whose channels stay unarchived)."""
import sqlite3

import app.db as db
from app.api.channels import _auto_add_channels, _auto_add_driver_channels


def _columns(path, table):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        return {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
    finally:
        con.close()


def test_fresh_schema_has_deactivated(fresh_db):
    db.init_db(migrate=False)
    assert "deactivated" in _columns(fresh_db, "channels")


def test_legacy_db_gains_deactivated_column(fresh_db):
    # Pre-existing database with the old channels schema (no deactivated).
    con = sqlite3.connect(fresh_db)
    con.executescript(
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "CREATE TABLE channels (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
        " auto_scan INTEGER DEFAULT 0, driver TEXT DEFAULT '',"
        " added_at REAL NOT NULL);")
    con.commit()
    con.close()
    db._schema_done = False
    db.init_db(migrate=True)
    assert "deactivated" in _columns(fresh_db, "channels")
    # Existing rows keep working; the new column defaults to 0 (active).
    db.add_channel("C111", "22933_alice-ando-au", 1, "Alice Ando")
    assert [c["id"] for c in db.active_channels()] == ["C111"]


def test_deactivated_sorts_last_and_active_excludes(fresh_db):
    db.init_db(migrate=False)
    db.add_channel("C111", "22933_alice-ando-au", 1, "Alice Ando")
    db.add_channel("C222", "25929_bob-bernie-au", 1, "Bob Bernie")
    db.add_channel("C333", "98765_carol-cross-au", 1, "Carol Cross")
    assert db.set_channel_deactivated("C222", True) is True
    # Active rows keep the alphabetical driver-name order; the parked row
    # sinks to the very bottom.
    assert [c["id"] for c in db.list_channels()] == ["C111", "C333", "C222"]
    assert [c["id"] for c in db.active_channels()] == ["C111", "C333"]


def test_set_channel_deactivated_unknown_channel(fresh_db):
    db.init_db(migrate=False)
    assert db.set_channel_deactivated("C999", True) is False
    assert db.set_channel_deactivated("C999", False) is False


def test_reactivate_works(fresh_db):
    db.init_db(migrate=False)
    db.add_channel("C111", "22933_alice-ando-au", 1, "Alice Ando")
    db.set_channel_deactivated("C111", True)
    assert db.active_channels() == []
    assert db.set_channel_deactivated("C111", False) is True
    assert [c["id"] for c in db.active_channels()] == ["C111"]


def test_readd_never_revives_deactivated(fresh_db):
    # The DB-layer contract scans rely on: refreshing a row (name/driver)
    # must not flip `deactivated` back to 0.
    db.init_db(migrate=False)
    db.add_channel("C111", "22933_alice-ando-au", 1, "Alice Ando")
    db.set_channel_deactivated("C111", True)
    db.add_channel("C111", "22933_alice-ando-au", 1, "")  # scan re-add
    row = next(c for c in db.list_channels() if c["id"] == "C111")
    assert row["deactivated"] == 1          # still parked
    assert row["driver"] == "Alice Ando"    # empty driver kept


def test_auto_add_skips_existing_and_deactivated(fresh_db):
    db.init_db(migrate=False)
    db.add_channel("C111", "22933_alice-ando-au", 1, "Alice Ando")
    db.add_channel("C222", "25929_bob-bernie-au", 1, "Bob Bernie")
    db.set_channel_deactivated("C222", True)
    chans = [
        {"id": "C111", "name": "22933_alice-ando-au"},    # existing: untouched
        {"id": "C222", "name": "25929_bob-bernie-au"},    # parked: not revived
        {"id": "C333", "name": "98765_carol-cross-au"},   # new: added
        {"id": "C444", "name": "random-channel"},         # not a driver channel
    ]
    added = _auto_add_channels(chans)
    assert added == 1
    rows = {c["id"]: c for c in db.list_channels()}
    assert rows["C111"]["name"] == "22933_alice-ando-au"  # not overridden
    assert rows["C222"]["deactivated"] == 1               # still parked
    assert rows["C333"]["driver"] == "Carol Cross"
    assert "C444" not in rows


def test_auto_add_driver_channels_skips_existing(fresh_db):
    # Startup/manual/automatic scan path: existing entries are never touched
    # (a manually added row keeps its auto_scan=0 provenance).
    db.init_db(migrate=False)
    db.add_channel("C111", "22933_alice-ando-au", 0, "Alice Ando")
    added = _auto_add_driver_channels([
        {"id": "C111", "name": "22933_alice-ando-au"},    # existing: untouched
        {"id": "C222", "name": "25929_bob-bernie-au"},    # new: added
    ])
    assert added == 1
    rows = {c["id"]: c for c in db.list_channels()}
    assert rows["C111"]["auto_scan"] == 0                 # not overridden
    assert rows["C222"]["auto_scan"] == 1