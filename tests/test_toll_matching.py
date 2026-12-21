"""Check Tolls matching rules (calculator era): pure `flag_tolls` logic.

Row shapes mirror the LIVE Spotter calculator API (verified by probe): toll
rows carry driverId/truckId/postingDt/exitDt/amount/plaza/licensePlate/
isPending (numeric amounts, no driverName); assignment rows carry
unitId/driverAId/driverBId/driverAFullName/driverAContractStart with string
values ("None" for unset). Rules answer one question — what does the CURRENT
driver not owe: driver_mismatch, pre_assignment, unattributed (stuck rows
only, after a grace period). Pending tolls are NOT skipped: they are exactly
the charges the coming payroll run will pay out.
"""
from datetime import datetime, timedelta, timezone

from app.engine.toll_check import flag_tolls, parse_spotter_dt

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


def _toll(tid="t1", driver_id="111", truck_id="700",
          posting="2026-12-10 08:00:00 UTC", exit="2026-12-09 20:00:00 UTC",
          amount=47.84, plaza="Plaza-E", plate="ABC123", is_pending=False):
    return {"id": tid, "driverId": driver_id, "truckId": truck_id,
            "postingDt": posting, "exitDt": exit, "amount": amount,
            "plaza": plaza, "licensePlate": plate, "isPending": is_pending}


def _asg(unit="SET-C201", asg_id="12211", profile="3283", a_id="111",
         a_name="Ann", a_start="2026-11-01", b_id="", b_name=""):
    return {"id": asg_id, "unitId": unit, "truckProfileId": profile,
            "driverAId": a_id, "driverAFullName": a_name,
            "driverAContractStart": a_start,
            "driverBId": b_id, "driverBFullName": b_name,
            "status": "ACTIVE"}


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


def test_clean_toll_no_flag():
    tolls = [_toll(truck_id="SET-C201")]   # truck resolves to the assignment
    asgs = [_asg()]
    assert flag_tolls(tolls, asgs, NOW) == []


def test_driver_mismatch_flag():
    # Eve's toll on a unit assigned to Ann (A) and Bob (B).
    tolls = [_toll(driver_id="999", truck_id="SET-C201")]
    asgs = [_asg(a_id="111", a_name="Ann", b_id="222", b_name="Bob")]
    flags = flag_tolls(tolls, asgs, NOW)
    rules = {f["rule"] for f in flags}
    assert rules == {"driver_mismatch"}
    detail = flags[0]["detail"]
    assert "SET-C201" in detail and "Ann" in detail and "999" in detail


def test_pre_assignment_flag():
    # Ann is A on the unit, but the toll predates her contract start.
    early = "2026-10-20 12:00:00 UTC"
    tolls = [_toll(driver_id="111", truck_id="SET-C201",
                   posting=early, exit=early)]
    asgs = [_asg(a_id="111", a_name="Ann", a_start="2026-11-01")]
    flags = flag_tolls(tolls, asgs, NOW)
    rules = {f["rule"] for f in flags}
    assert rules == {"pre_assignment"}
    assert "2026-11-01" in flags[0]["detail"]


def test_pre_assignment_only_checks_the_tolls_own_unit():
    # Ann is A on BOTH units, but unit X's contract is early. A toll on X
    # dated between the two contract starts must NOT flag — the old rule
    # compared against every assignment of the driver (107 false flags).
    early = "2026-10-20 12:00:00 UTC"
    tolls = [_toll(driver_id="111", truck_id="SET-X",
                   posting=early, exit=early)]
    asgs = [_asg(unit="SET-X", asg_id="1", profile="10", a_id="111",
                 a_name="Ann", a_start="2026-01-01"),
            _asg(unit="SET-Y", asg_id="2", profile="20", a_id="111",
                 a_name="Ann", a_start="2026-12-01")]
    assert flag_tolls(tolls, asgs, NOW) == []


def test_pre_assignment_needs_a_contract_start():
    # Driver on the unit but no contract start recorded -> un-verifiable.
    early = "2026-10-20 12:00:00 UTC"
    tolls = [_toll(driver_id="111", truck_id="SET-C201",
                   posting=early, exit=early)]
    asg = _asg(a_start="")
    assert flag_tolls(tolls, [asg], NOW) == []


def test_unattributed_flag_after_grace():
    # No driver AND no truck, posted 50 days ago -> stuck, flag it.
    tolls = [_toll(driver_id="", truck_id="", exit="",
                   posting="2026-11-01 08:00:00 UTC")]
    flags = flag_tolls(tolls, [_asg()], NOW)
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
    assert flag_tolls(tolls, [_asg()], NOW) == []


def test_grace_boundary_is_exclusive():
    # Exactly grace_days old -> still graced; one day older -> flagged.
    edge = (NOW - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S UTC")
    older = (NOW - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S UTC")
    assert flag_tolls([_toll(driver_id="", truck_id="", exit="",
                             posting=edge)], [_asg()], NOW) == []
    assert len(flag_tolls([_toll(driver_id="", truck_id="", exit="",
                                 posting=older)], [_asg()], NOW)) == 1


def test_unattributed_needs_no_truck_either():
    # Driverless but has a truckId: the assignment may explain it later —
    # not an orphan, never flagged.
    tolls = [_toll(driver_id="", truck_id="SET-C201", exit="",
                   posting="2026-11-01 08:00:00 UTC")]
    assert flag_tolls(tolls, [_asg()], NOW) == []


def test_pending_tolls_are_not_skipped():
    # Pending = will be paid out by the coming payroll run -> still checked.
    tolls = [_toll(driver_id="999", truck_id="SET-C201", is_pending=True)]
    asgs = [_asg(a_id="111", a_name="Ann", b_id="222", b_name="Bob")]
    flags = flag_tolls(tolls, asgs, NOW)
    assert {f["rule"] for f in flags} == {"driver_mismatch"}


def test_unknown_truck_does_not_flag_mismatch():
    # Truck id not found in assignments -> mismatch cannot be verified.
    tolls = [_toll(driver_id="999", truck_id="9999")]
    asgs = [_asg(a_id="111", a_name="Ann")]
    assert flag_tolls(tolls, asgs, NOW) == []


def test_driver_without_truck_is_silent():
    # driverId set but no truckId -> no assignment to compare against.
    tolls = [_toll(driver_id="999", truck_id="")]
    assert flag_tolls(tolls, [_asg()], NOW) == []


def test_two_assignments_same_unit_flag_once():
    # Duplicate assignment rows for the same unit -> one flag, not two.
    tolls = [_toll(driver_id="999", truck_id="SET-C201")]
    asgs = [_asg(unit="SET-C201", asg_id="1", profile="10", a_id="111",
                 a_name="Ann"),
            _asg(unit="SET-C201", asg_id="2", profile="10", a_id="111",
                 a_name="Ann")]
    flags = flag_tolls(tolls, asgs, NOW)
    assert len(flags) == 1
    assert flags[0]["rule"] == "driver_mismatch"


def test_rows_without_id_get_unique_synthetic_ids():
    # DB dedupe is per (task, toll_id, rule) — id-less rows must not collide.
    a = _toll(tid="", driver_id="999", truck_id="SET-C201")
    b = _toll(tid="", driver_id="888", truck_id="SET-C201")
    flags = flag_tolls([a, b], [_asg(a_id="111", a_name="Ann")], NOW)
    assert len(flags) == 2
    assert flags[0]["toll_id"] != flags[1]["toll_id"]