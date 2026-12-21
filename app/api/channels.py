"""Channel / Slack-session / scan routes (baseline `app/server.py:1305–1805`).

Watch-list CRUD, browser-scrape import + auto-add, token-based listing with
30-minute scan rate limit, captured browser-session storage, workspace info,
and the Slack connection test. External modules per 01-server.md §7.1: `db`,
`slack_client`, `SlackReadOnlyClient`, `channel_names`, `feed`; `pipeline`
imported lazily at call time per the task directive.
"""
import asyncio
import re
import time

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db, slack_client
from ..activity import feed
from ..channel_names import extract_driver_name, is_driver_channel_name
from ..slack_client import SlackReadOnlyClient

router = APIRouter()


def _server():
    """Call-time resolver for the `app.server` monkeypatch surfaces
    (01-server.md §7.3:379-381): tests rebind `server.SlackReadOnlyClient`,
    `server._scan_driver_channels` and `server._driver_channels`; call sites
    resolve through the server module at call time (same principle as
    `app/engine/seams.py`) so the patches still win after the split."""
    from .. import server
    return server


# ---------------- channels ----------------

@router.get("/api/channels")
async def list_channels():
    return db.list_channels()


@router.post("/api/channels")
async def add_channel(payload: dict):
    cid = (payload.get("id") or "").strip()
    name = (payload.get("name") or "").strip()
    driver = (payload.get("driver") or "").strip()
    if not cid:
        return JSONResponse({"ok": False, "error": "channel id required"}, status_code=400)
    db.add_channel(cid, name or cid, int(payload.get("auto_scan", 0)), driver)
    await feed.publish("channels", f"Channel added: {name or cid}")
    return {"ok": True}


@router.put("/api/channels/{channel_id}")
async def update_channel(channel_id: str, payload: dict):
    """Set the channel's driver name — used for the exact driver-message
    search (only messages starting with [Driver Name] get classified).
    An empty value clears it."""
    driver = (payload.get("driver") or "").strip()
    if not db.set_channel_driver(channel_id, driver):
        return JSONResponse({"ok": False, "error": "channel not found"}, status_code=404)
    await feed.publish("channels",
                       f"Driver for {channel_id}: {driver or '(cleared)'}")
    return {"ok": True}


@router.delete("/api/channels/{channel_id}")
async def del_channel(channel_id: str):
    db.remove_channel(channel_id)
    await feed.publish("channels", f"Channel removed: {channel_id}")
    return {"ok": True}


@router.put("/api/channels/{channel_id}/deactivate")
async def set_channel_deactivated(channel_id: str, payload: dict):
    """Park (deactivate) or reactivate a channel. Deactivated channels stay
    listed — greyed out, at the bottom — but are excluded from polling, and
    startup/manual/automatic scans never revive them."""
    deactivated = bool(payload.get("deactivated"))
    if not db.set_channel_deactivated(channel_id, deactivated):
        return JSONResponse({"ok": False, "error": "channel not found"},
                            status_code=404)
    await feed.publish(
        "channels",
        f"Channel {'deactivated' if deactivated else 'reactivated'}: "
        f"{channel_id}")
    return {"ok": True, "deactivated": deactivated}


@router.post("/api/channels/imported")
async def import_channels(payload: dict):
    """Store a channel list scraped from the user's signed-in Slack page by
    the desktop login helper. No Slack API calls are involved — this is how
    channels are discovered when the token lacks channels:read scopes."""
    raw = payload.get("channels")
    if not isinstance(raw, list) or not raw:
        return JSONResponse({"ok": False, "error": "channels list required"},
                            status_code=400)
    seen, chans = set(), []
    for c in raw[:3000]:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "").strip().upper()
        if not cid or cid in seen or not re.fullmatch(r"[CG][A-Z0-9]{8,}", cid):
            continue
        seen.add(cid)
        chans.append({"id": cid,
                      "name": str(c.get("name") or "").strip()[:80],
                      "is_private": bool(c.get("is_private"))})
    if not chans:
        return JSONResponse({"ok": False,
                             "error": "no valid channel ids in the list"},
                            status_code=400)
    db.set_setting("imported_channels", {
        "channels": chans,
        "ts": time.time(),
        "domain": str(payload.get("domain") or "").strip(),
    })
    added = _auto_add_channels(chans)
    await feed.publish("channels",
                       f"Imported {len(chans)} channel(s) from the browser "
                       f"session — {added} driver channel(s) added automatically")
    return {"ok": True, "count": len(chans), "auto_added": added}


def _auto_add_channels(chans: list) -> int:
    """Add every channel whose name starts with a 5-digit number (the
    driver-channel convention) to the monitored list, with scanning on and
    the driver name parsed out of the channel name. Channels already in the
    watch list are NEVER touched: an import must not override entries the
    user configured, and must never revive a deactivated (parked) row —
    reactivate those with the deactivate toggle in the UI. Returns how many
    NEW channels were added."""
    existing = {c["id"] for c in db.list_channels()}
    added = 0
    for c in chans:
        name = c.get("name") or ""
        if not is_driver_channel_name(name):
            continue
        if c["id"] in existing:
            continue
        db.add_channel(c["id"], name, 1, extract_driver_name(name))
        added += 1
    return added


def _with_driver(chans: list) -> list:
    """list-all-compatible channel dicts enriched with the driver name parsed
    from the channel name (numeric driver channels only), so the UI can show
    what would be auto-added."""
    out = []
    for c in chans:
        d = dict(c)
        name = d.get("name") or ""
        if is_driver_channel_name(name):
            d["driver"] = extract_driver_name(name)
        out.append(d)
    return out


@router.post("/api/channels/auto-add")
async def auto_add_channels():
    """(Re-)apply auto-add to the stored scraped list: channels whose names
    start with a 5-digit number are added/refreshed with their parsed driver
    name. Lets the user re-apply without re-opening the login window."""
    rec = db.get_setting("imported_channels") or {}
    chans = rec.get("channels") or []
    if not chans:
        return JSONResponse(
            {"ok": False,
             "error": "No imported channel list yet — use 'Open Slack login' "
                      "first."}, status_code=400)
    added = _auto_add_channels(chans)
    await feed.publish("channels",
                       f"Auto-added {added} driver channel(s) from the "
                       f"imported list")
    return {"ok": True, "count": added}


@router.get("/api/channels/imported")
async def get_imported_channels():
    """The channel list previously scraped from the signed-in Slack page."""
    rec = db.get_setting("imported_channels") or {}
    return {"ok": True,
            "channels": rec.get("channels") or [],
            "ts": rec.get("ts"),
            "domain": rec.get("domain", "")}


def _scan_error_msg(e: Exception) -> str:
    """Turn a raw Slack error into something a user can act on.

    Listing channels needs the channels:read scope. A user token (xoxp) that
    lacks it cannot enumerate channels — but it CAN read channels it belongs to
    by ID, which is all monitoring needs. Surface that guidance instead of a
    bare 'missing_scope'. invalid_auth on a xoxp token means the token itself
    is rejected: almost always because it was installed before the scope was
    added (Slack freezes scopes at install time).
    """
    msg = str(e)
    if "timed out" in msg:
        return ("Slack did not respond in time. Wait about a minute and try "
                "again. If it keeps happening, press Test in Settings to "
                "confirm your token is valid.")
    if "ratelimited" in msg:
        return ("Slack is rate limiting channel listings — too many "
                "'Scan' / 'List all' requests in a short window (each one "
                "pages through every channel in the workspace). Wait about 30 "
                "seconds, then press it once. Your token is fine; this just "
                "needs a short pause.")
    if "invalid_auth" in msg:
        return ("Slack rejected the stored token (invalid_auth). It is a user "
                "token (xoxp), and the scan uses your user scopes — so the "
                "token itself is the problem: it was almost certainly created "
                "BEFORE the channels:read scope was added (Slack only grants "
                "the scopes that existed when the token was installed). Fix: "
                "open api.slack.com/apps → your app → OAuth & Permissions → "
                "Reinstall to Workspace, copy the fresh xoxp token, paste it "
                "in Settings → Slack token → Save, then press Test. (If Test "
                "also fails, the token is revoked — reinstall is the fix.)")
    if "missing_scope" in msg:
        return ("This token can't list channels (missing channels:read / "
                "groups:read scopes — channels:read covers PUBLIC channels, "
                "groups:read covers PRIVATE ones). Use 'Open Slack login' "
                "once — the channel list is then read straight from your "
                "signed-in Slack page (no scopes needed) and 'List all "
                "channels' uses it. You can also still READ channels by ID — "
                "add them manually.")
    return msg


def _imported_channel_fallback():
    """Channels scraped from the signed-in Slack page (browser DOM), if any
    are stored. Returned as a list-all-compatible dict, else None."""
    rec = db.get_setting("imported_channels") or {}
    chans = rec.get("channels") or []
    if not chans:
        return None
    return {"channels": chans, "via": "browser-page", "imported_at": rec.get("ts")}


def _merge_imported(channels: list[dict]) -> tuple[list[dict], int]:
    """Add channels the browser-page scrape saw that conversations.list did
    NOT return, deduped by id (token entries win on duplicates).

    Why this is needed: the token's private-channel listing is the primary
    source, but it can come back empty or incomplete (a token without
    groups:read, a rate limit, or a timeout). The desktop login helper
    scrapes the signed-in sidebar — which includes private driver channels —
    so merging fills any gap the token listing left. Returns (merged_list,
    added_count) so callers can report how many were filled in.
    """
    rec = db.get_setting("imported_channels") or {}
    seen = {c.get("id") for c in channels}
    out = list(channels)
    added = 0
    for c in rec.get("channels") or []:
        cid = c.get("id")
        if cid and cid not in seen:
            seen.add(cid)
            out.append({"id": cid, "name": c.get("name", ""),
                        "is_private": bool(c.get("is_private"))})
            added += 1
    return out, added


async def _driver_channels(client: SlackReadOnlyClient) -> list[dict]:
    """Driver channels (names starting with exactly 5 digits) from the token's
    conversations.list MERGED with the browser-page scrape — so private driver
    channels the token cannot enumerate are still found. If the token listing is
    unavailable (rate limit, timeout), the browser-page import is used alone, so
    the scan still surfaces your driver channels instead of failing outright."""
    try:
        token_chans = await _bounded(client.list_channels())
    except Exception:
        token_chans = []
    merged, _added = _merge_imported(token_chans)
    return [c for c in merged if is_driver_channel_name(c.get("name", ""))]


def _filter_non_members(chans: list[dict]) -> tuple[list[dict], int]:
    """Split channels into (member, non-member count).

    conversations.list carries an is_member flag on every channel it returns.
    A channel the signed-in user is NOT a member of can never be read, so it
    is never offered for the watch list. Entries without the flag — the
    browser-page scrape, which only sees the signed-in user's own channels —
    count as members."""
    kept = [c for c in chans if c.get("is_member") is not False]
    return kept, len(chans) - len(kept)


# Server-side hard cap on channel-listing operations. The UI aborts at 30s;
# this guarantees a JSON answer (with a clear error) BEFORE that, so buttons
# never hang silently. 20s leaves headroom under the UI's 30s abort.
SLACK_OP_TIMEOUT = 20


async def _bounded(coro):
    """Run a Slack operation under SLACK_OP_TIMEOUT; convert to a clean error."""
    try:
        return await asyncio.wait_for(coro, timeout=SLACK_OP_TIMEOUT)
    except asyncio.TimeoutError:
        raise RuntimeError(f"Slack call timed out after {SLACK_OP_TIMEOUT}s")


@router.post("/api/channels/list-all")
async def list_all_channels():
    """List every channel the user can see.

    Preferred: the token's conversations.list (needs channels:read /
    groups:read). When that fails — typical for a user token without those
    scopes — the list scraped from the user's signed-in Slack page is used:
    the desktop login helper reads it straight from the sidebar's HTML, so no
    scopes are needed and no Slack API call is made."""
    from ..pipeline import pipeline  # lazy at call time per task directive
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        fb = _imported_channel_fallback()
        if fb:
            fb["channels"] = _with_driver(fb["channels"])
            return {"ok": True, **fb}
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    try:
        client = _server().SlackReadOnlyClient(token)
        token_chans = await _bounded(client.list_channels())
        chans, added = _merge_imported(token_chans)
        await feed.publish("scan", f"Listed {len(chans)} visible channel(s)")
        result = {"ok": True,
                  "channels": _with_driver(
                      [{"id": c["id"], "name": c.get("name", ""),
                        "is_private": bool(c.get("is_private"))}
                       for c in chans]),
                  "via": "browser-session" if client.used_session else "token"}
        if added:
            result["note"] = (f"{added} additional channel(s) came from your "
                              "signed-in Slack page (not returned by the token).")
        return result
    except Exception as e:
        fb = _imported_channel_fallback()
        if fb:
            fb["channels"] = _with_driver(fb["channels"])
            await feed.publish(
                "scan", f"Using {len(fb['channels'])} channel(s) discovered "
                        f"from your signed-in Slack page")
            return {"ok": True, **fb,
                    "note": "The token couldn't enumerate channels ("
                            + _scan_error_msg(e) + ") — showing the list "
                            "scraped from your browser session instead."}
        msg = _scan_error_msg(e)
        await feed.publish("error", f"Channel list failed: {msg}")
        return JSONResponse({"ok": False, "error": msg}, status_code=400)


@router.get("/api/slack-session")
async def get_slack_session():
    """Status of the captured browser session (tokens never leave the
    app; only whether one is configured is reported)."""
    sess = slack_client.get_session()
    if not sess:
        return {"configured": False}
    return {"configured": True, "domain": sess.get("domain", "")}


@router.post("/api/slack-session")
async def save_slack_session(payload: dict):
    """Store captured browser-session credentials (xoxc + d cookie) from
    the desktop login window. READ fallback only — never used to post."""
    xoxc = (payload.get("xoxc") or "").strip()
    d_cookie = (payload.get("d") or "").strip()
    domain = (payload.get("domain") or "").strip()
    if not re.fullmatch(r"xox[a-zA-Z]-[a-zA-Z0-9-]+", xoxc):
        return JSONResponse({"ok": False, "error": "invalid xoxc token"},
                            status_code=400)
    if not d_cookie:
        return JSONResponse({"ok": False, "error": "missing d cookie"},
                            status_code=400)
    slack_client.set_session(xoxc, d_cookie, domain)
    return {"ok": True}


@router.delete("/api/slack-session")
async def delete_slack_session():
    slack_client.clear_session()
    return {"ok": True}


@router.get("/api/slack/workspace")
async def slack_workspace():
    """Workspace URL + team ID from auth.test (cached) — used to locate the
    session page when capturing browser-session credentials, and by the UI
    to build slack:// deep links. A captured session alone is enough."""
    from ..pipeline import pipeline  # lazy at call time per task directive
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    client = _server().SlackReadOnlyClient(token)
    info = await pipeline._workspace_info(client)
    domain = info.get("domain", "")
    team_id = info.get("team_id", "")
    if not domain and not team_id:
        return JSONResponse({"ok": False,
                            "error": "Could not determine workspace info"},
                            status_code=400)
    return {"ok": True, "domain": domain, "team_id": team_id}


# Scans page through EVERY channel in the workspace, so they are limited to
# one per 30 minutes (manual button, and the startup scan counts as one too).
SCAN_MIN_INTERVAL_SECS = 30 * 60
# Let the rest of the startup settle before the automatic scan runs.
_STARTUP_SCAN_DELAY_SECS = 5


def _scan_cooldown_wait() -> float:
    """Seconds until the next scan is allowed; <= 0 when allowed (or never
    scanned — the epoch-based 'last' makes a missing timestamp age out)."""
    try:
        last = float(db.get_setting("last_driver_scan_ts") or 0)
    except (TypeError, ValueError):
        last = 0.0
    return SCAN_MIN_INTERVAL_SECS - (time.time() - last)


def _scan_rate_limit_response():
    """429 when the last scan (manual OR automatic) was under 30 minutes ago,
    else None. Carries wait_minutes/wait_seconds so the UI can tell the user
    how long to wait or to add a channel manually instead."""
    wait = _scan_cooldown_wait()
    if wait <= 0:
        return None
    return JSONResponse({"ok": False, "rate_limited": True,
                         "wait_minutes": max(1, round(wait / 60)),
                         "wait_seconds": int(wait)}, status_code=429)


async def _scan_driver_channels(token: str) -> tuple[list[dict], int]:
    """List 5-digit driver channels via the token and drop channels the user
    is not a member of. Stamps the scan time so the 30-minute cooldown also
    covers automatic scans (the startup scan then skips after a recent one)."""
    client = _server().SlackReadOnlyClient(token)
    found = await _bounded(_server()._driver_channels(client))
    kept, skipped = _filter_non_members(found)
    db.set_setting("last_driver_scan_ts", time.time())
    return kept, skipped


def _auto_add_driver_channels(chans: list[dict]) -> int:
    """Add NEW driver channels to the watch list — same treatment as the
    auto-import path: scanning on, driver name parsed from the channel name.
    Channels already in the watch list are NEVER touched: startup, manual and
    automatic scans must not override configured entries or revive
    deactivated (parked) rows. Returns the count of NEW channels added."""
    existing = {c["id"] for c in db.list_channels()}
    added = 0
    for c in chans:
        if c["id"] in existing:
            continue
        db.add_channel(c["id"], c["name"], auto_scan=1,
                       driver=extract_driver_name(c["name"]))
        added += 1
    return added


@router.post("/api/channels/scan")
async def scan_channels():
    """Scan Slack for channels whose names begin with 5 digits."""
    from ..pipeline import pipeline  # lazy at call time per task directive
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    limited = _scan_rate_limit_response()
    if limited is not None:
        return limited
    try:
        kept, skipped = await _server()._scan_driver_channels(token)
        note = (f"Scan found {len(kept)} channel(s) starting with 5 digits"
                + (f" — skipped {skipped} you are not a member of" if skipped else ""))
        await feed.publish("scan", note)
        result = {"ok": True,
                  "channels": [{"id": c["id"], "name": c["name"],
                               "is_private": bool(c.get("is_private")),
                               "driver": extract_driver_name(c["name"])}
                              for c in kept]}
        if skipped:
            result["skipped_non_member"] = skipped
        return result
    except Exception as e:
        msg = _scan_error_msg(e)
        await feed.publish("error", f"Scan failed: {msg}")
        return JSONResponse({"ok": False, "error": msg}, status_code=400)


@router.post("/api/channels/scan/apply")
async def scan_apply(payload: dict):
    """Scan then add all/matching results to the watch list."""
    from ..pipeline import pipeline  # lazy at call time per task directive
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    limited = _scan_rate_limit_response()
    if limited is not None:
        return limited
    only = payload.get("names")  # optional filter
    try:
        kept, skipped = await _server()._scan_driver_channels(token)
        targets = [c for c in kept if not only or c["name"] in only]
        added = _auto_add_driver_channels(targets)
        note = f"Added {added} scanned channel(s) to watch list"
        if skipped:
            note += f" — skipped {skipped} you are not a member of"
        await feed.publish("scan", note)
        result = {"ok": True, "added": added}
        if skipped:
            result["skipped_non_member"] = skipped
        return result
    except Exception as e:
        msg = _scan_error_msg(e)
        await feed.publish("error", f"Scan-apply failed: {msg}")
        return JSONResponse({"ok": False, "error": msg}, status_code=400)


# ---------------- slack test ----------------

@router.post("/api/test-slack")
async def test_slack():
    from ..pipeline import pipeline  # lazy at call time per task directive
    token = pipeline.slack_token()
    if not token:
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    try:
        client = _server().SlackReadOnlyClient(token)
        auth = await client.auth_test()
        scopes = auth.get("scopes", [])
        write_scopes = [s for s in scopes if s.startswith(("chat:", "channels:write",
                                                           "incoming"))]
        # used_session=True means the stored token was REJECTED (invalid_auth)
        # and this answer came from the captured browser session instead —
        # surface that so Test doesn't silently mask a dead token.
        result = {"ok": True, "team": auth.get("team"), "user": auth.get("user"),
                  "scopes": scopes, "write_scopes_present": bool(write_scopes),
                  "token_invalid": client.used_session,
                  "used_session": client.used_session,
                  "list_scopes_present": any(
                      s in scopes for s in ("channels:read", "groups:read"))}
        note = (f"Slack auth OK ({auth.get('user')}) — via browser session; "
                "stored token was rejected" if client.used_session
                else f"Slack auth OK ({auth.get('user')})"
                     + (" — WARNING: write scopes present" if write_scopes else ""))
        await feed.publish("slack-test", note)
        return result
    except Exception as e:
        await feed.publish("error", f"Slack test failed: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
