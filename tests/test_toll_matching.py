"""Check Tolls matching rules (exit-date era): pure `flag_tolls` logic.

The rule answers one question: was the driver driving that truck when the
toll happened? A toll is a problem when its EXIT date falls outside every
window in which the charged driver was assigned to that truck. Windows are
built from the assignments change-log (`assignment_windows`): a transition
reading old -> new where None -> Name opens a window at createdDt and
Name -> None (or Name -> other) closes it; a driver still on the truck
leaves the window open.

Drivers without a recorded window are left UNCHECKED — never guessed (no
contract-start fallback, per the owner's decision). The unattributed grace
rule is unchanged. Posted rows are the runner's scope concern (only pending
tolls represent the coming payroll run); the engine sees whatever rows the
runner hands it.
"""
from datetime import datetime, timedelta, timezone

from app.engine.toll_check import (assignment_windows, flag_tolls,
                                   parse_spotter_dt)

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
UTC = timezone.utc


def _toll(tid="t1", driver_id="111", truck_id="700",
          posting="2026-12-18 08:00:00 UTC", exit="2026-12-14 18:08:00 UTC",
          amount=47.84, plaza="Plaza-E", plate="ABC123", is_pending=True):
    return {"id": tid, "driverId": driver_id, "truckId": truck_id,
            "postingDt": posting, "exitDt": exit, "amount": amount,
            "plaza": plaza, "licensePlate": plate, "isPending": is_pending}


def _windows(*ranges, driver="111", truck="700"):
    """windows_by_truck fixture: one truck, driver 111 with (start, end)
    windows; `end=None` means still on the truck (open-ended)."""
    return {truck: {"unit": "SET-C201",
                    "drivers": {driver: [tuple(r) for r in ranges]}}}


def _dt(s):
    return parse_spotter_dt(s)


def _log(lid, dt, prev, new, slot="driverA"):
    return {"id": lid, "createdDt": dt,
            "diff": {slot: {"prev": prev, "new": new}}}


# ------------------------------------------------------------- parsing

def test_parse_spotter_dt_handles_live_formats():
    utc = timezone.utc
    assert parse_spotter_dt("2026-10-05 19:24:32 UTC") == \
        datetime(2026, 10, 5, 19, 24, 32, tzinfo=utc)
    assert parse_spotter_dt("2026-10-12T14:10:38.287696Z") == \
        datetime(2026, 10, 12, 14, 10, 38, 287696, tzinfo=utc)
    assert parse_spotter_dt("2026-04-14") == \
        datetime(2026, 4, 14, 0, 0, 0, tzinfo=utc)
    assert parse_spotter_dt("") is None
    assert parse_spotter_dt("None") is None
    assert parse_spotter_dt(None) is None
    assert parse_spotter_dt("garbage") is None


# ------------------------------------------------- assignment windows

def test_assignment_windows_open_and_close():
    """The Johnas timeline on SET-3627: None -> Johnas (Dec 4), then
    Johnas -> None (Dec 17) = one closed window."""
    entries = [_log(1, "2026-12-04T18:34:05Z", "None", "Johnas Mckinney (27027)"),
               _log(2, "2026-12-17T20:36:04Z", "Johnas Mckinney (27027)", "None")]
    w = assignment_windows(entries)
    assert w == {"27027": [(_dt("2026-12-04T18:34:05Z"),
                            _dt("2026-12-17T20:36:04Z"))]}


def test_assignment_windows_open_when_driver_stays():
    """None -> Name with no removal = open-ended window (the common case:
    most drivers never switch trucks)."""
    entries = [_log(1, "2026-10-13T14:26:00Z", "None", "Thomas Rowe (26954)")]
    w = assignment_windows(entries)
    assert w["26954"] == [(_dt("2026-10-13T14:26:00Z"), None)]


def test_assignment_windows_multiple_stints():
    """A driver who had the truck twice gets two windows."""
    entries = [_log(1, "2026-03-01T00:00:00Z", "None", "Ann (111)"),
               _log(2, "2026-06-01T00:00:00Z", "Ann (111)", "None"),
               _log(3, "2026-11-01T00:00:00Z", "None", "Ann (111)")]
    w = assignment_windows(entries)
    assert len(w["111"]) == 2
    assert w["111"][0][1] == _dt("2026-06-01T00:00:00Z")
    assert w["111"][1][1] is None


def test_assignment_windows_handoff_closes_and_opens():
    """Name -> None closes the old driver; None -> Name opens the new one
    at the same log time (the SET-3627 handoff to Anthony Hatcher)."""
    entries = [_log(1, "2026-12-17T20:36:04Z", "Johnas (27027)", "None"),
               _log(2, "2026-12-21T15:37:07Z", "None", "Anthony Hatcher (27442)")]
    w = assignment_windows(entries)
    assert w["27027"][0][1] == _dt("2026-12-17T20:36:04Z")
    assert w["27442"][0][0] == _dt("2026-12-21T15:37:07Z")


def test_assignment_windows_direct_swap_closes_and_opens():
    """Ann -> Bob in one entry (both named): Ann's open window closes at
    that instant, Bob's opens at that instant."""
    entries = [_log(1, "2026-11-01T00:00:00Z", "None", "Ann (111)"),
               _log(2, "2026-12-17T20:36:04Z", "Ann (111)", "Bob (222)")]
    w = assignment_windows(entries)
    assert w["111"][0][1] == _dt("2026-12-17T20:36:04Z")
    assert w["222"][0][0] == _dt("2026-12-17T20:36:04Z")


def test_assignment_windows_ignores_unchanged_and_non_driver_diffs():
    """Re-saves (prev == new) and non-driver fields carry no transition."""
    entries = [{"id": 1, "createdDt": "2026-12-21T19:00:00Z",
                "diff": {"driverA": {"prev": "Ann (111)", "new": "Ann (111)"},
                         "dispatcher": {"prev": "None", "new": "Mike Lee (311)"}}}]
    assert assignment_windows(entries) == {}


def test_assignment_windows_handles_driver_b_slot():
    entries = [_log(1, "2026-12-01T00:00:00Z", "None", "Bob (222)",
                    slot="driverB")]
    assert w_has_open(assignment_windows(entries), "222")


def test_assignment_windows_tolerates_garbage():
    assert assignment_windows(None) == {}
    assert assignment_windows([]) == {}
    assert assignment_windows(["junk", {"id": 1, "createdDt": "garbage",
                                        "diff": {"driverA": "not-a-dict"}}]) == {}


def w_has_open(windows, driver):
    ws = windows.get(driver) or []
    return any(b is None for _, b in ws)


# --------------------------------------------------------- flag rules

def test_exit_inside_window_is_clean():
    """The Johnas case done right: assigned Dec 4 -> Dec 17, toll exited
    Dec 14 — inside his window, so it is HIS toll and no flag."""
    tolls = [_toll(exit="2026-12-14 18:08:00 UTC")]
    w = _windows((_dt("2026-12-04T18:34:05Z"), _dt("2026-12-17T20:36:04Z")))
    assert flag_tolls(tolls, w, NOW) == []


def test_exit_before_window_flags():
    """Toll exited before the driver was ever assigned to that truck ->
    he should not pay it."""
    tolls = [_toll(exit="2026-12-01 10:00:00 UTC")]
    w = _windows((_dt("2026-12-04T18:34:05Z"), None))
    flags = flag_tolls(tolls, w, NOW)
    assert len(flags) == 1
    f = flags[0]
    assert f["rule"] == "outside_assignment"
    assert f["driver_id"] == "111"
    assert f["amount"] == 47.84
    assert "2026-12-04" in f["detail"]      # the assignment date is the proof
    assert "SET-C201" in f["detail"]
    assert f["exit_dt"] == "2026-12-01 10:00:00 UTC"


def test_exit_after_window_flags():
    """Toll exited after the driver left the truck -> not his either."""
    tolls = [_toll(exit="2026-12-20 10:00:00 UTC")]
    w = _windows((_dt("2026-12-04T18:34:05Z"), _dt("2026-12-17T20:36:04Z")))
    flags = flag_tolls(tolls, w, NOW)
    assert len(flags) == 1
    assert flags[0]["rule"] == "outside_assignment"


def test_no_window_for_driver_is_unchecked_not_flagged():
    """No assignment record for this driver on this truck -> skip silently
    (never fall back to contract start, never guess)."""
    tolls = [_toll(exit="2026-12-01 10:00:00 UTC")]
    w = {"700": {"unit": "SET-C201",
                 "drivers": {"999": [(_dt("2026-11-01T00:00:00Z"), None)]}}}
    assert flag_tolls(tolls, w, NOW) == []


def test_missing_windows_map_is_unchecked():
    assert flag_tolls([_toll()], None, NOW) == []
    assert flag_tolls([_toll()], {}, NOW) == []


def test_exit_boundary_is_inclusive():
    """Exit exactly at the window start counts as inside."""
    tolls = [_toll(exit="2026-12-04 18:34:05 UTC")]
    w = _windows((_dt("2026-12-04T18:34:05Z"), None))
    assert flag_tolls(tolls, w, NOW) == []


def test_missing_exit_date_is_silent():
    """No exit date -> the toll cannot be placed against any window."""
    tolls = [_toll(exit="", posting="")]
    w = _windows((_dt("2026-01-01T00:00:00Z"), None))
    assert flag_tolls(tolls, w, NOW) == []


def test_exit_date_preferred_over_posting():
    """The root-cause fix: posting AFTER the window end (Dec 18) must not
    blame the driver — the EXIT date (Dec 14, inside) decides."""
    tolls = [_toll(exit="2026-12-14 18:08:00 UTC",
                   posting="2026-12-18 12:00:00 UTC")]
    w = _windows((_dt("2026-12-04T18:34:05Z"), _dt("2026-12-17T20:36:04Z")))
    assert flag_tolls(tolls, w, NOW) == []


def test_driver_without_truck_is_silent():
    """driverId set but no truckId -> nothing to compare against."""
    tolls = [_toll(truck_id="")]
    w = _windows((_dt("2026-11-01T00:00:00Z"), None))
    assert flag_tolls(tolls, w, NOW) == []


def test_truck_without_windows_entry_is_unchecked():
    """Truck id not in the windows map at all (no ASG row / no logs)."""
    tolls = [_toll(truck_id="9999")]
    assert flag_tolls(tolls, _windows((_dt("2026-11-01T00:00:00Z"), None)),
                      NOW) == []


# ------------------------------------------- unattributed (unchanged)

def test_unattributed_flag_after_grace():
    # No driver AND no truck, posted 50 days ago -> stuck, flag it.
    tolls = [_toll(driver_id="", truck_id="", exit="",
                   posting="2026-11-01 08:00:00 UTC")]
    flags = flag_tolls(tolls, None, NOW)
    assert len(flags) == 1
    f = flags[0]
    assert f["rule"] == "unattributed"
    assert f["toll_id"] == "t1"
    assert f["amount"] == 47.84
    assert f["plaza"] == "Plaza-E"
    assert f["detail"]


def test_fresh_unattributed_is_graced():
    # Posted 1 day ago — Spotter matches fresh tolls asynchronously; too
    # early to call it unattributed (the 53-flag noise of the old run).
    fresh = (NOW - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S UTC")
    tolls = [_toll(driver_id="", truck_id="", exit="", posting=fresh)]
    assert flag_tolls(tolls, None, NOW) == []


def test_grace_boundary_is_exclusive():
    # Exactly grace_days old -> still graced; one day older -> flagged.
    edge = (NOW - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S UTC")
    older = (NOW - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S UTC")
    assert flag_tolls([_toll(driver_id="", truck_id="", exit="",
                             posting=edge)], None, NOW) == []
    assert len(flag_tolls([_toll(driver_id="", truck_id="", exit="",
                                 posting=older)], None, NOW)) == 1


def test_unattributed_needs_no_truck_either():
    # Driverless but has a truckId: the assignment may explain it later —
    # not an orphan, never flagged.
    tolls = [_toll(driver_id="", truck_id="SET-C201", exit="",
                   posting="2026-11-01 08:00:00 UTC")]
    assert flag_tolls(tolls, None, NOW) == []


def test_rows_without_id_get_unique_synthetic_ids():
    # DB dedupe is per (task, toll_id, rule) — id-less rows must not collide.
    a = _toll(tid="", driver_id="", truck_id="", exit="",
              posting="2026-11-01 08:00:00 UTC")
    b = dict(a, plaza="Plaza-W")
    flags = flag_tolls([a, b], None, NOW)
    assert len(flags) == 2
    assert flags[0]["toll_id"] != flags[1]["toll_id"]
