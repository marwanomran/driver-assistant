"""Settings key/value store — every value is stored as JSON."""
import json
from typing import Any

from .connection import _conn


def get_setting(key: str, default: Any = None) -> Any:
    """Read one settings value, JSON-decoded (raw string on decode failure)."""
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
    """Write one settings value as JSON (upsert)."""
    con = _conn()
    con.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)))
    con.commit()
    con.close()


def all_settings() -> dict:
    """Dump every settings row as a decoded dict (Settings UI)."""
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