"""task_runs / toll_flags storage for background tasks (Check Tolls).

One row per task run (state machine: running -> done|failed|interrupted),
one row per flagged toll (UNIQUE task_id+toll_id+rule keeps reruns tidy).
`summary`/`report` are JSON text; `_task_dict` parses them back to dicts so
callers never touch json themselves. All helpers read config.DB_PATH per
call (connection.py policy) — safe while the app is running (WAL).
"""
import json
import time
import uuid
from typing import Optional

from .connection import _conn


def create_task(kind: str, window_days: int = 0) -> str:
    """Insert a `running` task row; returns the new task id (uuid4 hex).
    `window_days` 0 = calculator default (no window — the task reads the
    Payroll -> Calculator tab for its current pay date)."""
    tid = uuid.uuid4().hex
    con = _conn()
    con.execute(
        "INSERT INTO task_runs(id,kind,status,window_days,started_at) "
        "VALUES(?,?,?,?,?)",
        (tid, kind, "running", int(window_days), time.time()))
    con.commit()
    con.close()
    return tid


def _task_dict(row) -> dict:
    d = dict(row)
    for key in ("summary", "report"):
        try:
            d[key] = json.loads(d.get(key) or "{}")
        except (TypeError, ValueError):
            d[key] = {}
    return d


def get_task(task_id: str) -> Optional[dict]:
    """One task by id (summary/report parsed), or None."""
    con = _conn()
    row = con.execute("SELECT * FROM task_runs WHERE id=?",
                      (task_id,)).fetchone()
    con.close()
    return _task_dict(row) if row is not None else None


def list_tasks(kind: str = "", limit: int = 50) -> list:
    """Tasks newest-first; `kind` filters (e.g. 'toll_check')."""
    con = _conn()
    if kind:
        rows = con.execute(
            "SELECT * FROM task_runs WHERE kind=? ORDER BY started_at DESC "
            "LIMIT ?", (kind, int(limit))).fetchall()
    else:
        rows = con.execute(
            "SELECT * FROM task_runs ORDER BY started_at DESC LIMIT ?",
            (int(limit),)).fetchall()
    con.close()
    return [_task_dict(r) for r in rows]


def finish_task(task_id: str, status: str, summary=None, report=None,
                error: str = "") -> None:
    """Move a task to its terminal state and persist the report payload."""
    con = _conn()
    con.execute(
        "UPDATE task_runs SET status=?, finished_at=?, summary=?, report=?, "
        "error=? WHERE id=?",
        (status, time.time(),
         json.dumps(summary or {}, ensure_ascii=False),
         json.dumps(report or {}, ensure_ascii=False),
         str(error or ""), task_id))
    con.commit()
    con.close()


def add_flags(task_id: str, flags) -> int:
    """Persist flag rows (INSERT OR IGNORE — (task,toll,rule) is unique);
    returns the number actually inserted."""
    con = _conn()
    now = time.time()
    rows = [(task_id, str(f.get("toll_id") or ""), str(f.get("rule") or ""),
             str(f.get("driver_name") or ""), str(f.get("driver_id") or ""),
             str(f.get("license_plate") or ""), str(f.get("plaza") or ""),
             float(f.get("amount") or 0), str(f.get("posting_dt") or ""),
             str(f.get("detail") or ""), str(f.get("company") or ""), now)
            for f in (flags or [])]
    cur = con.executemany(
        "INSERT OR IGNORE INTO toll_flags(task_id,toll_id,rule,driver_name,"
        "driver_id,license_plate,plaza,amount,posting_dt,detail,company,"
        "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    n = cur.rowcount
    con.close()
    return n


def task_flags(task_id: str) -> list:
    """All flag rows for one task, in insertion order."""
    con = _conn()
    rows = con.execute(
        "SELECT * FROM toll_flags WHERE task_id=? ORDER BY id",
        (task_id,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def running_task(kind: str) -> Optional[dict]:
    """The still-running task of this kind (single-instance guard), or None."""
    con = _conn()
    row = con.execute(
        "SELECT * FROM task_runs WHERE kind=? AND status='running' "
        "ORDER BY started_at LIMIT 1", (kind,)).fetchone()
    con.close()
    return _task_dict(row) if row is not None else None


def recover_interrupted() -> int:
    """Startup orphan recovery: every `running` task died with the previous
    process (closing the app window kills the server). Mark them
    `interrupted`; returns how many were recovered."""
    con = _conn()
    cur = con.execute(
        "UPDATE task_runs SET status='interrupted', finished_at=?, "
        "error='interrupted by restart' WHERE status='running'",
        (time.time(),))
    con.commit()
    n = cur.rowcount
    con.close()
    return n