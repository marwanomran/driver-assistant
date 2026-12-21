"""Credential-health background loop + a lightweight status route.

The background loop (no route) starts at server startup: one sweep every
15 minutes verifies the stored Slack + Spotter tokens; expiry raises ONE
persistent alert per kind (Alerts tab) + a feed line. Never raises.

The one route — `GET /api/integrations/status` — answers the header badges
(TMS / Slack): is each stored token working, or does it need a sign-in?
Cached briefly so UI polling does not hammer the APIs; `?refresh=1` bypasses
the cache (used right after a sign-in). Never raises.

External modules per 01-server.md §7.1: `db`, `spotter`, `SlackReadOnlyClient`,
`feed`; `pipeline`/`_auth_dead_error` imported lazily at call time per the
task directive.
"""
import asyncio
import time

from fastapi import APIRouter

from .. import db, spotter
from ..activity import feed

router = APIRouter()  # included by server-core; carries the status route below


def _server():
    """Call-time resolver for the `app.server` monkeypatch surface
    (01-server.md §7.3:379-381): the baseline references the module global
    `SlackReadOnlyClient` here (server.py:1882), so tests rebind
    `server.SlackReadOnlyClient`; call sites resolve through the server module
    at call time (same principle as `app/engine/seams.py`) so the patch still
    wins after the split."""
    from .. import server
    return server


# ---------------- credential health (token-expiry alerts) ----------------

TOKEN_HEALTH_INTERVAL_S = 15 * 60   # sweep every 15 minutes
# Spotter detail strings that mean "the session is dead" (as opposed to the
# site being unreachable — that must NOT raise an expiry alert).
_SPOTTER_DEAD_MARKERS = ("session expired", "refresh failed",
                         "no spotter session")


def _spotter_dead(detail: str) -> bool:
    d = str(detail or "").lower()
    return any(m in d for m in _SPOTTER_DEAD_MARKERS)


def _alert_once(kind: str, title: str, body: str) -> bool:
    """Create a persistent alert unless one of this kind still awaits
    acknowledgment. Returns True when a NEW alert was created (the caller
    announces it); False when the pending one is still there."""
    if db.has_unacked_alert(kind):
        return False
    db.create_alert(kind, title, body)
    return True


async def _check_token_health() -> dict:
    """One credential-health sweep: verify the stored Slack and Spotter
    tokens are still accepted. Expired/rejected credentials raise ONE
    persistent alert per kind (Alerts tab) + a feed line, instead of failing
    silently mid-scan. Returns a summary dict ({slack/spotter: state}) for
    tests; never raises — health checks must not disturb the app."""
    from ..pipeline import _auth_dead_error, pipeline  # lazy per task directive
    out = {"slack": "skipped", "spotter": "skipped"}
    # Slack — auth.test is one cheap validity call. A rejected stored token
    # (invalid_auth/token_revoked/not_authed), or a silent browser-session
    # fallback, means the stored token is dead.
    token = pipeline.slack_token()
    if token:
        try:
            cli = _server().SlackReadOnlyClient(token)
            auth = await cli.auth_test()
            err = str(auth.get("error") or "")
            if cli.used_session or (not auth.get("ok")
                                    and _auth_dead_error(RuntimeError(err))):
                if _alert_once(
                        "slack-token",
                        "Slack token expired or rejected",
                        "Slack rejected the stored token during the health "
                        "check. Scanning and alerts are dead until a fresh "
                        "token is saved: open your Slack app → OAuth & "
                        "Permissions → Reinstall to Workspace → copy the "
                        "fresh xoxp token → Settings → Slack token → Save "
                        "→ Test."):
                    await feed.publish(
                        "alert",
                        "Slack token expired or rejected — see the Alerts tab")
                out["slack"] = "expired"
            elif auth.get("ok"):
                out["slack"] = "ok"
            else:
                out["slack"] = f"check failed: {err or 'unknown'}"
        except Exception as e:
            out["slack"] = f"check failed: {e}"
    # Spotter — status() exercises the live session (auto-refresh included)
    # and reports whether it is alive. Only genuine expiry raises an alert;
    # an unreachable site does not.
    access = str(db.get_setting("spotter_access_token", "") or "")
    refresh = str(db.get_setting("spotter_refresh_token", "") or "")
    if access or refresh:
        try:
            st = await spotter.SpotterClient().status()
            if st.get("ok"):
                out["spotter"] = "ok"
            elif _spotter_dead(st.get("detail", "")):
                if _alert_once(
                        "spotter-session",
                        "Spotter TMS session expired",
                        f"Spotter rejected the stored session: "
                        f"{st.get('detail') or 'unknown'}. Ask AI TMS "
                        "searches fail until you sign in again: Settings → "
                        "TMS (Spotter) → Sign in to Spotter."):
                    await feed.publish(
                        "alert",
                        "Spotter TMS session expired — see the Alerts tab")
                out["spotter"] = "expired"
            else:
                out["spotter"] = f"check failed: {st.get('detail') or 'unknown'}"
        except Exception as e:
            out["spotter"] = f"check failed: {e}"
    return out


async def _token_health_loop():
    """Background credential-health sweep: every 15 minutes verify the stored
    Slack + Spotter tokens are still accepted; expiry raises a persistent
    alert (Alerts tab) instead of letting scans/TMS searches fail silently.
    First sweep ~2 minutes after startup. Never raises."""
    await asyncio.sleep(120)
    while True:
        try:
            await _check_token_health()
        except Exception:
            pass
        await asyncio.sleep(TOKEN_HEALTH_INTERVAL_S)


# ---------------- header badges (TMS / Slack) ----------------

# The badges poll this endpoint; cache the result briefly so a UI refresh
# loop does not hammer Slack's auth.test / Spotter's user endpoint every time.
_INTEGRATIONS_CACHE_TTL_S = 60
_integrations_cache: dict = {"at": 0.0, "data": None}


async def _check_integrations() -> dict:
    """Structured Slack + Spotter token health for the header badges.
    Same checks as `_check_token_health` but WITHOUT the alert side effects
    (the loop owns alerts); returns {slack: {ok, detail}, spotter: {ok,
    detail}}. Never raises."""
    from ..pipeline import _auth_dead_error, pipeline  # lazy per task directive
    out = {"slack": {"ok": False, "detail": "no token configured"},
           "spotter": {"ok": False, "detail": "not signed in"}}
    token = pipeline.slack_token()
    if token:
        try:
            cli = _server().SlackReadOnlyClient(token)
            auth = await cli.auth_test()
            err = str(auth.get("error") or "")
            if cli.used_session or (not auth.get("ok")
                                    and _auth_dead_error(RuntimeError(err))):
                out["slack"] = {"ok": False,
                                "detail": "token rejected — save a fresh one"}
            elif auth.get("ok"):
                out["slack"] = {"ok": True,
                                "detail": f"connected as {auth.get('user') or '?'}"}
            else:
                out["slack"] = {"ok": False, "detail": err or "check failed"}
        except Exception as e:
            out["slack"] = {"ok": False, "detail": f"check failed: {e}"}
    access = str(db.get_setting("spotter_access_token", "") or "")
    refresh = str(db.get_setting("spotter_refresh_token", "") or "")
    if access or refresh:
        try:
            st = await spotter.SpotterClient().status()
            if st.get("ok"):
                out["spotter"] = {"ok": True, "detail": "session healthy"}
            else:
                out["spotter"] = {"ok": False,
                                  "detail": st.get("detail") or "sign in required"}
        except Exception as e:
            out["spotter"] = {"ok": False, "detail": f"check failed: {e}"}
    return out


@router.get("/api/integrations/status")
async def integrations_status(refresh: bool = False):
    """Lightweight Slack + Spotter token health for the header badges
    (TMS / Slack): green when the stored token works, red when it needs a
    sign-in. Cached ~60s so UI polling is cheap; `?refresh=1` bypasses the
    cache (the UI passes it right after a sign-in). Never raises."""
    now = time.time()
    if (not refresh and _integrations_cache["data"]
            and now - _integrations_cache["at"] < _INTEGRATIONS_CACHE_TTL_S):
        return _integrations_cache["data"]
    try:
        data = await _check_integrations()
    except Exception as e:  # defensive: the badge must never 500 the header
        data = {"slack": {"ok": False, "detail": str(e)},
                "spotter": {"ok": False, "detail": str(e)}}
    _integrations_cache["data"] = data
    _integrations_cache["at"] = now
    return data
