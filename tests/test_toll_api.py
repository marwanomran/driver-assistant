"""Check Tolls API routes (TDD cycle 5): POST check, task list, task detail.

The router is mounted on a bare FastAPI app (no _startup), so tests exercise
the routes directly with TestClient. `toll_check.start_check` is patched at
the module attribute (call-time resolution) to keep the tests deterministic.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.db as db
from app.api import tolls
from app.engine import toll_check


@pytest.fixture()
def client(fresh_db):
    db.init_db(migrate=False)
    app = FastAPI()
    app.include_router(tolls.router)
    return TestClient(app)


def test_start_check_defaults_to_30_days(client, monkeypatch):
    calls = []

    async def fake(days):
        calls.append(days)
        return "abc123"

    monkeypatch.setattr(toll_check, "start_check", fake)
    r = client.post("/api/tolls/check", json={})
    assert r.status_code == 200
    body = r.json()
    assert body == {"ok": True, "task_id": "abc123", "window_days": 30}
    assert calls == [30]


def test_start_check_custom_window(client, monkeypatch):
    calls = []

    async def fake(days):
        calls.append(days)
        return "abc123"

    monkeypatch.setattr(toll_check, "start_check", fake)
    r = client.post("/api/tolls/check", json={"window_days": 90})
    assert r.status_code == 200
    assert r.json()["window_days"] == 90
    assert calls == [90]


def test_start_check_rejects_bad_window(client, monkeypatch):
    async def fake(days):
        return "abc123"

    monkeypatch.setattr(toll_check, "start_check", fake)
    for bad in (0, -5, 400, "abc"):
        r = client.post("/api/tolls/check", json={"window_days": bad})
        assert r.status_code == 400, bad
        assert r.json()["ok"] is False


def test_start_check_conflict_returns_409(client, monkeypatch):
    async def fake(days):
        raise toll_check.TaskRunningError("xyz")

    monkeypatch.setattr(toll_check, "start_check", fake)
    r = client.post("/api/tolls/check", json={})
    assert r.status_code == 409
    body = r.json()
    assert body["ok"] is False
    assert body["task_id"] == "xyz"


def test_list_tasks_only_toll_check(client, fresh_db):
    a = db.create_task("toll_check", 30)
    db.create_task("other_kind")
    b = db.create_task("toll_check", 60)
    db.finish_task(b, "done")
    r = client.get("/api/tolls/check/tasks")
    assert r.status_code == 200
    tasks = r.json()["tasks"]
    assert [t["id"] for t in tasks] == [b, a]      # newest first
    assert tasks[0]["status"] == "done"
    assert tasks[1]["status"] == "running"


def test_get_task_detail_and_flags(client, fresh_db):
    tid = db.create_task("toll_check", 30)
    db.add_flags(tid, [{"toll_id": "t1", "rule": "unattributed",
                        "driver_name": "", "driver_id": "",
                        "license_plate": "P1", "plaza": "X", "amount": 5.0,
                        "posting_dt": "2026-12-10", "detail": "d"}])
    db.finish_task(tid, "done", {"flags": 1}, {"ai": "clean"})
    r = client.get(f"/api/tolls/check/{tid}")
    assert r.status_code == 200
    body = r.json()
    assert body["task"]["status"] == "done"
    assert body["task"]["summary"]["flags"] == 1
    assert len(body["flags"]) == 1
    assert body["flags"][0]["rule"] == "unattributed"


def test_get_unknown_task_404(client, fresh_db):
    r = client.get("/api/tolls/check/nope")
    assert r.status_code == 404
    assert r.json()["ok"] is False