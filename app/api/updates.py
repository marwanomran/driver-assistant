"""Update routes + helpers (baseline `app/server.py:838–903`).

Throttled version/status check, forced re-check, and the gated hand-off to
the detached updater script (`threading.Timer` → `os._exit(0)`). External
modules per 01-server.md §7.1: `updater`, `feed`.
"""
import os
import threading

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import updater
from ..activity import feed

router = APIRouter()


# ---------------- updates ----------------

def _update_envelope(force: bool) -> dict:
    """{version, status} envelope for the update endpoints. `version` is the
    code THIS process is running (not the folder on disk); `restart_pending`
    is added when the folder moved ahead without a restart."""
    ver = updater.running_version()
    status = updater.check(force=force)
    body = {"version": ver, "status": status}
    pending = updater.restart_pending()
    if pending:
        body["restart_pending"] = pending
    return body


@router.get("/api/update/status")
async def update_status():
    """Running version + whether an update is available (throttled git fetch)."""
    return _update_envelope(force=False)


@router.post("/api/update/check")
async def update_check():
    """Force a fresh check (ignores the throttle). Returns the same
    {version, status} envelope as GET /api/update/status so the UI's single
    parser handles both endpoints."""
    body = _update_envelope(force=True)
    status = body["status"]
    if status.get("status") == "update":
        await feed.publish("update", status.get("message", "Update available"), status)
    elif status.get("status") == "diverged":
        await feed.publish("update", status.get("message", "Update blocked"), status)
    return body


@router.post("/api/update/apply")
async def update_apply():
    """Run safety gates, then hand off to the detached updater script.

    When the user clicks Update now, the gates must pass (clean tree,
    fast-forward, no local divergence) before the updater script is launched;
    the app then closes so the script can fast-forward safely and reopens it
    via the launcher .bat. The delay before closing lets this response reach
    the browser first."""
    gates = updater.update_gates()
    if not gates.get("ok"):
        await feed.publish("update", f"Update blocked: {gates.get('reason', 'unknown')}", gates)
        return JSONResponse(status_code=400, content={"ok": False, "error": gates.get("reason")})
    result = updater.write_update_script()
    if not result.get("ok"):
        await feed.publish("update", f"Update failed: {result.get('error', 'unknown')}", result)
        return JSONResponse(status_code=500, content={"ok": False, "error": result.get("error")})
    await feed.publish("update", "Update started — the app will close, update, and reopen.", result)
    threading.Timer(1.5, _close_for_update).start()
    return {"ok": True, "message": result.get("message", "Update started.")}


def _close_for_update() -> None:
    """Exit the process so the detached updater can fast-forward the repo.
    os._exit is deliberate: SQLite is crash-safe, the updater relaunches the
    app via the .bat seconds later, and no graceful path also works in
    browser-fallback mode (there is no window to close)."""
    try:
        os._exit(0)
    except Exception:
        pass
