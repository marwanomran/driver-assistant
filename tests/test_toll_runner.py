"""Check Tolls task runner (calculator era): start_check / run_check.

The runner orchestrates: Spotter calculator fetch (current pay date) ->
deterministic flags -> AI analysis (read-only run_chat) -> task row + alert
+ feed events. Tests patch the call-time seams (tms.SpotterClient,
feed.publish*, knowledge_agent.run_chat, pipeline.provider_cfg) and drive
run_check directly with asyncio.run.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import app.db as db
from app.activity import feed
from app.engine import toll_check
from app.integrations import tms
from app.integrations.ai import AIError
from app.integrations.tms import SpotterError

# Tolls inside the pay week: the runner scopes everything to the week
# containing FakeSpotter's pay date (2026-12-24, a Thursday — Monday-start
# week 2026-12-21..2026-12-27), so fixtures must be dated within it.
#   TOLL       — driver "111" charged to truck "12211" (ASG: driverAId 111,
#                contract start 2026-11-01) -> no flag (on-truck, post-start).
#   TOLL_FLAG  — driver "222" charged to the same truck -> driver_mismatch
#                (deterministically flagged inside the week).
#   TOLL_OUT   — same as TOLL_FLAG but dated the previous Sunday: outside
#                the pay week -> excluded by scoping even though it would flag.
_POSTING = datetime(2026, 12, 23, 8, 30, tzinfo=timezone.utc)
POSTING = _POSTING.strftime("%Y-%m-%d %H:%M:%S UTC")
PAY_DATE = "2026-12-24"
_OUTSIDE = _POSTING - timedelta(days=3)
OUTSIDE_POSTING = _OUTSIDE.strftime("%Y-%m-%d %H:%M:%S UTC")

TOLL = {"id": "t1", "driverId": "111", "truckId": "12211", "postingDt": POSTING,
        "exitDt": "", "amount": 47.84, "plaza": "Plaza-E",
        "licensePlate": "ABC123", "isPending": False}
TOLL_FLAG = {"id": "t2", "driverId": "222", "truckId": "12211",
             "postingDt": POSTING, "exitDt": "", "amount": 12.00,
             "plaza": "Plaza-W", "licensePlate": "DEF456", "isPending": True}
TOLL_OUT = {"id": "t9", "driverId": "222", "truckId": "12211",
            "postingDt": OUTSIDE_POSTING, "exitDt": "", "amount": 12.00,
            "plaza": "Plaza-X", "licensePlate": "XYZ999", "isPending": True}
ASG = {"id": "12211", "unitId": "SET-C201", "truckProfileId": "3283",
       "driverAId": "111", "driverAFullName": "Ann",
       "driverAContractStart": "2026-11-01",
       "driverBId": "", "driverBFullName": ""}


class FakeSpotter:
    """Stands in for SpotterClient: payroll_calc() + get() for assignments."""

    def __init__(self, tolls_rows=(), asg_rows=(), calc_exc=None,
                 asg_exc=None):
        self.tolls_rows = list(tolls_rows)
        self.asg_rows = list(asg_rows)
        self.calc_exc = calc_exc
        self.asg_exc = asg_exc
        self.calc_calls = []

    async def payroll_calc(self, pay_date=""):
        self.calc_calls.append(pay_date)
        if self.calc_exc:
            raise self.calc_exc
        total = sum(float(r.get("amount") or 0) for r in self.tolls_rows)
        return {"pay_date": PAY_DATE, "count": len(self.tolls_rows),
                "total_amount": round(total, 2), "tolls": self.tolls_rows}

    async def get(self, path, params=None):
        if self.asg_exc:
            raise self.asg_exc
        return self.asg_rows


def _chat(result=None, exc=None, calls=None):
    async def fake(cfg, history, user_content, user_name,
                   max_rounds=16, out=None, on_step=None):
        if calls is not None:
            calls.append(str(user_content))
        if on_step:
            await on_step({"type": "thinking", "text": "weighing the tolls"})
        if exc:
            raise exc
        return result or {"final": "This week's toll picture looks clean.",
                          "sources": [], "transcript": "", "rounds": 1,
                          "thinking": ""}
    return fake


@pytest.fixture()
def wired(fresh_db, monkeypatch):
    """Fresh DB + recording feed + patchable provider cfg + clean task set."""
    db.init_db(migrate=False)
    published, transient = [], []

    async def fake_publish(kind, message, data=None):
        published.append((kind, message, data))

    async def fake_transient(kind, message, data=None):
        transient.append((kind, message, data))

    monkeypatch.setattr(feed, "publish", fake_publish)
    monkeypatch.setattr(feed, "publish_transient", fake_transient)
    monkeypatch.setattr(toll_check, "_running", set())

    from app import pipeline as pipeline_mod
    monkeypatch.setattr(pipeline_mod.pipeline, "provider_cfg",
                        lambda: {"kind": "chat", "label": "test-provider"})
    yield {"published": published, "transient": transient}


def _alerts():
    return db.list_alerts()


def test_start_check_spawns_task(wired, monkeypatch):
    calls = []

    async def fake_run(tid):
        calls.append(tid)

    monkeypatch.setattr(toll_check, "run_check", fake_run)

    async def _drive():
        tid = await toll_check.start_check()
        await asyncio.sleep(0.05)   # let the scheduled task run to completion
        return tid

    tid = asyncio.run(_drive())
    assert calls == [tid]
    t = db.get_task(tid)
    assert t["status"] == "running"   # fake_run does not finish the task
    assert t["kind"] == "toll_check"
    assert t["window_days"] == 0      # 0 = calculator default, no window


def test_start_check_refuses_second_task(wired):
    db.create_task("toll_check")
    with pytest.raises(toll_check.TaskRunningError):
        asyncio.run(toll_check.start_check())


def test_run_check_happy_path(wired, monkeypatch):
    fake = FakeSpotter(tolls_rows=[TOLL, TOLL_FLAG], asg_rows=[ASG])
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    chat_calls = []
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(calls=chat_calls))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"
    assert t["summary"]["pay_date"] == PAY_DATE
    assert t["summary"]["week_start"] == "2026-12-21"
    assert t["summary"]["week_end"] == "2026-12-27"
    assert t["summary"]["tolls"] == 2
    assert t["summary"]["total_amount"] == 59.84
    assert t["summary"]["flags"] == 1
    assert t["summary"]["by_rule"]["driver_mismatch"] == 1
    assert t["summary"]["flag_amount"] == 12.00
    assert t["report"]["week"] == {"start": "2026-12-21", "end": "2026-12-27"}
    assert t["report"]["ai"]  # AI final text recorded
    assert t["report"]["not_owed"] == {"count": 1, "amount": 12.00}
    assert t["error"] == ""

    flags = db.task_flags(tid)
    assert len(flags) == 1
    assert flags[0]["rule"] == "driver_mismatch"

    alerts = _alerts()
    assert len(alerts) == 1
    assert alerts[0]["kind"] == "toll-check"

    alert_events = [p for p in wired["published"] if p[0] == "alert"]
    assert alert_events, "completion must publish an alert event"
    assert alert_events[0][2]["task_id"] == tid
    assert alert_events[0][2]["sound"] is False

    # step log: review-step events tagged with the task id
    steps = [d["step"] for k, m, d in wired["transient"]
             if k == "review-step" and d.get("review_id") == tid]
    types = [s.get("type") for s in steps]
    assert "start" in types and "final" in types
    assert "thinking" in types  # AI on_step forwarded verbatim
    assert chat_calls, "AI analysis must run when a chat provider exists"


def test_run_check_scopes_to_pay_week(wired, monkeypatch):
    """The report covers the pay week only: tolls dated outside it are
    excluded from counts, flags and totals (even when they'd be flagged)."""
    fake = FakeSpotter(tolls_rows=[TOLL, TOLL_FLAG, TOLL_OUT],
                       asg_rows=[ASG])
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(result={"final": "clean"}))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"
    # only the in-week tolls survive scoping: 2 tolls, $59.84, one flag
    assert t["summary"]["tolls"] == 2
    assert t["summary"]["total_amount"] == 59.84
    assert t["summary"]["flags"] == 1
    assert t["report"]["week"] == {"start": "2026-12-21", "end": "2026-12-27"}
    ids = [f["toll_id"] for f in db.task_flags(tid)]
    assert ids == ["t2"]            # the outside-week mismatch (t9) is excluded


def test_run_check_persists_steps_for_later_viewing(wired, monkeypatch):
    """Steps are transient on the wire, but the task report must keep them so
    a FINISHED task can still show the AI's steps when reopened later."""
    fake = FakeSpotter(tolls_rows=[TOLL], asg_rows=[ASG])
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(result={"final": "clean"}))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    steps = t["report"].get("steps") or []
    types = [s.get("type") for s in steps]
    assert types[0] == "start"
    assert "thinking" in types      # AI on_step recorded too
    assert "final" in types


def test_run_check_ai_failure_still_completes(wired, monkeypatch):
    fake = FakeSpotter(tolls_rows=[TOLL, TOLL_FLAG], asg_rows=[ASG])
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(exc=AIError("provider down")))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"          # AI failure must NOT fail the task
    assert "provider down" in t["report"].get("ai_error", "")
    assert len(db.task_flags(tid)) == 1   # deterministic flags still persisted
    assert len(_alerts()) == 1            # report alert still raised


def test_run_check_spotter_failure_marks_failed(wired, monkeypatch):
    fake = FakeSpotter(calc_exc=SpotterError("token expired"))
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "failed"
    assert "token expired" in t["error"]
    assert db.task_flags(tid) == []
    # a failure alert lets the UI learn about it too
    alerts = _alerts()
    assert len(alerts) == 1 and alerts[0]["kind"] == "toll-check"
    err_steps = [d["step"] for k, m, d in wired["transient"]
                 if k == "review-step" and d.get("review_id") == tid]
    assert any(s.get("type") == "error" for s in err_steps)


def test_run_check_decision_provider_skips_ai(wired, monkeypatch):
    """A decision model cannot free-text chat (codebase convention:
    cfg['kind'] == 'decision' everywhere) — record and skip, flags still run."""
    from app import pipeline as pipeline_mod
    monkeypatch.setattr(pipeline_mod.pipeline, "provider_cfg",
                        lambda: {"kind": "decision", "label": "openjev"})
    fake = FakeSpotter(tolls_rows=[TOLL, TOLL_FLAG], asg_rows=[ASG])
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    chat_calls = []
    monkeypatch.setattr("app.knowledge_agent.run_chat", _chat(calls=chat_calls))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"
    assert chat_calls == []               # no AI call with a decision model
    assert "no chat provider" in t["report"].get("ai", "")
    assert t["summary"]["flags"] == 1     # deterministic part still runs