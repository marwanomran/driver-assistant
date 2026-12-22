"""Schema lifecycle: legacy-data migration, DDL, column migrations, reset.

`init_db` creates the full schema (11 tables + 3 indexes) and runs the four
PRAGMA-guarded ALTER migrations for pre-existing databases. The `_schema_done`
one-shot guard lives on the package module via the connection.py helpers.
"""
import os
import shutil
import sqlite3
import sys

from .. import config
from .connection import _conn, _get_schema_done, _set_schema_done

# The exact DDL string passed to executescript (baseline app/db.py:99-175).
_SCHEMA_SQL = """        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS channels (
            id TEXT PRIMARY KEY,          -- channel id (C...)
            name TEXT NOT NULL,           -- channel name
            auto_scan INTEGER DEFAULT 0,  -- 1 = picked up by 5-digit scan
            driver TEXT DEFAULT '',       -- driver name for exact [Driver] match
            deactivated INTEGER DEFAULT 0,-- 1 = parked: listed but never polled
            added_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS seen_messages (
            ts TEXT PRIMARY KEY,          -- Slack message ts
            channel_id TEXT NOT NULL,
            seen_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,             -- message ts
            channel_id TEXT,
            channel_name TEXT,
            sender TEXT,
            text TEXT,
            link TEXT,
            classification TEXT,         -- JSON of AI result
            action TEXT,                 -- 'log' | 'delayed' | 'alert' | 'dry-run'
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS delayed_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_ts TEXT NOT NULL,
            payload TEXT NOT NULL,       -- JSON
            fire_at REAL NOT NULL,
            status TEXT DEFAULT 'pending', -- pending|fired|cancelled|dry-run|failed
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,          -- immediate | delayed | dry-run | sound-only
            channel_id TEXT,
            channel_name TEXT,
            title TEXT,
            body TEXT,
            link TEXT,
            ack INTEGER DEFAULT 0,       -- 0 = pending acknowledgment
            created_at REAL NOT NULL,
            acked_at REAL,
            task_id TEXT DEFAULT ''      -- background task that raised this alert
        );
        CREATE TABLE IF NOT EXISTS feed_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            message TEXT NOT NULL,
            data TEXT NOT NULL,          -- JSON
            ts REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bubbles (
            key TEXT PRIMARY KEY,        -- '{channel_id}:{ts}'
            data TEXT NOT NULL,          -- JSON of the whole bubble state
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ai_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at REAL NOT NULL,    -- when the AI call was made (epoch)
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            purpose TEXT NOT NULL,       -- classify | recheck | suggestions | ...
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            cached_tokens INTEGER NOT NULL DEFAULT 0,
            estimated INTEGER NOT NULL DEFAULT 0,  -- 1 = backfilled estimate
            message_ts TEXT              -- driver message ts that triggered it
        );
        CREATE INDEX IF NOT EXISTS idx_ai_usage_created ON ai_usage(created_at);
        CREATE TABLE IF NOT EXISTS task_runs (
            id TEXT PRIMARY KEY,        -- task id (uuid4 hex)
            kind TEXT NOT NULL,         -- 'toll_check' | ...
            status TEXT NOT NULL,       -- running | done | failed | interrupted
            window_days INTEGER NOT NULL DEFAULT 0,  -- 0 = calculator default (no window)
            started_at REAL NOT NULL,
            finished_at REAL,
            summary TEXT NOT NULL DEFAULT '',   -- JSON stats
            report TEXT NOT NULL DEFAULT '',    -- JSON full report
            error TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_task_runs_kind_started
            ON task_runs(kind, started_at);
        CREATE TABLE IF NOT EXISTS toll_flags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            toll_id TEXT NOT NULL,
            rule TEXT NOT NULL,         -- unattributed | outside_assignment
            driver_name TEXT NOT NULL DEFAULT '',
            driver_id TEXT NOT NULL DEFAULT '',
            license_plate TEXT NOT NULL DEFAULT '',
            plaza TEXT NOT NULL DEFAULT '',
            amount REAL NOT NULL DEFAULT 0,
            posting_dt TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            company TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            UNIQUE(task_id, toll_id, rule)
        );
        CREATE INDEX IF NOT EXISTS idx_toll_flags_task ON toll_flags(task_id);"""


def _legacy_data_dirs() -> list[str]:
    """Ordered list of old data folders to search during one-time migration."""
    dirs = []
    if getattr(sys, "frozen", False):
        appdata = os.environ.get("LOCALAPPDATA")
        if appdata:
            dirs.append(os.path.join(appdata, "DriverAssistant"))
    dirs.append(os.path.join(config.BASE_DIR, "data"))  # app/data (source runs)
    return dirs


def _db_has_schema() -> bool:
    """True when the DB file exists AND has the settings table.

    Mere file existence is NOT a reliable "already installed" signal — a bare
    sqlite3.connect (e.g. the activity feed loading at import time) creates an
    empty placeholder file. Checking for the settings table distinguishes a
    real database from an empty placeholder.
    """
    if not os.path.exists(config.DB_PATH):
        return False
    con = sqlite3.connect(config.DB_PATH)
    try:
        row = con.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='settings'").fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        con.close()


def migrate_legacy_data() -> None:
    """One-time move (copy) of an old data folder (app.db + WAL/SHM + alert
    sounds) into the current Documents location. First existing legacy dir wins.
    """
    if os.path.abspath(config.DB_PATH) != os.path.abspath(config.DEFAULT_DB_PATH):
        return  # custom DB path in use (tests override config.DB_PATH) — never migrate
    if _db_has_schema():
        return  # existing settings always win over any file copy
    for old_dir in _legacy_data_dirs():
        old_db = os.path.join(old_dir, "app.db")
        if not os.path.exists(old_db):
            continue
        # Copy live WAL/SHM too so un-checkpointed data comes along;
        # SQLite recovers from WAL on first open.
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(old_db + suffix):
                shutil.copy2(old_db + suffix, config.DB_PATH + suffix)
        try:
            for name in os.listdir(old_dir):
                if name.startswith("alert_sound."):
                    dest = os.path.join(config.DATA_DIR, name)
                    if not os.path.exists(dest):
                        shutil.copy2(os.path.join(old_dir, name), dest)
        except OSError:
            pass
        break  # only the FIRST existing legacy dir is used


def init_db(migrate: bool = True) -> None:
    """Create the full schema (11 tables + 3 indexes) and run column-level
    migrations for pre-existing databases; one-shot per process. New TABLES
    ride the CREATE-IF-NOT-EXISTS DDL, so pre-existing DBs gain them on the
    next start without any ALTER.
    """
    if _get_schema_done():
        return
    if migrate:
        migrate_legacy_data()
    con = _conn()
    con.executescript(_SCHEMA_SQL)
    # Column migrations for pre-existing DBs — guarded by PRAGMA so they never
    # double-add. The fresh schema already includes these columns.
    cols = {r["name"] for r in con.execute("PRAGMA table_info(channels)").fetchall()}
    if "driver" not in cols:
        con.execute("ALTER TABLE channels ADD COLUMN driver TEXT DEFAULT ''")
    if "deactivated" not in cols:
        con.execute("ALTER TABLE channels ADD COLUMN deactivated INTEGER DEFAULT 0")
    qcols = {r["name"] for r in con.execute("PRAGMA table_info(delayed_queue)").fetchall()}
    if "attempts" not in qcols:
        con.execute("ALTER TABLE delayed_queue ADD COLUMN attempts INTEGER DEFAULT 0")
    acols = {r["name"] for r in con.execute("PRAGMA table_info(alerts)").fetchall()}
    if "message_ts" not in acols:
        con.execute("ALTER TABLE alerts ADD COLUMN message_ts TEXT DEFAULT ''")
    if "task_id" not in acols:
        con.execute("ALTER TABLE alerts ADD COLUMN task_id TEXT DEFAULT ''")
        # One-time backfill: toll-check alerts were created right after their
        # task finished — tie each to the toll_check task that finished
        # closest in time, so older alerts get the in-window Acknowledge too.
        for r in con.execute(
                "SELECT id, created_at FROM alerts "
                "WHERE kind='toll-check' AND task_id=''").fetchall():
            t = con.execute(
                "SELECT id, finished_at FROM task_runs "
                "WHERE kind='toll_check' AND finished_at IS NOT NULL "
                "ORDER BY ABS(finished_at - ?) LIMIT 1",
                (r["created_at"],)).fetchone()
            if t is not None and abs((t["finished_at"] or 0) - r["created_at"]) <= 10:
                con.execute("UPDATE alerts SET task_id=? WHERE id=?",
                            (t["id"], r["id"]))
    ucols = {r["name"] for r in con.execute("PRAGMA table_info(ai_usage)").fetchall()}
    if "estimated" not in ucols:
        con.execute("ALTER TABLE ai_usage ADD COLUMN estimated INTEGER NOT NULL DEFAULT 0")
    fcols = {r["name"] for r in con.execute("PRAGMA table_info(toll_flags)").fetchall()}
    if "company" not in fcols:
        con.execute("ALTER TABLE toll_flags ADD COLUMN company TEXT NOT NULL DEFAULT ''")
    con.commit()
    con.close()
    _set_schema_done(True)


def reset_database() -> None:
    """Delete the database file(s) and recreate an empty schema — used by the
    UI's 'Reset to defaults'. Everything (settings, channels, history, alerts)
    goes back to factory defaults; the app keeps running.
    """
    _set_schema_done(False)  # re-arm init_db BEFORE deletion
    for suffix in ("", "-wal", "-shm"):
        path = config.DB_PATH + suffix
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
    init_db(migrate=False)  # never re-import legacy data after a reset