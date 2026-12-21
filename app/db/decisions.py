"""Decision audit log + the FIRE_ACTIONS exclusion tuple."""
import json
import time

from .connection import _conn

# Actions the delayed-queue FIRE path writes when it re-logs an already counted
# message — they are NOT new "messages sent to the AI".
FIRE_ACTIONS = ("fired", "dry-run-fire", "cancelled-answered", "fired-sound-only")


def log_decision(ts: str, channel_id: str, channel_name: str, sender: str,
                 text: str, link: str, classification: dict, action: str) -> int:
    """Append one decision row to the audit log; returns the new row id.

    No dedup on ts — the same message can be logged repeatedly (delayed fire
    re-logs; FIRE_ACTIONS exclude those rows from metrics).
    """
    con = _conn()
    cur = con.execute(
        "INSERT INTO decisions(ts,channel_id,channel_name,sender,text,link,"
        "classification,action,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (ts, channel_id, channel_name, sender, text, link,
         json.dumps(classification), action, time.time()))
    con.commit()
    rid = cur.lastrowid
    con.close()
    return rid


def recent_decisions(limit: int = 100) -> list[dict]:
    """Newest-first decision log for the UI (classification decoded; parse
    failure leaves the RAW string in the dict).
    """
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