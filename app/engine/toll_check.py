"""Toll Ownership Check — calculator-based toll reconciliation (pure logic here).

The task reads the Spotter PAYROLL -> CALCULATOR tab (the view the dispatcher
already uses every week: `api/payroll-calc/` for the current pay date — the
coming Thursday the tab selects by default — no range filtering), then asks
one question of the data: **did the driver actually drive the truck when the
toll happened?** Tolls exited outside the driver's assignment windows are
charged to someone who did not incur them — the driver is paying for a toll
they did not drive.

The report covers the PAY CYCLE only: Tuesday -> Monday, the cycle the pay
run itself carries. The calculator payload's payroll rows state it
(`payStartDate`/`payEndDate`, e.g. 2026-12-15..2026-12-21 for pay date
2026-12-24) and the runner takes the cycle from them. Cycle membership
follows the POSTING date; the ownership rule follows the EXIT date. When no
payroll row carries dates, the cycle is derived from the pay date (the
Tuesday..Monday week ending the Monday on or before it).

Scope: only PENDING toll rows of drivers whose payroll `tolls` > 0 — the
charges the coming payroll run will pay out, matching the Calculator's
per-driver totals to the penny; posted/reconciled rows are excluded.
Per-driver toll totals come from the pay run's payroll rows — the Spotter
UI's Tolls column, attributed server-side: every driver on the run, their
$ total, who is clean (no tolls). That is what the report shows per driver,
matching the UI exactly; the raw toll rows feed the rule flags only.

EVERY company (MC) on the account is checked in turn: the calculator
endpoint follows the switched Spotter session context (companyId params are
ignored), so the runner switches company by company and restores the
original company at the end even on failure. Each company's block reports
its toll rows, flags and a driver picture — how many drivers had tolls this
run, how many are clean and how many pay for tolls they did not drive.

`flag_tolls` asks one question of each scoped toll: was the driver driving
that truck when the toll happened? A toll is flagged when its EXIT date
falls outside EVERY window in which the assignments change-log shows that
driver assigned to that truck:

  outside_assignment — the toll exited outside the driver's assignment
                      windows on that truck (the check's headline flag).
  unattributed       — the toll has neither driverId nor truckId and is
                      older than GRACE_DAYS (Spotter matches fresh tolls to
                      trips asynchronously and strays linger for weeks;
                      only rows stuck past the grace count). Unchanged.

Assignment windows come from `api/v0.0.2/change-logs/?module=assignments`
(`assignment_windows`): a diff reading None -> Name OPENS a window at
createdDt; Name -> None (or Name -> another driver) CLOSES it; a driver
still on the truck leaves the window open. No window for the charged driver
(or no exit date) -> the toll is UNCHECKED: counted in the report, never
flagged, never guessed — the contract start is NOT a fallback.

Row shapes are the LIVE Spotter API shapes (verified by probe): calculator
toll rows carry numeric amounts, driverId/truckId possibly null, dates as
ISO-Z; change-log diffs carry "Name (id)" strings with "None" for unset.
Everything is defensive — unknown/missing fields never crash the check,
they just make a rule un-verifiable (and therefore silent or unchecked).

The task runner (`start_check` / `run_check`) orchestrates the background
task: calculator fetch -> deterministic flags -> read-only AI analysis ->
task row + alert + feed events. Steps ride the review-step channel tagged
with the task id, so any open task popup shows the AI's thinking live.
"""
import asyncio
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from .. import db
from ..activity import feed
from ..integrations import tms as spotter

TASK_KIND = "toll_check"

# Fresh tolls need this long before "unattributed" counts: Spotter matches
# them to trips asynchronously and stray rows linger for weeks before the
# attribution lands. (With the report scoped to the pay cycle, such stuck
# strays are always older than the cycle and fall outside it — the rule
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
    """The toll's effective date: EXIT first (when the toll actually
    happened — the date that decides ownership), then posting, then
    created. (The old posting-first order blamed drivers for tolls posted
    after they had already left the truck.)"""
    for key in ("exitDt", "postingDt", "createdDt"):
        dt = parse_spotter_dt(toll.get(key))
        if dt is not None:
            return dt
    return None


def _posting_date(toll: dict):
    """The posting date (when the charge lands): pay-cycle membership
    follows it; falls back to the exit/created date when missing."""
    dt = parse_spotter_dt(toll.get("postingDt"))
    return dt if dt is not None else _toll_date(toll)


def _is_pending(toll: dict) -> bool:
    """True for rows the coming payroll run will pay out (isPending)."""
    v = (toll or {}).get("isPending")
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes")
    return bool(v)


def _toll_id(toll: dict, index: int) -> str:
    """Stable toll id for flag rows; id-less rows get a synthetic unique id
    so the (task, toll_id, rule) dedupe never collapses distinct rows."""
    tid = str(toll.get("id") or "").strip()
    return tid or f"row-{index}"


# ------------------------------------------------- assignment change-logs

# Diff fields that carry a driver transition on an assignment change-log.
_ASSIGNMENT_FIELDS = ("driverA", "driverB", "pendingDriver")
_DRIVER_ID_RE = re.compile(r"\((\d+)\)\s*$")


def _slot_driver(value):
    """A change-log driver value -> the driver id, else None.

    Live values look like "Anthony Hatcher (27442)" (the id the toll rows
    carry) or "None"/"" for unset. Anything without a trailing (id) cannot
    be matched against toll driverIds -> None (unverifiable, silent)."""
    s = str(value or "").strip()
    if not s or s == "None":
        return None
    m = _DRIVER_ID_RE.search(s)
    return m.group(1) if m else None


def assignment_windows(entries) -> dict:
    """driverId -> [(start, end)] windows from assignment change-log rows
    (pure, no IO; end None = still on the truck; start None = the open
    record is beyond the log horizon, end still known).

    Each entry's diff is scanned field by field: None -> Name OPENS a window
    at createdDt; Name -> None (or Name -> another driver) CLOSES the
    driver's latest open window at createdDt — and a close with no recorded
    open still records the window's end (the driver WAS on the truck until
    that instant; the start simply predates the horizon). An unchanged pair
    (prev == new) and non-driver fields carry no transition. Entries are
    processed oldest-first regardless of API order; garbage rows are
    skipped."""
    rows = [e for e in (entries or []) if isinstance(e, dict)]
    rows.sort(key=lambda e: str(e.get("createdDt") or ""))
    windows: dict = {}
    for e in rows:
        dt = parse_spotter_dt(e.get("createdDt"))
        diff = e.get("diff")
        if dt is None or not isinstance(diff, dict):
            continue
        for field in _ASSIGNMENT_FIELDS:
            v = diff.get(field)
            if not isinstance(v, dict):
                continue
            prev = _slot_driver(v.get("prev"))
            new = _slot_driver(v.get("new"))
            if prev == new:
                continue
            if prev is not None:
                # leaving the truck: close the latest open window; when no
                # open was recorded, keep the window's end anyway.
                ws = windows.get(prev) or []
                closed = False
                for i in range(len(ws) - 1, -1, -1):
                    if ws[i][1] is None:
                        ws[i] = (ws[i][0], dt)
                        closed = True
                        break
                if not closed:
                    windows.setdefault(prev, []).append((None, dt))
            if new is not None:
                windows.setdefault(new, []).append((dt, None))
    return windows


def unverified_tolls(tolls, windows_by_truck) -> list:
    """Scoped rows that could NOT be checked against assignment windows:
    the charged driver has no window on that truck, or the row carries no
    parseable exit date. Counted in the report, never flagged, never
    guessed. Rows with no driverId are the unattributed rule's concern."""
    out: list = []
    for t in (tolls or []):
        if not isinstance(t, dict):
            continue
        driver_id = str(t.get("driverId") or "").strip()
        if not driver_id:
            continue
        truck_id = str(t.get("truckId") or "").strip()
        entry = (windows_by_truck or {}).get(truck_id)
        drivers = entry.get("drivers") if isinstance(entry, dict) else None
        wins = (drivers or {}).get(driver_id) or []
        if not wins or _toll_date(t) is None:
            out.append(t)
    return out


def flag_tolls(tolls, windows_by_truck, now=None, grace_days=GRACE_DAYS,
               company="") -> list:
    """What the charged drivers do NOT owe; return flag dicts (pure, no IO).

    `windows_by_truck` maps the toll's truckId to
    {"unit": <SET id>, "drivers": {driverId: [(start, end)]}} as built by
    `assignment_windows` (+ the runner's per-truck cache). `now` is epoch
    seconds or an aware datetime (None = now). A toll whose EXIT date falls
    inside one of the charged driver's windows is THEIRS (clean); a toll
    that exited outside every window is a problem — the driver is paying
    for a toll they did not drive on that truck -> `outside_assignment`.
    No window for the driver (or no exit date) -> UNCHECKED: skipped, never
    guessed (no contract-start fallback). Rows with neither driver nor
    truck flag only after the grace period (unchanged). `company` tags
    every flag with the MC it belongs to (the runner passes one company at
    a time)."""
    if now is None:
        now_dt = datetime.now(timezone.utc)
    elif isinstance(now, (int, float)):
        now_dt = datetime.fromtimestamp(float(now), timezone.utc)
    else:
        now_dt = now
    grace_cutoff = now_dt - timedelta(days=int(grace_days))

    flags: list = []
    for i, t in enumerate(tolls or []):
        if not isinstance(t, dict):
            continue
        driver_id = str(t.get("driverId") or "").strip()
        truck_id = str(t.get("truckId") or "").strip()
        toll_dt = _toll_date(t)
        base = {
            "toll_id": _toll_id(t, i),
            "driver_name": str(t.get("driverName") or "").strip(),
            "driver_id": driver_id,
            "license_plate": str(t.get("licensePlate") or "").strip(),
            "plaza": str(t.get("plaza") or "").strip(),
            "amount": _amount(t),
            "posting_dt": str(t.get("postingDt") or "").strip(),
            "exit_dt": str(t.get("exitDt") or "").strip(),
            "company": str(company or "").strip(),
        }

        # Orphan toll: no driver AND no truck. Fresh ones are still being
        # matched by Spotter — only stuck rows (older than the grace) count.
        if not driver_id and not truck_id:
            if toll_dt is None or toll_dt >= grace_cutoff:
                continue
            plaza = base["plaza"] or "unknown plaza"
            flags.append({**base, "rule": "unattributed",
                          "detail": f"Toll at {plaza} (${base['amount']:.2f}) "
                                    f"has no driver or truck attribution."})
            continue

        entry = (windows_by_truck or {}).get(truck_id)
        if not isinstance(entry, dict):
            continue          # no assignment record -> unchecked
        drivers = entry.get("drivers") or {}
        wins = drivers.get(driver_id) or []
        if not wins or toll_dt is None:
            continue          # unchecked: nothing to compare against
        # Inside = the exit sits in a window. A None start (open record
        # beyond the horizon) is no lower bound: the exit can only be
        # provably OUTSIDE an end date, never a missing start.
        inside = any((start is None or start <= toll_dt)
                     and (end is None or toll_dt <= end)
                     for start, end in wins)
        if inside:
            continue
        unit = str(entry.get("unit") or truck_id)
        spans = "; ".join((f"{s:%Y-%m-%d} " if s else "before ")
                          + (f"\u2192 {e:%Y-%m-%d}" if e else "\u2192 now")
                          for s, e in wins)
        flags.append({**base, "rule": "outside_assignment",
                      "detail": f"Toll exited {toll_dt:%Y-%m-%d} but driver "
                                f"{driver_id} was assigned to unit {unit} only "
                                f"{spans} — paying for a toll they did not "
                                f"drive."})

    return flags


# ------------------------------------------------------------- report shape

def _cycle_bounds(payroll_rows, pay_date):
    """The PAY CYCLE (Tuesday -> Monday) as (start, end) date objects.

    Spotter's payroll rows carry the cycle the pay run runs under
    (payStartDate/payEndDate — verified live: pay date 2026-12-24 ->
    2026-12-15..2026-12-21): the most common pair among the rows wins (a
    few terminated drivers end mid-cycle). With no dated rows, derive the
    cycle from the pay date: the Monday on or before it, then six days
    back — the same Tuesday..Monday window."""
    pairs = Counter((str(r.get("payStartDate") or "").strip(),
                     str(r.get("payEndDate") or "").strip())
                    for r in (payroll_rows or []) if isinstance(r, dict))
    for (ps, pe), _n in pairs.most_common():
        if not ps or not pe:
            continue
        s, e = parse_spotter_dt(ps), parse_spotter_dt(pe)
        if s is not None and e is not None:
            return s.date(), e.date()
    dt = parse_spotter_dt(pay_date) or datetime.now(timezone.utc)
    monday = dt.date() - timedelta(days=dt.date().weekday())
    return monday - timedelta(days=6), monday


def _in_cycle(toll, cycle_start, cycle_end) -> bool:
    """True when the toll's POSTING date falls inside the pay cycle
    [start, end] (both ends inclusive — the cycle's Monday is its last
    day). Cycle membership follows posting (when the charge lands); the
    ownership rule separately follows the exit date. Rows with no
    parseable date cannot be placed in a cycle: excluded."""
    dt = _posting_date(toll)
    return dt is not None and cycle_start <= dt.date() <= cycle_end


def _coverage(tolls) -> dict:
    """Earliest/latest toll dates in the payload ("" when nothing parses)."""
    dates = [dt for t in (tolls or []) if isinstance(t, dict)
             for dt in [_toll_date(t)] if dt is not None]
    if not dates:
        return {"start": "", "end": ""}
    return {"start": min(dates).date().isoformat(),
            "end": max(dates).date().isoformat()}


def _driver_names_from(contracts, asgs, payroll=None) -> dict:
    """driverId -> display name map: the pay run's payroll rows first (the
    authoritative identity for THIS run), then payroll contracts, then
    current assignment slots. Ids the maps do not know fall back to
    'driver #<id>' at render time."""
    names: dict = {}
    for r in payroll or []:
        if not isinstance(r, dict):
            continue
        did = str(r.get("driverId") or "").strip()
        nm = str(r.get("driverName") or "").strip()
        if did and nm and nm != "None":
            names.setdefault(did, nm)
    for c in contracts or []:
        if not isinstance(c, dict):
            continue
        did = str(c.get("driverId") or "").strip()
        nm = str(c.get("driverName") or "").strip()
        if did and nm and nm != "None":
            names.setdefault(did, nm)
    for a in asgs or []:
        if not isinstance(a, dict):
            continue
        for slot in ("driverA", "driverB"):
            did = str(a.get(f"{slot}Id") or "").strip()
            nm = str(a.get(f"{slot}FullName") or "").strip()
            if did and nm and nm != "None":
                names.setdefault(did, nm)
    return names


def _payroll_picture(payroll_rows) -> dict:
    """Driver picture straight from the pay run (pure, no IO). The payroll
    rows ARE the Spotter UI's driver table: `checked` = drivers with tolls
    (the Tolls column, attributed server-side — the report's headline,
    matching the UI exactly), `clean` = drivers on the run with no tolls.
    `toll_drivers` lists {name, driver_id, amount} per driver with a toll,
    largest first. Drivers with no tolls are NOT dropped: the UI shows them
    as zero rows, and 'clean' is only meaningful against the run."""
    toll_drivers: list = []
    clean: list = []
    for r in payroll_rows or []:
        if not isinstance(r, dict):
            continue
        did = str(r.get("driverId") or "").strip()
        nm = str(r.get("driverName") or "").strip()
        who = nm or (f"driver #{did}" if did else "unknown driver")
        try:
            amt = round(float(r.get("tolls") or 0), 2)
        except (TypeError, ValueError):
            amt = 0.0
        if amt > 0:
            toll_drivers.append({"name": who, "driver_id": did,
                                 "amount": amt})
        else:
            clean.append(who)
    toll_drivers.sort(key=lambda x: -x["amount"])
    clean.sort()
    return {"on_run": len(toll_drivers) + len(clean),
            "checked": len(toll_drivers), "clean": len(clean),
            "toll_total": round(sum(d["amount"] for d in toll_drivers), 2),
            "toll_drivers": toll_drivers, "clean_drivers": clean}


def _flagged_drivers(flags, names) -> list:
    """Drivers the rule flags blame (tolls exited outside their assignment):
    one entry per driverId with flag count, amount and rules. Unattributed
    tolls carry no driverId — they never blame a driver and stay out of
    this list."""
    flagged: dict = {}
    for f in flags or []:
        did = str(f.get("driver_id") or "").strip()
        if not did:
            continue
        e = flagged.setdefault(did, {"flags": 0, "amount": 0.0,
                                     "rules": set()})
        e["flags"] += 1
        e["amount"] = round(e["amount"] + float(f.get("amount") or 0), 2)
        e["rules"].add(str(f.get("rule") or "?"))
    out = []
    for did, e in flagged.items():
        out.append({
            "driver_id": did,
            "name": names.get(did) or f"driver #{did}",
            "flags": e["flags"],
            "amount": e["amount"],
            "rules": sorted(e["rules"]),
        })
    out.sort(key=lambda x: (-x["flags"], x["name"]))
    return out


async def _assignment_windows(client, scoped, asgs, since) -> dict:
    """{truckId: {"unit": unitId, "drivers": {driverId: [(start, end)]}}} —
    each truck's assignment change-log fetched ONCE per unit (cached);
    every driver's window derives from the same cached events. A truck
    whose logs cannot be read gets no windows: its tolls stay unchecked
    instead of failing the company."""
    by_unit: dict = {}
    for a in asgs or []:
        if not isinstance(a, dict):
            continue
        for key in (a.get("unitId"), a.get("id"), a.get("truckProfileId"),
                    a.get("prologTruckId")):
            k = str(key or "").strip()
            if k and k != "None":
                by_unit.setdefault(k, a)
    cache: dict = {}
    out: dict = {}
    seen: set = set()
    for t in scoped or []:
        if not isinstance(t, dict):
            continue
        truck_id = str(t.get("truckId") or "").strip()
        if not truck_id or truck_id in seen:
            continue
        seen.add(truck_id)
        asg = by_unit.get(truck_id)
        unit = str((asg or {}).get("unitId") or "").strip() or truck_id
        if unit not in cache:
            try:
                entries = await client.assignment_change_logs(unit, since=since)
            except Exception:
                entries = []       # unreadable logs -> unchecked rows
            cache[unit] = assignment_windows(entries)
        out[truck_id] = {"unit": unit, "drivers": cache[unit]}
    return out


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
    """The analysis ask: per-driver toll totals + the outside-assignment counts + up to
    20 flag details, one ask."""
    lines = [f"Toll Ownership Check — payroll calculator, pay cycle "
             f"{summary.get('cycle_start', '?')} to "
             f"{summary.get('cycle_end', '?')} (pay date "
             f"{summary.get('pay_date', '?')}), across "
             f"{len(summary.get('companies') or [])} companies: "
             f"${summary.get('driver_toll_total', 0):.2f} in tolls attributed "
             f"to drivers; {summary.get('tolls', 0)} toll rows in the cycle "
             f"(${summary.get('total_amount', 0):.2f}); "
             f"{summary.get('flags', 0)} tolls exited outside the charged driver's assignment windows "
             f"(${summary.get('flag_amount', 0):.2f}); {summary.get('unchecked', 0)} unchecked."]
    dv = summary.get("drivers") or {}
    if dv:
        lines.append(f"- Drivers with tolls this run: {dv.get('checked', 0)} "
                     f"— {dv.get('clean', 0)} clean, "
                     f"{dv.get('flagged', 0)} paying for tolls they did not drive.")
    for cb in summary.get("companies") or []:
        cbd = cb.get("drivers") or {}
        cbp = cb.get("payroll") or {}
        lines.append(f"- {cb.get('name', '?')}: {cbd.get('checked', 0)} "
                     f"drivers with tolls "
                     f"(${cbp.get('toll_total', 0):.2f} attributed), "
                     f"— {cbd.get('clean', 0)} clean, "
                     f"{cbd.get('flagged', 0)} paying for tolls they did not drive, "
                     f"{cb.get('flags', 0)} flags, "
                     f"{cb.get('unchecked', 0)} unchecked.")
        for d in (cbp.get("toll_drivers") or [])[:5]:
            lines.append(f"  * {d.get('name', '?')}: "
                         f"${d.get('amount', 0):.2f} in tolls")
    for rule, n in (summary.get("by_rule") or {}).items():
        lines.append(f"- {rule}: {n}")
    for f in (flags or [])[:20]:
        lines.append(f"* {f.get('rule', '?')}: {f.get('detail', '')}")
    if len(flags) > 20:
        lines.append(f"... and {len(flags) - 20} more.")
    lines.append("Summarise what these charges mean for the upcoming payroll "
                 "run — flagged drivers are paying for tolls they did not drive — and suggest what to verify first. Keep it under 200 words.")
    return "\n".join(lines)


async def run_check(task_id: str) -> None:
    """Run one toll check end to end across EVERY company (MC) on the
    account. NEVER raises: every outcome is recorded on the task row
    (done/failed) and announced on the feed, so a failure surfaces in the
    UI instead of dying silently in a coroutine.

    The calculator endpoint follows the switched Spotter session context
    (companyId params are ignored), so the runner switches company by
    company; the original company is restored in `finally` even on failure,
    so the user's session never stays parked on the wrong MC."""
    status, error = "done", ""
    summary: dict = {}
    report: dict = {}
    # Steps are transient on the wire, but the report keeps them so a finished
    # task can still show the AI's steps when reopened later.
    recorded: list = []
    client = None
    original_id = None

    async def emit(step: dict) -> None:
        recorded.append(step)
        await _step(task_id, step)

    try:
        await emit({"type": "start",
                    "text": "Reading the payroll calculator..."})
        client = spotter.SpotterClient()
        companies = await client.companies()
        user = await client.user()
        current = user.get("currentCompany") or {}
        original_id = current.get("id")
        if not companies:
            if original_id is None:
                raise spotter.SpotterError(
                    "no companies visible on the Spotter account")
            companies = [{"id": original_id,
                          "name": current.get("name") or "Spotter"}]

        # PAY CYCLE scope: the Tuesday->Monday cycle the pay run carries,
        # taken from the payroll rows' payStartDate/payEndDate (fallback:
        # derived from the pay date), derived once from the first company
        # that answers. Raw toll rows dated outside the cycle are excluded
        # from counts, flags and the AI analysis.
        pay_date = ""
        cycle_start = cycle_end = None
        blocks: list = []            # per-company report blocks (all MCs)
        company_errors: list = []
        all_flags: list = []
        n_flag_rows = 0
        by_rule: dict = {}
        total_tolls = 0
        total_amount = 0.0
        total_driver_tolls = 0.0
        total_flag_amount = 0.0
        d_checked = d_clean = d_flagged = 0
        flagged_drivers: list = []
        clean_drivers: list = []
        unchecked_by_driver: dict = {}   # driverId -> unchecked picture
        total_unverified = 0
        cov_start, cov_end = "", ""

        for comp in companies:
            cid = comp.get("id")
            cname = str(comp.get("name") or cid or "?")
            try:
                await emit({"type": "tool", "tool": "company switch",
                            "text": cname})
                await client.switch_company(cid)
                data = await client.payroll_calc()
                tolls = data.get("tolls") or []
                pd = str(data.get("pay_date") or "")
                payroll_rows = data.get("payroll") or []
                if cycle_start is None:
                    pay_date = pd
                    cycle_start, cycle_end = _cycle_bounds(payroll_rows, pd)
                pay_date = pay_date or pd
                # Scope: PENDING rows only (the charges the coming payroll
                # run will pay out — they reconcile to the Calculator's
                # per-driver totals to the penny), inside the pay cycle,
                # and belonging to a driver the run charges (payroll `tolls`
                # > 0); orphan rows (no driverId) stay in for the
                # unattributed grace rule. Posted/reconciled rows are out.
                pp = _payroll_picture(payroll_rows)
                toll_ids = {d["driver_id"] for d in pp["toll_drivers"]
                            if d["driver_id"]}
                scoped = [t for t in tolls
                          if isinstance(t, dict)
                          and _is_pending(t)
                          and _in_cycle(t, cycle_start, cycle_end)
                          and (not str(t.get("driverId") or "").strip()
                               or str(t.get("driverId") or "").strip()
                               in toll_ids)]
                c_total = round(sum(_amount(t) for t in scoped), 2)
                cov = _coverage(scoped)
                if cov["start"] and (not cov_start or cov["start"] < cov_start):
                    cov_start = cov["start"]
                if cov["end"] and cov["end"] > cov_end:
                    cov_end = cov["end"]

                # Full assignment list: the endpoint answers a plain list;
                # the assignments() helper caps at 100 rows and the fleet
                # is bigger. Contracts resolve driverId -> name for the
                # driver picture (toll rows carry ids only).
                await emit({"type": "tool", "tool": "equipment assignments",
                            "text": f"{cname}: full list"})
                rows = await client.get("api/v0.0.3/equipment-assignment/")
                asgs = rows if isinstance(rows, list) else (rows.get("results") or [])
                asgs = [r for r in asgs if isinstance(r, dict)]
                contracts = await client.payroll_contracts()
                names = _driver_names_from(contracts, asgs, payroll_rows)

                # Assignment windows: the change-log history of every truck
                # the scoped tolls sit on (fetched once per unit, cached);
                # the rule compares each toll's EXIT date against the
                # charged driver's windows on THAT truck. The ASG list also
                # maps truck ids to SET units for the change-log lookup.
                await emit({"type": "tool", "tool": "assignment history",
                             "text": f"{cname}: change logs"})
                since = (cycle_start - timedelta(days=365)).isoformat()
                windows_by_truck = await _assignment_windows(
                    client, scoped, asgs, since)
                flags = flag_tolls(scoped, windows_by_truck, company=cname)
                unverified = unverified_tolls(scoped, windows_by_truck)
                n_flag_rows += db.add_flags(task_id, flags)
                all_flags.extend(flags)
                c_by_rule: dict = {}
                c_flag_amount = 0.0
                seen: set = set()
                for f in flags:
                    c_by_rule[f["rule"]] = c_by_rule.get(f["rule"], 0) + 1
                    by_rule[f["rule"]] = by_rule.get(f["rule"], 0) + 1
                    if f["toll_id"] not in seen:
                        seen.add(f["toll_id"])
                        c_flag_amount += f["amount"]
                c_flag_amount = round(c_flag_amount, 2)

                # Unchecked drivers: tolls with no assignment record on the
                # truck (or no exit date) — counted, never flagged.
                for t in unverified:
                    did = str(t.get("driverId") or "").strip()
                    if not did:
                        continue
                    e = unchecked_by_driver.setdefault(
                        did, {"driver_id": did,
                              "name": names.get(did) or f"driver #{did}",
                              "company": cname, "tolls": 0, "amount": 0.0})
                    e["tolls"] += 1
                    e["amount"] = round(e["amount"] + _amount(t), 2)
                total_unverified += len(unverified)

                fd_list = _flagged_drivers(flags, names)
                for fd in fd_list:
                    flagged_drivers.append({**fd, "company": cname})
                clean_drivers.extend(pp["clean_drivers"])
                d_checked += pp["checked"]
                d_clean += pp["clean"]
                d_flagged += len(fd_list)
                total_tolls += len(scoped)
                total_amount = round(total_amount + c_total, 2)
                total_driver_tolls = round(
                    total_driver_tolls + pp["toll_total"], 2)
                total_flag_amount = round(total_flag_amount + c_flag_amount, 2)

                blocks.append({"name": cname, "id": cid, "error": "",
                               "tolls": len(scoped), "total_amount": c_total,
                               "flags": len(flags), "flag_amount": c_flag_amount,
                               "unchecked": len(unverified),
                               "by_rule": c_by_rule,
                               "payroll": pp,
                               "drivers": {"checked": pp["checked"],
                                           "clean": pp["clean"],
                                           "flagged": len(fd_list)},
                               "flagged_drivers": fd_list,
                               "clean_drivers": pp["clean_drivers"]})
                await emit({"type": "result",
                            "tool": f"Spotter calculator — {cname}",
                            "ok": True,
                            "text": f"pay date {pd}: {pp['checked']} "
                                    f"drivers with tolls "
                                    f"(${pp['toll_total']:.2f}) — "
                                    f"{pp['clean']} clean, "
                                    f"{len(fd_list)} paying for tolls they "
                                    f"did not drive; {len(flags)} flags; "
                                    f"{len(unverified)} unchecked"})
            except Exception as e:
                # One company failing must not sink the others: record it
                # and keep going; the task fails only if NOTHING answered.
                company_errors.append(f"{cname}: {e}")
                await emit({"type": "result",
                            "tool": f"Spotter calculator — {cname}",
                            "ok": False, "text": str(e)})
                blocks.append({"name": cname, "id": cid, "error": str(e),
                               "tolls": 0, "total_amount": 0.0, "flags": 0,
                               "flag_amount": 0.0, "unchecked": 0,
                               "by_rule": {},
                               "payroll": {"on_run": 0, "checked": 0,
                                           "clean": 0, "toll_total": 0.0,
                                           "toll_drivers": [],
                                           "clean_drivers": []},
                               "drivers": {"checked": 0, "clean": 0,
                                           "flagged": 0},
                               "flagged_drivers": [], "clean_drivers": []})

        if not blocks or all(b.get("error") for b in blocks):
            raise spotter.SpotterError(
                company_errors[0] if company_errors
                else "no company data could be read")

        cycle_start_iso = cycle_start.isoformat()
        cycle_end_iso = cycle_end.isoformat()
        summary = {"pay_date": pay_date,
                   "cycle_start": cycle_start_iso, "cycle_end": cycle_end_iso,
                   "tolls": total_tolls, "total_amount": total_amount,
                   "driver_toll_total": total_driver_tolls,
                   "flags": n_flag_rows, "flag_amount": total_flag_amount,
                   "unchecked": total_unverified,
                   "by_rule": by_rule,
                   "drivers": {"checked": d_checked, "clean": d_clean,
                               "flagged": d_flagged},
                   "companies": [{"name": b["name"], "id": b.get("id"),
                                  "tolls": b["tolls"],
                                  "total_amount": b["total_amount"],
                                  "payroll": b.get("payroll") or {},
                                  "flags": b["flags"],
                                  "flag_amount": b["flag_amount"],
                                  "unchecked": b.get("unchecked", 0),
                                  "error": b.get("error", ""),
                                  "drivers": b["drivers"]} for b in blocks]}
        report["pay_date"] = pay_date
        report["cycle"] = {"start": cycle_start_iso, "end": cycle_end_iso}
        report["coverage"] = {"start": cov_start, "end": cov_end}
        report["not_owed"] = {"count": n_flag_rows, "amount": total_flag_amount}
        report["companies"] = blocks
        report["flagged_drivers"] = flagged_drivers
        report["unchecked_drivers"] = sorted(unchecked_by_driver.values(),
                                             key=lambda x: x["name"])
        report["clean_drivers"] = sorted(set(clean_drivers))
        if company_errors:
            report["company_errors"] = company_errors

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
                    cfg, [], _ai_prompt(summary, all_flags), "Driver Assistant",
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
    finally:
        # Restore the company the session was parked on — even when the
        # check failed midway — so the Spotter UI and every other feature
        # keep working. Best-effort: a failed restore never masks the report.
        if client is not None and original_id is not None:
            try:
                await client.switch_company(original_id)
            except Exception:
                pass

    report["steps"] = recorded
    db.finish_task(task_id, status, summary, report, error)

    # Announce: one persisted alert row + one feed event. The event's
    # task_id is the popup hook (ev.kind==='alert' -> refresh + open task).
    if status == "done":
        n = summary.get("flags", 0)
        dv = summary.get("drivers") or {}
        driver_line = (f"{dv.get('checked', 0)} drivers with tolls this run: "
                       f"{dv.get('clean', 0)} clean, "
                       f"{dv.get('flagged', 0)} paying for tolls they did "
                       f"not drive")
        nu = summary.get("unchecked", 0)
        if n:
            title = (f"Toll Ownership Check: {n} toll{'s' if n != 1 else ''} "
                     f"not owned by the charged drivers "
                     f"(${summary.get('flag_amount', 0):.2f})")
        elif nu:
            title = (f"Toll Ownership Check: no flags — {nu} "
                     f"toll{'s' if nu != 1 else ''} unchecked — pay date "
                     f"{summary.get('pay_date', '?')}")
        else:
            title = (f"Toll Ownership Check: clean — pay date "
                     f"{summary.get('pay_date', '?')}")
        body = (f"${summary.get('driver_toll_total', 0):.2f} in tolls "
                f"attributed to drivers; {summary.get('tolls', 0)} toll rows "
                f"in the cycle (${summary.get('total_amount', 0):.2f}) "
                f"({summary.get('cycle_start', '?')} to "
                f"{summary.get('cycle_end', '?')}, pay date "
                f"{summary.get('pay_date', '?')}) across "
                f"{len(summary.get('companies') or [])} companies; "
                f"{driver_line}")
        if summary.get("by_rule"):
            body += ("; " + ", ".join(f"{k}: {v}"
                                      for k, v in summary["by_rule"].items()))
        if nu:
            body += (f"; {nu} toll{'s' if nu != 1 else ''} unchecked "
                     f"(no assignment record)")
        if report.get("company_errors"):
            body += (f" ({len(report['company_errors'])} company fetch(es) "
                     f"failed)")
        body += "."
    else:
        title, body = "Toll Ownership Check failed", error or "unknown error"
    try:
        db.create_alert("toll-check", title, body, task_id=task_id)
    except Exception:
        pass
    try:
        await feed.publish("alert", body,
                           {"task_id": task_id, "sound": False})
    except Exception:
        pass