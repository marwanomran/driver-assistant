"""Toll Ownership Check task runner (calculator era): start_check / run_check.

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

# The runner scopes EVERY pending row of a driver the pay run charges,
# regardless of posting date (the Tolls tab list == the payroll total).
# FakeSpotter's payroll rows state payStartDate/payEndDate
# 2026-12-15..2026-12-21 (Tuesday..Monday) for pay date 2026-12-24; the
# cycle is reported as context. The ownership rule follows the EXIT date
# against the truck's assignment change-log (LOGS below).
#   TOLL       — driver "111" (Ann) charged to truck "12211"; the log shows
#                None -> Ann (111) on 2026-11-01 (open window) and the toll
#                EXITED 2026-12-18 inside it -> no flag.
#   TOLL_FLAG  — driver "222" (Bob) on the same truck; the log shows
#                None -> Bob (222) on 2026-12-16 12:00, but the toll EXITED
#                2026-12-16 10:00 — before his window -> outside_assignment.
#   TOLL_OUT   — same as TOLL_FLAG but POSTED before the cycle: dates do
#                not matter -> included by scoping and flagged.
_POSTING = datetime(2026, 12, 18, 8, 30, tzinfo=timezone.utc)  # Friday, in cycle
POSTING = _POSTING.strftime("%Y-%m-%d %H:%M:%S UTC")
PAY_DATE = "2026-12-24"
CYCLE_START, CYCLE_END = "2026-12-15", "2026-12-21"
_OUTSIDE = datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc)  # before the cycle
OUTSIDE_POSTING = _OUTSIDE.strftime("%Y-%m-%d %H:%M:%S UTC")

TOLL = {"id": "t1", "driverId": "111", "truckId": "12211", "postingDt": POSTING,
        "exitDt": "2026-12-18 07:00:00 UTC", "amount": 47.84, "plaza": "Plaza-E",
        "licensePlate": "ABC123", "isPending": True}
TOLL_FLAG = {"id": "t2", "driverId": "222", "truckId": "12211",
             "postingDt": POSTING, "exitDt": "2026-12-16 10:00:00 UTC",
             "amount": 12.00, "plaza": "Plaza-W", "licensePlate": "DEF456",
             "isPending": True}
TOLL_OUT = {"id": "t9", "driverId": "222", "truckId": "12211",
            "postingDt": OUTSIDE_POSTING, "exitDt": "2026-12-16 10:00:00 UTC",
            "amount": 12.00, "plaza": "Plaza-X", "licensePlate": "XYZ999",
            "isPending": True}
ASG = {"id": "12211", "unitId": "SET-C201", "truckProfileId": "3283",
       "driverAId": "111", "driverAFullName": "Ann",
       "driverAContractStart": "2026-11-01",
       "driverBId": "", "driverBFullName": ""}

# Assignment change-log (module=assignments) for truck 12211 / SET-C201:
# Ann on since 2026-11-01 (open window); Bob on since 2026-12-16 12:00.
LOGS = [
    {"id": 1, "createdDt": "2026-11-01T00:00:00Z",
     "diff": {"driverA": {"prev": "None", "new": "Ann (111)"}}},
    {"id": 2, "createdDt": "2026-12-16T12:00:00Z",
     "diff": {"driverA": {"prev": "None", "new": "Bob (222)"}}},
]

# Pay-run driver rows (the UI's driver table): per-driver toll totals (the
# report's headline) and the cycle they run under.
PAYROLL = [
    {"driverId": "111", "driverName": "Ann", "status": ":active",
     "tolls": 47.84, "payStartDate": CYCLE_START, "payEndDate": CYCLE_END},
    {"driverId": "222", "driverName": "Bob", "status": ":active",
     "tolls": 12.00, "payStartDate": CYCLE_START, "payEndDate": CYCLE_END},
]


class FakeSpotter:
    """Stands in for SpotterClient: company list + switch (records every
    visit) + per-company payroll_calc() + get() for assignments + contracts."""

    def __init__(self, tolls_rows=(), asg_rows=(), calc_exc=None,
                 asg_exc=None, companies=None, contracts=(),
                 original=(22, "Chaura"), tolls_by_company=None,
                 calc_exc_for=None, payroll_rows=None,
                 payroll_by_company=None, change_logs=None,
                 change_logs_exc=None):
        self.tolls_rows = list(tolls_rows)
        self.asg_rows = list(asg_rows)
        self.calc_exc = calc_exc
        self.asg_exc = asg_exc
        self.company_list = list(companies) if companies else [
            {"id": 22, "name": "Chaura"}]
        self.original = original
        self.current_id = original[0]
        self.switches = []
        self.contracts = list(contracts)
        self.tolls_by_company = tolls_by_company
        self.calc_exc_for = calc_exc_for
        self.calc_calls = []
        self.payroll_rows = (PAYROLL if payroll_rows is None
                            else list(payroll_rows))
        self.payroll_by_company = payroll_by_company
        # Assignment change-log seam: None -> the default LOGS fixture;
        # a list -> those rows; change_logs_exc -> raise (truck logs unreadable).
        self.change_logs = change_logs
        self.change_logs_exc = change_logs_exc
        self.log_calls = []

    async def user(self):
        return {"currentCompany": {"id": self.original[0],
                                   "name": self.original[1]},
                "companies": self.company_list}

    async def companies(self):
        return self.company_list

    async def switch_company(self, company):
        key = str(company)
        cid = int(key) if key.isdigit() else next(
            (c["id"] for c in self.company_list
             if str(c.get("name", "")).lower() == key.lower()), None)
        self.switches.append(cid)
        self.current_id = cid
        return {"ok": True}

    async def payroll_contracts(self):
        return self.contracts

    async def payroll_calc(self, pay_date=""):
        self.calc_calls.append(pay_date)
        if self.calc_exc:
            raise self.calc_exc
        if self.calc_exc_for is not None and self.current_id == self.calc_exc_for:
            raise SpotterError(
                f"calculator unavailable for company {self.current_id}")
        rows = self.tolls_rows
        if self.tolls_by_company is not None:
            rows = self.tolls_by_company.get(self.current_id, [])
        total = sum(float(r.get("amount") or 0) for r in rows)
        payroll = self.payroll_rows
        if self.payroll_by_company is not None:
            payroll = self.payroll_by_company.get(self.current_id, [])
        return {"pay_date": PAY_DATE, "count": len(rows),
                "total_amount": round(total, 2), "tolls": rows,
                "payroll": payroll}

    async def get(self, path, params=None):
        if self.asg_exc:
            raise self.asg_exc
        return self.asg_rows

    async def assignment_change_logs(self, unit, since="", max_pages=15):
        self.log_calls.append(unit)
        if self.change_logs_exc:
            raise self.change_logs_exc
        if self.change_logs is None:
            return list(LOGS)
        return list(self.change_logs)


def _chat(result=None, exc=None, calls=None):
    async def fake(cfg, history, user_content, user_name,
                   max_rounds=16, out=None, on_step=None):
        if calls is not None:
            calls.append(str(user_content))
        if on_step:
            await on_step({"type": "thinking", "text": "weighing the tolls"})
        if exc:
            raise exc
        return result or {"final": "This run's toll picture looks clean.",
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
    assert t["summary"]["cycle_start"] == CYCLE_START
    assert t["summary"]["cycle_end"] == CYCLE_END
    assert t["summary"]["tolls"] == 2
    assert t["summary"]["total_amount"] == 59.84
    assert t["summary"]["driver_toll_total"] == 59.84
    assert t["summary"]["drivers"] == {"checked": 2, "clean": 0,
                                       "flagged": 1}
    assert t["summary"]["flags"] == 1
    assert t["summary"]["by_rule"]["outside_assignment"] == 1
    assert t["summary"]["flag_amount"] == 12.00
    assert t["report"]["cycle"] == {"start": CYCLE_START, "end": CYCLE_END}
    assert t["report"]["ai"]  # AI final text recorded
    assert t["report"]["not_owed"] == {"count": 1, "amount": 12.00}
    assert t["error"] == ""

    flags = db.task_flags(tid)
    assert len(flags) == 1
    assert flags[0]["rule"] == "outside_assignment"
    assert "SET-C201" in flags[0]["detail"]   # the unit is the proof
    assert flags[0]["company"] == "Chaura"   # single-company tag
    # the truck's assignment change-log fetched exactly once
    assert fake.log_calls == ["SET-C201"]

    alerts = _alerts()
    assert len(alerts) == 1
    assert alerts[0]["kind"] == "toll-check"
    assert alerts[0]["task_id"] == tid   # report window can ack THIS alert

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


def test_run_check_scopes_to_charged_drivers_regardless_of_date(wired, monkeypatch):
    """Every pending row of a charged driver is inspected regardless of
    posting date — the Tolls tab list equals the payroll total to the penny.
    Rows of drivers the run does not charge and orphan rows stay out."""
    payroll = [
        {"driverId": "111", "driverName": "Ann", "status": ":active",
         "tolls": 47.84, "payStartDate": CYCLE_START,
         "payEndDate": CYCLE_END},
        {"driverId": "222", "driverName": "Bob", "status": ":active",
         "tolls": 24.00, "payStartDate": CYCLE_START,
         "payEndDate": CYCLE_END},
    ]
    t_other = {"id": "t8", "driverId": "999", "truckId": "12211",
               "postingDt": POSTING, "exitDt": "2026-12-18 07:00:00 UTC",
               "amount": 50.00, "plaza": "Plaza-Q", "licensePlate": "NOPE",
               "isPending": True}
    t_orphan = {"id": "t7", "driverId": "", "truckId": "12211",
                "postingDt": POSTING, "exitDt": "2026-12-18 07:00:00 UTC",
                "amount": 30.00, "plaza": "Plaza-R", "licensePlate": "ORPH",
                "isPending": True}
    fake = FakeSpotter(
        tolls_rows=[TOLL, TOLL_FLAG, TOLL_OUT, t_other, t_orphan],
        asg_rows=[ASG], payroll_rows=payroll)
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(result={"final": "clean"}))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"
    # the out-of-cycle row (t9) is in: 3 rows, $71.84 == the payroll total,
    # two flags (t2 and t9 exited before Bob's window); driver 999 and the
    # orphan row stay out
    assert t["summary"]["tolls"] == 3
    assert t["summary"]["total_amount"] == 71.84
    assert t["summary"]["driver_toll_total"] == 71.84
    assert t["summary"]["total_amount"] == t["summary"]["driver_toll_total"]
    assert t["summary"]["flags"] == 2
    assert t["report"]["cycle"] == {"start": CYCLE_START, "end": CYCLE_END}
    ids = [f["toll_id"] for f in db.task_flags(tid)]
    assert ids == ["t2", "t9"]


def test_run_check_unchecked_when_no_assignment_log(wired, monkeypatch):
    """A driver with tolls whose truck has NO assignment change-log is
    UNCHECKED: reported as a count, never flagged, never guessed (no
    contract-start fallback)."""
    fake = FakeSpotter(tolls_rows=[TOLL], asg_rows=[ASG], change_logs=[])
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(result={"final": "clean"}))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"
    assert t["summary"]["flags"] == 0
    assert t["summary"]["unchecked"] == 1
    assert t["summary"]["drivers"]["flagged"] == 0
    ud = t["report"]["unchecked_drivers"]
    assert len(ud) == 1 and ud[0]["name"] == "Ann"
    assert db.task_flags(tid) == []


def test_run_check_change_log_failure_keeps_rows_unchecked(wired, monkeypatch):
    """A truck whose change logs cannot be read: the company still completes;
    its tolls stay unchecked (no windows) instead of failing the task."""
    fake = FakeSpotter(tolls_rows=[TOLL], asg_rows=[ASG],
                       change_logs_exc=SpotterError("logs unavailable"))
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(result={"final": "clean"}))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"
    assert t["summary"]["flags"] == 0
    assert t["summary"]["unchecked"] == 1


def test_cycle_bounds_from_payroll_rows():
    """The cycle comes from the payroll rows' payStartDate/payEndDate: the
    most common pair wins (terminated drivers end mid-cycle)."""
    rows = ([{"payStartDate": "2026-12-15", "payEndDate": "2026-12-21"}] * 3
            + [{"payStartDate": "2026-12-08", "payEndDate": "2026-12-14"}])
    s, e = toll_check._cycle_bounds(rows, "2026-12-24")
    assert (s.isoformat(), e.isoformat()) == ("2026-12-15", "2026-12-21")


def test_cycle_bounds_fallback_from_pay_date():
    """No dated payroll rows: the cycle is derived from the pay date —
    the Tuesday..Monday week ending the Monday on or before it."""
    s, e = toll_check._cycle_bounds([], "2026-12-24")
    assert (s.isoformat(), e.isoformat()) == ("2026-12-15", "2026-12-21")
    s, e = toll_check._cycle_bounds([], "")
    assert (e - s).days == 6 and s.weekday() == 1 and e.weekday() == 0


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


# A third company's in-cycle toll: driver "333" charged to the same truck.
# No assignment record exists for 333 (and no exit date) -> UNCHECKED, never
# flagged: the report counts it instead of guessing.
TOLL_C3 = {"id": "t3", "driverId": "333", "truckId": "12211",
           "postingDt": POSTING, "exitDt": "", "amount": 20.00,
           "plaza": "Plaza-N", "licensePlate": "GHI789", "isPending": True}


def test_run_check_covers_all_companies_and_restores(wired, monkeypatch):
    """Every company (MC) on the account is checked in turn — the calculator
    follows the switched session context, companyId params are ignored — and
    the ORIGINAL company is restored at the end even though the last visit
    was a different one. Driver stats aggregate per company; flags carry
    their company tag."""
    fake = FakeSpotter(
        asg_rows=[ASG],
        companies=[{"id": 22, "name": "Chaura"}, {"id": 3, "name": "EB Infinity"}],
        original=(3, "EB Infinity"),            # session parked on EB Infinity
        contracts=[{"driverId": "222", "driverName": "Bob"}],
        tolls_by_company={22: [TOLL, TOLL_FLAG], 3: [TOLL_C3]},
        payroll_by_company={
            22: PAYROLL + [{"driverId": "444", "driverName": "Cara",
                           "status": ":active", "tolls": 0.0,
                           "payStartDate": CYCLE_START,
                           "payEndDate": CYCLE_END}],
            3: [{"driverId": "333", "driverName": "", "status": ":active",
                "tolls": 20.00, "payStartDate": CYCLE_START,
                "payEndDate": CYCLE_END}],
        },
    )
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(result={"final": "clean"}))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"
    s = t["summary"]
    # both companies visited in order, then the original restored
    assert fake.switches == [22, 3, 3]
    assert fake.current_id == 3
    # grand totals across companies: 2 + 1 tolls; only t2 flags (t3 is
    # unchecked — no assignment record for 333)
    assert s["tolls"] == 3
    assert s["total_amount"] == 79.84
    assert s["driver_toll_total"] == 79.84
    assert s["flags"] == 1
    assert s["flag_amount"] == 12.00
    assert s["unchecked"] == 1
    assert [c["name"] for c in s["companies"]] == ["Chaura", "EB Infinity"]
    # driver picture from the pay runs: Chaura Ann+Bob tolls, Cara clean;
    # EB Infinity 333 tolls; only 222 carries a flag
    assert s["drivers"] == {"checked": 3, "clean": 1, "flagged": 1}
    fd = {d["name"]: d for d in t["report"]["flagged_drivers"]}
    assert fd["Bob"]["company"] == "Chaura"          # pay-run name resolved
    assert fd["Bob"]["flags"] == 1
    assert "driver #333" not in fd                   # unchecked, not flagged
    ud = {d["name"]: d for d in t["report"]["unchecked_drivers"]}
    assert ud["driver #333"]["company"] == "EB Infinity"
    assert ud["driver #333"]["tolls"] == 1
    assert t["report"]["clean_drivers"] == ["Cara"]  # zero-toll driver on the run
    cb = {c["name"]: c for c in s["companies"]}
    assert cb["Chaura"]["payroll"]["toll_total"] == 59.84
    assert cb["EB Infinity"]["payroll"]["toll_total"] == 20.00
    assert cb["Chaura"]["unchecked"] == 0
    assert cb["EB Infinity"]["unchecked"] == 1
    # flags tagged with the company that produced them
    by_company = {}
    for f in db.task_flags(tid):
        by_company.setdefault(f["company"], []).append(f["toll_id"])
    assert by_company == {"Chaura": ["t2"]}
    # the alert body carries the driver picture and the unchecked count
    alerts = _alerts()
    assert "paying for tolls they did not drive" in alerts[0]["body"]
    assert "1 toll unchecked" in alerts[0]["body"]


def test_run_check_company_failure_does_not_sink_others(wired, monkeypatch):
    """One company's calculator failing is recorded on its block; the other
    companies are still checked and the task completes. The original company
    is restored anyway."""
    fake = FakeSpotter(
        asg_rows=[ASG],
        companies=[{"id": 22, "name": "Chaura"}, {"id": 3, "name": "EB Infinity"}],
        original=(22, "Chaura"),
        calc_exc_for=3,
        tolls_by_company={22: [TOLL], 3: [TOLL_FLAG]},
    )
    monkeypatch.setattr(tms, "SpotterClient", lambda: fake)
    monkeypatch.setattr("app.knowledge_agent.run_chat",
                        _chat(result={"final": "clean"}))

    tid = db.create_task("toll_check", 0)
    asyncio.run(toll_check.run_check(tid))

    t = db.get_task(tid)
    assert t["status"] == "done"
    assert t["summary"]["tolls"] == 1              # only Chaura answered
    blocks = {b["name"]: b for b in t["report"]["companies"]}
    assert blocks["Chaura"]["error"] == ""
    assert "unavailable" in blocks["EB Infinity"]["error"]
    assert len(t["report"]["company_errors"]) == 1
    assert fake.current_id == 22                   # original restored anyway