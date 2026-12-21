"""Check Tolls task routes: start a background check, list tasks, read one.

External modules per 01-server.md §7.1: `db`, `toll_check` (engine). The
start route delegates to the engine runner (single-instance guard lives
there); list/detail are plain reads. Route order matters: the literal
`/tasks` route must be registered BEFORE `/{task_id}` so "tasks" never
matches as a task id.
"""
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db
from ..engine import toll_check

router = APIRouter()


@router.post("/api/tolls/check")
async def start_toll_check(payload: dict):
    """Kick off a background toll check. Payload: {window_days?} — an
    integer 1-365 (default 30). 409 when a check is already running; the
    response then carries the running task's id so the UI can open it."""
    raw = payload.get("window_days")
    if raw is None:
        days = 30
    else:
        try:
            days = int(raw)
        except (TypeError, ValueError):
            days = -1
    if days < 1 or days > 365:
        return JSONResponse(
            {"ok": False, "error": "window_days must be an integer 1-365"},
            status_code=400)
    try:
        tid = await toll_check.start_check(days)
    except toll_check.TaskRunningError as e:
        return JSONResponse({"ok": False, "error": str(e),
                             "task_id": e.task_id}, status_code=409)
    return {"ok": True, "task_id": tid, "window_days": days}


@router.get("/api/tolls/check/tasks")
async def list_toll_checks(limit: int = 50):
    """All toll-check tasks, newest first (History tab list)."""
    return {"ok": True, "tasks": db.list_tasks(toll_check.TASK_KIND, limit)}


@router.get("/api/tolls/check/{task_id}")
async def get_toll_check(task_id: str):
    """One task (state + summary + report) plus its persisted flag rows.
    Openable at any time — running or finished."""
    t = db.get_task(task_id)
    if not t:
        return JSONResponse({"ok": False, "error": "task not found"},
                            status_code=404)
    return {"ok": True, "task": t, "flags": db.task_flags(task_id)}