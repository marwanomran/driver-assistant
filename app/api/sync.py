"""Knowledge-hub sync routes (baseline `app/server.py:3686–3904`).

Machine-token push/pull endpoints, the shared sync implementation, the
'Sync now' manual route, and the hourly auto-sync background loop.
External modules per 01-server.md §7.1: `db`, `knowledge`, `hub`, `httpx`.
Shared helpers imported from their owners: `_machine` from `.hub`
(baseline :3048), `_current_user_name` from `.knowledge` (baseline :2177),
`_effective_sync_domain` from `.settings` (baseline :468).
"""
import asyncio
import time

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import db, hub, knowledge
from .hub import _machine
from .knowledge import _current_user_name
from .settings import _effective_sync_domain

router = APIRouter()


# ---- sync: machine-token push / pull ----

@router.post("/api/hub/sync/push")
async def hub_sync_push(request: Request, payload: dict):
    """A machine pushes its approved cards. Idempotent: the hub dedupes by
    content hash, so re-pushing unchanged cards is a cheap no-op. Each new or
    changed card lands in the inbox for approval — conflicts become inbox
    entries with multiple revisions (a human resolves them)."""
    machine = _machine(request)
    if machine is None:
        return JSONResponse({"ok": False,
                             "error": "invalid or revoked sync token"},
                            status_code=401)
    cards = payload.get("cards")
    if not isinstance(cards, list):
        return JSONResponse({"ok": False, "error": "cards must be a list"},
                            status_code=400)
    if len(cards) > 500:
        return JSONResponse({"ok": False,
                             "error": "too many cards in one push (max 500)"},
                            status_code=400)
    user_name = str(payload.get("user") or "").strip()[:80]
    machine_name = machine.get("name", "?")
    m = knowledge.load_manifest()
    results = []
    counts = {"queued": 0, "updated": 0, "conflict": 0, "skipped": 0, "invalid": 0}
    for raw in cards:
        if not isinstance(raw, dict) or not str(raw.get("id") or "").strip():
            counts["invalid"] += 1
            continue
        card = knowledge.validate_card(raw,
                                       existing_ids=set(m.get("cards", {}).keys()))
        card["id"] = str(raw.get("id")).strip()
        action = hub.ingest(machine_name, user_name, card)
        act = action.get("action", "invalid")
        counts[act] = counts.get(act, 0) + 1
        if act in ("queued", "updated", "conflict"):
            # Aggregated activity on the hub comes from its own log — the
            # client's changelog is not pushed, so no duplicate entries.
            detail = f"pushed from {machine_name}"
            if user_name:
                detail += f" by {user_name}"
            if act == "conflict":
                detail += " (conflict — needs review)"
            knowledge.log_change("updated" if act == "updated" else "created",
                                 card["id"], machine_name, detail=detail,
                                 title=card.get("title", ""))
        results.append({"card_id": card["id"], "action": act})
    return {"ok": True, "counts": counts, "results": results}


@router.post("/api/hub/sync/pull")
async def hub_sync_pull(request: Request, payload: dict):
    """A machine pulls approved cards it is missing or stale on. The client
    sends {id: updated_ts} of what it has; the hub sends back approved vault
    cards newer than that. Pending inbox cards never leave the hub."""
    machine = _machine(request)
    if machine is None:
        return JSONResponse({"ok": False,
                             "error": "invalid or revoked sync token"},
                            status_code=401)
    local = payload.get("cards") if isinstance(payload.get("cards"), dict) else {}
    m = knowledge.load_manifest()
    out = []
    for cid, entry in (m.get("cards", {}) or {}).items():
        if (entry or {}).get("status") != "approved":
            continue
        card = knowledge.read_card(cid)
        if not card:
            continue
        try:
            hub_ts = float(card.get("updated_ts") or 0)
            local_ts = float(local.get(cid) or 0)
        except (TypeError, ValueError):
            hub_ts, local_ts = 0.0, 0.0
        if hub_ts > local_ts:
            out.append(card)
    return {"ok": True, "count": len(out), "cards": out}


def _err_text(resp) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])[:200]
    except Exception:
        pass
    return (resp.text or "")[:200]


_sync_lock = asyncio.Lock()
SYNC_AUTO_INTERVAL_SECONDS = 3600  # hourly background sync


def _sync_config():
    """(enabled, domain, token) as configured in Settings."""
    return (bool(db.get_setting("sync_enabled", False)),
            _effective_sync_domain(),
            str(db.get_setting("sync_token", "") or "").strip())


async def _perform_sync():
    """Push my approved cards to the hub, then pull the hub's approved set
    back. Shared by the manual 'Sync now' endpoint and the hourly auto-sync.
    Returns (payload, status_code)."""
    enabled, domain, token = _sync_config()
    if not enabled:
        return ({"ok": False,
                "error": "sync is OFF — enable it in Settings first"}, 400)
    if not domain or not token:
        return ({"ok": False,
                 "error": "sync needs a sync token — paste the one "
                          "your hub issued in Settings"}, 400)

    user_name = _current_user_name()
    m = knowledge.load_manifest()
    cards = []
    local_map = {}
    for cid, entry in (m.get("cards", {}) or {}).items():
        if (entry or {}).get("status") != "approved":
            continue
        card = knowledge.read_card(cid)
        if not card:
            continue
        cards.append(card)
        try:
            local_map[cid] = float(card.get("updated_ts") or 0)
        except (TypeError, ValueError):
            local_map[cid] = 0.0

    push_counts: dict = {}
    pulled_applied = 0
    pulled_skipped = 0
    errors: list = []
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            pr = await client.post(f"{domain}/api/hub/sync/push",
                                   headers={"X-Sync-Token": token},
                                   json={"user": user_name, "cards": cards})
            if pr.status_code != 200:
                errors.append(f"push failed ({pr.status_code}): {_err_text(pr)}")
            else:
                push_counts = (pr.json() or {}).get("counts", {}) or {}
            qr = await client.post(f"{domain}/api/hub/sync/pull",
                                   headers={"X-Sync-Token": token},
                                   json={"cards": local_map})
            if qr.status_code != 200:
                errors.append(f"pull failed ({qr.status_code}): {_err_text(qr)}")
            else:
                known = set(local_map)
                for card in (qr.json() or {}).get("cards", []) or []:
                    cid = str(card.get("id") or "").strip()
                    if not cid:
                        continue
                    try:
                        hub_ts = float(card.get("updated_ts") or 0)
                    except (TypeError, ValueError):
                        hub_ts = 0.0
                    if hub_ts and local_map.get(cid, 0.0) >= hub_ts:
                        pulled_skipped += 1      # my local copy is newer
                        continue
                    clean = knowledge.validate_card(card, existing_ids=known)
                    clean["id"] = cid
                    clean["status"] = "approved"
                    existed = cid in m.get("cards", {})
                    knowledge.save_card(clean)
                    knowledge.log_change("updated" if existed else "created",
                                         cid, "hub",
                                         detail="pulled from the hub",
                                         title=clean.get("title", ""))
                    pulled_applied += 1
    except httpx.HTTPError as e:
        errors.append(f"could not reach the hub at {domain}: {e}")

    state = hub.read_hub_state()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    state["last_sync"] = now
    if push_counts:
        state["last_push"] = now
    if pulled_applied:
        state["last_pull"] = now
    state["last_errors"] = errors[:3]
    hub.write_hub_state(state)

    if errors:
        return ({"ok": False, "error": "; ".join(errors),
                 "push": push_counts, "pulled": pulled_applied}, 400)
    return ({"ok": True, "push": push_counts, "pulled": pulled_applied,
             "skipped": pulled_skipped}, 200)


@router.post("/api/knowledge/sync")
async def knowledge_sync():
    """'Sync now': push my approved cards to the hub, then pull the
    hub's approved set back. An hourly background task runs the same
    sync automatically while the app is up. Needs sync_enabled + sync
    token in Settings. The hub address defaults to the built-in one and
    is editable in Settings."""
    async with _sync_lock:
        payload, status = await _perform_sync()
    return JSONResponse(payload, status_code=status)


async def _auto_sync_loop():
    """Hourly background sync — the same push/pull as 'Sync now', run
    automatically while sync is configured (enabled + token + hub
    address). First round ~1 minute after startup, then every hour.
    Skips a round if one is already running; errors are recorded in the
    hub sync state and never disturb the app."""
    await asyncio.sleep(60)
    while True:
        try:
            enabled, domain, token = _sync_config()
            if enabled and domain and token and not _sync_lock.locked():
                async with _sync_lock:
                    await _perform_sync()
        except Exception:
            pass  # auto-sync must never disturb the app
        await asyncio.sleep(SYNC_AUTO_INTERVAL_SECONDS)
