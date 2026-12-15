"""Slack API client — READ-ONLY.

Only read methods are ever called: conversations.list, conversations.history
and conversations.replies. There is deliberately NO post/message send method
anywhere in this codebase: the app cannot write to Slack until the user flips
go-live and a posting path is explicitly added after approval.
"""
from typing import Optional

import asyncio

import httpx

SLACK_API = "https://slack.com/api"

# Browser-like headers for the captured-session path: Slack's edge treats
# session (xoxc + d cookie) calls differently from token calls, so mimic a
# real browser request. The login helper validates candidates with the same
# headers, so validation matches what the app actually sends.
_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
_SESSION_HEADERS = {
    "User-Agent": _BROWSER_UA,
    "Origin": "https://app.slack.com",
    "Referer": "https://app.slack.com/",
    "Accept": "*/*",
}

# Optional browser-session credentials (xoxc token + d cookie) captured
# from a logged-in browser session via the desktop app. Used as a READ
# fallback when the stored token lacks channel scopes. Never for writes.
_session: Optional[dict] = None


def set_session(xoxc: str, d_cookie: str, domain: str) -> None:
    global _session
    _session = {"xoxc": xoxc, "d": d_cookie, "domain": domain or ""}
    # Persist so the captured session survives an app restart (same settings
    # store as the API tokens; never logged or reported by value).
    try:
        from . import db
        db.set_setting("slack_session", _session)
    except Exception:
        pass


def get_session() -> Optional[dict]:
    global _session
    if _session is None:
        # Lazy load from the persisted store (set on capture, cleared on
        # delete) so a restart keeps the session without re-capturing.
        try:
            from . import db
            stored = db.get_setting("slack_session")
            if (isinstance(stored, dict) and stored.get("xoxc")
                    and stored.get("d")):
                _session = stored
        except Exception:
            pass
    return _session


def clear_session() -> None:
    global _session
    _session = None
    try:
        from . import db
        db.set_setting("slack_session", None)
    except Exception:
        pass


# Hard deadline for ONE Slack call path (token OR session). Slack's
# Retry-After on ratelimited is usually 30s+; honoring it (or retrying with
# long sleeps) made scans hang for minutes. We fail fast instead so every
# endpoint answers quickly with a clear error rather than hanging the UI.
_CALL_PATH_TIMEOUT = 8    # seconds per auth path
_RATE_RETRY_WAIT = 2      # seconds; single brief retry on ratelimited
_MAX_PAGES = 15           # page cap for conversations.list pagination


async def _call(client: httpx.AsyncClient, method: str, headers: dict,
                params: dict, retries: int = 3) -> dict:
    """GET a Slack API method.

    Fails fast on ratelimited: Slack's Retry-After is typically 30s+, so
    retrying with long sleeps only hangs the UI. One brief retry covers a
    momentary burst; anything longer surfaces a clear error instead.
    """
    for attempt in range(retries):
        r = await client.get(f"{SLACK_API}/{method}", headers=headers, params=params)
        try:
            data = r.json()
        except Exception:
            # Non-JSON body (auth gateway rejection, HTML error page, empty
            # body). Report status + a short excerpt instead of a bare
            # JSONDecodeError so the failure is diagnosable.
            excerpt = " ".join((r.text or "").split())[:200]
            raise RuntimeError(
                f"{method} returned non-JSON HTTP {r.status_code}: {excerpt}")
        if data.get("ok"):
            return data
        err = data.get("error") or f"{method} failed"
        if err == "ratelimited" and attempt == 0:
            await asyncio.sleep(_RATE_RETRY_WAIT)
            continue
        if err == "ratelimited":
            raise RuntimeError(
                f"{method}: ratelimited by Slack (wait ~30s and try again)")
        raise RuntimeError(err)
    raise RuntimeError(f"{method} failed after {retries} retries")


async def _call_bounded(client: httpx.AsyncClient, method: str, headers: dict,
                        params: dict) -> dict:
    """_call with a hard deadline — never hangs, always raises."""
    try:
        return await asyncio.wait_for(
            _call(client, method, headers, params),
            timeout=_CALL_PATH_TIMEOUT)
    except asyncio.TimeoutError:
        raise RuntimeError(
            f"{method} timed out after {_CALL_PATH_TIMEOUT}s "
            "(Slack is rate limiting or not responding)")


class SlackReadOnlyClient:
    def __init__(self, token: str):
        if not token and not get_session():
            raise ValueError("Slack token is not configured")
        self._token = token or ""
        self._headers = {"Authorization": f"Bearer {self._token}"} \
            if self._token else {}
        self._use_session = False

    @property
    def used_session(self) -> bool:
        return self._use_session

    def _headers_now(self) -> dict:
        sess = get_session()
        if self._use_session and sess:
            headers = dict(_SESSION_HEADERS)
            headers["Authorization"] = f"Bearer {sess['xoxc']}"
            headers["Cookie"] = f"d={sess['d']}"
            return headers
        return self._headers

    async def _call_method(self, client: httpx.AsyncClient,
                           method: str, params: dict) -> dict:
        """Call a read method with the token, falling back to the
        captured browser session when the token lacks scopes."""
        try:
            return await _call_bounded(client, method, self._headers_now(), params)
        except RuntimeError as e:
            sess = get_session()
            if (sess and not self._use_session
                    and str(e) in ("missing_scope", "not_allowed_token_type",
                                   "invalid_auth", "token_revoked",
                                   "not_authed")):
                self._use_session = True
                return await _call_bounded(client, method,
                                           self._headers_now(), params)
            raise

    async def auth_test(self) -> dict:
        """Verify token validity + list granted scopes (read-only check).
        Falls back to the captured browser session when the token has no
        scopes (Slack returns not_authed), so workspace info works after a
        session capture without a restart."""
        async with httpx.AsyncClient(timeout=15) as c:
            try:
                return await self._call_method(c, "auth.test", {})
            except RuntimeError as e:
                return {"ok": False, "error": str(e)}

    async def list_channels(self) -> list[dict]:
        """List all public+private channels the token can see.

        Page-capped (_MAX_PAGES) so a large workspace — or a cursor that never
        clears — can never spin forever; each page is also deadline-capped via
        _call_bounded. Ratelimited pages fail fast in _call.
        """
        out, cursor = [], ""
        async with httpx.AsyncClient(timeout=20) as c:
            for _page in range(_MAX_PAGES):
                params = {"limit": 200, "types": "public_channel,private_channel",
                          "exclude_archived": True}
                if cursor:
                    params["cursor"] = cursor
                data = await self._call_method(c, "conversations.list", params)
                out.extend(data.get("channels", []))
                cursor = data.get("response_metadata", {}).get("next_cursor") or ""
                if not cursor:
                    break
        return out

    async def scan_5digit_channels(self) -> list[dict]:
        """Channels whose NAME begins with a 5-digit number (exactly 5 —
        a 6-digit id is not the driver-channel convention)."""
        from .channel_names import is_driver_channel_name
        channels = await self.list_channels()
        return [ch for ch in channels
                if is_driver_channel_name(ch.get("name", ""))]

    async def history(self, channel_id: str, oldest: Optional[str] = None,
                      limit: int = 50) -> list[dict]:
        """Read recent messages. oldest=ts to page newer-than a timestamp."""
        params = {"channel": channel_id, "limit": min(limit, 1000)}
        if oldest:
            params["oldest"] = oldest
        async with httpx.AsyncClient(timeout=20) as c:
            data = await self._call_method(c, "conversations.history", params)
            return data.get("messages", [])

    async def replies(self, channel_id: str, ts: str, limit: int = 200) -> list[dict]:
        """Read a message's full thread (parent + replies), chronological."""
        params = {"channel": channel_id, "ts": ts, "limit": min(limit, 1000)}
        async with httpx.AsyncClient(timeout=20) as c:
            data = await self._call_method(c, "conversations.replies", params)
        return data.get("messages", [])

    @staticmethod
    def permalink(channel_id: str, ts: str, domain: str = "") -> str:
        """Build a message permalink. `domain` is the workspace URL reported by
        auth.test (e.g. https://myteam.slack.com) — never hardcoded. Returns ""
        when the domain is unknown so callers can omit the link."""
        base = (domain or "").strip().rstrip("/")
        if not base.startswith("http"):
            return ""
        # ts like '1787607596.072349' -> p1787607596072349
        return f"{base}/archives/{channel_id}/p{ts.replace('.', '')}"