"""Check Tolls matching rules (TDD cycle 2): pure `flag_tolls` logic.

Row shapes mirror the LIVE Spotter API (verified by probe): tolls carry
driverId/driverName/truckId/exitDt/postingDt/amount/isPending; assignments
carry unitId/id/truckProfileId/driverAId/driverBId/driverAContractStart with
string values ("None" for unset). Three rules: unattributed, driver_mismatch,
pre_assignment — plus the 30-day window filter and pending-toll skip.
"""
from datetime import datetime, timedelta, timezone

from app.engine.toll_check import flag_tolls, parse_spotter_dt

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


def _toll(tid="t1", driver_id="111", driver_name="Ann", truck_id="700",
          posting="2026-12-10 08:00:00 UTC", exit="2026-12-09 20:00:00 UTC",
          amount="47.84", plaza="Plaza-E", plate="ABC123", is_pending=""):
    return {"id": tid, "driverId": driver_id, "driverName": driver_name,
            "truckId": truck_id, "postingDt": posting, "exitDt": exit,
            "amount": amount, "plaza": plaza, "licensePlate": plate,
            "isPending": is_pending}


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
    assert flag_tolls(tolls, asgs, 30, NOW) == []


def test_unattributed_flag():
    tolls = [_toll(driver_id="", driver_name="")]
    flags = flag_tolls(tolls, [_asg()], 30, NOW)
    assert len(flags) == 1
    f = flags[0]
    assert f["rule"] == "unattributed"
    assert f["toll_id"] == "t1"
    assert f["amount"] == 47.84
    assert f["plaza"] == "Plaza-E"
    assert f["detail"]


def test_pending_toll_is_skipped():
    tolls = [_toll(driver_id="", driver_name="", is_pending="True")]
    assert flag_tolls(tolls, [_asg()], 30, NOW) == []


def test_driver_mismatch_flag():
    # Eve's toll on a unit assigned to Ann (A) and Bob (B).
    tolls = [_toll(driver_id="999", driver_name="Eve", truck_id="SET-C201")]
    asgs = [_asg(a_id="111", a_name="Ann", b_id="222", b_name="Bob")]
    flags = flag_tolls(tolls, asgs, 30, NOW)
    rules = {f["rule"] for f in flags}
    assert rules == {"driver_mismatch"}
    detail = flags[0]["detail"]
    assert "SET-C201" in detail and "Eve" in detail


def test_pre_assignment_flag():
    # Ann is A on the unit, but the toll predates her contract start.
    tolls = [_toll(driver_id="111", driver_name="Ann", truck_id="SET-C201",
                   exit="2026-10-20 12:00:00 UTC")]
    asgs = [_asg(a_id="111", a_name="Ann", a_start="2026-11-01")]
    flags = flag_tolls(tolls, asgs, 90, NOW)
    rules = {f["rule"] for f in flags}
    assert rules == {"pre_assignment"}
    assert "2026-11-01" in flags[0]["detail"] or "contract" in flags[0]["detail"]


def test_window_filter_excludes_old_tolls():
    # 92 days back — outside the 30-day window even though unattributed.
    tolls = [_toll(driver_id="", driver_name="",
                   exit="2026-09-20 10:00:00 UTC",
                   posting="2026-09-21 10:00:00 UTC")]
    assert flag_tolls(tolls, [_asg()], 30, NOW) == []


def test_window_boundary_is_inclusive():
    # Exactly cutoff (NOW - 30 days) must still be INSIDE the window.
    edge = (NOW - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S UTC")
    tolls = [_toll(driver_id="", driver_name="", exit=edge, posting=edge)]
    assert len(flag_tolls(tolls, [_asg()], 30, NOW)) == 1


def test_two_rules_can_fire_on_one_toll():
    # Eve (999) is B on unit Y with a late contract; her toll is on unit X
    # (Ann's) dated before Eve's contract start -> mismatch + pre_assignment.
    tolls = [_toll(driver_id="999", driver_name="Eve", truck_id="SET-X",
                   exit="2026-10-20 12:00:00 UTC")]
    asgs = [_asg(unit="SET-X", asg_id="1", profile="10", a_id="111",
                 a_name="Ann", a_start="2026-01-01"),
            _asg(unit="SET-Y", asg_id="2", profile="20", a_id="", a_name="",
                 b_id="999", b_name="Eve")]
    # slot-B driver on unit Y with a LATE contract start
    asgs[1]["driverBContractStart"] = "2026-12-01"
    flags = flag_tolls(tolls, asgs, 90, NOW)
    assert {f["rule"] for f in flags} == {"driver_mismatch", "pre_assignment"}


def test_unknown_truck_does_not_flag_mismatch():
    # Truck id not found in assignments -> mismatch cannot be verified.
    tolls = [_toll(driver_id="999", driver_name="Eve", truck_id="9999")]
    asgs = [_asg(a_id="111", a_name="Ann")]
    assert flag_tolls(tolls, asgs, 30, NOW) == []


def test_flag_rows_are_deduped_per_rule():
    # Two assignments share the same unit id — pre_assignment must fire once.
    tolls = [_toll(driver_id="111", driver_name="Ann", truck_id="SET-C201",
                   exit="2026-10-20 12:00:00 UTC")]
    asgs = [_asg(unit="SET-C201", asg_id="1", profile="10", a_id="111",
                 a_name="Ann", a_start="2026-11-01"),
            _asg(unit="SET-C201", asg_id="2", profile="10", a_id="111",
                 a_name="Ann", a_start="2026-11-15")]
    flags = flag_tolls(tolls, asgs, 90, NOW)
    assert len(flags) == 1