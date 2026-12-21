"""Check Tolls — calculator-based toll reconciliation (pure logic here).

The task reads the Spotter PAYROLL -> CALCULATOR tab (the view the dispatcher
already uses every week: `api/payroll-calc/` for the current pay date — the
coming Thursday the tab selects by default — no range filtering), then asks
one question of the data: **which toll amounts are NOT owed by the current
drivers** — charges left over from previous drivers.

The report covers the CURRENT PAY WEEK only: the Monday-start week that
contains the pay date. The calculator payload can span several ISO weeks
(pending tolls from earlier weeks ride along), but tolls dated outside the
pay week are excluded from counts, flags and the AI analysis — the report is
strictly about this week's charges.

`flag_tolls` applies three rules over the calculator's toll rows against the
current equipment assignments and returns flag dicts (one per rule hit):

  driver_mismatch — the toll's driverId is set and its truckId resolves to a
                    current assignment that does NOT include that driver
                    (the charge sits with someone off the unit today).
  pre_assignment  — the toll's driverId IS on the truck's current assignment,
                    but the toll date precedes that driver's contract start
                    on that unit (an earlier driver caused it).
  unattributed    — the toll has neither driverId nor truckId and is older
                    than GRACE_DAYS (Spotter matches fresh tolls to trips
                    asynchronously and strays linger for weeks; only rows
                    stuck past the grace count).

Pending tolls are NOT skipped: they are exactly the charges the coming
payroll run will pay out. There is no user-chosen window — the week is
derived from the pay date itself (see `_week_bounds` and the scoping step
in `run_check`).

Row shapes are the LIVE Spotter API shapes (verified by probe): calculator
toll rows carry numeric amounts, driverId/truckId possibly null, dates as
ISO-Z; assignment rows use string values with "None" for unset. Everything
is defensive — unknown/missing fields never crash the check, they just make
a rule un-verifiable (and therefore silent).

The task runner (`start_check` / `run_check`) orchestrates the background
task: calculator fetch -> deterministic flags -> read-only AI analysis ->
task row + alert + feed events. Steps ride the review-step channel tagged
with the task id, so any open task popup shows the AI's thinking live.
"""
import asyncio
from datetime import datetime, timedelta, timezone

from .. import db
from ..activity import feed
from ..integrations import tms as spotter

TASK_KIND = "toll_check"

# Fresh tolls need this long before "unattributed" counts: Spotter matches
# them to trips asynchronously and stray rows linger for weeks before the
# attribution lands. (With the report scoped to the 7-day pay week, such
# stuck strays are always older than the week and fall outside it — the rule
# stays in `flag_tolls` for its own tests and for any future wider scope.)
GRACE_DAYS = 30

# Strong references to in-flight background tasks: asyncio.create_task()
# results are garbage-collected without a reference, which would silently
# kill a running check.
_running: set = set()


class TaskRunningError(Exception):
    """A toll-check task is already running (single-instance guard)."""

    def __init__(self, task_id: str):
        super().__init__(f"a toll check is already running ({task_id})")
        self.task_id = task_id


def parse_spotter_dt(value):
    """Parse any Spotter date string to an aware UTC datetime, else None.

    Handles the three live formats: "2026-10-05 19:24:32 UTC", ISO with Z
    ("2026-10-12T14:10:38.287696Z") and date-only ("2026-04-14"). Empty,
    "None" and garbage all return None — callers treat None as 'unknown'.
    """
    s = str(value or "").strip()
    if not s or s == "None":
        return None
    if s.endswith(" UTC"):
        s = s[:-4].strip()
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _amount(toll: dict) -> float:
    try:
        return round(float(toll.get("amount") or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _toll_date(toll: dict):
    """The toll's effective date: posting, then exit, then created."""
    for key in ("postingDt", "exitDt", "createdDt"):
        dt = parse_spotter_dt(toll.get(key))
        if dt is not None:
            return dt
    return None


def _toll_id(toll: dict, index: int) -> str:
    """Stable toll id for flag rows; id-less rows get a synthetic unique id
    so the (task, toll_id, rule) dedupe never collapses distinct rows."""
    tid = str(toll.get("id") or "").strip()
    return tid or f"row-{index}"


def _driver_names_on(asg: dict) -> str:
    names = []
    for slot in ("driverAFullName", "driverBFullName"):
        n = str(asg.get(slot) or "").strip()
        if n and n != "None":
            names.append(n)
    return ", ".join(names) or "no driver"


def flag_tolls(tolls, assignments, now=None, grace_days=GRACE_DAYS) -> list:
    """What the CURRENT drivers do not owe; return flag dicts (pure, no IO).

    `now` is epoch seconds or an aware datetime (None = now). A toll carries
    at most one flag: mismatch (driver off the unit) XOR pre-start (driver on
    the unit but toll predates their contract). Rows with neither driver nor
    truck flag only after the grace period. Unknown fields keep rules silent.
    """
    if now is None:
        now_dt = datetime.now(timezone.utc)
    elif isinstance(now, (int, float)):
        now_dt = datetime.fromtimestamp(float(now), timezone.utc)
    else:
        now_dt = now
    grace_cutoff = now_dt - timedelta(days=int(grace_days))

    # Index assignments: unit identity keys -> row (first wins; duplicates
    # for the same unit must not double-flag).
    by_unit: dict = {}
    for a in assignments or []:
        if not isinstance(a, dict):
            continue
        for key in (a.get("unitId"), a.get("id"), a.get("truckProfileId"),
                    a.get("prologTruckId")):
            k = str(key or "").strip()
            if k and k != "None":
                by_unit.setdefault(k, a)

    flags: list = []
    for i, t in enumerate(tolls or []):
        if not isinstance(t, dict):
            continue
        driver_id = str(t.get("driverId") or "").strip()
        truck_id = str(t.get("truckId") or "").strip()
        dt = _toll_date(t)
        base = {
            "toll_id": _toll_id(t, i),
            "driver_name": str(t.get("driverName") or "").strip(),
            "driver_id": driver_id,
            "license_plate": str(t.get("licensePlate") or "").strip(),
            "plaza": str(t.get("plaza") or "").strip(),
            "amount": _amount(t),
            "posting_dt": str(t.get("postingDt") or "").strip(),
        }

        # Orphan toll: no driver AND no truck. Fresh ones are still being
        # matched by Spotter — only stuck rows (older than the grace) count.
        if not driver_id and not truck_id:
            if dt is None or dt >= grace_cutoff:
                continue
            plaza = base["plaza"] or "unknown plaza"
            flags.append({**base, "rule": "unattributed",
                          "detail": f"Toll at {plaza} (${base['amount']:.2f}) "
                                    f"has no driver or truck attribution."})
            continue

        asg = by_unit.get(truck_id) if truck_id else None
        if asg is None:
            continue    # no current assignment for this unit -> unverifiable

        on_truck = {str(asg.get("driverAId") or "").strip(),
                    str(asg.get("driverBId") or "").strip()}
        on_truck.discard("")

        if driver_id and driver_id not in on_truck:
            unit = str(asg.get("unitId") or truck_id)
            flags.append({**base, "rule": "driver_mismatch",
                          "detail": f"Charged to driver {driver_id} but unit "
                                    f"{unit} is currently on "
                                    f"{_driver_names_on(asg)}."})
            continue

        if driver_id in on_truck:
            slot = None
            if str(asg.get("driverAId") or "").strip() == driver_id:
                slot = "driverA"
            elif str(asg.get("driverBId") or "").strip() == driver_id:
                slot = "driverB"
            if slot is None:
                continue
            cstart = parse_spotter_dt(asg.get(f"{slot}ContractStart"))
            if cstart is not None and dt is not None and dt < cstart:
                unit = str(asg.get("unitId") or truck_id)
                name = str(asg.get(f"{slot}FullName") or "").strip()
                who = name if name and name != "None" else driver_id
                flags.append({**base, "rule": "pre_assignment",
                              "detail": f"Toll dated {dt:%Y-%m-%d} precedes "
                                        f"{who}'s contract start "
                                        f"{cstart:%Y-%m-%d} on unit {unit}."})

    return flags


# ------------------------------------------------------------- report shape

def _week_bounds(dt):
    """The Monday-start week containing dt: (monday, next_monday) dates.
    The pay week — the scope of the whole report."""
    d = dt.date()
    monday = d - timedelta(days=d.weekday())
    return monday, monday + timedelta(days=7)


def _in_week(toll, week_start, week_end) -> bool:
    """True when the toll's date falls inside [week_start, week_end).
    Toll rows with no parseable date cannot be placed in a week: excluded."""
    dt = _toll_date(toll)
    return dt is not None and week_start <= dt.date() < week_end


def _coverage(tolls) -> dict:
    """Earliest/latest toll dates in the payload ("" when nothing parses)."""
    dates = [dt for t in (tolls or []) if isinstance(t, dict)
             for dt in [_toll_date(t)] if dt is not None]
    if not dates:
        return {"start": "", "end": ""}
    return {"start": min(dates).date().isoformat(),
            "end": max(dates).date().isoformat()}


# ------------------------------------------------------------- task runner

async def _step(task_id: str, step: dict) -> None:
    """Broadcast one agent step on the review-step channel, tagged with the
    task id — the same mechanism the Ask-AI modal uses, so any open task
    popup renders the steps live (transient: nothing persisted)."""
    await feed.publish_transient(
        "review-step", "", {"review_id": task_id, "step": step})


async def start_check() -> str:
    """Kick off one toll check in the background; returns the task id.

    The check reads the Payroll -> Calculator tab for its current pay date
    (the coming Thursday) — no window to choose. Single instance: raises
    TaskRunningError when a `toll_check` task is still running. The
    background coroutine is kept referenced in `_running` so it cannot be
    garbage-collected mid-flight.
    """
    running = db.running_task(TASK_KIND)
    if running:
        raise TaskRunningError(running["id"])
    tid = db.create_task(TASK_KIND, 0)   # 0 = calculator default (no window)
    task = asyncio.create_task(run_check(tid))
    _running.add(task)
    task.add_done_callback(_running.discard)
    return tid


def _ai_prompt(summary: dict, flags: list) -> str:
    """The analysis ask: not-owed counts + up to 20 flag details, one ask."""
    lines = [f"Toll check — payroll calculator, week of "
             f"{summary.get('week_start', '?')} to "
             f"{summary.get('week_end', '?')} (pay date "
             f"{summary.get('pay_date', '?')}): {summary.get('tolls', 0)} "
             f"tolls (${summary.get('total_amount', 0):.2f} total); "
             f"{summary.get('flags', 0)} not owed by the current drivers "
             f"(${summary.get('flag_amount', 0):.2f})."]
    for rule, n in (summary.get("by_rule") or {}).items():
        lines.append(f"- {rule}: {n}")
    for f in (flags or [])[:20]:
        lines.append(f"* {f.get('rule', '?')}: {f.get('detail', '')}")
    if len(flags) > 20:
        lines.append(f"... and {len(flags) - 20} more.")
    lines.append("Summarise what these charges mean for the upcoming payroll "
                 "run and suggest what to verify first. Keep it under 200 words.")
    return "\n".join(lines)


async def run_check(task_id: str) -> None:
    """Run one toll check end to end. NEVER raises: every outcome is
    recorded on the task row (done/failed) and announced on the feed, so a
    failure surfaces in the UI instead of dying silently in a coroutine."""
    status, error = "done", ""
    summary: dict = {}
    report: dict = {}
    # Steps are transient on the wire, but the report keeps them so a finished
    # task can still show the AI's steps when reopened later.
    recorded: list = []

    async def emit(step: dict) -> None:
        recorded.append(step)
        await _step(task_id, step)

    try:
        await emit({"type": "start",
                    "text": "Reading the payroll calculator..."})
        client = spotter.SpotterClient()
        await emit({"type": "tool", "tool": "Spotter calculator",
                    "text": "current pay date"})
        data = await client.payroll_calc()
        tolls = data.get("tolls") or []
        pay_date = str(data.get("pay_date") or "")
        # CURRENT PAY WEEK scope: the Monday-start week containing the pay
        # date (fallback: the week containing now). The calculator payload
        # can span several weeks — pending tolls from earlier weeks ride
        # along — but the report is strictly about this week's charges, so
        # anything dated outside the week is excluded from counts, flags and
        # the AI analysis. Rows with no parseable date cannot be placed.
        scope_dt = parse_spotter_dt(pay_date) or datetime.now(timezone.utc)
        week_start, week_end = _week_bounds(scope_dt)   # week_end exclusive
        scoped = [t for t in tolls
                  if isinstance(t, dict) and _in_week(t, week_start, week_end)]
        total_amount = round(sum(_amount(t) for t in scoped), 2)
        week_start_iso = week_start.isoformat()
        week_end_iso = (week_end - timedelta(days=1)).isoformat()
        await emit({"type": "result", "tool": "Spotter calculator",
                    "ok": True,
                    "text": f"pay date {pay_date}: {len(scoped)} tolls this "
                            f"week, ${total_amount:.2f}"})

        # Full assignment list: the endpoint answers a plain list; the
        # assignments() helper caps at 100 rows and the fleet is bigger.
        await emit({"type": "tool", "tool": "equipment assignments",
                    "text": "full list"})
        rows = await client.get("api/v0.0.3/equipment-assignment/")
        asgs = rows if isinstance(rows, list) else (rows.get("results") or [])
        asgs = [r for r in asgs if isinstance(r, dict)]
        await emit({"type": "result", "tool": "equipment assignments",
                    "ok": True, "text": f"{len(asgs)} assignments loaded"})

        flags = flag_tolls(scoped, asgs)
        n = db.add_flags(task_id, flags)
        by_rule: dict = {}
        flagged_ids: set = set()
        flag_amount = 0.0
        for f in flags:
            by_rule[f["rule"]] = by_rule.get(f["rule"], 0) + 1
            if f["toll_id"] not in flagged_ids:
                flagged_ids.add(f["toll_id"])
                flag_amount += f["amount"]
        flag_amount = round(flag_amount, 2)
        summary = {"pay_date": pay_date,
                   "week_start": week_start_iso, "week_end": week_end_iso,
                   "tolls": len(scoped), "total_amount": total_amount,
                   "flags": n, "flag_amount": flag_amount, "by_rule": by_rule}
        report["pay_date"] = pay_date
        report["week"] = {"start": week_start_iso, "end": week_end_iso}
        report["coverage"] = _coverage(scoped)
        report["not_owed"] = {"count": n, "amount": flag_amount}

        # AI analysis (read-only chat). A decision model cannot free-text
        # chat (codebase convention: kind == 'decision' everywhere), so that
        # case is recorded and skipped. A provider failure is recorded, not
        # fatal: the deterministic flags above are the report's backbone.
        from .. import knowledge_agent
        from ..pipeline import pipeline
        cfg = pipeline.provider_cfg()
        if cfg.get("kind") == "decision":
            report["ai"] = ("no chat provider configured — the active "
                            "provider is a decision model")
        else:
            async def on_step(step):
                await emit(step)
            try:
                out = await knowledge_agent.run_chat(
                    cfg, [], _ai_prompt(summary, flags), "Driver Assistant",
                    on_step=on_step)
                report["ai"] = out.get("final") or ""
                await emit({"type": "final",
                            "text": report["ai"][:600]})
            except Exception as e:      # AIError and anything else
                report["ai_error"] = str(e)
                await emit({"type": "result", "tool": "AI analysis",
                             "ok": False,
                             "text": f"unavailable: {e}"})
    except Exception as e:
        status, error = "failed", str(e)
        try:
            await emit({"type": "error", "text": error})
        except Exception:
            pass

    report["steps"] = recorded
    db.finish_task(task_id, status, summary, report, error)

    # Announce: one persisted alert row + one feed event. The event's
    # task_id is the popup hook (ev.kind==='alert' -> refresh + open task).
    if status == "done":
        n = summary.get("flags", 0)
        if n:
            title = (f"Check Tolls: {n} toll{'s' if n != 1 else ''} not owed "
                     f"by current drivers (${summary.get('flag_amount', 0):.2f})")
        else:
            title = (f"Check Tolls: clean — pay date "
                     f"{summary.get('pay_date', '?')}")
        body = (f"{summary.get('tolls', 0)} tolls "
                f"(${summary.get('total_amount', 0):.2f}) this week "
                f"({summary.get('week_start', '?')} to "
                f"{summary.get('week_end', '?')}, pay date "
                f"{summary.get('pay_date', '?')})")
        if summary.get("by_rule"):
            body += ("; " + ", ".join(f"{k}: {v}"
                                      for k, v in summary["by_rule"].items()))
        body += "."
    else:
        title, body = "Check Tolls failed", error or "unknown error"
    try:
        db.create_alert("toll-check", title, body)
    except Exception:
        pass
    try:
        await feed.publish("alert", body,
                           {"task_id": task_id, "sound": False})
    except Exception:
        pass