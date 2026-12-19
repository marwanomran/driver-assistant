"""Spotter TMS connector — API client plus the site's navigation knowledge.

Everything the AI needs to search the Spotter TMS site (https://tms.spotter.ai)
without driving the browser lives here. The SPA is a React app; every page is
just a view over REST calls to https://fleetmanager.spotter.ai, so the tools
query the API directly — faster and more reliable than UI scraping.

SITE MAP (sidebar tab -> URL -> API -> what you find there)
    Accounting  /accounting   (dashboard only; deep links under P&L settings)
    Fuel        /fuel         GET api/v0.0.2/fuel/            fuel/DEF transactions:
                              GET api/vehicle-distance-travelled/  amount, quantity,
                      |      provider, location, driver, truck, fraud status
    Payroll     /payroll      GET api/payroll-adjustments/    pay adjustments: amount,
              | tabs: Adjustments, Calculator, Stubs   ?startDate&endDate   concept,
                      |                                    driverName, payDate, franchise
               | Stubs tab:  GET api/payroll-history-dates/    every pay date (Thursdays)
               |             GET api/payroll-contracts/        driver -> contractId
               |             GET api/driver-payroll-history/   (?contractId&payDate) one
               |             statement/stub per driver+date: grossPay, netPay,
               |             poDeductions/poIds/poItems, escrow, fuel, balance,
               |             emailStatus, stub PDF path
    PO          /po           GET api/v0.0.2/po-items/        purchase-order style items:
                              ?start_date&end_date&page&       contract, invoice, unit,
                              page_size&save_status__iexact    children, reconciliation
    Tolls       /tolls        GET api/v0.0.2/tolls/           toll transactions: amount,
                              ?start_date&end_date            plaza, state, postingDt,
                                                              truck/driver attribution
    Assignments /assignments  GET api/v0.0.3/equipment-assignment/  live truck/trailer/
              | top tabs: Trucks, Drivers, Trailers (radios;  ?tab=drivers etc.)   driver
                      | pairing with status chips (OPERATING, IN SHOP, NO PTI, ...)
    History     /history      GET api/v0.0.2/change-logs/     audit trail: who changed
                              ?search=&page=&pageSize=        what (diff {field:{prev,new}}),
                                  &object_name=&user=&       module, action, timestamp
    Loads       /loads        GET api/v0.0.2/loads/           loads: brokerage, price,
                              ?start_date&end_date&page&      status, shipper/receiver
                              page_size&is_owned              trips, invoices, notes
    Profiles    /drivers /truck /trailer   GET api/v0.0.2/driver-profiles/  driver, truck
              (accordion: Drivers, Trailers, Trucks)          /truck-profiles/ and        and
                                                              /trailer-profiles/ profiles
                                                              (status__iin=ACTIVE,...)

AUTH
    Sign in:  POST api/token/  {"username": email, "password": ...}
              -> {"access": ..., "refresh": ...} or {"twoFactorRequired": true}
              or {"passwordChangeRequired": true, "changePasswordToken": ...}
    Refresh:  POST api/token/refresh/  {"refresh": ...}  -> new access token.
    Tokens live in SQLite settings (spotter_access_token / spotter_refresh_token),
    never in the repo. The client below refreshes automatically on 401.

COMPANY SWITCHING (multi-company account: AmongUs, EB Infinity, Chaura)
    Current context: GET api/user/ -> currentCompany {id, name}, companies[].
    Switch:        POST api/v0.0.2/users/switch/  {"companyId": <id>} -> {"status":"ok"}
                   (the SPA then refetches the user and reloads the page; API
                   callers just re-fetch api/user/ afterwards).
    In the UI the switcher is the "Select Company" modal: click the company
    logo at the top of the sidebar, pick a company in the combobox (switch is
    immediate and the modal closes with a page reload). To dismiss WITHOUT
    switching, click the X (MuiModalClose-root) — the Escape key does NOT
    close that modal.

LOAD-WAIT STRATEGY (the site can be slow; pages load data progressively)
    API side: every request here uses a 30s timeout and retries once on
    timeout/connection errors; 401 triggers one refresh-and-retry. Call
    spotter_status() first when unsure the session is alive — it reports
    latency and token age.
    Browser side (if ever automating the UI): navigate, then wait for the
    network to settle (no in-flight XHR for ~2.5s) before reading; tables
    paginate at 100 rows and show "1-N of total" at the bottom.
"""
from __future__ import annotations

import time
from datetime import date, timedelta
from typing import Any, Optional

import httpx

from . import db

BASE_URL = "https://fleetmanager.spotter.ai"
TIMEOUT_S = 30.0
RETRIES = 1  # one retry on timeout/connection errors (site can be slow)

# Known company ids on this account (resolved dynamically by name at runtime).
COMPANY_IDS_HINT = {"AmongUs": 2, "EB Infinity": 3, "Chaura": 22}


class SpotterError(Exception):
    """Any Spotter failure, with a message safe to show to the AI/user."""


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


class SpotterClient:
    """Async REST client for the Spotter TMS API.

    Reads the access/refresh tokens from app settings on every call, so the
    tokens can be rotated (spotter_login) without restarting anything.
    """

    def __init__(self, timeout: float = TIMEOUT_S) -> None:
        self.timeout = timeout

    # ------------------------------------------------------------- tokens

    @staticmethod
    def _tokens() -> tuple[str, str]:
        access = str(db.get_setting("spotter_access_token", "") or "")
        refresh = str(db.get_setting("spotter_refresh_token", "") or "")
        return access, refresh

    @staticmethod
    def save_tokens(access: str, refresh: str = "", email: str = "") -> None:
        if access:
            db.set_setting("spotter_access_token", access)
        if refresh:
            db.set_setting("spotter_refresh_token", refresh)
        if email:
            db.set_setting("spotter_email", email)

    def configured(self) -> bool:
        access, _ = self._tokens()
        return bool(access)

    async def _refresh(self) -> bool:
        """Exchange the refresh token for a new access token. True on success."""
        _, refresh = self._tokens()
        if not refresh:
            return False
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as cli:
                r = await cli.post(f"{BASE_URL}/api/token/refresh/",
                                   json={"refresh": refresh})
        except httpx.HTTPError:
            return False
        if r.status_code != 200:
            return False
        try:
            body = r.json()
        except Exception:
            return False
        access = body.get("access") or ""
        if not access:
            return False
        self.save_tokens(access, body.get("refresh") or refresh)
        return True

    async def login(self, email: str, password: str) -> dict[str, Any]:
        """Sign in via the API and store the tokens. Returns the raw outcome.

        twoFactorRequired / passwordChangeRequired come back from the API and
        are surfaced to the caller (the site may demand a 2FA code or a
        password change before issuing tokens).
        """
        email = str(email or "").strip()
        password = str(password or "")
        if not email or not password:
            raise SpotterError("email and password are required")
        async with httpx.AsyncClient(timeout=self.timeout) as cli:
            r = await cli.post(f"{BASE_URL}/api/token/",
                               json={"username": email, "password": password})
        try:
            body = r.json()
        except Exception:
            raise SpotterError(f"login failed (HTTP {r.status_code})")
        if body.get("twoFactorRequired"):
            return {"ok": False, "twoFactorRequired": True,
                    "detail": "the account requires a 2FA code — complete sign-in "
                              "in the browser and re-seed the token"}
        if body.get("passwordChangeRequired"):
            return {"ok": False, "passwordChangeRequired": True,
                    "detail": "the account requires a password change first"}
        access = body.get("access") or ""
        if not access:
            raise SpotterError(body.get("detail") or
                               f"login failed (HTTP {r.status_code})")
        self.save_tokens(access, body.get("refresh") or "", email)
        return {"ok": True, "email": email}

    # ----------------------------------------------------------- requests

    async def _request(self, method: str, path: str,
                       params: Optional[dict] = None,
                       json_body: Optional[dict] = None) -> Any:
        """One API call with auth, auto-refresh on 401 and slow-site retry."""
        access, _ = self._tokens()
        if not access:
            raise SpotterError(
                "no Spotter session stored — run spotter_login or seed "
                "spotter_access_token/spotter_refresh_token settings")
        last_err: Optional[Exception] = None
        for attempt in range(RETRIES + 1):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as cli:
                    r = await cli.request(method, f"{BASE_URL}/{path.lstrip('/')}",
                                          params=params, json=json_body,
                                          headers={"Authorization": f"Bearer {access}",
                                                   "Content-Type": "application/json"})
            except (httpx.TimeoutException, httpx.ConnectError) as e:
                last_err = e
                if attempt < RETRIES:
                    time.sleep(1.5)
                    continue
                raise SpotterError(
                    f"Spotter API unreachable after {RETRIES + 1} attempts "
                    f"({type(e).__name__}) — the site may be loading or down")
            if r.status_code == 401:
                if await self._refresh():
                    access, _ = self._tokens()
                    continue  # retry with the new token (falls through loop end)
                raise SpotterError("Spotter session expired and refresh failed — "
                                   "run spotter_login again")
            if r.status_code >= 400:
                detail = ""
                try:
                    detail = (r.json() or {}).get("detail", "")
                except Exception:
                    pass
                raise SpotterError(f"HTTP {r.status_code} on {path}: {detail or 'error'}")
            try:
                return r.json()
            except Exception:
                return None
        raise SpotterError(str(last_err or "request failed"))

    async def get(self, path: str, params: Optional[dict] = None) -> Any:
        return await self._request("GET", path, params=params)

    async def post(self, path: str, json_body: Optional[dict] = None) -> Any:
        return await self._request("POST", path, json_body=json_body or {})

    # ------------------------------------------------------------- user/co

    async def user(self) -> dict[str, Any]:
        u = await self.get("api/user/")
        if not isinstance(u, dict):
            raise SpotterError("api/user/ returned an unexpected shape")
        return u

    async def companies(self) -> list[dict[str, Any]]:
        u = await self.user()
        out = []
        for c in u.get("companies") or []:
            out.append({"id": c.get("id"), "name": c.get("name")})
        return out

    async def switch_company(self, company: str | int) -> dict[str, Any]:
        """Switch the active company by name (case-insensitive, substring ok)
        or numeric id. Verifies the switch by re-reading api/user/."""
        companies = await self.companies()
        target: Optional[dict] = None
        key = str(company).strip()
        if key.isdigit():
            target = next((c for c in companies if str(c.get("id")) == key), None)
        else:
            low = key.lower()
            target = next((c for c in companies
                           if str(c.get("name", "")).lower() == low), None)
            if target is None:
                matches = [c for c in companies if low in str(c.get("name", "")).lower()]
                if len(matches) == 1:
                    target = matches[0]
        if target is None:
            raise SpotterError(f"company not found: {company} "
                               f"(known: {', '.join(c['name'] for c in companies)})")
        await self.post("api/v0.0.2/users/switch/", {"companyId": target["id"]})
        u = await self.user()
        now = u.get("currentCompany") or {}
        return {"ok": True, "switched_to": {"id": now.get("id"), "name": now.get("name")},
                "note": "API context switched; the browser UI needs a page reload "
                        "to reflect it"}

    # -------------------------------------------------------------- data

    async def search_loads(self, start_date: str = "", end_date: str = "",
                           status: str = "", driver: str = "",
                           page: int = 1, page_size: int = 50,
                           is_owned: str = "", search: str = "") -> dict[str, Any]:
        """Load list (Loads page). Date window defaults to the last 14 days,
        mirroring the page default. `search` and `status` are passed to the API
        (server-side); `driver` is a client-side substring filter. Both filters
        combine, so a lookup stays one small call."""
        end = _d(end_date, _today())
        start = _d(start_date, _today() - timedelta(days=13))
        params: dict[str, Any] = {"start_date": start, "end_date": end,
                                  "page": max(1, int(page)),
                                  "page_size": max(1, min(int(page_size), 100))}
        if is_owned:
            params["is_owned"] = is_owned
        if status:
            params["status__iin"] = status
        if search:
            params["search"] = search
        data = await self.get("api/v0.0.2/loads/", params=params)
        rows = data.get("results") if isinstance(data, dict) else data
        rows = rows or []
        if driver:
            needle = driver.lower()
            rows = [r for r in rows
                    if needle in str(r.get("driver", "")).lower()
                    or any(needle in str(t.get("driver", "")).lower()
                           for t in (r.get("loadTrips") or []) if isinstance(t, dict))]
        return {"count": data.get("count") if isinstance(data, dict) else len(rows),
                "returned": len(rows), "loads": rows}

    async def get_load(self, load_id: str | int) -> dict[str, Any]:
        load = await self.get(f"api/v0.0.2/loads/{int(load_id)}/")
        if not isinstance(load, dict) or not load.get("id"):
            raise SpotterError(f"load not found: {load_id}")
        return load

    async def list_profiles(self, kind: str = "drivers", status: str = "",
                            page_size: int = 50, search: str = "") -> dict[str, Any]:
        """Profiles page data. kind: drivers | trucks | trailers.
        Default status mirrors each page (drivers ACTIVE+PRE-HIRE, trucks
        ACTIVE). `search` is passed to the API (all three kinds filter
        server-side) AND re-applied client-side as a fallback, so a one-value
        lookup stays a single small call even if the API ignores the filter."""
        kind = str(kind or "").strip().lower()
        paths = {"drivers": "api/v0.0.2/driver-profiles/",
                 "trucks": "api/v0.0.2/truck-profiles/",
                 "trailers": "api/v0.0.2/trailer-profiles/"}
        if kind not in paths:
            raise SpotterError(f"unknown kind {kind!r} (drivers|trucks|trailers)")
        params: dict[str, Any] = {"page": 1,
                                  "page_size": max(1, min(int(page_size), 100))}
        if status:
            params["status__iin"] = status
        elif kind == "drivers":
            params["status__iin"] = "ACTIVE,PRE-HIRE"
        elif kind == "trucks":
            params["status__iin"] = "ACTIVE"
        if search:
            params["search"] = search
        data = await self.get(paths[kind], params=params)
        rows = data.get("results") if isinstance(data, dict) else data
        rows = rows or []
        if search:
            rows = [r for r in rows if row_matches(r, search)]
        return {"count": data.get("count") if isinstance(data, dict) else len(rows),
                "returned": len(rows), "profiles": rows}

    async def assignments(self, search: str = "", limit: int = 100) -> dict[str, Any]:
        """Equipment-assignment page data (who is on which unit). The endpoint
        has NO server-side filter, so `search` is applied client-side over a
        bounded page walk. Returns identity-view-ready rows."""
        data = await self.get("api/v0.0.3/equipment-assignment/")
        rows = data if isinstance(data, list) else (data.get("results") or [])
        rows = [r for r in rows if isinstance(r, dict)]
        if search:
            rows = [r for r in rows if row_matches(r, search)]
        return {"count": len(rows),
                "returned": min(len(rows), max(1, min(int(limit or 100), 100))),
                "assignments": rows[:max(1, min(int(limit or 100), 100))]}

    async def fuel_summary(self, start_date: str = "", end_date: str = "") -> dict[str, Any]:
        """Fuel page numbers: transactions grouped by item (FUEL/DEF/...) plus
        miles travelled, mirroring the page's Spend chart totals."""
        end = _d(end_date, _today())
        start = _d(start_date, _today() - timedelta(days=30))
        txns = await self.get("api/v0.0.2/fuel/",
                              params={"start_date": start, "end_date": end})
        txns = txns if isinstance(txns, list) else []
        groups: dict[str, dict[str, float]] = {}
        total_spend = 0.0
        for t in txns:
            item = str(t.get("item") or "OTHER").upper()
            amount = float(t.get("amount") or 0)
            qty = float(t.get("quantity") or 0)
            g = groups.setdefault(item, {"spend": 0.0, "quantity": 0.0, "count": 0})
            g["spend"] += amount
            g["quantity"] += qty
            g["count"] += 1
            total_spend += amount
        miles = 0.0
        try:
            vd = await self.get("api/vehicle-distance-travelled/",
                                params={"start_date": start, "end_date": end})
            if isinstance(vd, list) and vd:
                miles = float(vd[0].get("miles") or vd[0].get("distance") or 0)
            elif isinstance(vd, dict):
                miles = float(vd.get("miles") or vd.get("distance") or 0)
        except SpotterError:
            pass  # distance is a nice-to-have; never fail the summary over it
        return {"start_date": start, "end_date": end,
                "transaction_count": len(txns),
                "total_spend": round(total_spend, 2),
                "total_miles": miles,
                "by_item": groups}

    async def payroll_adjustments(self, start_date: str = "", end_date: str = "") -> dict[str, Any]:
        end = _d(end_date, _today())
        start = _d(start_date, _today() - timedelta(days=30))
        data = await self.get("api/payroll-adjustments/",
                              params={"startDate": start, "endDate": end})
        rows = (data or {}).get("adjustments") or []
        return {"start_date": start, "end_date": end,
                "current_pay_date": (data or {}).get("currentPayDate"),
                "count": len(rows), "adjustments": rows}

    async def tolls(self, start_date: str = "", end_date: str = "") -> dict[str, Any]:
        end = _d(end_date, _today())
        start = _d(start_date, _today() - timedelta(days=30))
        rows = await self.get("api/v0.0.2/tolls/",
                              params={"start_date": start, "end_date": end})
        rows = rows if isinstance(rows, list) else []
        total = sum(float(r.get("amount") or 0) for r in rows)
        return {"start_date": start, "end_date": end,
                "count": len(rows), "total_amount": round(total, 2),
                "tolls": rows}

    async def po_items(self, start_date: str = "", end_date: str = "",
                       save_status: str = "ACTIVE", page_size: int = 50,
                       search: str = "") -> dict[str, Any]:
        end = _d(end_date, _today())
        start = _d(start_date, _today() - timedelta(days=7))
        params: dict[str, Any] = {"start_date": start, "end_date": end,
                                  "page": 1,
                                  "page_size": max(1, min(int(page_size), 100))}
        if save_status:
            params["save_status__iexact"] = save_status
        data = await self.get("api/v0.0.2/po-items/", params=params)
        rows = data.get("results") if isinstance(data, dict) else data
        rows = rows or []
        if search:
            # po-items has no reliable server-side filter; match client-side.
            rows = [r for r in rows if row_matches(r, search)]
        return {"count": data.get("count") if isinstance(data, dict) else len(rows),
                "returned": len(rows), "items": rows}

    # ------------------------------------------------- payroll / statements

    async def payroll_dates(self) -> list[str]:
        """Every known pay date (Thursdays) — the Stubs tab date feed."""
        data = await self.get("api/payroll-history-dates/")
        rows = (data or {}).get("payrollHistories") or []
        return [str(d) for d in rows]

    async def payroll_contracts(self) -> list[dict[str, Any]]:
        """All contract rows for the current company, slimmed to the identity
        fields (driver -> contractId resolution). The endpoint answers
        {"contracts": [...]}."""
        data = await self.get("api/payroll-contracts/")
        rows = data.get("contracts") if isinstance(data, dict) else data
        rows = rows if isinstance(rows, list) else []
        out = []
        for r in rows:
            out.append({"contractId": r.get("contractId"),
                        "driverId": r.get("driverId"),
                        "driverName": r.get("driverName"),
                        "contractType": r.get("contractType"),
                        "status": r.get("status"),
                        "contract": r.get("contract"),
                        "truck": r.get("truckUnitId"),
                        "trailer": r.get("trailerUnitId"),
                        "contractStart": r.get("contractStart"),
                        "contractEnd": r.get("contractEnd"),
                        "payDelayWks": r.get("payDelayWks")})
        return out

    async def find_driver(self, name: str) -> list[dict[str, Any]]:
        """Contracts whose driverName contains `name` (case-insensitive
        substring). Empty list when the driver is unknown."""
        needle = str(name or "").strip().lower()
        if not needle:
            raise SpotterError("driver name is required")
        rows = await self.payroll_contracts()
        return [r for r in rows
                if needle in str(r.get("driverName") or "").lower()]

    async def _driver_payroll_history(self, contract_id: int,
                                      pay_date: str) -> Optional[dict]:
        data = await self.get("api/driver-payroll-history/",
                              params={"contractId": int(contract_id),
                                      "payDate": pay_date})
        rows = (data or {}).get("history") or []
        return rows[0] if rows else None

    async def statement_for_contract(self, contract_id: int | str,
                                     pay_date: str) -> Optional[dict]:
        """One slimmed statement (stub) for a contract + pay date, or None."""
        rec = await self._driver_payroll_history(int(contract_id),
                                                 _d(pay_date, _today()))
        return _slim_statement(rec) if rec else None

    async def recent_statements(self, contract_id: int | str,
                                limit: int = 4) -> list[dict]:
        """Slimmed statements for a contract over the most recent pay dates
        (newest first, at most `limit`; future dates are skipped)."""
        today = _today().isoformat()
        dates = [d for d in await self.payroll_dates() if d <= today]
        out: list[dict] = []
        for pay_date in reversed(dates[-8:]):
            rec = await self._driver_payroll_history(int(contract_id), pay_date)
            if rec:
                out.append(_slim_statement(rec))
            if len(out) >= limit:
                break
        return out

    async def po_for_driver(self, name: str, start_date: str = "",
                            end_date: str = "",
                            save_status: str = "") -> dict[str, Any]:
        """PO items charged to a driver (by name) in a date window. Contract
        ids are resolved from the driver's contracts; matching is on driverId
        or the item's contract driverName (substring)."""
        needle = str(name or "").strip().lower()
        if not needle:
            raise SpotterError("driver name is required")
        contracts = await self.payroll_contracts()
        driver_ids = {r.get("driverId") for r in contracts
                      if needle in str(r.get("driverName") or "").lower()}
        data = await self.po_items(start_date, end_date,
                                   save_status=save_status, page_size=100)
        items = []
        for it in data.get("items") or []:
            c = it.get("contract") or {}
            if (it.get("driver") in driver_ids
                    or needle in str(c.get("driverName") or "").lower()):
                items.append(_slim_po(it))
        return {"count": len(items), "items": items}

    async def change_logs(self, search: str = "", start_date: str = "",
                          end_date: str = "", page_size: int = 50) -> dict[str, Any]:
        """History page: who changed what, with {field: {prev, new}} diffs."""
        end = _d(end_date, _today())
        start = _d(start_date, _today() - timedelta(days=90))
        params: dict[str, Any] = {"page": 1, "pageSize": max(1, min(int(page_size), 100)),
                                  "created_dt__gte": f"{start}T00:00:00.000000-05:00",
                                  "created_dt__lte": f"{end}T23:59:59.999000-05:00"}
        if search:
            params["search"] = search
        data = await self.get("api/v0.0.2/change-logs/", params=params)
        rows = data.get("results") if isinstance(data, dict) else data
        return {"count": data.get("count") if isinstance(data, dict) else len(rows or []),
                "returned": len(rows or []), "entries": rows or []}

    # ------------------------------------------------------------ health

    async def status(self) -> dict[str, Any]:
        """Health check for the 'is the site reachable / is my session alive'
        question — measures latency and reports token age + current company."""
        if not self.configured():
            return {"ok": False, "configured": False,
                    "detail": "no Spotter session stored — run spotter_login"}
        t0 = time.monotonic()
        try:
            u = await self.user()
        except SpotterError as e:
            return {"ok": False, "configured": True, "detail": str(e),
                    "latency_ms": int((time.monotonic() - t0) * 1000)}
        cc = u.get("currentCompany") or {}
        return {"ok": True, "configured": True,
                "email": u.get("email"),
                "current_company": {"id": cc.get("id"), "name": cc.get("name")},
                "companies": [{"id": c.get("id"), "name": c.get("name")}
                              for c in (u.get("companies") or [])],
                "latency_ms": int((time.monotonic() - t0) * 1000)}
