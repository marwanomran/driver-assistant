"""Shared test setup: repo root on sys.path + a fresh temp DB per test.

`fresh_db` points `config.DB_PATH` at a throwaway file and re-arms the
`init_db` one-shot flag — tests then call `db.init_db(migrate=False)`
themselves so they can control fresh-vs-existing schema scenarios.
"""
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)


@pytest.fixture()
def fresh_db(tmp_path, monkeypatch):
    """A fresh DB path with the one-shot init flag re-armed (schema NOT yet
    created — the test decides when/how init_db runs)."""
    from app import config
    import app.db as db

    path = str(tmp_path / "test.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    db._schema_done = False
    return path