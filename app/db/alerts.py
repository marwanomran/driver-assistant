"""Alerts: persist until acknowledged in the UI (never disappear on their own)."""
import time
from typing import Optional

from .connection import _conn


def create_alert(kind: str, title: str, body: str, link: str = "",
                 channel_id: str = "", channel_name: str = "",
                 message_ts: str = "", task_id: str = "") -> int:
    """Persist an alert; returns the new alert id. `message_ts` is the driver
    message's Slack ts — the Alerts tab uses it to reply inside that thread.
    `task_id` ties the alert to a background task (Check Tolls) so that task's
    report window can acknowledge it directly.
    """
    con = _conn()
    cur = con.execute(
        "INSERT INTO alerts(kind,channel_id,channel_name,title,body,link,ack,"
        "message_ts,task_id,created_at) VALUES(?,?,?,?,?,?,0,?,?,?)",
        (kind, channel_id, channel_name, title, body, link, message_ts,
         task_id, time.time()))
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
    """Newest-first alert list for the Alerts tab."""
    con = _conn()
    rows = con.execute(
        "SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def unacked_count() -> int:
    """Number of pending-acknowledgment alerts."""
    con = _conn()
    row = con.execute("SELECT COUNT(*) AS n FROM alerts WHERE ack=0").fetchone()
    con.close()
    return int(row["n"]) if row else 0


def has_unacked_alert(kind: str) -> bool:
    """True when an UNACKNOWLEDGED alert of this kind exists — so
    credential-health checks raise ONE persistent alert instead of a new one
    every cycle.
    """
    con = _conn()
    row = con.execute(
        "SELECT 1 FROM alerts WHERE kind=? AND ack=0 LIMIT 1", (kind,)).fetchone()
    con.close()
    return row is not None


def acknowledge_alert(alert_id: int) -> bool:
    """Mark one alert acknowledged; False if it was already acked."""
    con = _conn()
    cur = con.execute(
        "UPDATE alerts SET ack=1, acked_at=? WHERE id=? AND ack=0",
        (time.time(), alert_id))
    con.commit()
    n = cur.rowcount
    con.close()
    return n > 0


def acknowledge_all_alerts() -> int:
    """Ack every pending alert; returns count."""
    con = _conn()
    cur = con.execute("UPDATE alerts SET ack=1, acked_at=? WHERE ack=0",
                      (time.time(),))
    con.commit()
    n = cur.rowcount
    con.close()
    return n


def acknowledge_task_alerts(task_id: str) -> int:
    """Ack every unacknowledged alert tied to this task id; returns count.
    The Check Tolls report window uses this so its Acknowledge button only
    touches its own alert."""
    con = _conn()
    cur = con.execute(
        "UPDATE alerts SET ack=1, acked_at=? WHERE task_id=? AND ack=0",
        (time.time(), task_id))
    con.commit()
    n = cur.rowcount
    con.close()
    return n


def clear_alerts() -> int:
    """Delete ALL alert rows (acked or not); returns count deleted."""
    con = _conn()
    cur = con.execute("DELETE FROM alerts")
    con.commit()
    n = cur.rowcount
    con.close()
    return n


def prune_old_alerts(max_age_seconds: float) -> int:
    """Delete alerts older than max_age_seconds (acked AND unacked alike)."""
    con = _conn()
    cur = con.execute("DELETE FROM alerts WHERE created_at < ?",
                      (time.time() - max_age_seconds,))
    con.commit()
    n = cur.rowcount
    con.close()
    return n