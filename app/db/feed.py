"""Activity-feed persistence: system events (replay after restart) + bubbles."""
import json
import time

from .connection import _conn


def save_feed_event(kind: str, message: str, data: dict, ts: float) -> None:
    """Persist one system event for replay after a restart."""
    con = _conn()
    con.execute(
        "INSERT INTO feed_events(kind,message,data,ts) VALUES(?,?,?,?)",
        (kind, message, json.dumps(data or {}, default=str), ts))
    con.commit()
    con.close()


def load_feed_events(limit: int = 300) -> list[dict]:
    """Most recent system events in OLDEST-FIRST replay order."""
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
    """Keep only the newest max_rows system events; returns count removed."""
    con = _conn()
    con.execute(
        "DELETE FROM feed_events WHERE id NOT IN "
        "(SELECT id FROM feed_events ORDER BY id DESC LIMIT ?)", (int(max_rows),))
    con.commit()
    n = con.execute("SELECT changes()").fetchone()[0]
    con.close()
    return n or 0


def upsert_bubble(key: str, data: dict) -> None:
    """Persist the full bubble state; latest wins. Key format:
    '{channel_id}:{ts}'. updated_at = now on EVERY upsert (bump semantics).
    """
    con = _conn()
    con.execute(
        "INSERT INTO bubbles(key,data,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET data=excluded.data, "
        "updated_at=excluded.updated_at",
        (key, json.dumps(data, default=str), time.time()))
    con.commit()
    con.close()


def delete_bubble(key: str) -> None:
    """Remove one persisted bubble (finalized/expired). Dead surface in the
    baseline (no callers) — kept for module fidelity.
    """
    con = _conn()
    con.execute("DELETE FROM bubbles WHERE key=?", (key,))
    con.commit()
    con.close()


def load_bubbles() -> dict:
    """All persisted bubbles, OLDEST FIRST by updated_at (insertion order).
    Unparseable rows are skipped; non-dict payloads dropped.
    """
    con = _conn()
    rows = con.execute("SELECT key,data FROM bubbles ORDER BY updated_at").fetchall()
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
    """Keep only the newest keep bubbles by updated_at; returns count removed."""
    con = _conn()
    con.execute(
        "DELETE FROM bubbles WHERE key NOT IN "
        "(SELECT key FROM bubbles ORDER BY updated_at DESC LIMIT ?)",
        (int(keep),))
    con.commit()
    n = con.execute("SELECT changes()").fetchone()[0]
    con.close()
    return n or 0