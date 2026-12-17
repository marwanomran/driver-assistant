"""Tests for the slack:// deep-link support: workspace team-ID caching
(app/pipeline.py) and the /api/slack/workspace endpoint (app/server.py).

Everything is hermetic: auth.test is faked, no real Slack calls, throwaway DB.
Run: python tests/test_slack_deeplink.py
"""
import asyncio
import os
import re
import sys
import tempfile

# Throwaway data dir BEFORE any app import.
_tmp = tempfile.mkdtemp(prefix="da_deeplink_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from app import db, slack_client  # noqa: E402

db.init_db()

from app import server  # noqa: E402
from app.pipeline import Pipeline  # noqa: E402

_failures: list[str] = []


def check(cond, label):
    if cond:
        print(f"  ok: {label}")
    else:
        _failures.append(label)
        print(f"  FAIL: {label}")


class FakeClient:
    """Stand-in for SlackReadOnlyClient: canned auth.test, call counter."""

    def __init__(self, info, boom=False):
        self._info = info
        self._boom = boom
        self.calls = 0

    async def auth_test(self):
        self.calls += 1
        if self._boom:
            raise RuntimeError("not_authed")
        return self._info


# ---------------- pipeline workspace info ----------------
print("pipeline._workspace_info (cached team ID):")
db.set_setting("slack_token", "xoxb-test")
p = Pipeline()
fc = FakeClient({"url": "https://spotterai.slack.com/",
                 "team_id": "TRDJS4AMS", "team_domain": None})
info = asyncio.run(p._workspace_info(fc))
check(info["domain"] == "https://spotterai.slack.com",
      "domain from auth.test url")
check(info["team_id"] == "TRDJS4AMS", "team_id from auth.test")
fc2 = FakeClient({"url": "https://other.example/", "team_id": "TOTHER"})
info2 = asyncio.run(p._workspace_info(fc2))
check(fc2.calls == 0 and info2 == info, "result cached per token")

print("wrapper methods (permalink path unchanged):")
check(asyncio.run(p._workspace_domain(fc)) == "https://spotterai.slack.com",
      "_workspace_domain still returns the URL")
check(asyncio.run(p._workspace_team_id(fc)) == "TRDJS4AMS",
      "_workspace_team_id returns the team ID")

print("team_domain fallback:")
p2 = Pipeline()
fc3 = FakeClient({"team_domain": "myteam"})
info3 = asyncio.run(p2._workspace_info(fc3))
check(info3["domain"] == "https://myteam.slack.com",
      "domain built from team_domain when url missing")
check(info3["team_id"] == "", "team_id empty when auth.test omits it")

print("empty result is never cached:")
p3 = Pipeline()
fcb = FakeClient({}, boom=True)
i = asyncio.run(p3._workspace_info(fcb))
check(i == {"domain": "", "team_id": ""}, "auth failure -> empty info")
check(fcb.calls == 1, "auth attempted once")
fc4 = FakeClient({"url": "https://retry.example/", "team_id": "TRETRY"})
i = asyncio.run(p3._workspace_info(fc4))
check(fc4.calls == 1 and i["team_id"] == "TRETRY",
      "empty result not cached — next call retries")

print("session domain fallback (no token scopes):")
slack_client.set_session("xoxc-x", "d-x", "https://sess.example.com/")
p4 = Pipeline()
fcs = FakeClient({}, boom=True)
i = asyncio.run(p4._workspace_info(fcs))
check(i["domain"] == "https://sess.example.com",
      "session domain used when auth.test fails")
check(i["team_id"] == "", "team_id stays empty without auth.test data")
slack_client.clear_session()


# ---------------- deep-link URI construction ----------------
print("deep-link URI format (mirrors the click-time rewrite in index.html):")
_PERMA_RE = re.compile(r"^https?://[^/]+/archives/([A-Z][A-Z0-9]+)/p(\d{15,20})")


def _deeplink(href, team_id):
    m = _PERMA_RE.match(href)
    if not m:
        return None
    digits = m.group(2)
    ts = digits[:10] + "." + digits[10:] if len(digits) == 16 else digits
    return (f"slack://channel?team={team_id}&id={m.group(1)}&message={ts}")


link = slack_client.SlackReadOnlyClient.permalink(
    "C0A242UE4BZ", "1787607596.072349", "https://spotterai.slack.com")
check(bool(_PERMA_RE.match(link)),
      f"permalink matches the rewrite regex: {link}")
check(_deeplink(link, "TRDJS4AMS") ==
      "slack://channel?team=TRDJS4AMS&id=C0A242UE4BZ"
      "&message=1787607596.072349",
      "ts dot re-inserted for the message param")
check(_deeplink("https://x.example/archives/C1/p123", "T1") is None,
      "non-permalink links are left alone")


# ---------------- /api/slack/workspace endpoint ----------------
async def _endpoint_main():
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://127.0.0.1") as c:
        # token configured -> returns domain + team_id
        db.set_setting("slack_token", "xoxb-test")
        server.pipeline._workspace_cache.clear()
        server.SlackReadOnlyClient = lambda token: FakeClient(
            {"url": "https://spotterai.slack.com/", "team_id": "TRDJS4AMS"})
        r = await c.get("/api/slack/workspace")
        j = r.json()
        check(r.status_code == 200 and j.get("ok")
              and j.get("domain") == "https://spotterai.slack.com"
              and j.get("team_id") == "TRDJS4AMS",
              "endpoint returns domain and team_id with a token")

        # session-only (no token) still works
        db.set_setting("slack_token", "")
        server.pipeline._workspace_cache.clear()
        slack_client.set_session("xoxc-s", "d-s", "https://sess.example.com")
        server.SlackReadOnlyClient = lambda token: FakeClient(
            {"url": "https://sess.example.com", "team_id": "TSESS"})
        r = await c.get("/api/slack/workspace")
        j = r.json()
        check(r.status_code == 200 and j.get("ok")
              and j.get("team_id") == "TSESS",
              "endpoint works with a captured session only")
        slack_client.clear_session()

        # nothing configured -> 400
        server.pipeline._workspace_cache.clear()
        r = await c.get("/api/slack/workspace")
        check(r.status_code == 400 and not r.json().get("ok"),
              "400 when neither token nor session is configured")


print("GET /api/slack/workspace:")
asyncio.run(_endpoint_main())

print()
if _failures:
    print(f"{len(_failures)} FAILURE(S):")
    for f in _failures:
        print(f"  - {f}")
    sys.exit(1)
print("ALL TESTS PASSED")