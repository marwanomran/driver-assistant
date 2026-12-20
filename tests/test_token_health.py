"""Tests for credential-health alerts + the TMS (Spotter) login endpoints.

Exercises the real /api/spotter/* endpoints, server._check_token_health,
pipeline._alert_token_dead and db.has_unacked_alert in-process with stubbed
Spotter/Slack calls: no port, no network, no real credentials. Throwaway
DATA_DIR so the real settings DB is never touched.

Scenarios:
  A: db.has_unacked_alert — True while pending, False after ack
  B: GET /api/spotter/status — nothing stored -> ok/configured False
  C: POST /api/spotter/login guards — missing email/password -> 400
  D: login success (stub) — 200, access/refresh/email stored
  E: login 2FA outcome — surfaced as ok:false + twoFactorRequired
  F: SpotterError from login — 400 with the error message
  G: health sweep, nothing configured — all skipped, no alerts raised
  H: Spotter session expired — ONE 'spotter-session' alert, deduped on the
     next sweep; a healthy session raises nothing
  I: Slack token rejected (browser-session fallback) — ONE 'slack-token'
     alert, deduped; healthy auth raises nothing
  J: pipeline._alert_token_dead shares the 'slack-token' kind with the
     health sweep — whichever notices first wins, no duplicates

Run: python -m pytest tests/test_token_health.py -q  (or: python tests/test_token_health.py)
"""
import asyncio
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import.
_tmp = tempfile.mkdtemp(prefix="da_tok_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx

from app import db  # noqa: E402

db.init_db()

from app import server, slack_client, spotter  # noqa: E402
from app.pipeline import _alert_token_dead, pipeline  # noqa: E402


def _alerts_of(kind: str) -> list:
    return [a for a in db.list_alerts() if a["kind"] == kind]


async def _main():
    # Re-assert the schema for THIS test's DB regardless of import order in
    # combined runs: init_db is one-shot per process and some suites repoint
    # config.DB_PATH at import time. CREATE TABLE IF NOT EXISTS is idempotent,
    # so this is a no-op when the tables are already there.
    from app import config  # noqa: E402
    db._schema_done = False
    db.init_db(migrate=False)
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://127.0.0.1:8000") as client:
        # ---- A: dedup helper
        db.create_alert("probe", "t", "b")
        assert db.has_unacked_alert("probe"), "pending alert not detected"
        db.acknowledge_all_alerts()
        assert not db.has_unacked_alert("probe"), "acked alert still counts"
        print("A ok: has_unacked_alert tracks pending alerts only")

        # ---- B: status endpoint, nothing configured
        r = await client.get("/api/spotter/status")
        j = r.json()
        assert r.status_code == 200, r.status_code
        assert j["ok"] is False and j["configured"] is False, j
        assert j["email_stored"] == "", j
        print("B ok: status endpoint reports 'not configured' cleanly")

        # ---- C: login guards
        r = await client.post("/api/spotter/login", json={})
        assert r.status_code == 400, r.status_code
        r = await client.post("/api/spotter/login",
                              json={"email": "a@b.c", "password": ""})
        assert r.status_code == 400 and r.json()["ok"] is False, r.json()
        print("C ok: login endpoint refuses empty email/password")

        # ---- D: login success (stubbed API call)
        _real_login = spotter.SpotterClient.login

        async def ok_login(self, email, password):
            spotter.SpotterClient.save_tokens("acc-1", "ref-1", email)
            return {"ok": True, "email": email}

        spotter.SpotterClient.login = ok_login
        try:
            r = await client.post("/api/spotter/login",
                                  json={"email": "me@example.com",
                                        "password": "pw"})
            j = r.json()
            assert r.status_code == 200 and j["ok"], j
            assert db.get_setting("spotter_access_token") == "acc-1"
            assert db.get_setting("spotter_refresh_token") == "ref-1"
            assert db.get_setting("spotter_email") == "me@example.com"
        finally:
            spotter.SpotterClient.login = _real_login
        print("D ok: login stores fresh tokens + email")

        # ---- E: 2FA outcome surfaced, not hidden
        async def twofa_login(self, email, password):
            return {"ok": False, "twoFactorRequired": True,
                    "detail": "the account requires a 2FA code"}

        spotter.SpotterClient.login = twofa_login
        try:
            r = await client.post("/api/spotter/login",
                                  json={"email": "me@example.com",
                                        "password": "pw"})
            j = r.json()
            assert r.status_code == 200, r.status_code
            assert j["ok"] is False and j["twoFactorRequired"] is True, j
        finally:
            spotter.SpotterClient.login = _real_login
        print("E ok: 2FA outcome is surfaced to the caller")

        # ---- F: SpotterError -> 400
        async def boom_login(self, email, password):
            raise spotter.SpotterError("bad credentials")

        spotter.SpotterClient.login = boom_login
        try:
            r = await client.post("/api/spotter/login",
                                  json={"email": "a@b.c", "password": "x"})
            assert r.status_code == 400, r.status_code
            j = r.json()
            assert j["ok"] is False and "bad credentials" in j["error"], j
        finally:
            spotter.SpotterClient.login = _real_login
        print("F ok: SpotterError becomes a 400 with the message")

        # ---- G: health sweep with nothing configured
        db.set_setting("spotter_access_token", "")
        db.set_setting("spotter_refresh_token", "")
        db.set_setting("slack_token", "")
        db.clear_alerts()
        out = await server._check_token_health()
        assert out == {"slack": "skipped", "spotter": "skipped"}, out
        assert db.list_alerts() == [], db.list_alerts()
        print("G ok: nothing configured -> sweep is a no-op")

        # ---- H: Spotter session expired -> one alert, deduped
        _real_status = spotter.SpotterClient.status
        db.set_setting("spotter_access_token", "acc-1")

        async def dead_status(self):
            return {"ok": False, "configured": True,
                    "detail": ("Spotter session expired and refresh failed "
                               "— run spotter_login again")}

        spotter.SpotterClient.status = dead_status
        try:
            out = await server._check_token_health()
            assert out["spotter"] == "expired", out
            assert len(_alerts_of("spotter-session")) == 1, _alerts_of("spotter-session")
            # second sweep must NOT spam a duplicate
            out = await server._check_token_health()
            assert out["spotter"] == "expired", out
            assert len(_alerts_of("spotter-session")) == 1, _alerts_of("spotter-session")
            # an unreachable site is NOT an expiry -> no alert
            async def down_status(self):
                return {"ok": False, "configured": True,
                        "detail": "Spotter API unreachable after 3 attempts"}

            spotter.SpotterClient.status = down_status
            out = await server._check_token_health()
            assert out["spotter"].startswith("check failed"), out
            assert len(_alerts_of("spotter-session")) == 1, "unreachable raised an alert!"
        finally:
            spotter.SpotterClient.status = _real_status
        print("H ok: expired Spotter session raises ONE alert; deduped; "
              "unreachable site does not alert")

        # ---- I: Slack token rejected via browser-session fallback
        _real_auth_test = slack_client.SlackReadOnlyClient.auth_test
        db.set_setting("slack_token", "xoxp-test")
        db.set_setting("spotter_access_token", "")  # keep the sweep offline

        async def session_auth(self):
            self._use_session = True   # stored token was rejected
            return {"ok": True, "user": "browser", "team": "T"}

        slack_client.SlackReadOnlyClient.auth_test = session_auth
        try:
            out = await server._check_token_health()
            assert out["slack"] == "expired", out
            assert len(_alerts_of("slack-token")) == 1, _alerts_of("slack-token")
            out = await server._check_token_health()
            assert len(_alerts_of("slack-token")) == 1, "duplicate slack alert!"
            # healthy auth -> nothing
            async def healthy_auth(self):
                return {"ok": True, "user": "me", "team": "T"}

            slack_client.SlackReadOnlyClient.auth_test = healthy_auth
            out = await server._check_token_health()
            assert out["slack"] == "ok", out
            assert len(_alerts_of("slack-token")) == 1, "healthy state raised more alerts"
        finally:
            slack_client.SlackReadOnlyClient.auth_test = _real_auth_test
        print("I ok: rejected Slack token raises ONE alert; healthy state is quiet")

        # ---- J: pipeline shares the 'slack-token' kind — no duplicates
        db.clear_alerts()
        assert _alert_token_dead("the channel poll") is True
        assert len(_alerts_of("slack-token")) == 1
        assert _alert_token_dead("the thread-reply scan") is False  # already pending
        assert len(_alerts_of("slack-token")) == 1, "pipeline spammed a duplicate"
        # and the health sweep respects the pipeline's alert too
        slack_client.SlackReadOnlyClient.auth_test = session_auth
        try:
            out = await server._check_token_health()
            assert out["slack"] == "expired", out
            assert len(_alerts_of("slack-token")) == 1, "health sweep duplicated the pipeline alert"
        finally:
            slack_client.SlackReadOnlyClient.auth_test = _real_auth_test
        print("J ok: pipeline + health sweep share one 'slack-token' alert")

        db.clear_alerts()
        print("\nAll token-health tests passed.")


def test_token_health():
    asyncio.run(_main())


if __name__ == "__main__":
    test_token_health()