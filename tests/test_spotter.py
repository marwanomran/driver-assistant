"""Tests for the Spotter TMS connector (v3.36 suite).

Covers the pure logic of app/spotter.py (date coercion) and app/mcp_server.py
(output trimming), plus session-gating and company resolution against a fake
client — no network involved.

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


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
