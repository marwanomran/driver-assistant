"""Delayed queue: schedule alerts to fire later (bubble + asyncio timer paths)."""
import json
import time

from .connection import _conn


def enqueue_delayed(message_ts: str, payload: dict, delay_seconds: int) -> float:
    """Schedule a delayed alert; returns fire_at (caller schedules the asyncio
    timer and renders the bubble). No dedup — the pipeline checks pending_delayed.
    """
    fire_at = time.time() + delay_seconds
    con = _conn()
    con.execute(
        "INSERT INTO delayed_queue(message_ts,payload,fire_at,status,created_at) "
        "VALUES(?,?,?,?,?)",
        (message_ts, json.dumps(payload), fire_at, "pending", time.time()))
    con.commit()
    con.close()
    return fire_at


def pending_delayed() -> list[dict]:
    """All queue rows still pending, soonest-fire first (startup restore +
    fire loop). Payload parse failure yields {} (unlike recent_decisions).
    """
    con = _conn()
    rows = con.execute(
        "SELECT * FROM delayed_queue WHERE status='pending' ORDER BY fire_at"
    ).fetchall()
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
    """Set a queue row's status (no validation — any string accepted)."""
    con = _conn()
    con.execute("UPDATE delayed_queue SET status=? WHERE id=?", (status, id))
    con.commit()
    con.close()


def bump_queue_attempts(id: int) -> int:
    """Increment the failed-post retry counter; returns the NEW attempt count."""
    con = _conn()
    con.execute("UPDATE delayed_queue SET attempts=attempts+1 WHERE id=?", (id,))
    con.commit()
    row = con.execute(
        "SELECT attempts FROM delayed_queue WHERE id=?", (id,)).fetchone()
    con.close()
    return row["attempts"] if row else 0


def cancel_delayed_for_message(message_ts: str) -> int:
    """Cancel pending alerts for a message (e.g. the driver got a reply);
    returns how many were cancelled. Only pending rows flip.
    """
    con = _conn()
    cur = con.execute(
        "UPDATE delayed_queue SET status='cancelled' "
        "WHERE message_ts=? AND status='pending'", (message_ts,))
    con.commit()
    n = cur.rowcount
    con.close()
    return n