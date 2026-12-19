"""Tests for the Metrics-tab backfill estimates. Run:
python -m pytest tests -q  (or: python tests/test_metrics_backfill.py).

Uses a throwaway DA_DATA_DIR so the real DB is never touched.
"""
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import — config derives DB_PATH from it.
_tmp = tempfile.mkdtemp(prefix="da_backfill_")
os.environ["DA_DATA_DIR"] = _tmp
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402


def _mk(ts: str, action: str, classification, text: str = "hello driver"):
    db.log_decision(ts, "C1", "chan", "U1", text, "",
                    classification if classification is not None else {},
                    action)
    if classification is None:
        # log_decision always stores a JSON dict; blank it out like a row that
        # never got a classification.
        con = db._conn()
        con.execute("UPDATE decisions SET classification=NULL WHERE ts=?", (ts,))
        con.commit()
        con.close()


def test_backfill_estimates_idempotent():
    db.init_db()
    # Clear rows another test file may have left in this shared-process DB,
    # so the counts below are exact regardless of pytest collection order.
    con = db._conn()
    con.execute("DELETE FROM ai_usage")
    con.commit()
    con.close()
    db.set_setting("system_prompt", "x" * 400)

    # Counted messages with classifications -> should be backfilled (3).
    _mk("111.0001", "log", {"requires_attention": "no"})
    _mk("111.0002", "delayed", {"requires_attention": "yes"})
    _mk("111.0003", "dry-run(log)", {"requires_attention": "no"})
    # FIRE re-log -> NOT a new AI call -> skipped.
    _mk("111.0004", "fired", {"requires_attention": "no"})
    # Already has a REAL logged call for this message ts -> skipped.
    _mk("111.0005", "log", {"requires_attention": "no"})
    db.log_ai_usage("strata", "m", "classify",
                    {"prompt_tokens": 10, "completion_tokens": 5},
                    message_ts="111.0005")
    # No classification -> skipped.
    _mk("111.0006", "log", None)

    n = db.backfill_estimated_usage()
    assert n == 3, n
    # Second run: settings guard -> no-op.
    assert db.backfill_estimated_usage() == 0

    con = db._conn()
    rows = con.execute(
        "SELECT message_ts, estimated, purpose, prompt_tokens, "
        "completion_tokens FROM ai_usage WHERE estimated=1").fetchall()
    con.close()
    assert {r["message_ts"] for r in rows} == {"111.0001", "111.0002", "111.0003"}
    for r in rows:
        assert r["purpose"] == "classify"
        assert r["prompt_tokens"] >= 100  # 400-char prompt alone / 4 + slack
        assert r["completion_tokens"] >= 1

    s = db.metrics_summary(0)
    assert s["estimated_calls"] == 3
    # 3 estimates + the 1 real logged call.
    assert s["ai_calls"] == 4
    print("backfill estimates + idempotency OK")


def test_migration_adds_estimated_column():
    """A pre-existing DB without the column gains it on init_db()."""
    import sqlite3
    path = db.config.DB_PATH
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE ai_usage DROP COLUMN estimated")
    con.commit()
    con.close()
    db._schema_done = False   # force init_db() to re-run its migrations
    db.init_db()
    con = sqlite3.connect(path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(ai_usage)")}
    con.close()
    assert "estimated" in cols
    print("estimated column migration OK")


if __name__ == "__main__":
    test_backfill_estimates_idempotent()
    test_migration_adds_estimated_column()
    print("\nALL BACKFILL TESTS PASSED")