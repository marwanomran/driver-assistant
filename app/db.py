"""SQLite storage: settings, channels, seen messages, decision log, delayed queue.

All tables are created on first run. Settings are key/value JSON.
"""
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import time
from typing import Any, Optional

from . import config

_schema_done = False
_lock = asyncio.Lock()


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(config.DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def _legacy_data_dirs() -> list[str]:
    """Folders used by older versions, checked in order during migration."""
    dirs = []
    if getattr(sys, "frozen", False):
        appdata = os.environ.get("LOCALAPPDATA")
        if appdata:
            dirs.append(os.path.join(appdata, "DriverAssistant"))
    dirs.append(os.path.join(config.BASE_DIR, "data"))   # app/data (source runs)
    return dirs


def _db_has_schema() -> bool:
    """True if the DB file already contains the app schema.

    Mere file existence is NOT a reliable 'already installed' signal: a bare
    sqlite3.connect() (e.g. the activity feed loading at import time) creates
    an empty schema-less file. Checking for the settings table distinguishes
    a real database from an empty placeholder."""
    if not os.path.exists(config.DB_PATH):
        return False
    try:
        con = sqlite3.connect(config.DB_PATH)
        try:
            row = con.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name='settings'").fetchone()
            return row is not None
        finally:
            con.close()
    except sqlite3.Error:
        return False


def migrate_legacy_data() -> None:
    """One-time move of the old data folder to the new Documents location.

    Never runs when a custom DB path is in use (tests) or when the new DB
    already has data — existing settings always win over any file copy."""
    if os.path.abspath(config.DB_PATH) != os.path.abspath(config.DEFAULT_DB_PATH):
        return
    if _db_has_schema():
        return
    for old_dir in _legacy_data_dirs():
        old_db = os.path.join(old_dir, "app.db")
        if not os.path.exists(old_db):
            continue
        # Copy the DB plus any live WAL/SHM files so un-checkpointed data
        # comes along; SQLite recovers from the WAL on first open.
        for suffix in ("", "-wal", "-shm"):
            src = old_db + suffix
            if os.path.exists(src):
                shutil.copy2(src, config.DB_PATH + suffix)
        # Carry over uploaded alert sounds.
        try:
            for name in os.listdir(old_dir):
                if name.startswith("alert_sound."):
                    dst = os.path.join(config.DATA_DIR, name)
                    if not os.path.exists(dst):
                        shutil.copy2(os.path.join(old_dir, name), dst)
        except OSError:
            pass
        break


def init_db(migrate: bool = True) -> None:
    global _schema_done
    if _schema_done:
        return
    if migrate:
        migrate_legacy_data()
    con = _conn()
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS channels (
            id TEXT PRIMARY KEY,          -- channel id (C...)
            name TEXT NOT NULL,           -- channel name
            auto_scan INTEGER DEFAULT 0,  -- 1 = picked up by 5-digit scan
            driver TEXT DEFAULT '',       -- driver name for exact [Driver] match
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
            acked_at REAL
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
        """
    )
    # Migration: add the driver column to pre-existing databases.
    cols = {r["name"] for r in con.execute("PRAGMA table_info(channels)").fetchall()}
    if "driver" not in cols:
        con.execute("ALTER TABLE channels ADD COLUMN driver TEXT DEFAULT ''")
    # Migration: retry counter for delayed-queue alert post failures.
    qcols = {r["name"] for r in con.execute("PRAGMA table_info(delayed_queue)").fetchall()}
    if "attempts" not in qcols:
        con.execute("ALTER TABLE delayed_queue ADD COLUMN attempts INTEGER DEFAULT 0")
    # Migration: message ts on alerts — lets the Alerts tab reply in-thread.
    acols = {r["name"] for r in con.execute("PRAGMA table_info(alerts)").fetchall()}
    if "message_ts" not in acols:
        con.execute("ALTER TABLE alerts ADD COLUMN message_ts TEXT DEFAULT ''")
    con.commit()
    con.close()
    _schema_done = True


def get_setting(key: str, default: Any = None) -> Any:
    con = _conn()
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    con.close()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except Exception:
        return row["value"]


def set_setting(key: str, value: Any) -> None:
    con = _conn()
    con.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )
    con.commit()
    con.close()


def all_settings() -> dict:
    con = _conn()
    rows = con.execute("SELECT key, value FROM settings").fetchall()
    con.close()
    out = {}
    for r in rows:
        try:
            out[r["key"]] = json.loads(r["value"])
        except Exception:
            out[r["key"]] = r["value"]
    return out


def reset_database() -> None:
    """Delete the database file(s) and recreate an empty schema — used by the
    UI's 'Reset to defaults'. Everything (settings, channels, history, alerts)
    goes back to factory defaults; the app keeps running."""
    global _schema_done
    _schema_done = False
    for suffix in ("", "-wal", "-shm"):
        path = config.DB_PATH + suffix
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
    init_db(migrate=False)   # never re-import legacy data after a reset


# ---------- channels ----------

def list_channels() -> list[dict]:
    con = _conn()
    rows = con.execute("SELECT * FROM channels ORDER BY name").fetchall()
    con.close()
    return [dict(r) for r in rows]


def add_channel(channel_id: str, name: str, auto_scan: int = 0,
                driver: str = "") -> None:
    """Add or refresh a channel. An empty driver on re-add keeps the existing
    one (so re-scanning never wipes a configured driver name)."""
    con = _conn()
    con.execute(
        "INSERT INTO channels(id,name,auto_scan,driver,added_at) VALUES(?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
        "driver=COALESCE(NULLIF(excluded.driver,''), channels.driver)",
        (channel_id, name, auto_scan, driver, time.time()),
    )
    con.commit()
    con.close()


def set_channel_driver(channel_id: str, driver: str) -> bool:
    """Set (or clear, with '') the driver name used for exact message search.
    Returns False if the channel does not exist."""
    con = _conn()
    cur = con.execute("UPDATE channels SET driver=? WHERE id=?",
                      (driver, channel_id))
    con.commit()
    n = cur.rowcount
    con.close()
    return n > 0


def remove_channel(channel_id: str) -> None:
    con = _conn()
    con.execute("DELETE FROM channels WHERE id=?", (channel_id,))
    con.commit()
    con.close()


# ---------- dedup ----------

def is_seen(ts: str) -> bool:
    con = _conn()
    row = con.execute("SELECT 1 FROM seen_messages WHERE ts=?", (ts,)).fetchone()
    con.close()
    return row is not None


def mark_seen(ts: str, channel_id: str) -> None:
    con = _conn()
    con.execute(
        "INSERT OR IGNORE INTO seen_messages(ts,channel_id,seen_at) VALUES(?,?,?)",
        (ts, channel_id, time.time()),
    )
    con.commit()
    con.close()


# ---------- decisions ----------

def log_decision(ts: str, channel_id: str, channel_name: str, sender: str,
                 text: str, link: str, classification: dict, action: str) -> int:
    con = _conn()
    cur = con.execute(
        "INSERT INTO decisions(ts,channel_id,channel_name,sender,text,link,"
        "classification,action,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (ts, channel_id, channel_name, sender, text, link,
         json.dumps(classification), action, time.time()),
    )
    con.commit()
    rid = cur.lastrowid
    con.close()
    return rid


def recent_decisions(limit: int = 100) -> list[dict]:
    con = _conn()
    rows = con.execute(
        "SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["classification"] = json.loads(d["classification"] or "{}")
        except Exception:
            pass
        out.append(d)
    return out


# ---------- delayed queue ----------

def enqueue_delayed(message_ts: str, payload: dict, delay_seconds: int) -> float:
    fire_at = time.time() + delay_seconds
    con = _conn()
    con.execute(
        "INSERT INTO delayed_queue(message_ts,payload,fire_at,status,created_at) "
        "VALUES(?,?,?,?,?)",
        (message_ts, json.dumps(payload), fire_at, "pending", time.time()),
    )
    con.commit()
    con.close()
    return fire_at


def pending_delayed() -> list[dict]:
    con = _conn()
    rows = con.execute(
        "SELECT * FROM delayed_queue WHERE status='pending' ORDER BY fire_at").fetchall()
    con.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d["payload"])
        except Exception:
            d["payload"] = {}
        out.append(d)
    return out


def mark_queue(id: int, status: str) -> None:
    con = _conn()
    con.execute("UPDATE delayed_queue SET status=? WHERE id=?", (status, id))
    con.commit()
    con.close()


def bump_queue_attempts(id: int) -> int:
    """Increment the failed-post retry counter; returns the new attempt count."""
    con = _conn()
    con.execute("UPDATE delayed_queue SET attempts=attempts+1 WHERE id=?", (id,))
    con.commit()
    row = con.execute("SELECT attempts FROM delayed_queue WHERE id=?",
                      (id,)).fetchone()
    con.close()
    return row["attempts"] if row else 0


def cancel_delayed_for_message(message_ts: str) -> int:
    """Cancel pending alerts for a message (e.g. driver got a reply)."""
    con = _conn()
    cur = con.execute(
        "UPDATE delayed_queue SET status='cancelled' "
        "WHERE message_ts=? AND status='pending'", (message_ts,))
    con.commit()
    n = cur.rowcount
    con.close()
    return n


# ---------- alerts (persistent, require acknowledgment) ----------

def create_alert(kind: str, title: str, body: str, link: str = "",
                 channel_id: str = "", channel_name: str = "",
                 message_ts: str = "") -> int:
    """Persist an alert. It stays unacknowledged until acknowledged in the UI,
    so it never disappears on its own. `message_ts` is the driver message's
    Slack ts — the Alerts tab uses it to reply inside that message's thread."""
    con = _conn()
    cur = con.execute(
        "INSERT INTO alerts(kind,channel_id,channel_name,title,body,link,ack,"
        "message_ts,created_at) VALUES(?,?,?,?,?,?,0,?,?)",
        (kind, channel_id, channel_name, title, body, link, message_ts,
         time.time()),
    )
    con.commit()
    rid = cur.lastrowid
    con.close()
    return rid


def get_alert(alert_id: int) -> Optional[dict]:
    """One alert by id, or None."""
    con = _conn()
    row = con.execute("SELECT * FROM alerts WHERE id=?", (alert_id,)).fetchone()
    con.close()
    return dict(row) if row else None


def list_alerts(limit: int = 100) -> list[dict]:
    con = _conn()
    rows = con.execute(
        "SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def unacked_count() -> int:
    con = _conn()
    row = con.execute("SELECT COUNT(*) AS n FROM alerts WHERE ack=0").fetchone()
    con.close()
    return int(row["n"]) if row else 0


def acknowledge_alert(alert_id: int) -> bool:
    """Mark one alert acknowledged. Returns False if it was already acked."""
    con = _conn()
    cur = con.execute(
        "UPDATE alerts SET ack=1, acked_at=? WHERE id=? AND ack=0",
        (time.time(), alert_id))
    con.commit()
    n = cur.rowcount
    con.close()
    return n > 0


def acknowledge_all_alerts() -> int:
    con = _conn()
    cur = con.execute(
        "UPDATE alerts SET ack=1, acked_at=? WHERE ack=0", (time.time(),))
    con.commit()
    n = cur.rowcount
    con.close()
    return n


def clear_alerts() -> int:
    """Delete all alert rows (acknowledged or not)."""
    con = _conn()
    cur = con.execute("DELETE FROM alerts")
    con.commit()
    n = cur.rowcount
    con.close()
    return n


def prune_old_alerts(max_age_seconds: float) -> int:
    """Delete alerts older than max_age_seconds. Used when acknowledgment is
    not required, so alerts auto-expire instead of persisting."""
    con = _conn()
    cur = con.execute("DELETE FROM alerts WHERE created_at < ?",
                      (time.time() - max_age_seconds,))
    con.commit()
    n = cur.rowcount
    con.close()
    return n


# ---------- persisted activity feed (survives restarts) ----------

def save_feed_event(kind: str, message: str, data: dict, ts: float) -> None:
    """Persist one system event for replay after a restart."""
    con = _conn()
    con.execute("INSERT INTO feed_events(kind,message,data,ts) VALUES(?,?,?,?)",
                (kind, message, json.dumps(data or {}, default=str), ts))
    con.commit()
    con.close()


def load_feed_events(limit: int = 300) -> list[dict]:
    """Most recent system events, oldest first (replay order)."""
    con = _conn()
    rows = con.execute(
        "SELECT kind,message,data,ts FROM feed_events ORDER BY id DESC LIMIT ?",
        (int(limit),)).fetchall()
    con.close()
    out = []
    for r in reversed(rows):
        try:
            data = json.loads(r["data"])
        except Exception:
            data = {}
        out.append({"kind": r["kind"], "message": r["message"],
                    "data": data if isinstance(data, dict) else {},
                    "ts": r["ts"]})
    return out


def prune_feed_events(max_rows: int) -> int:
    """Keep only the newest `max_rows` system events."""
    con = _conn()
    con.execute(
        "DELETE FROM feed_events WHERE id NOT IN "
        "(SELECT id FROM feed_events ORDER BY id DESC LIMIT ?)", (int(max_rows),))
    con.commit()
    n = con.execute("SELECT changes()").fetchone()[0]
    con.close()
    return n or 0


def upsert_bubble(key: str, data: dict) -> None:
    """Persist the full bubble state (latest wins)."""
    con = _conn()
    con.execute(
        "INSERT INTO bubbles(key,data,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET data=excluded.data, "
        "updated_at=excluded.updated_at",
        (key, json.dumps(data, default=str), time.time()))
    con.commit()
    con.close()


def delete_bubble(key: str) -> None:
    con = _conn()
    con.execute("DELETE FROM bubbles WHERE key=?", (key,))
    con.commit()
    con.close()


def load_bubbles() -> dict:
    """All persisted bubbles, oldest first by updated_at (insertion order)."""
    con = _conn()
    rows = con.execute(
        "SELECT key,data FROM bubbles ORDER BY updated_at").fetchall()
    con.close()
    out = {}
    for r in rows:
        try:
            b = json.loads(r["data"])
        except Exception:
            continue
        if isinstance(b, dict) and b.get("key"):
            out[r["key"]] = b
    return out


def prune_bubbles(keep: int) -> int:
    """Keep only the newest `keep` bubbles (by updated_at)."""
    con = _conn()
    con.execute(
        "DELETE FROM bubbles WHERE key NOT IN "
        "(SELECT key FROM bubbles ORDER BY updated_at DESC LIMIT ?)",
        (int(keep),))
    con.commit()
    n = con.execute("SELECT changes()").fetchone()[0]
    con.close()
    return n or 0