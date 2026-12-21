"""Check Tolls — deterministic toll/assignment matching (pure logic here).

The task runner (below) fetches Spotter tolls + equipment assignments and
hands the raw rows to `flag_tolls`, which applies three rules over the
window and returns flag dicts (one per rule hit, deduped per toll+rule):

  unattributed    — toll has no driverId AND no driverName (pending tolls
                    are skipped: they are waiting for attribution by design).
  driver_mismatch — the toll's truckId resolves to an assignment whose
                    driverA/driverB do not include the toll's driverId.
  pre_assignment  — the toll date precedes the driver's contract start on
                    one of their assignments (toll posted before they were
                    assigned).

Row shapes are the LIVE Spotter API shapes (verified by probe): string
values with "None" for unset, dates as "YYYY-MM-DD HH:MM:SS UTC" / ISO-Z /
date-only. Everything is defensive — unknown/missing fields never crash the
check, they just make a rule un-verifiable (and therefore silent).

The task runner (`start_check` / `run_check`) orchestrates the background
task: Spotter fetch -> deterministic flags -> read-only AI analysis ->
task row + alert + feed events. Steps ride the review-step channel tagged
with the task id, so any open task popup shows the AI's thinking live.
"""
import asyncio
from datetime import date, datetime, timedelta, timezone

from .. import db
from ..activity import feed
from ..integrations import tms as spotter

TASK_KIND = "toll_check"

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


def _is_pending(toll: dict) -> bool:
    """True when the toll is waiting for attribution (isPending true-ish)."""
    v = toll.get("isPending")
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("true", "1", "yes")


def _amount(toll: dict) -> float:
    try:
        return round(float(toll.get("amount") or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _toll_date(toll: dict):
    """The toll's effective date: exit, then posting, then created."""
    for key in ("exitDt", "postingDt", "createdDt"):
        dt = parse_spotter_dt(toll.get(key))
        if dt is not None:
            return dt
    return None


def _driver_names_on(asg: dict) -> str:
    names = []
    for slot in ("driverAFullName", "driverBFullName"):
        n = str(asg.get(slot) or "").strip()
        if n and n != "None":
            names.append(n)
    return ", ".join(names) or "no driver"


def flag_tolls(tolls, assignments, window_days: int = 30, now=None) -> list:
    """Apply the three rules; return a list of flag dicts (pure, no IO).

    `now` is epoch seconds or an aware datetime (None = now). Tolls without
    a parseable date or outside the window are skipped; pending tolls are
    skipped. A toll may carry at most one flag per rule.
    """
    if now is None:
        now_dt = datetime.now(timezone.utc)
    elif isinstance(now, (int, float)):
        now_dt = datetime.fromtimestamp(float(now), timezone.utc)
    else:
        now_dt = now
    cutoff = now_dt - timedelta(days=int(window_days))

    # Index assignments: unit identity keys -> row; driver id -> rows.
    by_unit: dict = {}
    by_driver: dict = {}
    for a in assignments or []:
        if not isinstance(a, dict):
            continue
        for key in (a.get("unitId"), a.get("id"), a.get("truckProfileId"),
                    a.get("prologTruckId")):
            k = str(key or "").strip()
            if k and k != "None":
                by_unit.setdefault(k, a)
        for dkey in ("driverAId", "driverBId"):
            did = str(a.get(dkey) or "").strip()
            if did and did != "None":
                by_driver.setdefault(did, []).append(a)

    flags: list = []
    for t in tolls or []:
        if not isinstance(t, dict) or _is_pending(t):
            continue
        dt = _toll_date(t)
        if dt is None or dt < cutoff:
            continue
        driver_id = str(t.get("driverId") or "").strip()
        driver_name = str(t.get("driverName") or "").strip()
        truck_id = str(t.get("truckId") or "").strip()
        base = {
            "toll_id": str(t.get("id") or "").strip(),
            "driver_name": driver_name,
            "driver_id": driver_id,
            "license_plate": str(t.get("licensePlate") or "").strip(),
            "plaza": str(t.get("plaza") or "").strip(),
            "amount": _amount(t),
            "posting_dt": str(t.get("postingDt") or "").strip(),
        }

        if not driver_id and not driver_name:
            plaza = base["plaza"] or "unknown plaza"
            flags.append({**base, "rule": "unattributed",
                          "detail": f"Toll at {plaza} (${base['amount']:.2f}) "
                                    f"has no driver attribution."})
            continue

        seen: set = set()

        # driver_mismatch: the truck's assignment does not include this driver.
        asg = by_unit.get(truck_id) if truck_id else None
        if asg is not None and driver_id:
            on_truck = {str(asg.get("driverAId") or "").strip(),
                        str(asg.get("driverBId") or "").strip()}
            on_truck.discard("")
            if driver_id not in on_truck:
                unit = str(asg.get("unitId") or truck_id)
                flags.append({**base, "rule": "driver_mismatch",
                              "detail": f"Toll charged to {driver_name or driver_id} "
                                        f"but unit {unit} is on {_driver_names_on(asg)}."})
                seen.add("driver_mismatch")

        # pre_assignment: toll date precedes the driver's contract start on
        # one of their own assignments (checked once per toll).
        for a in by_driver.get(driver_id, []):
            if "pre_assignment" in seen:
                break
            slot = None
            if str(a.get("driverAId") or "").strip() == driver_id:
                slot = "driverA"
            elif str(a.get("driverBId") or "").strip() == driver_id:
                slot = "driverB"
            if slot is None:
                continue
            cstart = parse_spotter_dt(a.get(f"{slot}ContractStart"))
            if cstart is not None and dt < cstart:
                unit = str(a.get("unitId") or "")
                flags.append({**base, "rule": "pre_assignment",
                              "detail": f"Toll date {dt:%Y-%m-%d} precedes "
                                        f"{driver_name or driver_id}'s contract "
                                        f"start {cstart:%Y-%m-%d}"
                                        + (f" on unit {unit}" if unit else "")
                                        + "."})
                seen.add("pre_assignment")

    return flags


# ------------------------------------------------------------- task runner

async def _step(task_id: str, step: dict) -> None:
    """Broadcast one agent step on the review-step channel, tagged with the
    task id — the same mechanism the Ask-AI modal uses, so any open task
    popup renders the steps live (transient: nothing persisted)."""
    await feed.publish_transient(
        "review-step", "", {"review_id": task_id, "step": step})


async def start_check(window_days: int = 30) -> str:
    """Kick off one toll check in the background; returns the task id.

    Single instance: raises TaskRunningError when a `toll_check` task is
    still running. The background coroutine is kept referenced in
    `_running` so it cannot be garbage-collected mid-flight.
    """
    running = db.running_task(TASK_KIND)
    if running:
        raise TaskRunningError(running["id"])
    tid = db.create_task(TASK_KIND, int(window_days))
    task = asyncio.create_task(run_check(tid, int(window_days)))
    _running.add(task)
    task.add_done_callback(_running.discard)
    return tid


def _ai_prompt(summary: dict, flags: list) -> str:
    """The analysis ask: flag counts + up to 20 flag details, one question."""
    lines = [f"Toll check, last {summary.get('window_days', '?')} days: "
              f"{summary.get('flags', 0)} flags among {summary.get('tolls', 0)} "
              f"tolls (${summary.get('total_amount', 0):.2f} total)."]
    for rule, n in (summary.get("by_rule") or {}).items():
        lines.append(f"- {rule}: {n}")
    for f in (flags or [])[:20]:
        lines.append(f"* {f.get('rule', '?')}: {f.get('detail', '')}")
    if len(flags) > 20:
        lines.append(f"... and {len(flags) - 20} more.")
    lines.append("Summarise what these flags mean for toll reconciliation "
                 "and suggest what to check first. Keep it under 200 words.")
    return "\n".join(lines)


async def run_check(task_id: str, window_days: int = 30) -> None:
    """Run one toll check end to end. NEVER raises: every outcome is
    recorded on the task row (done/failed) and announced on the feed, so a
    failure surfaces in the UI instead of dying silently in a coroutine."""
    status, error = "done", ""
    summary: dict = {}
    report: dict = {"window_days": int(window_days)}
    # Steps are transient on the wire, but the report keeps them so a finished
    # task can still show the AI's steps when reopened later.
    recorded: list = []

    async def emit(step: dict) -> None:
        recorded.append(step)
        await _step(task_id, step)

    try:
        await emit({"type": "start",
                    "text": f"Checking tolls, last {window_days} days..."})
        client = spotter.SpotterClient()
        end = date.today()
        start = end - timedelta(days=int(window_days))
        await emit({"type": "tool", "tool": "Spotter tolls",
                    "text": f"{start.isoformat()} -> {end.isoformat()}"})
        data = await client.tolls(start.isoformat(), end.isoformat())
        tolls = data.get("tolls") or []
        await emit({"type": "result", "tool": "Spotter tolls",
                    "ok": True,
                    "text": f"{len(tolls)} tolls, "
                            f"${float(data.get('total_amount') or 0):.2f}"})

        # Full assignment list: the endpoint answers a plain list; the
        # assignments() helper caps at 100 rows and the fleet is bigger.
        await emit({"type": "tool", "tool": "equipment assignments",
                    "text": "full list"})
        rows = await client.get("api/v0.0.3/equipment-assignment/")
        asgs = rows if isinstance(rows, list) else (rows.get("results") or [])
        asgs = [r for r in asgs if isinstance(r, dict)]
        await emit({"type": "result", "tool": "equipment assignments",
                    "ok": True, "text": f"{len(asgs)} assignments loaded"})

        flags = flag_tolls(tolls, asgs, window_days)
        n = db.add_flags(task_id, flags)
        by_rule: dict = {}
        for f in flags:
            by_rule[f["rule"]] = by_rule.get(f["rule"], 0) + 1
        summary = {"tolls": len(tolls),
                   "total_amount": round(float(data.get("total_amount") or 0), 2),
                   "flags": n, "by_rule": by_rule,
                   "window_days": int(window_days)}
        report["start"], report["end"] = start.isoformat(), end.isoformat()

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
        title = f"Check Tolls: {n} flagged toll{'s' if n != 1 else ''}"
        parts = [f"{summary.get('tolls', 0)} tolls in the last "
                 f"{window_days} days"]
        if summary.get("by_rule"):
            parts.append(", ".join(f"{k}: {v}"
                                   for k, v in summary["by_rule"].items()))
        body = "; ".join(parts) + "."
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