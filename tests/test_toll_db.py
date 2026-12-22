"""Check Tolls storage (TDD cycle 3): task_runs / toll_flags DB helpers.

Covers the single-instance guard (running_task), orphan recovery
(recover_interrupted), flag persistence with per-(task,toll,rule) dedupe,
and JSON round-trips of summary/report.
"""
import app.db as db

FLAG = {"toll_id": "1", "rule": "unattributed", "driver_name": "",
        "driver_id": "", "license_plate": "P123", "plaza": "Plaza-E",
        "amount": 12.5, "posting_dt": "2026-12-10 08:00:00 UTC",
        "detail": "no driver"}


def _init(fresh_db):
    db.init_db(migrate=False)


def test_create_and_get_task(fresh_db):
    _init(fresh_db)
    tid = db.create_task("toll_check", 30)
    t = db.get_task(tid)
    assert t["id"] == tid
    assert t["kind"] == "toll_check"
    assert t["status"] == "running"
    assert t["window_days"] == 30
    assert t["started_at"] > 0
    assert t["finished_at"] is None
    assert t["summary"] == {}
    assert t["report"] == {}
    assert db.get_task("nope") is None


def test_create_task_defaults_to_calculator_mode(fresh_db):
    # window_days 0 = "calculator default" (no window) — the new task mode.
    _init(fresh_db)
    tid = db.create_task("toll_check")
    assert db.get_task(tid)["window_days"] == 0


def test_finish_task_roundtrips_json(fresh_db):
    _init(fresh_db)
    tid = db.create_task("toll_check")
    db.finish_task(tid, "done", {"flags": 2}, {"ai": "ok"}, "some error")
    t = db.get_task(tid)
    assert t["status"] == "done"
    assert t["summary"] == {"flags": 2}
    assert t["report"] == {"ai": "ok"}
    assert t["finished_at"] > 0
    assert t["error"] == "some error"


def test_add_flags_dedupes_per_rule(fresh_db):
    _init(fresh_db)
    tid = db.create_task("toll_check")
    dup = dict(FLAG)
    other = dict(FLAG, toll_id="2", rule="outside_assignment")
    n = db.add_flags(tid, [FLAG, dup, other])
    assert n == 2
    rows = db.task_flags(tid)
    assert len(rows) == 2
    assert rows[0]["amount"] == 12.5
    assert {r["rule"] for r in rows} == {"unattributed", "outside_assignment"}


def test_running_task_guard(fresh_db):
    _init(fresh_db)
    assert db.running_task("toll_check") is None
    tid = db.create_task("toll_check")
    r = db.running_task("toll_check")
    assert r is not None and r["id"] == tid
    db.finish_task(tid, "done")
    assert db.running_task("toll_check") is None


def test_recover_interrupted_marks_running_only(fresh_db):
    _init(fresh_db)
    t1 = db.create_task("toll_check")
    t2 = db.create_task("toll_check")
    db.finish_task(t2, "done")
    n = db.recover_interrupted()
    assert n == 1
    assert db.get_task(t1)["status"] == "interrupted"
    assert db.get_task(t1)["error"] == "interrupted by restart"
    assert db.get_task(t2)["status"] == "done"


def test_list_tasks_filters_kind(fresh_db):
    _init(fresh_db)
    a = db.create_task("toll_check")
    db.create_task("other_kind")
    items = db.list_tasks("toll_check")
    assert [t["id"] for t in items] == [a]
    assert len(db.list_tasks()) == 2


def test_alert_task_id_roundtrip(fresh_db):
    _init(fresh_db)
    db.create_alert("toll-check", "T", "B", task_id="t123")
    rows = db.list_alerts()
    assert rows[0]["task_id"] == "t123"
    assert rows[0]["ack"] == 0


def test_acknowledge_task_alerts(fresh_db):
    _init(fresh_db)
    db.create_alert("toll-check", "T", "B", task_id="t1")
    db.create_alert("toll-check", "T", "B", task_id="t1")
    db.create_alert("toll-check", "T", "B", task_id="t2")
    assert db.acknowledge_task_alerts("t1") == 2
    acked = {r["task_id"]: r["ack"] for r in db.list_alerts()}
    assert acked["t1"] == 1 and acked["t2"] == 0
    assert db.acknowledge_task_alerts("t1") == 0   # nothing left to ack