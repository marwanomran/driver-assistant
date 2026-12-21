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

# Posted 40 days before 'now' — older than the unattributed grace period,
# so the happy-path fixture deterministically yields one flag.
_OLD = (datetime.now(timezone.utc) - timedelta(days=40))
POSTING = _OLD.strftime("%Y-%m-%d %H:%M:%S UTC")

TOLL = {"id": "t1", "driverId": "", "truckId": "", "postingDt": POSTING,
        "exitDt": "", "amount": 47.84, "plaza": "Plaza-E",
        "licensePlate": "ABC123", "isPending": False}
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
        return {"pay_date": "2026-12-24", "count": len(self.tolls_rows),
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
    fake = FakeSpotter(tolls_rows=[TOLL], asg_rows=[ASG])
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    chat_calls = []
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(calls=chat_calls))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"
    assert t["summary"]["pay_date"] == "2026-12-24"
    assert t["summary"]["tolls"] == 1
    assert t["summary"]["flags"] == 1
    assert t["summary"]["by_rule"]["unattributed"] == 1
    assert t["summary"]["flag_amount"] == 47.84
    assert t["report"]["ai"]  # AI final text recorded
    assert t["report"]["not_owed"] == {"count": 1, "amount": 47.84}
    assert t["error"] == ""

    flags = db.task_flags(tid)
    assert len(flags) == 1
    assert flags[0]["rule"] == "unattributed"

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


def test_run_check_week_breakdown(wired, monkeypatch):
    """The report groups tolls by ISO week so 'this week' is visible."""
    fake = FakeSpotter(tolls_rows=[TOLL], asg_rows=[ASG])
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(result={"final": "clean"}))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    weeks = db.get_task(tid)["report"].get("weeks") or {}
    assert weeks, "week breakdown must be present"
    total = sum(w["tolls"] for w in weeks.values())
    assert total == 1
    assert any(w["not_owed"] == 1 for w in weeks.values())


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
    fake = FakeSpotter(tolls_rows=[TOLL], asg_rows=[ASG])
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
    fake = FakeSpotter(tolls_rows=[TOLL], asg_rows=[ASG])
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