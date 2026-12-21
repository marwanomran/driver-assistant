"""Spotter / TMS session routes (baseline `app/server.py:1808–1842`).

Session health for the Settings pane and the email+password sign-in flow
(mirrors the MCP spotter tools). External modules per 01-server.md §7.1:
`db`, `spotter`, `feed`.
"""
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db, spotter
from ..activity import feed

router = APIRouter()


# ---------------- spotter / TMS session ----------------

@router.get("/api/spotter/status")
async def spotter_status():
    """Spotter TMS session health for the Settings pane — mirrors the MCP
    spotter_status tool: is a session stored, is it alive, who is signed in.
    `email_stored` is added so the UI can pre-fill the sign-in form."""
    st = await spotter.SpotterClient().status()
    st["email_stored"] = str(db.get_setting("spotter_email", "") or "")
    return st


@router.post("/api/spotter/login")
async def spotter_login(payload: dict):
    """Sign in to Spotter TMS from the UI — the same flow as the MCP
    spotter_login tool: exchanges email+password for access/refresh tokens
    and stores them. The password is used once and never stored. 2FA /
    password-change outcomes are reported back, not hidden."""
    email = str(payload.get("email") or "").strip()
    password = str(payload.get("password") or "")
    if not email or not password:
        return JSONResponse({"ok": False,
                             "error": "email and password are required"},
                            status_code=400)
    try:
        result = await spotter.SpotterClient().login(email, password)
    except spotter.SpotterError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    if result.get("ok"):
        await feed.publish("spotter", f"Signed in to Spotter TMS as {email}")
    else:
        await feed.publish("spotter",
                           f"Spotter sign-in incomplete: "
                           f"{result.get('detail') or 'see the message'}")
    return result
