"""Knowledge hub routes (baseline `app/server.py:3026–3684`).

Centralization: the SAME app on the home machine with DA_HUB_MODE=1.
Machines push approved cards (machine-token auth); an approver/admin
approves, rejects or merges submissions in the Hub tab; machines pull the
approved set back with "Sync now". Rules:
  * Nothing is auto-merged and sanitize never runs without confirmation —
    the AI only PROPOSES (preview), a human applies.
  * Pending inbox cards are never handed out on pull (only approved vault
    cards leave the hub).
  * Endpoint-level auth only: sessions for hub admin/approve endpoints,
    machine tokens for push/pull. No global auth wall.

External modules per 01-server.md §7.1: `db`, `feed`, `hub`, `hub_host`,
`knowledge`, `chat`, `pipeline`, `AIError`. `_effective_sync_domain` is owned
by `app/api/settings.py` (01-server.md §7.1 shared-helper note) and imported
from there.
"""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import db, hub, hub_host, knowledge
from ..activity import feed
from ..ai_client import AIError, chat
from ..pipeline import pipeline
from .settings import _effective_sync_domain

router = APIRouter()


def _server():
    """Call-time resolver for the `app.server` monkeypatch surface
    (01-server.md §7.3:379): tests rebind `server.chat`; call sites resolve
    through the server module at call time (same principle as
    `app/engine/seams.py`) so the patch still wins after the split."""
    from .. import server
    return server


def _hub_session(request: Request):
    """Session user for hub UI endpoints, or None. Token via header or Bearer."""
    token = request.headers.get("x-hub-session") or ""
    if not token:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    return hub.session_user(token)


def _machine(request: Request):
    """The machine a sync token belongs to, or None (unknown/revoked)."""
    return hub.machine_by_token(request.headers.get("x-sync-token") or "")


def _hub_gate(request: Request, minimum: str):
    """(user, None) when the session meets the minimum role, else (None, error)."""
    user = _hub_session(request)
    if user is None:
        return None, JSONResponse({"ok": False, "error": "not logged in"},
                                  status_code=401)
    if not hub.has_role(user, minimum):
        return None, JSONResponse(
            {"ok": False, "error": f"this needs the {minimum} role or higher"},
            status_code=403)
    return user, None


@router.get("/api/hub/status")
async def hub_status(request: Request):
    """What this machine is (hub or client), whether setup/login is needed,
    and the local sync configuration state. `hosted_here` says whether THIS
    machine is the hub host (app-as-hub mode) — the UI shows the Hub tab
    only then."""
    users = hub.list_users()
    state = hub.read_hub_state()
    host = hub_host.hub_state(_effective_sync_domain())
    return {"ok": True,
            "hub_mode": hub.hub_mode(),
            "hosted_here": host["hosted"],
            "hosted_reason": host["reason"],
            "setup_needed": hub.hub_mode() and not users,
            "session": _hub_session(request),
            "sync": {"enabled": bool(db.get_setting("sync_enabled", False)),
                     "domain_set": bool(_effective_sync_domain()),
                     "token_set": bool(str(db.get_setting("sync_token", "") or "").strip()),
                     "last_sync": state.get("last_sync", ""),
                     "last_push": state.get("last_push", ""),
                     "last_pull": state.get("last_pull", "")}}


@router.post("/api/hub/setup")
async def hub_setup(payload: dict):
    """First-run: create the admin account (only while no users exist)."""
    if not hub.hub_mode():
        return JSONResponse(
            {"ok": False,
             "error": "this machine is not running in hub mode — set "
                      "DA_HUB_MODE=1 on the home machine"},
            status_code=400)
    if hub.list_users():
        return JSONResponse({"ok": False,
                             "error": "the hub is already set up — log in instead"},
                            status_code=400)
    user = hub.create_user(str(payload.get("username") or ""),
                           str(payload.get("password") or ""), role="admin")
    if user is None:
        return JSONResponse(
            {"ok": False,
             "error": "a username and a password of at least 6 characters "
                      "are required"},
            status_code=400)
    token = hub.create_session(user["username"], user["role"])
    await feed.publish("hub", f"Hub set up — first admin: {user['username']}")
    return {"ok": True, "session": token,
            "user": {"username": user["username"], "role": user["role"]}}


@router.post("/api/hub/login")
async def hub_login(payload: dict):
    user = hub.verify_user(str(payload.get("username") or ""),
                           str(payload.get("password") or ""))
    if user is None:
        return JSONResponse({"ok": False, "error": "wrong username or password"},
                            status_code=401)
    token = hub.create_session(user["username"], user["role"])
    return {"ok": True, "session": token,
            "user": {"username": user["username"], "role": user["role"]}}


@router.post("/api/hub/logout")
async def hub_logout(request: Request):
    token = request.headers.get("x-hub-session") or ""
    if not token:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    hub.destroy_session(token)
    return {"ok": True}


# ---- admin: accounts (admin role) ----

@router.get("/api/hub/users")
async def hub_users(request: Request):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    users = [{"username": u.get("username", ""),
              "role": u.get("role", "viewer"),
              "created_at": u.get("created_at", "")}
             for u in hub.list_users()]
    return {"ok": True, "count": len(users), "users": users}


@router.post("/api/hub/users")
async def hub_user_create(request: Request, payload: dict):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    role = str(payload.get("role") or "viewer")
    if role not in hub.ROLES:
        return JSONResponse({"ok": False,
                             "error": f"role must be one of: {', '.join(hub.ROLES)}"},
                            status_code=400)
    created = hub.create_user(str(payload.get("username") or ""),
                              str(payload.get("password") or ""), role=role)
    if created is None:
        return JSONResponse({"ok": False,
                             "error": "username taken, or password shorter "
                                      "than 6 characters"},
                            status_code=400)
    await feed.publish("hub", f"Hub account created: {created['username']} ({role})")
    return {"ok": True, "user": {"username": created["username"], "role": role}}


@router.delete("/api/hub/users/{username}")
async def hub_user_delete(request: Request, username: str):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    if username == user["username"]:
        return JSONResponse({"ok": False,
                             "error": "you cannot delete your own account"},
                            status_code=400)
    users = hub.list_users()
    target = next((u for u in users
                   if u.get("username", "").lower() == username.lower()), None)
    if target is None:
        return JSONResponse({"ok": False, "error": "user not found"},
                            status_code=404)
    if target.get("role") == "admin" and \
            sum(1 for u in users if u.get("role") == "admin") <= 1:
        return JSONResponse({"ok": False,
                             "error": "cannot remove the last admin"},
                            status_code=400)
    hub.delete_user(username)
    return {"ok": True}


# ---- admin: machines (admin role) ----

@router.get("/api/hub/machines")
async def hub_machines(request: Request):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    machines = [{"name": m.get("name", ""),
                 "created_at": m.get("created_at", ""),
                 "revoked": bool(m.get("revoked"))}
                for m in hub.list_machines()]
    return {"ok": True, "count": len(machines), "machines": machines}


@router.post("/api/hub/machines")
async def hub_machine_create(request: Request, payload: dict):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    machine = hub.create_machine(str(payload.get("name") or ""))
    if machine is None:
        return JSONResponse({"ok": False,
                             "error": "a name is required, and an active "
                                      "machine with that name may not exist"},
                            status_code=400)
    await feed.publish("hub", f"Machine registered: {machine['name']}")
    # The token is shown ONCE here — paste it into that machine's Settings.
    return {"ok": True, "machine": machine}


@router.post("/api/hub/machines/{name}/revoke")
async def hub_machine_revoke(request: Request, name: str):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    if not hub.revoke_machine(name):
        return JSONResponse({"ok": False, "error": "machine not found"},
                            status_code=404)
    await feed.publish("hub", f"Machine token revoked: {name}")
    return {"ok": True}


# ---- inbox: approve / reject (approver+) ----

@router.get("/api/hub/inbox")
async def hub_inbox(request: Request, status: str = "pending"):
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    entries = hub.list_inbox(status=(status or "").strip() or None)
    return {"ok": True, "count": len(entries), "entries": entries}


@router.get("/api/hub/inbox/{card_id}/diff")
async def hub_inbox_diff(request: Request, card_id: str, a: str = "", b: str = ""):
    """Word-level diff of an inbox card for the 'what changed' view.

    Baseline `a`: "vault" (the approved card, default when one exists), a
    revision index, or "empty". Target `b`: revision index (default latest).
    Returns one unified line list the UI paints green (added) / red (removed)."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    entry = hub.read_inbox(card_id)
    if entry is None:
        return JSONResponse({"ok": False, "error": "card not in the inbox"},
                            status_code=404)
    revs = entry.get("revisions") or []
    if not revs:
        return JSONResponse({"ok": False, "error": "inbox entry has no revisions"},
                            status_code=400)

    def _idx(raw: str) -> int:
        try:
            i = int(raw)
        except (TypeError, ValueError):
            raise ValueError("must be a revision number")
        if not (0 <= i < len(revs)):
            raise ValueError("revision out of range")
        return i

    try:
        bi = _idx(b) if str(b).strip() else len(revs) - 1
    except ValueError as e:
        return JSONResponse({"ok": False, "error": f"b: {e}"}, status_code=400)
    b_rev = revs[bi]
    b_label = (f"v{bi + 1} of {len(revs)} — {b_rev.get('user') or '?'}"
               f" ({b_rev.get('machine') or '?'}) · {b_rev.get('ts') or ''}")

    a_raw = str(a).strip().lower()
    if a_raw in ("", "vault"):
        vault = knowledge.read_card(card_id)
        if vault:
            old, a_label = vault, "approved vault card"
        else:
            old, a_label = None, "no approved card yet (everything is new)"
    elif a_raw == "empty":
        old, a_label = None, "empty (everything is new)"
    else:
        try:
            ai = _idx(a_raw)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": f"a: {e}"}, status_code=400)
        a_rev = revs[ai]
        old = a_rev.get("card") or {}
        a_label = (f"v{ai + 1} — {a_rev.get('user') or '?'}"
                   f" ({a_rev.get('machine') or '?'})")

    return {"ok": True, "card_id": card_id, "a_label": a_label,
            "b_label": b_label, "lines": hub.diff_cards(old, b_rev.get("card"))}


def _approve_inbox_entry(entry: dict, idx: int, user: dict,
                         merged: dict = None) -> dict:
    """Save one chosen revision into the vault and mark the inbox entry.

    Shared by the single and bulk approve endpoints so both behave identically.
    Returns the saved card; raises on validation/save errors."""
    card_id = entry.get("card_id") or ""
    revisions = entry.get("revisions") or []
    if merged is not None:
        chosen = merged
        note = "merged submission"
    else:
        chosen = revisions[idx].get("card") or {}
        note = f"approved revision {idx + 1} of {len(revisions)}"
        if entry.get("conflict"):
            note += " (conflict — the other version stays in the inbox)"

    m = knowledge.load_manifest()
    card = knowledge.validate_card(chosen,
                                   existing_ids=set(m.get("cards", {}).keys()))
    card["id"] = card_id
    card["status"] = "approved"
    card["origin"] = "hub"
    card["created_by"] = (chosen.get("created_by")
                          or revisions[0].get("user") or user["username"])
    card["updated_by"] = user["username"]
    existed = card_id in m.get("cards", {})
    knowledge.save_card(card)
    knowledge.log_change("updated" if existed else "created", card_id,
                         user["username"],
                         detail=f"approved on hub ({note})",
                         title=card.get("title", ""))
    hub.set_inbox_status(card_id, "merged" if merged is not None else "approved",
                         by=user["username"], note=note)
    return card


@router.post("/api/hub/inbox/{card_id}/approve")
async def hub_inbox_approve(request: Request, card_id: str, payload: dict):
    """Approve a submission: pick one revision, or supply a merged card.
    The merged-away revisions stay in the inbox entry (reversible)."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    entry = hub.read_inbox(card_id)
    if entry is None:
        return JSONResponse({"ok": False, "error": "card not in the inbox"},
                            status_code=404)
    if entry.get("status") != "pending":
        return JSONResponse({"ok": False,
                             "error": f"already {entry.get('status')} — nothing to approve"},
                            status_code=400)
    revisions = entry.get("revisions") or []
    if not revisions:
        return JSONResponse({"ok": False, "error": "inbox entry has no revisions"},
                            status_code=400)

    merged = payload.get("card") if isinstance(payload.get("card"), dict) else None
    if merged is None:
        idx = payload.get("revision")
        try:
            idx = int(idx) if idx is not None else len(revisions) - 1
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "revision must be a number"},
                                status_code=400)
        if not (0 <= idx < len(revisions)):
            return JSONResponse({"ok": False, "error": "revision out of range"},
                                status_code=400)

    try:
        card = _approve_inbox_entry(entry, idx, user, merged=merged)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    await feed.publish("hub", f"Hub approved: {card.get('title') or card_id}")
    return {"ok": True, "card": card}


@router.post("/api/hub/inbox/approve-all")
async def hub_inbox_approve_all(request: Request, payload: dict):
    """Bulk approve every pending submission at its LATEST version.

    Optional filter: {"user": "name"} approves only submissions whose revisions
    carry that user (matched case-insensitively against any revision's user).
    Failed entries are reported in `skipped` instead of aborting the batch."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    want = str(payload.get("user") or "").strip().lower()
    entries = hub.list_inbox(status="pending")
    approved, skipped = [], []
    for entry in entries:
        cid = entry.get("card_id") or ""
        revs = entry.get("revisions") or []
        if entry.get("status") != "pending" or not revs:
            skipped.append(cid)
            continue
        if want and not any(str(r.get("user") or "").strip().lower() == want
                            for r in revs):
            continue
        try:
            _approve_inbox_entry(entry, len(revs) - 1, user)
            approved.append(cid)
        except Exception:
            skipped.append(cid)
    if approved:
        await feed.publish("hub",
                           f"Hub approved {len(approved)} submissions"
                           + (f" from {want}" if want else ""))
    return {"ok": True, "approved": len(approved),
            "approved_ids": approved, "skipped": skipped}


@router.post("/api/hub/inbox/{card_id}/reject")
async def hub_inbox_reject(request: Request, card_id: str, payload: dict):
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    entry = hub.read_inbox(card_id)
    if entry is None:
        return JSONResponse({"ok": False, "error": "card not in the inbox"},
                            status_code=404)
    if entry.get("status") != "pending":
        return JSONResponse({"ok": False,
                             "error": f"already {entry.get('status')} — nothing to reject"},
                            status_code=400)
    hub.set_inbox_status(card_id, "rejected", by=user["username"],
                         note=str(payload.get("reason") or "")[:400])
    return {"ok": True}


@router.get("/api/hub/activity")
async def hub_activity(request: Request, limit: int = 50):
    """Aggregated activity: hub vault change log + inbox resolutions,
    newest first (any logged-in role may read)."""
    user, err = _hub_gate(request, "viewer")
    if err:
        return err
    limit = max(1, min(int(limit), 500))
    events = [{"ts": e.get("ts", ""), "kind": "vault",
               "action": e.get("action", ""), "card_id": e.get("card_id", ""),
               "title": e.get("title", ""), "user": e.get("user", ""),
               "detail": e.get("detail", "")}
              for e in knowledge.read_changelog(limit=limit)]
    for entry in hub.list_inbox():
        by = entry.get("resolved_by") or ""
        if not by:
            continue
        revisions = entry.get("revisions") or []
        title = ((revisions[-1].get("card") or {}).get("title", "")
                 if revisions else "")
        events.append({"ts": entry.get("resolved_at", ""), "kind": "inbox",
                       "action": entry.get("status", ""),
                       "card_id": entry.get("card_id", ""), "title": title,
                       "user": by, "detail": entry.get("resolution", "")})
    events.sort(key=lambda e: e.get("ts") or "", reverse=True)
    return {"ok": True, "count": len(events[:limit]), "events": events[:limit]}


# ---- sanitize: find duplicates, AI-proposed merge (approver+) ----

def _sanitize_attempts():
    """Chat-provider chain for sanitize, mirroring manual/update. Returns
    (attempts, None) or (None, error) when the active provider is decision-only."""
    cfg = pipeline.provider_cfg()
    if cfg.get("kind") == "decision":
        return None, (f"{cfg.get('label', 'active')} is a decision model — it "
                      "cannot sanitize knowledge cards. Pick a chat provider "
                      "in Settings to use Sanitize.")
    if pipeline.provider_fallback_enabled():
        attempts = [c for _n, c in pipeline.enabled_provider_chain()
                    if c.get("kind") != "decision"] or [cfg]
    else:
        attempts = [cfg]
    return attempts, None


async def _run_sanitize_ai(system: str, user_prompt: str):
    """Shared AI loop: provider hand-over + one repair retry. AI output always
    passes the same validator. Returns (obj, err)."""
    attempts, err = _sanitize_attempts()
    if err:
        return None, err
    raw = ""
    out: dict = {}
    for i, acfg in enumerate(attempts):
        out.clear()
        try:
            raw = await _server().chat(acfg, system, user_prompt, timeout=60, out=out,
                             purpose="sanitize")
            break
        except AIError as e:
            if i + 1 < len(attempts):
                await feed.publish("error",
                                   f"{acfg.get('label') or '?'} failed ({e}) — "
                                   "trying the next chat provider for sanitize")
            else:
                return None, str(e)
    obj, _err = knowledge.parse_ai_json(raw)
    if obj is None:
        # One repair retry, then fail cleanly — never save garbage.
        try:
            raw2 = await _server().chat(attempts[0],
                              system + "\n\n" + knowledge.REPAIR_PROMPT,
                              user_prompt, timeout=60, purpose="sanitize")
            obj, _err = knowledge.parse_ai_json(raw2)
        except AIError:
            obj = None
    if obj is None:
        return None, ("the model's reply wasn't valid JSON — nothing was "
                      "proposed and nothing was saved")
    return obj, None


@router.get("/api/hub/duplicates")
async def hub_duplicates(request: Request):
    """Clusters of approved hub cards that teach substantially the same thing
    (keyword-overlap scoring, no AI needed to FIND candidates)."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    clusters = hub.find_duplicates()
    return {"ok": True, "count": len(clusters),
            "clusters": [[{"id": c.get("id", ""), "title": c.get("title", ""),
                           "category": c.get("category", ""),
                           "updated": c.get("updated", "")}
                          for c in group] for group in clusters]}


@router.post("/api/hub/sanitize/preview")
async def hub_sanitize_preview(request: Request, payload: dict):
    """AI proposes a merged/sanitized card. NOTHING is saved here — this is
    the preview step; Apply is the confirmation."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    cluster_ids = [str(x) for x in (payload.get("cluster") or []) if str(x).strip()][:8]
    card_id = str(payload.get("card_id") or "").strip()
    cards = []
    if cluster_ids:
        for cid in cluster_ids:
            c = knowledge.read_card(cid)
            if c:
                cards.append(c)
    elif card_id:
        c = knowledge.read_card(card_id)
        if c is None:
            return JSONResponse({"ok": False, "error": "card not found"},
                                status_code=404)
        cards = [c]
    if not cards:
        return JSONResponse({"ok": False,
                             "error": "pick at least one card to sanitize"},
                            status_code=400)

    m = knowledge.load_manifest()
    cats, tags = knowledge.vocabulary(m)
    in_cluster = {c.get("id", "") for c in cards}
    existing = [c for cid, c in m.get("cards", {}).items() if cid not in in_cluster]
    # Pending inbox revisions for these cards: fold them into the proposal so
    # sanitizing a stale vault card cannot silently drop an unapproved update.
    pending = hub.pending_updates([c.get("id", "") for c in cards])
    system, user_prompt = knowledge.build_sanitize_prompt(
        cards, existing, cats, tags, pending_updates=pending)
    obj, err = await _run_sanitize_ai(system, user_prompt)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)

    proposed = knowledge.validate_card(
        obj, existing_ids=set(m.get("cards", {}).keys()) | in_cluster)
    proposed["id"] = cards[0].get("id", "")
    proposed["type"] = cards[0].get("type", "case")
    proposed["channel"] = cards[0].get("channel", "")
    proposed["status"] = "approved"
    proposed["created_by"] = cards[0].get("created_by") or user["username"]
    proposed["updated_by"] = user["username"]
    title_of = {c.get("id", ""): c.get("title", "")
                for c in m.get("cards", {}).values()}
    warning = "Nothing is saved yet — press Apply to confirm."
    if pending:
        who = sorted({str(p.get("user") or p.get("machine") or "?")
                      for p in pending})
        warning = (f"Nothing is saved yet — press Apply to confirm. NOTE: "
                   f"{len(pending)} pending inbox update(s) from "
                   f"{', '.join(who)} were folded into this proposal; Apply "
                   "also marks them merged (revisions stay in the inbox). "
                   "Check the proposal kept their content.")
    return {"ok": True, "preview": True, "proposed": proposed,
            "html": knowledge.render_card_fragment(proposed, title_of),
            "before": [{"id": c.get("id", ""), "title": c.get("title", "")}
                       for c in cards],
            "pending": [{"card_id": p["card_id"],
                         "user": p.get("user", ""),
                         "machine": p.get("machine", "")} for p in pending],
            "warning": warning}


@router.post("/api/hub/sanitize/apply")
async def hub_sanitize_apply(request: Request, payload: dict):
    """Confirm a sanitize: save the proposed card, merge the others away.
    Merged-away originals are backed up to <vault>/trash (reversible)."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    keep_id = str(payload.get("card_id") or "").strip()
    drop_ids = [str(x).strip() for x in (payload.get("drop_ids") or [])
                if str(x).strip()]
    proposed = payload.get("card") if isinstance(payload.get("card"), dict) else None
    if not keep_id or proposed is None:
        return JSONResponse({"ok": False,
                             "error": "card_id and the proposed card are "
                                      "required — preview first, then apply"},
                            status_code=400)
    if keep_id in drop_ids:
        return JSONResponse({"ok": False,
                             "error": "cannot drop the card being kept"},
                            status_code=400)
    kept = knowledge.read_card(keep_id)
    if kept is None:
        return JSONResponse({"ok": False, "error": "card not found"},
                            status_code=404)

    m = knowledge.load_manifest()
    card = knowledge.validate_card(proposed,
                                   existing_ids=set(m.get("cards", {}).keys()))
    card["id"] = keep_id
    card["type"] = kept.get("type", "case")
    card["channel"] = kept.get("channel", "")
    card["status"] = "approved"
    card["origin"] = kept.get("origin", "local")
    card["created_by"] = kept.get("created_by") or user["username"]
    card["updated_by"] = user["username"]
    merge_note = ("Sanitized: merged " + ", ".join(drop_ids)) if drop_ids \
        else "Sanitized: rewritten"
    old_notes = (kept.get("user_notes") or "").strip()
    card["user_notes"] = ((old_notes + "\n\n" if old_notes else "")
                          + merge_note)[:2000]
    knowledge.save_card(card)
    knowledge.log_change("updated", keep_id, user["username"],
                         detail=merge_note, title=card.get("title", ""))

    dropped = []
    for did in drop_ids:
        old = knowledge.read_card(did)
        if old is None:
            continue
        knowledge.backup_card(old)          # reversible: trash copy first
        knowledge.delete_card(did)
        knowledge.log_change("deleted", did, user["username"],
                             detail=f"merged into {keep_id} by sanitize",
                             title=old.get("title", ""))
        dropped.append(did)

    # Pending inbox updates for the merged-away cards are superseded by the
    # sanitized proposal: resolve them so they stop sitting as conflicts.
    # The revisions stay on file in each entry (reversible) and the
    # resolution note records who folded them in.
    superseded = []
    for cid in [keep_id] + drop_ids:
        entry = hub.read_inbox(cid)
        if entry is None or entry.get("status") != "pending":
            continue
        hub.set_inbox_status(cid, "merged", by=user["username"],
                             note=(f"superseded by sanitize into "
                                   f"{card.get('title') or keep_id} — "
                                   "revisions kept in the inbox"))
        superseded.append(cid)

    msg = (f"Sanitize applied: {card.get('title') or keep_id} "
           f"({len(dropped)} merged away)")
    if superseded:
        msg += f"; {len(superseded)} pending inbox update(s) marked merged"
    await feed.publish("hub", msg)
    return {"ok": True, "card": card, "dropped": dropped,
            "superseded": superseded}
