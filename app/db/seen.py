"""Seen-message dedup (PK is the Slack ts alone — a ts seen in one channel
suppresses it everywhere)."""
import time

from .connection import _conn


def is_seen(ts: str) -> bool:
    """Has this message ts already been processed?"""
    con = _conn()
    row = con.execute("SELECT 1 FROM seen_messages WHERE ts=?", (ts,)).fetchone()
    con.close()
    return row is not None


def mark_seen(ts: str, channel_id: str) -> None:
    """Record a processed message ts (INSERT OR IGNORE — duplicates no-op)."""
    con = _conn()
    con.execute(
        "INSERT OR IGNORE INTO seen_messages(ts,channel_id,seen_at) VALUES(?,?,?)",
        (ts, channel_id, time.time()))
    con.commit()
    con.close()