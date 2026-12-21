"""Check Tolls schema (TDD cycle 1): task_runs + toll_flags tables.

The toll-check feature persists background task state (`task_runs`) and the
flagged tolls of each task (`toll_flags`). Both must exist on a fresh
install AND be added to pre-existing databases by the same `init_db` run —
the live DB is pre-existing, so the migration path is the one that matters.
"""
import sqlite3

import app.db as db


def _tables(path):
    con = sqlite3.connect(path)
    try:
        return {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


def test_fresh_db_gets_task_tables(fresh_db):
    db.init_db(migrate=False)
    names = _tables(fresh_db)
    assert "task_runs" in names
    assert "toll_flags" in names


def test_init_db_is_idempotent(fresh_db):
    db.init_db(migrate=False)
    db._schema_done = False          # simulate a fresh process
    db.init_db(migrate=False)        # must not raise or duplicate
    assert {"task_runs", "toll_flags"} <= _tables(fresh_db)


def test_existing_db_gains_task_tables(fresh_db):
    # Pre-existing database WITHOUT the new tables (old schema).
    con = sqlite3.connect(fresh_db)
    con.executescript(
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "CREATE TABLE channels (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
        " auto_scan INTEGER DEFAULT 0, added_at REAL NOT NULL);")
    con.commit()
    con.close()
    db._schema_done = False
    db.init_db(migrate=False)
    names = _tables(fresh_db)
    assert "task_runs" in names
    assert "toll_flags" in names
    assert "settings" in names and "channels" in names  # old data intact


def _columns(path, table):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        return {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
    finally:
        con.close()


def test_task_runs_columns(fresh_db):
    db.init_db(migrate=False)
    cols = _columns(fresh_db, "task_runs")
    assert {"id", "kind", "status", "window_days", "started_at",
            "finished_at", "summary", "report", "error"} <= cols


def test_toll_flags_columns(fresh_db):
    db.init_db(migrate=False)
    cols = _columns(fresh_db, "toll_flags")
    assert {"id", "task_id", "toll_id", "rule", "driver_name", "driver_id",
            "license_plate", "plaza", "amount", "posting_dt", "detail",
            "created_at"} <= cols