"""Tests for the Spotter TMS connector (v3.36 suite + v3.37 statement/PO
additions).

Covers the pure logic of app/spotter.py (date coercion, statement/PO slimming)
and app/mcp_server.py (output trimming), plus session-gating, company
resolution and the driver->contract/statement/PO flow against a fake client
— no network involved.

Run: python -m pytest tests/test_spotter.py -q  (or: python tests/test_spotter.py)
"""
import asyncio
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import — nothing touches the real vault/DB.
_tmp = tempfile.mkdtemp(prefix="da_spotter_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402

db.init_db()

from app import spotter  # noqa: E402
from app.mcp_server import _clip, _scalar_view  # noqa: E402
from app.spotter import SpotterClient, SpotterError, _d  # noqa: E402
from datetime import date  # noqa: E402


# ---------------------------------------------------------------- date helper

def test_d_passthrough_iso():
    assert _d("2026-12-19", date(2026, 1, 1)) == "2026-12-19"


def test_d_us_format():
    assert _d("12/19/2026", date(2026, 1, 1)) == "2026-12-19"


def test_d_empty_and_garbage_fall_back():
    d = date(2026, 3, 1)
    assert _d("", d) == "2026-03-01"
    assert _d(None, d) == "2026-03-01"
    assert _d("not-a-date", d) == "2026-03-01"


# ---------------------------------------------------------------- trimming

def test_scalar_view_keeps_scalars_drops_nesting():
    out = _scalar_view({"a": 1, "b": "x" * 300, "c": {"nested": 1},
                        "d": [1, 2, 3], "e": None})
    assert out["a"] == 1
    assert out["b"].endswith("…") and len(out["b"]) <= 161
    assert out["e"] is None
    # nested dicts/lists are dropped from row views (detail tools give full data)
    assert "c" not in out
    assert "d" not in out


def test_clip_limits_rows():
    rows = [{"id": i} for i in range(200)]
    assert len(_clip(rows, 25)) == 25
    assert len(_clip(rows, 500)) == 100  # hard cap


# ---------------------------------------------------------------- session gate

def test_status_without_session():
    client = SpotterClient()
    assert not client.configured()
    out = asyncio.run(client.status())
    assert out["ok"] is False
    assert out["configured"] is False


def test_request_without_token_raises():
    client = SpotterClient()
    try:
        asyncio.run(client.get("api/user/"))
    except SpotterError as e:
        assert "no Spotter session" in str(e)
    else:
        raise AssertionError("expected SpotterError")


# ---------------------------------------------------------------- company resolution

class FakeClient(SpotterClient):
    """Overrides the network layer: records posts, serves fake user data."""

    def __init__(self, companies):
        super().__init__()
        self._companies = companies
        self.posts: list[tuple[str, dict]] = []
        self.current = {"id": companies[0]["id"], "name": companies[0]["name"]}

    async def user(self):
        return {"companies": self._companies, "currentCompany": self.current}

    async def post(self, path, json_body=None):
        self.posts.append((path, json_body or {}))
        if path == "api/v0.0.2/users/switch/":
            cid = (json_body or {}).get("companyId")
            match = next((c for c in self._companies if c["id"] == cid), None)
            if match:
                self.current = match
        return {"status": "ok"}


COMPANIES = [{"id": 2, "name": "AmongUs"}, {"id": 3, "name": "EB Infinity"},
             {"id": 22, "name": "Chaura"}]


def test_switch_by_exact_name():
    c = FakeClient(COMPANIES)
    out = asyncio.run(c.switch_company("chaura"))
    assert out["switched_to"] == {"id": 22, "name": "Chaura"}
    assert c.posts[-1] == ("api/v0.0.2/users/switch/", {"companyId": 22})


def test_switch_by_substring_and_id():
    c = FakeClient(COMPANIES)
    out = asyncio.run(c.switch_company("infinity"))
    assert out["switched_to"]["id"] == 3
    out2 = asyncio.run(c.switch_company("2"))
    assert out2["switched_to"]["id"] == 2


def test_switch_unknown_company_raises():
    c = FakeClient(COMPANIES)
    try:
        asyncio.run(c.switch_company("Nowhere"))
    except SpotterError as e:
        assert "company not found" in str(e)
    else:
        raise AssertionError("expected SpotterError")


# ---------------------------------------------------------------- slimming

def test_slim_statement_keeps_money_fields_and_drops_none():
    rec = {"id": 87108, "payDate": "2026-12-17", "netPay": 1041.25,
           "grossPay": 1260.0, "poDeductions": 568.75, "poIds": "124296",
           "poItems": "replaced passenger side mirror cover",
           "stub": "payroll/2026-12-17/x.pdf", "emailStatus": None,
           "notes": "x" * 500, "balance": 0.0}
    out = spotter._slim_statement(rec)
    assert out["netPay"] == 1041.25
    assert out["poIds"] == "124296"
    assert out["stub"].endswith(".pdf")
    assert out["balance"] == 0.0          # zero stays — it is a real answer
    assert "notes" not in out             # not a kept field
    assert "emailStatus" not in out       # None dropped


def test_slim_po_lifts_contract_and_drops_empty():
    item = {"id": 126580, "amount": 250.0, "deductionAmount": 250.0,
            "charges": "Deduction", "description": "Thanksgiving bonus",
            "vendor": "", "reconciled": False,
            "contract": {"contractId": 5161, "driverName": "Gwendolyn Sims"}}
    out = spotter._slim_po(item)
    assert out["deductionAmount"] == 250.0
    assert out["contractId"] == 5161
    assert out["driverName"] == "Gwendolyn Sims"
    assert out["reconciled"] is False
    assert "vendor" not in out            # empty dropped


# ------------------------------------------------- driver / statement flow

class FakePayrollClient(SpotterClient):
    """Serves fake payroll-contracts / dates / history / po-items rows."""

    def __init__(self, contracts, dates, history, po_rows):
        super().__init__()
        self._contracts = contracts
        self._dates = dates
        self._history = history       # payDate -> record
        self._po = po_rows

    async def get(self, path, params=None):
        if path == "api/payroll-contracts/":
            return {"contracts": self._contracts}
        if path == "api/payroll-history-dates/":
            return {"payrollHistories": self._dates}
        if path == "api/driver-payroll-history/":
            d = (params or {}).get("payDate")
            return {"history": [self._history[d]] if d in self._history else []}
        if path == "api/v0.0.2/po-items/":
            return {"count": len(self._po), "results": self._po}
        raise AssertionError(f"unexpected path: {path}")


CONTRACTS = [
    {"contractId": 5161, "driverId": 25353, "driverName": "Gwendolyn Sims",
     "contractType": "TPOG", "status": ":active", "contract": 0.21,
     "truck": "SET-C201", "trailer": None,
     "contractStart": "2026-04-14", "contractEnd": None, "payDelayWks": 1},
    {"contractId": 9999, "driverId": 1, "driverName": "Somebody Else",
     "contractType": "TPOG", "status": ":active", "contract": 0.2,
     "truck": "TRK-X", "trailer": None,
     "contractStart": "2026-01-01", "contractEnd": None, "payDelayWks": 1},
]

HISTORY = {
    "2025-12-11": {"id": 1, "payDate": "2025-12-11", "netPay": 900.0,
                   "poIds": "", "poDeductions": 0.0},
    "2025-12-18": {"id": 2, "payDate": "2025-12-18", "netPay": 1041.25,
                   "poIds": "124296", "poDeductions": 568.75},
}

PO_ROWS = [
    {"id": 124296, "driver": 25353, "amount": 4189.31,
     "deductionAmount": 568.75, "charges": "Deduction",
     "description": "mirror cover",
     "contract": {"contractId": 5161, "driverName": "Gwendolyn Sims"}},
    {"id": 999, "driver": 1, "amount": 100.0, "deductionAmount": 100.0,
     "charges": "Deduction", "description": "other driver",
     "contract": {"contractId": 9999, "driverName": "Somebody Else"}},
]


def test_find_driver_substring_and_case():
    c = FakePayrollClient(CONTRACTS, [], HISTORY, PO_ROWS)
    rows = asyncio.run(c.find_driver("gwendolyn"))
    assert [r["contractId"] for r in rows] == [5161]
    assert asyncio.run(c.find_driver("nobody")) == []


def test_find_driver_empty_name_raises():
    c = FakePayrollClient(CONTRACTS, [], HISTORY, PO_ROWS)
    try:
        asyncio.run(c.find_driver(""))
    except SpotterError:
        pass
    else:
        raise AssertionError("expected SpotterError")


def test_statement_for_contract_none_when_missing():
    c = FakePayrollClient(CONTRACTS, [], HISTORY, PO_ROWS)
    assert asyncio.run(c.statement_for_contract(5161, "2025-12-25")) is None


def test_recent_statements_newest_first_existing_only():
    c = FakePayrollClient(CONTRACTS, ["2025-11-27", "2025-12-11",
                                      "2025-12-18"], HISTORY, PO_ROWS)
    out = asyncio.run(c.recent_statements(5161, limit=4))
    assert [s["payDate"] for s in out] == ["2025-12-18", "2025-12-11"]
    assert out[0]["netPay"] == 1041.25


def test_po_for_driver_filters_by_driver():
    c = FakePayrollClient(CONTRACTS, [], HISTORY, PO_ROWS)
    out = asyncio.run(c.po_for_driver("gwendolyn", "2025-12-01", "2025-12-31"))
    assert [i["id"] for i in out["items"]] == [124296]
    assert out["items"][0]["contractId"] == 5161


# ------------------------------------------------- Ask AI handler wiring

def test_tool_spotter_statement_resolves_driver(monkeypatch):
    """The Ask AI statement tool resolves driver -> contract -> record."""
    from app import knowledge_agent
    fake = FakePayrollClient(CONTRACTS, ["2025-12-18"], HISTORY, PO_ROWS)
    monkeypatch.setattr(knowledge_agent.spotter, "SpotterClient",
                        lambda *a, **k: fake)
    out = asyncio.run(knowledge_agent._tool_spotter_statement(
        {"driver": "gwendolyn", "pay_date": "2025-12-18"}))
    assert out["ok"] is True
    assert out["contract"]["contractId"] == 5161
    assert out["statement"]["payDate"] == "2025-12-18"
    assert out["statement"]["poDeductions"] == 568.75


def test_tool_spotter_statement_unknown_driver(monkeypatch):
    from app import knowledge_agent
    fake = FakePayrollClient(CONTRACTS, [], HISTORY, PO_ROWS)
    monkeypatch.setattr(knowledge_agent.spotter, "SpotterClient",
                        lambda *a, **k: fake)
    out = asyncio.run(knowledge_agent._tool_spotter_statement(
        {"driver": "nobody", "pay_date": "2025-12-18"}))
    assert out["ok"] is False
    assert "no Spotter contract" in out["error"]


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
