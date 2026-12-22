"""Toll Ownership Check task routes: start a background check, list tasks, read one.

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
async def start_toll_check():
    """Kick off a background toll check. The check reads the Payroll ->
    Calculator tab for its current pay date (the coming Thursday) — there is
    no window to choose; stray payload keys from old clients are ignored.
    409 when a check is already running; the response then carries the
    running task's id so the UI can open it."""
    try:
        tid = await toll_check.start_check()
    except toll_check.TaskRunningError as e:
        return JSONResponse({"ok": False, "error": str(e),
                             "task_id": e.task_id}, status_code=409)
    return {"ok": True, "task_id": tid}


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


@router.post("/api/tolls/check/{task_id}/alert-ack")
async def acknowledge_toll_alert(task_id: str):
    """Acknowledge the alert(s) this task raised (the report window's
    Acknowledge button). Returns how many were acked — 0 when the alert was
    already acked or never raised."""
    if not db.get_task(task_id):
        return JSONResponse({"ok": False, "error": "task not found"},
                            status_code=404)
    return {"ok": True, "acknowledged": db.acknowledge_task_alerts(task_id)}