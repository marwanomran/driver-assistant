"""Check Tolls server wiring (TDD cycle 6): router mount + orphan recovery.

Two things must hold at startup:
  1. create_app() includes the toll routes (mounted before the MCP root).
  2. _startup() marks orphaned `running` task rows `interrupted` — closing
     the app window kills the server, so any still-running task died with
     the previous process and must not stay 'running' forever.
"""
import asyncio
from types import SimpleNamespace

import pytest

import app.db as db
from app import server


def _mounted_paths(app):
    """All route paths, walking the FastAPI _IncludedRouter wrappers this
    version uses for include_router (they carry no direct .path)."""
    paths = set()
    for r in app.routes:
        orig = getattr(r, "original_router", None)
        if orig is not None:
            paths.update(getattr(x, "path", "") for x in orig.routes)
        else:
            paths.add(getattr(r, "path", ""))
    return paths


def test_toll_routes_are_mounted():
    paths = _mounted_paths(server.app)
    assert "/api/tolls/check" in paths
    assert "/api/tolls/check/tasks" in paths
    assert "/api/tolls/check/{task_id}" in paths
    assert "/api/tolls/check/{task_id}/alert-ack" in paths


class _FakeCM:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *a):
        return False


def test_startup_recovers_interrupted_tasks(fresh_db, monkeypatch):
    db.init_db(migrate=False)
    tid = db.create_task("toll_check", 30)
    done_id = db.create_task("toll_check", 30)
    db.finish_task(done_id, "done")

    async def noop():
        return None

    # Neutralise every heavy/background piece of _startup; the DB is real.
    monkeypatch.setattr(server, "pipeline",
                        SimpleNamespace(restore_queued_bubbles=noop,
                                        recover_stuck_bubbles=noop,
                                        start=lambda: None))
    monkeypatch.setattr(server, "_seed_defaults", lambda: None)
    monkeypatch.setattr(server.updater, "read_update_result", lambda: None)
    for name in ("_update_startup_check", "_ensure_strata_running",
                 "_warm_hub_host_state", "_auto_sync_loop",
                 "_token_health_loop", "_autofill_driver_rep_name",
                 "_auto_scan_at_startup"):
        monkeypatch.setattr(server, name, noop)
    monkeypatch.setattr(server.mcp_server, "server",
                        SimpleNamespace(session_manager=
                                        SimpleNamespace(run=lambda: _FakeCM())))
    monkeypatch.setattr(server, "_mcp_stack", None)

    asyncio.run(server._startup())

    assert db.get_task(tid)["status"] == "interrupted"
    assert db.get_task(tid)["error"] == "interrupted by restart"
    # finished tasks are untouched
    assert db.get_task(done_id)["status"] == "done"