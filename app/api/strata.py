"""Strata lifecycle routes (baseline `app/server.py:1098–1147`).

Start/stop/restart the Strata provider through its supervisor (`strata_ctl`);
operations run in a worker thread so the POST returns immediately, and the
activity feed announces completion. External modules per 01-server.md §7.1:
`db`, `config` (DEFAULT_PROVIDERS), `strata_ctl`, `feed`.
"""
import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db, strata_ctl
from ..activity import feed
from ..config import DEFAULT_PROVIDERS

router = APIRouter()


# ---------------- Strata lifecycle (Settings: Restart / Launch / Close) -----
# The Strata provider runs under Strata's own supervisor (`strata runtime`).
# These endpoints drive that supervisor with the same commands the manual
# "Restart Strata.bat" uses. Operations run in a worker thread (model reloads
# take minutes) so the POST returns immediately; the UI polls the status and
# the activity feed announces the result when it finishes.

def _strata_model_hint() -> str:
    """The app's Strata provider model — used to pick the right launch profile."""
    providers = db.get_setting("providers", {}) or {}
    cfg = providers.get("strata") or DEFAULT_PROVIDERS["strata"]
    return str(cfg.get("model", "") or "")


@router.get("/api/strata/status")
async def strata_status():
    """Snapshot of the lifecycle tracker: busy flag, phase, last result, log."""
    return {"ok": True, "status": strata_ctl.snapshot()}


@router.post("/api/strata/{action}")
async def strata_action(action: str):
    """Start a lifecycle operation ('start' | 'stop' | 'restart'). One at a
    time: 409 when another is still running."""
    if action not in strata_ctl.ACTIONS:
        return JSONResponse({"ok": False,
                             "error": f"Unknown Strata action: {action}"},
                            status_code=400)
    loop = asyncio.get_running_loop()

    def announce(result: dict) -> None:
        # worker thread -> main loop: announce completion on the feed
        ok = bool(result.get("ok"))
        msg = result.get("message") or result.get("error") \
            or "Strata operation finished."
        asyncio.run_coroutine_threadsafe(
            feed.publish("strata" if ok else "error", msg,
                         {"action": action, "ok": ok}),
            loop)

    started = strata_ctl.start_action(action, model_hint=_strata_model_hint(),
                                      on_done=announce)
    if not started:
        return JSONResponse(
            {"ok": False,
             "error": "A Strata operation is already running — wait for it "
                      "to finish first."},
            status_code=409)
    return {"ok": True, "started": True, "action": action,
            "status": strata_ctl.snapshot()}
