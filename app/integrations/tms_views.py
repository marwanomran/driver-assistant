"""Spotter TMS — compact views + payload slimming (pure helpers).

Split out of the original `app/spotter.py` per docs/refactor/analysis/
04-integrations.md §4:277 — the pure view/slim half of the baseline module
(lines 92–367): date coercion, the statement/PO field whitelists and their
slimmers, the per-entity compact views, the `_VIEWS` whitelist map,
`view_fields`, and the client-side row filter. Everything here is pure over
plain dicts — no db, no httpx, no side effects — so importing it never pulls
app state. `app/spotter.py` re-exports these names at the original module
path as the same objects.
"""
from __future__ import annotations

import time
from datetime import date
from typing import Any


def _today() -> date:
    return date.today()


def _d(value: Any, default: date) -> str:
    """Coerce a date-ish value to ISO yyyy-mm-dd; fall back to the default."""
    if not value:
        return default.isoformat()
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            tt = time.strptime(s, fmt)
            return f"{tt.tm_year:04d}-{tt.tm_mon:02d}-{tt.tm_mday:02d}"
        except ValueError:
            continue
    return default.isoformat()


# Fields kept from a driver-payroll-history statement record — the money
# lines an AI/user asks about (pay, PO deductions, insurance, escrow, fuel,
# balance) plus identity and the stub PDF path. Everything else (per-load
# semicolon strings, signed URLs, RTSS) is dropped to keep results small.
_STATEMENT_FIELDS = (
    "id", "payDate", "payStart", "payEnd", "driverName", "driverId",
    "contractType", "contract", "status",
    "totalGross", "grossPay", "netPay", "loaded", "dh",
    "fuelUsed", "tolls", "transactionsFee",
    "poIds", "poItems", "poDate", "poAmount", "poCompanyPay",
    "poDeductions", "poDeductionsList", "poSettle", "poSlackLinks",
    "occIns", "escrowDeduct", "escrowPaid", "cadvFee",
    "truckWkly", "trailerWeeklyProrated", "maintenanceFundDeduct",
    "customAdjustments", "customCharges", "customCredits",
    "balance", "balanceSettle", "other", "otherNotes",
    "emailStatus", "emailSentAt", "stub", "driverStub",
    "trucksUsed", "trailersUsed",
)


def _slim_statement(rec: dict) -> dict:
    """Statement record -> compact dict (None/empty values dropped)."""
    return {k: rec.get(k) for k in _STATEMENT_FIELDS
            if rec.get(k) is not None and rec.get(k) != ""}


# Fields kept from a po-items record — what was charged, why, by whom, and
# whether it is settled. contractId/driverName are lifted from the nested
# contract object; notesRemarks (the posted summary) is kept as-is.
_PO_FIELDS = (
    "id", "charges", "amount", "deductionAmount", "description",
    "transactionDate", "createdDt", "expenseType", "expenseReason",
    "vendor", "unitId", "paymentType", "authorized", "invoiceNotes",
    "notesRemarks", "slackLink", "driverSlackLink",
    "reconciled", "reconciledAt", "reconciledBy",
    "reviewed", "reviewedBy", "saveStatus", "weekNum", "dataEntry",
)


def _slim_po(item: dict) -> dict:
    """PO item -> compact dict; None/empty values dropped."""
    out = {k: item.get(k) for k in _PO_FIELDS
           if item.get(k) is not None and item.get(k) != ""}
    c = item.get("contract") or {}
    out["contractId"] = c.get("contractId")
    out["driverName"] = c.get("driverName")
    return out


# ------------------------------------------------------- compact views (P1)
# Raw Spotter rows carry 46-605 fields, so a "find one value" lookup that
# returns whole rows burns thousands of tokens. Each view projects a row down
# to a small fixed set of identity/status fields; the dict's keys are exactly
# that entity's `fields` whitelist. Views always return every key (values may
# be None) so the whitelist is stable; callers drop empties for compact lists.

def _nested(row: dict, key: str) -> dict:
    v = row.get(key)
    return v if isinstance(v, dict) else {}


def driver_view(row: dict) -> dict:
    """driver-profiles row -> identity view. truck/trailer are nested unitIds."""
    truck = _nested(row, "truck")
    trailer = _nested(row, "trailer")
    score = _nested(row, "safetyScore")
    return {
        "driverId": row.get("id"),
        "name": row.get("fullName") or row.get("fixedName"),
        "number": row.get("number"),
        "status": row.get("status"),
        "assignmentStatus": row.get("assignmentStatus"),
        "contractType": row.get("contractType") or row.get("leadContractType"),
        "company": row.get("company"),
        "truck": truck.get("unitId"),
        "trailer": trailer.get("unitId"),
        "team": row.get("teamName"),
        "phone": row.get("phone"),
        "city": row.get("city"),
        "state": row.get("state"),
        "safetyScore": score.get("latestSafetyScore"),
    }


def truck_view(row: dict) -> dict:
    """truck-profiles row -> identity view; unit number is truckProfile.unitId."""
    tp = _nested(row, "truckProfile")
    trailer = _nested(row, "trailer")
    return {
        "id": row.get("id"),
        "unitId": tp.get("unitId"),
        "make": tp.get("make"),
        "model": tp.get("model"),
        "year": tp.get("year"),
        "equipmentType": tp.get("equipmentType"),
        "status": row.get("status"),
        "teamName": row.get("teamName"),
        "driverA": _nested(row, "driverA").get("fixedName")
                   or _nested(row, "driverA").get("fullName"),
        "driverB": _nested(row, "driverB").get("fixedName")
                   or _nested(row, "driverB").get("fullName"),
        "trailerUnitId": trailer.get("unitId"),
    }


def trailer_view(row: dict) -> dict:
    """trailer-profiles row -> identity view; unit number is trailerProfile.unitId."""
    tp = _nested(row, "trailerProfile")
    return {
        "id": row.get("id"),
        "unitId": tp.get("unitId"),
        "equipmentType": tp.get("equipmentType"),
        "make": tp.get("make"),
        "model": tp.get("model"),
        "year": tp.get("year"),
        "status": row.get("status"),
    }


def assignment_view(row: dict) -> dict:
    """equipment-assignment row -> identity view (who is on which unit)."""
    return {
        "unitId": row.get("unitId"),
        "trailerUnitId": row.get("trailerUnitId"),
        "driverA": row.get("driverAFullName"),
        "driverB": row.get("driverBFullName"),
        "truckStatus": row.get("truckStatus"),
        "trailerStatus": row.get("trailerStatus"),
        "status": row.get("status"),
        "currentLocation": row.get("currentLocation"),
        "availableLocation": row.get("availableLocation"),
        "daysInStatus": row.get("daysInStatus"),
    }


def load_view(row: dict) -> dict:
    """loads row -> identity view; driver/unit/origin come from loadTrips[0]."""
    trips = row.get("loadTrips")
    trip = trips[0] if isinstance(trips, list) and trips and isinstance(trips[0], dict) else {}
    stops = trip.get("tripStops")
    origin = stops[0].get("city") if isinstance(stops, list) and stops and isinstance(stops[0], dict) else None
    dest = stops[-1].get("city") if isinstance(stops, list) and stops and isinstance(stops[-1], dict) else None
    price = trip.get("price")
    if price is None:
        price = row.get("carrierTotal")
    return {
        "loadId": row.get("id"),
        "status": row.get("status"),
        "price": price,
        "driverA": trip.get("driverA"),
        "driverB": trip.get("driverB"),
        "truck": trip.get("truck"),
        "trailer": trip.get("trailer"),
        "origin": origin,
        "destination": dest,
        "puDatetime": trip.get("puDatetime"),
        "doDatetime": trip.get("doDatetime"),
        "brokerageId": row.get("brokerageId"),
    }


def toll_view(row: dict) -> dict:
    """tolls row -> the few fields a lookup cares about."""
    return {
        "id": row.get("id"),
        "amount": row.get("amount"),
        "plaza": row.get("plaza"),
        "state": row.get("state"),
        "agency": row.get("agency"),
        "driverName": row.get("driverName"),
        "licensePlate": row.get("licensePlate"),
        "postingDt": row.get("postingDt"),
        "attribution": row.get("attribution"),
        "direction": row.get("direction"),
        "lane": row.get("lane"),
    }


def adjustment_view(row: dict) -> dict:
    """payroll-adjustments row -> the money/identity fields."""
    return {
        "id": row.get("id"),
        "amount": row.get("amount"),
        "concept": row.get("concept"),
        "adjustmentType": row.get("adjustmentType"),
        "driverName": row.get("driverName"),
        "payDate": row.get("payDate"),
        "franchiseName": row.get("franchiseName"),
        "addedBy": row.get("addedBy"),
        "contractId": row.get("contractId"),
        "poId": row.get("poId"),
    }


def po_view(item: dict) -> dict:
    """po-items row -> fixed-key identity view (contract driver lifted out)."""
    c = _nested(item, "contract")
    return {
        "id": item.get("id"),
        "charges": item.get("charges"),
        "amount": item.get("amount"),
        "deductionAmount": item.get("deductionAmount"),
        "description": item.get("description"),
        "expenseType": item.get("expenseType"),
        "vendor": item.get("vendor"),
        "unitId": item.get("unitId"),
        "driverName": c.get("driverName"),
        "contractId": c.get("contractId"),
        "reconciled": item.get("reconciled"),
        "saveStatus": item.get("saveStatus"),
        "transactionDate": item.get("transactionDate"),
    }


# entity -> compact view. Keys are the `fields` whitelist for that entity.
_VIEWS = {
    "drivers": driver_view,
    "trucks": truck_view,
    "trailers": trailer_view,
    "assignments": assignment_view,
    "loads": load_view,
    "tolls": toll_view,
    "adjustments": adjustment_view,
    "po": po_view,
}


def view_fields(entity: str) -> tuple[str, ...]:
    """Allowed `fields` whitelist for an entity (its compact-view keys)."""
    fn = _VIEWS.get(str(entity or "").strip().lower())
    return tuple(fn({}).keys()) if fn else ()


def _contains(value: Any, needle: str, depth: int = 0) -> bool:
    """Recursive case-insensitive substring test. Bounded depth/list size so a
    600-field assignment row can't blow up cost. Nested unit numbers (e.g.
    truckProfile.unitId) are found, not just top-level scalars."""
    if depth > 4:
        return False
    if isinstance(value, str):
        return needle in value.lower()
    if isinstance(value, bool):
        return needle in str(value).lower()
    if isinstance(value, (int, float)):
        return needle in str(value).lower()
    if isinstance(value, dict):
        return any(_contains(v, needle, depth + 1) for v in value.values())
    if isinstance(value, list):
        return any(_contains(v, needle, depth + 1) for v in value[:20])
    return False


def row_matches(row: dict, needle: str) -> bool:
    """Case-insensitive substring match of needle against any value in row
    (nested structures included). Empty needle matches everything."""
    if not needle:
        return True
    return _contains(row, str(needle).lower())
