"""Knowledge hub: accounts, machine tokens, sync inbox, duplicate detection.

The hub is the SAME app started with DA_HUB_MODE=1 on the home machine. It
receives cards pushed by every machine, lets an admin/approver approve,
reject or merge them, and hands approved cards back out on pull.

All hub state lives in <DATA_DIR>/hub as plain JSON files (git-ignored,
never bundled):

  users.json      accounts: username, salted PBKDF2 hash, role, created_at
  machines.json   machine tokens: name, token, created_at, revoked
  sessions.json   login sessions: token -> {user, role, expires}
  inbox/          one file per incoming card submission, with every revision

Design rules (mirroring the vault):
- Fail-safe: a corrupt hub file degrades to empty, never crashes the app.
- Atomic writes everywhere (temp + replace).
- Passwords hashed with stdlib PBKDF2; no new dependencies.
- Cards keep their deterministic ids across machines, so the same message
  pushed from two machines lands in ONE inbox entry with two revisions —
  that IS the conflict, and a human resolves it.

Move note (03-TARGET-STRUCTURE §2:91, analysis/04-integrations §4:281): the
implementation of the original `app/hub.py` module path lives here; `app/hub.py`
is the thin facade that re-exports every name (same objects). `HUB_DIR` and
`legacy_hub_dir` are test patch surfaces (tests/test_hub.py:24,75,90): tests
reassign them at the FACADE path, so every path resolution below reads the
module globals AT CALL TIME through the `_seam` indirection (05-RISKS R-HUBDIR /
R-GLOBALS; 03 §4 rule 5) — the facade's attribute wins when loaded, this
module's own global is the self-contained fallback. Sibling imports (`db`,
`config`, `hub_host`, `knowledge`) resolve through the original `app.*` module
paths LAZILY, at call time, so the leaf stays stdlib-only at top level.
"""
import difflib
import hashlib
import json
import os
import secrets
import shutil
import sys
import time

# The ORIGINAL import path of this module is `app.hub`, which is now a thin
# facade re-exporting every name from this implementation. Tests patch module
# attributes THERE (`hub.HUB_DIR`, `hub.legacy_hub_dir`) and every call site
# resolves through the facade, so the path builders below resolve their seams
# through that facade module at call time too — the same pattern as
# app/integrations/hub_host.py's `_seam` and app/db/connection.py's
# `_get_schema_done` (03 §4 rule 7). `_FACADE_MODULE` is the seam target.
_FACADE_MODULE = "app.hub"


def _seam(name: str):
    """Resolve a module-global seam through the `app.hub` facade.

    When the facade module is loaded its attribute wins (the SAME object as
    this module's global unless a test patched it); when it is not loaded, this
    module's own global is used. The leaf stays self-contained — no top-level
    app imports, pure stdlib (analysis/04-integrations §4:270, §5:297).
    """
    mod = sys.modules.get(_FACADE_MODULE)
    if mod is not None:
        value = getattr(mod, name, None)
        if value is not None:
            return value
    return globals()[name]


def _default_hub_dir() -> str:
    """`<DATA_DIR>/hub`. `config` is an app module, so this stdlib-only leaf
    reaches it LAZILY (import inside the function, never a top-level import;
    03 §4 rule 7). `config.DATA_DIR` honours `DA_DATA_DIR` (config.py:44-45).
    """
    from .. import config
    return os.path.join(config.DATA_DIR, "hub")


HUB_DIR = _default_hub_dir()
# The standalone launcher (start_hub.bat) sets DA_DATA_DIR to
# C:\Users\<user>\DriverAssistantHub; its hub/ folder holds the accounts and
# inbox submissions created before this app started acting as the hub.
LEGACY_HUB_SUBDIR = "DriverAssistantHub"
_MIGRATION_FLAG = "_migrated.json"
SESSION_TTL_SECONDS = 7 * 24 * 3600          # 7 days
_PBKDF2_ROUNDS = 200_000
ROLES = ("viewer", "approver", "admin")      # ascending power
ROLE_ORDER = {"viewer": 0, "approver": 1, "admin": 2}

# Fields that define a card's CONTENT for dedup/conflict hashing. Attribution
# (created_by/updated_by), dates, status and origin are excluded: the same
# knowledge pushed from two machines must hash equal.
_CONTENT_FIELDS = ("type", "title", "category", "driver", "channel", "tags",
                   "lessons", "sections", "links", "user_notes")


def hub_mode() -> bool:
    """True when this instance is the hub.

    Either explicitly (DA_HUB_MODE=1 — the separate 8411 launcher) or because
    this machine is the hub host per the sync-domain check (app-as-hub mode:
    the app itself serves the hub endpoints — login, inbox, approve/deny).
    The host check is cached (hub_host.hub_state), so this stays cheap.
    """
    if os.environ.get("DA_HUB_MODE", "") == "1":
        return True
    try:
        from .. import db
        domain = str(db.get_setting("sync_domain", "") or "").strip()
    except Exception:
        domain = ""
    if not domain:
        from .. import config
        domain = config.DEFAULT_SYNC_DOMAIN
    try:
        from .. import hub_host
        return bool(hub_host.hub_state(domain)["hosted"])
    except Exception:
        return False


def legacy_hub_dir() -> str:
    """The standalone launcher's hub state folder (start_hub.bat's
    DA_DATA_DIR points at C:\\Users\\<user>\\DriverAssistantHub)."""
    return os.path.join(os.path.expanduser("~"), LEGACY_HUB_SUBDIR, "hub")


def migrate_legacy_hub() -> dict:
    """One-time carry-over of the legacy standalone-hub state into HUB_DIR.

    When this machine becomes the hub itself (app-as-hub mode), the accounts,
    machine tokens, sessions and inbox submissions created by the separate
    8411 launcher must not be lost. Copies users/machines/sessions and the
    inbox folder once: a flag file prevents repeats, and an existing
    users.json in the target means the hub is already set up — left as is.
    The source folder is never modified. Returns a report dict.
    """
    src = _seam("legacy_hub_dir")()
    hub_dir = _seam("HUB_DIR")
    report = {"migrated": False, "reason": "no legacy hub folder"}
    if not os.path.isdir(src):
        return report
    if os.path.exists(os.path.join(hub_dir, _MIGRATION_FLAG)):
        report["reason"] = "legacy state already migrated"
        return report
    if os.path.exists(os.path.join(hub_dir, "users.json")):
        report["reason"] = "hub dir already has users — left as is"
        return report
    try:
        os.makedirs(hub_dir, exist_ok=True)
        copied = []
        for name in ("users.json", "machines.json", "sessions.json"):
            s = os.path.join(src, name)
            if os.path.isfile(s):
                shutil.copy2(s, os.path.join(hub_dir, name))
                copied.append(name)
        inbox_src = os.path.join(src, "inbox")
        if os.path.isdir(inbox_src):
            inbox_dst = os.path.join(hub_dir, "inbox")
            os.makedirs(inbox_dst, exist_ok=True)
            for fn in sorted(os.listdir(inbox_src)):
                s = os.path.join(inbox_src, fn)
                if os.path.isfile(s):
                    shutil.copy2(s, os.path.join(inbox_dst, fn))
                    copied.append(f"inbox/{fn}")
        with open(os.path.join(hub_dir, _MIGRATION_FLAG), "w",
                  encoding="utf-8") as fh:
            json.dump({"migrated_at": time.time(), "source": src,
                       "copied": copied}, fh)
        report.update(migrated=True, source=src, copied=copied)
    except OSError as e:
        report["reason"] = f"migration failed: {e}"
    return report


# ---------------------------------------------------------------- storage

def _path(name: str) -> str:
    return os.path.join(_seam("HUB_DIR"), name)


def _read_json(path: str, default):
    try:
        if not os.path.exists(path):
            return default
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data
    except Exception:
        return default


def _write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, path)


def inbox_dir() -> str:
    return os.path.join(_seam("HUB_DIR"), "inbox")


def _inbox_path(card_id: str) -> str:
    safe = "".join(c for c in card_id if c.isalnum() or c in "-_.")[:120] or "card"
    return os.path.join(inbox_dir(), f"{safe}.json")


# ---------------------------------------------------------------- accounts

def list_users() -> list:
    data = _read_json(_path("users.json"), [])
    return [u for u in data if isinstance(u, dict)] if isinstance(data, list) else []


def create_user(username: str, password: str, role: str = "viewer"):
    """Create an account. Returns the user dict, or None when the username
    is taken / inputs invalid. Role must be one of ROLES."""
    username = str(username or "").strip()[:80]
    password = str(password or "")
    role = role if role in ROLES else "viewer"
    if not username or len(password) < 6:
        return None
    users = list_users()
    if any(u.get("username", "").lower() == username.lower() for u in users):
        return None
    salt = secrets.token_hex(16)
    user = {
        "username": username,
        "salt": salt,
        "hash": _hash_password(password, salt),
        "role": role,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    users.append(user)
    _write_json(_path("users.json"), users)
    return user


def verify_user(username: str, password: str):
    """Constant-time password check. Returns the user dict or None."""
    username = str(username or "").strip()
    for u in list_users():
        if u.get("username", "").lower() == username.lower():
            salt = str(u.get("salt") or "")
            given = _hash_password(str(password or ""), salt)
            expected = str(u.get("hash") or "")
            if secrets.compare_digest(given, expected):
                return u
            return None
    return None


def delete_user(username: str) -> bool:
    username = str(username or "").strip()
    users = list_users()
    keep = [u for u in users
            if u.get("username", "").lower() != username.lower()]
    if len(keep) == len(users):
        return False
    _write_json(_path("users.json"), keep)
    return True


def _hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                               salt.encode("utf-8"), _PBKDF2_ROUNDS).hex()


# ---------------------------------------------------------------- sessions

def create_session(username: str, role: str) -> str:
    token = secrets.token_urlsafe(32)
    sessions = _read_json(_path("sessions.json"), {})
    if not isinstance(sessions, dict):
        sessions = {}
    sessions[token] = {"user": username, "role": role,
                       "expires": time.time() + SESSION_TTL_SECONDS}
    _write_json(_path("sessions.json"), sessions)
    return token


def session_user(token: str):
    """Validate a session token. Returns {username, role} or None (expired
    sessions are removed)."""
    if not token:
        return None
    sessions = _read_json(_path("sessions.json"), {})
    if not isinstance(sessions, dict) or token not in sessions:
        return None
    entry = sessions[token]
    if not isinstance(entry, dict):
        return None
    if time.time() > float(entry.get("expires") or 0):
        sessions.pop(token, None)
        _write_json(_path("sessions.json"), sessions)
        return None
    return {"username": entry.get("user", ""), "role": entry.get("role", "viewer")}


def destroy_session(token: str) -> None:
    sessions = _read_json(_path("sessions.json"), {})
    if isinstance(sessions, dict) and token in sessions:
        sessions.pop(token, None)
        _write_json(_path("sessions.json"), sessions)


def has_role(user: dict, minimum: str) -> bool:
    return ROLE_ORDER.get(str((user or {}).get("role")), -1) >= ROLE_ORDER.get(minimum, 0)


# ---------------------------------------------------------------- machines

def list_machines() -> list:
    data = _read_json(_path("machines.json"), [])
    return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []


def create_machine(name: str):
    """Register a machine and return {name, token}. The token is shown once
    in the hub UI and pasted into that machine's Settings."""
    name = str(name or "").strip()[:80]
    if not name:
        return None
    machines = list_machines()
    if any(m.get("name", "").lower() == name.lower() and not m.get("revoked")
           for m in machines):
        return None
    # re-adding a previously revoked name refreshes it with a fresh token
    machines = [m for m in machines
                if m.get("name", "").lower() != name.lower()]
    machine = {"name": name, "token": "dam-" + secrets.token_urlsafe(24),
               "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "revoked": False}
    machines.append(machine)
    _write_json(_path("machines.json"), machines)
    return machine


def machine_by_token(token: str):
    """The machine a token belongs to, or None (unknown or revoked)."""
    if not token:
        return None
    for m in list_machines():
        if m.get("token") == token and not m.get("revoked"):
            return m
    return None


def revoke_machine(name: str) -> bool:
    name = str(name or "").strip()
    machines = list_machines()
    hit = False
    for m in machines:
        if m.get("name", "").lower() == name.lower():
            m["revoked"] = True
            hit = True
    if hit:
        _write_json(_path("machines.json"), machines)
    return hit


# ---------------------------------------------------------------- inbox

def content_hash(card: dict) -> str:
    """Stable hash of a card's CONTENT fields (attribution/dates excluded).
    Same knowledge on two machines -> same hash -> no phantom conflicts."""
    body = {k: card.get(k) for k in _CONTENT_FIELDS}
    blob = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def read_inbox(card_id: str):
    entry = _read_json(_inbox_path(card_id), None)
    return entry if isinstance(entry, dict) else None


def list_inbox(status: str = None) -> list:
    """Inbox entries, newest-received first. Optionally filter by status."""
    d = inbox_dir()
    out = []
    if not os.path.isdir(d):
        return out
    for name in os.listdir(d):
        if not name.endswith(".json"):
            continue
        entry = _read_json(os.path.join(d, name), None)
        if isinstance(entry, dict) and entry.get("card_id"):
            if status is None or entry.get("status") == status:
                out.append(entry)
    out.sort(key=lambda e: e.get("received") or "", reverse=True)
    return out


def _write_inbox(entry: dict) -> None:
    _write_json(_inbox_path(entry.get("card_id", "")), entry)


def ingest(machine_name: str, user_name: str, card: dict) -> dict:
    """Store one pushed card in the inbox.

    Returns {"action": ...}:
      queued   — new card, awaiting approval
      updated  — same machine, newer content for a pending entry
      conflict — content differs from an existing revision (two versions
                 exist; a human must merge). If the stored version was
                 already approved, the entry re-queues as a conflict.
      skipped  — identical content already known
      invalid  — unusable payload
    """
    if not isinstance(card, dict):
        return {"action": "invalid"}
    card_id = str(card.get("id") or "").strip()
    if not card_id:
        return {"action": "invalid"}
    h = content_hash(card)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    entry = read_inbox(card_id)
    if entry is None:
        entry = {"card_id": card_id, "status": "pending", "conflict": False,
                 "conflict_with_approved": False, "received": ts,
                 "revisions": []}
    revisions = entry.get("revisions") or []
    latest = revisions[-1] if revisions else None
    if latest and latest.get("hash") == h:
        return {"action": "skipped", "card_id": card_id}
    # A version already ANYWHERE in this entry's history is not new
    # information. Comparing only against the latest revision used to loop:
    # a stale machine re-pushing an old approved version, interleaved with
    # another machine's newer one, looked like a fresh conflict on every
    # sync and added another revision forever. Exception: the same machine
    # editing its own unconflicted card may legitimately move BACK to an
    # earlier version — that is a real update, so it still lands.
    if any(r.get("hash") == h for r in revisions):
        same_chain_revert = (not entry.get("conflict")
                             and latest is not None
                             and latest.get("machine") == machine_name)
        if not same_chain_revert:
            return {"action": "skipped", "card_id": card_id}
    else:
        # Identical to the currently approved vault card: nothing to review
        # (the hub machine re-pushing its own vault would otherwise keep
        # re-conflicting resolved entries).
        from .. import knowledge
        vault = knowledge.read_card(card_id)
        if vault and content_hash(vault) == h:
            return {"action": "skipped", "card_id": card_id}
    revisions.append({"machine": machine_name, "user": user_name, "ts": ts,
                      "hash": h, "card": card})
    entry["revisions"] = revisions
    entry["received"] = ts
    if latest is None:
        action = "queued"
    elif latest.get("machine") == machine_name and not entry.get("conflict"):
        action = "updated"                      # same machine editing its card
    else:
        entry["conflict"] = True
        if entry.get("status") == "approved":
            entry["conflict_with_approved"] = True
            entry["status"] = "pending"         # approved card changed: re-review
        action = "conflict"
    _write_inbox(entry)
    return {"action": action, "card_id": card_id,
            "conflict": bool(entry.get("conflict"))}


def set_inbox_status(card_id: str, status: str, by: str = "",
                     note: str = "") -> bool:
    """Move an inbox entry to a new status (pending|approved|rejected|merged)
    and record WHO resolved it and how — the hub's aggregated activity reads
    these. Revisions are never removed: merged-away originals stay in the
    entry and remain reversible."""
    entry = read_inbox(card_id)
    if entry is None:
        return False
    entry["status"] = status
    entry["received"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if by:
        entry["resolved_by"] = by
        entry["resolved_at"] = entry["received"]
    if note:
        entry["resolution"] = str(note)[:400]
    _write_json(_inbox_path(card_id), entry)
    return True


def inbox_authors(card_id: str) -> list:
    """Distinct 'user (machine)' authors of an entry's revisions — used to
    credit everyone when a merge is recorded."""
    entry = read_inbox(card_id)
    if not entry:
        return []
    seen = []
    for rev in entry.get("revisions") or []:
        who = f"{rev.get('user') or 'unknown'} ({rev.get('machine') or '?'})"
        if who not in seen:
            seen.append(who)
    return seen


def pending_updates(card_ids: list) -> list:
    """Pending inbox revisions for the given card ids — updates that landed
    in the inbox but were never approved. Sanitize folds these into the AI
    proposal so rewriting a stale vault card doesn't silently drop them."""
    out = []
    for cid in card_ids:
        entry = read_inbox(str(cid or ""))
        if not entry or entry.get("status") != "pending":
            continue
        for rev in (entry.get("revisions") or []):
            rc = rev.get("card")
            if isinstance(rc, dict):
                out.append({"card_id": entry.get("card_id", ""),
                            "machine": rev.get("machine", ""),
                            "user": rev.get("user", ""),
                            "card": rc})
    return out


# ---------------------------------------------------------------- diff view

def _card_diff_lines(card) -> list:
    """Flatten a card into comparable lines (title, category, lessons,
    notes, sections). None/empty card -> no lines, so a diff against an
    empty baseline shows everything as added."""
    if not isinstance(card, dict) or not card:
        return []
    lines = [f"Title: {card.get('title') or '(untitled)'}"]
    if card.get("category"):
        lines.append(f"Category: {card.get('category')}")
    for lesson in card.get("lessons") or []:
        lines.append(f"- {str(lesson).strip()}")
    if card.get("user_notes"):
        lines.append(f"Notes: {str(card.get('user_notes')).strip()}")
    for sec in card.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        head = sec.get("heading") or "(section)"
        stype = sec.get("type")
        if stype == "paragraph":
            lines.append(f"[{head}] {str(sec.get('content') or '').strip()}")
        elif stype == "list":
            lines.append(f"[{head}] " + "; ".join(
                str(x).strip() for x in (sec.get("items") or [])))
        elif stype == "table":
            lines.append(f"[{head}] table ({len(sec.get('rows') or [])} rows)")
        elif stype == "links":
            lines.append(f"[{head}] links")
    return lines


def diff_cards(old, new) -> list:
    """Unified diff between two card dicts for the hub's 'what changed' view.

    Line-level structure with WORD-level detail inside replaced lines, so
    the UI can paint added words green and deleted words red in one view.
    Returns [{"t": "same"|"del"|"add", "text": str}, ...] plus
    {"t": "mod", "old", "new", "words": [{"t", "w"}, ...]} for modified
    lines. Pure function — no I/O."""
    a_lines = _card_diff_lines(old)
    b_lines = _card_diff_lines(new)
    sm = difflib.SequenceMatcher(None, a_lines, b_lines, autojunk=False)
    out = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            out.extend({"t": "same", "text": ln} for ln in a_lines[i1:i2])
        elif tag == "delete":
            out.extend({"t": "del", "text": ln} for ln in a_lines[i1:i2])
        elif tag == "insert":
            out.extend({"t": "add", "text": ln} for ln in b_lines[j1:j2])
        else:  # replace: pair lines up and go word-level inside each pair
            olds, news = a_lines[i1:i2], b_lines[j1:j2]
            pairs = min(len(olds), len(news))
            for k in range(pairs):
                ow, nw = olds[k].split(), news[k].split()
                wsm = difflib.SequenceMatcher(None, ow, nw, autojunk=False)
                words = []
                for wtag, x1, x2, y1, y2 in wsm.get_opcodes():
                    if wtag == "equal":
                        words.append({"t": "same", "w": " ".join(ow[x1:x2])})
                    elif wtag == "delete":
                        words.append({"t": "del", "w": " ".join(ow[x1:x2])})
                    elif wtag == "insert":
                        words.append({"t": "add", "w": " ".join(nw[y1:y2])})
                    else:
                        words.append({"t": "del", "w": " ".join(ow[x1:x2])})
                        words.append({"t": "add", "w": " ".join(nw[y1:y2])})
                out.append({"t": "mod", "old": olds[k], "new": news[k],
                            "words": words})
            out.extend({"t": "del", "text": ln} for ln in olds[pairs:])
            out.extend({"t": "add", "text": ln} for ln in news[pairs:])
    return out


# ---------------------------------------------------------------- duplicates

def _card_tokens(meta: dict) -> set:
    from .. import knowledge
    text = " ".join([meta.get("title", "")]
                    + list(meta.get("lessons") or [])
                    + list(meta.get("tags") or []))
    return knowledge.tokenize(text)


def find_duplicates(cards: list = None, threshold: float = 0.5) -> list:
    """Cluster approved cards that teach substantially the same thing.

    Pairwise overlap = |A n B| / min(|A|, |B|) over title+lessons+tags tokens;
    pairs at or above the threshold are unioned into clusters. Returns
    clusters of 2+ cards (manifest-style dicts). Used by the hub's
    'Find duplicates' -> 'Sanitize cluster' flow."""
    from .. import knowledge
    if cards is None:
        cards = [c for c in knowledge.list_cards()
                 if c.get("status") == "approved"]
    cards = [c for c in cards if c.get("id")]
    tokens = {c.get("id"): _card_tokens(c) for c in cards}
    parent = {c.get("id"): c.get("id") for c in cards}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    ids = list(parent)
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = tokens[ids[i]], tokens[ids[j]]
            if not a or not b:
                continue
            overlap = len(a & b) / min(len(a), len(b))
            if overlap >= threshold:
                union(ids[i], ids[j])

    clusters = {}
    for c in cards:
        clusters.setdefault(find(c.get("id")), []).append(c)
    return [group for group in clusters.values() if len(group) >= 2]


# ---------------------------------------------------------------- client sync state
# Lives in the VAULT dir (not HUB_DIR) — every machine, hub or client, keeps
# its own little state file so "Sync now" can report when it last ran.

def hub_state_path() -> str:
    from .. import knowledge
    return os.path.join(knowledge.vault_dir(), "hub_state.json")


def read_hub_state() -> dict:
    data = _read_json(hub_state_path(), {})
    return data if isinstance(data, dict) else {}


def write_hub_state(state: dict) -> None:
    _write_json(hub_state_path(), state if isinstance(state, dict) else {})