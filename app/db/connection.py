"""Connection policy for the db package: one FRESH sqlite3 connection per call.

No pool, no shared connection — every function opens a connection via `_conn()`,
does its work, and closes it itself. `config.DB_PATH` is read dynamically at
every call (attribute access on the config module, never captured at import
time) — this is exactly what lets tests monkeypatch `config.DB_PATH` after
import. WAL is set per connection.

Also hosts the `_schema_done` one-shot state coordination (02-engine §4.3
option (a)): the flag lives on the PACKAGE module (`app.db`) so the test seam
`db._schema_done = False` keeps working after the split.
"""
import asyncio
import sqlite3
import sys

from .. import config

# Dead surface, kept for fidelity: defined but never acquired anywhere in the
# repo (baseline app/db.py:18). Safety relies on SQLite (WAL mode + short
# per-call transactions), not on this lock.
_lock = asyncio.Lock()


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(config.DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def _get_schema_done() -> bool:
    """Read the one-shot init flag from the PACKAGE module (`app.db`).

    Tests reassign `db._schema_done = False` (e.g. tests/test_scan_rate_limit.py:33,
    tests/test_token_health.py:56, tests/test_metrics_backfill.py:86); going
    through sys.modules keeps that seam working when init_db lives in schema.py.
    """
    return getattr(sys.modules["app.db"], "_schema_done", False)


def _set_schema_done(value: bool) -> None:
    """Write the one-shot init flag on the PACKAGE module (same seam)."""
    setattr(sys.modules["app.db"], "_schema_done", value)